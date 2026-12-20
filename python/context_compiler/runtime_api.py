"""C3 R3 embedded SDK control plane (plan 2026-10-22-c3-r3-embedded-sdk, EM8-EM18, EM28, EM29): the `/api/runtime/*`
routes an embedded host calls. Registered by dashboard/server.py with one call (`register_routes`); I/O only. The bundle
is cc-embed's (`bundle_compile`), the signature cc-identity contract 4's (`runtime_sign`), the record check cc-embed's
(`ingest_check`), the lease size cc-embed's and the prices cc-rules' (runtime_store); this module reads the facts, calls
them and stores what they accept.

Where the routes live: the dashboard process, in shared mode only (local mode answers 404 `runtime_shared_only`). They
are not dashboard-session routes: `ROUTE_PERMISSIONS` lists them as `runtime` (access.AccessControl passes them to the
handler, like `public`), and every handler but `GET /api/runtime/keys` authenticates the caller's AQ token itself with
the proxy's resolver (`identity.WorkspaceTokenResolver`: `ccwt_` user and service principal tokens from `Authorization:
Bearer`, `X-API-Key` or `X-CC-Token`; failure limiter per address; refusals counted in `cc_auth_events`). The resolver
does not cache (it reads the token row on every request), so a revoked token is refused at once. `ROUTE_SCOPES` lists
them as `workspace`: the scope guard needs a dashboard principal and has none here, so the workspace is decided by the
handler from the credential (below), never from a header.

Routes (answers are JSON; every refusal is `{"error": <fixed code>}` and never echoes input):

- `GET /api/runtime/keys` (no credential; 60 per minute per address): `{"iss", "keys": [{"kid", "public"}]}`, the
  Ed25519 public keys hosts verify bundles and leases with (`agentqila login` pins them).
- `GET /api/runtime/policy[?workspace=]` (60 per minute per credential and host): `{"bundle", "now"}`, a signed bundle for the
  caller's chain. Without `X-CC-User-Token` the chain is `[the credential's principal]` in the credential's workspace;
  with it (exactly one, a person's own `ccwt_` token) the chain is `[person, runtime principal]` in the person's
  workspace, and the runtime principal must be a member of it (403 `workspace_not_permitted`). `?workspace=` naming
  any other workspace is 403 `workspace_not_permitted`. The org is the workspace row's, never the request's. The bundle's
  audience is exactly the credential's token id (and the person's token id under acting_as). Placement `proxy_only`
  is 403 `embedded_not_permitted`; a bundle over 512 KiB is 413 `bundle_too_large`.
- `GET /api/runtime/epoch` (20 per minute): `{"auth_epoch", "policy_version", "now"}`, read exactly as the bundle's
  `auth_epoch` and `policy_version` are (`cc_auth_meta.epoch`, the catalog hierarchy version). Every change to what a
  bundle holds moves one of them, so a host's poll sees it: catalog writes (tools, projects, memberships, bindings)
  move the version; credential, placement, guard rule and setting, budget and proxy URL writes bump the epoch in their
  transaction; cc.config.json's rules and the proxy settings read from the environment are kept as digests in
  `cc_runtime_meta` (`runtime_store.sync_digest`): the rules' digest is compared on every policy and epoch request,
  the environment's when the dashboard starts, and a change bumps the epoch. One poll per credential and process is
  the expected load (the limit is 20 per minute per credential and host, 2,000 per credential).
- `POST /api/runtime/lease` (600 per minute): `{"op": "grant"}` -> `{"lease": <signed token> | null, "reason":
  "granted" | "budget_exhausted" | "budget_unavailable" (a transient 0 lease: other leases hold what remains) |
  "no_budget", "now"}` (one lease per held bundle); `{"op": "settle", "lease_id"}` -> the lease's state. Needs the
  host headers. A settlement refused `lease_settlement_late` still commits the expiry it applied (409).
- `POST /api/runtime/records` (600 per minute): a JSON array of records (gzip or identity, at most 1 MiB either way)
  with `Idempotency-Key`; `{"accepted", "refused", "refusals": [{"index", "code"}]}`. A replayed key answers the first
  upload's counts with `"replayed": true` and writes nothing. Records are checked by `ingest_check` against the facts
  the credentials proved (with `X-CC-User-Token`, the person's chain too), then by the server: a project or run of
  another workspace and fields the tables cannot hold are refused; every refusal is counted per minute in
  `cc_auth_events`. Accepted rows go to the existing tables in the upload's transaction: runs (`cc_runs`, attribution
  in `cc_run_workspaces` / `cc_run_projects`), usage (`runtime_store.charge_usage`: priced by the server, charged
  once per (workspace, request_id); then `cc_llm_usage` and the run's totals, so the cost page's ledger and usage
  agree), trace steps and decision summaries (`cc_trace_steps`), tool access (`cc_tool_access_decisions`,
  `cc_tool_access_minutes`), guard and moderation events (`cc_guard_events`), budget events (`cc_budget_events`),
  host outcome counts (`cc_auth_events`, as `host_<label>`, apart from the server's own outcomes). Run and request ids are UUIDs derived from `ws:<workspace>/<id>`, so a host
  never writes into another workspace's run or request.

Host headers (policy optional, lease and records required): `X-CC-Host` (host id, `[A-Za-z0-9_-]{8,64}`, random per
process and workspace), `X-CC-SDK` (`python/<version>` | `node/<version>`), `X-CC-Core-Build`, `X-CC-Bundle-Version`.

Signing key (EM9): `CC_RUNTIME_SIGNING_KEY` holds one or two references (comma-separated; the first signs, all are
published): `env:CC_RUNTIME_KEY_<NAME>` or `file:<path inside CC_RUNTIME_SECRETS_DIR>`, each a base64 32-byte seed
(`agentqila runtime-key init`). Missing, unreadable or weak (not 32 bytes, fewer than 16 distinct byte values)
-> every runtime route answers 503 `runtime_not_configured` (fail closed). `CC_RUNTIME_ISSUER` names the install
(`iss`, default `inst_default`).

Rate limits (EM29) are per minute and per credential token id (policy and epoch: per credential and host, the
`X-CC-Host` header or else the client address, under a per-credential ceiling of 100 hosts' worth); over the limit
is 429 with `Retry-After`. The
windows are `cc_scale::window` (C3 R3 SO10, scope `rt_route`, keys digested): in shared mode the dashboard's limiter
shares its counts through the shared tick (`cc_counter_windows`, staleness <= 2 s; over-admission across instances
<= 2 s x the offered rate); without a pool it counts locally, exactly as before.


Account console routes (org admins only: `config` in ROUTE_PERMISSIONS, `account` in ROUTE_SCOPES; shared mode only, 404
`runtime_shared_only` otherwise). Dashboard-session routes, unlike the ones above:

- `GET /api/account/workspaces/{workspace_id}/runtime`: `{workspace_id, placement, bundle_ttl_s, max_lease_micros,
  updated_at, updated_by, limits}` (the defaults, `proxy_only`, when the workspace has no row).
- `PUT /api/account/workspaces/{workspace_id}/runtime`: any subset of `placement`, `bundle_ttl_s`, `max_lease_micros`;
  `{ok, changed, runtime}`. A change is audited (`runtime.set`, by the store) and withdraws (epoch bump), so hosts
  refetch within their epoch poll.
- `GET /api/account/workspaces/{workspace_id}/runtime/hosts`: `{hosts: [...]}`, ids, versions, times and counts
  (`runtime_store.list_hosts`), at most 200, most recently seen first."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import threading
import time
import unicodedata
import uuid
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from starlette.requests import Request

from context_compiler import catalog, embedded_content, embedded_core, identity, idp_store
from context_compiler import runtime_store as rs
from context_compiler import span_ingest as span_ingest_mod
from context_compiler import workspace_store as ws_store

logger = logging.getLogger("context_compiler.runtime_api")

SIGNING_KEY_ENV = "CC_RUNTIME_SIGNING_KEY"
SECRETS_DIR_ENV = "CC_RUNTIME_SECRETS_DIR"
KEY_ENV_PREFIX = "CC_RUNTIME_KEY_"
ISSUER_ENV = "CC_RUNTIME_ISSUER"
DEFAULT_ISSUER = "inst_default"
ISSUER_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
SEED_BYTES = 32
MIN_DISTINCT_SEED_BYTES = 16
MAX_KEYS = 2
#: Per minute (EM29): `policy` and `epoch` per credential (token id) and host (`X-CC-Host`, else the client address),
#: under a per-credential ceiling (`<class>_credential`: 100 hosts at their full rate, so many worker processes can
#: share one credential); `lease` and `records` per credential; `keys` per client address.
RATE_LIMITS = {"policy": 60, "lease": 600, "records": 600, "epoch": 20, "keys": 60, 'presence': 600,
               "otlp": 600, "bedrock_check": 600, "bedrock_traces": 600,
               "policy_credential": 6_000, "epoch_credential": 2_000}
#: The route classes limited per (credential, host) under a per-credential ceiling.
PER_HOST_CLASSES = ("policy", "epoch")
MAX_RECORDS_BYTES = 1024 * 1024
HOST_HEADER, SDK_HEADER, BUILD_HEADER, BUNDLE_HEADER = "x-cc-host", "x-cc-sdk", "x-cc-core-build", "x-cc-bundle-version"
#: The SDK's capabilities on the policy route (comma-separated tokens); absent: none (an SDK older than the use list).
CAPS_HEADER = "x-cc-sdk-caps"
CAP_USE_LIST = "use_list"
USER_TOKEN_HEADER = "x-cc-user-token"
SIG_HEADER, SEQ_HEADER = "x-cc-batch-sig", "x-cc-batch-seq"
IDEMPOTENCY_HEADER = "idempotency-key"
SDK_RE = re.compile(r"(python|node)/([A-Za-z0-9_.+-]{0,32})")
WS_RE = re.compile(r"ws_[A-Za-z0-9_]{1,45}")
LABEL_RE = re.compile(r"[a-z_]{1,32}")
#: Host outcome counts are stored as `host_<label>` in cc_auth_events, apart from the server's own auth outcomes.
HOST_OUTCOME_PREFIX = "host_"
HOST_LABEL_RE = re.compile(r"[a-z_]{1,%d}" % (32 - len(HOST_OUTCOME_PREFIX)))
#: Lease expiry sweep (runtime_store.expire_leases): an unswept active lease still counts in full, so this only
#: keeps states accurate sooner.
SWEEP_S = 30.0
#: The proxy's settings a bundle carries that the proxy holds in its process (proxy/cc_proxy.py): compression level O2,
#: the guard fails open, decision summaries stored in shared mode.
COMPRESSION_LEVEL = 2
GUARD_FAIL = "open"
#: Run and request ids are UUIDs derived from `ws:<workspace>/<id>` in these namespaces.
RUN_NS = uuid.UUID("6f1c2a3e-6d1b-5c7a-9b1e-0c3e7a5d2f10")
REQUEST_NS = uuid.UUID("2a9d4e1f-3b7c-5e8a-8d2c-1f4b6a9e0c37")
#: Table widths the server checks an accepted record against (beyond cc-embed's shapes).
STEP_COMPONENT_MAX, STEP_ACTION_MAX, GUARD_KIND_MAX, GUARD_ACTION_MAX, ASSET_MAX = 32, 12, 32, 8, 48
INT4_MAX = 2**31 - 1
OUTCOME_WINDOW_MIN = 24 * 60
#: A tool decision record's direction -> its cc_tool_access_decisions phase (`stream` is a reply's; `execute`, C3 R5
#: FM31, is the decision taken when a framework runs the tool).
PHASE_OF_DIRECTION = {"request": "request", "reply": "reply", "stream": "reply", "execute": "execute"}
DECISION_OUTCOMES_MINUTE = {"allowed": "allowed", "withheld": "withheld", "unregistered": "unregistered",
                            "replaced": "withheld"}


# --- the signing key -------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class SigningKeys:
    """The install's runtime keys: the signer (seed, kid) and every published key; `error` when not usable."""
    error: Optional[str]
    iss: str = DEFAULT_ISSUER
    seed: Optional[str] = field(default=None, repr=False)
    kid: Optional[str] = None
    public: tuple = ()

    @property
    def ready(self) -> bool:
        return self.error is None and self.seed is not None


def weak_seed(raw: bytes) -> bool:
    """A seed that is not 32 bytes or has fewer than 16 distinct byte values (a typed or patterned value; a random
    seed has about 30)."""
    return len(raw) != SEED_BYTES or len(set(raw)) < MIN_DISTINCT_SEED_BYTES


def new_seed() -> str:
    """A fresh random seed (standard base64 of 32 bytes) that is not weak."""
    while True:
        raw = os.urandom(SEED_BYTES)
        if not weak_seed(raw):
            return base64.b64encode(raw).decode()


def _seed_of(ref: str) -> Optional[str]:
    value = idp_store.read_secret_ref(ref, KEY_ENV_PREFIX, SECRETS_DIR_ENV)
    if not value:
        return None
    try:
        raw = base64.b64decode(value.strip(), validate=True)
    except (ValueError, TypeError):
        return None
    return None if weak_seed(raw) else base64.b64encode(raw).decode()


def load_signing_keys(environ: Optional[dict] = None) -> SigningKeys:
    """The keys `CC_RUNTIME_SIGNING_KEY` names (see the module docs); `error` `runtime_not_configured` when there is
    none or any named one is missing, unreadable or weak. Never logs a value. `environ` (default os.environ) gives
    CC_RUNTIME_SIGNING_KEY and CC_RUNTIME_ISSUER; the references themselves resolve in os.environ (idp_store's rule)."""
    env = os.environ if environ is None else environ
    iss = (env.get(ISSUER_ENV) or "").strip() or DEFAULT_ISSUER
    if not ISSUER_RE.fullmatch(iss):
        logger.error("%s is not an id ([A-Za-z0-9_.:-], at most 64): runtime routes refuse", ISSUER_ENV)
        return SigningKeys("runtime_not_configured")
    refs = [r.strip() for r in (env.get(SIGNING_KEY_ENV) or "").split(",") if r.strip()]
    if not refs:
        return SigningKeys("runtime_not_configured", iss)
    if len(refs) > MAX_KEYS:
        logger.error("%s names more than %d keys: runtime routes refuse", SIGNING_KEY_ENV, MAX_KEYS)
        return SigningKeys("runtime_not_configured", iss)
    public, first = [], None
    for ref in refs:
        seed = _seed_of(ref)
        if seed is None:
            logger.error("%s names a key that is missing, unreadable or weak: runtime routes refuse",
                         SIGNING_KEY_ENV)
            return SigningKeys("runtime_not_configured", iss)
        out = embedded_core.runtime_keygen(seed)
        if out.get("ok") is not True or not isinstance(out.get("kid"), str):
            logger.error("the runtime signing key cannot be used (%s): runtime routes refuse",
                         out.get("error") or out.get("refuse"))
            return SigningKeys("runtime_not_configured", iss)
        if any(k["kid"] == out["kid"] for k in public):
            return SigningKeys("runtime_not_configured", iss)
        public.append({"kid": out["kid"], "public": out["public_b64"]})
        first = first or (seed, out["kid"])
    return SigningKeys(None, iss, first[0], first[1], tuple(public))


# --- rate limits -----------------------------------------------------------------------------------------------------

def _route_key(value: str) -> str:
    """A caller key as stored in the shared counters: 32 hex of its BLAKE2b (no address or token id in a row)."""
    return hashlib.blake2b(str(value).encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()


class RateLimiter:
    """Fixed one-minute windows per (route class, key) over `cc_scale::window` (scope `rt_route`, the key
    `<class>:<digest>`): at most `MAX_KEYS` keys (past windows dropped first; a book full of current windows refuses
    for 60 s). `hit` / `hit_host` answer None when allowed, else the seconds until the window resets.

    Without a pool the book is never read: it counts locally against the full limit, exactly as the Python limiter
    did. `share(pool)` (the dashboard in shared mode) adds a shared tick (`shared_sync.SharedSync` with the counters
    participant, every 0.9 s): the counts of every instance on the same database add up within 2 s; while the store
    cannot be read for more than 5 s the book falls back to its local share (SO8)."""

    MAX_KEYS = 100_000
    #: Distinct hosts kept per (route class, credential) by `hit_host`; the least recently seen is evicted (its window
    #: with it), so a credential rotating host ids only ever limits itself (cc_scale::window::MAX_MEMBERS).
    MAX_HOSTS = 64
    SCOPE = "rt_route"

    def __init__(self, limits: Optional[dict] = None, clock: Callable[[], float] = time.time,
                 pool: Any = None, replica_id: Optional[str] = None):
        from context_compiler import scale
        self.limits = dict(RATE_LIMITS if limits is None else limits)
        self._clock = clock
        self._book = scale.window_book()
        self._lock = threading.Lock()
        self.sync: Any = None
        if pool is not None:
            self.share(pool, replica_id)

    def _limit(self, cls: str) -> int:
        try:
            return max(0, int(self.limits.get(cls, 0)))
        except (TypeError, ValueError):
            return 0

    def hit(self, cls: str, key: str) -> Optional[int]:
        """Counts one request of `key` in class `cls`: None when allowed, else the seconds until the window resets."""
        return self._book.hit(self.SCOPE, f"{cls}:{_route_key(key)}", self._limit(cls), float(self._clock()))

    def hit_host(self, cls: str, credential: str, host: str) -> Optional[int]:
        """A per-(credential, host) class: the credential's ceiling (`<cls>_credential`) is checked first, and a
        refusal there creates no per-host window. Per-host windows are members of the credential's group in the book
        (at most MAX_HOSTS, the least recently seen evicted), so a credential rotating host ids only ever limits
        itself and never fills the book. None when allowed, else the seconds until the window resets."""
        wait = self.hit(cls + "_credential", credential)
        if wait is not None:
            return wait
        return self._book.hit_in(self.SCOPE, f"{cls}:{_route_key(credential)}", _route_key(host), self._limit(cls),
                                 float(self._clock()))

    def share(self, pool: Any, replica_id: Optional[str] = None) -> Any:
        """Share the counts through `pool` (idempotent): one SharedSync with the counters participant, started.
        Returns it."""
        from context_compiler import scale, shared_sync
        with self._lock:
            if self.sync is None:
                rid = replica_id or scale.replica_id({})
                self.sync = shared_sync.SharedSync(pool, rid, [shared_sync.CountersParticipant(
                    rid, self._book, scale.gauge_book(), scale.PostgresCounterStore())])
                self.sync.start()
            return self.sync

    def stop(self) -> None:
        """Stop the shared tick (after a last one)."""
        with self._lock:
            s, self.sync = self.sync, None
        if s is not None:
            s.stop()

    def status(self) -> dict:
        """`{mode, age_s, live, keys, unflushed}` of the book (mode local before any shared read)."""
        return json.loads(self._book.status(float(self._clock())))


# --- the lease sweeper -----------------------------------------------------------------------------------------------

class LeaseSweeper:
    """Charges overdue leases in full (`runtime_store.expire_leases`) every `interval` seconds on one asyncio task;
    each sweep runs in a worker thread in its own transaction. Failures are logged by type only."""

    def __init__(self, pool: Any, interval: float = SWEEP_S):
        self.pool, self.interval = pool, interval
        self._task: Optional[asyncio.Task] = None
        self.sweeps = self.expired = 0

    def sweep_once(self) -> int:
        with self.pool.connection() as conn:
            n = rs.expire_leases(conn)
            conn.commit()
        self.sweeps += 1
        self.expired += n
        return n

    async def _loop(self) -> None:
        from starlette.concurrency import run_in_threadpool
        while True:
            try:
                await run_in_threadpool(self.sweep_once)
            except Exception as e:  # noqa: BLE001 - the next sweep tries again
                logger.warning("lease sweep failed: %s", type(e).__name__)
            await asyncio.sleep(self.interval)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_event_loop().create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None


# --- the facts a bundle is compiled from -----------------------------------------------------------------------------

def _vault_settings() -> dict:
    """The proxy's request vault as its environment configures it (vault.request_vault_key without creating a key
    file): off with CC_VAULT=0 or an invalid CC_VAULT_KEY; the types for a client that is not Claude Code."""
    from context_compiler.vault import vault_types_for
    enabled = os.environ.get("CC_VAULT", "").strip() != "0"
    key = os.environ.get("CC_VAULT_KEY", "").strip()
    if key and not re.fullmatch(r"[0-9a-fA-F]{64}", key):
        enabled = False
    return {"enabled": enabled, "types": list(vault_types_for(None))}


def _proxy_urls(conn: Any) -> list:
    """The install's proxy base URLs a wrapped client must not point at (EM27): the org's `proxy_public_url` and
    `CC_PROXY_URL` (the dashboard's own view of the proxy), without a trailing slash."""
    urls = []
    try:
        urls.append(str(ws_store.get_settings(conn).get("proxy_public_url") or ""))
    except Exception:  # noqa: BLE001 - settings not ready: no URL from them
        pass
    urls.append(os.environ.get("CC_PROXY_URL", ""))
    out = []
    for u in urls:
        u = u.strip().rstrip("/")
        if u and re.fullmatch(r"https?://[^\s\x00-\x1f\x7f]{1,500}", u) and u not in out:
            out.append(u)
    return out[:16]


def _rules(conn: Any, config_rules: Callable[[], Any]) -> list:
    """The proxy's active guard rule set (guard_store.effective_rules, as its loader builds it) as install-level
    rule rows."""
    from context_compiler import guard_store
    try:
        cfg = config_rules()
    except Exception:  # noqa: BLE001 - no config file: none
        cfg = None
    entries = guard_store.effective_rules(guard_store._soft(conn, guard_store.SETTINGS_SQL), cfg,
                                          guard_store.stored_rows(conn))
    return [{"level": "install", "rule": e["rule"]} for e in entries if e.get("active") and isinstance(e.get("rule"),
                                                                                                        dict)]


def _digest(value: Any) -> str:
    import hashlib
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def env_settings() -> dict:
    """The bundle inputs read from this process's environment (derived values only, never a key)."""
    return {"vault": _vault_settings(),
            "moderation_fail": "closed" if os.environ.get("CC_MODERATION_FAIL", "").strip().lower() == "closed"
            else "open", "proxy_url": os.environ.get("CC_PROXY_URL", "").strip().rstrip("/")}


def sync_env_digest(conn: Any) -> bool:
    """Store the environment settings' digest; True (and the epoch bumped) when it changed."""
    return rs.sync_digest(conn, "env", _digest(env_settings()))


def sync_config_digest(conn: Any, config_rules: Callable[[], Any]) -> bool:
    """Store cc.config.json's rules' digest; True (and the epoch bumped) when it changed."""
    try:
        rules = config_rules()
    except Exception:  # noqa: BLE001 - no config file: none (as _rules)
        rules = None
    return rs.sync_digest(conn, "config_rules", _digest(rules))


#: A run's owner: workspace, stored principal (a pseudonym in the pseudonymous works-council modes) and when it was
#: attributed (the pseudonym's epoch).
OWNER_SQL = ("SELECT workspace_id, principal_id, (extract(epoch FROM attributed_at) * 1000)::bigint "
             "FROM cc_run_workspaces WHERE run_id = %s::uuid")


def _owns(conn: Any, owner: Any, caller: Any) -> bool:
    """The caller's workspace and principal wrote this run (privacy_stage.same_person: Standard compares the ids)."""
    from context_compiler import privacy_stage
    return (owner is not None and owner[0] == caller.workspace
            and privacy_stage.same_person(conn, caller.workspace, owner[1], caller.principal, owner[2]))


def _principal2(conn: Any, sub: str) -> dict:
    """A chain link as the proxy's tool gate builds it (tool_access.FactsCache): the default role, the principal's
    own and its groups' grants and memberships; an unknown or inactive principal has none."""
    raw = ws_store.principal_facts(conn, sub)
    if raw is None or raw.get("status") != "active":
        return catalog.principal2(sub, identity.DEFAULT_ROLE, (raw or {}).get("kind") or "user")
    return catalog.principal2(sub, identity.DEFAULT_ROLE, raw.get("kind") or "user", raw.get("groups") or (),
                              raw.get("grants") or (), raw.get("memberships") or ())


def use_list_input(conn: Any, principal: str) -> dict:
    """The application use list for a bundle (`{use_list, config_version}`, or {} when the credential is not an
    application's). Read in a savepoint of the caller's transaction. When its facts cannot be read, the proxy's rule
    applies: an application last stored in `enforce` gets a list marked `facts_unavailable` (Rust fails it closed);
    otherwise none (observe skips it)."""
    from context_compiler import use_list_store
    try:
        with conn.transaction():
            if conn.execute("SELECT to_regclass('cc_application_use_minutes')").fetchone()[0] is None:
                return {}
            row = conn.execute("SELECT version, agents FROM cc_applications WHERE principal_id=%s AND status='active'",
                               (principal,)).fetchone()
            if row is None:
                return {}
            lst = use_list_store.load_for_principal(conn, principal)
    except Exception as e:  # noqa: BLE001 - the decision on missing facts is Rust's
        logger.warning("use list unavailable for a bundle (%s): observe skips it, enforce fails closed",
                       type(e).__name__)
        with conn.transaction():
            row = conn.execute("SELECT application_id, workspace_id, use_list_mode, use_list_version, version "
                               "FROM cc_applications WHERE principal_id=%s AND status='active'", (principal,)).fetchone()
            org = conn.execute("SELECT org_id FROM cc_workspaces WHERE workspace_id=%s",
                               (row[1],)).fetchone() if row else None
        if row is None or row[2] != "enforce" or org is None:
            return {}
        return {"use_list": {"application": row[0], "workspace": row[1], "org": org[0], "mode": "enforce",
                             "version": int(row[3]), "grants": [], "agents": {}, "facts_unavailable": True},
                "config_version": int(row[4])}
    if lst is None:
        return {}
    # several registered agents: an embedded tool check must name its agent (Rust: agent_required)
    if len(row[1] or {}) > 1:
        lst = {**lst, "require_agent": True}
    return {"use_list": lst, "config_version": int(row[0])}


def compile_input(conn: Any, caller: "Caller", keys: SigningKeys, now: float, config_rules: Callable[[], Any]) -> dict:
    """The `bundle_compile` request for `caller`, read in the caller's (repeatable-read) transaction with the queries
    the proxy's snapshots use."""
    from context_compiler import catalog_store, project_store, tool_access_store
    version, nodes = catalog_store.read_nodes(conn)
    workspaces, bindings = ws_store.read_workspaces(conn)
    registry, unregistered, _ = tool_access_store.read_registry(conn)
    cat = {"nodes": nodes, "workspaces": {"workspaces": workspaces, "bindings": bindings},
           "tools": {"registry": registry, "unregistered": unregistered},
           "projects": {"projects": project_store.read_projects(conn)}}
    if catalog.core_supports_assets():
        cat["assets"] = {"assets": catalog_store.read_assets(conn, nodes)}
    budgets = [{"workspace": w, "limit_usd": lim, "warn_pct": int(p), "enforce": e} for w, lim, p, e in conn.execute(
        "SELECT workspace_id, limit_usd::text, warn_pct, enforce FROM cc_workspace_budgets WHERE workspace_id = %s",
        (caller.workspace,)).fetchall()]
    runtime = rs.get_runtime(conn, caller.workspace) or rs.DEFAULTS
    env = env_settings()
    settings = {"workspace": caller.workspace, "placement": runtime["placement"], "ttl_s": runtime["bundle_ttl_s"],
                "compression_level": COMPRESSION_LEVEL, "guard_fail": GUARD_FAIL,
                "moderation_fail": env["moderation_fail"], "vault": env["vault"], "decision_summary_stored": True}
    pol = embedded_content.policy(conn, caller.workspace, caller.principal)
    if pol["store"]:  # absent means off: a workspace on the defaults sends none (an old bundle's shape)
        settings["content"] = embedded_content.bundle_field(pol)
    if caller.workspace_name:
        settings["name"] = caller.workspace_name
    ctx_budgets = ws_store.get_context_budgets(conn, caller.workspace)["budgets"]
    if ctx_budgets:  # CT25: the field is versioned; a workspace on the defaults sends none (an old bundle's shape)
        settings["context_budgets"] = {"v": 1, **ctx_budgets}
    resp_policy = {k: v for k, v in ws_store.get_responses_policy(conn, caller.workspace)["policy"].items()
                   if v != ws_store.RESPONSES_POLICY_CHOICES[k][0]}
    if resp_policy:  # C3 R4 RA12 / RA15: versioned like the budgets; a workspace on allow / allow sends none
        settings["responses"] = {"v": 1, **resp_policy}
    return {"workspace": caller.workspace, "org": caller.org,
            "chain": [_principal2(conn, sub) for sub in caller.chain],
            "issue": {"iss": keys.iss, "aud": list(caller.aud), "credential_id": caller.credential_id,
                      "iat": int(now), "policy_version": int(version), "auth_epoch": ws_store.current_epoch(conn),
                      **({"not_after": int(caller.not_after)} if caller.delegated else {})},
            "workspace_facts": {"catalog": cat, "rules": _rules(conn, config_rules), "budgets": budgets,
                                "settings": {"install": {"proxy_urls": _proxy_urls(conn)},
                                             "workspaces": [settings]}},
            **use_list_input(conn, caller.principal)}


# --- callers ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Caller:
    """What the presented credentials proved: the runtime principal and its token id, the person (acting_as) and
    theirs, the workspace (and its org and name) and the chain (origin first)."""
    principal: str
    credential_id: str
    workspace: str
    org: str
    workspace_name: str
    person: Optional[str] = None
    user_token_id: Optional[str] = None
    #: C3 R4 (AG34): the chain of a delegation ticket the runtime presented with its (agent) credential on the policy
    #: route, origin first and the agent last; empty otherwise. The bundle is compiled for it.
    delegated: tuple = ()
    #: The ticket's expiry (unix s) under a delegation ticket: the bundle lives at most cc-embed's DELEGATED_TTL_S
    #: and never past it (each fetch admits the ticket again, so an ended ticket stops the agent within that bound).
    not_after: Optional[int] = None

    @property
    def chain(self) -> tuple:
        if self.delegated:
            return tuple(self.delegated)
        return (self.person, self.principal) if self.person else (self.principal,)

    @property
    def aud(self) -> tuple:
        return (self.credential_id, self.user_token_id) if self.user_token_id else (self.credential_id,)

    def facts(self) -> dict:
        """The ingest facts (`ingest_check`)."""
        out = {"org": self.org, "workspace": self.workspace, "principal": self.principal, "chain": [self.principal]}
        if self.person:
            out["user_chain"] = list(self.chain)
        return out


class Refused(Exception):
    """A refusal answered as `{"error": code}`; `count` says whether it goes to cc_auth_events."""

    def __init__(self, status: int, code: str, *, count: bool = True, retry_after: Optional[int] = None):
        super().__init__(code)
        self.status, self.code, self.count, self.retry_after = status, code, count, retry_after


def _host(headers: Any, required: bool) -> Optional[dict]:
    hid = headers.get(HOST_HEADER)
    if hid is None:
        if required:
            raise Refused(400, "host_required", count=False)
        return None
    sdk = SDK_RE.fullmatch(headers.get(SDK_HEADER) or "")
    try:
        bundle = int(headers.get(BUNDLE_HEADER) or 0)
    except ValueError:
        bundle = -1
    host = {"host_id": hid, "sdk_language": sdk.group(1) if sdk else None, "sdk_version": sdk.group(2) if sdk else "",
            "core_build": headers.get(BUILD_HEADER) or "", "bundle_version": bundle}
    if sdk is None or not rs.HOST_RE.fullmatch(hid) or not rs.BUILD_RE.fullmatch(host["core_build"]) \
            or not 0 <= bundle <= 2**62:
        raise Refused(400, "invalid_host", count=False)
    return host


def _placement_ok(conn: Any, caller: Caller) -> bool:
    rt = rs.get_runtime(conn, caller.workspace)
    return rt is not None and rt.get("placement") == "proxy_or_embedded"


def _embedded_permitted(conn: Any, caller: Caller) -> None:
    """The workspace's placement, read in the caller's transaction: `proxy_only` (also a missing row) refuses 403
    `embedded_not_permitted` (EM3), so a placement flip stops new leases and uploads at once, not at the bundle's
    expiry. A settlement is never refused this way (it releases a reservation), nor is the usage of calls already
    made (the records route keeps usage rows after a flip, so their spend is charged)."""
    if not _placement_ok(conn, caller):
        raise Refused(403, "embedded_not_permitted")


def _upsert_host(conn: Any, caller: Caller, host: Optional[dict], now: float) -> None:
    if host is None:
        return
    try:
        rs.upsert_host(conn, {**host, "workspace_id": caller.workspace, "principal_id": caller.principal}, now)
    except rs.RuntimeStoreError as e:
        raise Refused(409 if str(e) == "host_conflict" else 400, str(e)) from None


# --- records ---------------------------------------------------------------------------------------------------------

def run_uuid(workspace: str, namespaced: str) -> str:
    """The cc_runs id of an accepted record's run id (`ws:<workspace>/<id>`, cc-embed's namespacing)."""
    return str(uuid.uuid5(RUN_NS, namespaced if namespaced.startswith(f"ws:{workspace}/") else
                          f"ws:{workspace}/{namespaced}"))


def request_uuid(workspace: str, request_id: str) -> str:
    return str(uuid.uuid5(REQUEST_NS, f"ws:{workspace}/{request_id}"))


#: Most plan items one agent record turns into a snapshot (the Rust snapshot's own cap).
PLAN_ITEMS_MAX = 1000
#: Plan snapshots stored per run (past it a changed tally is refused `plan_snapshot_cap`, counted like any refusal in
#: cc_auth_events) and status codes kept per snapshot.
PLAN_SNAPSHOTS_PER_RUN = 200
PLAN_STATUSES_MAX = 200
#: An embedded prompt's id: not hex, so it can never equal a proxy prompt's content hash (16 hex characters).
EMBEDDED_PROMPT_PREFIX = "emb_"


class _Batch:
    """One upload's writes, in its transaction."""

    def __init__(self, conn: Any, caller: Caller, host_id: str, now: float):
        self.conn, self.caller, self.host_id, self.now = conn, caller, host_id, now
        self.ws = caller.workspace
        from context_compiler import application_store
        self.application = application_store.resolve(conn, self.ws, caller.principal)
        self.runs: dict = {}  # run uuid -> True (ours) / False (another workspace's)
        self.seq: dict = {}
        self.minutes: dict = {}
        self.use_minutes: dict = {}
        self.budget_events: dict = {}
        self.outcome_counts: dict = {}
        self.prompt_scores: list = []  # (hash, dimension, score) of this upload's embedded prompt scores
        self.content_policy: dict = dict(embedded_content.OFF)  # set by the upload from the server's own settings
        self.agent_runs: set = set()  # runs whose `agent` executions this upload stored (their run->agent facts are recorded at flush)

    @staticmethod
    def add(acc: dict, key: Any, n: int) -> None:
        """Sum into `acc`, saturating at INT4_MAX (the INT count columns)."""
        acc[key] = min(acc.get(key, 0) + n, INT4_MAX)

    # -- runs --
    def _when(self, rec: dict, tail_s: float = 0.0) -> dict:
        """started_at / ended_at (unix seconds) from the record's own time `ts` (ms; when the host made the call), plus
        `tail_s` for the end (a forward step's measured reply time). The host's clock is a claim: a time more than a day
        from the server's is replaced by the upload time. The run row keeps the least start and the greatest end."""
        ts = rec.get("ts")
        t = ts / 1000.0 if isinstance(ts, (int, float)) and abs(ts / 1000.0 - self.now) <= 86400 else self.now
        return {"started_at": t, "ended_at": t + max(tail_s, 0.0)}

    def _run_row(self, run: str, **delta: Any) -> dict:
        from context_compiler.metrics.postgres import _RUN_DEFAULTS
        # path: tagged at ingest. The record carries a host id, so everything this upload writes came in embedded; a run
        # that the proxy also served becomes hybrid in the upsert. An embedded run sees no prompt: no_prompt.
        return {**_RUN_DEFAULTS, "run_id": run, "parent_run_id": None, "started_at": self.now,
                "ended_at": self.now, "path": "embedded", "origin_reason": "no_prompt", **delta}

    def ensure_run(self, namespaced: str, rec: dict, parent: Optional[str] = None, client: str = "") -> Optional[str]:
        """The run's UUID, created and attributed to this workspace when new (every run, a subagent's too, and its
        parent first, so the cost page's root-run join always finds this workspace); None when the UUID or its
        parent's is another workspace's run (refused)."""
        from context_compiler.metrics.postgres import UPSERT_RUN_SQL
        run = run_uuid(self.ws, namespaced)
        if run in self.runs:
            return run if self.runs[run] else None
        owner = self.conn.execute("SELECT workspace_id FROM cc_run_workspaces WHERE run_id = %s::uuid",
                                  (run,)).fetchone()
        if owner is not None and owner[0] != self.ws:
            self.runs[run] = False
            return None
        from context_compiler import application_store
        application_store.attribute_run(self.conn, run, self.application)
        parent_uuid = None
        if parent:
            parent_uuid = self.ensure_run(parent, rec)
            if parent_uuid is None:
                self.runs[run] = False
                return None
        exists = self.conn.execute("SELECT 1 FROM cc_runs WHERE run_id = %s::uuid", (run,)).fetchone()
        if exists is None:
            self.conn.execute(UPSERT_RUN_SQL, self._run_row(run, parent_run_id=parent_uuid, client=(self.application["client_profile"] if self.application else client)[:32],
                                                            requests=0, **self._when(rec)))
        if owner is None:
            ws_store.attribute_run(self.conn, {"run_id": run, "workspace": self.ws, "principal": rec["principal"],
                                               "credential": self.caller.credential_id, "chain": rec["chain"]})
        self.runs[run] = True
        return run

    def host_run(self, rec: dict) -> Optional[str]:
        return self.ensure_run(f"ws:{self.ws}/host:{self.host_id}", rec)

    def project_ok(self, project: Optional[str]) -> bool:
        if not project:
            return True
        return self.conn.execute("SELECT 1 FROM cc_projects WHERE project_id = %s AND workspace_id = %s",
                                 (project, self.ws)).fetchone() is not None

    # -- trace steps --
    def step(self, rec: dict, run: Optional[str], component: str, action: str, decision: str = "",
             detail: Optional[dict] = None, tokens: tuple = (0, 0), duration_ms: float = 0.0) -> None:
        rid = request_uuid(self.ws, rec["request_id"])
        if component == "observe_only":
            # the run-level source step of an observed run is written once, even by two concurrent first imports: a
            # claim row (the request id's 32 hex as the trace id, the fixed span key `step`, which no real span id
            # has) decides in the unique index, so the second transaction waits for the first and then skips
            claim = self.conn.execute(
                """INSERT INTO cc_otlp_spans_seen (workspace_id, trace_id, span_id) VALUES (%s, %s, 'step')
                   ON CONFLICT (workspace_id, trace_id, span_id) DO NOTHING RETURNING 1""",
                (self.ws, rid.replace("-", ""))).fetchone()
            if claim is None or self.conn.execute(
                    "SELECT 1 FROM cc_trace_steps WHERE request_id = %s::uuid AND component = %s AND action = %s LIMIT 1",
                    (rid, component, action)).fetchone():
                return
        if rid not in self.seq:
            self.seq[rid] = int(self.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM cc_trace_steps "
                                                  "WHERE request_id = %s::uuid", (rid,)).fetchone()[0])
        self.seq[rid] = min(self.seq[rid] + 1, 32767)
        self.conn.execute(
            """INSERT INTO cc_trace_steps (request_id, conversation_id, agent_id, span_id, seq, component, action,
                   decision, tokens_before, tokens_after, duration_ms, detail, run_id)
               VALUES (%s::uuid, '', '', NULL, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::uuid)""",
            (rid, self.seq[rid], component, action, decision, tokens[0], tokens[1], duration_ms,
             json.dumps(detail or {}), run))

    # -- per kind; each returns None (accepted) or a refusal code --
    def run_begin(self, rec: dict) -> Optional[str]:
        if not self.project_ok(rec.get("project")):
            return "record_scope_mismatch"
        run = self.ensure_run(rec["run_id"], rec, rec.get("parent_run_id"), rec.get("client") or "")
        if run is None:
            return "record_scope_mismatch"
        if rec.get("client") and not self.application:
            # an exec event (the workflow scope) can create the run before its run_begin: the label fills an empty one
            self.conn.execute("UPDATE cc_runs SET client = %s WHERE run_id = %s::uuid AND COALESCE(client, '') = ''",
                              (str(rec["client"])[:32], run))
        if rec.get("framework"):
            # the agent framework that produced the run (an adopter id, validated by the ingest as a label): a run tag
            from context_compiler.rule_actions import TAG_SQL
            tag = "framework:" + str(rec["framework"])[:40]
            self.conn.execute(TAG_SQL, (tag, run, tag))
        if rec.get("project") and not rec.get("parent_run_id"):
            from context_compiler import project_store, scale
            # the stored conversation is keyed by workspace (SO24), never the host's value
            conv = scale.stored_conversation(self.ws, str(rec.get("conversation") or ""), scale.conversation_key())
            project_store.attribute_run(self.conn, {"run_id": run, "project": rec["project"], "conversation": conv})
        return None

    def run_end(self, rec: dict) -> Optional[str]:
        from context_compiler.metrics.postgres import UPSERT_RUN_SQL
        run = self.ensure_run(rec["run_id"], rec)
        if run is None:
            return "record_scope_mismatch"
        self.conn.execute(UPSERT_RUN_SQL, self._run_row(run, **self._when(rec)))
        return None

    def usage(self, rec: dict) -> Optional[str]:
        from context_compiler.metrics.postgres import UPSERT_RUN_SQL
        counts = {k: rec.get(k, 0) for k in ("input_tokens", "output_tokens", "cache_read_tokens",
                                               "cache_write_tokens", "cache_write_1h_tokens")}
        if any(v > INT4_MAX for v in counts.values()):
            return "invalid_field"
        run = self.ensure_run(rec["run_id"], rec) if rec.get("run_id") else self.host_run(rec)
        if run is None:
            return "record_scope_mismatch"
        row = {"request_id": rec["request_id"], "model": rec["model"], **counts}
        if rec.get("lease_id"):
            row["lease_id"] = rec["lease_id"]
        out = rs.charge_usage(self.conn, self.ws, [row], self.now, self.host_id)[0]
        if out["outcome"] == "duplicate":
            return None
        if out["outcome"] != "charged":
            return "invalid_field" if out["outcome"] == "invalid" else out["outcome"]
        rid = request_uuid(self.ws, rec["request_id"])
        self.conn.execute(
            """INSERT INTO cc_llm_usage (agent_id, model, input_tokens, cache_read_tokens, cache_write_tokens,
                   cache_write_1h_tokens, output_tokens, request_id, run_id)
               VALUES ('', %s, %s, %s, %s, %s, %s, %s::uuid, %s::uuid)""",
            (rec["model"][:100], counts["input_tokens"], counts["cache_read_tokens"], counts["cache_write_tokens"],
             counts["cache_write_1h_tokens"], counts["output_tokens"], rid, run))
        self.conn.execute(UPSERT_RUN_SQL, self._run_row(
            run, requests=1, model=rec["model"][:100], provider=rec.get("family") or "", **self._when(rec),
            input_tokens=counts["input_tokens"],
            output_tokens=counts["output_tokens"], cache_read_tokens=counts["cache_read_tokens"],
            cache_write_tokens=counts["cache_write_tokens"], cache_write_1h_tokens=counts["cache_write_1h_tokens"],
            cost_usd=out["micros"] / 1_000_000))
        return None

    def _summary_project_ok(self, summary: str) -> bool:
        try:
            ident = (json.loads(summary) or {}).get("identify") or {}
        except (ValueError, AttributeError):
            return False
        return self.project_ok(ident.get("project") if isinstance(ident, dict) else None)

    def decision(self, rec: dict) -> Optional[str]:
        if not self._summary_project_ok(rec["summary"]):
            return "record_scope_mismatch"
        run = self.ensure_run(rec["run_id"], rec) if rec.get("run_id") else None
        if rec.get("run_id") and run is None:
            return "record_scope_mismatch"
        self.step(rec, run, "decision_summary", "applied", "decision JSON recorded", {"summary": rec["summary"]})
        return None

    def trace_step(self, rec: dict) -> Optional[str]:
        before, after = rec.get("tokens_before", 0), rec.get("tokens_after", 0)
        if len(rec["component"]) > STEP_COMPONENT_MAX or len(rec["action"]) > STEP_ACTION_MAX \
                or before > INT4_MAX or after > INT4_MAX:
            return "invalid_field"
        run = self.ensure_run(rec["run_id"], rec) if rec.get("run_id") else None
        if rec.get("run_id") and run is None:
            return "record_scope_mismatch"
        if run is not None and rec["action"] in ("warned", "blocked"):
            self._count_safety_step(rec, run)
        duration_ms = rec.get("duration_us", 0) / 1000.0
        facts = rec.get("facts") or {}
        self.step(rec, run, rec["component"], rec["action"], tokens=(before, after), duration_ms=duration_ms,
                  detail={"source": "embedded", **({"facts": facts} if facts else {})})
        if run is not None:
            self._step_run_facts(rec, run, facts, duration_ms)
        return None

    def _step_run_facts(self, rec: dict, run: str, facts: dict, duration_ms: float) -> None:
        """What a step says about its run: the measured reply time of a `forward` step moves the run's end (the run
        row keeps the greatest end), and the compression totals on the `usage_record` step are the run's savings, as
        the proxy's `runs.run_delta` rolls them up (the saved dollars at the request's own blended input price)."""
        from context_compiler.metrics.postgres import UPSERT_RUN_SQL
        if rec["component"] == "forward" and duration_ms > 0:
            self.conn.execute(UPSERT_RUN_SQL, self._run_row(run, requests=0, **self._when(rec, duration_ms / 1000.0)))
        before, after = facts.get("compression_tokens_before"), facts.get("compression_tokens_after")
        if rec["component"] == "usage_record" and before is not None and after is not None:
            saved, added = max(before - after, 0), max(after - before, 0)
            usd = 0.0
            if saved:
                row = self.conn.execute(
                    "SELECT model, input_tokens, cache_read_tokens, cache_write_tokens, cache_write_1h_tokens "
                    "FROM cc_llm_usage WHERE request_id = %s::uuid LIMIT 1",
                    (request_uuid(self.ws, rec["request_id"]),)).fetchone()
                if row is not None:
                    from context_compiler.llm_usage import blended_input_price
                    keys = ("model", "input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens")
                    usd = saved * blended_input_price([dict(zip(keys, row))])
            self.conn.execute(UPSERT_RUN_SQL, self._run_row(
                run, requests=0, compression_tokens_saved=min(saved, INT4_MAX), compression_tokens_added=min(added, INT4_MAX),
                compression_usd_saved=round(usd, 8), **self._when(rec)))

    def _count_safety_step(self, rec: dict, run: str) -> None:
        """The run row's `warned` / `blocked` counters, as the proxy's `runs.run_delta` rolls them up: one per distinct
        (request, action) over the steps that are safety facts (the rule guard's own and observe-only steps are not)."""
        from context_compiler.runs import GUARD_COMPONENTS, OBSERVE_COMPONENTS
        if rec["component"] in GUARD_COMPONENTS + OBSERVE_COMPONENTS:
            return
        rid = request_uuid(self.ws, rec["request_id"])
        seen = self.conn.execute(
            "SELECT 1 FROM cc_trace_steps WHERE request_id = %s::uuid AND action = %s AND NOT (component = ANY(%s)) LIMIT 1",
            (rid, rec["action"], list(GUARD_COMPONENTS + OBSERVE_COMPONENTS))).fetchone()
        if seen is None:
            from context_compiler.metrics.postgres import UPSERT_RUN_SQL
            self.conn.execute(UPSERT_RUN_SQL, self._run_row(run, requests=0, **{rec["action"]: 1}))

    def tool_decision(self, rec: dict) -> Optional[str]:
        from context_compiler import tool_access_store
        run = self.ensure_run(rec["run_id"], rec) if rec.get("run_id") else None
        if rec.get("run_id") and run is None:
            return "record_scope_mismatch"
        tool = rec["key"][:128]
        minute = int(self.now) // 60 * 60
        key = (minute, self.ws, tool, DECISION_OUTCOMES_MINUTE[rec["outcome"]])
        self.minutes[key] = self.minutes.get(key, 0) + 1
        if self.application is not None and tool != "-":
            # the application use list's content-free counters (seen in use, would-deny, denied); an allowed tool is
            # counted from the tool checks (`execute`), as the request side records only what it withheld or flagged
            from context_compiler import use_list_store
            execute = rec["direction"] == "execute"
            pairs = use_list_store.verdict_pairs(
                [tool] if execute and rec["outcome"] == "allowed" and not rec.get("would_deny") else [],
                [{"key": tool, "reason": rec["reason"]}] if rec["outcome"] == "withheld" else [],
                [{"key": tool, "reason": rec["would_deny"]}] if rec.get("would_deny") else [])
            if execute and rec.get("would_deny") and rec["outcome"] == "allowed":
                pairs.append((tool, "allow", ""))  # observe: the call ran
            for t, verdict, reason in pairs:
                k = (minute, self.ws, self.application["application_id"], t, verdict, reason or "")
                self.use_minutes[k] = self.use_minutes.get(k, 0) + 1
        if rec["outcome"] in ("withheld", "replaced"):
            asset = rec.get("asset_id")
            tool_access_store.insert_decisions(self.conn, [{
                "request_id": request_uuid(self.ws, rec["request_id"]), "run_id": run, "workspace_id": self.ws,
                "principal_id": rec["principal"], "chain": list(rec["chain"]),
                "phase": PHASE_OF_DIRECTION.get(rec["direction"], "reply"), "tool": tool,
                "asset_id": asset if isinstance(asset, str) and len(asset) <= ASSET_MAX else None,
                "outcome": "withheld", "reason": rec["reason"][:32], "chain_failed": rec.get("chain_failed"),
                "policy_version": int(rec.get("policy_version") or 0)}])
        return None

    def event(self, rec: dict) -> Optional[str]:
        from context_compiler import cost_store, guard_store
        action, family = rec["action"], rec["family"]
        if family == "budget":
            n = int(rec.get("count") or 1)
            if action not in cost_store.EVENT_OUTCOMES or n > INT4_MAX:
                return "invalid_field"
            self.add(self.budget_events, (int(self.now) // 60 * 60, action), n)
            return None
        kind = "moderation" if family == "moderation" else guard_store.event_kind(rec.get("rule_id") or "guard")
        if len(kind) > GUARD_KIND_MAX or len(action) > GUARD_ACTION_MAX:
            return "invalid_field"
        run = self.ensure_run(rec["run_id"], rec) if rec.get("run_id") else None
        if rec.get("run_id") and run is None:
            return "record_scope_mismatch"
        root = None
        if run is not None:
            row = self.conn.execute("SELECT COALESCE(parent_run_id, run_id)::text FROM cc_runs WHERE run_id = %s::uuid",
                                    (run,)).fetchone()
            root = row[0] if row else run
        rid = request_uuid(self.ws, rec["request_id"]) if rec.get("request_id") else None
        self.conn.execute("""INSERT INTO cc_guard_events (run_id, root_run_id, request_id, kind, action, message, usd)
                             VALUES (%s::uuid, %s::uuid, %s::uuid, %s, %s, '', 0)""", (run, root, rid, kind, action))
        if rid is not None:
            self.conn.execute("""INSERT INTO cc_guard_event_workspaces (request_id, workspace_id) VALUES (%s::uuid, %s)
                                 ON CONFLICT (request_id) DO NOTHING""", (rid, self.ws))
        return None

    def outcomes(self, rec: dict) -> Optional[str]:
        minute = rec["minute"]
        if abs(minute - int(self.now) // 60) > OUTCOME_WINDOW_MIN:
            return "invalid_field"
        counts = rec["counts"]
        if not all(isinstance(k, str) and HOST_LABEL_RE.fullmatch(k) and isinstance(n, int) and 0 <= n <= INT4_MAX
                   for k, n in counts.items()):
            return "invalid_field"
        for outcome, n in counts.items():
            if n:
                self.add(self.outcome_counts, (minute * 60, HOST_OUTCOME_PREFIX + outcome), int(n))
        return None

    def flush(self) -> None:
        from context_compiler import tool_access_store
        if self.minutes:
            tool_access_store.upsert_minutes(self.conn, self.minutes)
        if self.use_minutes:
            from context_compiler import use_list_store
            use_list_store.upsert_minutes(self.conn, self.use_minutes)
        if self.budget_events:
            with self.conn.cursor() as cur:
                cur.executemany("""INSERT INTO cc_budget_events (minute, workspace_id, outcome, count)
                                   VALUES (to_timestamp(%s), %s, %s, %s)
                                   ON CONFLICT (minute, workspace_id, outcome) DO UPDATE SET
                                       count = LEAST(cc_budget_events.count::bigint + EXCLUDED.count, %s)""",
                                [(m, self.ws, o, n, INT4_MAX) for (m, o), n in self.budget_events.items()])
        if self.outcome_counts:
            count_events(self.conn, self.outcome_counts, self.ws, self.caller.credential_id)
        self.record_agent_facts()

    def agent(self, rec: dict) -> Optional[str]:
        """The content-free `agent` record of an embedded run (plan decision 24): the run (created, with its parent link
        for a sub-agent: the delegation tree reads these rows as it does the proxy's), its sub-agent type, turns and
        failed tool results, and one counts-only plan snapshot when the plan tally changed. The record's other counts
        (spawns, depth, re-plans, retries) are derived from the tree and the snapshots when read, and are not stored
        again. Nothing here is text: the Rust check already refused every other field."""
        run = self.ensure_run(rec["run_id"], rec, rec.get("parent_run_id"))
        if run is None:
            return "record_scope_mismatch"
        turns, errors = int(rec.get("turns") or 0), int(rec.get("tool_errors") or 0)
        if max(turns, errors) > INT4_MAX:
            return "invalid_field"
        plan = rec.get("plan")
        snapshot = None
        if isinstance(plan, dict):
            counts = [int(plan.get(k) or 0) for k in ("pending", "in_progress", "completed", "other")]
            items = sum(counts)
            if items == 0 or items > PLAN_ITEMS_MAX:  # an empty or oversized plan is refused, never silently dropped
                return "invalid_plan"
            last = self.conn.execute(
                "SELECT pending, in_progress, completed, other FROM cc_plan_snapshots WHERE run_id = %s::uuid "
                "ORDER BY id DESC LIMIT 1", (run,)).fetchone()
            if last is None or [int(x or 0) for x in last] != counts:
                n = self.conn.execute("SELECT COUNT(*) FROM cc_plan_snapshots WHERE run_id = %s::uuid", (run,)).fetchone()[0]
                if int(n) >= PLAN_SNAPSHOTS_PER_RUN:
                    return "plan_snapshot_cap"
                pending, prog, done, other = counts
                # only the tally is known: completed first, so a growing plan reads as a re-plan by size and a
                # progressing one never as an un-completed item; at most PLAN_STATUSES_MAX codes are kept
                statuses = ([2] * done + [1] * prog + [0] * pending + [3] * other)[:PLAN_STATUSES_MAX]
                snapshot = (run, items, pending, prog, done, other, statuses)
        self.conn.execute(
            "UPDATE cc_runs SET turns = GREATEST(turns, %s), errors = GREATEST(errors, %s), "
            "agent_type = CASE WHEN COALESCE(agent_type, '') = '' THEN %s ELSE agent_type END WHERE run_id = %s::uuid",
            (turns, errors, str(rec.get("subagent_type") or "")[:64], run))
        if snapshot is not None:
            self.conn.execute(
                """INSERT INTO cc_plan_snapshots (run_id, span_id, turn_seq, tool, kind, items, pending,
                       in_progress, completed, other, statuses)
                   VALUES (%s::uuid, NULL, NULL, 'update_plan', 'steps', %s, %s, %s, %s, %s, %s)""", snapshot)
        return None

    def prompt_score(self, rec: dict) -> Optional[str]:
        """A prompt's score on one dimension (plan decision 25): a number and a label keyed by run and turn, never the
        prompt. The prompt is identified by a hash of the run and the turn (no text, no content hash), stored as the
        run's `user` prompt in cc_prompt_usage so the prompt-effectiveness read finds it by run and turn. A scored
        run has seen a prompt, so a run still `unknown` for want of one gets its origin from its client (as the proxy:
        `human` for Claude Code, `script` for any other client), and its reason is cleared."""
        run = self.ensure_run(rec["run_id"], rec)
        if run is None:
            return "record_scope_mismatch"
        turn = int(rec["turn_seq"])
        if turn > INT4_MAX:
            return "invalid_field"
        h = EMBEDDED_PROMPT_PREFIX + hashlib.sha256(f"embedded-prompt:{run}:{turn}".encode()).hexdigest()[:12]
        span = str(uuid.uuid5(RUN_NS, f"prompt:{h}"))
        self.conn.execute(
            """INSERT INTO cc_prompt_usage (span_id, hash, kind, conversation_id, run_id, turn_seq)
               VALUES (%s::uuid, %s, 'user', '', %s::uuid, %s) ON CONFLICT (span_id, hash) DO NOTHING""",
            (span, h, run, turn))
        # cc_prompt_scores is shared by hash (the tenant role may only read it): the score is written afterwards on the
        # system connection (`_DashboardDB.write_embedded_prompt_scores`), for exactly this per-run hash
        self.prompt_scores.append((h, rec["dimension"], int(rec["score"])))
        self.conn.execute(
            """UPDATE cc_runs SET origin = CASE WHEN lower(replace(COALESCE(client, ''), '-', '_'))
                                                  IN ('', 'unknown', 'claude_code', 'claudecode') THEN 'human' ELSE 'script' END,
                                  origin_reason = ''
               WHERE run_id = %s::uuid AND COALESCE(origin, 'unknown') = 'unknown'""", (run,))
        return None

    def run_state(self, rec: dict) -> Optional[str]:
        """One run-state fact (ops slice O4, `cc/run-state-event/v1`; the Rust check refused every content field). Stored
        in the reducer's Fact shape; a heartbeat keeps one row per run, source and epoch (seq 0, the newest beat)."""
        run = self.ensure_run(rec["run_id"], rec, rec.get("parent_run_id"))
        if run is None:
            return "record_scope_mismatch"
        kind = rec["event"]
        seq = 0 if kind == "heartbeat" else int(rec["seq"])
        if seq > 9_007_199_254_740_991:
            return "invalid_field"
        fact = {"kind": kind, "run_id": run, "source": rec["source"], "seq": seq, "epoch": str(rec.get("epoch") or ""),
                "ts": int(rec["ts"]), "basis": rec["basis"],
                **{k: rec[k] for k in ("activity", "activity_id", "tool", "wait", "wait_ref", "outcome") if rec.get(k)}}
        self.conn.execute(
            """INSERT INTO cc_run_events (workspace_id, run_id, source, epoch, seq, ts, kind, basis, fact)
               VALUES (%s, %s::uuid, %s, %s, %s, to_timestamp(%s / 1000.0), %s, %s, %s::jsonb)
               ON CONFLICT (workspace_id, run_id, source, epoch, seq) DO UPDATE
               SET ts = GREATEST(cc_run_events.ts, EXCLUDED.ts),
                   fact = CASE WHEN EXCLUDED.ts > cc_run_events.ts THEN EXCLUDED.fact ELSE cc_run_events.fact END,
                   received_at = NOW()
               WHERE cc_run_events.kind = 'heartbeat'""",
            (self.ws, run, fact["source"], fact["epoch"], seq, fact["ts"], kind, fact["basis"], json.dumps(fact)))
        return None

    #: Keys of an accepted `exec` record that stay in the stored fact (everything not a column of its own).
    EXEC_FACT_KEYS = ("v", "retry_layer", "retry_reason", "backoff_ms", "error_class", "duration_ms", "request_id",
                      "policy_request_id", "tool", "basis", "decision_verified")

    def exec_event(self, rec: dict) -> Optional[str]:
        """One execution lifecycle event (`exec`, content-free: the Rust check refused every other field). Append-only
        and idempotent on (workspace, event_id): a repeat is accepted and stores nothing. The run is the root workflow
        run (another workspace's run is refused). `request_id` and `policy_request_id` are stored as given; readers
        join them only inside this workspace."""
        run = self.ensure_run(rec["run_id"], rec)
        if run is None:
            return "record_scope_mismatch"
        attempt = rec.get("attempt")
        if attempt is not None and attempt > INT4_MAX:
            return "invalid_field"
        fact = {k: rec[k] for k in self.EXEC_FACT_KEYS if rec.get(k) is not None}
        self.conn.execute(
            """INSERT INTO cc_exec_events (workspace_id, event_id, run_id, exec_id, parent_exec_id, type, phase, label,
                   op_id, attempt, ts, links, fact)
               VALUES (%s, %s, %s::uuid, %s, %s, %s, %s, %s, %s, %s, to_timestamp(%s / 1000.0), %s, %s::jsonb)
               ON CONFLICT (workspace_id, event_id) DO NOTHING""",
            (self.ws, rec["event_id"], run, rec["exec_id"], rec.get("parent_exec_id"), rec["type"], rec["phase"],
             rec.get("label"), rec.get("op_id"), attempt, int(rec["ts"]), list(rec.get("links") or []),
             json.dumps(fact)))
        if rec["type"] == "agent":
            self.agent_runs.add(run)
        return None

    def content(self, rec: dict) -> Optional[str]:
        """An accepted `content` record (opt-in capture): the ingest check already proved the server's own policy says on
        and not Sealed; the mode it is stored under is decided here again from the same policy (fail closed)."""
        if not self.content_policy["store"] or self.content_policy["mode"] == "sealed":
            return "content_not_permitted"
        run = self.ensure_run(rec["run_id"], rec) if rec.get("run_id") else self.host_run(rec)
        if run is None:
            return "record_scope_mismatch"
        ok = embedded_content.store(self.conn, self.ws, rec, request_uuid(self.ws, rec["request_id"]), run,
                                    self.content_policy["mode"])
        return None if ok else "content_not_permitted"

    def record_agent_facts(self) -> None:
        """Record the run->agent facts (agent, requests, cost) of the runs whose agent nodes this upload stored, so a
        view never has to read the tree first. Idempotent; in a savepoint, and never fails the upload."""
        from context_compiler import agent_registry
        for run in sorted(self.agent_runs):
            try:
                with self.conn.transaction():
                    app = self.conn.execute("SELECT application_id FROM cc_run_applications WHERE run_id = %s::uuid "
                                            "AND workspace_id = %s", (run, self.ws)).fetchone()
                    usage = agent_registry.observed(self.conn, self.ws, run) if app else {}
                    if usage:
                        agent_registry.record_run(self.conn, self.ws, app[0], run, usage)
            except Exception as e:  # noqa: BLE001 - derived facts; the lazy read fills them for a run that has none
                logger.warning("run agent facts not recorded: %s", type(e).__name__)

    def write(self, rec: dict) -> Optional[str]:
        return {"run_begin": self.run_begin, "run_end": self.run_end, "usage": self.usage, "decision": self.decision,
                "step": self.trace_step, "tool_decision": self.tool_decision, "event": self.event,
                "outcomes": self.outcomes, "agent": self.agent,
                "prompt_score": self.prompt_score, "run_state": self.run_state,
                "exec": self.exec_event, "content": self.content}[rec["kind"]](rec)


def count_events(conn: Any, counts: dict, workspace: str, token_id: Optional[str]) -> None:
    """Add `{(minute_epoch_s, outcome): n}` to cc_auth_events in the caller's transaction (ids and codes only)."""
    rows = [(int(m) // 60 * 60, o, workspace, token_id or "", min(n, INT4_MAX), INT4_MAX)
            for (m, o), n in counts.items() if LABEL_RE.fullmatch(o) and n > 0]
    if rows:
        with conn.cursor() as cur:
            cur.executemany("""INSERT INTO cc_auth_events (minute, outcome, workspace_id, token_id, count)
                               VALUES (to_timestamp(%s), %s, %s, %s, %s)
                               ON CONFLICT (minute, outcome, workspace_id, token_id)
                               DO UPDATE SET count = LEAST(cc_auth_events.count::bigint + EXCLUDED.count, %s)""",
                            rows)


def _hierarchy_version(conn: Any) -> int:
    from context_compiler import catalog_store
    return catalog_store.hierarchy_version(conn)


def _record_tool_check(conn: Any, caller: Caller, verdict: dict, now: float, policy_version: int,
                       agent: Optional[str] = None) -> None:
    """Records one Bedrock tool check like the SDK's execute decisions (key and reason code only, never a parameter): a
    denied call is one `cc_tool_access_decisions` row (phase `execute`, outcome `refused`), every call a per-minute
    count, the application use list's counters, and one `managed_tool_check` count in cc_auth_events (what the
    capability coverage reads as "this agent's tools are checked")."""
    from context_compiler import application_store, tool_access_store, use_list_store
    tool, allowed, code = str(verdict["tool"])[:128] or "-", bool(verdict["allowed"]), str(verdict["code"])[:32]
    minute = int(now) // 60 * 60
    if not allowed:
        tool_access_store.insert_decisions(conn, [{
            "request_id": str(uuid.uuid4()), "run_id": None, "workspace_id": caller.workspace,
            "principal_id": caller.principal, "chain": [caller.principal], "phase": "execute", "tool": tool,
            "outcome": "refused", "reason": code, "policy_version": int(policy_version)}])
    tool_access_store.upsert_minutes(conn, {(minute, caller.workspace, tool, "allowed" if allowed else "refused"): 1})
    try:
        app = application_store.resolve(conn, caller.workspace, caller.principal)
    except ws_store.WorkspaceWriteError:
        app = None
    if app is not None and tool != "-":
        pairs = use_list_store.verdict_pairs([tool] if allowed else [], [] if allowed else [{"key": tool, "reason": code}], [])
        use_minutes = {(minute, caller.workspace, app["application_id"], t, v, r or ""): 1 for t, v, r in pairs}
        if use_minutes:
            use_list_store.upsert_minutes(conn, use_minutes)
    count_events(conn, {(now, MANAGED_CHECK_OUTCOME): 1}, caller.workspace, caller.credential_id)
    # per agent (the name the caller sent, '' when none): what coverage credits tool governance from
    conn.execute(
        """INSERT INTO cc_managed_checks (minute, workspace_id, principal_id, agent, count)
           VALUES (to_timestamp(%s), %s, %s, %s, 1)
           ON CONFLICT (minute, workspace_id, principal_id, agent)
           DO UPDATE SET count = LEAST(cc_managed_checks.count::bigint + 1, %s)""",
        (minute, caller.workspace, caller.principal[:255], (agent or "")[:128], INT4_MAX))


def _write_records(conn: Any, caller: Caller, host_id: Optional[str], now: float, content: dict, accepted: Any,
                   refusals: list, usage_only: bool = False) -> "_Batch":
    """The shared writer of `/api/runtime/records` and the observe-only routes: stores the records the Rust check
    accepted, in the caller's transaction, and appends each refusal (`{index, code}`) to `refusals`. Returns the
    writer (already flushed)."""
    writer = _Batch(conn, caller, host_id, now)
    writer.content_policy = content
    for rec in accepted:
        refused_kind = usage_only and rec.get("kind") != "usage"
        code = "embedded_not_permitted" if refused_kind else writer.write(rec)
        if code is not None:
            refusals.append({"index": int(rec["index"]), "code": code})
    writer.flush()
    return writer


# --- observe-only ingest (Bedrock traces, OTLP; spec 2026-12-03) -------------------------------------------------------

def _claim_spans(conn: Any, workspace_id: str, keys: list) -> set:
    """Claims `(trace_id, span_id)` pairs for the workspace in `cc_otlp_spans_seen` (ids only): returns the pairs this
    call claimed first. A pair taken before (an exporter's retry) is not returned, so its records are not written or
    charged again. Runs in the caller's transaction, so a failed write releases its claims."""
    pairs = sorted({(str(t), str(s)) for t, s in keys})
    if not pairs:
        return set()
    rows = conn.execute(
        """INSERT INTO cc_otlp_spans_seen (workspace_id, trace_id, span_id)
           SELECT %s, u.t, u.s FROM unnest(%s::text[], %s::text[]) AS u(t, s)
           ON CONFLICT (workspace_id, trace_id, span_id) DO NOTHING RETURNING trace_id, span_id""",
        (workspace_id, [t for t, _ in pairs], [s for _, s in pairs])).fetchall()
    return {(str(t).strip(), str(s)) for t, s in rows}


def _write_observe_batch(conn: Any, workspace_id: str, batch: dict, claimed: set, *, caller: Caller,
                         now: Optional[float] = None, content: Optional[dict] = None) -> dict:
    """Writes a mapped observe-only batch (`{batch, span_keys, record_span}` from the Rust mapper) through the same
    check and writer as `/api/runtime/records`. A record that belongs to a span not in `claimed` (already taken) is
    skipped; a run-level record (no span) is always written (idempotent). Returns `{accepted, refused, skipped,
    refusals: [{index, code}]}` with indexes into the mapped batch. Raises Refused 503 `records_unavailable` when the
    check cannot run (nothing is written)."""
    if caller.workspace != workspace_id:
        raise Refused(403, "workspace_not_permitted")
    records, spans, keys = batch.get("batch") or [], batch.get("record_span") or [], batch.get("span_keys") or []
    now = time.time() if now is None else now
    keep: list = []
    agents: set = set()
    for i, rec in enumerate(records):
        span = spans[i] if i < len(spans) else None
        if span is None or (str(keys[span][0]), str(keys[span][1])) in claimed:
            keep.append(i)
            # an agent record of a replayed batch (nothing newly claimed) proposes nothing: a retry never bumps seen_count
            if (isinstance(rec, dict) and rec.get("kind") == "exec" and rec.get("type") == "agent" and rec.get("label")
                    and (span is not None or claimed)):
                agents.add(str(rec["label"]))
    skipped = len(records) - len(keep)
    if not keep:
        return {"accepted": 0, "refused": 0, "skipped": skipped, "refusals": [], "agents": []}
    if content is None:
        content = embedded_content.policy(conn, workspace_id, caller.principal)
    out = embedded_core.handle("ingest_check", batch=[records[i] for i in keep], facts={
        **caller.facts(), "content_store": content["store"], "content_mode": content["mode"]})
    if out.get("ok") is not True:
        logger.warning("observe-only batch not checked: %s", out.get("error") or out.get("refuse"))
        raise Refused(503, "records_unavailable", count=False, retry_after=5)
    refusals = [{"index": keep[int(r["index"])], "code": str(r["code"])} for r in out.get("refused") or ()]
    n_check_refused = len(refusals)
    accepted = [{**rec, "index": keep[int(rec["index"])]} for rec in out.get("accepted") or ()]
    writer_refusals: list = []
    _write_records(conn, caller, None, now, content, accepted, writer_refusals)
    refusals += writer_refusals
    refusals.sort(key=lambda r: r["index"])
    counts: dict = {}
    for r in refusals:  # prefixed like the host outcomes, so they never read as the credential's own auth failures
        label = (OBSERVE_OUTCOME_PREFIX + r["code"])[:32]
        counts[(now, label)] = counts.get((now, label), 0) + 1
    count_events(conn, counts, workspace_id, caller.credential_id)
    return {"accepted": len(accepted) - len(writer_refusals), "refused": n_check_refused + len(writer_refusals),
            "skipped": skipped, "refusals": refusals, "agents": sorted(agents)}


def _propose_agents(conn: Any, caller: Caller, names: list, framework: str) -> None:
    """An agent name seen in observed runs that the application does not list becomes a PENDING proposal (the existing
    proposal path, never a registration, never auto). Each in a savepoint; a failure is logged by type only and never
    fails the ingest."""
    if not names:
        return
    try:
        from context_compiler import agent_discovery, application_store
        app = application_store.resolve(conn, caller.workspace, caller.principal)
    except Exception as e:  # noqa: BLE001 - proposals are a convenience
        logger.warning("observed agents not proposed: %s", type(e).__name__)
        return
    if app is None:
        return
    for name in names[:20]:
        if not isinstance(name, str) or not AGENT_NAME_RE.fullmatch(name):
            continue  # an exporter's label that is not an agent name is never stored, not even as a proposal
        try:
            with conn.transaction():
                agent_discovery.propose_for(conn, caller.workspace, app, name[:128], framework, "", False, caller.principal)
        except Exception as e:  # noqa: BLE001
            logger.warning("observed agent not proposed: %s", type(e).__name__)


def _gunzip_limited(raw: bytes, limit: int) -> bytes:
    """gzip decode with a decoded-size cap (`too_large` 413 past it, `bad_body` 400 when not a gzip stream)."""
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = d.decompress(raw, limit + 1)
    except zlib.error:
        raise Refused(400, "bad_body", count=False) from None
    if len(out) > limit or d.unconsumed_tail:
        raise Refused(413, "too_large", count=False)
    if not d.eof:
        raise Refused(400, "bad_body", count=False)
    return out


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _otlp_response(request_media: str, rejected: int, message: str) -> Any:
    """The OTLP `ExportTraceServiceResponse` in the request's encoding: `partialSuccess` only when spans were rejected."""
    from starlette.responses import JSONResponse as _J, Response as _R
    if request_media == "application/json":
        return _J({"partialSuccess": {"rejectedSpans": rejected, "errorMessage": message}} if rejected
                  else {"partialSuccess": {}})
    if not rejected:
        return _R(b"", media_type="application/x-protobuf")
    msg = message.encode()
    # field 1 (partial_success, length-delimited) holding field 1 (rejected_spans, varint) and field 2 (error_message)
    inner = bytes([0x08]) + _varint(rejected) + bytes([0x12]) + _varint(len(msg)) + msg
    return _R(bytes([0x0A]) + _varint(len(inner)) + inner, media_type="application/x-protobuf")


#: OTLP/Bedrock whole-body refusals: fixed code -> HTTP status (never the input).
OBSERVE_REFUSALS = {"too_large": 413, "too_many_spans": 400, "bad_trace_id": 400, "bad_span_id": 400, "bad_json": 400,
                    "bad_protobuf": 400, "bad_trace": 400, "bad_input": 400, "unsupported_media": 415,
                    "bad_event": 400, "bad_body": 400}
MAX_OTLP_BYTES = 4 * 1024 * 1024
MAX_TRACE_BYTES = 1024 * 1024
MAX_TOOL_EVENT_BYTES = 256 * 1024
#: The cc_auth_events outcome that counts Bedrock tool checks (not an error: like the `host_` outcomes).
MANAGED_CHECK_OUTCOME = "managed_tool_check"
#: Observe-only batch refusal codes are stored in cc_auth_events as `observe_<code>` (at most 32 characters).
OBSERVE_OUTCOME_PREFIX = "observe_"
AGENT_NAME_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


def _decompress(raw: bytes, encoding: str) -> bytes:
    if encoding in ("", "identity"):
        return raw
    if encoding != "gzip":
        raise Refused(415, "unsupported_encoding", count=False)
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = d.decompress(raw, MAX_RECORDS_BYTES + 1)
    except zlib.error:
        raise Refused(400, "invalid_batch", count=False) from None
    if len(out) > MAX_RECORDS_BYTES or d.unconsumed_tail:
        raise Refused(413, "batch_too_large", count=False)
    if not d.eof:
        raise Refused(400, "invalid_batch", count=False)
    return out


# --- routes ----------------------------------------------------------------------------------------------------------

def register_routes(app: Any, get_db: Callable[[], Any], config_rules: Optional[Callable[[], Any]] = None,
                    keys: Optional[SigningKeys] = None, limiter: Optional[RateLimiter] = None) -> None:
    """Add the `/api/runtime/*` routes (see the module docs). `config_rules` returns cc.config.json's "rules" (the
    proxy's config rules); `keys` and `limiter` are injectable for tests (default: the environment, EM29 limits)."""
    from fastapi.responses import JSONResponse
    from starlette.concurrency import run_in_threadpool

    state = {"keys": keys if keys is not None else load_signing_keys(),
             "limiter": limiter or RateLimiter(), "resolver": None, "lock": threading.Lock(), "snapshots": None}
    #: The default limiter shares its counts through the dashboard's pool once one is there (shared mode, SO10); an
    #: injected one (tests) is left as given.
    share_limiter = limiter is None
    app.state.runtime_keys = state["keys"]
    app.state.runtime_limiter = state["limiter"]
    rules_of = config_rules or (lambda: None)

    def shared() -> bool:
        return getattr(app.state, "install_mode", "local") == "shared"

    def answer(code: str, status: int, retry_after: Optional[int] = None) -> Any:
        headers = {"Retry-After": str(retry_after)} if retry_after else None
        return JSONResponse(status_code=status, content={"error": code}, headers=headers)

    def resolver(db: Any) -> identity.WorkspaceTokenResolver:
        with state["lock"]:
            if state["resolver"] is None:
                state["resolver"] = identity.WorkspaceTokenResolver(db._pool, mode="shared", listen=False)
            return state["resolver"]

    def delegation(db: Any) -> identity.DelegationResolver:
        """AG34: the same ticket resolver as the proxy's (no listener here, so nothing is cached)."""
        res = resolver(db)
        with state["lock"]:
            if state.get("delegation") is None:
                state["delegation"] = identity.DelegationResolver(res)
            return state["delegation"]

    app.state.runtime_resolver = lambda: state["resolver"]
    from context_compiler import catalog_store
    state["snapshots"] = catalog_store.SnapshotCache("shared")

    def pool_of() -> Any:
        db = get_db()
        if db is None or not hasattr(db, "_pool") or getattr(db, "read_only", False):
            raise Refused(503, "runtime_unavailable", count=False)
        if share_limiter and shared() and state["limiter"].sync is None:
            try:
                state["limiter"].share(db._pool)
            except Exception as e:  # noqa: BLE001 - the limiter keeps counting locally
                logger.warning("runtime rate limits not shared: %s", type(e).__name__)
        return db

    def sync_config(db: Any) -> None:
        """cc.config.json's rules digest, before the epoch or a bundle is read (own committed transaction)."""
        with db._pool.connection() as conn:
            sync_config_digest(conn, rules_of)
            conn.commit()

    def addr(request: Request) -> str:
        return request.client.host if request.client else ""

    def record(db: Any, code: str, workspace: Optional[str], token_id: Optional[str]) -> None:
        try:
            identity.record_auth_event(db._pool, code, workspace, token_id)
        except Exception as e:  # noqa: BLE001 - counting never fails a request
            logger.warning("runtime auth event not counted: %s", type(e).__name__)

    def authenticate(db: Any, request: Request, cls: str) -> Caller:
        """The caller the credentials prove (see the module docs), rate limited per credential."""
        res = resolver(db)
        ident = res.resolve(request.headers, addr(request))
        if isinstance(ident, identity.Refusal):
            raise Refused(ident.status, ident.reason)
        if ident.kind != identity.CREDENTIAL_KIND or not ident.credential_id:
            raise Refused(403, "workspace_not_permitted")
        lim = state["limiter"]
        if cls in PER_HOST_CLASSES:
            hid = request.headers.get(HOST_HEADER) or ""
            where = hid if rs.HOST_RE.fullmatch(hid) else "addr:" + addr(request)
            wait = lim.hit_host(cls, ident.credential_id, where)
        else:
            wait = lim.hit(cls, ident.credential_id)
        if wait is not None:
            raise Refused(429, "rate_limited", count=False, retry_after=wait)
        workspace, person, user_token_id = ident.workspace, None, None
        n_user = identity.forwarded_counts(request.headers)["user_token"]
        if n_user > 1:
            raise Refused(401, "ambiguous_credential")
        if identity.delegation_count(request.headers):
            # AG34: an embedded agent's policy fetch under a delegation ticket (`rt.acting_under(ticket)`): the
            # ticket is admitted by the proxy's resolver (with this agent credential as its audience) and the bundle
            # is compiled for the ticket's chain. Never on another route, never with a forwarded user token.
            if cls != "policy" or n_user:
                raise Refused(403, "delegation_not_permitted")
            got = delegation(db).resolve(request.headers, addr(request))
            if isinstance(got, identity.Refusal):
                raise Refused(got.status, got.reason)
            if got.credential_id != ident.credential_id or got.workspace != workspace:
                raise Refused(401, "ticket_audience_mismatch")
            asked = request.query_params.get("workspace")
            if asked is not None and asked != workspace:
                raise Refused(403, "workspace_not_permitted")
            with db._pool.connection() as conn:
                row = conn.execute("SELECT org_id, name, status FROM cc_workspaces WHERE workspace_id = %s",
                                   (workspace,)).fetchone()
                conn.rollback()
            if row is None or row[2] != "active":
                raise Refused(403, "workspace_not_permitted")
            expires = (got.delegation or {}).get("expires_at")
            if not isinstance(expires, int) or isinstance(expires, bool):
                raise Refused(503, "delegation_unavailable")  # fail closed: never a bundle without its bound
            return Caller(ident.principal_id, ident.credential_id, workspace, row[0],
                          unicodedata.normalize("NFC", row[1] or ""), delegated=tuple(got.chain), not_after=expires)
        if n_user == 1:
            got = res.resolve_person(identity.forwarded_value(request.headers, USER_TOKEN_HEADER))
            if isinstance(got, identity.Refusal):
                raise Refused(got.status, got.reason)
            entry, user_token_id = got
            person, workspace = entry.principal, entry.facts.get("workspace")
            if person == ident.principal_id:
                raise Refused(403, "forwarded_identity_not_permitted")
        asked = request.query_params.get("workspace")
        if asked is not None and asked != workspace:
            raise Refused(403, "workspace_not_permitted")
        with db._pool.connection() as conn:
            row = conn.execute("SELECT org_id, name, status FROM cc_workspaces WHERE workspace_id = %s",
                               (workspace,)).fetchone()
            if row is None or row[2] != "active":
                raise Refused(403, "workspace_not_permitted")
            if person is not None:
                from context_compiler.dashboard.scope import is_member
                snap = state["snapshots"].get(conn)
                if not is_member(snap, _principal2(conn, ident.principal_id), workspace):
                    raise Refused(403, "workspace_not_permitted")
            from context_compiler import application_store
            try:
                application_store.resolve(conn, workspace, ident.principal_id)
            except ws_store.WorkspaceWriteError:
                raise Refused(403, "application_not_permitted") from None
            conn.rollback()
        return Caller(ident.principal_id, ident.credential_id, workspace, row[0],
                      unicodedata.normalize("NFC", row[1] or ""), person, user_token_id)

    # -- keys --
    @app.get("/api/runtime/keys")
    async def runtime_keys(request: Request):
        if not shared():
            return answer("runtime_shared_only", 404)
        wait = state["limiter"].hit("keys", addr(request))
        if wait is not None:
            return answer("rate_limited", 429, wait)
        k = state["keys"]
        if not k.ready:
            return answer("runtime_not_configured", 503)
        return {"iss": k.iss, "keys": [dict(p) for p in k.public]}

    async def with_caller(request: Request, cls: str, fn: Callable[[Any, Caller], Any]) -> Any:
        if not shared():
            return answer("runtime_shared_only", 404)
        if not state["keys"].ready:
            return answer("runtime_not_configured", 503)
        db, caller = None, None
        try:
            db = pool_of()
            caller = await run_in_threadpool(authenticate, db, request, cls)
            return await run_in_threadpool(fn, db, caller)
        except Refused as e:
            if e.count and db is not None:
                record(db, e.code, caller.workspace if caller else None, caller.credential_id if caller else None)
            return answer(e.code, e.status, e.retry_after)
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("runtime request failed: %s", type(e).__name__)
            return answer("runtime_unavailable", 503, 5)

    # -- policy --
    @app.get("/api/runtime/policy")
    async def runtime_policy(request: Request):
        if not shared():
            return answer("runtime_shared_only", 404)
        if not state["keys"].ready:
            return answer("runtime_not_configured", 503)
        try:
            host = _host(request.headers, required=False)
        except Refused as e:
            return answer(e.code, e.status)

        def build(db: Any, caller: Caller) -> Any:
            k, now = state["keys"], time.time()
            sync_config(db)
            with db._pool.connection() as conn:
                conn.commit()
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                req = compile_input(conn, caller, k, now, rules_of)
                conn.rollback()
            # an SDK without the use-list capability: observe omits the list (and notes it); enforce fails closed
            sdk_check = None
            if "use_list" in req and CAP_USE_LIST not in {
                    c.strip() for c in (request.headers.get(CAPS_HEADER) or "").split(",")}:
                if req["use_list"].get("mode") == "enforce":
                    sdk_check = "sdk_too_old_for_use_list"
                else:
                    sdk_check = "sdk_too_old_to_report_would_deny"
                    req.pop("use_list")
                    req.pop("config_version", None)
            if "use_list" in req or sdk_check:
                from context_compiler import use_list_store
                with db._pool.connection() as conn:
                    use_list_store.note_sdk(conn, caller.principal, sdk_check)
                    conn.commit()
            if sdk_check == "sdk_too_old_for_use_list":
                raise Refused(409, "sdk_too_old_for_use_list")
            out = embedded_core.handle("bundle_compile", **req)
            if out.get("ok") is not True:
                code, status = out.get("refuse") or out.get("error"), out.get("status")
                if code in ("workspace_not_permitted", "embedded_not_permitted", "bundle_too_large") \
                        and status in (403, 413):
                    raise Refused(status, code)
                logger.warning("bundle not compiled: %s", code)
                raise Refused(503, "policy_unavailable", count=False)
            signed = embedded_core.runtime_sign(kind="bundle", seed=k.seed, kid=k.kid, payload=out["payload"])
            if signed.get("ok") is not True or not isinstance(signed.get("token"), str):
                code = signed.get("error") or signed.get("refuse")
                if code == "bundle_too_large":
                    raise Refused(413, "bundle_too_large")
                logger.warning("bundle not signed: %s", code)
                raise Refused(503, "policy_unavailable", count=False)
            if host is not None:
                with db._pool.connection() as conn:
                    _upsert_host(conn, caller, host, now)
                    conn.commit()
            return {"bundle": signed["token"], "now": int(now)}

        return await with_caller(request, "policy", build)

    # -- epoch --
    @app.get("/api/runtime/epoch")
    async def runtime_epoch(request: Request):
        def read(db: Any, caller: Caller) -> Any:
            from context_compiler import catalog_store
            sync_config(db)
            with db._pool.connection() as conn:
                out = {"auth_epoch": ws_store.current_epoch(conn),
                       "policy_version": catalog_store.hierarchy_version(conn), "now": int(time.time())}
                conn.rollback()
            return out

        return await with_caller(request, "epoch", read)

    @app.get("/api/runtime/application")
    async def runtime_application(request: Request):
        def read(db, caller):
            from context_compiler import application_store
            with db._pool.connection() as conn:
                try:
                    out = application_store.resolve(conn, caller.workspace, caller.principal,
                                                    request.query_params.get("agent"))
                except ws_store.WorkspaceWriteError as error:
                    # name the actual reason: an agent id missing from the application's saved settings is fixable
                    code = str(error) if str(error) == "agent_not_registered" else "application_not_permitted"
                    raise Refused(403, code) from None
                conn.rollback()
            if out is None:
                raise Refused(404, "application_not_registered")
            from context_compiler import client_profiles
            out["profile"] = client_profiles.resolve("", "", out["client_profile"])["profile"]
            return out
        return await with_caller(request, "epoch", read)

    @app.get("/api/runtime/skills")
    async def runtime_skills(request: Request):
        """The skills the caller's application use list delivers (the skills gate: Rust decides each by name)."""
        def read(db, caller):
            from context_compiler import use_list_store
            agent = request.query_params.get("agent")
            with db._pool.connection() as conn:
                try:
                    out = use_list_store.deliver_skills(conn, caller.workspace, caller.principal, agent)
                except ws_store.WorkspaceWriteError as error:
                    code = str(error)
                    raise Refused(403 if code in ("agent_not_registered", "application_not_permitted") else 400,
                                  code) from None
                conn.commit()
            if out is None:
                raise Refused(404, "application_not_registered")
            return out
        return await with_caller(request, "epoch", read)

    @app.post('/api/runtime/agents/heartbeat')
    async def agent_heartbeat(request: Request):
        raw = await request.body()
        def write(db, caller):
            from context_compiler import agent_presence
            if len(raw) > agent_presence.policy()['max_body_bytes']:
                raise Refused(413, 'request_too_large')
            try:
                body = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                raise Refused(400, 'invalid_agent_heartbeat') from None
            with db._pool.connection() as conn:
                try:
                    out = agent_presence.beat(conn, caller.workspace, caller.principal, body)
                except ws_store.WorkspaceWriteError as error:
                    raise Refused(403 if str(error) in ('application_not_registered', 'agent_not_registered', 'application_not_permitted') else 400, str(error)) from None
                conn.commit()
                return out
        return await with_caller(request, 'presence', write)

    @app.post('/api/runtime/application/proposals')
    async def application_proposal(request: Request):
        """An SDK with no application bound reports the framework it detected: a PENDING proposal for an admin, never an
        application (application_discovery). A workspace that does not permit embedded callers refuses it."""
        raw = await request.body()
        def write(db, caller):
            from context_compiler import application_discovery as discovery
            if len(raw) > 2048:
                raise Refused(413, 'request_too_large')
            try:
                body = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                raise Refused(400, 'invalid_application_proposal') from None
            with db._pool.connection() as conn:
                try:
                    out = discovery.propose(conn, caller.workspace, caller.principal, body)
                except ws_store.WorkspaceWriteError as error:
                    raise Refused(403 if str(error) == 'embedded_not_permitted' else 400, str(error)) from None
                conn.commit()
                return out
        return await with_caller(request, 'presence', write)

    @app.post('/api/runtime/agent/proposals')
    async def agent_proposal(request: Request):
        """An SDK whose application does not list an agent id reports it: a PENDING proposal for an admin, never a
        registration (agent_discovery), unless the workspace allows auto registration and the SDK asked for it."""
        raw = await request.body()
        def write(db, caller):
            from context_compiler import agent_discovery as agents
            if len(raw) > 2048:
                raise Refused(413, 'request_too_large')
            try:
                body = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                raise Refused(400, 'invalid_agent_proposal') from None
            with db._pool.connection() as conn:
                try:
                    out = agents.propose(conn, caller.workspace, caller.principal, body)
                except ws_store.WorkspaceWriteError as error:
                    code = str(error)
                    raise Refused(403 if code in ('embedded_not_permitted', 'application_not_registered') else 400, code) from None
                except RuntimeError:
                    raise Refused(503, 'presence_core_unavailable') from None
                conn.commit()
                return out
        return await with_caller(request, 'presence', write)

    # -- lease --
    @app.post("/api/runtime/lease")
    async def runtime_lease(request: Request):
        if not shared():
            return answer("runtime_shared_only", 404)
        if not state["keys"].ready:
            return answer("runtime_not_configured", 503)
        try:
            host = _host(request.headers, required=True)
            raw = await request.body()
            if len(raw) > 4096:
                raise Refused(413, "request_too_large", count=False)
            body = json.loads(raw or b"null")
            if not isinstance(body, dict) or body.get("op") not in ("grant", "settle") \
                    or set(body) - {"op", "lease_id"} or (body["op"] == "settle") != ("lease_id" in body) \
                    or ("lease_id" in body and not isinstance(body["lease_id"], str)):
                raise Refused(400, "invalid_request", count=False)
        except Refused as e:
            return answer(e.code, e.status)
        except ValueError:
            return answer("invalid_request", 400)

        def lease(db: Any, caller: Caller) -> Any:
            k, now = state["keys"], time.time()
            with db._pool.connection() as conn:
                if body["op"] == "grant":
                    _embedded_permitted(conn, caller)
                _upsert_host(conn, caller, host, now)
                if body["op"] == "settle":
                    try:
                        out = rs.settle_lease(conn, caller.workspace, body["lease_id"], now, host["host_id"])
                    except rs.RuntimeStoreError as e:
                        code = str(e)
                        if code == "lease_settlement_late":
                            conn.commit()  # the expiry this settle applied stands (charged in full)
                            raise Refused(409, code) from None
                        conn.rollback()
                        raise Refused(404 if code == "lease_not_found" else 400, code) from None
                    conn.commit()
                    return {"lease_id": out["lease_id"], "state": out["state"], "now": int(now)}
                try:
                    got = rs.grant_lease(conn, caller.workspace, host["host_id"], now)
                except rs.RuntimeStoreError as e:
                    conn.rollback()
                    code = str(e)
                    if code == "host_conflict":
                        raise Refused(409, code) from None
                    raise Refused(503, "lease_unavailable", count=False, retry_after=5) from None
                if not got["ok"]:
                    conn.commit()
                    return {"lease": None, "reason": got["reason"], "now": int(now)}
                payload = {**got["lease"], "iss": k.iss, "aud": list(caller.aud)}
                signed = embedded_core.runtime_sign(kind="lease", seed=k.seed, kid=k.kid, payload=payload)
                if signed.get("ok") is not True or not isinstance(signed.get("token"), str):
                    conn.rollback()
                    logger.warning("lease not signed: %s", signed.get("error") or signed.get("refuse"))
                    raise Refused(503, "lease_unavailable", count=False, retry_after=5)
                conn.commit()
                return {"lease": signed["token"], "reason": got["reason"], "now": int(now)}

        return await with_caller(request, "lease", lease)

    @app.post("/api/runtime/evaluations")
    async def runtime_evaluations(request: Request):
        from context_compiler import eval_ingest as ei
        if not shared():
            return answer('runtime_shared_only', 404)
        if not state['keys'].ready:
            return answer('runtime_not_configured', 503)
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > 32768:
                return answer('evaluation_too_large', 413)
        def upload_evaluation(db, caller):
            if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
                raise Refused(415, 'evaluation_json_required', count=False)
            try:
                body = ei.validate(json.loads(bytes(raw)))
            except (ValueError, RecursionError) as error:
                raise Refused(422, error.code if isinstance(error, ei.ResultError) else 'evaluation_invalid', count=False)
            with db._pool.connection() as conn, conn.transaction():
                if not _placement_ok(conn, caller):
                    raise Refused(403, 'embedded_not_permitted')
                source = run_uuid(caller.workspace, body['run_id'])
                owner = conn.execute(OWNER_SQL, (source,)).fetchone()
                if not _owns(conn, owner, caller):
                    raise Refused(404, 'evaluation_source_not_found', count=False)
                namespace = catalog_store.namespace_of_run(conn, source)
                from context_compiler import catalog
                snapshot = state['snapshots'].get(conn)
                chain = [_principal2(conn, principal) for principal in caller.chain]
                if not catalog.ws_decide(snapshot, chain, caller.workspace, namespace, 'read').get('allowed'):
                    raise Refused(403, 'evaluation_scope_not_permitted')
                try:
                    return ei.persist(conn, caller.workspace, source, namespace, body)
                except ei.ResultError as error:
                    raise Refused(error.status, error.code, count=False) from None
        return await with_caller(request, 'records', upload_evaluation)

    @app.post('/api/runtime/application/evaluate')
    async def runtime_application_evaluate(request: Request):
        from context_compiler import application_eval as ae
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > 131072:
                return answer('evaluation_too_large', 413)
        def evaluate(db, caller):
            if request.headers.get('content-type', '').split(';', 1)[0].strip().lower() != 'application/json':
                raise Refused(415, 'evaluation_json_required', count=False)
            try:
                body = json.loads(bytes(raw))
            except (ValueError, RecursionError):
                raise Refused(422, 'evaluation_invalid', count=False) from None
            if not isinstance(body, dict) or not isinstance(body.get('run_id'), str) or not rs.ID_RE.fullmatch(body['run_id']):
                raise Refused(422, 'evaluation_run_id_invalid', count=False)
            with db._pool.connection() as conn:
                source = run_uuid(caller.workspace, body['run_id'])
                owner = conn.execute(OWNER_SQL, (source,)).fetchone()
                if not _owns(conn, owner, caller):
                    raise Refused(404, 'evaluation_source_not_found', count=False)
                namespace = catalog_store.namespace_of_run(conn, source)
                from context_compiler import catalog
                snapshot = state['snapshots'].get(conn)
                chain = [_principal2(conn, principal) for principal in caller.chain]
                if not catalog.ws_decide(snapshot, chain, caller.workspace, namespace, 'read').get('allowed'):
                    raise Refused(403, 'evaluation_scope_not_permitted')
                try:
                    return ae.execute(conn, caller.workspace, caller.principal, source, namespace, body, connection=db._pool.connection)
                except ae.EvaluationError as error:
                    raise Refused(error.status, error.code, count=False) from None
                except ws_store.WorkspaceWriteError:
                    raise Refused(403, 'application_not_permitted') from None
                except (ValueError, TypeError):
                    raise Refused(422, 'evaluation_invalid', count=False) from None
        return await with_caller(request, 'records', evaluate)

    # -- tamper evidence of usage batches (cc-embed signing: Rust signs and verifies, this only reads and records) --
    def _bearer(value: Optional[str]) -> Optional[str]:
        return value[7:].strip() if isinstance(value, str) and value[:7].lower() == "bearer " else None

    def batch_trust(conn: Any, caller: Caller, host_id: str, batch: list, sig: tuple) -> dict:
        """Rust's verdict for one upload: `{status, accept, signature_ok, label, flagged}`. Host facts are what this
        control plane accepted before from the host (never what the client says)."""
        signature, seq_raw, token = sig
        seq: Optional[int] = None
        if seq_raw is not None:
            seq = int(seq_raw) if seq_raw.strip().isdigit() and len(seq_raw.strip()) <= 16 else 0
        row = conn.execute(
            "SELECT COALESCE(MAX(batch_seq), 0), COALESCE(BOOL_OR(batch_seq = %s), FALSE), "
            "COALESCE(BOOL_OR(signature_ok IS TRUE), FALSE) FROM cc_ingest_batches "
            "WHERE workspace_id = %s AND host_id = %s AND accepted AND batch_seq > 0",
            (seq or 0, caller.workspace, host_id)).fetchone()
        signed_before = bool(row[2])
        signed = signature is not None or seq_raw is not None
        req = {"token": token or "-", "host_id": host_id, "batch": batch if signed else [],
               "host": {"max_seq": int(row[0]) or None, "seq_seen": bool(row[1]), "signed_before": signed_before}}
        if signature is not None:
            req["signature"] = signature[:128]
        if seq is not None:
            req["seq"] = seq
        out = embedded_core.handle("batch_verify", **req)
        if out.get("ok") is not True:  # fail closed: a core that cannot answer accepts nothing it cannot vouch for
            return {"status": "bad_signature" if signed else "unsigned", "accept": not signed, "signature_ok": False if signed else None,
                    "label": "client_reported_unsigned", "flagged": True}
        return out

    def record_batch(conn: Any, caller: Caller, host_id: str, seq_raw: Optional[str], trust: dict, rows: int, accepted: bool) -> bool:
        """One `cc_ingest_batches` row. False when an accepted signed sequence number was already there (a race)."""
        seq = int(seq_raw) if seq_raw is not None and seq_raw.strip().isdigit() and len(seq_raw.strip()) <= 16 else 0
        seq_for_row = seq if trust.get("signature_ok") is not None else 0  # an unsigned batch has no sequence number of its own
        cur = conn.execute(
            "INSERT INTO cc_ingest_batches (workspace_id, host_id, batch_seq, status, signature_ok, accepted, row_count) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING 1",
            (caller.workspace, host_id, seq_for_row, str(trust["status"])[:24], trust.get("signature_ok"), accepted, int(rows)))
        return cur.fetchone() is not None

    def mark_runs(conn: Any, writer: Any, trust: dict) -> None:
        """The runs this upload wrote carry how it was uploaded: signed, unsigned, or mixed over several uploads."""
        runs = [r for r, ok in writer.runs.items() if ok]
        if not runs:
            return
        mine = "signed" if trust["label"] == "client_reported" else "unsigned"
        try:
            with conn.transaction():
                conn.execute("UPDATE cc_runs SET ingest_trust = CASE WHEN ingest_trust IS NULL OR ingest_trust = %s THEN %s "
                             "ELSE 'mixed' END WHERE run_id = ANY(%s::uuid[])", (mine, mine, runs))
        except Exception as e:  # noqa: BLE001 - a database without the column: the label stays unsigned (the weaker one)
            logger.warning("ingest trust not marked: %s", type(e).__name__)

    # -- records --
    @app.post("/api/runtime/records")
    async def runtime_records(request: Request):
        if not shared():
            return answer("runtime_shared_only", 404)
        if not state["keys"].ready:
            return answer("runtime_not_configured", 503)
        try:
            host = _host(request.headers, required=True)
            key = request.headers.get(IDEMPOTENCY_HEADER)
            if not isinstance(key, str) or not rs.ID_RE.fullmatch(key):
                raise Refused(400, "idempotency_key_required", count=False)
            raw = bytearray()
            async for chunk in request.stream():
                raw += chunk
                if len(raw) > MAX_RECORDS_BYTES:
                    raise Refused(413, "batch_too_large", count=False)
            text = _decompress(bytes(raw), (request.headers.get("content-encoding") or "").strip().lower())
            try:
                batch = json.loads(text)
            except (ValueError, UnicodeDecodeError, RecursionError):
                raise Refused(400, "invalid_batch", count=False) from None
            if not isinstance(batch, list):
                raise Refused(400, "invalid_batch", count=False)
        except Refused as e:
            return answer(e.code, e.status)

        sig_headers = (request.headers.get(SIG_HEADER), request.headers.get(SEQ_HEADER),
                       request.headers.get("x-cc-token") or _bearer(request.headers.get("authorization")))

        def upload(db: Any, caller: Caller) -> Any:
            now = time.time()
            with db._pool.connection() as conn:
                try:
                    # after a placement flip only usage is taken (calls already made are charged, like a settlement)
                    usage_only = not _placement_ok(conn, caller)
                    if usage_only and not any(isinstance(r, dict) and r.get("kind") == "usage" for r in batch):
                        raise Refused(403, "embedded_not_permitted")
                    _upsert_host(conn, caller, host, now)
                    seen = rs.claim_batch(conn, caller.workspace, host["host_id"], key, now)
                    if seen is not None:
                        conn.rollback()
                        return {**seen, "refusals": [], "replayed": True}
                    # tamper evidence (cc-embed signing): the batch's signature and sequence number, decided by Rust
                    trust = batch_trust(conn, caller, host["host_id"], batch, sig_headers)
                    if not trust["accept"]:
                        conn.rollback()
                        record_batch(conn, caller, host["host_id"], sig_headers[1], trust, 0, False)
                        conn.commit()
                        raise Refused(409 if trust["status"] == "replayed" else 400,
                                      "batch_replayed" if trust["status"] == "replayed" else "batch_signature_invalid",
                                      count=False)
                    content = embedded_content.policy(conn, caller.workspace, caller.principal)
                    out = embedded_core.handle("ingest_check", batch=batch, facts={
                        **caller.facts(), "content_store": content["store"], "content_mode": content["mode"]})
                    if out.get("ok") is not True:
                        code = out.get("error") or out.get("refuse")
                        conn.rollback()
                        if code in ("batch_too_large", "invalid_batch"):
                            raise Refused(413 if code == "batch_too_large" else 400, code, count=False)
                        logger.warning("records not checked: %s", code)
                        raise Refused(503, "records_unavailable", count=False, retry_after=5)
                    refusals = [{"index": int(r["index"]), "code": str(r["code"])} for r in out.get("refused") or ()]
                    writer = _write_records(conn, caller, host["host_id"], now, content, out.get("accepted") or (),
                                            refusals, usage_only)
                    refusals.sort(key=lambda r: r["index"])
                    accepted = len(out.get("accepted") or ()) - (len(refusals) - len(out.get("refused") or ()))
                    if not record_batch(conn, caller, host["host_id"], sig_headers[1], trust, accepted, True):
                        conn.rollback()  # a concurrent upload of the same sequence number won: this one is a replay
                        raise Refused(409, "batch_replayed", count=False)
                    mark_runs(conn, writer, trust)
                    counts: dict = {}
                    for r in refusals:
                        counts[(now, r["code"])] = counts.get((now, r["code"]), 0) + 1
                    count_events(conn, counts, caller.workspace, caller.credential_id)
                    rs.finish_batch(conn, caller.workspace, host["host_id"], key, accepted, len(refusals))
                    rs.count_host(conn, caller.workspace, host["host_id"], accepted, len(refusals))
                    conn.commit()
                    if writer.prompt_scores:
                        try:
                            db.write_embedded_prompt_scores(writer.prompt_scores)
                        except Exception as e:  # noqa: BLE001 - the upload stands; a score row is a convenience
                            logger.warning("embedded prompt scores not written: %s", type(e).__name__)
                except rs.RuntimeStoreError as e:
                    conn.rollback()
                    code = str(e)
                    raise Refused(409 if code == "host_conflict" else 400, code) from None
                except BaseException:
                    conn.rollback()
                    raise
            return {"accepted": accepted, "refused": len(refusals), "refusals": refusals}

        return await with_caller(request, "records", upload)

    # -- observe-only sources: OTLP traces and Bedrock Agents (spec 2026-12-03) --
    async def observe_flow(request: Request, cls: str, cap: int, work: Callable[[Any, Caller, bytes], Any], *,
                           any_mode: bool, pre: Optional[Callable[[], None]] = None) -> Any:
        """Authenticate (application token, rate limited per credential), then read the body up to `cap` bytes (an
        unauthenticated request's body is never read), then `work(db, caller, raw)` in a worker thread. The OTLP routes
        run in both install modes (`any_mode`); the Bedrock routes only in shared mode. Every refusal is a fixed code."""
        if not any_mode and not shared():
            return answer("runtime_shared_only", 404)
        if not any_mode and not state["keys"].ready:
            return answer("runtime_not_configured", 503)
        db, caller = None, None
        try:
            db = pool_of()
            caller = await run_in_threadpool(authenticate, db, request, cls)
            if pre is not None:
                pre()
            length = request.headers.get("content-length")
            if length is not None and length.isdigit() and int(length) > cap:
                raise Refused(413, "too_large", count=False)
            raw = bytearray()
            async for chunk in request.stream():
                raw += chunk
                if len(raw) > cap:
                    raise Refused(413, "too_large", count=False)
            return await run_in_threadpool(work, db, caller, bytes(raw))
        except Refused as e:
            if e.count and db is not None:
                record(db, e.code, caller.workspace if caller else None, caller.credential_id if caller else None)
            return answer(e.code, e.status, e.retry_after)
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("observe-only request failed: %s", type(e).__name__)
            return answer("runtime_unavailable", 503, 5)

    def decoded(raw: bytes, request: Request, limit: int) -> bytes:
        enc = (request.headers.get("content-encoding") or "").strip().lower()
        if enc in ("", "identity"):
            body = raw
        elif enc == "gzip":
            body = _gunzip_limited(raw, limit)
        else:
            raise Refused(415, "unsupported_encoding", count=False)
        if len(body) > limit:
            raise Refused(413, "too_large", count=False)
        return body

    def mapped_or_refuse(out: dict) -> dict:
        code = out.get("error")
        if code is None:
            return out
        status = OBSERVE_REFUSALS.get(code)
        if status is None:
            logger.warning("observe-only batch not mapped: %s", code)
            raise Refused(503, "records_unavailable", count=False, retry_after=5)
        raise Refused(status, code, count=False)

    def content_policy(db: Any, caller: Caller) -> dict:
        with db._pool.connection() as conn:
            pol = embedded_content.policy(conn, caller.workspace, caller.principal)
            conn.rollback()
        return pol

    def ingest_mapped(db: Any, caller: Caller, mapped: dict, content: dict, framework: str) -> tuple:
        """Claims the spans, writes the unclaimed-before records and proposes unknown agents, in one transaction."""
        with db._pool.connection() as conn:
            try:
                keys = [(str(t), str(s)) for t, s in mapped.get("span_keys") or ()]
                claimed = _claim_spans(conn, caller.workspace, keys)
                out = _write_observe_batch(conn, caller.workspace, mapped, claimed, caller=caller, content=content)
                _propose_agents(conn, caller, out.get("agents") or [], framework)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return out, len(keys) - len(claimed)

    def media_of(request: Request) -> str:
        return (request.headers.get("content-type") or "").split(";")[0].strip().lower()

    @app.post("/v1/traces")
    @app.post("/api/otlp/v1/traces")
    async def otlp_traces(request: Request):
        media = media_of(request)

        def pre() -> None:
            if media not in ("application/json", "application/x-protobuf"):
                raise Refused(415, "unsupported_media", count=False)

        def work(db: Any, caller: Caller, raw: bytes) -> Any:
            body = decoded(raw, request, MAX_OTLP_BYTES)
            content = content_policy(db, caller)
            mapped = mapped_or_refuse(embedded_core.otlp_map(caller.workspace, body, media, content["store"]))
            out, _ = ingest_mapped(db, caller, mapped, content, "otlp")
            spans = mapped.get("record_span") or []
            rejected = {spans[r["index"]] for r in out["refusals"] if r["index"] < len(spans) and spans[r["index"]] is not None}
            message = ",".join(sorted({r["code"] for r in out["refusals"]}))[:200]
            return _otlp_response(media, len(rejected), message)

        return await observe_flow(request, "otlp", MAX_OTLP_BYTES, work, any_mode=True, pre=pre)

    @app.post("/api/otlp/v1/steps")
    async def otlp_steps(request: Request):
        """Span-SDK steps: OTLP/HTTP JSON spans (<= 1 MiB, <= 512 spans, gzip ok) written as execution-trace steps
        (`app` / `llm_ext`). JSON only (protobuf: 415); content attributes are dropped by the core."""
        media = media_of(request)

        def pre() -> None:
            if media != "application/json":
                raise Refused(415, "unsupported_media", count=False)

        def work(db: Any, caller: Caller, raw: bytes) -> Any:
            body = decoded(raw, request, span_ingest_mod.MAX_BODY)
            content = content_policy(db, caller)
            mapped = span_ingest_mod.map_body(caller.workspace, body, content["store"])
            code = mapped.get("error")
            if code is not None:
                raise Refused(span_ingest_mod.REFUSALS.get(code, 503), code if code in span_ingest_mod.REFUSALS
                              else "records_unavailable", count=False)
            with db._pool.connection() as conn:
                try:
                    accepted, duplicates = span_ingest_mod.write_steps(conn, caller.workspace, mapped)
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
            return {"accepted": accepted, "rejected": int(mapped.get("rejected") or 0), "duplicates": duplicates}

        return await observe_flow(request, "otlp", span_ingest_mod.MAX_BODY, work, any_mode=True, pre=pre)

    #: The compiled bundle payload per credential (`{credential_id: (payload_json, expires, epoch, version)}`): reused
    #: while the auth epoch and the policy version stand and the bundle's own lifetime has not passed.
    tool_bundles: dict = {}
    tool_bundles_lock = threading.Lock()

    def tool_bundle(db: Any, caller: Caller) -> tuple:
        k, now = state["keys"], time.time()
        with db._pool.connection() as conn:
            epoch, version = ws_store.current_epoch(conn), _hierarchy_version(conn)
            conn.rollback()
        with tool_bundles_lock:
            hit = tool_bundles.get(caller.credential_id)
        if hit is not None and hit[1] > now and hit[2] == epoch and hit[3] == version and hit[4] == caller.chain:
            return hit[0], version
        sync_config(db)
        with db._pool.connection() as conn:
            conn.commit()
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            req = compile_input(conn, caller, k, now, rules_of)
            conn.rollback()
        out = embedded_core.handle("bundle_compile", **req)
        if out.get("ok") is not True:
            logger.warning("tool-check bundle not compiled: %s", out.get("refuse") or out.get("error"))
            raise Refused(503, "policy_unavailable", count=False)
        payload = out["payload"]
        ttl = payload.get("ttl_s") if isinstance(payload, dict) else None
        ttl = ttl if isinstance(ttl, int) and 1 <= ttl <= 300 else 30
        text = json.dumps(payload)
        with tool_bundles_lock:
            if len(tool_bundles) >= 1024:
                tool_bundles.clear()
            tool_bundles[caller.credential_id] = (text, now + ttl, epoch, version, caller.chain)
        return text, version

    @app.post("/api/runtime/managed/bedrock/tool-check")
    async def bedrock_tool_check(request: Request):
        """One Bedrock action-group tool check: the Lambda event (<= 256 KiB, optionally wrapped as `{"event", "agent"}`;
        `?agent=` also names the agent) answered by the same tool decider as the proxy and the SDK. The decision is
        recorded (key and reason code only; parameters, body and attributes are never read into a row)."""
        def work(db: Any, caller: Caller, raw: bytes) -> Any:
            try:
                body = json.loads(raw)
            except (ValueError, UnicodeDecodeError, RecursionError):
                raise Refused(400, "bad_event", count=False) from None
            if not isinstance(body, dict):
                raise Refused(400, "bad_event", count=False)
            agent = request.query_params.get("agent")
            event = body
            if isinstance(body.get("event"), dict):
                event, agent = body["event"], body.get("agent", agent)
            if agent is not None and not (isinstance(agent, str) and AGENT_NAME_RE.fullmatch(agent)):
                raise Refused(400, "invalid_agent", count=False)
            payload, version = tool_bundle(db, caller)
            out = embedded_core.bedrock_tool_check(payload, json.dumps(event), agent)
            if "error" in out:
                code = out["error"]
                if code in OBSERVE_REFUSALS:
                    raise Refused(OBSERVE_REFUSALS[code], code, count=False)
                logger.warning("bedrock tool check failed: %s", code)
                raise Refused(503, "policy_unavailable", count=False)
            with db._pool.connection() as conn:
                try:
                    _record_tool_check(conn, caller, out, time.time(), version, agent)
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
            return {"allowed": out["allowed"], "code": out["code"], "tool": out["tool"], "text": out["text"],
                    "response": out["response"]}

        return await observe_flow(request, "bedrock_check", MAX_TOOL_EVENT_BYTES, work, any_mode=False)

    @app.post("/api/runtime/managed/bedrock/traces")
    async def bedrock_traces(request: Request):
        """A Bedrock `InvokeAgent` trace the customer forwards (<= 1 MiB, gzip ok) imported as an observe-only run."""
        def work(db: Any, caller: Caller, raw: bytes) -> Any:
            body = decoded(raw, request, MAX_TRACE_BYTES)
            try:
                doc = json.loads(body)
            except (ValueError, UnicodeDecodeError, RecursionError):
                raise Refused(400, "bad_body", count=False) from None
            if not isinstance(doc, dict) or not isinstance(doc.get("trace"), list) \
                    or not all(isinstance(doc.get(f), str) for f in ("session_id", "agent_id")) \
                    or not isinstance(doc.get("agent_alias_id", ""), str):
                raise Refused(400, "bad_body", count=False)
            content = content_policy(db, caller)
            # Bedrock events carry no time: the server's clock stamps the import
            trace_json = json.dumps({"trace": doc["trace"], "ts": int(time.time() * 1000)})
            mapped = mapped_or_refuse(embedded_core.bedrock_trace_map(
                caller.workspace, doc["agent_id"], doc["session_id"], trace_json, content["store"]))
            out, duplicates = ingest_mapped(db, caller, mapped, content, "bedrock")
            refusals = [{"index": int(r["index"]), "code": str(r["code"]), "kind": "event"}
                        for r in mapped.get("refusals") or ()]
            refusals += [{"index": r["index"], "code": r["code"], "kind": "record"} for r in out["refusals"]]
            return {"accepted": out["accepted"], "refused": len(refusals), "duplicates": duplicates,
                    "refusals": refusals}

        return await observe_flow(request, "bedrock_traces", MAX_TRACE_BYTES, work, any_mode=False)

    # -- Account console: a workspace's placement and its embedded hosts (org admins; the tables say so) --
    from context_compiler.catalog_api import _bad, _json_body, _principal_dict

    def account_run(fn: Callable[[Any], Any], write: bool) -> Any:
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return _bad(503, "No database")
        if write and getattr(db, "read_only", False):
            return _bad(403, "dashboard is read-only")
        try:
            with db._pool.connection() as conn:
                out = fn(conn)
                if write and not isinstance(out, JSONResponse):
                    conn.commit()
                else:
                    conn.rollback()
                return out
        except rs.RuntimeStoreError as e:
            code = str(e)
            return _bad(404 if code in ("workspace_not_found",) else 400, code)
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("runtime settings request failed: %s", type(e).__name__)
            return _bad(503, "runtime request failed")

    def runtime_view(conn: Any, workspace_id: str) -> Optional[dict]:
        cur = rs.get_runtime(conn, workspace_id)
        if cur is None:
            return None
        return {"workspace_id": workspace_id, **cur,
                "limits": {"bundle_ttl_s": list(rs.TTL_RANGE), "max_lease_micros": rs.MAX_LEASE_MICROS,
                           "placements": list(rs.PLACEMENTS)}}

    @app.get("/api/account/workspaces/{workspace_id}/runtime")
    async def account_runtime(workspace_id: str):
        if not shared():
            return answer("runtime_shared_only", 404)

        def read(conn: Any) -> Any:
            return runtime_view(conn, workspace_id) or _bad(404, "workspace_not_found")

        return await run_in_threadpool(account_run, read, False)

    @app.put("/api/account/workspaces/{workspace_id}/runtime")
    async def account_set_runtime(workspace_id: str, request: Request):
        if not shared():
            return answer("runtime_shared_only", 404)
        body, err = await _json_body(request)
        if err:
            return err
        actor = str(_principal_dict().get("sub") or "unknown")

        def write(conn: Any) -> Any:
            changed = rs.set_runtime(conn, workspace_id, body, actor)
            return {"ok": True, "changed": changed, "runtime": runtime_view(conn, workspace_id)}

        return await run_in_threadpool(account_run, write, True)

    @app.get("/api/account/workspaces/{workspace_id}/runtime/hosts")
    async def account_runtime_hosts(workspace_id: str):
        if not shared():
            return answer("runtime_shared_only", 404)

        def read(conn: Any) -> Any:
            if rs.get_runtime(conn, workspace_id) is None:
                return _bad(404, "workspace_not_found")
            return {"hosts": rs.list_hosts(conn, workspace_id)[:200]}

        return await run_in_threadpool(account_run, read, False)

    # -- the lease sweeper (shared mode with a writable database) --
    app.state.runtime_sweeper = None
    db0 = get_db()
    if shared() and db0 is not None and hasattr(db0, "_pool") and not getattr(db0, "read_only", False):
        sweeper = app.state.runtime_sweeper = LeaseSweeper(db0._pool)
        try:  # the environment's settings: a changed one bumps the epoch once, when the dashboard starts
            with db0._pool.connection() as conn:
                sync_env_digest(conn)
                conn.commit()
        except Exception as e:  # noqa: BLE001 - not fatal: compared again at the next start
            logger.warning("runtime settings digest not stored: %s", type(e).__name__)

        @app.on_event("startup")
        async def _start_runtime_sweeper() -> None:
            sweeper.start()

        @app.on_event("shutdown")
        async def _stop_runtime_sweeper() -> None:
            await sweeper.stop()
            r = state["resolver"]
            if r is not None:
                r.close()
