"""The embedded runtime (C3 R3, EM1-EM30): the proxy's request-path decisions in the application's process.

Thin over the Rust core (`embedded_core` -> `cc-embed`): this module fetches, verifies (in Rust), caches and refreshes
signed policy bundles and budget leases, sequences one call (`pre` -> compression -> `admit`), queues the content-free
records the core produces and uploads them. It decides nothing itself, and it never calls a provider ungoverned:
anything it cannot do (no bundle, an expired one, a binding error, the control plane refusing) raises `Refused`.

    rt = Runtime.from_env()                    # or Runtime(url, credential, workspace)
    with rt.acting_as(user_token=tok, project="prj_x"):
        call = rt.begin("/v1/messages", headers, body)   # Refused, or the bytes to send in call.body
        ...                                    # call.reply / call.event + call.finish, then call.close()
        verdict = rt.tool_call("search_docs")  # may this tool run now? (the bundle held now; Refused if it cannot say)

- Expiry is on the monotonic clock: a bundle lives `fetched_at + min(ttl_s, ttl_cap)` where `ttl_s` is what Rust
  verified against the server's `now` (age already taken off); a lease likewise. The wall clock never extends either.
- Invalidation: one epoch poll per credential per process (at most every 15 s, jittered down by up to 20%); a moved epoch or policy version
  refetches every held bundle; a refused refetch drops the bundle at once; a bundle older than the last poll (or than
  the one it replaces) is refused.
- Leases (budgeted workspaces): granted, verified in Rust, bound to the bundle's workspace, refreshed at 50% of the
  TTL or 50% used, settled when replaced and on close. No valid lease -> the core refuses `budget_unavailable`.
- Records: usage rows (never dropped; when 50,000 usage, agent and prompt_score rows wait, new calls are refused `records_backpressure`) and telemetry
  (10,000, drop-oldest, counted). Uploaded every 2 s or 200 records, gzip, with an idempotency key per batch kept
  across retries. Nothing but the core's content-free records is ever uploaded.
- Fork safety: a child process starts with no thread, no queue and no lease, a new host id, and runtimes re-opened
  from the parent's verified bundle tokens (no Rust object or lock crosses the fork).
- Local mode (no URL and no credential): `Runtime.from_env()` answers None and nothing else changes."""
from __future__ import annotations

import atexit
import contextlib
import contextvars
import functools
import gzip
import hashlib
import hmac
import inspect
import itertools
import json
import logging
import os
import random
import re
import secrets
import threading
import time
import uuid
import weakref
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from context_compiler import embedded_core as ec
from context_compiler import embedded_control as ctl

logger = logging.getLogger(__name__)

EPOCH_POLL_S = 15.0
EPOCH_JITTER = 0.2
UPLOAD_EVERY_S = 2.0
UPLOAD_BATCH_ROWS = 200
UPLOAD_BATCH_BYTES = 1024 * 1024
TELEMETRY_MAX = 10_000
USAGE_MAX = 50_000
CACHE_MAX = 1_000
TTL_CAP_MAX = 300
CLOSE_FLUSH_S = 5.0     # record_evaluation's wait for its source run to be uploaded
CLOSE_TIMEOUT_S = 10.0  # close(): the whole drain's hard bound (calls in flight, uploads, settlements). close() returns
                        # within it even when a request is stuck; what is not delivered by then is COUNTED (status()
                        # "close", records_dropped, batches_dropped, error "close_unsent"), never lost silently.
                        # Set per runtime with `close_timeout=` or CC_RUNTIME_CLOSE_TIMEOUT_S (seconds, 0.5 to 120)
LEASE_WAIT_S = 3.0      # a call waits this long for a grant already in flight for its bundle (single flight)
GRANT_RETRY_S = 5.0     # the least time between two grants of one held bundle
TICK_S = 0.5
DISK_SLACK_S = 120.0
LEASE_FIELDS = ("workspace", "period", "micros", "spent_snapshot_micros", "limit_micros", "warn_pct", "enforce",
                "exhausted")
SERVER_CODES = ("embedded_not_permitted", "workspace_not_permitted", "runtime_shared_only", "bundle_too_large")
MESSAGES_PATH = "/v1/messages"
CHAT_PATH = "/v1/chat/completions"
RESPONSES_PATH = "/v1/responses"


def _compress_family(path: str) -> Optional[str]:
    """The body family compression handles at `path`, or None. Rust decides (`cc_embed::runtime::compress_family`);
    this only calls it."""
    from context_compiler import _core
    return _core.embedded_compress_family(path)


class Refused(Exception):
    """A governed call the runtime will not let through. `code` is the proxy's (or an embedded-only one:
    `policy_unavailable`, `embedded_not_permitted`, `records_backpressure`, `runtime_shared_only`, `invalid_bundle`);
    `status` the HTTP status the proxy would answer; `body` the client-shaped body; `headers` extra headers."""

    def __init__(self, code: str, status: int = 503, body: Any = None, headers: Any = None,
                 component: str = "embedded"):
        super().__init__(code)
        self.code, self.status, self.component = code, status, component
        self.definite = True  # False: an outage (a held bundle that has not expired stays in use)
        self.headers = list(headers or [])
        self.default_body = body is None  # not a core answer: the client adapters shape it per client family
        self.body = body if body is not None else {
            "type": "error", "error": {"type": "api_error" if status >= 500 else "invalid_request_error",
                                       "message": f"AgentQila refused this call ({code})."}}


def behind_proxy(url: Any, proxy_urls: Any) -> bool:
    """`url` (a client's base URL or a request URL) is at one of the install's proxy URLs (same scheme, host and port;
    the proxy's path a prefix of it): such a client is already governed by the proxy (EM27)."""
    from urllib.parse import urlsplit

    def parts(u: Any) -> Optional[tuple]:
        try:
            s = urlsplit(str(u).strip())
            port = s.port or {"http": 80, "https": 443}.get(s.scheme.lower())
        except (TypeError, ValueError):
            return None
        if not s.scheme or not s.hostname:
            return None
        return s.scheme.lower(), s.hostname.lower(), port, s.path.rstrip("/")

    target = parts(url)
    if target is None:
        return False
    for p in proxy_urls or ():
        q = parts(p)
        if q is not None and q[:3] == target[:3] and (target[3] == q[3] or target[3].startswith(q[3] + "/")):
            return True
    return False


# ---- per-call principal ----

@dataclass(frozen=True)
class _Acting:
    user_token: Optional[str] = None
    user_token_id: Optional[str] = None
    project: Optional[str] = None
    run: Optional[str] = None            # the run id every call in scope belongs to (the guard counts its turns)
    conversation: Optional[str] = None   # sent as X-CC-Conversation
    exec: Optional[str] = None           # the current execution (embedded_exec): the parent of what starts inside it


_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_CONVERSATION_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def ok_id(value: Any) -> bool:
    """A run / request id as the core takes it (`ingest::is_id`: 1..=128 bytes of `[A-Za-z0-9_.:-]`). An early check for
    a clear error; the core re-checks every id it is given and refuses the call (`invalid_request`) on a bad one."""
    return isinstance(value, str) and _ID_RE.fullmatch(value) is not None


def conversation_valid(value: Any) -> bool:
    """A conversation id as the core takes `X-CC-Conversation` (`shape::conversation_valid`: 1..=64 bytes of
    `[A-Za-z0-9_.:-]`). The core re-checks the header on every call (`invalid_conversation`)."""
    return isinstance(value, str) and _CONVERSATION_RE.fullmatch(value) is not None


@dataclass(frozen=True)
class ToolVerdict:
    """The verdict for running one tool: `allowed` (run it) or not; `code` is the core's reason (`grant`, `no_grant`,
    `not_bound`, `invalid_tool`, ...). A tool that is not allowed must not run."""
    allowed: bool
    code: str
    outcome: str
    request_id: str
    attempt: Any = field(default=None, compare=False, repr=False)  # embedded_exec.ToolAttempt


_ACTING: contextvars.ContextVar = contextvars.ContextVar("cc_embedded_acting", default=_Acting())


class _ActingScope:
    def __init__(self, acting: _Acting):
        self._acting, self._reset = acting, None

    def __enter__(self):
        self._reset = _ACTING.set(self._acting)
        return self

    def __exit__(self, *exc):
        _ACTING.reset(self._reset)
        return False

    async def __aenter__(self):
        return self.__enter__()

    async def __aexit__(self, *exc):
        return self.__exit__(*exc)


# ---- shared epoch polls (one per credential per process) ----

class _EpochPoll:
    def __init__(self):
        self.lock = threading.Lock()
        self.next_at = 0.0
        self.value: Optional[tuple] = None
        self.denied = 0
        self.host_id = secrets.token_urlsafe(18)  # this process's poll (the control plane limits per host)

    def poll(self, now: float, ask: Callable[[], dict]) -> None:
        """Ask when due (one caller at a time; the others read the shared answer)."""
        if now < self.next_at or not self.lock.acquire(blocking=False):
            return
        try:
            if now < self.next_at:
                return
            # jitter only ever shortens the interval: EM11's bound (15 s + one fetch) holds for every draw
            delay = EPOCH_POLL_S * random.uniform(1 - EPOCH_JITTER, 1.0)
            try:
                out = ask()
                a, p = out.get("auth_epoch"), out.get("policy_version")
                if isinstance(a, int) and isinstance(p, int) and not isinstance(a, bool) and not isinstance(p, bool):
                    if self.value is None or (a, p) != self.value:
                        self.value = (max(a, self.value[0]), max(p, self.value[1])) if self.value else (a, p)
            except ctl.ControlError as e:
                if e.refused:
                    self.denied += 1  # a revoked credential: every held bundle is refetched (and dropped)
                if e.retry_after:
                    delay = max(delay, e.retry_after)
            self.next_at = now + delay
        finally:
            self.lock.release()


_POLLS: dict = {}
_POLLS_LOCK = threading.Lock()
_LIVE: "weakref.WeakSet[Runtime]" = weakref.WeakSet()


def _close_timeout(value: Optional[float], environ: Optional[dict]) -> float:
    """close()'s bound: the argument, else CC_RUNTIME_CLOSE_TIMEOUT_S, else CLOSE_TIMEOUT_S; clamped to 0.5..120 s."""
    raw = value if value is not None else (environ if environ is not None else os.environ).get(
        "CC_RUNTIME_CLOSE_TIMEOUT_S")
    try:
        v = float(raw) if raw not in (None, "") else CLOSE_TIMEOUT_S
    except (TypeError, ValueError):
        v = CLOSE_TIMEOUT_S
    if v != v:  # NaN
        v = CLOSE_TIMEOUT_S
    return max(0.5, min(v, 120.0))


def _poll_for(base: str, key: str) -> _EpochPoll:
    with _POLLS_LOCK:
        p = _POLLS.get((base, key))
        if p is None:
            p = _POLLS[(base, key)] = _EpochPoll()
        return p


def _after_fork_in_child() -> None:
    global _POLLS_LOCK
    _POLLS_LOCK = threading.Lock()
    _POLLS.clear()
    for rt in list(_LIVE):
        try:
            rt._reset_after_fork()
        except Exception:  # noqa: BLE001 - a child must start even if one runtime cannot reset
            logger.exception("embedded runtime not reset after fork")


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)


@atexit.register
def _close_all() -> None:
    for rt in list(_LIVE):
        try:
            rt.close()
        except Exception:  # noqa: BLE001 - best effort at exit
            pass


# ---- held state ----

@dataclass
class _Lease:
    lease_id: str
    body: dict
    expires: float
    refresh_at: float
    exhausted: bool


@dataclass
class _Held:
    key: str
    token: str                    # the signed bundle (not a credential)
    runtime: Any                  # embedded_core.Runtime
    facts: dict
    fetched: float
    expires: float
    refresh_at: float
    user_token: Optional[str] = field(default=None, repr=False)
    lease: Optional[_Lease] = None
    next_grant_at: float = 0.0
    granting: Optional[threading.Event] = field(default=None, repr=False)  # the grant in flight (single flight)

    @property
    def epoch(self) -> tuple:
        return int(self.facts.get("auth_epoch") or 0), int(self.facts.get("policy_version") or 0)

    @property
    def workspace(self) -> str:
        return str(self.facts.get("workspace") or "")

    @property
    def budgeted(self) -> bool:
        return bool((self.facts.get("budget") or {}).get("has_budget"))


def _older(epoch: tuple, than: Optional[tuple]) -> bool:
    return than is not None and (epoch[0] < than[0] or epoch[1] < than[1])


def _sdk() -> str:
    from context_compiler._version import VERSION
    v = "".join(c for c in VERSION if c.isalnum() or c in "_.+-")[:32]
    return f"python/{v}"


def _core_build() -> str:
    from context_compiler import _core
    raw = str(getattr(_core, "__version__", "") or "")
    return "".join(c for c in raw if c.isalnum() or c in "_.+-")[:64]


def _vault_key() -> str:
    raw = os.environ.get("CC_VAULT_KEY", "").strip().lower()
    if len(raw) == 64 and all(c in "0123456789abcdef" for c in raw):
        return raw
    return secrets.token_hex(32)  # tokens live for one call: any secret random key will do


def _lexicon() -> Optional[str]:
    path = os.environ.get("CC_MODERATION_LEXICON", "").strip()
    if not path:
        return None
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return None  # the bundle opens with the built-in lexicon (as the proxy does)


class _BodyCompressor:
    """The default compressor at one level (C3 R3 CT21): `cc_compiler::request::compress_body` in Rust, the walker
    Node embedded binds too, so both forward the same bytes. Every compression slot of an Anthropic, OpenAI, Cohere, Bedrock Converse or Gemini
    body goes through `process` (reuse scope: the call's workspace and conversation key), and the body is
    re-serialised only when a slot changed. Any failure keeps the input: compression is not a decision (the guard
    ran in `pre`, and still reads what is sent)."""

    families = ("anthropic", "openai_chat", "openai_responses", "cohere_chat", "bedrock_converse", "gemini")

    def __init__(self, level: int):
        self.level = f"O{min(level, 3)}"
        self._seen = threading.local()

    def take_stats(self) -> Optional[dict]:
        """The last compress answer of this thread (once), or None."""
        stats = getattr(self._seen, "stats", None)
        self._seen.stats = None
        return stats

    takes_budgets = True  # `_compress` passes the bundle's context budgets (CT25) to this compressor only

    def __call__(self, body: bytes, family: str = "anthropic", workspace: str = "",
                 budgets: Optional[dict] = None) -> bytes:
        try:
            from context_compiler._core import compress_body
            text = body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else str(body)
            opts = {"level": self.level, "workspace": workspace}
            if budgets:
                opts["budgets"] = budgets
            out = json.loads(compress_body(family, text, json.dumps(opts)))
            self._seen.stats = out  # the stage facts for the call's trace steps (`take_stats`); numbers and fixed words
            if out.get("error"):
                logger.warning("embedded compression skipped: %s", out["error"])
            new = out.get("body")
            return new.encode("utf-8") if isinstance(new, str) else body
        except Exception as e:  # noqa: BLE001
            logger.warning("embedded compression skipped: %s", type(e).__name__)
            return body


def _default_compressor(level: int) -> Optional[Callable[..., bytes]]:
    """The body compressor at `level` (`_BodyCompressor`, every family), or None at O0."""
    if not isinstance(level, int) or level <= 0:
        return None
    return _BodyCompressor(level)


# ---- the disk cache's permissions (EM12) ----

_SID: dict = {}


def _sys32(exe: str) -> str:
    """A Windows system tool by absolute path (never a PATH lookup: another `whoami` or `icacls` may come first)."""
    return os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", exe)


def _user_sid() -> Optional[str]:
    """This process's user SID (`whoami /user`), once; None when it cannot be read."""
    if "sid" not in _SID:
        import subprocess
        sid = None
        try:
            out = subprocess.run([_sys32("whoami.exe"), "/user", "/fo", "csv", "/nh"], capture_output=True, text=True,
                                 timeout=10, check=True).stdout
            last = out.strip().rsplit(",", 1)[-1].strip().strip('"')
            sid = last if last.startswith("S-1-") and all(c.isdigit() or c in "S-" for c in last) else None
        except (OSError, ValueError, subprocess.SubprocessError):
            sid = None
        _SID["sid"] = sid
    return _SID["sid"]


def _restrict(path: Path, is_dir: bool) -> bool:
    """Make `path` this user's only (POSIX: 0700 / 0600; Windows: a protected ACL with one entry, this user's SID,
    full control, nothing inherited, through `icacls`). False when that cannot be done or another explicit entry
    remains: the caller then does not cache (fail closed)."""
    if os.name != "nt":
        try:
            os.chmod(path, 0o700 if is_dir else 0o600)
            return True
        except OSError:
            return False
    import subprocess
    sid = _user_sid()
    if sid is None:
        return False
    grant = f"*{sid}:(OI)(CI)F" if is_dir else f"*{sid}:F"
    try:
        done = subprocess.run([_sys32("icacls.exe"), str(path), "/inheritance:r", "/grant:r", grant], capture_output=True,
                              text=True, timeout=10)
        if done.returncode != 0:
            return False
        # exactly one entry must be left (ours: icacls shows it by name); an existing directory that carries other
        # explicit entries is not used (fail closed, never widened)
        shown = subprocess.run([_sys32("icacls.exe"), str(path)], capture_output=True, text=True, timeout=10)
        if shown.returncode != 0 or sum(":(" in ln for ln in shown.stdout.splitlines()) != 1:
            return False
        return True
    except (OSError, subprocess.SubprocessError):
        return False


# ---- one call ----

class GovernedCall:
    """One admitted call. Send `body`; after `wait_ms` (a guard throttle) when set. Then `reply` (a whole reply) or
    `event` per SSE frame and `finish`, and always `close` (records are queued there; idempotent)."""

    def __init__(self, rt: "Runtime", held: _Held, call: Any, body: bytes, wait_ms: int, group: tuple,
                 lease_id: Optional[str], request_id: str):
        self._rt, self._held, self._call, self._group, self._lease_id = rt, held, call, group, lease_id
        self.body, self.wait_ms, self.request_id = body, int(wait_ms or 0), request_id
        self._closed: Optional[dict] = None
        self._exec_ctx: Optional[tuple] = None  # (run, exec) in scope at begin: the model_call event's owner

    def reply(self, status: int, body: Any) -> dict:
        """`{ok, body (bytes for the client when changed, else None), refuse}`: with `refuse` set, send that."""
        return self._call.reply(status, body)

    def event(self, data: str, event: Optional[str] = None) -> list:
        """The frames to give the application for one provider frame (none while held, none on a failure)."""
        return self._call.event(data, event)["frames"]

    def finish(self) -> list:
        return self._call.finish()["frames"]

    @property
    def ended(self) -> bool:
        """The stream was ended with the guard's marker (C3 R3 CT13): stop reading upstream."""
        return bool(getattr(self._call, "ended", False))

    def usage(self, usage: dict) -> dict:
        return self._call.usage(usage, self._rt._wall())

    def close(self, outcome: str = "forwarded", partial: bool = False) -> dict:
        """Queue the call's records (once). `partial`: the reply was not read to its end (an abandoned stream), so its
        usage record is marked partial."""
        if self._closed is None:
            self._closed = self._call.close()
            records = self._closed.get("records") or []
            if partial:
                records = [{**r, "partial": True} if isinstance(r, dict) and r.get("kind") == "usage" else r
                           for r in records]
            self._rt._finished(self._held, self._group, records, self._lease_id, outcome)
            if self._exec_ctx is not None:
                from context_compiler import embedded_exec
                embedded_exec.model_call(self._rt, self._held, self._group, self._exec_ctx, self.request_id, outcome,
                                         partial)
            self._rt._release(self._lease_id)
        return self._closed

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


# ---- a model call let through while the control plane is unreachable (CC_AUTOWIRE_ON_OUTAGE=allow) ----

OUTAGE_RETRY_S = 5.0  # in allow mode a failed fetch is not retried by every call: one try per this many seconds


class DegradedCall:
    """The stand-in for a `GovernedCall` while the control plane is unreachable and the outage policy is `allow`: the
    request is sent exactly as the application made it (no policy, no compression, no guard, no usage record), the reply
    is handed back untouched, and the runtime counts it (`Runtime.status()["degraded"]`). It exists only for model calls;
    tool checks never degrade (a tool that cannot be checked does not run)."""
    degraded = True
    wait_ms = 0
    ended = False

    def __init__(self, rt: "Runtime", body: bytes, request_id: str):
        self._rt, self.body, self.request_id = rt, body, request_id
        self._exec_ctx: Optional[tuple] = None
        self._closed: Optional[dict] = None

    def reply(self, status: int, body: Any) -> dict:
        return {"ok": True, "body": None, "refuse": None}

    def event(self, data: str, event: Optional[str] = None) -> list:
        return [{"event": event, "data": data}]

    def finish(self) -> list:
        return []

    def usage(self, usage: dict) -> dict:
        return {}

    def close(self, outcome: str = "forwarded", partial: bool = False) -> dict:
        if self._closed is None:
            self._closed = {"records": [], "degraded": True}
        return self._closed

    def __getattr__(self, name: str) -> Any:  # anything else an adapter asks of a call: nothing to say
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *a, **k: {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


# ---- the runtime ----

class Runtime:
    """The embedded runtime for one control plane, one credential and (optionally) one workspace.

    `url`: the control plane (https; loopback http with CC_RUNTIME_ALLOW_LOOPBACK_HTTP=1). `credential`: a `ccwt_`
    token, `{client_id, client_secret, workspace}`, or a `embedded_control.Credential`. `workspace`: the workspace the
    runtime's own principal acts in (checked by the control plane). `disk_cache`: share verified bundles between
    worker processes through `~/.context-compiler/runtime/` (re-verified on every load). `ttl_cap`: the longest a
    bundle is used (≤ 300 s). `keys` + `iss`: pinned runtime keys (`[{kid, public}]`) and issuer (else fetched from
    `/api/runtime/keys`). `transport`, `clock` (monotonic), `wall`, `background`, `disk_cache_dir`, `compressor` and
    `environ` are for tests and embedding."""

    def __init__(self, url: str, credential: Any, workspace: Optional[str] = None, *, disk_cache: bool = False,
                 ttl_cap: int = TTL_CAP_MAX, keys: Optional[list] = None, iss: Optional[str] = None,
                 transport: Optional[ctl.Transport] = None, clock: Optional[Callable[[], float]] = None,
                 wall: Optional[Callable[[], float]] = None, background: bool = True,
                 disk_cache_dir: Optional[str] = None, compressor: Optional[Callable[[int], Any]] = None,
                 environ: Optional[dict] = None, client: Optional[str] = None,
                 close_timeout: Optional[float] = None):
        if not ec.core_supports_embedded():
            raise RuntimeError(ec.UNSUPPORTED_CORE)
        self._base = ctl.check_url(url, environ)
        self._cred = ctl.as_credential(credential)
        self.workspace = workspace if isinstance(workspace, str) and workspace else None
        self._ttl_cap = max(1, min(int(ttl_cap), TTL_CAP_MAX))
        # the runs' client label: wins over a wrapping adapter's id; validated in the core (invalid -> empty)
        self._run_client = client if isinstance(client, str) else None
        self._framework: Optional[str] = None  # the agent framework of the runs (set_framework; tagged framework:<id>)
        self._clock = clock or time.monotonic
        self._wall = wall or time.time
        self._background = background
        self._close_timeout = _close_timeout(close_timeout, environ)
        self._client = ctl.ControlClient(self._base, transport, _sdk(), _core_build())
        self._disk = Path(disk_cache_dir).expanduser() if disk_cache_dir else (
            Path("~/.context-compiler/runtime").expanduser() if disk_cache else None)
        self._compressor = compressor or _default_compressor
        self._compressors: dict = {}
        self._config = {"vault_key": _vault_key()}
        lex = _lexicon()
        if lex is not None:
            self._config["lexicon"] = lex
        self._keys: Optional[list] = [dict(k) for k in keys] if keys else None
        self._iss = iss
        self._pinned = bool(keys)
        # held bundles are keyed by a keyed hash of the whole user token (its secret part too): a token that only
        # shares a held token's public id never finds that person's bundle
        self._key_salt = secrets.token_bytes(32)
        self._outage_mode = "block"  # the guarantee: a call that cannot be decided is not made (autowire may set "allow")
        self._init_process_state()
        self._closed = False
        if self._keys is None or self._iss is None:
            try:
                self._fetch_keys()
            except ctl.ControlError as e:
                if e.code == "runtime_shared_only":
                    raise RuntimeError("runtime_shared_only") from None
                logger.warning("runtime keys not fetched (%s); calls refuse until they are", e.code)
        _LIVE.add(self)

    # -- construction helpers --

    @classmethod
    def from_env(cls, environ: Optional[dict] = None, *, settings: Optional[str] = None,
                 config: Optional[str] = None, **kwargs: Any) -> Optional["Runtime"]:
        """A runtime from CC_URL (or cc.config.json `runtime.url`) and the first credential EM5 finds; None in local
        mode (neither a URL nor a credential). Only one of the two: RuntimeError (`runtime_credential_required`,
        `runtime_url_required`), never a silent local fallback."""
        env = os.environ if environ is None else environ
        rc = ctl.runtime_config(Path(config) if config else None)
        url = str(env.get("CC_URL") or "").strip() or (rc.get("url") if isinstance(rc.get("url"), str) else "")
        cred = ctl.credential_from_env(env, Path(settings) if settings else None)
        if not url and cred is None:
            return None
        if cred is None:
            raise RuntimeError("runtime_credential_required")
        if not url:
            raise RuntimeError("runtime_url_required")
        pins = rc.get("key_pins") if isinstance(rc.get("key_pins"), list) else None
        iss = str(env.get("CC_RUNTIME_ISSUER") or "").strip() or (rc.get("iss") if isinstance(rc.get("iss"), str)
                                                                  else None)
        workspace = str(env.get("CC_WORKSPACE") or "").strip() or None
        kwargs.setdefault("disk_cache", rc.get("disk_cache") is True)
        if pins and iss:
            kwargs.setdefault("keys", pins)
            kwargs.setdefault("iss", iss)
        kwargs.setdefault("environ", env)
        return cls(url, cred, workspace, **kwargs)

    def _init_process_state(self) -> None:
        """Everything that belongs to one process (also re-made in a forked child)."""
        self._pid = os.getpid()
        # this runtime owns one turn book, given to every bundle it opens: a run's turn count survives bundle refreshes
        # and person switches, and goes when this runtime does (Rust keeps the counts); a forked child starts a new one
        self._turns = ec.new_turns()
        self._lock = threading.RLock()
        self._fetch_locks: dict = {}
        self._held: "OrderedDict[str, _Held]" = OrderedDict()
        self._hosts: dict = {}
        self._presence_instance = secrets.token_urlsafe(18)
        self._presence: dict = {}
        self._presence_policy = None
        self._presence_gate: Optional[Callable[[], bool]] = None
        self._usage: deque = deque()
        self._telemetry: deque = deque()
        self._queue_high_water = {"usage": 0, "telemetry": 0}
        self._retry: list = []
        self._to_settle: list = []
        self._outcomes: dict = {}
        self._versions: dict = {}  # record group -> the policy version of the bundle its records came from
        self._exec_seen: "OrderedDict" = OrderedDict()  # one physical call seen by two hooks counts once (T3)
        self._counts = {"records_dropped": 0, "records_refused": 0, "records_uploaded": 0, "batches_dropped": 0}
        self._open: dict = {}          # lease id -> calls admitted on it and not yet closed
        self._uploading: dict = {}     # lease id -> usage records of it in an upload in flight
        self._inflight_rows = 0        # records taken off the queues by an upload still running (any kind of record)
        self._inflight_batches = 0
        self._drained = False          # close() finished its drain: nothing queued after it can be delivered
        self._close_report: Optional[dict] = None
        self._unsettleable: set = set()  # leases whose usage the control plane refused: left to expire (full charge)
        self._settle_after = 0.0
        self._settle_failures = 0
        self._errors: dict = {}
        # model calls let through ungoverned during a control-plane outage (policy `allow`): counted, never silent
        self._degraded = {"calls": 0, "episodes": 0, "since": None, "last": None, "pending": 0, "recovered": 0}
        self._outage_until = 0.0
        self._last_upload = self._clock()
        self._upload_after = 0.0
        self._upload_failures = 0
        self._seq: dict = {}        # host id -> the last batch sequence number handed out (tamper evidence: signed batches)
        self._batch_seq: dict = {}  # idempotency key -> the sequence number of that batch (kept over retries)
        self._seen_denied = 0
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._poll = _poll_for(self._base, self._cred.key)

    def _reset_after_fork(self) -> None:
        """EM30: the child keeps the verified bundle tokens (re-opened here, no Rust object crosses the fork) and
        drops threads, queues, leases and host ids."""
        old = [(h.key, h.token, h.facts, h.fetched, h.expires, h.refresh_at, h.user_token)
               for h in self._held.values()]
        self._cred.reset_after_fork()
        self._init_process_state()
        for key, token, facts, fetched, expires, refresh_at, user_token in old:
            rt = self._reopen(token, facts, user_token)
            if rt is not None:
                self._held[key] = _Held(key, token, rt, facts, fetched, expires, refresh_at, user_token)

    def _reopen(self, token: str, facts: dict, user_token: Optional[str]) -> Any:
        aud = list(facts.get("aud") or ())
        rt, ans = ec.open_runtime(token, self._keys or [], self._iss or "", aud, self._config, turns=self._turns)
        return rt if rt is not None and ans.get("ok") else None

    def _check_fork(self) -> None:
        if os.getpid() != self._pid:
            self._reset_after_fork()

    # -- public API --

    def acting_as(self, user_token: Optional[str] = None, project: Optional[str] = None, run: Optional[str] = None,
                  conversation: Optional[str] = None) -> _ActingScope:
        """Attribute the calls inside to the person whose `user_token` this is (chain [person, runtime principal]),
        to `project`, to the run `run` (one run id for every call in scope: the guard's turn counting spans them) and
        / or to the conversation `conversation` (sent as `X-CC-Conversation`). A context manager (sync and async;
        `contextvars`, so it follows `await`).

        Scopes nest and the inner one wins field by field. `user_token` and its id always travel together: an inner
        token replaces the outer pair, an inner scope without one keeps the outer pair, and the two are never mixed.
        A bad value is a `ValueError` here, before any call."""
        tid = None
        if user_token is not None:
            tid = ctl.token_id(user_token)
            if tid is None:
                raise ValueError("user_token is not an AgentQila token")
        if project is not None and not isinstance(project, str):
            raise ValueError("project must be a string id")
        if run is not None and not ok_id(run):
            raise ValueError("run must be an id: 1 to 128 characters of [A-Za-z0-9_.:-]")
        if conversation is not None and not conversation_valid(conversation):
            raise ValueError("conversation must be an id: 1 to 64 characters of [A-Za-z0-9_.:-]")
        cur = _ACTING.get()
        if user_token is None:
            user_token, tid = cur.user_token, cur.user_token_id
        return _ActingScope(_Acting(user_token, tid, project if project is not None else cur.project,
                                    run if run is not None else cur.run,
                                    conversation if conversation is not None else cur.conversation, cur.exec))

    def governed(self, fn: Optional[Callable] = None, *, project: Optional[str] = None,
                 user_token: Optional[str] = None):
        """Decorator: run `fn` (sync or async) inside `acting_as(user_token, project)`."""
        def wrap(f: Callable) -> Callable:
            if inspect.iscoroutinefunction(f):
                @functools.wraps(f)
                async def run_async(*a: Any, **kw: Any) -> Any:
                    with self.acting_as(user_token=user_token, project=project):
                        return await f(*a, **kw)
                return run_async

            @functools.wraps(f)
            def run(*a: Any, **kw: Any) -> Any:
                with self.acting_as(user_token=user_token, project=project):
                    return f(*a, **kw)
            return run
        return wrap(fn) if fn is not None else wrap

    def wrap(self, client: Any, *, require_acting: bool = False) -> Any:
        """Govern an `anthropic.Anthropic` / `AsyncAnthropic` / `openai.OpenAI` / `AsyncOpenAI` client in place (EM21):
        every request it sends runs through `begin` and its reply through the core. Returns the same client. A client
        whose base URL is one of the install's proxy URLs is refused (`embedded_behind_proxy`, EM27).

        `require_acting`: a call with no person (`acting_as(user_token=...)`) in scope on the calling thread or task is
        refused `acting_required` (403) before anything else happens. Without the person a call would fall back to the
        runtime's own principal, which can hold wider rights than the person, so it is refused instead (a thread
        pool's worker or a bare thread that did not copy the context has no person, and is refused). Once a client
        requires a person it always does."""
        from context_compiler import embedded_clients
        return embedded_clients.wrap(self, client, require_acting=require_acting)

    def governed_http(self, family: str, aio: bool = False, *, require_acting: bool = False, **kwargs: Any) -> Any:
        """A governed `httpx.Client` (`AsyncClient` with `aio`) for `family` (`"anthropic"` or `"openai"`): the same
        adapter `wrap` installs, on an HTTP client this runtime owns. For frameworks that take `http_client=` and for
        the loopback relay. A refusal comes back as the refusal response (the proxy's client-shaped body, 4xx/5xx,
        `x-should-retry: false`), as it does to an SDK client. `kwargs` go to the httpx client (`timeout`,
        `transport`, `base_url`, `headers`, ...). `require_acting`: as for `wrap`."""
        from context_compiler import embedded_clients
        return embedded_clients.governed_http(self, family, aio, require_acting=require_acting, **kwargs)

    def set_framework(self, framework: Optional[str]) -> None:
        """The agent framework (an adopter id such as `langchain`) that produces this runtime's runs: each run is tagged
        `framework:<id>` on the dashboard. Validated in the core (an invalid id is ignored); None clears it."""
        self._framework = framework if isinstance(framework, str) and framework else None

    @property
    def framework(self) -> Optional[str]:
        return self._framework

    def proxy_urls(self) -> Optional[list]:
        """The install's proxy URLs from the bundle the current principal holds (fetched when needed); None when no
        bundle can be had now (the per-call check still applies)."""
        try:
            held = self._bundle(_ACTING.get())
        except Refused:
            return None
        return list(held.facts.get("proxy_urls") or ())

    def inline_ok(self, path: Optional[str]) -> bool:
        """True when `begin` for `path` would neither touch the network (a live bundle, and a usable lease or no grant
        due) nor compress: the warm path async adapters run on the event loop. False: run `begin` in a thread.
        `path=None`: for `tool_call` (a live bundle is all it needs: no lease, no compression)."""
        if self._closed or self._pid != os.getpid():
            return False
        key = self._key(_ACTING.get())
        now = self._clock()
        with self._lock:
            held = self._held.get(key)
        if held is None or now >= held.expires:
            return False
        if path is None:
            return True
        if held.budgeted:
            lease = held.lease
            if (lease is None or now >= lease.expires) and now >= held.next_grant_at:
                return False
        if _compress_family(path) is not None:
            level = held.facts.get("compression_level")
            if isinstance(level, int) and level > 0 and not (level in self._compressors
                                                             and self._compressors[level] is None):
                return False
        return True

    def begin(self, path: str, headers: Any, body: Any, target: Optional[str] = None,
              adapter: Optional[str] = None) -> GovernedCall:
        """Admit one provider call: `pre`, compression (Anthropic messages, OpenAI chat and Responses, Cohere v2 chat,
        Bedrock Converse and Gemini generate, at the bundle's level; count routes and InvokeModel are not compressed),
        `admit`. Answers the call (send `call.body`) or raises Refused before any byte reaches the provider.
        `target`: the URL the call goes to; one of the install's proxy URLs is refused `embedded_behind_proxy` (EM27)."""
        self._check_fork()
        if self._closed:
            raise self._refuse(Refused("policy_unavailable"))
        acting = _ACTING.get()
        with self._lock:
            # usage, agent and prompt_score rows count (a run_begin row rides 1:1 with its usage and is never dropped
            # either); agent and prompt_score ride the telemetry queue, so that and the retry batches are counted too
            counted = ("usage", "agent", "prompt_score")
            waiting = sum(1 for _, r in itertools.chain(self._usage, self._telemetry)
                          if isinstance(r, dict) and r.get("kind") in counted) + sum(
                1 for b in self._retry for r in b[2] if isinstance(r, dict) and r.get("kind") in counted)
            if waiting >= USAGE_MAX:
                raise self._refuse(Refused("records_backpressure", 503))
        self._ensure_thread()
        try:
            held = self._bundle(acting)
        except Refused as r:
            degraded = self._degrade(r, body)
            if degraded is None:
                raise
            return degraded
        if target is not None and behind_proxy(target, held.facts.get("proxy_urls")):
            raise self._refuse(Refused("embedded_behind_proxy", 400))
        if target is not None:
            # the host must be a listed provider (profile registry, decided in Rust) or one that cannot leave the
            # machine; otherwise nothing is sent, as the proxy refuses an unsupported upstream
            from context_compiler import provider_profiles
            refusal = provider_profiles.check(target)
            if refusal is not None:
                raise self._refuse(Refused(refusal, 400))
            # capabilities: an excluded provider is refused, naming the deciding level (never routed around)
            from context_compiler import capabilities
            excluded = capabilities.check_provider(target)
            if excluded is not None:
                raise self._refuse(capabilities.refused(excluded))
        now = self._clock()
        self._ensure_lease(held, now)
        group = (acting.user_token, held.workspace)
        hdrs = self._headers(headers, acting)
        request_id = uuid.uuid4().hex
        native = held.runtime.call(request_id, self._wall(), acting.run)  # one run id: turns are counted across calls
        if hasattr(native, "set_client"):  # the run's client (`client=` wins over the adapter's id; resolved in Rust)
            native.set_client(self._run_client, adapter)
        if self._framework and hasattr(native, "set_framework"):
            native.set_framework(self._framework)
        with self._lock:  # the lease is not settled while a call admitted on it is open (I3)
            if self._closed:  # close() began meanwhile: it may already have settled the lease
                closing = True
            else:
                closing = False
                lease_id = held.lease.lease_id if held.lease is not None else None
                if lease_id is not None:
                    self._open[lease_id] = self._open.get(lease_id, 0) + 1
        if closing:
            raise self._refuse(Refused("policy_unavailable"))
        try:
            raw = body.encode("utf-8") if isinstance(body, str) else bytes(body) if isinstance(
                body, (bytes, bytearray, memoryview)) else None
            if raw is None:
                raise self._refuse(Refused("invalid_request", 400))
            pre = native.pre(path, hdrs, raw)
            self._admitted_or_raise(pre, native, held, group, lease_id)
            sent = pre["body"] or raw
            sent = self._compress(held, path, sent, native)
            admit = native.admit(sent)
            self._admitted_or_raise(admit, native, held, group, lease_id)
        except BaseException:
            self._release(lease_id)
            raise
        gc = GovernedCall(self, held, native, admit["body"] or sent, admit.get("wait_ms") or 0, group, lease_id,
                          request_id)
        if acting.exec and acting.run:
            gc._exec_ctx = (acting.run, acting.exec)
        return gc

    def tool_call(self, name: str, *, server: Optional[str] = None, require_acting: bool = False,
                  op_id: Optional[str] = None, attempt: Optional[int] = None, call_id: Optional[str] = None,
                  retry_layer: Optional[str] = None, retry_reason: Optional[str] = None,
                  backoff_ms: Optional[int] = None, label: Optional[str] = None,
                  agent: Optional[str] = None) -> ToolVerdict:
        """May the tool `name` run now? The core's verdict from the bundle held now (grants, the person-and-application
        chain, asset rules, the unregistered-tool policy: the same decision the request and reply gates make), with one
        content-free `tool_decision` record queued for upload under the current run. `server`: the MCP server of a plain
        tool name (the key decided is then `mcp__<server>__<name>`). There is no argument: what a tool is given is
        never seen here.

        Warm path (a live bundle): no network. Cold path: the bundle is fetched first; an async caller checks
        `inline_ok(None)` and runs this in a worker thread when it is False (`tool_call_async` does). Under
        `acting_as(user_token=...)` the person's own bundle decides. Raises `Refused` (`policy_unavailable`,
        `invalid_bundle`, `embedded_not_permitted`, ...) when no verdict can be had: a tool whose verdict cannot be
        computed must not run, so there is no default answer here. `TypeError` for a name that is not text.

        `require_acting`: with no person (`acting_as(user_token=...)`) in scope the check is refused `acting_required`
        (403) before any bundle is fetched, as `wrap(..., require_acting=True)` refuses a model call: the runtime's own
        principal can hold wider rights than the person, so its verdict must not stand in for the person's.

        `verdict.attempt` is the execution handle (embedded_exec.ToolAttempt): a denied tool never starts (one `denied`
        event, an inert handle); an allowed one emits `started` and the caller reports `.succeeded()`, `.failed(exc)`,
        `.cancelled()` or `.timed_out()` (allowed is not succeeded). `op_id` + `attempt` link retries of one logical
        operation, `retry_layer` says which layer retried; `call_id` is the framework's id of this physical call, so two
        hooks that both report it count once. Telemetry never changes the verdict. Invalid `op_id`/`label`: ValueError.

        `agent`: the registered agent making the call (the id given to `connect(agent=...)`); the application's use
        list in the bundle is then narrowed by that agent's list. Default: the agent this runtime connected when it
        connected exactly one named agent, else the application's list. In `observe` the verdict is unchanged and a
        would-deny is carried in the uploaded record; in `enforce` a tool off the list is withheld."""
        if not isinstance(name, str) or (server is not None and not isinstance(server, str)) or (
                agent is not None and not isinstance(agent, str)):
            raise TypeError("name, server and agent must be strings")
        self._check_fork()
        if self._closed:
            raise self._refuse(Refused("policy_unavailable"))
        acting = _ACTING.get()
        if require_acting and not acting.user_token:
            raise self._refuse(Refused("acting_required", 403))
        self._ensure_thread()
        held = self._bundle(acting)
        request_id = uuid.uuid4().hex
        agent = agent if agent is not None else self._default_agent()
        out = held.runtime.tool_execute(request_id, self._wall(), name, acting.run, server, agent)
        if not out.get("ok") or out.get("outcome") not in ("allowed", "withheld"):
            code = str(out.get("error") or "engine_error")
            raise self._refuse(Refused(code, 400 if code == "invalid_request" else 500))
        records = out.get("records") or []
        self._finished(held, (acting.user_token, held.workspace), records, None, None)
        allowed = out["outcome"] == "allowed"
        handle = None
        try:
            from context_compiler import embedded_exec as xe
            key = next((r.get("key") for r in records if isinstance(r, dict) and r.get("kind") == "tool_decision"), name)
            handle = xe.tool_attempt(self, acting, allowed=allowed, policy_request_id=request_id, tool=key,
                                     op_id=op_id, attempt=attempt, call_id=call_id, retry_layer=retry_layer,
                                     retry_reason=retry_reason, backoff_ms=backoff_ms, label=label)
        except ValueError:
            raise  # a bad id or label is the caller's bug (the decision above stands and is already recorded)
        except Exception:  # noqa: BLE001 - telemetry never changes the verdict
            with self._lock:
                self._counts["records_dropped"] += 1
        return ToolVerdict(allowed, str(out.get("reason") or ""), out["outcome"], request_id, handle)

    async def tool_call_async(self, name: str, *, server: Optional[str] = None,
                              require_acting: bool = False, **kw: Any) -> ToolVerdict:
        """`tool_call` for async callers: inline on the warm path, in a worker thread (the context carried, so
        `acting_as` follows) when the bundle must be fetched."""
        if self.inline_ok(None) or (require_acting and not _ACTING.get().user_token):
            return self.tool_call(name, server=server, require_acting=require_acting, **kw)
        import anyio
        ctx = contextvars.copy_context()
        return await anyio.to_thread.run_sync(
            functools.partial(ctx.run, self.tool_call, name, server=server, require_acting=require_acting, **kw))

    # -- execution lifecycle (embedded_exec) --

    exec_privacy = "default"  # `content_off` / `pseudonymised`: labels derived from user data are dropped (C3)

    def set_exec_privacy(self, profile: str) -> None:
        """The privacy profile for execution labels: `default`, `content_off` or `pseudonymised`. `anonymous` is a
        deprecated alias of `pseudonymised` (pseudonymised data is not anonymous, GDPR Art 4(5)): it is accepted, stored
        as `pseudonymised` and warns once per process."""
        from context_compiler import embedded_exec as xe
        self.exec_privacy = xe.privacy_profile(profile)

    def exec_scope(self, type: str, label: Optional[str] = None, *, parent: Optional[str] = None,
                   op_id: Optional[str] = None, attempt: Optional[int] = None, links: Optional[list] = None,
                   retry_layer: Optional[str] = None, retry_reason: Optional[str] = None,
                   backoff_ms: Optional[int] = None, label_from_data: bool = False,
                   exec_id: Optional[str] = None):
        """One execution (`workflow|team|agent|model_call|tool|approval|custom`) as a context manager, sync and async.
        Entering emits `started` and makes it the current execution (a contextvar: it follows `await`, tasks and
        `contextvars.copy_context()` into executor threads); what starts inside has it as primary parent. Leaving emits
        `succeeded`, `failed` (+ `error_class`), `timed_out` or `cancelled` (CancelledError); an exception is never
        success and is never swallowed. With no run in scope the outermost scope mints the root run for everything inside.
        `parent` overrides the current execution; `links` are dependency/handoff ids (not parents). `label` is the logical
        role, written by the developer; `label_from_data=True` marks one derived from user data (dropped under a
        restrictive `exec_privacy`). Bad arguments are a `ValueError` before anything runs."""
        from context_compiler import embedded_exec as xe
        if type not in xe.TYPES:
            raise ValueError(f"type must be one of {xe.TYPES}")
        fields = xe.common_fields(self, label=label, label_from_data=label_from_data, parent=parent, op_id=op_id,
                                  attempt=attempt, links=links, retry_layer=retry_layer, retry_reason=retry_reason,
                                  backoff_ms=backoff_ms)
        return xe.ExecScope(self, type, fields, xe._id("exec_id", exec_id))

    def exec_event(self, type: str, phase: str, *, exec_id: Optional[str] = None, parent: Optional[str] = None,
                   label: Optional[str] = None, op_id: Optional[str] = None, attempt: Optional[int] = None,
                   links: Optional[list] = None, retry_layer: Optional[str] = None, retry_reason: Optional[str] = None,
                   backoff_ms: Optional[int] = None, error: Any = None, duration_ms: Optional[int] = None,
                   request_id: Optional[str] = None, policy_request_id: Optional[str] = None,
                   tool: Optional[str] = None, label_from_data: bool = False) -> Optional[str]:
        """One explicit lifecycle fact (`basis: explicit`) for a boundary the automatic hooks do not see: an approval
        requested / approved / rejected / resumed, a custom step. Returns the `exec_id` used (a new one when not given),
        or the first call's when this physical call (same run, type, `op_id`, `attempt`, `request_id`) was already
        reported by another hook (then nothing is emitted). `error`: an exception or allow-listed class string, mapped
        to `error_class`. Decisions are recorded as unverified: nothing here approves or resumes anything. A telemetry
        failure never raises; bad arguments are a `ValueError`."""
        from context_compiler import embedded_exec as xe
        if type not in xe.TYPES or phase not in xe.PHASES:
            raise ValueError("unknown type or phase")
        fields = xe.common_fields(self, label=label, label_from_data=label_from_data, parent=parent, op_id=op_id,
                                  attempt=attempt, links=links, retry_layer=retry_layer, retry_reason=retry_reason,
                                  backoff_ms=backoff_ms)
        acting = _ACTING.get()
        xe._id("request_id", request_id)
        xe._id("policy_request_id", policy_request_id)
        xe._id("tool", tool)
        eid = xe._id("exec_id", exec_id)
        key = xe.dedup_key(acting.run, type, fields.get("op_id"), fields.get("attempt"), request_id)
        if key is not None and eid is None:
            prior = xe.seen_get(self, key)
            if prior is not None:
                return prior
        eid = eid or xe.new_exec_id()
        if key is not None:
            xe.seen_put(self, key, eid)
        if acting.exec != eid:
            fields.setdefault("parent_exec_id", acting.exec)
        xe.emit(self, acting, {"exec_id": eid, "type": type, "phase": phase, "basis": "explicit",
                               "error_class": xe.error_class(error) if error is not None else None,
                               "duration_ms": xe._count("duration_ms", duration_ms), "request_id": request_id,
                               "policy_request_id": policy_request_id, "tool": tool, **fields})
        return eid

    EXEC_OUTCOMES = ("rejected",)

    def exec_outcome(self, outcome: str, *, exec_id: Optional[str] = None, type: str = "workflow") -> Optional[str]:
        """Report, as the application, how the execution it runs in ended when that differs from a normal return:
        `rejected` = the application stopped it because a human rejected it. Works for every framework (the LangGraph
        helper `embedded_langchain.exec_outcome` finds the outermost workflow itself; here the execution is the one in
        scope, or `exec_id`). One explicit lifecycle fact (`basis: explicit`, phase `rejected`); the run page shows
        "Stopped: rejected (reported by the application)". Nothing is inferred from approvals. Returns the exec id, or
        None when no execution is in scope and none was named (nothing recorded). A bad outcome is a `ValueError`."""
        if outcome not in self.EXEC_OUTCOMES:
            raise ValueError(f"outcome must be one of {self.EXEC_OUTCOMES}")
        eid = exec_id or _ACTING.get().exec
        if eid is None:
            return None
        return self.exec_event(type, outcome, exec_id=eid, parent=None)

    def conversation_id(self, framework: str, thread: str) -> str:
        """The conversation id of a framework's thread id (FM10): `"fw"` + 30 hex, a digest keyed by a key derived from
        this runtime's vault key (Rust, `conversation_id`), so the thread id itself (often an email or a user id) never
        leaves the process. The same on every process of an install that shares `CC_VAULT_KEY`; without one, per
        runtime. Uses the bundle held for the current scope (fetched when none is held: `Refused` when it cannot be
        had). `ValueError` for a thread the core will not digest (empty, over 1 KiB) or a bad framework name;
        `TypeError` for non-text."""
        if not isinstance(framework, str) or not isinstance(thread, str):
            raise TypeError("framework and thread must be strings")
        self._check_fork()
        if self._closed:
            raise self._refuse(Refused("policy_unavailable"))
        conv = self._bundle(_ACTING.get()).runtime.conversation_id(framework, thread)
        if conv is None:
            raise ValueError("this thread id cannot be made a conversation id (empty, over 1 KiB, or a bad framework)")
        return conv

    def record_evaluation(self, checks: dict, *, evaluator: str, version: int, dataset: str,
                          synthetic: bool, run: Optional[str] = None) -> dict:
        """Persist deterministic checks for an owned embedded run; never implies model-judged quality.

        Values are bool or None (unscored). Repeating the same evaluator/version/dataset/run is
        idempotent; changed values conflict. No arguments, outputs or arbitrary reasons are sent.
        Synchronous and explicit: failures raise ControlError; scoring is never silently successful.
        """
        from context_compiler.eval_ingest import validate
        self._check_fork()
        if self._closed:
            raise RuntimeError('runtime is closed')
        acting = _ACTING.get()
        body = validate({'run_id': run or acting.run, 'evaluator': evaluator, 'version': version,
                         'dataset': dataset, 'synthetic': synthetic, 'checks': checks})
        deadline = time.monotonic() + CLOSE_FLUSH_S
        while True:
            self._upload(self._clock())
            try:
                return self._client.evaluation(self._token(self._clock()), acting.user_token, body)
            except ctl.ControlError as error:
                # The source run may still be in the bounded telemetry upload queue.
                if error.code != 'evaluation_source_not_found' or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    def tick(self) -> None:
        """One round of background work: credential refresh, the epoch poll, bundle and lease refreshes, settlements
        and the upload. The background thread calls it every 0.5 s; tests call it directly."""
        self._check_fork()
        now = self._clock()
        try:
            if self._cred.refresh_due(now):
                self._cred.current(self._client, now)
        except ctl.ControlError as e:
            self._error(e.code)
        try:
            self._poll.poll(now, lambda: self._client.epoch(self._token(now), self._poll.host_id))
        except ctl.ControlError as e:
            self._error(e.code)
        self._refresh_bundles(now)
        self._refresh_leases(now)
        self._settle_pending()
        self._upload(now)
        self._heartbeat_agents(now)

    def connect(self, agent: Optional[str] = None) -> dict:
        """Register this runtime's presence; named agents must be registered in application settings.

        Returns effective configuration. The reported version means retrieved, not proof that customer code applied it.
        With background=False, call tick() to keep presence fresh. No prompts or secrets are uploaded.
        """
        if self._closed:
            raise RuntimeError('runtime_closed')
        self._check_fork()
        policy = ec.handle('agent_presence', action='policy', input={})
        if policy.get('ok') is not True:
            raise RuntimeError('presence_core_unavailable')
        self._presence_policy = policy
        config = self.application_config(agent)
        with self._lock:
            previous = self._presence.get(agent, {})
            self._presence[agent] = {'config_version': config['version'],
                'workspace_config_version': config['workspace_config_version'],
                'sequence': previous.get('sequence', 0), 'next': 0}
        self._heartbeat_agents(self._clock(), only=agent, explicit=True)
        self._ensure_thread()
        return config

    def _default_agent(self) -> Optional[str]:
        """The one named agent this runtime connected, or None (none, or several: pass `agent=` per call)."""
        with self._lock:
            named = [a for a in getattr(self, "_presence", {}) if a is not None]
        return named[0] if len(named) == 1 else None

    def skills(self, agent: Optional[str] = None) -> dict:
        """The skills this application's use list delivers (decided on the control plane by the same Rust rule as
        tools): `{mode, versions, skills: [{name, verdict, reason, explanation, delivered, asset_id, description}],
        withheld, would_deny}`. In `enforce` a skill off the list is not returned; in `observe` every skill is returned
        and the ones `enforce` would withhold are flagged `would_deny`. `agent` (default: as `tool_call`) narrows."""
        self._check_fork()
        agent = agent if agent is not None else self._default_agent()
        return self._client.skills(self._token(self._clock()), agent)

    def _note_config_locked(self, facts: dict) -> None:
        """A fresh bundle carries the application's configuration generation: presence reports it, so drift after a
        use-list change clears once the bundle is refreshed (the caller holds the lock)."""
        use = facts.get("use_list") if isinstance(facts, dict) else None
        version = use.get("config_version") if isinstance(use, dict) else None
        if not isinstance(version, int) or isinstance(version, bool) or version <= 0:
            return
        for state in getattr(self, "_presence", {}).values():
            if version > state.get("config_version", 0):
                state["config_version"] = version
                state["next"] = 0

    def set_presence_gate(self, gate: Optional[Callable[[], bool]]) -> None:
        """Let the background loop send agent heartbeats only while `gate()` is true (None: always, the default). For a
        scale-to-zero host (AgentCore Runtime) whose idle process must not keep sending work: it heartbeats while an
        invocation runs, plus the explicit ones (`connect`, `heartbeat`). Telemetry upload and bundle refresh are unaffected."""
        self._presence_gate = gate

    def heartbeat(self, agent: Optional[str] = None) -> bool:
        """Send one heartbeat now for an agent this runtime connected (no earlier than its 30 s pace). Never raises:
        True when one was sent; False when the agent is not connected, not due, or the control plane refused or is away."""
        now = self._clock()
        with self._lock:
            state = getattr(self, '_presence', {}).get(agent)
            if self._closed or state is None or now < state['next']:
                return False
        try:
            self._heartbeat_agents(now, only=agent, explicit=True)
            return True
        except ctl.ControlError:
            return False

    def _heartbeat_agents(self, now: float, *, only=None, explicit=False) -> None:
        if self._closed:
            return
        gate = self._presence_gate
        if not explicit and gate is not None:
            try:
                if not gate():
                    return
            except Exception:  # noqa: BLE001 - a broken gate must not stop the loop: heartbeat as usual
                pass
        with self._lock:
            pending = []
            for agent, state in self._presence.items():
                if (not explicit or agent == only) and now >= state['next']:
                    state['sequence'] += 1
                    state['next'] = now + self._presence_policy['heartbeat_interval_s']
                    body = {'agent': agent, 'instance_id': self._presence_instance, 'sdk_version': _sdk(),
                        'config_version': state['config_version'], 'workspace_config_version': state['workspace_config_version'],
                        'sequence': state['sequence'], 'health': {
                            'open_calls': sum(self._open.values()),
                            'queued_records': len(self._usage) + len(self._telemetry),
                            'retry_batches': len(self._retry),
                            'records_dropped': self._counts['records_dropped'],
                            'records_uploaded': self._counts['records_uploaded']}}
                    pending.append(body)
                    if not explicit and len(pending) >= self._presence_policy['max_heartbeats_per_tick']:
                        break
        for body in pending:
            try:
                self._client.agent_heartbeat(self._token(now), body)
            except ctl.ControlError as error:
                self._error('agent_heartbeat_failed')
                if explicit:
                    raise
                if error.status in (0, 408, 429) or error.status >= 500:
                    break

    def application_config(self, agent: Optional[str] = None) -> dict:
        """Fetch this credential's application and effective agent settings.

        Settings are returned to the application; this method does not execute evaluations.
        Network and authentication failures propagate rather than using another application's defaults.
        """
        self._check_fork()
        return self._client.application(self._token(self._clock()), agent)

    def propose_application(self, framework: str, name: Optional[str] = None) -> dict:
        """Tell the control plane which framework this unregistered credential runs. Records a pending proposal an admin
        approves; registers nothing itself. Raises `ControlError` when the workspace does not allow it."""
        self._check_fork()
        body = {'framework': framework, 'sdk_version': _sdk(), **({'name': name} if name else {})}
        return self._client.propose_application(self._token(self._clock()), body)

    def propose_agent(self, agent: str, framework: Optional[str] = None, *, auto: bool = False) -> dict:
        """Tell the control plane an agent id this application does not list. Records a pending proposal an admin approves;
        registers nothing itself, unless the workspace allows auto registration AND `auto=True` (answered `registered`).
        Returns `{state: registered | pending | dismissed, agent, application_id}`. Raises `ControlError` when refused."""
        self._check_fork()
        body = {'agent': agent, 'sdk_version': _sdk(), **({'framework': framework} if framework else {}), **({'auto': True} if auto else {})}
        return self._client.propose_agent(self._token(self._clock()), body)

    def evaluate(self, run_id: str, items: list, outputs: dict, *, agent: Optional[str] = None) -> dict:
        """Evaluate recorded evidence using this application's saved multi-select policy.

        Flush the run's telemetry before calling. No metrics, judge URLs or keys are accepted from the caller.
        """
        self._check_fork()
        return self._client.evaluate_application(self._token(self._clock()),
            {'run_id': run_id, 'items': items, 'outputs': outputs, **({'agent': agent} if agent is not None else {})})

    def status(self) -> dict:
        """Bundle ages, lease states, queue depths, record counts and the last errors by code. No token, no key."""
        now = self._clock()
        with self._lock:
            bundles = []
            for h in self._held.values():
                lease = None
                if h.lease is not None:
                    lease = {"micros": h.lease.body.get("micros"), "exhausted": h.lease.exhausted,
                             "ttl_left_s": round(max(0.0, h.lease.expires - now), 3),
                             "state": "active" if now < h.lease.expires else "expired"}
                bundles.append({"workspace": h.workspace, "acting_as": h.user_token is not None,
                                "age_s": round(now - h.fetched, 3), "ttl_left_s": round(max(0.0, h.expires - now), 3),
                                "auth_epoch": h.epoch[0], "policy_version": h.epoch[1], "budgeted": h.budgeted,
                                "lease": lease})
            return {"pid": self._pid, "closed": self._closed, "bundles": bundles,
                    "queues": {"usage": len(self._usage), "telemetry": len(self._telemetry),
                               "retry_batches": len(self._retry)},
                    "queue_high_water": dict(self._queue_high_water),
                    **dict(self._counts), "errors": dict(self._errors),
                    "outage_policy": self._outage_mode, "degraded": dict(self._degraded),
                    "inflight": {"records": self._inflight_rows, "batches": self._inflight_batches},
                    "close": dict(self._close_report) if self._close_report else None,
                    "epoch": list(self._poll.value) if self._poll.value else None}

    def close(self) -> None:
        """Stop the background thread and drain, within `close_timeout` (CLOSE_TIMEOUT_S, 10 s, by default) on the
        real monotonic clock: wait for calls still open and for uploads in flight (the background thread's included),
        upload the queues (a failed upload is retried within the bound), then settle each released lease whose
        calls are closed and whose usage was accepted. A lease that is not (or a settlement that fails) is left to
        expire and is charged in full: over-counted, never under.

        close() returns within the bound even when the control plane never answers (the drain runs on a helper thread
        that is abandoned at the bound). Records not delivered by then are counted, never lost silently:
        `records_dropped` / `batches_dropped` rise and `status()["close"]` names them (`records_unsent`,
        `batches_unsent`, `timed_out`); an abandoned in-flight request may still land (over-count, never under)."""
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        self._wake.set()
        timeout = self._close_timeout
        deadline = time.monotonic() + timeout
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=min(1.0, timeout))
        while time.monotonic() < deadline:  # calls still open on other threads add their usage when they close
            with self._lock:
                busy = any(n > 0 for n in self._open.values()) or bool(self._uploading) or self._inflight_rows > 0 \
                    or any(h.granting is not None for h in self._held.values())
            if not busy:
                break
            time.sleep(0.02)
        self._emit_outcomes(final=True)
        with self._lock:
            self._closed = True  # (again, under the lock: begin checks it there before counting a call)
            for h in self._held.values():
                if h.lease is not None:
                    self._to_settle.append((h.lease.lease_id, h.user_token, h.workspace, h.epoch[1]))
                    h.lease = None
                    h.runtime.set_lease(None)  # nothing more is admitted against a lease being settled
        timed_out = False
        drain = None
        try:
            drain = threading.Thread(target=self._drain, args=(deadline,), name="cc-embedded-close", daemon=True)
            drain.start()
        except RuntimeError:  # no new thread at interpreter shutdown: drain here (the deadline loop still bounds it)
            drain = None
            self._drain(deadline)
        if drain is not None:
            drain.join(timeout=max(0.0, deadline - time.monotonic()))
            timed_out = drain.is_alive()
        self._finish_close(timed_out, timeout)
        _LIVE.discard(self)

    def _drain(self, deadline: float) -> None:
        try:
            while True:
                pending = self._usage or self._telemetry or self._retry
                if pending:
                    self._upload(self._clock(), force=True)
                self._settle_after = 0.0
                self._settle_pending()
                with self._lock:
                    left = bool(self._usage or self._telemetry or self._retry or self._to_settle
                                or self._inflight_rows)
                if not left or time.monotonic() >= deadline:
                    break
                time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
        except Exception:  # noqa: BLE001 - whatever is left is counted by _finish_close
            logger.exception("embedded runtime drain failed")

    def _finish_close(self, timed_out: bool, timeout: float) -> None:
        """Count what close() could not deliver (queued, waiting for a retry, or in a request still open)."""
        with self._lock:
            queued = len(self._usage) + len(self._telemetry)
            retry_rows = sum(len(b[2]) for b in self._retry)
            rows = queued + retry_rows + self._inflight_rows
            batches = len(self._retry) + self._inflight_batches + (1 if queued else 0)
            if rows:
                self._counts["records_dropped"] += rows
                self._counts["batches_dropped"] += batches
                self._errors["close_unsent"] = self._errors.get("close_unsent", 0) + 1
            self._drained = True
            self._close_report = {"timed_out": bool(timed_out), "timeout_s": timeout, "records_unsent": rows,
                                  "batches_unsent": batches, "leases_unsettled": len(self._to_settle)}
        if rows:
            logger.warning("embedded runtime closed with %d record(s) in %d batch(es) not delivered (counted in "
                           "records_dropped / batches_dropped)", rows, batches)

    # -- bundles --

    def _key(self, acting: _Acting) -> str:
        """The held-bundle key of `acting`: "" for the runtime's own principal, else an HMAC of the full user token
        under this runtime's random salt (never the token's public id alone, never the token itself)."""
        if not acting.user_token:
            return ""
        return "u:" + hmac.new(self._key_salt, acting.user_token.encode("utf-8"), hashlib.sha256).hexdigest()

    def _bundle(self, acting: _Acting) -> _Held:
        key = self._key(acting)
        now = self._clock()
        with self._lock:
            held = self._held.get(key)
            if held is not None and now < held.expires:
                self._held.move_to_end(key)
                return held
            lock = self._fetch_locks.setdefault(key, threading.Lock())
        with lock:
            with self._lock:  # another thread may have fetched it meanwhile
                held = self._held.get(key)
                if held is not None and self._clock() < held.expires:
                    return held
            if held is not None:
                self._drop(key)
            if self._outage_mode == "allow" and self._clock() < self._outage_until:
                r = Refused("policy_unavailable", 503)  # inside the retry gap of a known outage: no fetch, no wait
                r.definite = False
                raise r
            if not acting.user_token and self._disk is not None:
                loaded = self._load_disk(key)
                if loaded is not None:
                    self._install(loaded)
                    return loaded
            try:
                fresh = self._fetch(key, acting.user_token, acting.user_token_id)
            except Refused as r:
                raise self._refuse(r) from None
            self._install(fresh)
            return fresh

    def _stale(self, held: _Held) -> bool:
        """The last poll is newer than this bundle (or the credential was refused there)."""
        return _older(held.epoch, self._poll.value) or self._poll.denied > self._seen_denied

    def _fetch(self, key: str, user_token: Optional[str], user_token_id: Optional[str]) -> _Held:
        t0 = self._clock()
        try:
            token = self._token(t0)
            if self._keys is None:
                self._fetch_keys()
            own = None if user_token else self.workspace
            # the runtime's own workspace is known before the fetch: its host headers (per-host rate limit)
            prev = self._held.get(key) if own else None
            host = self._client.host_headers(self._host_id(own), prev.epoch[1] if prev else 0) if own else None
            try:
                out = self._client.policy(token, user_token, own, host)
            except ctl.ControlError as e:
                if e.code != "host_conflict" or not own:
                    raise
                self._new_host(own)  # another process used the host id: a new one, and one retry
                out = self._client.policy(token, user_token, own, self._client.host_headers(
                    self._host_id(own), prev.epoch[1] if prev else 0))
        except ctl.ControlError as e:
            self._error(e.code)
            r = Refused(e.code, e.status or 503) if e.code in SERVER_CODES else Refused("policy_unavailable", 503)
            r.definite = e.refused
            raise r from None
        bundle, now_server = out.get("bundle"), out.get("now")
        if not isinstance(bundle, str) or isinstance(now_server, bool) or not isinstance(now_server, int):
            self._error("invalid_answer")
            r = Refused("policy_unavailable", 503)
            r.definite = False
            raise r
        aud = [ctl.token_id(token)] + ([user_token_id] if user_token_id else [])
        rt, ans = ec.open_runtime(bundle, self._keys or [], self._iss or "", aud, self._config, turns=self._turns,
                                  now_server=now_server)
        if rt is None and ans.get("refuse") == "unknown_key" and not self._pinned:
            try:  # a rotated key: fetch the live keys once and verify again
                self._fetch_keys()
                rt, ans = ec.open_runtime(bundle, self._keys or [], self._iss or "", aud, self._config, turns=self._turns,
                                          now_server=now_server)
            except ctl.ControlError as e:
                self._error(e.code)
        if rt is None or not ans.get("ok"):
            self._error(str(ans.get("refuse") or ans.get("error") or "invalid_bundle"))
            raise Refused("invalid_bundle", 503)
        facts = rt.facts() or {}
        if (not user_token and self.workspace and facts.get("workspace") != self.workspace) or not facts:
            self._error("invalid_bundle")
            raise Refused("invalid_bundle", 503)
        ttl = min(int(ans.get("ttl_s") or 0), self._ttl_cap)
        held = _Held(key, bundle, rt, facts, t0, t0 + ttl, t0 + ttl / 2, user_token)
        with self._lock:
            prev = self._held.get(key)
        if _older(held.epoch, self._poll.value) or (prev is not None and _older(held.epoch, prev.epoch)):
            self._error("bundle_older_than_epoch")
            raise Refused("policy_unavailable", 503)
        if not user_token and self._disk is not None:
            self._store_disk(key, bundle, now_server, t0, ttl)
        return held

    def _install(self, held: _Held) -> None:
        with self._lock:
            prev = self._held.get(held.key)
            if prev is not None and prev.lease is not None:
                if prev.workspace == held.workspace and self._clock() < prev.lease.expires:
                    # the same lease: its book (debits so far, and calls of the old bundle still in flight) carries over
                    r = held.runtime.adopt_lease(prev.runtime)
                    if r.get("ok"):
                        held.lease = prev.lease
                if held.lease is None:
                    self._to_settle.append((prev.lease.lease_id, prev.user_token, prev.workspace, prev.epoch[1]))
            if prev is not None and prev.granting is not None and held.lease is None and (
                    prev.workspace == held.workspace):
                # the single-flight grant follows the bundle: calls on the new one wait for it (no second grant)
                held.granting, held.next_grant_at = prev.granting, prev.next_grant_at
            self._held[held.key] = held
            self._held.move_to_end(held.key)
            recovered = self._degraded["since"] is not None
            if not held.user_token:
                self._note_config_locked(held.facts)
            self._seen_denied = self._poll.denied
            while len(self._held) > CACHE_MAX:
                _, old = self._held.popitem(last=False)
                if old.lease is not None:
                    self._to_settle.append((old.lease.lease_id, old.user_token, old.workspace, old.epoch[1]))
        if recovered:
            self._recovered()

    def _drop(self, key: str) -> None:
        with self._lock:
            old = self._held.pop(key, None)
            if old is not None and old.lease is not None:
                self._to_settle.append((old.lease.lease_id, old.user_token, old.workspace, old.epoch[1]))

    def _refresh_bundles(self, now: float) -> None:
        with self._lock:
            held = list(self._held.values())
        denied = self._poll.denied > self._seen_denied
        for h in held:
            if now >= h.expires:
                self._drop(h.key)
                continue
            if not (denied or now >= h.refresh_at or _older(h.epoch, self._poll.value)):
                continue
            try:
                fresh = self._fetch(h.key, h.user_token, ctl.token_id(h.user_token) if h.user_token else None)
            except Refused as r:
                if r.definite:  # refused (revoked token, removed member, placement off, a bundle that does not
                    self._drop(h.key)  # verify or is older than the epoch): dropped at once
                continue  # an outage: kept until it expires
            self._install(fresh)

    # -- leases --

    def _ensure_lease(self, held: _Held, now: float, wait: float = LEASE_WAIT_S) -> None:
        """`wait`: how long a call waits for a grant already in flight (the tick passes 0: it never waits)."""
        if not held.budgeted:
            return
        lease = held.lease
        if lease is not None and now >= lease.expires:
            held.runtime.set_lease(None)
            held.lease = None
            with self._lock:  # an expired lease is charged in full; a settlement within 24 h corrects it
                self._to_settle.append((lease.lease_id, held.user_token, held.workspace, held.epoch[1]))
        if held.lease is None:
            self._grant_once(held, now, wait)

    def _grant_once(self, held: _Held, now: float, wait: float) -> None:
        """One grant in flight per held bundle (I4): the first caller grants (when `next_grant_at` allows); a caller
        that finds a grant in flight waits up to `wait` seconds for it instead of refusing (the tick thread never
        waits). No two grants for one bundle at once, whichever threads ask."""
        with self._lock:
            ev = held.granting
            mine = ev is None and now >= held.next_grant_at
            if mine:
                ev = held.granting = threading.Event()
        if mine:
            try:
                self._grant(held, now)
            finally:
                with self._lock:  # (also on a newer bundle the grant was carried to)
                    for h in [held, *self._held.values()]:
                        if h.granting is ev:
                            h.granting = None
                ev.set()
        elif ev is not None and wait > 0:
            ev.wait(wait)

    def _grant(self, held: _Held, now: float) -> None:
        held.next_grant_at = now + GRANT_RETRY_S
        try:
            token = self._token(now)
            out = self._client.lease(token, held.user_token, self._host(held), "grant")
        except ctl.ControlError as e:
            self._error(e.code)
            if e.code == "host_conflict":
                self._new_host(held.workspace)
            else:  # the next grant waits for the control plane's Retry-After when it named a longer one
                held.next_grant_at = now + max(GRANT_RETRY_S, e.retry_after or 0.0)
            return
        raw, now_server = out.get("lease"), out.get("now")
        if raw is None:
            self._error(str(out.get("reason") or "no_lease"))
            return
        aud = [ctl.token_id(token)] + ([ctl.token_id(held.user_token)] if held.user_token else [])
        expect = {"kind": "lease", "iss": self._iss or "", "aud": aud}
        if isinstance(now_server, int) and not isinstance(now_server, bool):
            expect["now_server"] = now_server
        v = ec.runtime_verify(token=raw, keys=self._keys or [], expect=expect)
        payload = v.get("payload") if v.get("ok") else None
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = None
        if not isinstance(payload, dict) or payload.get("workspace") != held.workspace \
                or not isinstance(payload.get("lease_id"), str) or not all(k in payload for k in LEASE_FIELDS):
            self._error("invalid_lease" if v.get("ok") else str(v.get("refuse") or v.get("error") or "invalid_lease"))
            return
        body = {k: payload[k] for k in LEASE_FIELDS}
        with self._lock:
            if self._closed:  # granted while close() ran: never installed, settled with the rest
                self._to_settle.append((payload["lease_id"], held.user_token, held.workspace, held.epoch[1]))
                return
        if not held.runtime.set_lease(body).get("ok"):
            self._error("invalid_lease")
            return
        ttl = int(v.get("ttl_s") or 0)
        old = held.lease
        held.lease = _Lease(payload["lease_id"], body, now + ttl, now + ttl / 2, bool(body.get("exhausted")))
        if old is not None and old.lease_id != held.lease.lease_id:
            with self._lock:
                self._to_settle.append((old.lease_id, held.user_token, held.workspace, held.epoch[1]))
        with self._lock:  # a newer bundle replaced this one while the grant was in flight: it takes the lease over
            cur = self._held.get(held.key)
            if cur is not None and cur is not held and cur.lease is None and cur.workspace == held.workspace and (
                    cur.runtime.adopt_lease(held.runtime).get("ok")):
                cur.lease = held.lease

    def _refresh_leases(self, now: float) -> None:
        with self._lock:
            held = list(self._held.values())
        for h in held:
            if not h.budgeted:
                continue
            lease = h.lease
            due = lease is None or now >= lease.refresh_at
            if lease is not None and not due and not lease.exhausted:
                st = h.runtime.lease_status(self._wall())
                due = bool((st.get("verdict") or {}).get("refresh"))
            if not due or now < h.next_grant_at:
                continue
            if lease is None or now >= lease.expires:
                self._ensure_lease(h, now, 0.0)  # the tick never waits on another thread's grant
            else:
                self._grant_once(h, now, 0.0)

    def _unsent_leases(self) -> set:
        """Lease ids named by usage not yet accepted by the control plane (queued or waiting in a retry batch)."""
        with self._lock:
            ids = {r.get("lease_id") for _, r in self._usage} | set(self._uploading)
            for b in self._retry:
                if b[3]:
                    ids.update(r.get("lease_id") for r in b[2] if isinstance(r, dict) and r.get("kind") == "usage")
        ids.discard(None)
        return ids

    def _settle_pending(self) -> None:
        """Settle released leases, each only once the usage naming it has been accepted: settling drops the lease's
        unused reservation, so usage still queued would be counted nowhere (another host or a proxy replica could
        spend it again). The usage is sent first; a lease whose usage cannot be sent stays unsettled (it expires and
        is charged in full, then a later settlement within 24 h corrects it: over-count, never under)."""
        with self._lock:
            todo, self._to_settle = self._to_settle, []
            # a lease whose usage the control plane refused is never settled: it expires and is charged in full
            todo = [t for t in todo if t[0] not in self._unsettleable]
        if not todo:
            return
        unsent = self._unsent_leases()
        if unsent & {t[0] for t in todo}:
            now = self._clock()
            if now >= self._upload_after:
                self._upload(now, force=True)
            unsent = self._unsent_leases()
        with self._lock:  # and never while a call admitted on it is still open (its usage is still to come)
            busy = unsent | {k for k, n in self._open.items() if n > 0}
            todo = [t for t in todo if t[0] not in self._unsettleable]  # (the upload above may have refused usage)
        later = [t for t in todo if t[0] in busy]
        todo = [t for t in todo if t[0] not in busy]
        now = self._clock()
        if todo and now < self._settle_after:
            later, todo = later + todo, []
        if later:
            with self._lock:
                self._to_settle = later + self._to_settle
        if not todo:
            return
        try:
            token = self._token(now)
        except ctl.ControlError as e:
            self._error(e.code)
            with self._lock:
                self._to_settle = todo + self._to_settle
            return
        for i, (lease_id, user_token, workspace, version) in enumerate(todo):
            try:
                self._client.lease(token, user_token, self._client.host_headers(self._host_id(workspace), version),
                                   "settle", lease_id)
            except ctl.ControlError as e:
                self._error(e.code)
                if not e.refused:  # an outage: retried later (backed off); a refusal stands (charged in full)
                    with self._lock:
                        self._to_settle = list(todo[i:]) + self._to_settle
                        self._settle_failures += 1
                        backoff = min(30.0, 2.0 ** self._settle_failures) * random.uniform(0.8, 1.2)
                        self._settle_after = now + max(backoff, e.retry_after or 0.0)
                    return
                continue
            self._settle_failures = 0

    def _release(self, lease_id: Optional[str]) -> None:
        """A call admitted on `lease_id` closed (or never got past admission)."""
        if lease_id is None:
            return
        with self._lock:
            n = self._open.get(lease_id, 0) - 1
            if n > 0:
                self._open[lease_id] = n
            else:
                self._open.pop(lease_id, None)

    # -- records --

    def _finished(self, held: _Held, group: tuple, records: list, lease_id: Optional[str],
                  outcome: Optional[str]) -> None:
        """Queue a call's (or a tool decision's) records. `outcome`: counted per minute (None: not a call)."""
        with self._lock:
            if self._drained:  # close() has finished: nothing queued now would ever be sent, so it is counted
                self._counts["records_dropped"] += sum(1 for r in records if isinstance(r, dict))
                return
            self._versions[group] = held.epoch[1]
            for r in records:
                if not isinstance(r, dict):
                    continue
                if r.get("kind") in ("usage", "run_begin"):  # a run's client rides ahead of its usage, never dropped
                    if r.get("kind") == "usage" and lease_id is not None and "lease_id" not in r:
                        r = {**r, "lease_id": lease_id}
                    self._usage.append((group, r))
                    self._queue_high_water["usage"] = max(self._queue_high_water["usage"], len(self._usage))
                else:
                    if len(self._telemetry) >= TELEMETRY_MAX:
                        self._telemetry.popleft()
                        self._counts["records_dropped"] += 1
                    self._telemetry.append((group, r))
                    self._queue_high_water["telemetry"] = max(self._queue_high_water["telemetry"], len(self._telemetry))
            if outcome is not None:
                self._count_outcome(group, outcome)
            full = len(self._usage) + len(self._telemetry) >= UPLOAD_BATCH_ROWS
        if full:
            self._wake.set()

    def _count_outcome(self, group: tuple, outcome: str) -> None:
        label = "".join(c for c in outcome.lower() if c.isalpha() or c == "_")[:27] or "other"
        minute = int(self._wall()) // 60
        per = self._outcomes.setdefault(group, {}).setdefault(minute, {})
        per[label] = per.get(label, 0) + 1

    def _emit_outcomes(self, final: bool = False) -> None:
        now_min = int(self._wall()) // 60
        with self._lock:
            for group, minutes in list(self._outcomes.items()):
                for minute in sorted(minutes):
                    if final or minute < now_min:
                        counts = minutes.pop(minute)
                        if len(self._telemetry) >= TELEMETRY_MAX:
                            self._telemetry.popleft()
                            self._counts["records_dropped"] += 1
                        self._telemetry.append((group, {"kind": "outcomes", "minute": minute, "counts": counts}))
                        self._queue_high_water["telemetry"] = max(self._queue_high_water["telemetry"], len(self._telemetry))
                if not minutes:
                    del self._outcomes[group]

    def _upload(self, now: float, force: bool = False) -> None:
        with self._lock:
            pending = len(self._usage) + len(self._telemetry)
            due = force or (pending and (pending >= UPLOAD_BATCH_ROWS or now - self._last_upload >= UPLOAD_EVERY_S))
            if not (due or self._retry) or (not force and now < self._upload_after):
                return
        self._emit_outcomes()
        with self._lock:
            batches, self._retry = self._retry, []
            items = list(self._usage) + list(self._telemetry)
            self._usage.clear()
            self._telemetry.clear()
            self._last_upload = now
            # what this call now holds is in neither queue: close() waits for it, and counts it if it is lost
            n_rows = sum(len(b[2]) for b in batches) + len(items)
            self._inflight_rows += n_rows
        try:
            self._send_taken(now, batches, items)
        finally:
            with self._lock:
                self._inflight_rows -= n_rows

    def _send_taken(self, now: float, batches: list, items: list) -> None:
        """Batch and send what `_upload` took; batches not sent go back to the retry list."""
        grouped: "OrderedDict[tuple, list]" = OrderedDict()
        for group, rec in items:
            grouped.setdefault(group, []).append(rec)
        for group, recs in grouped.items():
            version = self._bundle_version(group, take=True)
            batch: list = []
            size = 2
            for rec in recs:
                n = len(json.dumps(rec, separators=(",", ":"))) + 1
                if batch and (len(batch) >= UPLOAD_BATCH_ROWS or size + n > UPLOAD_BATCH_BYTES):
                    batches.append(self._batch(group, batch, version))
                    batch, size = [], 2
                batch.append(rec)
                size += n
            if batch:
                batches.append(self._batch(group, batch, version))
        with self._lock:
            self._inflight_batches += len(batches)
        n_batches = len(batches)
        inflight = [r.get("lease_id") for b in batches for r in b[2]
                    if isinstance(r, dict) and r.get("kind") == "usage" and r.get("lease_id")]
        with self._lock:  # usage on its way is not yet accepted: its leases are not settled meanwhile
            for lid in inflight:
                self._uploading[lid] = self._uploading.get(lid, 0) + 1
        failed: list = []
        try:
            try:
                token = self._token(now)
            except ctl.ControlError as e:
                self._error(e.code)
                token, failed = None, batches
            todo = list(batches) if token else []
            while todo:
                b = todo.pop(0)
                group, key, recs, _usage, version = b
                try:
                    gz = gzip.compress(json.dumps(recs, separators=(",", ":")).encode("utf-8"))
                    hid = self._host_id(group[1])
                    out = self._client.records(token, group[0], self._client.host_headers(hid, version), key, gz,
                                               sign=self._signature(token, hid, key, recs))
                    self._batch_seq.pop(key, None)
                except ctl.ControlError as e:
                    self._error(e.code)
                    if e.status == 413:
                        self._release_seq(group[1], key)  # never seen by the control plane: its number is given back
                    if e.code == "host_conflict":
                        self._new_host(group[1])
                    elif e.status == 413 and len(recs) > 1:
                        # too large for the control plane (a smaller server limit than ours, a proxy in between): the
                        # records are good, the batch is the wrong size. Halve it and send the halves now, each with
                        # its own idempotency key (the refused one was never claimed); one record alone that is still
                        # too large falls through to the definite no below.
                        mid = len(recs) // 2
                        halves = [self._batch(group, recs[:mid], version), self._batch(group, recs[mid:], version)]
                        n_batches += 1
                        with self._lock:
                            self._inflight_batches += 1
                        todo[:0] = halves
                        continue
                    elif e.refused and not (e.status == 401 and not group[0]):
                        # a definite no for this batch (a revoked person's token, 403, a malformed batch, ...):
                        # dropped and counted, never retried, and it never holds up the other batches (I1). The
                        # runtime's own credential refused 401 is an outage instead (a rotation, a brief lapse): kept
                        # and retried with backoff, bounded by the usage queue's backpressure.
                        self._poisoned(recs)
                        continue
                    failed.append(b)  # an outage (no answer, 5xx, 408, 429): this batch and the rest wait
                    failed.extend(todo)
                    with self._lock:
                        self._upload_failures += 1
                        backoff = min(60.0, 2.0 ** self._upload_failures) * random.uniform(0.8, 1.2)
                        self._upload_after = now + max(backoff, e.retry_after or 0.0)
                    break
                self._upload_failures = 0
                lost = set()
                for r in out.get("refusals") or ():
                    self._error(str((r or {}).get("code") or "refused"))
                    i = (r or {}).get("index") if isinstance(r, dict) else None
                    rec = recs[i] if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(recs) else None
                    if isinstance(rec, dict) and rec.get("kind") == "usage" and rec.get("lease_id"):
                        lost.add(rec["lease_id"])
                if lost:  # usage refused record by record: never release a reservation for unrecorded spend
                    with self._lock:
                        self._unsettleable.update(lost)
                self._counts["records_refused"] += int(out.get("refused") or 0)
                self._counts["records_uploaded"] += int(out.get("accepted") or 0)
        finally:
            with self._lock:
                self._inflight_batches -= n_batches
                self._retry = failed + self._retry
                for lid in inflight:
                    n = self._uploading.get(lid, 0) - 1
                    if n > 0:
                        self._uploading[lid] = n
                    else:
                        self._uploading.pop(lid, None)

    def _poisoned(self, recs: list) -> None:
        """A batch the control plane will never take: counted and dropped. The leases its usage names are never
        settled (settling would release spend that was never recorded): they expire and are charged in full."""
        with self._lock:
            self._counts["records_refused"] += len(recs)
            self._counts["batches_dropped"] += 1
            self._unsettleable.update(r.get("lease_id") for r in recs
                                      if isinstance(r, dict) and r.get("kind") == "usage" and r.get("lease_id"))

    @staticmethod
    def _batch(group: tuple, recs: list, version: int) -> tuple:
        return group, uuid.uuid4().hex, recs, any(r.get("kind") == "usage" for r in recs), version

    # -- helpers --

    def _token(self, now: float) -> str:
        return self._cred.current(self._client, now)

    def _fetch_keys(self) -> None:
        out = self._client.keys()
        keys, iss = out.get("keys"), out.get("iss")
        if not isinstance(keys, list) or not keys or not isinstance(iss, str):
            raise ctl.ControlError("invalid_answer", 200)
        self._keys = [{"kid": k.get("kid"), "public": k.get("public")} for k in keys if isinstance(k, dict)]
        if self._iss is None:
            self._iss = iss

    def _bundle_version(self, group: tuple, take: bool = False) -> int:
        """The policy version of the bundle a record group's records came from (`X-CC-Bundle-Version`); for a group
        with no admitted call (refusal counts only), the newest held bundle of its workspace; else 0. `take`: forget
        the group's entry (its records are being batched; the batch keeps the version across retries)."""
        with self._lock:
            v = self._versions.pop(group, None) if take else self._versions.get(group)
            if v is None:
                v = max((h.epoch[1] for h in self._held.values() if h.workspace == group[1]), default=0)
            return int(v)

    def _signature(self, token: str, host_id: str, key: str, recs: list) -> Optional[tuple]:
        """`(sequence number, signature)` of one batch (Rust signs: `cc-embed` signing), or None when the core cannot sign (the
        batch then goes unsigned and the control plane labels it so). A retry of a batch keeps its number."""
        with self._lock:
            seq = self._batch_seq.get(key)
            if seq is None:
                seq = self._seq[host_id] = self._seq.get(host_id, 0) + 1
                self._batch_seq[key] = seq
        out = ec.handle("batch_sign", token=token, host_id=host_id, seq=seq, batch=recs)
        sig = out.get("signature") if isinstance(out, dict) and out.get("ok") is True else None
        return (seq, sig) if isinstance(sig, str) else None

    def _release_seq(self, workspace: str, key: str) -> None:
        """Give back the number of a batch the control plane refused for size before it saw it (it is split and each half
        gets its own), so the sequence on the wire has no hole."""
        with self._lock:
            seq = self._batch_seq.pop(key, None)
            hid = self._host_id(workspace)
            if seq is not None and self._seq.get(hid) == seq:
                self._seq[hid] = seq - 1

    def _host_id(self, workspace: str) -> str:
        with self._lock:
            hid = self._hosts.get(workspace)
            if hid is None:
                hid = self._hosts[workspace] = secrets.token_urlsafe(18)  # 24 chars of [A-Za-z0-9_-]
            return hid

    def _new_host(self, workspace: str) -> None:
        with self._lock:
            self._hosts.pop(workspace, None)

    def _host(self, held: _Held) -> dict:
        return self._client.host_headers(self._host_id(held.workspace), held.epoch[1])

    def _headers(self, headers: Any, acting: _Acting) -> list:
        pairs = list(headers.items()) if isinstance(headers, dict) else list(headers or ())
        if acting.project and not any(str(k).lower() == "x-cc-project" for k, _ in pairs):
            pairs.append(("X-CC-Project", acting.project))
        if acting.conversation and not any(
                str(k).lower() == "x-cc-conversation" and v == acting.conversation for k, v in pairs):
            # added next to an application header that differs: the core sees two conversations and refuses
            # `invalid_conversation` (the scope never overrides what the application sent, and never hides it)
            pairs.append(("X-CC-Conversation", acting.conversation))
        return pairs

    def _compress(self, held: _Held, path: str, body: bytes, native: Any = None) -> bytes:
        family = _compress_family(path)
        if family is None:
            return body
        level = held.facts.get("compression_level")
        if level not in self._compressors:
            self._compressors[level] = self._compressor(level)
        fn = self._compressors[level]
        if fn is None:
            return body
        families = getattr(fn, "families", ("anthropic",))  # a host compressor takes Anthropic bodies only
        if family not in families:
            return body
        try:
            if families == ("anthropic",):
                out = fn(body)
            elif getattr(fn, "takes_budgets", False):
                out = fn(body, family=family, workspace=held.workspace, budgets=held.facts.get("context_budgets"))
            else:
                out = fn(body, family=family, workspace=held.workspace)
        except Exception as e:  # noqa: BLE001 - compression is not a decision
            logger.warning("embedded compression skipped: %s", type(e).__name__)
            return body
        take = getattr(fn, "take_stats", None)
        if native is not None and take is not None and hasattr(native, "note_compression"):
            try:
                stats = take()
                if stats:
                    native.note_compression(json.dumps(stats))  # the Rust call turns it into steps (never raises)
            except Exception as e:  # noqa: BLE001 - trace facts are not a decision
                logger.warning("embedded compression facts skipped: %s", type(e).__name__)
        return out if isinstance(out, (bytes, bytearray)) else body

    def _admitted_or_raise(self, ans: dict, native: Any, held: _Held, group: tuple, lease_id: Optional[str]) -> None:
        if ans.get("ok") and ans.get("action") == "forward" and ans.get("refuse") is None:
            return
        ref = ans.get("refuse") if isinstance(ans.get("refuse"), dict) else {}
        code = str(ref.get("code") or ans.get("code") or ans.get("error") or "engine_error")
        status = ref.get("status") if isinstance(ref.get("status"), int) else 500
        closed = native.close()  # the refusal's own decision record (as the proxy records it)
        self._finished(held, group, closed.get("records") or [], lease_id, code)
        raise self._refuse(Refused(code, status, ref.get("body"), ref.get("headers"),
                                   str(ref.get("component") or "embedded")), counted=True)

    def set_outage_policy(self, mode: str) -> None:
        """What a MODEL call does when the control plane cannot be reached and no live bundle is held: `block` (default
        for a Runtime; the call is refused `policy_unavailable`) or `allow` (the call goes through ungoverned, counted in
        `status()["degraded"]`; tool checks and every definite refusal, such as a revoked credential or an invalid
        bundle, still block). Autowire sets it from `CC_AUTOWIRE_ON_OUTAGE`."""
        if mode not in ("allow", "block"):
            raise ValueError("the outage policy is allow or block")
        self._outage_mode = mode

    def outage_policy(self) -> str:
        return self._outage_mode

    def _degrade(self, r: Refused, body: Any) -> Optional[DegradedCall]:
        """A `DegradedCall` when `r` is an OUTAGE (not a definite refusal) and the policy is `allow`, else None."""
        if self._outage_mode != "allow" or r.definite:  # a definite refusal (revoked credential, invalid bundle...) always blocks
            return None
        raw = body.encode("utf-8") if isinstance(body, str) else bytes(body) if isinstance(
            body, (bytes, bytearray, memoryview)) else None
        if raw is None or self._closed:
            return None
        now = self._clock()
        with self._lock:
            d = self._degraded
            if d["since"] is None:
                d["since"], d["episodes"] = self._wall(), d["episodes"] + 1
                first = True
            else:
                first = False
            d["calls"] += 1
            d["pending"] += 1
            d["last"] = self._wall()
            self._outage_until = now + OUTAGE_RETRY_S
        if first:
            logger.warning("context_compiler: the control plane is unreachable; model calls go through UNGOVERNED "
                           "(CC_AUTOWIRE_ON_OUTAGE=allow) until it answers again; set it to `block` to refuse them instead")
        return DegradedCall(self, raw, uuid.uuid4().hex)

    def _recovered(self) -> None:
        """A bundle was fetched after an outage: governed calls resume. The episode is logged with its size and queued as one
        `degraded:` execution marker when a run is in scope (an event needs its root run)."""
        with self._lock:
            d = self._degraded
            n, d["pending"], d["since"] = d["pending"], 0, None
            d["recovered"] += 1
            self._outage_until = 0.0
        logger.warning("context_compiler: the control plane answers again; governed calls resume (%d call(s) went through "
                       "ungoverned during the outage)", n)
        try:
            # with no run in scope the marker would be dropped (an event needs its root run): it gets one of its own
            with (contextlib.nullcontext() if _ACTING.get().run else self.acting_as(run="run_" + uuid.uuid4().hex)):
                self.exec_event("custom", "failed", label="degraded:control_plane_outage", error="other")
        except Exception:  # noqa: BLE001 - a marker never changes what the application does
            pass

    def _refuse(self, r: Refused, counted: bool = False) -> Refused:
        self._error(r.code)
        if not counted:
            with self._lock:
                self._count_outcome((None, self.workspace or ""), r.code)
        return r

    def _error(self, code: str) -> None:
        with self._lock:
            self._errors[code] = self._errors.get(code, 0) + 1

    def _ensure_thread(self) -> None:
        if not self._background or self._closed:
            return
        t = self._thread
        if t is not None and t.is_alive():
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            ref = weakref.ref(self)
            stop, wake = self._stop, self._wake

            def loop() -> None:
                while not stop.is_set():
                    wake.wait(TICK_S)
                    wake.clear()
                    rt = ref()
                    if rt is None or stop.is_set():
                        return
                    try:
                        rt.tick()
                    except Exception:  # noqa: BLE001 - the thread never dies on one bad round
                        logger.exception("embedded runtime tick failed")
                    del rt

            self._thread = threading.Thread(target=loop, name="cc-embedded-runtime", daemon=True)
            self._thread.start()

    # -- disk cache (EM12) --

    def _disk_path(self, key: str) -> Optional[Path]:
        if self._disk is None:
            return None
        tid = self._cred.key
        name = hashlib.sha256(f"{self._base}\n{tid}\n{self.workspace or ''}\n{key}".encode()).hexdigest()[:40]
        return self._disk / f"bundle-{name}.json"

    def _store_disk(self, key: str, bundle: str, now_server: int, fetched: float, ttl: int) -> None:
        path = self._disk_path(key)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not _restrict(path.parent, True):  # owner-only or not at all (fail closed)
                self._error("disk_cache_acl")
                return
            data = json.dumps({"v": 1, "bundle": bundle, "now_server": now_server, "fetched_mono": fetched,
                               "fetched_wall": self._wall() - (self._clock() - fetched), "ttl_s": ttl})
            tmp = path.with_name(path.name + f".{os.getpid()}.{secrets.token_hex(4)}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data.encode("utf-8"))
            if not _restrict(tmp, False):
                tmp.unlink(missing_ok=True)
                self._error("disk_cache_acl")
                return
            os.replace(tmp, path)
        except OSError as e:
            self._error("disk_cache_unwritable")
            logger.warning("runtime bundle not cached: %s", type(e).__name__)

    def _load_disk(self, key: str) -> Optional[_Held]:
        """A cached bundle, re-verified (signature, issuer, audience, the iat window at fetch) and still within its
        fetch-time bound on this boot's monotonic clock; else None (the file is ignored)."""
        path = self._disk_path(key)
        if path is None:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return None
        if not isinstance(data, dict) or data.get("v") != 1:
            return None
        bundle, now_server = data.get("bundle"), data.get("now_server")
        fetched, fetched_wall, ttl_stored = data.get("fetched_mono"), data.get("fetched_wall"), data.get("ttl_s")
        if not isinstance(bundle, str) or not isinstance(now_server, int) or isinstance(now_server, bool) \
                or not all(isinstance(x, (int, float)) and not isinstance(x, bool)
                           for x in (fetched, fetched_wall, ttl_stored)):
            return None
        now, wall = self._clock(), self._wall()
        # same boot and a consistent wall clock (a check that can only refuse, never extend)
        if now < fetched or abs((wall - fetched_wall) - (now - fetched)) > DISK_SLACK_S:
            return None
        try:
            token = self._token(now)
        except ctl.ControlError as e:
            self._error(e.code)
            return None
        if self._keys is None:
            return None
        rt, ans = ec.open_runtime(bundle, self._keys, self._iss or "", [ctl.token_id(token)], self._config, turns=self._turns,
                                  now_server=now_server)
        if rt is None or not ans.get("ok"):
            return None
        ttl = min(int(ans.get("ttl_s") or 0), int(ttl_stored), self._ttl_cap)
        if now >= fetched + ttl:
            return None
        facts = rt.facts() or {}
        if not facts or (self.workspace and facts.get("workspace") != self.workspace):
            return None
        held = _Held(key, bundle, rt, facts, float(fetched), fetched + ttl, fetched + ttl / 2)
        return None if self._stale(held) else held
