"""Account > Capabilities (CapMesh): the registry configuration, run-now sync, status and the capability table.

Registered by dashboard/server.py; shared mode only (404 in local mode). Every route is in ROUTE_PERMISSIONS and
ROUTE_SCOPES (ACCOUNT: organization administrators). The department route is also in delegated_access.ROUTES
(`delegated.department.view`): a department administrator sees only their department's capabilities, admitted by the
Rust delegated decision on the department in the path.

Handlers are plain `def` (run in the threadpool); capmesh_sync does the work and Rust decides. The token is only ever a
reference (`env:` / `file:`); a body with a token value is refused. Writes are optimistic (`expected_version`) and
write one content-free audit row (field names, counts, codes; never the URL's credentials, the token or a capability
name)."""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from fastapi import Body
from starlette.requests import Request

from context_compiler import capmesh_sync as cm
from context_compiler.catalog_api import _bad, _principal_dict

logger = logging.getLogger("context_compiler.capmesh_api")


from context_compiler import workspace_mode  # noqa: E402


def register_routes(app: Any, get_db: Callable[[], Any], worker: Optional[cm.CapmeshWorker] = None) -> None:
    def shared() -> bool:
        return getattr(app.state, "install_mode", "local") == "shared"

    def actor() -> str:
        return str(_principal_dict().get("sub") or "unknown")

    def run(fn: Callable, write: bool):
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return None, _bad(503, "No database")
        if write and getattr(db, "read_only", False):
            return None, _bad(403, "dashboard is read-only")
        try:
            with db._pool.connection() as conn:
                out = fn(conn)
                if write:
                    conn.commit()
                else:
                    conn.rollback()
                return out, None
        except cm.CapmeshError as e:
            return None, _bad(e.status, e.code)
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("capmesh request failed: %s", type(e).__name__)
            return None, _bad(503, "capmesh_request_failed")

    def audit(request: Request, action: str, resource: str, detail: str) -> None:
        db = get_db()
        if db is None or getattr(db, "read_only", False):
            return
        try:
            from context_compiler.dashboard.security import client_ip
            ip = client_ip(request)
        except Exception:  # noqa: BLE001
            ip = ""
        try:
            db.log_audit(action=action, resource_id=resource, ip_address=ip,
                         user_agent=request.headers.get("user-agent", "")[:500], actor=actor(), detail=detail[:1000])
        except Exception as e:  # noqa: BLE001 - auditing never breaks a request
            logger.warning("capmesh audit failed: %s", type(e).__name__)

    def not_found():
        return _bad(404, "not_found")

    @app.get("/api/account/capmesh")
    def capmesh_get(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_hosted_control_plane", "not_found")
        out, err = run(lambda c: cm.view(cm.get(c)), False)
        return err or {"registry": out, "options": cm.options()}

    @app.put("/api/account/capmesh")
    def capmesh_put(request: Request, payload: Any = Body(None)):
        if not shared():
            return workspace_mode.shared_only("needs_hosted_control_plane", "not_found")
        if not isinstance(payload, dict):
            return _bad(400, "invalid_capmesh_config")
        who = actor()
        out, err = run(lambda c: cm.put(c, payload, who), True)
        if err is not None:
            return err
        view, changed = out
        audit(request, "capmesh_registry_put", view["registry_id"],
              f"fields={','.join(changed)} enabled={view['enabled']} mappings={len(view['mappings'])} "
              f"version={view['version']}")
        return {"ok": True, "registry": view, "changed": changed}

    @app.post("/api/account/capmesh/sync")
    def capmesh_sync_now(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_hosted_control_plane", "not_found")
        db = get_db()
        if db is None or getattr(db, "read_only", False):
            return _bad(403, "dashboard is read-only") if db is not None else _bad(503, "No database")
        out = cm.sync(db, manual=True, audit=False)
        if out.get("outcome") == "not_configured":
            return _bad(404, "capmesh_not_configured")
        if out.get("outcome") == "busy":
            return _bad(409, "busy")
        keys = ("outcome", "mode", "generation", "changed", "applications_bumped", "mapped", "inserted", "unknown",
                "refused", "relocated", "relocation_refused", "skipped", "error_code")
        audit(request, "capmesh_sync", cm.registry_id(cm.ORG),
              " ".join(f"{k}={out[k]}" for k in keys if out.get(k) is not None))
        return out

    @app.get("/api/account/capmesh/status")
    def capmesh_status(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_hosted_control_plane", "not_found")
        out, err = run(lambda c: cm.status(c), False)
        if err is not None:
            return err
        w = worker if worker is not None else getattr(app.state, "capmesh_worker", None)
        return {"registry": out, "worker": {"running": bool(w is not None and w._thread is not None
                                                                and w._thread.is_alive())}}

    def table(department: Optional[str]):
        def read(c):
            rows = cm.capabilities(c, department=department)
            return {"capabilities": rows, "status": cm.status(c), "options": cm.options()}
        return run(read, False)

    @app.get("/api/account/capmesh/capabilities")
    def capmesh_capabilities(request: Request, department: str = ""):
        """The capability table. `department=a,b` narrows it to the capabilities of those departments (`__none__` is the ones
        with no department); each row carries its `scope` and `scope_options` lists the departments the viewer may filter by (Rust:
        view_scopes.row_scopes)."""
        if not shared():
            return workspace_mode.shared_only("needs_hosted_control_plane", "not_found")
        from context_compiler import scoped_rows
        viewer = scoped_rows.viewer_scope(request, get_db, "capabilities")
        flt = scoped_rows.filter_of("", department)
        out, err = table(None)
        if err is not None:
            return err

        def scope(c):
            rows = out["capabilities"]
            sc = scoped_rows.row_scopes(c, [{"id": r["asset_id"], "workspaces": [],
                                             "departments": [r["department_id"]] if r.get("department_id") else []}
                                            for r in rows], viewer, flt)
            return {**out, "capabilities": scoped_rows.narrow(rows, sc, "asset_id"),
                    "scope_options": {"departments": sc["options"]["departments"]},
                    "filtered": sc["matches"] is not None}
        scoped, err = run(scope, False)
        return err or scoped

    @app.get("/api/account/capmesh/capabilities/{asset_id}/used-by")
    def capmesh_used_by(asset_id: str, request: Request):
        if not shared() or not asset_id.startswith("cm_") or len(asset_id) > 48:
            return not_found()
        out, err = run(lambda c: cm.used_in(c, asset_id), False)
        return err or {"asset_id": asset_id, "applications": out}

    @app.get("/api/account/departments/{department_id}/capmesh/capabilities")
    def capmesh_department_capabilities(department_id: str, request: Request):
        """An org administrator, or (delegated) that department's administrator: only the department's namespaces."""
        if not shared():
            return workspace_mode.shared_only("needs_hosted_control_plane", "not_found")
        delegated = getattr(request.state, "cc_delegated", None)
        if delegated is not None and department_id not in (delegated.get("departments") or []) \
                and not delegated.get("org_wide"):
            return _bad(403, "department_scope")
        out, err = table(department_id)
        return err or {**out, "department_id": department_id}
