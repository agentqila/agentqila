"""Auditor views (enterprise model E1b follow-up): thin read-only routes for configuration history, would-deny records
and evaluation evidence summaries.

Who may read is decided elsewhere: org admins through the `audit` permission (access.py), delegated auditors through
the Rust delegated decision on `delegated.audit.read` (delegated_access.ROUTES, scope.ScopeGuard), which leaves
`request.state.cc_delegated` with `org_wide` / `departments`. This module only turns that into a filter: an org-wide
reader sees every workspace of the organization, a department auditor only its departments' workspaces (and, for
audit rows, the department, workspace and application ids, as /api/audit). Content-free: ids, actions, verdicts,
counts and times; no audit `detail`, address, user agent, tool argument or dataset text. Plain def (thread pool),
single-flight cached per scope, bounded queries on existing indexes (cc_audit_log timestamp, the use-minutes primary
key's leading `minute`, cc_eval_runs by workspace)."""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from starlette.requests import Request
from starlette.responses import JSONResponse

logger = logging.getLogger("context_compiler.auditor_api")

CACHE_TTL_S = 30.0
MAX_LIMIT = 500
MAX_DAYS = 90
#: cc_audit_log actions that record a configuration change (patterns, SQL LIKE).
CONFIG_ACTIONS = ("%\\_change", "%settings%", "%config%", "%policy%", "privacy\\_mode\\_%", "%\\_update",
                  "telemetry\\_schema%", "%use\\_list%", "%budget%")


def _bad(status: int, code: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": code})


def _table(conn: Any, name: str) -> bool:
    return conn.execute("SELECT to_regclass(%s) IS NOT NULL", (name,)).fetchone()[0]


def reader_scope(conn: Any, request: Any) -> dict:
    """{'org_wide': bool, 'workspaces': [...] | None (all), 'resources': [...] | None (all)} for the caller."""
    from context_compiler import delegated_access
    delegated = getattr(request.state, "cc_delegated", None)
    if delegated is not None and not delegated.get("org_wide"):
        deps = list(delegated.get("departments") or [])
        ws = [r[0] for r in conn.execute(
            "SELECT workspace_id FROM cc_workspace_departments WHERE department_id = ANY(%s)", (deps,)).fetchall()] if deps else []
        return {"org_wide": False, "workspaces": sorted(ws), "resources": delegated_access.audit_resources(conn, deps),
                "orgs": [delegated_access.ORG]}
    if delegated is not None:
        return {"org_wide": True, "workspaces": None, "resources": None, "orgs": [delegated_access.ORG]}
    from context_compiler import rls
    from context_compiler.dashboard.scope import current_scope
    s = current_scope() or {}
    orgs = rls.audit_org_filter(current_scope())
    if s.get("mode") == "local" or s.get("org_wide") or s.get("all"):
        return {"org_wide": True, "workspaces": None, "resources": None, "orgs": orgs}
    ws = [s["workspace"]] if s.get("workspace") else []
    return {"org_wide": False, "workspaces": ws, "resources": ws, "orgs": orgs}


def config_history(conn: Any, scope: dict, limit: int) -> list:
    where, params = ["action LIKE ANY(%s)"], [list(CONFIG_ACTIONS)]
    if scope.get("orgs") is not None:
        where.append("org_id = ANY(%s)")
        params.append(list(scope["orgs"]))
    if scope["resources"] is not None:
        where.append("resource_id = ANY(%s)")
        params.append(scope["resources"])
    rows = conn.execute(f"SELECT id, timestamp, action, resource_id, actor FROM cc_audit_log WHERE {' AND '.join(where)} "
                        "ORDER BY timestamp DESC LIMIT %s", (*params, limit)).fetchall()
    return [{"id": r[0], "at": r[1].isoformat(), "action": r[2], "resource_id": r[3] or "", "actor": r[4] or "unknown"}
            for r in rows]


def would_deny(conn: Any, scope: dict, days: int) -> list:
    if not _table(conn, "cc_application_use_minutes"):
        return []
    where, params = ["minute >= now() - make_interval(days => %s)", "verdict = 'would_deny'"], [days]
    if scope["workspaces"] is not None:
        where.append("workspace_id = ANY(%s)")
        params.append(scope["workspaces"])
    rows = conn.execute(
        f"SELECT workspace_id, application_id, tool, reason, SUM(count), MAX(minute) FROM cc_application_use_minutes "
        f"WHERE {' AND '.join(where)} GROUP BY 1, 2, 3, 4 ORDER BY 5 DESC LIMIT %s", (*params, MAX_LIMIT)).fetchall()
    return [{"workspace_id": r[0], "application_id": r[1], "tool": r[2], "reason": r[3], "count": int(r[4] or 0),
             "last_seen": r[5].isoformat() if r[5] else None} for r in rows]


def evaluation_evidence(conn: Any, scope: dict, days: int) -> Optional[list]:
    if not _table(conn, "cc_eval_runs"):
        return None
    where, params = ["created_at >= now() - make_interval(days => %s)"], [days]
    if scope["workspaces"] is not None:
        where.append("workspace_id = ANY(%s)")
        params.append(scope["workspaces"])
    rows = conn.execute(
        f"SELECT workspace_id, status, COUNT(*), MAX(finished_at) FROM cc_eval_runs WHERE {' AND '.join(where)} "
        "GROUP BY 1, 2 ORDER BY 1, 2 LIMIT %s", (*params, MAX_LIMIT)).fetchall()
    return [{"workspace_id": r[0], "status": r[1], "runs": int(r[2]), "last_finished": r[3].isoformat() if r[3] else None}
            for r in rows]


def register_routes(app: Any, get_db: Callable[[], Any], cached: Callable) -> Any:
    def answer(request: Request, name: str, fn: Callable[[Any, dict], Any]):
        db = get_db()
        if db is None:
            return _bad(503, "audit_unavailable")
        try:
            with db._pool.connection() as conn:
                scope = reader_scope(conn, request)
                conn.rollback()
            key = "auditor:" + name + ":" + repr((scope["org_wide"], scope.get("orgs"), scope["resources"], scope["workspaces"]))

            def compute():
                with db._pool.connection() as conn:
                    out = fn(conn, scope)
                    conn.rollback()
                return out
            value, _stale = cached(key, CACHE_TTL_S, compute)
            return value
        except Exception as e:  # noqa: BLE001
            logger.warning("auditor view %s failed: %s", name, type(e).__name__)
            return _bad(503, "audit_unavailable")

    @app.get("/api/audit/config-history")
    def audit_config_history(request: Request, limit: int = 100):
        n = max(1, min(int(limit), MAX_LIMIT))
        return answer(request, f"config:{n}", lambda c, s: {"rows": config_history(c, s, n)})

    @app.get("/api/audit/would-deny")
    def audit_would_deny(request: Request, days: int = 7):
        d = max(1, min(int(days), MAX_DAYS))
        return answer(request, f"wd:{d}", lambda c, s: {"days": d, "rows": would_deny(c, s, d)})

    @app.get("/api/audit/evaluation-evidence")
    def audit_evaluation_evidence(request: Request, days: int = 30):
        d = max(1, min(int(days), MAX_DAYS))

        def fn(c, s):
            rows = evaluation_evidence(c, s, d)
            return {"days": d, "available": rows is not None, "rows": rows or []}
        return answer(request, f"ev:{d}", fn)
    return app
