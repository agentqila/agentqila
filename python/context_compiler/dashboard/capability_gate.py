"""Optional-feature switches for the dashboard API (docs/capabilities.md, "How to turn a feature off").

One table maps a route to the capability ids that gate it; one pure-ASGI middleware refuses a request to a route whose
capability is excluded with the standard refusal (`capabilities.refused`: code `capability_excluded`, naming the
capability and the deciding level). Zero config matches nothing and changes nothing. The middleware sits inside the
access checks (a caller who may not read a route still gets the access answer) and gates only the routes below: safety
controls are not capabilities and no route of theirs is in the table."""
from __future__ import annotations

import re
from typing import Any

from starlette.responses import JSONResponse

#: (route pattern, capability ids; the first excluded one refuses).
GATED_ROUTES: tuple = tuple((re.compile(p), ids) for p, ids in (
    (r"^/api/incidents(/|$)", ("ui:incidents",)),
    (r"^/api/expectations(/|$)", ("ui:incidents",)),
    (r"^/api/anomaly(/|$)", ("feature:anomaly-detector",)),
    (r"^/api/connect(/|$)", ("ui:connect",)),
    (r"^/api/sources(/|$)", ("feature:data-sources", "ui:sources")),
    (r"^/api/eta(/|$)", ("feature:run-eta",)),
    (r"^/api/runs/[^/]+/eta$", ("feature:run-eta",)),
    (r"^/api/tool-decisions(/|$)", ("ui:tool-decisions",)),
    (r"^/api/scope/tool-decisions(/|$)", ("ui:tool-decisions",)),
    (r"^/api/approvals(/|$)", ("ui:approvals",)),
    (r"^/api/attachments(/|$)", ("ui:attachments",)),
    (r"^/api/scope/attachments(/|$)", ("ui:attachments",)),
    (r"^/api/debug/setup(/|$)", ("ui:debug-setup",)),
    (r"^/api/path-split$", ("feature:path-label",)),
    (r"^/api/compression/scope$", ("ui:compression-reach",)),
    (r"^/api/compression/shadow$", ("feature:compression-shadow",)),
    (r"^/api/quality-monitor(/|$)", ("feature:quality-monitor",)),
))


def gate_for(path: str) -> Any:
    """The refusal (a `capabilities.refused` exception object) for a dashboard API path, or None."""
    from context_compiler import capabilities
    for rx, ids in GATED_ROUTES:
        if rx.match(path):
            for cid in ids:
                r = capabilities.check(cid)
                if r is not None:
                    return capabilities.refused(r)
            return None
    return None


def _caller_workspace(scope: Any = None) -> str:
    """The workspace the scope guard resolved for this request. A route the guard does not classify has none: the request's
    X-CC-Workspace header names it (not membership-checked there, which is fine: such a route carries no workspace data);
    '' when neither."""
    try:
        from context_compiler.dashboard import scope as _scope
        cur = _scope.current_scope() or {}
        if cur.get("workspace"):
            return str(cur["workspace"])
        if scope is not None:
            hdrs = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            raw = hdrs.get(_scope.WORKSPACE_HEADER, "")
            return _scope.workspace_id(raw) if raw else ""
        return ""
    except Exception:
        return ""


def scope_refusal(path: str, db: Any, shared: bool, workspace: str = "") -> Any:
    """The `feature_disabled_for_scope` refusal body for `path` when an admin narrowed its feature for this caller's
    install, org or workspace (Rust: feature_control.scope_gate), else None. Reads fail open (feature_scope)."""
    from context_compiler import feature_scope
    if not feature_scope.owned(path):
        return None
    off = feature_scope.narrowings(db, workspace, shared)
    if not off:
        return None
    r = feature_scope.gate(path, off)
    return r if r.get("refuse") else None


class CapabilityGate:
    """Refuses a request to a route whose capability is excluded, or whose feature an admin narrowed for the caller's
    workspace/org/install (HTTP only). `get_db` and `shared` feed the scope check; without them only capabilities apply."""

    def __init__(self, app: Any, get_db: Any = None, shared: Any = None) -> None:
        self.app = app
        self._get_db = get_db
        self._shared = shared

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope.get("path", "").startswith("/api/"):
            r = gate_for(scope["path"])
            if r is not None:
                body = dict(r.body)
                body.update({"excluded": True, "capability": r.capability, "level": r.level})
                await JSONResponse(status_code=r.status, content=body)(scope, receive, send)
                return
            if self._get_db is not None:
                from starlette.concurrency import run_in_threadpool
                path, ws = scope["path"], _caller_workspace(scope)
                try:
                    from context_compiler import feature_scope
                    if feature_scope.owned(path):
                        sh = bool(self._shared()) if self._shared else False
                        ref = await run_in_threadpool(scope_refusal, path, self._get_db(), sh, ws)
                    else:
                        ref = None
                except Exception:
                    ref = None  # fail open: the feature stays as the install says
                if ref is not None:
                    body = {"error": ref["code"], "code": ref["code"], "feature": ref["feature_id"], "name": ref["name"],
                            "level": ref["level"], "reason": ref["reason"], "why": ref["why"], "see": ref["see"]}
                    await JSONResponse(status_code=ref["status"], content=body)(scope, receive, send)
                    return
        await self.app(scope, receive, send)
