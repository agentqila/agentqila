"""Rows of connector instances, their state and their dead letters (track E4). Rust decides what a config may hold
(`integrations_core.op("validate")`), which audit action a change is and which fields changed; this module reads and
writes rows and enforces optimistic `rev`. A config row never holds a secret value (Rust refuses it before it gets here),
and a dead letter row has no column that could hold payload content.
"""
from __future__ import annotations

import json
import uuid
from typing import Any, Optional

from context_compiler import integrations_core as core

COLS = ("connector_id", "kind", "name", "scope_kind", "scope_id", "org_id", "workspace_id", "config", "failure_mode", "enabled", "rev",
        "created_at", "created_by", "updated_at", "updated_by")
STATE_COLS = ("queued", "dropped", "dead_lettered", "delivered", "last_ok_at", "last_error_at", "last_error_class")
MAX_PER_SCOPE = 50


class ConnectorError(Exception):
    """A refusal with a stable code, an HTTP status and field errors (all content-free)."""

    def __init__(self, code: str, status: int = 422, errors: Optional[list] = None, message: str = ""):
        super().__init__(message or code)
        self.code, self.status, self.errors = code, status, errors or []


def _row(r: Any) -> dict:
    d = dict(zip(COLS, r))
    for k in ("created_at", "updated_at"):
        d[k] = d[k].isoformat() if d[k] is not None else None
    if isinstance(d["config"], str):
        d["config"] = json.loads(d["config"])
    return d


def _select() -> str:
    return "SELECT " + ", ".join(COLS) + " FROM cc_integration_connectors"


def get(c: Any, connector_id: str, *, lock: bool = False) -> Optional[dict]:
    r = c.execute(_select() + " WHERE connector_id = %s" + (" FOR UPDATE" if lock else ""), (connector_id,)).fetchone()
    return _row(r) if r else None


def list_all(c: Any, org_id: str) -> list:
    rows = c.execute(_select() + " WHERE org_id = %s ORDER BY kind, name", (org_id,)).fetchall()
    return [_row(r) for r in rows]


def _health(c: Any, row: dict, now_ms: int) -> dict:
    s = c.execute("SELECT " + ", ".join(STATE_COLS) + " FROM cc_integration_state WHERE connector_id = %s", (row["connector_id"],)).fetchone()
    st = dict(zip(STATE_COLS, s)) if s else {}
    ms = lambda t: int(t.timestamp() * 1000) if t is not None else None  # noqa: E731
    return core.op("health", {"enabled": row["enabled"], "queued": st.get("queued", 0), "dropped": st.get("dropped", 0),
                              "dead_lettered": st.get("dead_lettered", 0), "delivered": st.get("delivered", 0),
                              "last_ok_ms": ms(st.get("last_ok_at")), "last_error_ms": ms(st.get("last_error_at")),
                              "last_error_class": st.get("last_error_class", "")})


def with_health(c: Any, row: dict) -> dict:
    return {**row, "health": _health(c, row, 0)}


def _scope_cols(scope_kind: str, org_id: str, workspace_id: str, department_id: str = "") -> dict:
    if scope_kind == "org":
        return {"scope_kind": "org", "scope_id": org_id, "org_id": org_id, "workspace_id": None}
    if scope_kind == "department":  # the department rung: scope_id is the department id, no workspace
        return {"scope_kind": "department", "scope_id": department_id, "org_id": org_id, "workspace_id": None}
    return {"scope_kind": "workspace", "scope_id": workspace_id, "org_id": org_id, "workspace_id": workspace_id}


def _validate(body: dict, shared: bool, scope: str) -> dict:
    v = core.op("validate", {"kind": str(body.get("kind", "")), "config": body.get("config"), "scope": scope, "shared": shared,
                             "failure_mode": body.get("failure_mode")})
    if not v["ok"]:
        raise ConnectorError("invalid_config", 422, v["errors"])
    return v


def create(c: Any, body: dict, *, org_id: str, actor: str, shared: bool, workspace_ok: Any, department_ok: Any = None) -> dict:
    scope = str(body.get("scope", "org"))
    name = str(body.get("name", "")).strip()
    if not name or len(name) > 100:
        raise ConnectorError("invalid_config", 422, [{"field": "name", "code": "missing", "message": "give the connector a name (up to 100 characters)"}])
    ws = str(body.get("workspace_id") or "")
    if scope == "workspace" and not (ws and workspace_ok(ws)):
        raise ConnectorError("invalid_config", 422, [{"field": "workspace_id", "code": "bad_choice", "message": "choose one of the organisation's workspaces"}])
    dep = str(body.get("department_id") or "")
    if scope == "department" and not (dep and department_ok and department_ok(dep)):
        raise ConnectorError("invalid_config", 422, [{"field": "department_id", "code": "bad_choice", "message": "choose one of the organisation's departments"}])
    v = _validate(body, shared, scope)
    sc = _scope_cols(scope, org_id, ws, dep)
    n = c.execute("SELECT COUNT(*) FROM cc_integration_connectors WHERE scope_kind = %s AND scope_id = %s", (sc["scope_kind"], sc["scope_id"])).fetchone()[0]
    if n >= MAX_PER_SCOPE:
        raise ConnectorError("too_many", 409, message=f"at most {MAX_PER_SCOPE} connectors per scope")
    cid = "cn_" + uuid.uuid4().hex[:16]
    try:
        c.execute("INSERT INTO cc_integration_connectors (connector_id, kind, name, scope_kind, scope_id, org_id, workspace_id, config, failure_mode, "
                  "enabled, created_by, updated_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,FALSE,%s,%s)",
                  (cid, body["kind"], name, sc["scope_kind"], sc["scope_id"], sc["org_id"], sc["workspace_id"], json.dumps(v["config"]),
                   v["failure_mode"], actor, actor))
    except Exception as e:
        if "unique" in str(type(e).__name__).lower() or "duplicate" in str(e).lower():
            c.rollback()
            raise ConnectorError("name_taken", 409, message="a connector with that name exists in this scope") from None
        raise
    return get(c, cid)


def update(c: Any, connector_id: str, body: dict, *, actor: str, shared: bool) -> tuple:
    """(new row, changed field names). Optimistic: `rev` must match."""
    row = get(c, connector_id, lock=True)
    if row is None:
        raise ConnectorError("not_found", 404)
    if int(body.get("rev", -1)) != row["rev"]:
        raise ConnectorError("stale", 409, message="someone else changed this connector; reload")
    nb = {"kind": row["kind"], "config": body.get("config", row["config"]), "failure_mode": body.get("failure_mode", row["failure_mode"])}
    v = _validate(nb, shared, row["scope_kind"])
    name = str(body.get("name", row["name"])).strip() or row["name"]
    changed = core.op("changed_fields", {"old": {**row["config"], "name": row["name"], "failure_mode": row["failure_mode"]},
                                         "new": {**v["config"], "name": name, "failure_mode": v["failure_mode"]}})
    c.execute("UPDATE cc_integration_connectors SET name=%s, config=%s::jsonb, failure_mode=%s, rev=rev+1, updated_at=NOW(), updated_by=%s "
              "WHERE connector_id=%s", (name, json.dumps(v["config"]), v["failure_mode"], actor, connector_id))
    return get(c, connector_id), changed


def set_enabled(c: Any, connector_id: str, enabled: bool, *, actor: str) -> dict:
    row = get(c, connector_id, lock=True)
    if row is None:
        raise ConnectorError("not_found", 404)
    c.execute("UPDATE cc_integration_connectors SET enabled=%s, rev=rev+1, updated_at=NOW(), updated_by=%s WHERE connector_id=%s", (enabled, actor, connector_id))
    return get(c, connector_id)


def delete(c: Any, connector_id: str) -> None:
    c.execute("DELETE FROM cc_integration_dead_letters WHERE connector_id = %s", (connector_id,))
    c.execute("DELETE FROM cc_integration_state WHERE connector_id = %s", (connector_id,))
    c.execute("DELETE FROM cc_integration_connectors WHERE connector_id = %s", (connector_id,))


def record_result(c: Any, row: dict, *, delivered: bool, error_class: str = "", dropped: int = 0, dead_letter: Optional[dict] = None) -> None:
    """Fold one delivery or test outcome into the state counters (and store the dead letter Rust built)."""
    c.execute("INSERT INTO cc_integration_state (connector_id, scope_kind, scope_id, org_id, workspace_id) VALUES (%s,%s,%s,%s,%s) "
              "ON CONFLICT (connector_id) DO NOTHING", (row["connector_id"], row["scope_kind"], row["scope_id"], row["org_id"], row["workspace_id"]))
    if delivered:
        c.execute("UPDATE cc_integration_state SET delivered = delivered + 1, last_ok_at = NOW(), updated_at = NOW() WHERE connector_id = %s", (row["connector_id"],))
    else:
        c.execute("UPDATE cc_integration_state SET last_error_at = NOW(), last_error_class = %s, dropped = dropped + %s, updated_at = NOW() "
                  "WHERE connector_id = %s", (error_class, dropped, row["connector_id"]))
    if dead_letter:
        c.execute("INSERT INTO cc_integration_dead_letters (connector_id, scope_kind, scope_id, org_id, workspace_id, event_id, event_class, error_class, reason, attempts) "
                  "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                  (row["connector_id"], row["scope_kind"], row["scope_id"], row["org_id"], row["workspace_id"], dead_letter["event_id"],
                   dead_letter["event_class"], dead_letter["error_class"], dead_letter["reason"], dead_letter["attempts"]))
        c.execute("UPDATE cc_integration_state SET dead_lettered = dead_lettered + 1 WHERE connector_id = %s", (row["connector_id"],))


def dead_letters(c: Any, connector_id: str, limit: int = 50) -> list:
    rows = c.execute("SELECT dead_letter_id, event_id, event_class, error_class, reason, attempts, created_at FROM cc_integration_dead_letters "
                     "WHERE connector_id = %s ORDER BY created_at DESC LIMIT %s", (connector_id, max(1, min(int(limit), 200)))).fetchall()
    return [{"id": r[0], "event_id": r[1], "event_class": r[2], "error_class": r[3], "reason": r[4], "attempts": r[5], "at": r[6].isoformat()} for r in rows]


def discard_dead_letters(c: Any, connector_id: str, dead_letter_id: Optional[int] = None) -> int:
    """Delete one dead letter (by id) or all of the connector's; returns how many. The state counter is lowered to match."""
    if dead_letter_id is None:
        n = c.execute("DELETE FROM cc_integration_dead_letters WHERE connector_id = %s", (connector_id,)).rowcount
    else:
        n = c.execute("DELETE FROM cc_integration_dead_letters WHERE connector_id = %s AND dead_letter_id = %s", (connector_id, dead_letter_id)).rowcount
    if n:
        c.execute("UPDATE cc_integration_state SET dead_lettered = GREATEST(0, dead_lettered - %s) WHERE connector_id = %s", (n, connector_id))
    return n


# ── E5: delivery state (cursor, backlog, counters) ──

def list_enabled(c: Any) -> list:
    return [_row(r) for r in c.execute(_select() + " WHERE enabled ORDER BY created_at, connector_id").fetchall()]


def _ensure_state(c: Any, row: dict) -> None:
    c.execute("INSERT INTO cc_integration_state (connector_id, scope_kind, scope_id, org_id, workspace_id) VALUES (%s,%s,%s,%s,%s) "
              "ON CONFLICT (connector_id) DO NOTHING", (row["connector_id"], row["scope_kind"], row["scope_id"], row["org_id"], row["workspace_id"]))


def get_cursor(c: Any, row: dict) -> str:
    _ensure_state(c, row)
    return c.execute("SELECT cursor FROM cc_integration_state WHERE connector_id = %s", (row["connector_id"],)).fetchone()[0]


def set_cursor(c: Any, connector_id: str, cursor: str) -> None:
    c.execute("UPDATE cc_integration_state SET cursor = %s, updated_at = NOW() WHERE connector_id = %s", (cursor, connector_id))


def set_queued(c: Any, connector_id: str, queued: int) -> None:
    c.execute("UPDATE cc_integration_state SET queued = %s WHERE connector_id = %s", (max(0, int(queued)), connector_id))


def add_dropped(c: Any, row: dict, n: int) -> None:
    if n > 0:
        _ensure_state(c, row)
        c.execute("UPDATE cc_integration_state SET dropped = dropped + %s, updated_at = NOW() WHERE connector_id = %s", (int(n), row["connector_id"]))


def max_ids(c: Any, row: dict) -> tuple:
    a = c.execute("SELECT COALESCE(MAX(id), 0) FROM cc_audit_log").fetchone()[0]
    g = c.execute("SELECT COALESCE(MAX(id), 0) FROM cc_guard_events").fetchone()[0]
    return int(a), int(g)


def backlog(c: Any, sources: list, cursor: dict, cap: int) -> int:
    """Rows after the cursor across the sources: an exact count (an index range scan on the primary key), because the fail-open shed is
    the excess over capacity and must be counted truthfully. `cap` is kept for the signature."""
    n = 0
    if "audit" in sources:
        n += c.execute("SELECT COUNT(*) FROM cc_audit_log WHERE id > %s", (cursor["audit"],)).fetchone()[0]
    if "guard" in sources:
        n += c.execute("SELECT COUNT(*) FROM cc_guard_events WHERE id > %s", (cursor["guard"],)).fetchone()[0]
    return int(n)


def shed_cursor(c: Any, sources: list, cursor: dict, shed: int) -> dict:
    """Skip the oldest `shed` rows (fail-open over capacity): move each cursor to the id at that depth, proportionally."""
    out = dict(cursor)
    for src, table in (("audit", "cc_audit_log"), ("guard", "cc_guard_events")):
        if src in sources and shed > 0:
            r = c.execute(f"SELECT id FROM {table} WHERE id > %s ORDER BY id OFFSET %s LIMIT 1", (cursor[src], max(shed - 1, 0))).fetchone()
            if r:
                out[src] = int(r[0])
    return out


def fetch_rows(c: Any, sources: list, cursor: dict, limit: int) -> dict:
    rows: dict = {"audit": [], "guard": []}
    if "audit" in sources:
        rows["audit"] = [{"id": r[0], "ts_ms": r[1], "action": r[2], "resource_id": r[3], "ip": r[4], "detail": r[5], "actor": r[6]} for r in c.execute(
            "SELECT id, (EXTRACT(EPOCH FROM timestamp) * 1000)::bigint, action, resource_id, ip_address, detail, actor FROM cc_audit_log "
            "WHERE id > %s ORDER BY id LIMIT %s", (cursor["audit"], limit)).fetchall()]
    if "guard" in sources:
        rows["guard"] = [{"id": r[0], "ts_ms": r[1], "kind": r[2], "action": r[3], "usd": r[4], "run_id": r[5], "root_run_id": r[6], "request_id": r[7]} for r in c.execute(
            "SELECT id, (EXTRACT(EPOCH FROM created_at) * 1000)::bigint, kind, action, usd, run_id::text, root_run_id::text, request_id::text FROM cc_guard_events "
            "WHERE id > %s ORDER BY id LIMIT %s", (cursor["guard"], limit)).fetchall()]
    return rows


def apply_settle(c: Any, row: dict, settle: dict, *, dead_ids: list, event_class: str, attempts: int, now_ms: int) -> None:
    """Fold Rust's settle verdict into the state counters and store its dead letters (metadata only, built by Rust)."""
    _ensure_state(c, row)
    d = settle["delta"]
    if d["delivered"]:
        c.execute("UPDATE cc_integration_state SET delivered = delivered + %s, last_ok_at = NOW(), updated_at = NOW() WHERE connector_id = %s", (d["delivered"], row["connector_id"]))
    elif settle["next"] != "done":
        c.execute("UPDATE cc_integration_state SET last_error_at = NOW(), last_error_class = %s, updated_at = NOW() WHERE connector_id = %s",
                  (settle["error_class"] or "unknown", row["connector_id"]))
    if d["dead_lettered"]:
        c.execute("UPDATE cc_integration_state SET dead_lettered = dead_lettered + %s WHERE connector_id = %s", (d["dead_lettered"], row["connector_id"]))
        for eid in dead_ids[: settle["dead_letter_rows"]]:
            letter = core.op("dead_letter", {"connector_id": row["connector_id"], "event_id": eid, "event_class": event_class, "error_class": settle["error_class"] or "unknown",
                                             "reason": settle["reason"], "attempts": attempts, "at_ms": now_ms})
            c.execute("INSERT INTO cc_integration_dead_letters (connector_id, scope_kind, scope_id, org_id, workspace_id, event_id, event_class, error_class, reason, attempts) "
                      "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", (row["connector_id"], row["scope_kind"], row["scope_id"], row["org_id"], row["workspace_id"],
                                                                 letter["event_id"], letter["event_class"], letter["error_class"], letter["reason"], letter["attempts"]))
        a = core.op("audit", {"op": "dead_letter", "kind": row["kind"], "connector_id": row["connector_id"], "changed": []})
        from context_compiler import audit_chain
        audit_chain.append(c, action=a["action"], resource_id=row["connector_id"], detail=a["detail"], actor="context-compiler")


def refusing(c: Any, capacity: Optional[int] = None) -> list:
    """Connector ids whose fail-closed gate is shut: an enabled audit sink in fail-closed mode with its backlog at capacity."""
    out = []
    for r in c.execute("SELECT k.connector_id, k.failure_mode, s.queued FROM cc_integration_connectors k JOIN cc_integration_state s USING (connector_id) "
                       "WHERE k.enabled AND k.failure_mode = 'fail_closed'").fetchall():
        if core.op("gate", {"enabled": True, "failure_mode": r[1], "queued": int(r[2]), **({"capacity": capacity} if capacity else {})})["refuse"]:
            out.append(r[0])
    return out


def record_totals(c: Any, row: dict, *, exported: int, dropped: int, failing: bool) -> None:
    """Set a push exporter's absolute counts (the OTLP destinations count their own deliveries in the proxy)."""
    _ensure_state(c, row)
    c.execute("UPDATE cc_integration_state SET delivered = %s, dropped = %s, updated_at = NOW() WHERE connector_id = %s", (int(exported), int(dropped), row["connector_id"]))
    if failing:
        c.execute("UPDATE cc_integration_state SET last_error_at = NOW(), last_error_class = 'unknown' WHERE connector_id = %s", (row["connector_id"],))
    elif exported:
        c.execute("UPDATE cc_integration_state SET last_ok_at = NOW() WHERE connector_id = %s", (row["connector_id"],))


def effective_for_workspace(c: Any, workspace_id: str) -> dict:
    """The connectors that apply to a workspace, most specific first: its own, then its department's, then the
    organisation's (cc_policy::scope_ladders through scope_ladders.resolve). `{"chain": [...], "winner": first or None}`;
    rows are the stored connectors without their config."""
    from context_compiler import scope_ladders
    org, dept = scope_ladders.viewer_of(c, workspace_id)
    rows = c.execute("SELECT connector_id, kind, name, scope_kind, scope_id, enabled FROM cc_integration_connectors").fetchall()
    return scope_ladders.resolve(
        [{"connector_id": r[0], "kind": r[1], "name": r[2], "scope_kind": r[3], "scope_id": r[4], "enabled": r[5]} for r in rows],
        org_id=org, department_id=dept, workspace_id=workspace_id)
