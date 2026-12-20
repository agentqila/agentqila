"""Scheduled alert evaluation and delivery (enterprise model D-E2 follow-up).

Before this, alerts existed only while a monitoring view was read. Now, in shared mode, the dashboard process runs one
evaluator every `interval_s()` seconds (Rust-validated option `rollup_alert_job`, default 300 s, env
`CC_ALERT_INTERVAL_S`; `CC_ALERT_JOB=off` disables it). Single flight: one pass at a time in the process (a lock) and
one replica at a time (a transaction-scoped advisory lock).

A pass, per organization: the Rust roll-up (`monitoring.*_view`, which calls `rollup_evaluate`) for the org, each
department and each active workspace; the alert feed of each view (`monitoring.alerts_from`) becomes keys; the Rust
`rollup_alert_transitions` decides which keys open (new or re-opened), stay seen, or resolve. Python only stores.

Stored (content-free: ids, rule, severity, reason code, times; no names, no text):
* `cc_monitor_alerts`: one row per (scope, rule, subject, reason) with state open | acknowledged | resolved,
  first_seen / last_seen / resolved_at and who acknowledged (an administrator action, as the audit log).
* `cc_monitor_alert_outbox`: one notification row per (alert, event, channel, episode) - `opened` and `resolved`
  events, deduplicated by a unique key, with attempts, back-off and a dead letter after MAX_ATTEMPTS.

Delivery adapters (`Adapter.send(payload) -> None`, raise to retry): `feed` (the in-product feed reads
cc_monitor_alerts itself; its outbox row is marked sent at once), `webhook` (HMAC-SHA256 signed, URL checked by the
outbound rules at send time, secret by reference `env:CC_ALERT_SECRET_*` or `file:` under `CC_ALERT_SECRETS_DIR`),
`email` (interface only: never enabled). Scope: the webhook (`CC_ALERT_WEBHOOK_URL`) is the install operator's
channel and receives only the default organization's alerts; the feed and the API answer only alerts whose scope the
caller's monitoring scope covers.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import logging
import os
import threading
import time
from typing import Any, Callable, Optional

from context_compiler import catalog, monitoring, monitoring_scope

logger = logging.getLogger("context_compiler.alert_jobs")

ENABLE_ENV = "CC_ALERT_JOB"
INTERVAL_ENV = "CC_ALERT_INTERVAL_S"
WEBHOOK_URL_ENV = "CC_ALERT_WEBHOOK_URL"
WEBHOOK_SECRET_ENV = "CC_ALERT_WEBHOOK_SECRET"
SECRET_ENV_PREFIX = "CC_ALERT_SECRET_"
SECRETS_DIR_ENV = "CC_ALERT_SECRETS_DIR"
WINDOW = "24h"
MAX_ATTEMPTS = 6
BACKOFF_BASE_S = 30
BACKOFF_MAX_S = 3600
DELIVER_BATCH = 50
LOCK_ID = 0x63634A4C  # 'ccJL': one evaluator per database
CHANNELS = ("feed", "webhook", "email")

SCHEMA = """
CREATE TABLE IF NOT EXISTS cc_monitor_alerts (
    alert_key    VARCHAR(64) PRIMARY KEY,
    org_id       VARCHAR(255) NOT NULL,
    scope_kind   VARCHAR(16) NOT NULL CHECK (scope_kind IN ('org', 'department', 'workspace')),
    scope_id     VARCHAR(255) NOT NULL,
    workspace_id VARCHAR(48),
    rule         VARCHAR(48) NOT NULL,
    severity     VARCHAR(16) NOT NULL,
    reason       VARCHAR(48) NOT NULL,
    subject_kind VARCHAR(16) NOT NULL,
    subject_id   VARCHAR(255) NOT NULL,
    state        VARCHAR(16) NOT NULL CHECK (state IN ('open', 'acknowledged', 'resolved')),
    first_seen   TIMESTAMPTZ NOT NULL,
    last_seen    TIMESTAMPTZ NOT NULL,
    resolved_at  TIMESTAMPTZ,
    acked_by     VARCHAR(255),
    acked_at     TIMESTAMPTZ,
    version      INT NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS cc_monitor_alerts_scope ON cc_monitor_alerts(org_id, scope_kind, scope_id, state);
CREATE INDEX IF NOT EXISTS cc_monitor_alerts_ws ON cc_monitor_alerts(workspace_id) WHERE workspace_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS cc_monitor_alert_outbox (
    id              BIGSERIAL PRIMARY KEY,
    org_id          VARCHAR(255) NOT NULL,
    alert_key       VARCHAR(64) NOT NULL,
    workspace_id    VARCHAR(48),
    event           VARCHAR(16) NOT NULL CHECK (event IN ('opened', 'resolved')),
    channel         VARCHAR(16) NOT NULL CHECK (channel IN ('feed', 'webhook', 'email')),
    episode         TIMESTAMPTZ NOT NULL,
    status          VARCHAR(16) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'dead')),
    attempts        INT NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_error      VARCHAR(48),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    sent_at         TIMESTAMPTZ,
    UNIQUE (alert_key, event, channel, episode)
);
CREATE INDEX IF NOT EXISTS cc_monitor_alert_outbox_due ON cc_monitor_alert_outbox(next_attempt_at) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS cc_monitor_alert_outbox_ws ON cc_monitor_alert_outbox(workspace_id) WHERE workspace_id IS NOT NULL;
"""


def ensure_schema(conn: Any) -> None:
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    conn.execute(SCHEMA)


class AlertJobError(Exception):
    pass


def _core(op: str, payload: dict) -> dict:
    return monitoring._core(op, payload)


def enabled() -> bool:
    return (os.environ.get(ENABLE_ENV, "on") or "on").strip().lower() not in ("off", "0", "false", "no")


def interval_s(environ: Optional[dict] = None) -> int:
    """The evaluator interval, validated by the core (`rollup_alert_job`); an invalid value falls back to the default."""
    raw = (environ if environ is not None else os.environ).get(INTERVAL_ENV, "")
    value: Any = None
    if str(raw).strip():
        try:
            value = int(str(raw).strip())
        except ValueError:
            value = "invalid"
    try:
        return int(_core("rollup_alert_job", {"interval_s": value})["interval_s"])
    except Exception:  # noqa: BLE001 - a bad option never stops the job: the core's default
        logger.warning("alert job interval refused; using the default")
        return int(_core("rollup_alert_job", {})["interval_s"])


def alert_key(org_id: str, scope_kind: str, scope_id: str, a: dict) -> str:
    text = "\x1f".join((org_id, scope_kind, scope_id, a["rule"], a["subject"]["kind"], str(a["subject"]["id"]), a["reason"]))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------------------------------------------------ evaluate
def _views(conn: Any, org_id: str, now: Optional[float] = None) -> list:
    """[(scope_kind, scope_id, workspace_id or None, view)] for the org, its departments and its active workspaces."""
    scope = monitoring_scope.complete(conn, {"kind": "org", "department_ids": [], "workspace_ids": [],
                                             "application_ids": []}, org_id)
    out = []
    g = monitoring.gather(conn, scope["workspace_ids"], scope["application_ids"], WINDOW, now)
    out.append(("org", org_id, None, monitoring.org_view(conn, scope, g, now, org_id=org_id)))
    for dep in scope["department_ids"]:
        ws_ids = [r[0] for r in conn.execute(
            "SELECT workspace_id FROM cc_workspace_departments WHERE department_id = %s AND workspace_id = ANY(%s)",
            (dep, scope["workspace_ids"])).fetchall()]
        apps = [r[0] for r in conn.execute("SELECT application_id FROM cc_applications WHERE workspace_id = ANY(%s)",
                                           (ws_ids,)).fetchall()] if ws_ids else []
        gd = monitoring.gather(conn, ws_ids, apps, WINDOW, now)
        out.append(("department", dep, None, monitoring.department_view(
            conn, {**scope, "workspace_ids": ws_ids, "application_ids": apps}, dep, gd)))
    for ws in scope["workspace_ids"]:
        apps = [r[0] for r in conn.execute("SELECT application_id FROM cc_applications WHERE workspace_id = %s",
                                           (ws,)).fetchall()]
        gw = monitoring.gather(conn, [ws], apps, WINDOW, now)
        if ws in gw.get("workspaces", {}):
            out.append(("workspace", ws, ws, monitoring.workspace_view(conn, {**scope, "application_ids": apps}, ws, gw)))
    return out


def _orgs(conn: Any) -> list:
    return sorted({r[0] for r in conn.execute("SELECT DISTINCT org_id FROM cc_workspaces WHERE status = 'active'").fetchall()})


def _channels(org_id: str) -> list:
    """The channels a new event goes to: the feed always; the install webhook only for the default organization."""
    out = ["feed"]
    if org_id == catalog.ORG_DEFAULT and (os.environ.get(WEBHOOK_URL_ENV) or "").strip():
        out.append("webhook")
    return out


def evaluate_org(conn: Any, org_id: str, now: Optional[float] = None) -> dict:
    """One pass for `org_id` on `conn` (the caller commits). Returns counts."""
    ts = dt.datetime.fromtimestamp(now if now is not None else time.time(), dt.timezone.utc)
    current: dict = {}
    for kind, sid, ws, view in _views(conn, org_id, now):
        for a in monitoring.alerts_from(view):
            current[alert_key(org_id, kind, sid, a)] = (kind, sid, ws, a)
    stored = [{"key": r[0], "state": r[1]} for r in conn.execute(
        "SELECT alert_key, state FROM cc_monitor_alerts WHERE org_id = %s AND state <> 'resolved' "
        "AND rule <> 'coverage_below_target' "  # coverage alerts (enforcement_coverage.py) have their own state machine
        "UNION ALL SELECT alert_key, state FROM cc_monitor_alerts WHERE org_id = %s AND state = 'resolved' "
        "AND alert_key = ANY(%s)", (org_id, org_id, list(current))).fetchall()]
    t = _core("rollup_alert_transitions", {"current": sorted(current), "stored": stored})
    channels = _channels(org_id)
    for k in t["open"]:
        kind, sid, ws, a = current[k]
        conn.execute(
            """INSERT INTO cc_monitor_alerts (alert_key, org_id, scope_kind, scope_id, workspace_id, rule, severity, reason,
                   subject_kind, subject_id, state, first_seen, last_seen)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'open', %s, %s)
               ON CONFLICT (alert_key) DO UPDATE SET state = 'open', severity = EXCLUDED.severity, first_seen = EXCLUDED.first_seen,
                   last_seen = EXCLUDED.last_seen, resolved_at = NULL, acked_by = NULL, acked_at = NULL,
                   version = cc_monitor_alerts.version + 1""",
            (k, org_id, kind, sid, ws, a["rule"], a["severity"], a["reason"], a["subject"]["kind"], str(a["subject"]["id"]), ts, ts))
        _enqueue(conn, org_id, k, ws, "opened", ts, channels)
    if t["seen"]:
        conn.execute("UPDATE cc_monitor_alerts SET last_seen = %s WHERE alert_key = ANY(%s)", (ts, t["seen"]))
    for k in t["resolve"]:
        row = conn.execute("UPDATE cc_monitor_alerts SET state = 'resolved', resolved_at = %s, version = version + 1 "
                           "WHERE alert_key = %s AND state <> 'resolved' RETURNING workspace_id, first_seen", (ts, k)).fetchone()
        if row:
            _enqueue(conn, org_id, k, row[0], "resolved", row[1], channels)
    return {"open": len(t["open"]), "seen": len(t["seen"]), "resolved": len(t["resolve"])}


def _enqueue(conn: Any, org_id: str, key: str, ws: Optional[str], event: str, episode: Any, channels: list) -> None:
    for ch in channels:
        conn.execute(
            """INSERT INTO cc_monitor_alert_outbox (org_id, alert_key, workspace_id, event, channel, episode, status, sent_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (alert_key, event, channel, episode) DO NOTHING""",
            (org_id, key, ws, event, ch, episode, "sent" if ch == "feed" else "pending",
             dt.datetime.now(dt.timezone.utc) if ch == "feed" else None))


# ------------------------------------------------------------------------------------------------------------ delivery
class Adapter:
    """A delivery channel. send(payload) returns on success and raises DeliveryError(code) to retry."""
    channel = ""

    def send(self, payload: dict) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class DeliveryError(Exception):
    pass


class EmailAdapter(Adapter):
    """Interface only: no mail transport is configured by this build; never enabled."""
    channel = "email"

    def send(self, payload: dict) -> None:
        raise DeliveryError("email_not_configured")


class WebhookAdapter(Adapter):
    """POST the content-free payload, signed: `X-CC-Signature: sha256=<hex HMAC(secret, timestamp + "." + body)>`,
    `X-CC-Timestamp`. The URL passes the outbound rules at every send (no redirects, pinned address)."""
    channel = "webhook"

    def __init__(self, url: str, secret_ref: str, opener: Any = None, now: Callable[[], float] = time.time):
        self.url, self.secret_ref, self._opener, self._now = url, secret_ref, opener, now

    def secret(self) -> str:
        from context_compiler import idp_store
        value = idp_store.read_secret_ref(self.secret_ref, SECRET_ENV_PREFIX, SECRETS_DIR_ENV)
        if not value:
            raise DeliveryError("webhook_secret_unavailable")
        return value

    def sign(self, body: bytes, ts: str) -> str:
        return "sha256=" + hmac.new(self.secret().encode("utf-8"), ts.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()

    def send(self, payload: dict) -> None:
        import urllib.request
        from context_compiler import outbound_url
        try:
            url = outbound_url.check_outbound_url(self.url)
        except outbound_url.OutboundUrlError:
            raise DeliveryError("webhook_url_refused") from None
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ts = str(int(self._now()))
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json", "X-CC-Timestamp": ts, "X-CC-Signature": self.sign(body, ts)})
        opener = self._opener or outbound_url.pinned_opener(follow_redirects=False)
        try:
            with opener.open(req, timeout=10) as resp:
                if not 200 <= resp.status < 300:
                    raise DeliveryError(f"http_{resp.status}")
        except DeliveryError:
            raise
        except Exception as e:  # noqa: BLE001 - only a code is kept
            raise DeliveryError("webhook_" + type(e).__name__[:30].lower()) from None


def adapters_from_env() -> dict:
    out: dict = {}
    url = (os.environ.get(WEBHOOK_URL_ENV) or "").strip()
    if url:
        out["webhook"] = WebhookAdapter(url, (os.environ.get(WEBHOOK_SECRET_ENV) or "").strip())
    return out


def backoff_s(attempts: int) -> int:
    return min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** max(0, min(attempts, 20)))


def payload_of(conn: Any, row: tuple) -> Optional[dict]:
    a = conn.execute("SELECT scope_kind, scope_id, rule, severity, reason, subject_kind, subject_id, state, first_seen, "
                     "last_seen FROM cc_monitor_alerts WHERE alert_key = %s", (row[1],)).fetchone()
    if a is None:
        return None
    return {"event": row[2], "alert_key": row[1], "org_id": row[3], "scope": {"kind": a[0], "id": a[1]}, "rule": a[2],
            "severity": a[3], "reason": a[4], "subject": {"kind": a[5], "id": a[6]}, "state": a[7],
            "first_seen": a[8].isoformat(), "last_seen": a[9].isoformat()}


def deliver(conn: Any, adapters: dict, now: Optional[dt.datetime] = None) -> dict:
    """Send the due pending rows of the channels in `adapters` (others wait). The caller commits."""
    now = now or dt.datetime.now(dt.timezone.utc)
    rows = conn.execute(
        "SELECT id, alert_key, event, org_id, channel, attempts FROM cc_monitor_alert_outbox WHERE status = 'pending' "
        "AND next_attempt_at <= %s AND channel = ANY(%s) ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED",
        (now, sorted(adapters), DELIVER_BATCH)).fetchall()
    sent = failed = dead = 0
    for r in rows:
        payload = payload_of(conn, r)
        try:
            if payload is None:
                raise DeliveryError("alert_missing")
            adapters[r[4]].send(payload)
            conn.execute("UPDATE cc_monitor_alert_outbox SET status = 'sent', sent_at = %s, attempts = attempts + 1, "
                         "last_error = NULL WHERE id = %s", (now, r[0]))
            sent += 1
        except DeliveryError as e:
            attempts = r[5] + 1
            if attempts >= MAX_ATTEMPTS or str(e) == "alert_missing":
                conn.execute("UPDATE cc_monitor_alert_outbox SET status = 'dead', attempts = %s, last_error = %s "
                             "WHERE id = %s", (attempts, str(e)[:48], r[0]))
                dead += 1
            else:
                conn.execute("UPDATE cc_monitor_alert_outbox SET attempts = %s, last_error = %s, next_attempt_at = %s "
                             "WHERE id = %s", (attempts, str(e)[:48], now + dt.timedelta(seconds=backoff_s(attempts)), r[0]))
                failed += 1
    return {"sent": sent, "retry": failed, "dead": dead}


# ----------------------------------------------------------------------------------------------------------- the job
_running = threading.Lock()


def run_once(connect: Callable[[], Any], adapters: Optional[dict] = None, now: Optional[float] = None) -> Optional[dict]:
    """One pass: every org evaluated, then delivery. None when another pass is running here or on another replica.
    `connect()` is a context manager yielding a system connection (no tenant role)."""
    if not _running.acquire(blocking=False):
        return None
    try:
        with connect() as conn:
            if not conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (LOCK_ID,)).fetchone()[0]:
                conn.rollback()
                return None
            ensure_schema(conn)
            out: dict = {"orgs": {}}
            for org in _orgs(conn):
                try:
                    with conn.transaction():
                        out["orgs"][org] = evaluate_org(conn, org, now)
                except Exception as e:  # noqa: BLE001 - one org's failure never stops the others
                    logger.warning("alert evaluation failed for an org: %s", type(e).__name__)
            try:  # enforcement coverage: refresh each active workspace's roll-up and decide its alerts (own state machine, own savepoint)
                out["coverage"] = _coverage_pass(conn, now)
            except Exception as e:  # noqa: BLE001 - never stops delivery
                logger.warning("coverage pass failed: %s", type(e).__name__)
            out["delivery"] = deliver(conn, adapters if adapters is not None else adapters_from_env())
            conn.commit()
            return out
    finally:
        _running.release()


def _coverage_pass(conn: Any, now: Optional[float]) -> dict:
    from context_compiler import enforcement_coverage as ec
    if not ec.flag_on():
        return {"enabled": False}
    n = {"workspaces": 0, "fired": 0, "cleared": 0}
    ms = int((now if now is not None else time.time()) * 1000)
    for (ws,) in conn.execute("SELECT workspace_id FROM cc_workspaces WHERE status = 'active'").fetchall():
        with conn.transaction():
            ec.refresh(conn, ws, ms)
            r = ec.evaluate_alerts(conn, ws, ms)
        n["workspaces"] += 1
        n["fired"] += r["fired"]
        n["cleared"] += r["cleared"]
    return n


def register(app: Any, connect: Callable[[], Any], mode: Callable[[], str]) -> None:
    """Start the evaluator loop at startup in shared mode (unless CC_ALERT_JOB=off)."""
    import asyncio
    import random

    @app.on_event("startup")
    async def _alert_job_start() -> None:
        if mode() != "shared" or not enabled():
            return
        from starlette.concurrency import run_in_threadpool

        async def _loop():
            while True:
                await asyncio.sleep(interval_s() * (0.9 + 0.2 * random.random()))
                try:
                    await run_in_threadpool(lambda: run_once(connect))
                except Exception:  # noqa: BLE001
                    logger.warning("alert job pass failed", exc_info=True)
        app.state.alert_job_task = asyncio.create_task(_loop())


# ---------------------------------------------------------------------------------------------------------- read API
def visible_where(scope: dict, org_id: str) -> tuple:
    """(sql, params) limiting cc_monitor_alerts to what the monitoring `scope` covers."""
    if scope.get("kind") == "org":
        return "org_id = %s", [org_id]
    return ("org_id = %s AND ((scope_kind = 'department' AND scope_id = ANY(%s)) OR "
            "(scope_kind = 'workspace' AND scope_id = ANY(%s)))",
            [org_id, list(scope.get("department_ids") or []), list(scope.get("workspace_ids") or [])])


COLUMNS = ("alert_key", "scope_kind", "scope_id", "rule", "severity", "reason", "subject_kind", "subject_id", "state",
           "first_seen", "last_seen", "resolved_at", "acked_at", "version")


def list_states(conn: Any, scope: dict, org_id: str, state: Optional[str], limit: int) -> list:
    where, params = visible_where(scope, org_id)
    if state:
        where += " AND state = %s"
        params.append(state)
    rows = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM cc_monitor_alerts WHERE {where} "
                        "ORDER BY last_seen DESC LIMIT %s", (*params, limit)).fetchall()
    out = []
    for r in rows:
        d = dict(zip(COLUMNS, r))
        for k in ("first_seen", "last_seen", "resolved_at", "acked_at"):
            d[k] = d[k].isoformat() if d[k] else None
        out.append(d)
    return out


def may_act(scope: dict, row: dict, role: str, dept_admin_of: list, conn: Any) -> bool:
    """Acknowledge / resolve: an org admin (role admin) on anything visible; a department admin on its departments'
    alerts and their workspaces'. Auditors and plain members read only."""
    from context_compiler.dashboard import permissions
    if permissions.org_admin(role):
        return True
    deps = set(dept_admin_of or [])
    if not deps:
        return False
    if row["scope_kind"] == "department":
        return row["scope_id"] in deps
    if row["scope_kind"] == "workspace":
        r = conn.execute("SELECT department_id FROM cc_workspace_departments WHERE workspace_id = %s",
                         (row["scope_id"],)).fetchone()
        return bool(r) and r[0] in deps
    return False


def act(conn: Any, scope: dict, org_id: str, key: str, action: str, actor: str, role: str, dept_admin_of: list,
        expected_version: Optional[int]) -> tuple:
    """(row, None) or (None, (status, code))."""
    where, params = visible_where(scope, org_id)
    r = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM cc_monitor_alerts WHERE alert_key = %s AND {where} FOR UPDATE",
                     (key, *params)).fetchone()
    if r is None:
        return None, (404, "alert_not_found")
    row = dict(zip(COLUMNS, r))
    if not may_act(scope, row, role, dept_admin_of, conn):
        return None, (403, "alert_action_forbidden")
    if expected_version is not None and expected_version != row["version"]:
        return None, (409, "version_conflict")
    try:
        nxt = _core("rollup_alert_action", {"state": row["state"], "action": action})["state"]
    except Exception as e:  # noqa: BLE001
        code = str(e) if str(e) in ("alert_transition_refused", "invalid_alert_action") else "alert_transition_refused"
        return None, (409 if code == "alert_transition_refused" else 400, code)
    now = dt.datetime.now(dt.timezone.utc)
    if nxt == "acknowledged":
        conn.execute("UPDATE cc_monitor_alerts SET state = 'acknowledged', acked_by = %s, acked_at = %s, "
                     "version = version + 1 WHERE alert_key = %s", (actor[:255], now, key))
    else:
        conn.execute("UPDATE cc_monitor_alerts SET state = 'resolved', resolved_at = %s, version = version + 1 "
                     "WHERE alert_key = %s", (now, key))
    return {**row, "state": nxt, "version": row["version"] + 1}, None
