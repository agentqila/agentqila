"""Project routes of C3 v3 scopes part 1 (spec 2026-10-20 section 6): `/api/w/{workspace_id}/projects...`.
Registered by dashboard/server.py with one call (register_routes); every route is in ROUTE_PERMISSIONS and
ROUTE_SCOPES (the ScopeGuard has already checked workspace membership, or workspace admin for a write, before a
handler runs). Who may enter a project is cc-catalog's `prj_enter` / `projects_of` (Rust) on the caller's own
principal; this module reads and writes rows through project_store and writes one audit row per write (actor, action,
project id, target ids; never a secret). Projects exist only in shared mode. A project that is unknown, belongs to
another workspace, is someone else's personal project or one the caller may not enter answers one 404
`project_not_found`. Personal projects are not editable here (400 `personal_project`). Errors are fixed messages."""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import catalog
from context_compiler import project_store as pstore
from context_compiler import workspace_api, workspace_mode
from context_compiler import workspace_store as ws_store
from context_compiler.catalog_api import _bad, _json_body, _principal_dict
from context_compiler.workspace_api import Audit, CATALOG_ID, PRINCIPAL, _Conflict, _cap

PROJECT_ID = re.compile(r"^prj_[0-9a-f]{16}$")
MAX_NAME_LEN = 128  # cc-catalog's MAX_NAME_LEN and the cc_projects.name column


def _principal_exists(conn: Any, principal: str) -> bool:
    return conn.execute("SELECT 1 FROM cc_principals WHERE principal_id = %s", (principal,)).fetchone() is not None


def _check_members(conn: Any, members: list) -> None:
    for m in members:
        if not _principal_exists(conn, m):
            raise ws_store.WorkspaceWriteError("unknown_principal")


def _team_project(conn: Any, workspace: str, project: str) -> bool:
    """True for a team project of this workspace; False when it is missing or another workspace's (404); raises the
    400 `personal_project` for a personal one."""
    row = conn.execute("SELECT workspace_id, kind FROM cc_projects WHERE project_id = %s", (project,)).fetchone()
    if row is None or row[0] != workspace:
        return False
    if row[1] != "team":
        raise ws_store.WorkspaceWriteError("personal_project")
    return True


def _store_call(fn: Callable[[], Any]) -> Any:
    """project_store's ValueError codes as the API's errors."""
    try:
        return fn()
    except ws_store.WorkspaceWriteError:
        raise
    except ValueError as e:
        if str(e) == "name_taken":
            raise _Conflict("name_taken") from None
        if str(e) in ("catalog_not_bound", "project_not_found"):
            raise ws_store.WorkspaceWriteError(str(e)) from None
        raise


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Audit] = None) -> None:
    h = workspace_api.register_routes(app, get_db, audit, helpers_only=True)

    def refuse(workspace_id: str):
        """The common first answers: an invalid workspace id, or local mode (projects exist only in shared mode)."""
        if h.bad_ws(workspace_id):
            return h.bad_ws(workspace_id)
        if not workspace_mode.workspace_features(app):
            return _bad(404, "projects_need_shared_mode")
        return None

    def not_found():
        return _bad(404, "project_not_found")

    @app.get("/api/w/{workspace_id}/projects")
    def list_projects(workspace_id: str):
        if refuse(workspace_id):
            return refuse(workspace_id)
        me = str(_principal_dict().get("sub") or "")
        have, err = h.read(lambda c: c.execute("SELECT 1 FROM cc_projects WHERE workspace_id = %s AND owner_id = %s",
                                               (workspace_id, me)).fetchone() is not None)
        if err:
            return err
        if not have:  # created on first use; a read-only dashboard or an unmirrored user simply has none yet
            h.write(lambda c, actor: pstore.personal_project(c, workspace_id, me))

        def rows(conn):
            snap, who2 = h.who(conn)
            return [p for p in catalog.projects_of(snap, who2) if p.get("workspace") == workspace_id]

        out, err = h.read(rows)
        return err or {"projects": _cap([{"id": p.get("id"), "name": p.get("name"), "kind": p.get("kind"),
                                          "workspace": p.get("workspace")} for p in out])}

    @app.post("/api/w/{workspace_id}/projects", status_code=201)
    async def create_project(workspace_id: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        body, err = await _json_body(request)
        if err:
            return err
        name, members, catalogs = body.get("name"), body.get("members", []), body.get("catalogs", [])
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_NAME_LEN:
            return _bad(400, "invalid name")
        if (not isinstance(members, list) or not all(isinstance(m, str) and PRINCIPAL.match(m) for m in members)
                or not isinstance(catalogs, list) or not all(isinstance(c, str) and CATALOG_ID.match(c)
                                                             for c in catalogs)):
            return _bad(400, "invalid members or catalogs")
        name, members, catalogs = name.strip(), list(dict.fromkeys(members)), list(dict.fromkeys(catalogs))

        def create(conn, actor):
            _check_members(conn, members)
            return _store_call(lambda: pstore.create_project(conn, workspace_id, name, members, catalogs, actor))

        pid, replicas, err = await run_in_threadpool(h.write, create)
        if err is not None:
            return err
        await h.record(request, "project_created", pid, f"workspace={workspace_id} name={name[:100]}", replicas)
        return _created(pid)

    @app.get("/api/w/{workspace_id}/projects/{project_id}")
    def get_project(workspace_id: str, project_id: str):
        if refuse(workspace_id):
            return refuse(workspace_id)
        if not PROJECT_ID.match(project_id):
            return not_found()

        def one(conn):
            row = conn.execute("SELECT workspace_id FROM cc_projects WHERE project_id = %s", (project_id,)).fetchone()
            if row is None or row[0] != workspace_id:
                return None
            snap, who2 = h.who(conn)
            if not catalog.prj_enter(snap, who2, project_id, within=workspace_id).get("allowed"):
                return None
            return pstore.project_summary(conn, project_id)

        out, err = h.read(one)
        return err or (out if out is not None else not_found())

    def edit(action: str, make: Callable[[Any, str], Any], detail: str):
        """The shared body of the four member / catalog writes: the project must be a team project of this workspace."""
        async def run(request: Request, workspace_id: str, project_id: str):
            if refuse(workspace_id):
                return refuse(workspace_id)
            if not PROJECT_ID.match(project_id):
                return not_found()

            def fn(conn, actor):
                if not _team_project(conn, workspace_id, project_id):
                    return None
                _store_call(lambda: make(conn, actor))
                return True

            return await h.do_write(request, fn, action, project_id, detail, missing="project_not_found")
        return run

    @app.put("/api/w/{workspace_id}/projects/{project_id}/members/{principal_id}")
    async def set_member(workspace_id: str, project_id: str, principal_id: str, request: Request):
        if not PRINCIPAL.match(principal_id):
            return _bad(400, "invalid principal")

        def make(conn, actor):
            _check_members(conn, [principal_id])
            pstore.set_member(conn, project_id, principal_id, actor)

        return await edit("project_member_set", make, f"principal={principal_id}")(request, workspace_id, project_id)

    @app.delete("/api/w/{workspace_id}/projects/{project_id}/members/{principal_id}")
    async def remove_member(workspace_id: str, project_id: str, principal_id: str, request: Request):
        if not PRINCIPAL.match(principal_id):
            return _bad(400, "invalid principal")
        return await edit("project_member_removed", lambda conn, actor: pstore.remove_member(conn, project_id,
                                                                                            principal_id),
                          f"principal={principal_id}")(request, workspace_id, project_id)

    @app.put("/api/w/{workspace_id}/projects/{project_id}/catalogs/{catalog_id}")
    async def bind_catalog(workspace_id: str, project_id: str, catalog_id: str, request: Request):
        if not CATALOG_ID.match(catalog_id):
            return _bad(400, "invalid catalog")
        return await edit("project_catalog_bound", lambda conn, actor: pstore.set_binding(conn, project_id,
                                                                                         catalog_id, actor),
                          f"catalog={catalog_id}")(request, workspace_id, project_id)

    @app.delete("/api/w/{workspace_id}/projects/{project_id}/catalogs/{catalog_id}")
    async def unbind_catalog(workspace_id: str, project_id: str, catalog_id: str, request: Request):
        if not CATALOG_ID.match(catalog_id):
            return _bad(400, "invalid catalog")
        return await edit("project_catalog_unbound", lambda conn, actor: pstore.remove_binding(conn, project_id,
                                                                                               catalog_id),
                          f"catalog={catalog_id}")(request, workspace_id, project_id)


def _created(pid: str):
    from starlette.responses import JSONResponse
    return JSONResponse(status_code=201, content={"id": pid})
