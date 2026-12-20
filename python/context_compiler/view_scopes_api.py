"""`GET /api/me/view-scopes?page=<key>`: the levels the signed-in person may look at a page from (view levels, S1).

Everything comes from the Rust core (`cc-policy` `view_scopes`): the page row (kind, levels, roll-up, attribution), the
person's levels, the departments and workspaces they may pick, and the default level. This route only gathers the
person's facts (view_level.gather_facts) and passes them in. Permission `read`, scope class `global`: it answers about the
caller alone and reveals only what the caller may already choose.

    {ok, page, kind, rolls_up, row_attribution, served, levels, default_level, collapsed,
     departments: [{id, name, workspaces}], workspaces: [{id, name, department_id}], selected}

A local install answers a collapsed single level (no switcher). An unknown page is 404.
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import view_level
from context_compiler.dashboard import scope

logger = logging.getLogger("context_compiler.view_scopes_api")

ROUTES = (("GET", "/api/me/view-scopes"), ("GET", "/api/account/levels"))

_LOCAL_FACTS_WORKSPACE = {"id": scope.WS_DEFAULT, "name": "Default", "department_id": "", "member": True}


def preview_facts(facts: dict, preview: Any) -> dict:
    """`facts` as the previewed role would hold them (view as, `X-CC-View-As`; the Rust substitution), or `facts` when no
    preview is active. Raises view_as.ViewAsDenied when the role is no longer reachable from the real facts."""
    if not preview:
        return facts
    from context_compiler import view_as
    return view_as.substitute(facts, preview["target"])["facts"]


def _facts(guard: Any, principal: dict, get_db: Callable[[], Any], preview: Any = None, attribution: bool = False) -> dict:
    """The resolver's facts for `principal` (as the previewed role when `preview` is a view-as session); raises when
    they cannot be read."""
    from context_compiler import catalog
    from context_compiler.dashboard import permissions
    if getattr(guard, "_mode", "local") != "shared":
        local = {"local": True, "org_admin": permissions.org_admin(str(principal.get("role") or "")), "departments": [],
                 "workspaces": [_LOCAL_FACTS_WORKSPACE]}
        # A local install can hold several workspaces (one per client after a split): list the active ones so the
        # Organization tree shows them; the single Default stays when there is no database or no workspace rows.
        ldb = get_db()
        if ldb is not None:
            try:
                with ldb._pool.connection() as conn:
                    rows = conn.execute(
                        """SELECT w.workspace_id, w.name, COALESCE(m.department_id, '') FROM cc_workspaces w
                           LEFT JOIN cc_workspace_departments m ON m.workspace_id = w.workspace_id
                           WHERE w.status = 'active' ORDER BY w.name""").fetchall()
                    # the departments the workspaces are tagged to, with names: without them a tagged workspace sits under an
                    # unnamed department while the placeholder "General" stays empty
                    depts = conn.execute("SELECT department_id, name FROM cc_departments WHERE org_id = %s AND status = 'active'",
                                         (catalog.ORG_DEFAULT,)).fetchall()
                    conn.rollback()
                if rows:
                    local["workspaces"] = [{"id": r[0], "name": r[1], "department_id": r[2], "member": True} for r in rows]
                    local["departments"] = [{"id": d, "name": n, "metrics": True,
                                             "workspaces": [r[0] for r in rows if r[2] == d]} for d, n in depts]
            except Exception:  # an older database without the hierarchy tables keeps the single Default
                pass
        return local
    db = get_db()
    if db is None:
        raise RuntimeError("no database")
    with db._pool.connection() as conn:
        snap = guard._snap_cache.get(conn)
        _who, who2 = scope.principal_of(conn, principal)
        outside = scope.other_org_workspaces(conn, who2)
        facts = view_level.gather_facts(conn, snap, principal, who2, outside, attribution=attribution)
        conn.rollback()
    return preview_facts(facts, preview)


def _principal_levels(conn: Any, users: Any, visible: Any = None, flt: Any = None) -> dict:
    """`{"users": {id: {level, label, detail, workspaces, departments, workspace_chips, department_chips}}, "groups": {...},
    "options": {workspaces, departments}, "matches"?}` for Admin > Users and Groups: the Level, Workspace and Department
    columns and the filters. The facts (the account's dashboard role, department-admin delegations, workspace memberships
    direct or through a group, each workspace's department) are gathered here; which level a person's grants sit at, which
    workspaces and departments they hold, the first-two-plus-N chips and the filter predicate are Rust's answer
    (`view_scopes.principal_levels`). `visible` is `{"workspaces": [{id, name, department_id}], "departments": [{id, name}]}`
    (what the viewer may see, from the view-scope resolver; None: everything), `flt` is `{"workspaces": [id],
    "departments": [id]}` (None or empty: no filter)."""
    import json
    from context_compiler import _core, catalog
    from context_compiler.dashboard import permissions
    people = conn.execute("SELECT principal_id, kind FROM cc_principals WHERE status = 'active' AND kind IN ('user', 'group')").fetchall()
    dept_names = dict(conn.execute("SELECT department_id, name FROM cc_departments WHERE org_id = %s AND status = 'active'",
                                   (catalog.ORG_DEFAULT,)).fetchall())
    ws_names = dict(conn.execute("SELECT workspace_id, name FROM cc_workspaces WHERE org_id = %s AND status = 'active'",
                                 (catalog.ORG_DEFAULT,)).fetchall())
    ws_dept = dict(conn.execute("SELECT workspace_id, department_id FROM cc_workspace_departments").fetchall())
    admin_of: dict = {}
    for pid, dep in conn.execute("SELECT principal_id, scope_id FROM cc_delegations WHERE role = 'department_admin' "
                                 "AND scope_kind = 'department' AND revoked_at IS NULL").fetchall():
        if dep in dept_names:
            admin_of.setdefault(pid, []).append({"id": dep, "name": dept_names[dep]})
    member_of: dict = {}
    for pid, ws in conn.execute("SELECT m.principal_id, m.workspace_id FROM cc_workspace_members m "
                                "UNION SELECT g.member_id, m.workspace_id FROM cc_workspace_members m "
                                "JOIN cc_group_members g ON g.group_id = m.principal_id").fetchall():
        if ws in ws_names:
            member_of.setdefault(pid, []).append({"id": ws, "name": ws_names[ws], "department_id": ws_dept.get(ws) or ""})
    rows = []
    for pid, kind in people:
        acct = users.get_user(pid) if (users is not None and kind == "user") else None
        rows.append({"id": pid, "kind": kind, "org_admin": bool(acct is not None and permissions.org_admin(str(acct.role))),
                     "departments": admin_of.get(pid, []), "workspaces": member_of.get(pid, [])})
    if visible is None:  # no resolver: every active workspace and department
        visible = {"workspaces": [{"id": w, "name": n, "department_id": ws_dept.get(w) or ""} for w, n in ws_names.items()],
                   "departments": [{"id": d, "name": n} for d, n in dept_names.items()]}
    request = {"principals": rows, "department_names": dept_names,
               "visible": {"workspaces": [w["id"] for w in visible["workspaces"]],
                           "departments": [d["id"] for d in visible["departments"]]}}
    if flt:
        request["filter"] = {"workspaces": list(flt.get("workspaces") or []), "departments": list(flt.get("departments") or [])}
    out = json.loads(_core.view_scopes_principal_levels_json(json.dumps(request)))
    levels = out.get("levels") or {}
    result = {"users": {r["id"]: levels[r["id"]] for r in rows if r["kind"] == "user"},
              "groups": {r["id"]: levels[r["id"]] for r in rows if r["kind"] == "group"},
              "options": {"workspaces": sorted(({"id": w["id"], "name": w["name"], "department_id": w.get("department_id") or ""}
                                                for w in visible["workspaces"]), key=lambda w: w["name"].lower()),
                          "departments": sorted(({"id": d["id"], "name": d["name"]} for d in visible["departments"]),
                                                key=lambda d: d["name"].lower())}}
    if "matches" in out:
        result["matches"] = out["matches"]
    return result


def _viewer_options(request: Any, get_db: Callable[[], Any]) -> Any:
    """The workspaces and departments the signed-in viewer may see on the Users page, from the Rust view-scope resolver
    (a department admin: their own department's workspaces). None when the facts cannot be read (the caller then shows
    everything the admin console lists, never less than the route's own permission allows)."""
    guard = getattr(request.state, "cc_scope_guard", None)
    principal = getattr(request.state, "user", None)
    if guard is None or not principal:
        return None
    try:
        facts = _facts(guard, principal, get_db, getattr(request.state, "cc_view_as", None))
        out = view_level.resolve("users", facts, workspace=scope.request_workspace(request.headers))
    except Exception as e:  # noqa: BLE001
        logger.warning("account/levels options failed: %s", type(e).__name__)
        return None
    if not out.get("ok"):
        return None
    return {"workspaces": out.get("workspaces") or [], "departments": out.get("departments") or []}


def register_routes(app: Any, get_db: Callable[[], Any]) -> None:
    @app.get("/api/account/levels")
    async def account_levels(request: Request, workspace: str = "", department: str = ""):
        """The Level column of Admin > Users and Groups: the level each person's grants sit at (organization, department,
        workspace or personal), from the Rust matrix helper, with each person's workspaces and departments, the options the
        viewer may filter by, and (with `workspace=a,b` / `department=c`) the people who match. Admin console read
        (permission `users`, class account)."""
        db = get_db()
        if db is None:
            return JSONResponse(status_code=503, content={"error": "levels unavailable"})

        ids = lambda raw: [x for x in (p.strip()[:64] for p in str(raw or "")[:2000].split(",")) if x][:50]  # noqa: E731
        flt = {"workspaces": ids(workspace), "departments": ids(department)}
        visible = await run_in_threadpool(_viewer_options, request, get_db)

        def build() -> dict:
            with db._pool.connection() as conn:
                out = _principal_levels(conn, getattr(app.state, "users", None), visible, flt if (flt["workspaces"] or flt["departments"]) else None)
                conn.rollback()
            return out
        try:
            return JSONResponse(await run_in_threadpool(build), headers={"Cache-Control": "no-store"})
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("account/levels failed: %s", type(e).__name__)
            return JSONResponse(status_code=503, content={"error": "levels unavailable"})


    @app.get("/api/me/view-scopes")
    async def me_view_scopes(request: Request, page: str = "overview"):
        guard = getattr(request.state, "cc_scope_guard", None)
        principal = getattr(request.state, "user", None)
        if guard is None:
            return JSONResponse(status_code=404, content={"error": "not found"})
        if not principal:
            return JSONResponse(status_code=401, content={"error": "Unauthorized. Sign in at /api/auth/login."})
        try:
            facts = await run_in_threadpool(_facts, guard, principal, get_db, getattr(request.state, "cc_view_as", None), True)
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("me/view-scopes failed: %s", type(e).__name__)
            return JSONResponse(status_code=503, content={"error": "view levels unavailable"})
        out = view_level.resolve(str(page or "")[:48], facts, workspace=scope.request_workspace(request.headers))
        if out.get("denied") == "unknown_page":
            return JSONResponse(status_code=404, content={"error": "unknown_page"})
        if not out.get("ok"):
            return JSONResponse(status_code=503, content={"error": "view levels unavailable"})
        out["leveled_routes"] = sorted({path for (_m, path) in view_level.LEVELED_ROUTES})  # the routes that honour X-CC-Level
        return JSONResponse(out, headers={"Cache-Control": "no-store"})
