"""Host side of the rule engine's record and notify actions (tag, advisor_note, audit, notify) and of rule-firing
persistence. Everything runs off the request path: `RuleActionRunner.submit` is O(1) (one deque append) and never
blocks, never raises. A bounded queue (1000; when full the OLDEST job is dropped and counted) feeds one worker thread
that writes firings and tags to Postgres in batches; notifications go to a small pool (2 threads) so a slow webhook
never delays a tag or a firing write.

Firings are persisted to cc_rule_firings with their per-action outcomes in `actions[i].outcome`. A firing with notify
actions is written when its notifications have finished, so the webhook outcome (done / failed: <type or HTTP code>)
is on the row. Secrets: a webhook URL or header is never logged, stored or put in an error (`mask_url` gives
scheme://host/… ; exceptions are reduced to their type).

Telemetry (`telemetry=`): the worker hands each submitted batch of firings to the callback before persisting it. A
firings job dropped from a full queue is never exported either: its firings are counted in `export_dropped` (shown in
`status()`), so the export's loss is visible next to `dropped`."""
from __future__ import annotations

import base64
import json
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from typing import Any, Callable, Optional

from context_compiler import _core
from context_compiler.outbound_url import outbound_allowed, pinned_opener
from context_compiler.secret_redact import redact_secrets

logger = logging.getLogger("cc-proxy")

QUEUE_MAX = 1000
WEBHOOK_TIMEOUT_S = 5.0
WEBHOOK_BACKOFF_S = (1.0, 3.0)  # two retries
RATE_WINDOW_S = 60.0  # cc_rules::notify::RATE_WINDOW_S (the gate is in Rust; kept for reference)
FAILURE_COOLDOWN_S = 10.0  # cc_rules::notify::FAILURE_COOLDOWN_S: a failed send's slot re-opens after this long
NOTICES_MAX = 5
TAG_MAX_LEN = 64
TAGS_MAX = 32
BATCH_MAX = 100
DEFAULT_RUN_URL = "http://localhost:8741/runs/{run_id}"
HOST_KINDS = ("tag", "advisor_note", "audit", "notify")
CHANNEL_KINDS = ("webhook", "desktop", "statusline")
WEBHOOK_FORMATS = ("slack", "teams", "json")
_TAG_RETRY_S = 2.0
_TAG_ATTEMPTS = 5
_TEXT_MAX = 500

FIRING_UPDATE_SQL = "UPDATE cc_rule_firings SET actions = %s::jsonb WHERE id = %s"
FIRING_INSERT_SQL = ("INSERT INTO cc_rule_firings (rule_id, rule_version, run_id, root_run_id, request_id, trigger, "
                     "mode, matched, actions, outcome, rule_digest, correlation_id, tool_call_ref) VALUES (%s, %s, %s::uuid, %s::uuid, %s, %s, %s, %s::jsonb, "
                     "%s::jsonb, %s, %s, %s::uuid, %s) RETURNING id")
TAG_SQL = ("UPDATE cc_runs SET tags = array_append(tags, %s) WHERE run_id = %s::uuid AND NOT (%s = ANY(tags)) "
           f"AND COALESCE(cardinality(tags), 0) < {TAGS_MAX}")
TAG_EXISTS_SQL = "SELECT 1 FROM cc_runs WHERE run_id = %s::uuid"
CHANNELS_SQL = "SELECT id, kind, config FROM cc_rule_channels"
#: The scope columns of a channel (docs/superpowers/specs/2026-11-24-admin-scope-ladders.md); read apart from CHANNELS_SQL so
#: a database that predates them still loads its channels (every one then an org channel).
CHANNEL_SCOPES_SQL = "SELECT id, scope_kind, scope_id, fallback_only, route FROM cc_rule_channels"


def mask_url(url: Any) -> str:
    """scheme://host/… of a URL (the only form of a webhook URL that may be shown or logged)."""
    m = re.match(r"^\s*([A-Za-z][A-Za-z0-9+.-]*)://(?:[^/@?#]*@)?([^/:?#]*)", str(url or ""))
    return f"{m.group(1).lower()}://{m.group(2)}/…" if m else "…"


def sanitize_channel(cid: Any, kind: Any, config: Any) -> Optional[dict]:
    """A stored or configured channel as {"id", "kind", "config"}, or None when it cannot work. Webhooks need an
    http(s) URL; a format other than slack/teams/json is json."""
    cid, kind = str(cid or "").strip(), str(kind or "").strip().lower()
    cfg = dict(config) if isinstance(config, dict) else {}
    if not cid or kind not in CHANNEL_KINDS:
        return None
    if kind == "webhook":
        url = cfg.get("url")
        if not isinstance(url, str) or not re.match(r"^https?://[^\s/]+", url.strip()):
            return None
        if not outbound_allowed(url.strip(), resolve=False):  # F-01: no link-local / metadata (shared: no private)
            return None
        fmt = str(cfg.get("format") or "json").lower()
        hdrs = cfg.get("headers")
        cfg = {"url": url.strip(), "format": fmt if fmt in WEBHOOK_FORMATS else "json",
               "headers": {str(k): str(v) for k, v in hdrs.items()} if isinstance(hdrs, dict) else {}}
    else:
        cfg = {}
    return {"id": cid, "kind": kind, "config": cfg}


CHANNEL_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
CHANNEL_ROWS_SQL = ("SELECT id, kind, config, updated_at, scope_kind, scope_id, fallback_only, route "
                    "FROM cc_rule_channels ORDER BY id")
CHANNEL_UPSERT_SQL = """INSERT INTO cc_rule_channels (id, kind, config, scope_kind, scope_id, fallback_only, route, updated_at)
VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s, NOW())
ON CONFLICT (id) DO UPDATE SET kind = EXCLUDED.kind, config = EXCLUDED.config, scope_kind = EXCLUDED.scope_kind,
    scope_id = EXCLUDED.scope_id, fallback_only = EXCLUDED.fallback_only, route = EXCLUDED.route, updated_at = NOW()"""
CHANNEL_DELETE_SQL = "DELETE FROM cc_rule_channels WHERE id = %s"


def channel_view(ch: dict) -> dict:
    """A channel as an API may show it: the webhook URL masked (mask_url), headers by name only."""
    cfg = ch.get("config") or {}
    shown = {}
    if ch.get("kind") == "webhook":
        shown = {"url": mask_url(cfg.get("url")), "format": cfg.get("format", "json"),
                 "headers": sorted(str(k) for k in (cfg.get("headers") or {}))}
    return {"id": ch.get("id"), "kind": ch.get("kind"), "config": shown, **scope_view(ch)}


def scope_view(ch: dict) -> dict:
    """The scope of a channel as an API shows it: `{"scope_kind", "scope_id", "fallback_only", "route"}` (org by default)."""
    return {"scope_kind": ch.get("scope_kind") or "org", "scope_id": ch.get("scope_id") or "",
            "fallback_only": bool(ch.get("fallback_only")), "route": ch.get("route") or ""}


def merge_channel(cid: Any, kind: Any, config: Any, stored: Optional[dict], scope: Optional[dict] = None) -> dict:
    """The channel to store from an API body and the stored one (sanitize_channel shape, or None). A webhook update
    that omits the URL (or sends back the masked one) keeps the stored URL; omitted headers, or a header sent with
    a null/empty value (the API shows names only), keep their stored values. Raises ValueError with a fixed,
    secret-free message when the result cannot work."""
    cid = str(cid or "").strip()
    if not CHANNEL_ID_RE.match(cid):
        raise ValueError("channel id must be 1-64 letters, digits, _ . : or -")
    kind = str(kind or "").strip().lower()
    if kind not in CHANNEL_KINDS:
        raise ValueError("kind must be one of: " + ", ".join(CHANNEL_KINDS))
    if config is not None and not isinstance(config, dict):
        raise ValueError("config must be an object")
    cfg = dict(config or {})
    if kind == "webhook":
        old = (stored or {}).get("config") or {} if (stored or {}).get("kind") == "webhook" else {}
        url = cfg.get("url")
        if not isinstance(url, str) or not url.strip() or "…" in url or url.strip() == mask_url(old.get("url")):
            url = old.get("url")
        fmt = cfg.get("format", old.get("format", "json"))
        if fmt not in WEBHOOK_FORMATS:
            raise ValueError("format must be one of: " + ", ".join(WEBHOOK_FORMATS))
        hdrs = cfg.get("headers", None)
        if hdrs is None:
            hdrs = dict(old.get("headers") or {})
        elif isinstance(hdrs, list):  # names only: keep the stored values of those names
            hdrs = {str(k): old["headers"][str(k)] for k in hdrs if str(k) in (old.get("headers") or {})}
        elif isinstance(hdrs, dict):
            hdrs = {str(k): (str(v) if v not in (None, "") else (old.get("headers") or {}).get(str(k)))
                    for k, v in hdrs.items()}
            hdrs = {k: v for k, v in hdrs.items() if v is not None}
        else:
            raise ValueError("headers must be an object")
        if len(hdrs) > 20 or any(len(k) > 100 or len(v) > 2000 or any(c in k + v for c in "\r\n")
                                 for k, v in hdrs.items()):
            raise ValueError("headers: at most 20, single-line names and values")
        cfg = {"url": url, "format": fmt, "headers": hdrs}
    ch = sanitize_channel(cid, kind, cfg)
    if ch is None:
        raise ValueError("a webhook channel needs an http(s) URL")
    # the scope (cc_policy::scope_ladders validates it); an update that sends none keeps the stored one
    given = scope if scope is not None else {k: v for k, v in scope_view(stored or {}).items() if k != "route"}
    if scope is not None or stored:
        from context_compiler import scope_ladders
        chk = scope_ladders.channel_scope(given.get("scope_kind"), given.get("scope_id"), given.get("fallback_only"))
        if not chk.get("ok"):
            raise ValueError("scope: " + str(chk.get("error")))
        route = str((scope or {}).get("route", (stored or {}).get("route", "")) or "").strip()
        if route and not CHANNEL_ID_RE.match(route):
            raise ValueError("route must be 1-64 letters, digits, _ . : or -")
        ch.update({"scope_kind": chk["scope_kind"], "scope_id": chk["scope_id"], "fallback_only": chk["fallback_only"], "route": route})
    return ch


TEST_MESSAGE = "AgentQila: test message from the dashboard (channel {channel})"


def send_test(ch: dict, desktop: Optional[Callable] = None) -> str:
    """Send the fixed test message on a channel (no retries): `done` or `failed: <type or HTTP code>`. A status line
    channel has nothing to send from outside the proxy: ValueError."""
    text = TEST_MESSAGE.format(channel=ch["id"])
    if ch["kind"] == "statusline":
        raise ValueError("a status line channel shows notices inside the proxy; there is nothing to send")
    if ch["kind"] == "desktop":
        return (desktop or desktop_toast)("AgentQila", text)
    _, payload = notify_message("test", "Test", {"matched": {}}, {}, text, "{message}", ch["config"].get("format", "json"))
    return send_webhook(ch["config"], payload, backoff=())


def config_channels(value: Any) -> dict:
    """cc.config.json "rule_channels": a list of {id, kind, ...} or a dict id -> {kind, ...}; settings may sit under
    "config" or beside kind. Returns id -> channel (see sanitize_channel)."""
    items = []
    if isinstance(value, dict):
        items = [(k, v) for k, v in value.items() if isinstance(v, dict)]
    elif isinstance(value, list):
        items = [(v.get("id"), v) for v in value if isinstance(v, dict)]
    out = {}
    for cid, v in items:
        cfg = v.get("config") if isinstance(v.get("config"), dict) else {k: x for k, x in v.items() if k not in ("id", "kind")}
        ch = sanitize_channel(cid, v.get("kind"), cfg)
        if ch:
            out[ch["id"]] = ch
    return out


def channels_from_rows(rows: Any, scopes: Any = None) -> dict:
    """cc_rule_channels rows (id, kind, config) as id -> channel (rows that cannot work are left out). `scopes` are rows
    of CHANNEL_SCOPES_SQL (id, scope_kind, scope_id, fallback_only, route); a channel without one is an org channel."""
    by_id = {r[0]: r for r in scopes or ()}
    out = {}
    for cid, kind, cfg in rows or ():
        if isinstance(cfg, str):
            try:
                cfg = json.loads(cfg)
            except ValueError:
                cfg = {}
        ch = sanitize_channel(cid, kind, cfg)
        if ch:
            sc = by_id.get(ch["id"])
            if sc:
                ch.update({"scope_kind": sc[1] or "org", "scope_id": sc[2] or "", "fallback_only": bool(sc[3]), "route": sc[4] or ""})
            out[ch["id"]] = ch
    return out


# ── message ──

def _clean(v: Any, depth: int = 0) -> Any:
    """A value for storage or a message: secrets redacted, long strings cut, depth bounded."""
    if isinstance(v, str):
        return redact_secrets(v)[:_TEXT_MAX]
    if isinstance(v, float) and not math.isfinite(v):
        return str(v)  # NaN / Infinity are not valid jsonb
    if isinstance(v, (int, float, bool)) or v is None:
        return v
    if depth >= 4:
        return redact_secrets(str(v))[:_TEXT_MAX]
    if isinstance(v, dict):
        return {str(k)[:100]: _clean(x, depth + 1) for k, x in list(v.items())[:50]}
    if isinstance(v, (list, tuple)):
        return [_clean(x, depth + 1) for x in list(v)[:50]]
    return redact_secrets(str(v))[:_TEXT_MAX]


def _json_safe(v: Any) -> Any:
    """NaN / Infinity as their str() (not valid JSON for the engine); everything else unchanged."""
    if isinstance(v, float) and not math.isfinite(v):
        return str(v)
    if isinstance(v, dict):
        return {k: _json_safe(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_json_safe(x) for x in v]
    return v


def notify_message(rule_id: str, rule_name: str, firing: dict, ctx: dict, message: str, template: Optional[str],
                   fmt: str, run_url: str = DEFAULT_RUN_URL, at: Optional[float] = None) -> tuple:
    """(text, webhook payload) of one notify action, formatted by the engine (cc_rules::notify) — the same text in
    the proxy, the Python runtime and Node. Secrets are redacted and texts cut there."""
    matched = firing.get("matched") if isinstance(firing.get("matched"), dict) else {}
    res = json.loads(_core.rules_notify_message(json.dumps({
        "rule_id": str(rule_id or ""), "rule_name": str(rule_name or ""), "matched": _json_safe(matched),
        "run_id": str(ctx.get("run_id") or ""), "root_run_id": str(ctx.get("root_run_id") or ""),
        "message": str(message or ""), "template": str(template) if template else None, "format": str(fmt or "json"),
        "run_url": str(run_url),
        "at": time.time() if at is None else float(at)}, default=str)))
    return res["text"], res["payload"]


# ── channel senders ──

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 30x answer is a failure: following it would send the custom headers (tokens) to another host."""

    def redirect_request(self, *a, **k):
        return None


#: Set by the connector delivery worker (integrations_worker): called with an allow-listed alert event for every notify action
#: of an enforced firing, so enabled alert connectors (PagerDuty, Opsgenie, email, Slack, Teams, webhook) receive it too.
ALERT_HOOK: Optional[Callable] = None

_OPENER = pinned_opener(follow_redirects=False)  # F-08: connect-time validation and pin


def send_webhook(cfg: dict, payload: dict, sleep: Callable = time.sleep, backoff: tuple = WEBHOOK_BACKOFF_S,
                 timeout: float = WEBHOOK_TIMEOUT_S) -> str:
    """POST the payload as JSON; 2 retries with backoff. Returns `done` or `failed: <ExceptionType | HTTP status>`.
    Never raises; the URL is never in the result."""
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json", **(cfg.get("headers") or {})}
    result = "failed: error"
    if not outbound_allowed(cfg.get("url")):  # F-01: checked again at send time (a name may resolve elsewhere now)
        return "failed: refused"
    for attempt in range(len(backoff) + 1):
        retry = True
        try:
            req = urllib.request.Request(cfg["url"], data=body, headers=headers, method="POST")
            with _OPENER.open(req, timeout=timeout) as r:
                r.read(1024)
                if 200 <= int(r.status) < 300:
                    return "done"
                result = f"failed: HTTP {r.status}"
        except urllib.error.HTTPError as e:
            result = f"failed: HTTP {e.code}"
            retry = e.code >= 500 or e.code == 429
        except Exception as e:  # the message may carry the URL: only the type is kept
            result = f"failed: {type(e).__name__}"
        if not retry or attempt >= len(backoff):
            break
        sleep(backoff[attempt])
    return result


_PS_SCRIPT = r"""
$t = $env:CC_NOTIFY_TITLE; $b = $env:CC_NOTIFY_BODY
if (Get-Module -ListAvailable -Name BurntToast) {
  Import-Module BurntToast; New-BurntToastNotification -Text $t, $b
} else {
  Add-Type -AssemblyName System.Windows.Forms; Add-Type -AssemblyName System.Drawing
  $n = New-Object System.Windows.Forms.NotifyIcon
  $n.Icon = [System.Drawing.SystemIcons]::Information; $n.Visible = $true
  $n.ShowBalloonTip(8000, $t, $b, [System.Windows.Forms.ToolTipIcon]::Warning)
  Start-Sleep -Seconds 9; $n.Dispose()
}
"""


def desktop_toast(title: str, body: str) -> str:
    """Windows toast (BurntToast when installed, else a balloon). Best effort, never raises. The text goes through
    environment variables and the script is passed with -EncodedCommand, so no message text is ever parsed as code."""
    if sys.platform != "win32":
        return "skipped: not windows"
    try:
        enc = base64.b64encode(_PS_SCRIPT.encode("utf-16-le")).decode()
        env = {**os.environ, "CC_NOTIFY_TITLE": title[:120], "CC_NOTIFY_BODY": body[:400]}
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc], env=env, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return "done"
    except Exception as e:
        return f"failed: {type(e).__name__}"


# ── the runner ──

class _Rec:
    """One firing on its way to the table. It is inserted at once (notify outcomes `pending`); each finished
    notification then queues an UPDATE of the row's actions."""

    def __init__(self, firing: dict, ctx: dict, runner: "RuleActionRunner"):
        self.firing, self.ctx, self.runner = firing, ctx, runner
        self.row_id: Optional[int] = None  # set by the worker once the row is inserted

    def set_outcome(self, index: int, outcome: str) -> None:
        f = self.firing
        acts, oc = f.get("actions") or [], f.get("action_outcomes")
        if 0 <= index < len(acts) and isinstance(acts[index], dict):
            acts[index]["outcome"] = outcome
        if isinstance(oc, list) and 0 <= index < len(oc):
            oc[index] = outcome

    def done_one(self, index: int, outcome: str) -> None:
        self.set_outcome(index, outcome)
        self.runner._push(("update", self))


class RuleActionRunner:
    """Executes rule record/notify actions and persists rule firings, off the request path.

    pool: object with `.connection(timeout=...)` returning a context-managed psycopg connection (None: no database,
    nothing is persisted but notifications still go out). channels_provider: () -> {id: channel}."""

    def __init__(self, pool: Any = None, channels_provider: Optional[Callable] = None, *,
                 rule_lookup: Optional[Callable] = None, telemetry: Optional[Callable] = None,
                 queue_max: int = QUEUE_MAX, run_url: str = DEFAULT_RUN_URL,
                 clock: Callable = time.monotonic, sleep: Callable = time.sleep, backoff: tuple = WEBHOOK_BACKOFF_S,
                 desktop: Optional[Callable] = None, webhook_threads: int = 2, start: Optional[bool] = None):
        self.pool = pool
        self.channels_provider = channels_provider or (lambda: {})
        self.rule_lookup = rule_lookup or (lambda rid: None)
        # Governed telemetry (docs/superpowers/specs/2026-10-13-otel-export-design.md): called on the worker thread
        # with every submitted batch, before it is persisted. The one path every firing passes; never on a request.
        self._telemetry = telemetry
        self.queue_max, self.run_url = int(queue_max), run_url
        self._clock, self._sleep, self._backoff = clock, sleep, backoff
        self._desktop = desktop or desktop_toast
        self._q: deque = deque()
        self._notify_q: deque = deque()
        self._cv = threading.Condition()
        self._ncv = threading.Condition()
        self._stop = False
        self._busy_lock = threading.Lock()
        self._busy = 0  # jobs taken but not finished (worker + webhook pool)
        self.dropped = 0
        self.export_dropped = 0  # firings dropped from a full queue before the telemetry callback saw them
        self.write_failures = 0
        self._gate = _core.NotifyGate()  # the rate gate (cc_rules::notify), the same in every host
        self._notices: deque = deque(maxlen=NOTICES_MAX)
        self._threads = []
        self._webhook_threads = max(1, int(webhook_threads))
        self._start_lock = threading.Lock()
        # start: True starts the worker and notifier threads now (the proxy), None (default) on the first job
        # (an app that never fires a rule never gets a thread), False never (tests drive the queues themselves).
        self._lazy = start is None
        if start:
            self._start_threads()

    def _start_threads(self) -> None:
        with self._start_lock:
            if self._threads or self._stop:
                return
            threads = [threading.Thread(target=self._worker, name="cc-rule-actions", daemon=True)]
            for i in range(self._webhook_threads):
                threads.append(threading.Thread(target=self._notifier, name=f"cc-rule-notify-{i}", daemon=True))
            for t in threads:
                t.start()
            self._threads = threads

    # ── public ──
    def submit(self, actions: Any, firings: Any, ctx: Optional[dict] = None) -> None:
        """Queue a Decision's / Outcome's firings (all of them are persisted) and run their record and notify
        actions. ctx: run_id, root_run_id, request_id, messages {rule_id: text}. O(1); never blocks or raises.
        `actions` (the engine's host actions) is accepted for symmetry: the per-action work is read from the
        firings, which carry each action's final outcome."""
        try:
            if firings:
                self._push(("firings", list(firings), dict(ctx or {})))
        except Exception:
            pass

    def notices(self) -> list:
        """Latest statusline notices, newest first: [{rule, message, at}]."""
        return list(reversed(self._notices))

    def status(self) -> dict:
        return {"queued": len(self._q) + len(self._notify_q), "dropped": self.dropped,
                "export_dropped": self.export_dropped, "write_failures": self.write_failures}

    def flush(self, timeout: float = 10.0) -> bool:
        """Wait until every queued job (and the notifications it started) is done. For tests and shutdown."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not self._q and not self._notify_q and self._busy == 0:
                time.sleep(0.02)  # nothing queued or running; look again in case a job was between queues
                if not self._q and not self._notify_q and self._busy == 0:
                    return True
            time.sleep(0.01)
        return False

    def stop(self, timeout: float = 0.0) -> None:
        """Stop the threads (a stopped runner never restarts them). timeout > 0: also wait up to that long for
        each to exit."""
        with self._start_lock:
            self._stop = True
        with self._cv:
            self._cv.notify_all()
        with self._ncv:
            self._ncv.notify_all()
        if timeout > 0:
            for t in list(self._threads):
                if t is not threading.current_thread():
                    t.join(timeout=timeout)

    # ── queues ──
    def _push(self, job: tuple) -> None:
        if self._lazy and not self._threads:
            self._start_threads()
        with self._cv:
            if len(self._q) >= self.queue_max:
                self._drop(self._q.popleft())
            self._q.append(job)
            self._cv.notify()

    def _push_notify(self, job: tuple) -> None:
        with self._ncv:
            if len(self._notify_q) >= self.queue_max:
                self._drop(self._notify_q.popleft())
            self._notify_q.append(job)
            self._ncv.notify()

    def _drop(self, job: tuple) -> None:
        self.dropped += 1
        if job[0] == "firings" and self._telemetry is not None:  # never reached the telemetry callback
            self.export_dropped += len(job[1] or ())
        if job[0] == "notify":  # its firing still gets written, with the notification marked dropped
            _, rec, index = job[:3]
            rec.done_one(index, "skipped: dropped")

    # ── worker: expands submissions, writes firings and tags in batches ──
    def _worker(self) -> None:
        while not self._stop:
            with self._cv:
                while not self._q and not self._stop:
                    self._cv.wait(timeout=1.0)
                batch = []
                while self._q and len(batch) < BATCH_MAX:
                    batch.append(self._q.popleft())
                with self._busy_lock:
                    self._busy += len(batch)
            try:
                self._handle(batch)
            except Exception as e:
                logger.debug("rule actions batch failed: %s", type(e).__name__)
            finally:
                with self._busy_lock:
                    self._busy -= len(batch)

    def _handle(self, batch: list) -> None:
        writes, updates, tags = [], [], []
        for job in batch:
            try:
                kind = job[0]
                if kind == "firings":
                    if self._telemetry is not None:
                        try:
                            self._telemetry(job[1], job[2])
                        except BaseException as e:  # a binding panic is a BaseException: it must not kill the worker
                            logger.debug("rule firings not exported: %s", type(e).__name__)
                    writes.extend(self._expand(job[1], job[2], tags))
                elif kind == "update":
                    updates.append(job[1])
                elif kind == "tag":
                    tags.append(job[1:])
            except Exception as e:
                logger.debug("rule action failed: %s", type(e).__name__)
        if not writes and not tags and not updates:
            return
        for item in self._persist(writes, updates, tags):
            t = threading.Timer(_TAG_RETRY_S, self._push, args=(("tag",) + item,))
            t.daemon = True
            t.start()

    def _expand(self, firings: list, ctx: dict, tags: list) -> list:
        recs = []
        for f in firings:
            if not isinstance(f, dict):
                continue
            f = {**f, "actions": [dict(a) if isinstance(a, dict) else a for a in (f.get("actions") or [])],
                 "action_outcomes": list(f.get("action_outcomes") or [])}
            self._annotate(f, ctx)
            rec = _Rec(f, self._firing_ctx(f, ctx), self)
            recs.append(rec)
            self._start(rec, rec.ctx, tags)
        return recs

    @staticmethod
    def _annotate(f: dict, ctx: dict) -> None:
        """Each stored action carries its outcome; an acted-on warn/block (or a throttle's over: warn|block) also
        the text the guard reported and its USD (`text`, `usd`: what /api/guard/events shows)."""
        rid = f.get("rule_id")
        texts, usds = ctx.get("messages") or {}, ctx.get("usd") or {}
        for i, a in enumerate(f["actions"]):
            if not isinstance(a, dict):
                continue
            oc = f["action_outcomes"][i] if i < len(f["action_outcomes"]) else None
            if oc is not None:
                a["outcome"] = oc
            reported = ((a.get("action") in ("warn", "block", "stop_session") and oc == "done")
                        or str(oc or "").startswith("over: "))
            if reported and rid in texts:
                a["text"] = texts[rid]
            if reported and isinstance(usds.get(rid), (int, float)):
                a["usd"] = float(usds[rid])

    def _firing_ctx(self, f: dict, ctx: dict) -> dict:
        """The firing's own ctx. An event with no run (the tick) names the session in the firing's scope_key:
        session scope -> root (and run) = the key; subagent scope -> run = the key. Day/global keys are not UUIDs."""
        if ctx.get("root_run_id"):
            return ctx
        key = self._uuid(f.get("scope_key"))
        if not key:
            return ctx
        scope = (self.rule_lookup(f.get("rule_id")) or {}).get("scope")
        if scope == "session":
            return {**ctx, "root_run_id": key, "run_id": ctx.get("run_id") or key}
        if scope == "subagent" and not ctx.get("run_id"):
            return {**ctx, "run_id": key}
        return ctx

    def _start(self, rec: _Rec, ctx: dict, tags: list) -> None:
        f = rec.firing
        if f.get("mode") != "enforce":
            return
        for i, a in enumerate(f["actions"]):
            if not isinstance(a, dict) or a.get("action") not in HOST_KINDS:
                continue
            oc = f["action_outcomes"][i] if i < len(f["action_outcomes"]) else "done"
            if oc != "done":  # shadow / overridden / replayed: already acted on or not to act on
                continue
            kind = a["action"]
            if kind == "tag":
                label = str(a.get("label") or "").strip()[:TAG_MAX_LEN]
                if label:
                    scope = (self.rule_lookup(f.get("rule_id")) or {}).get("scope")
                    target = (ctx.get("root_run_id") or ctx.get("run_id")) if scope == "session" else ctx.get("run_id")
                    if target:
                        tags.append((str(target), label, 0))
            elif kind == "notify":
                rec.set_outcome(i, "pending")
                self._push_notify(("notify", rec, i))
                self._alert_event(f, ctx)

    def _alert_event(self, f: dict, ctx: dict) -> None:
        hook = ALERT_HOOK
        if hook is None:
            return
        try:
            rid = str(f.get("rule_id") or "")
            rule = self.rule_lookup(rid) or {}
            run = str(ctx.get("run_id") or "")
            at = time.time()
            hook({"event_id": f"{rid}:{run}:{int(at)}", "rule_id": rid, "rule_name": str(rule.get("name") or rid), "matched": _clean(f.get("matched") or {}),
                  "run_id": run, "root_run_id": str(ctx.get("root_run_id") or ""), "message": str((ctx.get("messages") or {}).get(rid) or ""), "at": at,
                  "class": "alert"})
        except Exception:
            pass

    def _persist(self, writes: list, updates: list, tags: list) -> list:
        """One connection for the batch: firing inserts (each in its own savepoint, so one bad row costs only
        itself), outcome updates, tags. Returns tags to retry (their run row is not there yet)."""
        retry = []
        if self.pool is None or not (writes or updates or tags):
            return retry
        try:
            with self.pool.connection(timeout=2.0) as conn:
                for rec in writes:
                    try:
                        with conn.transaction():
                            rec.row_id = conn.execute(FIRING_INSERT_SQL, self._row(rec)).fetchone()[0]
                    except Exception as e:
                        self.write_failures += 1
                        logger.warning("rule firing not written (non-fatal): %s", type(e).__name__)
                for rec in updates:
                    if rec.row_id is None:
                        continue
                    try:
                        with conn.transaction():
                            conn.execute(FIRING_UPDATE_SQL,
                                         (json.dumps([_clean(a) for a in rec.firing.get("actions") or []]), rec.row_id))
                    except Exception as e:
                        self.write_failures += 1
                        logger.warning("rule firing outcome not updated (non-fatal): %s", type(e).__name__)
                conn.commit()
                for run_id, label, attempt in tags:
                    try:
                        cur = conn.execute(TAG_SQL, (label, run_id, label))
                        if cur.rowcount == 0 and attempt < _TAG_ATTEMPTS and not conn.execute(TAG_EXISTS_SQL, (run_id,)).fetchone():
                            retry.append((run_id, label, attempt + 1))  # the run's row is written asynchronously
                        conn.commit()
                    except Exception as e:
                        conn.rollback()
                        logger.debug("rule tag not written: %s", type(e).__name__)
        except Exception as e:
            self.write_failures += len(writes)
            logger.warning("rule actions could not reach the database (non-fatal): %s", type(e).__name__)
        return retry

    @staticmethod
    def _uuid(v: Any) -> Optional[str]:
        try:
            return str(uuid.UUID(str(v))) if v else None
        except ValueError:
            return None

    def _row(self, rec: _Rec) -> Optional[tuple]:
        f, ctx = rec.firing, rec.ctx
        correlation = json.loads(_core.context_correlation(str(ctx.get("request_id") or "")))
        acts = [_clean(a) for a in f.get("actions") or []]
        return (str(f.get("rule_id") or "")[:200], int(f.get("rule_version") or 1), self._uuid(ctx.get("run_id")),
                self._uuid(ctx.get("root_run_id") or ctx.get("run_id")), str(ctx.get("request_id") or "")[:200],
                str(f.get("trigger") or ""), str(f.get("mode") or ""),
                json.dumps(_clean(f.get("matched") or {})), json.dumps(acts), str(f.get("outcome") or ""), f.get("rule_digest"), correlation["correlation_id"], ctx.get("tool_call_ref"))

    # ── notifications ──
    def _notifier(self) -> None:
        while not self._stop:
            with self._ncv:
                while not self._notify_q and not self._stop:
                    self._ncv.wait(timeout=1.0)
                if not self._notify_q:
                    continue
                job = self._notify_q.popleft()
                with self._busy_lock:
                    self._busy += 1
            try:
                outcome = self._notify(job[1], job[2])
            except Exception as e:
                outcome = f"failed: {type(e).__name__}"
            finally:
                job[1].done_one(job[2], outcome)  # before releasing busy: the write is queued by then
                with self._busy_lock:
                    self._busy -= 1

    def _notify(self, rec: _Rec, index: int) -> str:
        """One notify action: the named channel, or, when channels are scoped, every channel the alert's workspace reaches
        (workspace, then department, then org: cc_policy::scope_ladders through scope_ladders.route_channels)."""
        f, ctx = rec.firing, rec.ctx
        action = f["actions"][index]
        channel = str(action.get("channel") or "")
        rule_id = str(f.get("rule_id") or "")
        channels = self.channels_provider() or {}
        if not any(c.get("scope_kind", "org") != "org" or c.get("fallback_only") or c.get("route") for c in channels.values()):
            ch = channels.get(channel)
            return self._notify_one(rec, f, ctx, action, ch, channel, rule_id) if ch else "skipped: unknown channel"
        try:
            from context_compiler import scope_ladders
            ws, dept = self._workspace_of(ctx)
            targets = scope_ladders.route_channels(channels.values(), channel, workspace_id=ws, department_id=dept)
        except Exception:
            targets = [channel] if channel in channels else []
        if not targets:
            return "skipped: unknown channel"
        outcomes = [self._notify_one(rec, f, ctx, action, channels[t], t, rule_id) for t in targets if t in channels]
        if not outcomes:
            return "skipped: unknown channel"
        return next((o for o in outcomes if o == "done"), None) or next((o for o in outcomes if o.startswith("failed")), outcomes[0])

    def _workspace_of(self, ctx: dict) -> tuple:
        """(workspace_id, department_id) of the firing's root run ("" when unknown or without a database)."""
        run = str(ctx.get("root_run_id") or ctx.get("run_id") or "")
        if not run or self.pool is None:
            return "", ""
        with self.pool.connection(timeout=2.0) as conn:
            try:
                r = conn.execute("SELECT rw.workspace_id, COALESCE(m.department_id, '') FROM cc_run_workspaces rw "
                                 "LEFT JOIN cc_workspace_departments m ON m.workspace_id = rw.workspace_id "
                                 "WHERE rw.run_id = %s::uuid", (run,)).fetchone()
            finally:
                conn.rollback()
        return (r[0], r[1]) if r else ("", "")

    def _notify_one(self, rec: _Rec, f: dict, ctx: dict, action: dict, ch: dict, channel: str, rule_id: str) -> str:
        now = float(self._clock())
        scope = str(f.get("scope_key") or "")
        # the slot is taken now; a failed send shortens it to FAILURE_COOLDOWN_S (a dead channel is not retried on
        # every firing). The gate is cc_rules::notify::NotifyGate, shared with the Node and WASM hosts.
        if not self._gate.take(rule_id, channel, scope, now):
            return "skipped: rate"
        outcome = "failed: error"
        try:
            outcome = self._send(rec, f, ctx, action, ch, rule_id)
        finally:
            if outcome.startswith("failed"):
                self._gate.failed(rule_id, channel, scope, now)
        return outcome

    def _send(self, rec: _Rec, f: dict, ctx: dict, action: dict, ch: dict, rule_id: str) -> str:
        rule = self.rule_lookup(rule_id) or {}
        name = str(rule.get("name") or rule_id)
        message = (ctx.get("messages") or {}).get(rule_id) or "rule fired"
        fmt = ch["config"].get("format", "json") if ch["kind"] == "webhook" else "json"
        text, payload = notify_message(rule_id, name, f, ctx, message, action.get("template"), fmt, self.run_url)
        kind = ch["kind"]
        if kind == "statusline":
            self._notices.append({"rule": name, "message": text, "at": time.time()})
            return "done"
        if kind == "desktop":
            return self._desktop("AgentQila", text)
        if kind == "webhook":
            return send_webhook(ch["config"], payload, sleep=self._sleep, backoff=self._backoff)
        return "skipped: unknown channel kind"
