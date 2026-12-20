"""Admin feature switches, the storage half (plan 2026-11-22 ecosystem-and-feature-control, track E3).

Every decision is Rust (`cc-policy::feature_control`, through `features.plan / controls / approval`): the dependency
cascade, what blocks a switch, the writes it makes, which switches are risky, who may approve. This module only keeps rows
in `cc_feature_state` (metrics/schema.sql; the scope-ladder RLS shape) and moves them:

- a NARROWING (`state` 'active', later 'lifted') is a feature switched off at one level: `system` (the install), `org`
  or `workspace`. The highest level that switched a feature off wins (`narrowings`).
- a REQUEST (`pending`, `applied`, `rejected`, `cancelled`) is one admin's ask with the plan the core made, who asked and
  who decided. A risky switch on a shared install waits as `pending` for a second administrator.

Callers (feature_control_api) write the audit row FIRST and refuse the change when it cannot be written."""
from __future__ import annotations

import json
import secrets
from typing import Any, Iterable, Optional

LEVEL_OF_KIND = {"system": "install", "org": "org", "department": "department", "workspace": "workspace"}
_RANK = {"install": 0, "org": 1, "department": 2, "workspace": 3}
COLUMNS = ("request_id", "feature_id", "scope_kind", "scope_id", "org_id", "workspace_id", "desired", "state", "kill", "risky",
           "plan", "source_request", "approval_code", "requested_by", "requested_at", "decided_by", "decided_at", "decision_note")


def new_id() -> str:
    return "fs_" + secrets.token_hex(12)


def _row(r: Iterable[Any]) -> dict:
    d = dict(zip(COLUMNS, r))
    for k in ("requested_at", "decided_at"):
        d[k] = d[k].isoformat() if d[k] is not None else None
    if isinstance(d["plan"], str):
        d["plan"] = json.loads(d["plan"])
    return d


OVERRIDE_PREFIX = "override:"  # an organization's delegation is a `cc_feature_state` row of feature id `override:<feature>` (scope org)


def resolve_full(rows: Iterable[tuple], override_at: Optional[dict] = None) -> dict:
    """`{"scope_off": {feature id: highest level that switched it off}, "ignored": [...]}` from `(feature_id, scope_kind, state)` rows
    (a fourth item, the scope id, is optional). Rust decides precedence and which rows count: active ones only, install over org over
    department over workspace, and a department or workspace row only where `override_at` (the organization's delegation) allows it."""
    from context_compiler import _core
    req = {"rows": [{"feature_id": r[0], "scope_kind": r[1], "state": r[2], **({"scope_id": r[3]} if len(r) > 3 else {})} for r in rows
                    if not str(r[0]).startswith(OVERRIDE_PREFIX)],
           "override_at": dict(override_at or {})}
    return json.loads(_core.feature_narrowing_resolve_json(json.dumps(req)))


def resolve(rows: Iterable[tuple], override_at: Optional[dict] = None) -> dict:
    """feature id -> the HIGHEST level that switched it off (see `resolve_full`)."""
    return resolve_full(rows, override_at)["scope_off"]


def override_map(conn: Any, org_id: str) -> dict:
    """feature id -> how far down the organization lets it be overridden (`department` or `workspace`; absent = not allowed)."""
    rows = conn.execute(
        """SELECT substr(feature_id, %s), plan->>'override_at' FROM cc_feature_state
           WHERE state = 'active' AND scope_kind = 'org' AND scope_id = %s AND feature_id LIKE %s""",
        (len(OVERRIDE_PREFIX) + 1, org_id, OVERRIDE_PREFIX + "%")).fetchall()
    return {f: v for f, v in rows if v in ("department", "workspace")}


def overrides_view(conn: Any, org_id: str, override_at: dict) -> dict:
    """What the org view shows: `{"features": {id: {"active": [...], "stale": [...]}}, "stale_total": n}` (Rust sorts them) for the
    department and workspace overrides of `org_id`, each row with its scope id, name, who set it and when."""
    from context_compiler import _core
    rows = conn.execute(
        """SELECT s.feature_id, s.scope_kind, s.scope_id, s.state, s.decided_by, s.decided_at,
                  COALESCE(d.name, w.name, s.scope_id)
           FROM cc_feature_state s
           LEFT JOIN cc_departments d ON s.scope_kind = 'department' AND d.department_id = s.scope_id
           LEFT JOIN cc_workspaces w ON s.scope_kind = 'workspace' AND w.workspace_id = s.scope_id
           WHERE s.state = 'active' AND s.org_id = %s AND s.scope_kind IN ('org', 'department', 'workspace')
             AND s.feature_id NOT LIKE %s""", (org_id, OVERRIDE_PREFIX + "%")).fetchall()
    items = [{"feature_id": f, "scope_kind": k, "scope_id": i, "state": st, "by": by, "at": at.isoformat() if at else None, "name": nm}
             for f, k, i, st, by, at, nm in rows]
    return json.loads(_core.feature_overrides_json(json.dumps({"rows": items, "override_at": override_at})))


def override_plan(feature_id: str, to: str, shared: bool, override_at: dict) -> dict:
    """Rust `feature_override_plan`: {ok, blocks, noop, risky, needs_approval, writes}."""
    from context_compiler import _core
    return json.loads(_core.feature_override_plan_json(json.dumps(
        {"id": feature_id, "override_at": to, "state": {"shared": bool(shared), "override_at": dict(override_at)}})))


def narrowings(conn: Any, org_id: str = "", workspace_id: str = "", department_id: str = "") -> dict:
    """feature id -> the HIGHEST level (`install`, `org`, `department`, `workspace`) that switched it off, for the install and,
    when given, one org, one department and one workspace. This is the `scope_off` input of the Rust feature_state / feature_plan."""
    rows = conn.execute(
        """SELECT feature_id, scope_kind, state, scope_id FROM cc_feature_state
           WHERE state = 'active' AND (scope_kind = 'system' OR (scope_kind = 'org' AND scope_id = %s)
                                       OR (scope_kind = 'department' AND scope_id = COALESCE(NULLIF(%s, ''),
                                            (SELECT department_id FROM cc_workspace_departments WHERE workspace_id = %s)))
                                       OR (scope_kind = 'workspace' AND scope_id = %s))""", (org_id, department_id, workspace_id, workspace_id)).fetchall()
    return resolve(rows, override_map(conn, org_id))


def narrowings_for_workspace(conn: Any, workspace_id: str, default_org: str) -> dict:
    """The narrowings that apply to a caller working in `workspace_id`: the install's, that workspace's, and its org's (the
    default org when the workspace is unknown)."""
    org = conn.execute("SELECT COALESCE((SELECT org_id FROM cc_workspaces WHERE workspace_id = %s), %s)", (workspace_id, default_org)).fetchone()[0]
    rows = conn.execute(
        """SELECT feature_id, scope_kind, state, scope_id FROM cc_feature_state
           WHERE state = 'active' AND (scope_kind = 'system'
              OR (scope_kind = 'workspace' AND scope_id = %s)
              OR (scope_kind = 'department' AND scope_id = (SELECT department_id FROM cc_workspace_departments WHERE workspace_id = %s))
              OR (scope_kind = 'org' AND scope_id = %s))""",
        (workspace_id, workspace_id, org)).fetchall()
    return resolve(rows, override_map(conn, org))


def system_narrowings(conn: Any) -> dict:
    return narrowings(conn)


def create_request(conn: Any, plan: dict, *, scope_kind: str, scope_id: str, org_id: str, workspace_id: Optional[str], actor: str,
                   state: str, approval_code: str = "", note: str = "") -> dict:
    """Records one request (the plan as the core made it). `state` is `pending` or `applied`."""
    rid = new_id()
    conn.execute(
        """INSERT INTO cc_feature_state (request_id, feature_id, scope_kind, scope_id, org_id, workspace_id, desired, state, kill, risky,
                                         plan, approval_code, requested_by, decided_by, decided_at, decision_note)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,CASE WHEN %s = 'applied' THEN NOW() END,%s)""",
        (rid, plan["id"], scope_kind, scope_id, org_id, workspace_id, plan["desired"], state, bool(plan.get("kill")),
         bool(plan.get("risky")), json.dumps(plan), approval_code, actor, actor if state == "applied" else "", state, note))
    return get_request(conn, rid) or {}


def get_request(conn: Any, request_id: str) -> Optional[dict]:
    r = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM cc_feature_state WHERE request_id = %s AND state IN "
                     "('pending','applied','rejected','cancelled')", (request_id,)).fetchone()
    return _row(r) if r else None


def list_requests(conn: Any, states: Iterable[str] = ("pending", "applied", "rejected", "cancelled"), limit: int = 50) -> list:
    rows = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM cc_feature_state WHERE state = ANY(%s) "
                        "ORDER BY requested_at DESC LIMIT %s", (list(states), max(1, min(int(limit), 200)))).fetchall()
    return [_row(r) for r in rows]


def pending_for(conn: Any, feature_id: str, scope_kind: str, scope_id: str) -> Optional[dict]:
    r = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM cc_feature_state WHERE state = 'pending' AND feature_id = %s "
                     "AND scope_kind = %s AND scope_id = %s", (feature_id, scope_kind, scope_id)).fetchone()
    return _row(r) if r else None


def decide(conn: Any, request_id: str, state: str, actor: str, note: str = "", approval_code: str = "") -> Optional[dict]:
    """pending -> applied | rejected | cancelled. None when the request is not pending any more (decided by someone else)."""
    r = conn.execute(
        """UPDATE cc_feature_state SET state = %s, decided_by = %s, decided_at = NOW(), decision_note = %s,
                  approval_code = CASE WHEN %s <> '' THEN %s ELSE approval_code END
           WHERE request_id = %s AND state = 'pending' RETURNING request_id""",
        (state, actor, note[:500], approval_code, approval_code, request_id)).fetchone()
    return get_request(conn, r[0]) if r else None


def apply_scope_writes(conn: Any, writes: Iterable[dict], *, scope_id: str, org_id: str, workspace_id: Optional[str],
                       actor: str, source_request: str) -> int:
    """Performs the plan's `scope` writes: a narrowing is recorded (`active`), a lifted one is marked `lifted`. Setting writes
    are not here: they go through the instance settings registry (env locks and Live/Restart labels still apply)."""
    n = 0
    for w in writes:
        if w.get("kind") == "override":
            n += set_override(conn, w["feature_id"], w["override_at"], scope_id=scope_id, actor=actor, source_request=source_request)
            continue
        if w.get("kind") != "scope":
            continue
        kind, fid = w["scope_kind"], w["feature_id"]
        if w["enabled"]:
            n += conn.execute("UPDATE cc_feature_state SET state = 'lifted', decided_by = %s, decided_at = NOW() "
                              "WHERE state = 'active' AND feature_id = %s AND scope_kind = %s AND scope_id = %s",
                              (actor, fid, kind, scope_id)).rowcount
        else:
            r = conn.execute(
                """INSERT INTO cc_feature_state (request_id, feature_id, scope_kind, scope_id, org_id, workspace_id, desired, state,
                                                 source_request, requested_by, decided_by, decided_at)
                   VALUES (%s,%s,%s,%s,%s,%s,'off','active',%s,%s,%s,NOW()) ON CONFLICT DO NOTHING""",
                (new_id(), fid, kind, scope_id, org_id, workspace_id, source_request, actor, actor))
            n += r.rowcount
    return n


def set_override(conn: Any, feature_id: str, override_at: str, *, scope_id: str, actor: str, source_request: str) -> int:
    """Stores the organization's delegation for one feature (`none` removes it): the old row is lifted, a new `active` row holds the
    value in its plan. Rows already written below the organization are not touched (widening again restores them)."""
    fid = OVERRIDE_PREFIX + feature_id
    n = conn.execute("UPDATE cc_feature_state SET state = 'lifted', decided_by = %s, decided_at = NOW() "
                     "WHERE state = 'active' AND feature_id = %s AND scope_kind = 'org' AND scope_id = %s", (actor, fid, scope_id)).rowcount
    if override_at in ("department", "workspace"):
        n += conn.execute(
            """INSERT INTO cc_feature_state (request_id, feature_id, scope_kind, scope_id, org_id, workspace_id, desired, state, plan,
                                             source_request, requested_by, decided_by, decided_at)
               VALUES (%s,%s,'org',%s,%s,NULL,'on','active',%s::jsonb,%s,%s,%s,NOW())""",
            (new_id(), fid, scope_id, scope_id, json.dumps({"override_at": override_at}), source_request, actor, actor)).rowcount
    return n


def clear_stale(conn: Any, items: Iterable[dict], *, org_id: str, actor: str) -> int:
    """Lifts the override rows Rust reported as stale (`overrides_view`): the admin's explicit clear."""
    n = 0
    for it in items:
        n += conn.execute("UPDATE cc_feature_state SET state = 'lifted', decided_by = %s, decided_at = NOW() "
                          "WHERE state = 'active' AND feature_id = %s AND scope_kind = %s AND scope_id = %s AND org_id = %s",
                          (actor, it["feature_id"], it["scope_kind"], it["scope_id"], org_id)).rowcount
    return n
