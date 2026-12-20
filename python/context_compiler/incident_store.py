"""Anomaly and incident storage (plan 2026-11-05, Part 2 (c), slice I-3): the four tables, the exactly-once store and
the reads. SQL and glue only: what the lifecycle allows (transitions, the 6 h merge rule, the 24 h reopen window, the
6-bucket auto-resolve, severity, the plain-words explanation) is decided by the Rust core (`cc_baseline::lifecycle`,
through `context_compiler.baseline`); nothing here re-implements it.

Kept identical to the block appended to metrics/schema.sql (a test checks it). All four tables are additive, carry a
`workspace_id` (RLS shape `direct`) and hold counts, numbers, times and fixed codes only: no prompt, no content.

Exactly once: every write to an incident goes through a transaction-scoped advisory lock on the incident's signature
(`pg_advisory_xact_lock`, the same pattern as `record_quality_alert`) plus `ON CONFLICT` on the unique keys, so two
replicas ticking at once write one anomaly row, one incident and one notice; a lost lock still cannot double-write.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable, Iterable, Optional

from context_compiler import baseline

logger = logging.getLogger("context_compiler.incident_store")

WORKSPACE = "ws_default"  # the detector reads install-wide aggregates; its rows are the default workspace's
ANY_WORKSPACE = "*"  # `workspaces=[ANY_WORKSPACE]`: no workspace filter (an org-level reader, or a read by incident id)


def _ws_where(workspaces: Any) -> tuple:
    """(SQL condition, args) for a read over `workspaces` (None: the Default workspace, as before)."""
    ws = [WORKSPACE] if workspaces is None else [str(w) for w in workspaces]
    if ANY_WORKSPACE in ws:
        return "TRUE", []
    return "workspace_id = ANY(%s)", [ws]
STATUSES = ("open", "acknowledged", "resolved")
SEVERITIES = ("suspected", "confirmed", "critical")

INCIDENT_DDL = """
-- Anomaly detector storage (incidents, I-3): detections, grouped incidents, their append-only events and links.
CREATE TABLE IF NOT EXISTS cc_anomalies (
    id            BIGSERIAL PRIMARY KEY,
    workspace_id  TEXT NOT NULL DEFAULT 'ws_default',
    series        TEXT NOT NULL,
    scope_key     TEXT NOT NULL DEFAULT '',
    window_start  TIMESTAMPTZ NOT NULL,
    window_end    TIMESTAMPTZ NOT NULL,
    observed      DOUBLE PRECISION NOT NULL,
    baseline      DOUBLE PRECISION NOT NULL,
    mad           DOUBLE PRECISION NOT NULL DEFAULT 0,
    robust_z      DOUBLE PRECISION NOT NULL,
    state         TEXT NOT NULL DEFAULT 'attached',
    incident_id   BIGINT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (workspace_id, series, scope_key, window_start)
);
CREATE INDEX IF NOT EXISTS idx_anomalies_recent ON cc_anomalies(workspace_id, window_start DESC);
CREATE INDEX IF NOT EXISTS idx_anomalies_incident ON cc_anomalies(incident_id);
CREATE INDEX IF NOT EXISTS idx_anomalies_created ON cc_anomalies(created_at);
CREATE TABLE IF NOT EXISTS cc_incidents (
    id             BIGSERIAL PRIMARY KEY,
    workspace_id   TEXT NOT NULL DEFAULT 'ws_default',
    title          TEXT NOT NULL,
    severity       TEXT NOT NULL DEFAULT 'suspected',
    status         TEXT NOT NULL DEFAULT 'open',
    owner          TEXT NOT NULL DEFAULT '',
    namespace_id   TEXT NOT NULL DEFAULT '',
    signature      TEXT NOT NULL,
    series         TEXT NOT NULL DEFAULT '',
    scope_key      TEXT NOT NULL DEFAULT '',
    first_seen     TIMESTAMPTZ NOT NULL,
    last_seen      TIMESTAMPTZ NOT NULL,
    anomaly_count  INTEGER NOT NULL DEFAULT 1,
    auto_resolved  BOOLEAN NOT NULL DEFAULT FALSE,
    acknowledged_by TEXT NOT NULL DEFAULT '',
    acknowledged_at TIMESTAMPTZ,
    resolved_by    TEXT NOT NULL DEFAULT '',
    resolved_at    TIMESTAMPTZ,
    summary_json   JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_incidents_one_open ON cc_incidents(workspace_id, signature) WHERE status <> 'resolved';
CREATE INDEX IF NOT EXISTS idx_incidents_list ON cc_incidents(workspace_id, status, last_seen DESC);
CREATE INDEX IF NOT EXISTS idx_incidents_last_seen ON cc_incidents(last_seen);
CREATE TABLE IF NOT EXISTS cc_incident_events (
    id            BIGSERIAL PRIMARY KEY,
    workspace_id  TEXT NOT NULL DEFAULT 'ws_default',
    incident_id   BIGINT NOT NULL,
    at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    kind          TEXT NOT NULL,
    actor         TEXT NOT NULL DEFAULT 'system',
    detail        JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_incident_events_incident ON cc_incident_events(incident_id, at);
CREATE INDEX IF NOT EXISTS idx_incident_events_at ON cc_incident_events(at);
CREATE TABLE IF NOT EXISTS cc_incident_links (
    workspace_id  TEXT NOT NULL DEFAULT 'ws_default',
    incident_id   BIGINT NOT NULL,
    run_id        UUID NOT NULL,
    event_ref     TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (incident_id, run_id, event_ref)
);
CREATE INDEX IF NOT EXISTS idx_incident_links_run ON cc_incident_links(run_id);
CREATE INDEX IF NOT EXISTS idx_incident_links_created ON cc_incident_links(created_at);
-- The event log is the audit of an incident: rows are added, never changed (retention may delete old ones).
CREATE OR REPLACE FUNCTION cc_incident_events_no_update() RETURNS trigger AS $fn$
BEGIN
    RAISE EXCEPTION 'cc_incident_events is append-only' USING ERRCODE = 'insufficient_privilege';
END
$fn$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS cc_incident_events_append_only ON cc_incident_events;
CREATE TRIGGER cc_incident_events_append_only BEFORE UPDATE ON cc_incident_events
    FOR EACH ROW EXECUTE FUNCTION cc_incident_events_no_update();
"""


# Added after the incident block (additive only): expectations ("this is expected"), the suppression and owner columns,
# and the one-escalation-per-incident guard. cc_run_expectations is the table the data-capture register names.
EXPECTATION_DDL = """
-- Expectations (incidents I-5): rules the detector reads before it opens an incident. Rows are never deleted by the
-- product (revoking sets revoked_at); every create, edit and revoke is also audited. Numbers, times, codes, a reason.
CREATE TABLE IF NOT EXISTS cc_run_expectations (
    id             BIGSERIAL PRIMARY KEY,
    workspace_id   TEXT NOT NULL DEFAULT 'ws_default',
    series         TEXT NOT NULL,
    scope_key      TEXT NOT NULL DEFAULT '',
    side           TEXT NOT NULL,
    limit_value    DOUBLE PRECISION NOT NULL,
    baseline       DOUBLE PRECISION NOT NULL DEFAULT 0,
    cap_factor     DOUBLE PRECISION NOT NULL DEFAULT 1.5,
    cap_mode       TEXT NOT NULL DEFAULT 'observed',
    window_json    JSONB,
    reason         TEXT NOT NULL,
    incident_id    BIGINT,
    created_by     TEXT NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    effective_from TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at     TIMESTAMPTZ NOT NULL,
    edited_by      TEXT NOT NULL DEFAULT '',
    edited_at      TIMESTAMPTZ,
    revoked_by     TEXT NOT NULL DEFAULT '',
    revoked_at     TIMESTAMPTZ,
    revoke_reason  TEXT NOT NULL DEFAULT '',
    matched_count  INTEGER NOT NULL DEFAULT 0,
    last_matched_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_run_expectations_live ON cc_run_expectations(workspace_id, series, scope_key) WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_run_expectations_expires ON cc_run_expectations(expires_at);
ALTER TABLE cc_anomalies ADD COLUMN IF NOT EXISTS suppressed_by BIGINT;
ALTER TABLE cc_anomalies ADD COLUMN IF NOT EXISTS exceeds_by BIGINT;
ALTER TABLE cc_anomalies ADD COLUMN IF NOT EXISTS run_id UUID;
CREATE INDEX IF NOT EXISTS idx_anomalies_suppressed ON cc_anomalies(suppressed_by) WHERE suppressed_by IS NOT NULL;
ALTER TABLE cc_incidents ADD COLUMN IF NOT EXISTS owner_type TEXT;
ALTER TABLE cc_incidents ADD COLUMN IF NOT EXISTS owner_id TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS idx_incident_events_one_escalation ON cc_incident_events(incident_id) WHERE kind = 'escalation';
"""


class IncidentError(Exception):
    """A refused change; `code` is a fixed string (`not_found`, `illegal_transition`)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def ensure_schema(conn: Any) -> None:
    """Create the tables when they are missing (the proxy's schema.sql normally has). Replicas starting together would
    deadlock on CREATE OR REPLACE FUNCTION, so the DDL runs under an advisory lock and only if the last object is
    absent. The caller commits."""
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    def done() -> bool:
        row = conn.execute("SELECT to_regclass('cc_run_expectations'), to_regclass('idx_incident_events_one_escalation'), "
                           "to_regclass('cc_incident_links')").fetchone()
        tagged = conn.execute("SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'cc_anomalies' "
                              "AND column_name = 'run_id' AND table_schema = current_schema())").fetchone()[0]
        return all(x is not None for x in row) and bool(tagged)
    if done():
        return
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('cc_incident_schema', 0))")
    if not done():
        if conn.execute("SELECT to_regclass('cc_incident_links')").fetchone()[0] is None:
            conn.execute(INCIDENT_DDL)
        conn.execute(EXPECTATION_DDL)
        conn.execute("ALTER TABLE cc_anomalies ADD COLUMN IF NOT EXISTS run_id UUID")  # a database made before detections carried their run


def _lock(conn: Any, signature: str) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("cc_incident:" + signature,))


def _event(conn: Any, ws: str, incident_id: int, kind: str, actor: str, detail: Optional[dict] = None) -> None:
    conn.execute(
        "INSERT INTO cc_incident_events (workspace_id, incident_id, kind, actor, detail) VALUES (%s, %s, %s, %s, %s::jsonb)",
        (ws, incident_id, kind, actor[:200], json.dumps(detail or {})))


def _title(a: dict, summary: dict) -> str:
    where = "" if a["scope"] in ("", "all") else f" ({a['scope']})"
    way = "above" if a["observed"] >= a["baseline"] else "below"
    return f"{summary.get('title', a['series'])}{where} far {way} its usual level"


def live_expectations(conn: Any, now: int, ws: str = WORKSPACE) -> list[dict]:
    """The expectations in force at `now`, in the shape of the Rust matcher. Reads only; the caller ends the transaction."""
    rows = conn.execute(
        """SELECT id, series, scope_key, side, limit_value, extract(epoch FROM effective_from)::bigint,
                  extract(epoch FROM expires_at)::bigint, window_json
           FROM cc_run_expectations WHERE workspace_id = %s AND revoked_at IS NULL AND expires_at > to_timestamp(%s)""",
        (ws, now)).fetchall()
    return [{"id": r[0], "series": r[1], "scope": r[2], "side": r[3], "limit": float(r[4]), "created_at": int(r[5]),
             "expires_at": int(r[6]), "revoked": False, "window": r[7]} for r in rows]


def _verdict(a: dict, expectations: list[dict], now: int, existing_severity: Optional[str]) -> dict:
    """The Rust verdict for one detection. Fails closed: with no expectations, an older core or any error the answer is
    "none", so the incident opens as it always did."""
    if not expectations:
        return {"verdict": "none"}
    try:
        det = {"series": a["series"], "scope": a["scope"], "window_start": a["window_start"], "window_end": a["window_end"],
               "observed": a["observed"], "baseline": a["baseline"], "security": bool(a.get("security")),
               "severity": existing_severity}
        return baseline.expectations("evaluate", {"detection": det, "expectations": expectations, "now": now})
    except Exception as e:  # noqa: BLE001 - BaselineUnavailable (older core), ValueError: no suppression
        logger.debug("expectation check failed closed: %s", type(e).__name__)
        return {"verdict": "none"}


def _owner_label(conn: Any, incident_id: int) -> str:
    r = conn.execute("SELECT owner_type, owner_id, owner FROM cc_incidents WHERE id = %s", (incident_id,)).fetchone()
    if r is None:
        return ""
    if r[0] in ("user", "group") and r[1]:
        name = None
        if conn.execute("SELECT to_regclass('cc_principals') IS NOT NULL").fetchone()[0]:
            row = conn.execute("SELECT display_name FROM cc_principals WHERE principal_id = %s", (r[1],)).fetchone()
            name = row[0] if row else None
        return (name or r[1]) + (" (group)" if r[0] == "group" else "")
    return r[2] or ""


def record_anomalies(conn: Any, anomalies: Iterable[dict], now: int, ws: str = WORKSPACE,
                     links: Optional[Callable[[dict], list]] = None) -> list[dict]:
    """Store detections (the `baseline.replay` shape) and fold each into an incident by the core's rules. Each
    anomaly is its own transaction. Returns the notices to send: `{kind: opened|reopened|escalated, incident_id,
    severity, title, owner}`; an anomaly already stored (a replay finds the same ones every tick) yields nothing.

    Expectations are consulted BEFORE an incident is opened or extended (Rust `expectations::evaluate`): a detection
    inside an expectation's band is stored with `state = 'suppressed'` and `suppressed_by`, opens no incident and
    yields no notice; one beyond the band opens the incident as usual, marked `exceeds_by`. An anomaly dict may carry
    `security: true` (a guard stop of kind security is behind it): that is never suppressed."""
    notices: list[dict] = []
    exps = live_expectations(conn, now, ws)
    conn.rollback()
    for a in sorted(anomalies, key=lambda x: x["window_start"]):
        sig = baseline.signature(a["series"], a["scope"])
        # the runs behind this detection (ids, or {run_id, cost_usd, at}); the Rust core picks the one it is tagged with (None: no run)
        cands = [c if isinstance(c, dict) else {"run_id": str(c)} for c in (links(a) if links else [])]
        run_ids = [str(c["run_id"]) for c in cands]
        run_tag = baseline.lifecycle("primary_run", {"series": a["series"], "runs": cands})["run_id"] if cands else None
        _lock(conn, ws + "|" + sig)
        cur = conn.execute(
            """SELECT id, status, severity, anomaly_count, extract(epoch FROM last_seen)::bigint,
                      extract(epoch FROM resolved_at)::bigint
               FROM cc_incidents WHERE workspace_id = %s AND signature = %s
               ORDER BY (status <> 'resolved') DESC, last_seen DESC LIMIT 1 FOR UPDATE""", (ws, sig)).fetchone()
        unresolved_sev = cur[2] if cur is not None and cur[1] != "resolved" else None
        verdict = _verdict(a, exps, now, unresolved_sev)
        if verdict["verdict"] == "suppress":
            row = conn.execute(
                """INSERT INTO cc_anomalies (workspace_id, series, scope_key, window_start, window_end, observed, baseline, mad,
                                             robust_z, state, suppressed_by, run_id)
                   VALUES (%s, %s, %s, to_timestamp(%s), to_timestamp(%s), %s, %s, %s, %s, 'suppressed', %s, %s::uuid)
                   ON CONFLICT (workspace_id, series, scope_key, window_start) DO NOTHING RETURNING id""",
                (ws, a["series"], a["scope"], a["window_start"], a["window_end"], a["observed"], a["baseline"],
                 a.get("mad", 0.0), a["robust_z"], verdict["id"], run_tag)).fetchone()
            if row is not None:
                conn.execute("UPDATE cc_run_expectations SET matched_count = matched_count + 1, last_matched_at = NOW() WHERE id = %s",
                             (verdict["id"],))
            conn.commit()
            continue
        exceeds_by = verdict["id"] if verdict["verdict"] == "exceeds" else None
        row = conn.execute(
            """INSERT INTO cc_anomalies (workspace_id, series, scope_key, window_start, window_end, observed, baseline, mad, robust_z,
                                         exceeds_by, run_id)
               VALUES (%s, %s, %s, to_timestamp(%s), to_timestamp(%s), %s, %s, %s, %s, %s, %s::uuid)
               ON CONFLICT (workspace_id, series, scope_key, window_start) DO NOTHING RETURNING id""",
            (ws, a["series"], a["scope"], a["window_start"], a["window_end"], a["observed"], a["baseline"],
             a.get("mad", 0.0), a["robust_z"], exceeds_by, run_tag)).fetchone()
        if row is None:  # another replica, or an earlier tick, has this one
            conn.commit()
            continue
        anomaly_id = row[0]
        existing = None if cur is None else {"status": cur[1], "last_seen": int(cur[4]),
                                             "resolved_at": None if cur[5] is None else int(cur[5])}
        decision = baseline.lifecycle("decide", {"existing": existing, "start": a["window_start"], "now": now})["decision"]
        explain = baseline.lifecycle("explain", a)
        summary = {**explain, "window_start": a["window_start"], "window_end": a["window_end"]}
        incident_id: int
        if decision == "supersede_then_new":
            incident_id = cur[0]
            _close(conn, ws, incident_id, "system", auto=True, detail={"reason": "superseded", "by_anomaly": anomaly_id})
            decision = "new"
        if decision == "new":
            sev = baseline.lifecycle("severity", {"anomalies": 1})["severity"]
            r = conn.execute(
                """INSERT INTO cc_incidents (workspace_id, title, severity, signature, series, scope_key,
                                              first_seen, last_seen, summary_json)
                   VALUES (%s, %s, %s, %s, %s, %s, to_timestamp(%s), to_timestamp(%s), %s::jsonb)
                   ON CONFLICT (workspace_id, signature) WHERE status <> 'resolved' DO NOTHING RETURNING id""",
                (ws, _title(a, summary), sev, sig, a["series"], a["scope"], a["window_start"], a["window_end"],
                 json.dumps(summary))).fetchone()
            if r is not None:
                incident_id = r[0]
                _event(conn, ws, incident_id, "opened", "system", {"anomaly_id": anomaly_id, "severity": sev})
                notices.append({"kind": "opened", "incident_id": incident_id, "severity": sev, "title": _title(a, summary), "owner": ""})
            else:  # lost a race the lock should have prevented: attach to the winner
                incident_id = conn.execute(
                    "SELECT id FROM cc_incidents WHERE workspace_id = %s AND signature = %s AND status <> 'resolved'",
                    (ws, sig)).fetchone()[0]
                decision = "attach"
        if decision in ("attach", "reopen"):
            incident_id = cur[0]
            if decision == "reopen":
                conn.execute(
                    """UPDATE cc_incidents SET status = 'open', auto_resolved = FALSE, resolved_at = NULL, resolved_by = '',
                              acknowledged_at = NULL, acknowledged_by = '', updated_at = NOW() WHERE id = %s""", (incident_id,))
                _event(conn, ws, incident_id, "reopened", "system", {"anomaly_id": anomaly_id})
            count = cur[3] + 1 if cur else 1
            sev = baseline.lifecycle("severity", {"anomalies": count, "current": cur[2]})
            conn.execute(
                """UPDATE cc_incidents SET anomaly_count = %s, severity = %s,
                          last_seen = GREATEST(last_seen, to_timestamp(%s)), summary_json = %s::jsonb, updated_at = NOW()
                   WHERE id = %s""", (count, sev["severity"], a["window_end"], json.dumps(summary), incident_id))
            _event(conn, ws, incident_id, "anomaly_added", "system", {"anomaly_id": anomaly_id, "observed": a["observed"]})
            owner = _owner_label(conn, incident_id)
            if decision == "reopen":
                notices.append({"kind": "reopened", "incident_id": incident_id, "severity": sev["severity"], "title": _title(a, summary), "owner": owner})
            elif sev["escalated"]:
                _event(conn, ws, incident_id, "severity_changed", "system", {"from": cur[2], "to": sev["severity"]})
                notices.append({"kind": "escalated", "incident_id": incident_id, "severity": sev["severity"], "title": _title(a, summary), "owner": owner})
        if exceeds_by is not None:
            _event(conn, ws, incident_id, "exceeds_expectation", "system", {"expectation_id": exceeds_by, "anomaly_id": anomaly_id,
                                                                            "observed": a["observed"]})
        conn.execute("UPDATE cc_anomalies SET incident_id = %s WHERE id = %s", (incident_id, anomaly_id))
        for run_id in run_ids:
            conn.execute(
                "INSERT INTO cc_incident_links (workspace_id, incident_id, run_id) VALUES (%s, %s, %s::uuid) ON CONFLICT DO NOTHING",
                (ws, incident_id, str(run_id)))
        conn.commit()  # releases the advisory lock
    return notices


def _close(conn: Any, ws: str, incident_id: int, actor: str, auto: bool, detail: dict) -> None:
    conn.execute(
        """UPDATE cc_incidents SET status = 'resolved', auto_resolved = %s, resolved_at = NOW(), resolved_by = %s,
                  updated_at = NOW() WHERE id = %s""", (auto, actor[:200], incident_id))
    _event(conn, ws, incident_id, "auto_resolved" if auto else "resolved", actor, detail)


def auto_resolve(conn: Any, signature: str, in_baseline: int, ws: str = WORKSPACE, new_linked: int = 0) -> list[int]:
    """Close the unresolved incident of `signature` when the core says the series has been inside its baseline for
    long enough. Returns the incident ids closed (empty or one)."""
    if not baseline.lifecycle("auto_resolve", {"in_baseline": in_baseline, "new_linked": new_linked})["resolve"]:
        return []
    _lock(conn, ws + "|" + signature)
    rows = conn.execute(
        "SELECT id FROM cc_incidents WHERE workspace_id = %s AND signature = %s AND status <> 'resolved' FOR UPDATE",
        (ws, signature)).fetchall()
    for (iid,) in rows:
        _close(conn, ws, iid, "system", auto=True, detail={"in_baseline_buckets": in_baseline})
    conn.commit()
    return [r[0] for r in rows]


def transition(conn: Any, incident_id: int, to: str, actor: str, note: str = "") -> dict:
    """A person's change: acknowledge or resolve (or reopen). The core decides whether it is allowed. The caller
    audits it. Raises IncidentError(`not_found` | `illegal_transition`)."""
    row = conn.execute("SELECT workspace_id, signature, status FROM cc_incidents WHERE id = %s", (incident_id,)).fetchone()
    if row is None:
        conn.rollback()
        raise IncidentError("not_found")
    ws, sig = row[0], row[1]
    _lock(conn, ws + "|" + sig)
    cur = conn.execute("SELECT status FROM cc_incidents WHERE id = %s FOR UPDATE", (incident_id,)).fetchone()
    verdict = baseline.lifecycle("transition", {"from": cur[0], "to": to, "auto": False})
    if not verdict["ok"]:
        conn.rollback()
        raise IncidentError("illegal_transition")
    if to == "acknowledged":
        conn.execute("UPDATE cc_incidents SET status = 'acknowledged', acknowledged_by = %s, acknowledged_at = NOW(), "
                     "owner = CASE WHEN owner = '' THEN %s ELSE owner END, updated_at = NOW() WHERE id = %s",
                     (actor[:200], actor[:200], incident_id))
        _event(conn, ws, incident_id, "acknowledged", actor, {"note": note[:500]} if note else {})
    elif to == "resolved":
        _close(conn, ws, incident_id, actor, auto=False, detail={"note": note[:500]} if note else {})
    else:  # reopen
        conn.execute("UPDATE cc_incidents SET status = 'open', auto_resolved = FALSE, resolved_at = NULL, resolved_by = '', "
                     "updated_at = NOW() WHERE id = %s", (incident_id,))
        _event(conn, ws, incident_id, "reopened", actor, {"note": note[:500]} if note else {})
    conn.commit()
    return get_incident(conn, incident_id) or {}


def resolve_owner(conn: Any, ws: str, owner_type: str, owner_id: str) -> str:
    """The display name of an owner that is a real, active principal of this install's organisation, of the kind asked
    for (a user or a group; the principals tables are the organisation's, and incidents are the organisation's too:
    the detector reads install-wide aggregates, so a workspace member list does not apply). Raises
    IncidentError(`owner_not_found`) otherwise: an owner that cannot be resolved (missing, disabled, wrong kind, or
    not visible to this session) is never stored, the incident stays as it was (unassigned when it was)."""
    if not conn.execute("SELECT to_regclass('cc_principals') IS NOT NULL").fetchone()[0]:
        raise IncidentError("owner_not_found")
    row = conn.execute("SELECT kind, status, display_name FROM cc_principals WHERE principal_id = %s", (owner_id,)).fetchone()
    if row is None or row[0] != owner_type or row[1] != "active":
        raise IncidentError("owner_not_found")
    return row[2] or owner_id


def assign(conn: Any, incident_id: int, owner_type: str, owner_id: str, actor: str, note: str = "") -> dict:
    """Give an incident an owner (a user or a group) or clear it (`unassigned`). The Rust lifecycle checks the request
    (a resolved incident takes none; assigning the same owner again writes nothing). The caller audits it first.
    Raises IncidentError(`not_found` | `illegal_transition` | `bad_owner` | `bad_owner_type` | `owner_not_found`)."""
    row = conn.execute("SELECT workspace_id, signature FROM cc_incidents WHERE id = %s", (incident_id,)).fetchone()
    if row is None:
        conn.rollback()
        raise IncidentError("not_found")
    ws, sig = row
    _lock(conn, ws + "|" + sig)
    cur = conn.execute("SELECT status, owner_type, owner_id FROM cc_incidents WHERE id = %s FOR UPDATE", (incident_id,)).fetchone()
    verdict = baseline.lifecycle("assign", {"status": cur[0], "owner_type": owner_type, "owner_id": owner_id,
                                            "current_type": cur[1] or "unassigned", "current_id": cur[2] or ""})
    if not verdict["ok"]:
        conn.rollback()
        raise IncidentError(verdict["code"])
    if verdict["changed"]:
        name = ""
        if verdict["owner_type"] != "unassigned":
            try:
                name = resolve_owner(conn, ws, verdict["owner_type"], verdict["owner_id"])
            except IncidentError:
                conn.rollback()
                raise
        conn.execute("UPDATE cc_incidents SET owner_type = %s, owner_id = %s, updated_at = NOW() WHERE id = %s",
                     (verdict["owner_type"], verdict["owner_id"] or None, incident_id))
        _event(conn, ws, incident_id, "assigned", actor, {"owner_type": verdict["owner_type"], "owner_id": verdict["owner_id"],
                                                          "owner_name": name, "from_type": cur[1] or "unassigned",
                                                          "from_id": cur[2] or "", **({"note": note[:500]} if note else {})})
    conn.commit()
    return get_incident(conn, incident_id) or {}


def escalate_unacknowledged(conn: Any, now: int, hours: int, ws: str = WORKSPACE) -> list[dict]:
    """The one-time escalation: an incident that has stayed open and unacknowledged for `hours` (the Rust rule) gets one
    `escalation` event and yields one notice. Exactly once across replicas: the signature lock plus a partial unique
    index on (incident_id) where kind = 'escalation'. Returns the notices."""
    if hours <= 0:
        return []
    rows = conn.execute(
        """SELECT i.id, i.signature, i.severity, i.title,
                  extract(epoch FROM GREATEST(i.created_at, COALESCE((SELECT max(e.at) FROM cc_incident_events e
                          WHERE e.incident_id = i.id AND e.kind = 'reopened'), i.created_at)))::bigint
           FROM cc_incidents i WHERE i.workspace_id = %s AND i.status = 'open'""", (ws,)).fetchall()
    conn.rollback()
    notices: list[dict] = []
    for iid, sig, sev, title, since in rows:
        if not baseline.lifecycle("escalate", {"status": "open", "open_since": int(since), "now": now, "hours": hours,
                                               "already_escalated": False})["escalate"]:
            continue
        _lock(conn, ws + "|" + sig)
        cur = conn.execute("SELECT status FROM cc_incidents WHERE id = %s FOR UPDATE", (iid,)).fetchone()
        if cur is None or cur[0] != "open":
            conn.rollback()
            continue
        got = conn.execute(
            """INSERT INTO cc_incident_events (workspace_id, incident_id, kind, actor, detail)
               VALUES (%s, %s, 'escalation', 'system', %s::jsonb)
               ON CONFLICT (incident_id) WHERE kind = 'escalation' DO NOTHING RETURNING id""",
            (ws, iid, json.dumps({"hours": hours, "reason": "open and unacknowledged"}))).fetchone()
        if got is not None:
            notices.append({"kind": "unacknowledged", "incident_id": iid, "severity": sev, "title": title, "hours": hours,
                            "owner": _owner_label(conn, iid)})
        conn.commit()
    return notices


# --- reads -----------------------------------------------------------------------------------------------------------

_INC_COLS = """id, workspace_id, title, severity, status, owner, signature, series, scope_key,
    extract(epoch FROM first_seen), extract(epoch FROM last_seen), anomaly_count, auto_resolved, acknowledged_by,
    extract(epoch FROM acknowledged_at), resolved_by, extract(epoch FROM resolved_at), summary_json,
    owner_type, owner_id,
    {owner_name},
    (SELECT max(a.exceeds_by) FROM cc_anomalies a WHERE a.incident_id = cc_incidents.id),
    EXISTS (SELECT 1 FROM cc_incident_events e WHERE e.incident_id = cc_incidents.id AND e.kind = 'escalation'),
    COALESCE((SELECT a.run_id FROM cc_anomalies a WHERE a.incident_id = cc_incidents.id AND a.run_id IS NOT NULL
              ORDER BY a.window_start DESC LIMIT 1),
             (SELECT l.run_id FROM cc_incident_links l WHERE l.incident_id = cc_incidents.id ORDER BY l.created_at LIMIT 1))"""


def _cols(conn: Any) -> str:
    """The incident columns; the owner's display name comes from cc_principals when the install has it (a database
    without the identity tables shows no name, and every named owner then reads as invalid)."""
    have = conn.execute("SELECT to_regclass('cc_principals') IS NOT NULL").fetchone()[0]
    return _INC_COLS.format(owner_name="(SELECT p.display_name FROM cc_principals p WHERE p.principal_id = cc_incidents.owner_id AND p.status = 'active')"
                            if have else "NULL::text")


def _inc(r: Any) -> dict:
    return {"id": r[0], "number": f"INC-{r[0]}", "workspace_id": r[1], "title": r[2], "severity": r[3], "status": r[4],
            "owner": r[5], "signature": r[6], "series": r[7], "scope": r[8], "first_seen": float(r[9]),
            "last_seen": float(r[10]), "anomaly_count": r[11], "auto_resolved": r[12], "acknowledged_by": r[13],
            "acknowledged_at": None if r[14] is None else float(r[14]), "resolved_by": r[15],
            "resolved_at": None if r[16] is None else float(r[16]), "summary": r[17] or {},
            "owner_type": r[18] or "unassigned", "owner_id": r[19] or "", "owner_name": r[20] or "",
            # a person or group that is gone or disabled: shown as unassigned, never as a dangling name
            "owner_valid": not (r[18] in ("user", "group") and r[20] is None),
            "exceeds_expectation": r[21] is not None, "exceeds_expectation_id": r[21], "escalated": bool(r[22]),
            "run_id": None if r[23] is None else str(r[23])}


def list_incidents(conn: Any, status: Optional[str] = None, severity: Optional[str] = None, series: Optional[str] = None,
                   since: Optional[float] = None, limit: int = 200, assigned_to: Optional[str] = None,
                   unassigned: bool = False, workspaces: Any = None) -> list[dict]:
    """Incidents of `workspaces` (ids; None: the Default workspace; `[ANY_WORKSPACE]`: every workspace)."""
    w, a = _ws_where(workspaces)
    where, args = [w], list(a)
    if assigned_to:  # the person, a group they belong to, or the name left by an acknowledge
        groups = ("(owner_type = 'group' AND owner_id IN (SELECT group_id FROM cc_group_members WHERE member_id = %s)) OR "
                  if conn.execute("SELECT to_regclass('cc_group_members') IS NOT NULL").fetchone()[0] else "")
        where.append("((owner_type = 'user' AND owner_id = %s) OR " + groups + "(owner_type IS NULL AND owner = %s))")
        args += [assigned_to, assigned_to, assigned_to] if groups else [assigned_to, assigned_to]
    if unassigned:
        where.append("(COALESCE(owner_type, 'unassigned') = 'unassigned' AND owner = '')")
    if status:
        where.append("status = %s")
        args.append(status)
    if severity:
        where.append("severity = %s")
        args.append(severity)
    if series:
        where.append("series = %s")
        args.append(series)
    if since is not None:
        where.append("last_seen >= to_timestamp(%s)")
        args.append(since)
    args.append(max(1, min(int(limit), 1000)))
    rows = conn.execute(f"SELECT {_cols(conn)}, (SELECT count(*) FROM cc_incident_links l WHERE l.incident_id = cc_incidents.id) "
                        f"FROM cc_incidents WHERE {' AND '.join(where)} ORDER BY (status <> 'resolved') DESC, last_seen DESC LIMIT %s",
                        args).fetchall()
    conn.rollback()
    return [{**_inc(r), "runs": r[24]} for r in rows]


def get_incident(conn: Any, incident_id: int, keep_tx: bool = False, workspaces: Any = None) -> Optional[dict]:
    """One incident, only when it belongs to one of `workspaces` (None: the Default workspace; `[ANY_WORKSPACE]`: any)."""
    w, a = _ws_where(workspaces)
    r = conn.execute(f"SELECT {_cols(conn)} FROM cc_incidents WHERE id = %s AND {w}", (incident_id, *a)).fetchone()
    if r is None:
        if not keep_tx:
            conn.rollback()
        return None
    out = _inc(r)
    out["events"] = [{"id": e[0], "at": float(e[1]), "kind": e[2], "actor": e[3], "detail": e[4] or {}} for e in conn.execute(
        "SELECT id, extract(epoch FROM at), kind, actor, detail FROM cc_incident_events WHERE incident_id = %s ORDER BY at, id",
        (incident_id,)).fetchall()]
    out["runs"] = [{"run_id": str(x[0]), "event_ref": x[1]} for x in conn.execute(
        "SELECT run_id, event_ref FROM cc_incident_links WHERE incident_id = %s ORDER BY created_at LIMIT 50", (incident_id,)).fetchall()]
    out["anomalies"] = [_anomaly(x) for x in conn.execute(_ANOM_SQL + " WHERE incident_id = %s ORDER BY window_start", (incident_id,)).fetchall()]
    s = out["summary"]
    out["what_changed"] = {"observed": s.get("observed"), "baseline_median": s.get("baseline"), "mad": s.get("mad"),
                           "robust_z": s.get("robust_z"), "unit": s.get("unit"),
                           "window_start": s.get("window_start"), "window_end": s.get("window_end")}
    if not keep_tx:
        conn.rollback()
    return out


_ANOM_SQL = """SELECT id, series, scope_key, extract(epoch FROM window_start), extract(epoch FROM window_end), observed,
    baseline, mad, robust_z, state, incident_id, suppressed_by, exceeds_by, run_id FROM cc_anomalies"""


def _anomaly(r: Any) -> dict:
    return {"id": r[0], "series": r[1], "scope": r[2], "window_start": float(r[3]), "window_end": float(r[4]),
            "observed": r[5], "baseline": r[6], "mad": r[7], "robust_z": r[8], "state": r[9], "incident_id": r[10],
            "suppressed_by": r[11], "exceeds_by": r[12], "run_id": None if r[13] is None else str(r[13])}


def list_anomalies(conn: Any, series: Optional[str] = None, since: Optional[float] = None, limit: int = 200,
                   workspaces: Any = None) -> list[dict]:
    w, a = _ws_where(workspaces)
    where, args = [w], list(a)
    if series:
        where.append("series = %s")
        args.append(series)
    if since is not None:
        where.append("window_start >= to_timestamp(%s)")
        args.append(since)
    args.append(max(1, min(int(limit), 1000)))
    rows = conn.execute(f"{_ANOM_SQL} WHERE {' AND '.join(where)} ORDER BY window_start DESC LIMIT %s", args).fetchall()
    conn.rollback()
    return [_anomaly(r) for r in rows]


def summary(conn: Any, workspaces: Any = None) -> dict:
    """Counts for the sidebar badge: unresolved incidents by status and severity, over `workspaces` (None: the Default one)."""
    w, a = _ws_where(workspaces)
    rows = conn.execute(f"SELECT status, severity, count(*) FROM cc_incidents WHERE {w} GROUP BY 1, 2", a).fetchall()
    conn.rollback()
    out = {"open": 0, "acknowledged": 0, "resolved": 0, "unresolved": 0, "by_severity": {s: 0 for s in SEVERITIES}}
    for status, sev, n in rows:
        out[status] = out.get(status, 0) + n
        if status != "resolved":
            out["unresolved"] += n
            out["by_severity"][sev] = out["by_severity"].get(sev, 0) + n
    return out
