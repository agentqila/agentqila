"""`GET /api/account/org-tree`: the organization tree for the signed-in person (plan 2026-11-23-organization-tree).

ONE route, ONE Rust model (`cc-policy` `org_tree`, `_core.org_tree_json`): the tree page, a children page (`parent`,
`after`, `limit`), a search (`q`), a selection (`select`) and a tab (`tab`) are the same call. This module only gathers
FACTS (one query per fact group over the whole fleet, never one per node) and returns what Rust decides: which nodes the
person may see, counts and status dots, the tabs, and for every setting its value, where it comes from and whether the
person may change it. There is no visibility or inheritance logic here.

Scope class `global` (the answer is about the caller alone and Rust filters it to what they may see), permission `read`.
Writes are NOT new: each tab's edit control calls the existing endpoint of that setting.

    {ok, denied, nodes[], pages{}, path[], selected, tabs[], tab?, viewer, notes[]}
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import catalog, view_level
from context_compiler.dashboard import scope

logger = logging.getLogger("context_compiler.org_tree_api")

ROUTES = (("GET", "/api/account/org-tree"), ("PUT", "/api/account/org-name"))
_NAME_ERRORS = {"empty": "Give the organization a name.", "too_long": "The name may have at most 80 characters.",
                "control_chars": "The name may not contain control characters."}
TABS = ("overview", "members", "monitor", "cost", "budget", "features", "connectors", "compliance")  # "budget" is the old key of "cost"
_ID_MAX = 96


def _core_call(inp: dict) -> dict:
    from context_compiler import _core
    try:
        out = json.loads(_core.org_tree_json(json.dumps(inp)))
    except Exception:  # noqa: BLE001 - an old core or a bad answer is a denial
        return {"ok": False, "error": "engine_unavailable"}
    return out if isinstance(out, dict) else {"ok": False, "error": "engine_unavailable"}


def _count_map(conn: Any, sql: str, params: tuple = ()) -> dict:
    return {str(k): int(v) for k, v in conn.execute(sql, params).fetchall()}


def node_data(conn: Any) -> dict:
    """The per-workspace figures the tree shows (people, open incidents, budgets with this month's spend, catalogs, the
    compliance summary): ONE statement per fact group, whatever the number of nodes. Tables a database predates are
    skipped (their figure is simply absent)."""
    import psycopg
    data: dict = {"people": {}, "issues": {}, "critical": {}, "catalogs": {}, "budget": {}, "compliance": {"enabled": 0, "gaps": 0}}

    def safe(key: str, fn: Callable[[], Any]) -> None:
        try:
            data[key] = fn()
        except psycopg.errors.UndefinedTable:
            conn.rollback()

    safe("people", lambda: _count_map(conn, "SELECT workspace_id, COUNT(*) FROM cc_workspace_members GROUP BY 1"))
    try:
        rows = conn.execute("""SELECT workspace_id, COUNT(*), COUNT(*) FILTER (WHERE severity = 'critical')
                               FROM cc_incidents WHERE status <> 'resolved' GROUP BY 1""").fetchall()
        data["issues"] = {str(w): int(n) for w, n, _c in rows}
        data["critical"] = {str(w): int(c) for w, _n, c in rows if c}
    except psycopg.errors.UndefinedTable:
        conn.rollback()
    # per-workspace figures for the row numbers and the Setup tab: runs in the last 24 hours, clients routed to the workspace,
    # applications and team projects
    safe("runs24", lambda: _count_map(conn, "SELECT workspace_id, COUNT(*) FROM cc_run_workspaces WHERE attributed_at > NOW() - INTERVAL '24 hours' GROUP BY 1"))
    safe("clients", lambda: _count_map(conn, "SELECT workspace_id, COUNT(*) FROM cc_client_profile_workspaces GROUP BY 1"))
    safe("applications", lambda: _count_map(conn, "SELECT workspace_id, COUNT(*) FROM cc_applications GROUP BY 1"))
    safe("projects", lambda: _count_map(conn, "SELECT workspace_id, COUNT(*) FROM cc_projects WHERE status = 'active' AND kind = 'team' GROUP BY 1"))
    safe("catalogs", lambda: _count_map(conn, "SELECT workspace_id, COUNT(*) FROM cc_workspace_bindings GROUP BY 1"))
    # agents are discovered, not registered: the registry plus every agent a run was seen with; a workspace that is empty or gone is "_unassigned"
    safe("agents", lambda: _count_map(conn, """SELECT COALESCE(w.workspace_id, '_unassigned'), COUNT(*) FROM
                                (SELECT workspace_id, name FROM cc_agents UNION SELECT workspace_id, agent_name FROM cc_run_agents) a
                                LEFT JOIN cc_workspaces w ON w.workspace_id = a.workspace_id GROUP BY 1"""))
    safe("workflows", lambda: _count_map(conn, """SELECT COALESCE(w.workspace_id, '_unassigned'), COUNT(*) FROM cc_workflows f
                                LEFT JOIN cc_workspaces w ON w.workspace_id = f.workspace_id GROUP BY 1"""))
    try:
        from context_compiler import cost_store
        now = datetime.now(timezone.utc)
        spend = cost_store.workspace_spend(conn, now.replace(day=1, hour=0, minute=0, second=0, microsecond=0))
        budget: dict = {}
        dept_budget: dict = {}
        # workspace and department budgets in ONE statement (the tree's statement count does not grow with a new fact group)
        for kind, wid, limit, warn, enforce in conn.execute("""SELECT 'w', workspace_id, limit_usd, warn_pct, enforce FROM cc_workspace_budgets
                                                         UNION ALL SELECT 'd', department_id, limit_usd, warn_pct, enforce FROM cc_department_budgets""").fetchall():
            if kind == 'd':
                dept_budget[str(wid)] = {'limit_usd': float(limit), 'warn_pct': int(warn), 'enforce': enforce}
                continue
            budget[str(wid)] = {"limit_usd": float(limit), "warn_pct": int(warn), "enforce": enforce,
                                "spent_usd": float((spend.get(wid) or {}).get("cost_usd", 0.0))}
        for wid, sp in spend.items():  # spend without a budget still shows
            if wid and wid not in budget:
                budget[str(wid)] = {"limit_usd": 0.0, "spent_usd": float(sp.get("cost_usd", 0.0))}
        data["budget"] = budget
        data["department_budget"] = dept_budget
    except psycopg.errors.UndefinedTable:
        conn.rollback()
    try:
        rows = conn.execute("""SELECT f.framework_id, COALESCE((SELECT s.readiness_pct FROM cc_compliance_scans s
                                  WHERE s.framework_id = f.framework_id AND s.scope_kind = f.scope_kind AND s.scope_id = f.scope_id
                                  ORDER BY s.scanned_at DESC LIMIT 1), -1)
                               FROM cc_compliance_frameworks f WHERE f.scope_kind IN ('system', 'org') AND f.enabled""").fetchall()
        data["compliance"] = {"enabled": len(rows), "gaps": sum(1 for _f, pct in rows if 0 <= int(pct) < 100)}
    except psycopg.errors.UndefinedTable:
        conn.rollback()
    return data


def agent_approvals(app: Any, principal: dict, name: str) -> Optional[int]:
    """Open approval requests named for this agent, from the approvals backend the Approvals page uses (one call for the one selected
    leaf, filtered by the backend to what the person may see); None while no backend is connected, so the page says where to look."""
    try:
        from context_compiler import approvals_backend as ab, registry_authz as ra
        backend = getattr(app.state, "approvals_backend", None)
        if backend is None or not getattr(backend, "connected", False) or not name:
            return None
        extras = app.state.registry_facts.actor_extras(str(principal.get("sub") or "")) if hasattr(app.state, "registry_facts") else {}
        rows = backend.list_requests({"view": "all", "q": name}, ra.actor_for(principal, extras))
        return sum(1 for r in rows if r.get("name") == name and r.get("status") in ab.OPEN_STATUSES)
    except Exception as e:  # noqa: BLE001 - an unreadable backend is "unknown", never a failed page
        logger.warning("agent approvals unavailable: %s", type(e).__name__)
        return None


def base_facts(guard: Any, principal: dict, get_db: Callable[[], Any], preview: Any = None) -> dict:
    """The viewer's facts (the same ones the view levels use; as the previewed role during View as)."""
    from context_compiler import view_scopes_api
    facts = view_scopes_api._facts(guard, principal, get_db, preview)
    facts["read_only"] = preview is not None
    return facts


def gather(get_db: Callable[[], Any], facts: dict, req: dict, principal: dict, shared: bool, users: Any = None) -> dict:
    """`facts` plus the node data and, for a `tab` request, that tab's facts. Blocking; one connection."""
    from context_compiler import org_tree_tabs
    from context_compiler.dashboard import permissions
    role = str(principal.get("role") or "")
    facts["org"] = {"id": catalog.ORG_DEFAULT, "name": "Organization"}
    facts["permissions"] = {k: permissions.allowed(role, "config") for k in ("budget", "features", "connectors", "compliance")}
    facts["permissions"]["members"] = True  # the existing member and delegation endpoints decide per layer
    db = get_db()
    if db is None:
        facts["data"] = {}
        return facts
    with db._pool.connection() as conn:
        try:
            try:
                facts["org"] = org_row(conn)
            except Exception:  # noqa: BLE001 - a database from before the hierarchy: the default name
                conn.rollback()
            facts["data"] = node_data(conn)
            org_tree_tabs.add_facts(conn, facts, req, principal, shared, users)
        finally:
            conn.rollback()
    return facts


def org_row(conn: Any) -> dict:
    row = conn.execute("SELECT org_id, name FROM cc_organizations WHERE org_id = %s", (catalog.ORG_DEFAULT,)).fetchone()
    return {"id": row[0], "name": row[1]} if row else {"id": catalog.ORG_DEFAULT, "name": "Organization"}


def _clean(v: Any) -> str:
    return str(v or "").strip()[:_ID_MAX]


def register_routes(app: Any, get_db: Callable[[], Any], audit_strict: Optional[Callable] = None) -> None:
    @app.get("/api/account/org-tree")
    async def org_tree(request: Request, parent: str = "", after: str = "", limit: int = 50, q: str = "", select: str = "", tab: str = ""):
        guard = getattr(request.state, "cc_scope_guard", None)
        principal = getattr(request.state, "user", None)
        if guard is None:
            return JSONResponse(status_code=404, content={"error": "not found"})
        if not principal:
            return JSONResponse(status_code=401, content={"error": "Unauthorized. Sign in at /api/auth/login."})
        tab = _clean(tab)
        if tab and tab not in TABS:
            return JSONResponse(status_code=422, content={"error": "unknown_tab"})
        req = {"parent": _clean(parent), "after": _clean(after)[:12], "limit": max(1, min(int(limit or 50), 50)),
               "q": str(q or "").strip()[:64], "select": _clean(select), "tab": tab}
        try:
            facts = await run_in_threadpool(base_facts, guard, principal, get_db, getattr(request.state, "cc_view_as", None))
            users = list(request.app.state.users.list_users()) if tab == "members" and hasattr(request.app.state, "users") else None
            facts = await run_in_threadpool(gather, get_db, facts, req, principal, getattr(guard, "_mode", "local") == "shared", users)
            if req["select"].startswith("agent:") and facts.get("leaf"):
                facts["leaf"]["pending_approvals"] = await run_in_threadpool(agent_approvals, request.app, principal, facts["leaf"].get("name") or "")
            out = await run_in_threadpool(_core_call, {"facts": facts, "request": req})
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("org-tree failed: %s", type(e).__name__)
            return JSONResponse(status_code=503, content={"error": "organization tree unavailable"})
        if not out.get("ok"):
            return JSONResponse(status_code=503, content={"error": "organization tree unavailable"})
        denied = out.get("denied")
        if denied:
            return JSONResponse(status_code=404 if denied == "unknown_node" else 403, content=out, headers={"Cache-Control": "no-store"})
        return JSONResponse(out, headers={"Cache-Control": "no-store"})

    @app.put("/api/account/org-name")
    async def put_org_name(request: Request):
        """Rename the organization (org admins; shared installs). The rule is Rust (`org_name_check_json`); the change is audited first."""
        guard = getattr(request.state, "cc_scope_guard", None)
        principal = getattr(request.state, "user", None)
        if guard is None or getattr(guard, "_mode", "local") != "shared":
            return JSONResponse(status_code=404, content={"error": "not found"})
        from context_compiler.dashboard import permissions
        if not principal or not permissions.org_admin(str(principal.get("role") or "")):
            return JSONResponse(status_code=403, content={"error": "account_only"})
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict) or set(body) != {"name"} or not isinstance(body.get("name"), str):
            return JSONResponse(status_code=422, content={"error": 'send {"name": "..."}'})
        from context_compiler import _core
        check = json.loads(_core.org_name_check_json(body["name"]))
        if not check.get("ok"):
            return JSONResponse(status_code=422, content={"error": _NAME_ERRORS.get(check.get("error"), "Invalid name."), "code": check.get("error")})
        name = check["name"]
        db = get_db()
        if db is None:
            return JSONResponse(status_code=503, content={"error": "organization name unavailable"})
        actor = str(principal.get("sub") or "unknown")

        def before() -> str:
            with db._pool.connection() as conn:
                row = conn.execute("SELECT name FROM cc_organizations WHERE org_id = %s", (catalog.ORG_DEFAULT,)).fetchone()
                conn.rollback()
            return row[0] if row else ""

        old = await run_in_threadpool(before)
        if audit_strict is not None:
            try:
                await audit_strict(actor, "org.rename", catalog.ORG_DEFAULT, request, detail=json.dumps({"from": old, "to": name}))
            except Exception:  # noqa: BLE001
                return JSONResponse(status_code=503, content={"error": "the change could not be audit-logged, so it was not applied"})

        def write() -> None:
            with db._pool.connection() as conn:
                conn.execute("UPDATE cc_organizations SET name = %s WHERE org_id = %s", (name, catalog.ORG_DEFAULT))
                conn.commit()

        try:
            await run_in_threadpool(write)
        except Exception as e:  # noqa: BLE001
            logger.warning("org rename failed: %s", type(e).__name__)
            return JSONResponse(status_code=503, content={"error": "the name could not be stored"})
        return JSONResponse({"ok": True, "name": name})
