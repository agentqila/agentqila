"""Traffic attribution routes (local-mode plan L4). Workspace authorization is ScopeGuard's (scope.ROUTE_SCOPES);
the validity of a mapping is Rust's (`local_attribution.validate_mapping`)."""
from starlette.requests import Request

from context_compiler import client_profiles, local_attribution as la, workspace_api, workspace_mode
from context_compiler import workspace_store as ws_store
from context_compiler.catalog_api import _bad


def _clients() -> list:
    c = client_profiles.effective().get("clients", {})
    return sorted(c if isinstance(c, dict) else [p.get("id") for p in c if isinstance(p, dict)])


def register_routes(app, get_db, audit=None):
    h = workspace_api.register_routes(app, get_db, audit, helpers_only=True)

    def refuse(workspace_id):
        if h.bad_ws(workspace_id):
            return h.bad_ws(workspace_id)
        if workspace_mode.install_mode(app) == "shared":
            # The mapping table and the enforcement setting are install-wide configuration of a local install (see
            # local_attribution: the proxy side is never built in shared mode, where a request names its workspace by
            # its token); a tenant connection has no privilege on them, so say so instead of failing the read (503).
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=404, content={
                "error": "not found", "code": "attribution_is_for_local_installs",
                "reason": "Traffic attribution maps client profiles to workspaces on a single-user install; a shared "
                          "install attributes a request by its workspace token."})
        if not workspace_mode.workspace_features(app):
            return workspace_mode.shared_only("workspaces_switched_off", "attribution_needs_workspaces")
        return None

    def _read(c):
        from context_compiler import instance_settings
        la.ensure_schema(c)
        stored = {n: v for n, v in c.execute("SELECT name, value FROM cc_instance_settings WHERE name = %s",
                                             (la.ENFORCEMENT_SETTING,)).fetchall()} \
            if _has_settings(c) else {}
        return {"enforcement": la.enforcement(stored), "mappings": la.list_mappings(c),
                "workspaces": [{"id": i, "name": n} for i, n in c.execute(
                    "SELECT workspace_id, name FROM cc_workspaces WHERE status = 'active' ORDER BY 1").fetchall()],
                "client_profiles": _clients(),
                "local": workspace_mode.install_mode(app) == "local"}

    def _has_settings(c):
        return c.execute("SELECT to_regclass('cc_instance_settings') IS NOT NULL").fetchone()[0]

    @app.get("/api/w/{workspace_id}/attribution")
    def attribution(workspace_id: str):
        if refuse(workspace_id):
            return refuse(workspace_id)
        out, err = h.read(_read)
        return err or out

    @app.put("/api/w/{workspace_id}/attribution/profiles/{client_profile}")
    async def map_profile(workspace_id: str, client_profile: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)

        def fn(c, actor):
            la.ensure_schema(c)
            try:
                return la.set_mapping(c, client_profile, workspace_id, _clients(), actor)
            except ValueError as e:
                raise ws_store.WorkspaceWriteError(str(e))
        return await h.do_write(request, fn, "client_profile_workspace_set", workspace_id, client_profile,
                                answer=lambda out: out)

    @app.delete("/api/w/{workspace_id}/attribution/profiles/{client_profile}")
    async def unmap_profile(workspace_id: str, client_profile: str, request: Request):
        if refuse(workspace_id):
            return refuse(workspace_id)
        def fn(c, actor):
            la.ensure_schema(c)
            return la.clear_mapping(c, client_profile, workspace_id)
        return await h.do_write(request, fn, "client_profile_workspace_clear", workspace_id, client_profile,
                                missing="mapping_not_found")
