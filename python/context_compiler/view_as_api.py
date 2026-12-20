"""`/api/me/view-as`: an org admin looks at the dashboard as a lower role would (view as; see view_as.py).

    GET    /api/me/view-as     the session named by `X-CC-View-As`: `{ok, active, label, target, expires_at}`
    POST   /api/me/view-as     start: body `{kind: org|department|workspace_admin|member, department, workspace}`;
                               answers `{ok, session, label, target, expires_at, ttl_seconds}`
    DELETE /api/me/view-as     end the session named by `X-CC-View-As` (idempotent)

Shared mode only (a local install has one level: 409 `local_install`), org admins only (403 `org_admin_only`). The role's
facts come from the Rust core (`view_scopes::view_as`); a role above the admin's own is 403 `role_above_own`, an unknown
department or workspace 404 `unknown_target`. Every start and every end is written to the audit log (`view_as_start`,
`view_as_stop`; `view_as_expire` when a request first meets a session whose 30 minutes are up); a start whose audit row cannot be written
does not happen (503). While a session is active the ScopeGuard refuses every write (403 `view_as_read_only`) and resolves
leveled reads as the role.
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import view_as
from context_compiler import view_scopes_api

logger = logging.getLogger("context_compiler.view_as_api")

ROUTES = (("GET", "/api/me/view-as"), ("POST", "/api/me/view-as"), ("DELETE", "/api/me/view-as"))

_DENIED_STATUS = {"role_above_own": 403, "unknown_target": 404, "local_install": 409, "bad_input": 400}


def _bad(status: int, code: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": code}, headers={"Cache-Control": "no-store"})


def register_routes(app: Any, get_db: Callable[[], Any]) -> None:
    def _ctx(request: Request):
        guard = getattr(request.state, "cc_scope_guard", None)
        principal = getattr(request.state, "user", None)
        if guard is None or getattr(guard, "_mode", "local") != "shared":
            return None, None, _bad(409, "local_install")
        if not principal:
            return None, None, _bad(401, "unauthorized")
        return guard, principal, None

    def _audit(request: Request, action: str, actor: str, session: str, detail: str) -> None:
        db = get_db()
        ip = request.client.host if request.client else ""
        db.log_audit(action, session, ip, request.headers.get("user-agent", ""), actor=actor, detail=detail)

    @app.get("/api/me/view-as")
    async def get_view_as(request: Request):
        guard, principal, err = _ctx(request)
        if err is not None:
            return err
        sid = request.headers.get(view_as.HEADER, "")
        actor = str(principal.get("sub") or "")

        def go():
            db = get_db()
            with db._pool.connection() as conn:
                return view_as.active(conn, sid, actor)
        try:
            s = await run_in_threadpool(go)
        except Exception as e:  # noqa: BLE001
            logger.warning("view-as read failed: %s", type(e).__name__)
            return _bad(503, "view_as_unavailable")
        if s is None:
            return JSONResponse({"ok": True, "active": False}, headers={"Cache-Control": "no-store"})
        return JSONResponse({"ok": True, "active": True, **s}, headers={"Cache-Control": "no-store"})

    @app.post("/api/me/view-as")
    async def start_view_as(request: Request):
        guard, principal, err = _ctx(request)
        if err is not None:
            return err
        from context_compiler.dashboard import permissions
        actor = str(principal.get("sub") or "")
        if not permissions.org_admin(str(principal.get("role") or "")):
            return _bad(403, "org_admin_only")
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _bad(400, "bad_input")

        def go():
            target = view_as.clean_target(body)
            facts = view_scopes_api._facts(guard, principal, get_db)  # the admin's REAL facts: never a preview of a preview
            res = view_as.substitute(facts, target)
            db = get_db()
            with db._pool.connection() as conn:
                out = view_as.start(conn, actor, res["target"], res["label"])
            try:
                _audit(request, "view_as_start", actor, out["session"],
                       view_as.audit_detail("start", res["target"], res["label"], out["session"]))
            except Exception:
                with db._pool.connection() as conn:  # no audit row, no preview
                    view_as.stop(conn, out["session"], actor)
                raise
            return out
        try:
            out = await run_in_threadpool(go)
        except view_as.ViewAsDenied as e:
            return _bad(_DENIED_STATUS.get(e.code, 403), e.code)
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("view-as start failed: %s", type(e).__name__)
            return _bad(503, "view_as_unavailable")
        return JSONResponse({"ok": True, **out}, headers={"Cache-Control": "no-store"})

    @app.delete("/api/me/view-as")
    async def stop_view_as(request: Request):
        guard, principal, err = _ctx(request)
        if err is not None:
            return err
        sid = request.headers.get(view_as.HEADER, "")
        actor = str(principal.get("sub") or "")

        def go():
            db = get_db()
            with db._pool.connection() as conn:
                ended = view_as.stop(conn, sid, actor)
            if ended is not None:
                _audit(request, "view_as_stop", actor, sid,
                       view_as.audit_detail("stop", ended["target"], ended["label"], sid))
            return ended
        try:
            ended = await run_in_threadpool(go)
        except Exception as e:  # noqa: BLE001
            logger.warning("view-as stop failed: %s", type(e).__name__)
            return _bad(503, "view_as_unavailable")
        return JSONResponse({"ok": True, "ended": ended is not None}, headers={"Cache-Control": "no-store"})
