"""`GET /api/me/view`: the signed-in person's role view (role-based views, phase P2; the UI's one source for navigation,
landing, profile and what the person's role may do). Shared mode only: a local install answers 404 and keeps its own
navigation. Permission `read` (like `/api/profile`), scope class `global`: it answers about the caller alone.

Answer (every field comes from the Rust core, `cc-catalog` `view_resolve`; nothing is decided here):

    {ok, role_views, sub, workspace, epoch, org_role, roles, capabilities, actions, data_depth, aggregate_only,
     restricted, pages, profile, nav, landing, preview}

With the flag `CC_ROLE_VIEWS` off it is the preset-derived view (today's navigation): `role_views` false, `restricted`
false, `preview` null. With it on, a person narrowed by a custom role gets that role's view, and a holder of
`roles.manage` who sends `X-CC-Preview-Role: <role id | preset id>[;node]` gets the PREVIEWED role's view
(`preview: {role, name, honoured: true}`); a header from anyone else is ignored (`honoured: false`). The response carries
`X-CC-Epoch` (flag on): a change means "your access changed", refetch.
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import role_view
from context_compiler.dashboard import scope

logger = logging.getLogger("context_compiler.role_view_api")

ROUTES = (("GET", "/api/me/view"),)


def register_routes(app: Any, get_db: Callable[[], Any]) -> None:
    @app.get("/api/me/view")
    async def me_view(request: Request):
        guard = getattr(request.state, "cc_scope_guard", None)
        principal = getattr(request.state, "user", None)
        if guard is None or getattr(guard, "_mode", "local") != "shared":  # profiles and preview are shared-mode only
            return JSONResponse(status_code=404, content={"error": "not found"})
        if not principal:
            return JSONResponse(status_code=401, content={"error": "Unauthorized. Sign in at /api/auth/login."})
        view = getattr(request.state, "cc_role_view", None)
        try:
            if view is None:
                workspace = scope.request_workspace(request.headers)
                raw = request.headers.get(role_view.PREVIEW_HEADER) if role_view.enabled() else None
                view = await run_in_threadpool(guard.view_for, principal, workspace, raw, always=True)
        except role_view.PreviewRefused as e:
            return JSONResponse(status_code=e.status, content={"error": e.code})
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("me/view failed: %s", type(e).__name__)
            return JSONResponse(status_code=503, content={"error": "role view unavailable"})
        return JSONResponse({"ok": True, "mode": "shared", **view}, headers={"Cache-Control": "no-store"})
