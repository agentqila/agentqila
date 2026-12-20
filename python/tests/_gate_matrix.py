"""The scope + access gate of the dashboard, driven over every declared route with stub handlers.

The real middleware stack (HostAllowlist is left out: it only checks the Host header) is put in front of one stub
route per entry of `access.ROUTE_PERMISSIONS`; each stub answers with the scope the guard resolved. So the outcome of
a request is exactly what the gate decided (status, refusal code, or the resolved scope), with no handler logic in it.

Used by test_local_ws_gate_characterization.py (the shared-mode / local-off equivalence proof) and by the local
workspace tests."""
from __future__ import annotations

import inspect
import json
import re
from types import SimpleNamespace
from typing import Any, Optional

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from context_compiler.dashboard import access, scope
from context_compiler.dashboard.auth import Role, create_token

API_KEY, PUSH = "k" * 40, "p" * 40
#: dashboard accounts of the matrix; `wsadmin` is a viewer account that is the workspace admin of ws_default
ACCOUNTS = {"admin": Role.ADMIN, "operator": Role.OPERATOR, "viewer": Role.VIEWER, "custodian": Role.CUSTODIAN,
            "wsadmin": Role.VIEWER}
CREDENTIALS = ("admin", "operator", "viewer", "custodian", "wsadmin", "pusher", "anonymous")
RUN_ID = "00000000-0000-4000-8000-000000000001"
FILL = {"workspace_id": "ws_default", "run_id": RUN_ID}


class _Users:
    """The access layer's user store: the account's name carries its role (`operator-gate`)."""

    def session_revoked(self, token):
        return False  # a sign-out record (UserStore): none in this test

    def get_user(self, name):
        key = name.split("-", 1)[0]
        role = ACCOUNTS.get(key)
        return SimpleNamespace(username=name, role=role, active=True, token_version=0) if role else None


def username(cred: str) -> str:
    return f"{cred}-gate"


def tokens() -> dict:
    t = {c: create_token(username(c), ACCOUNTS[c]) for c in ACCOUNTS}
    t.update(pusher=PUSH, anonymous="")
    return t


def routes() -> list:
    """The (METHOD, template) keys the matrix covers: every declared HTTP route (WebSockets are checked by their own
    tests), the static ones first so a catch-all never shadows a more specific template."""
    keys = [k for k in access.ROUTE_PERMISSIONS if k[0] != access.WS]
    return sorted(keys, key=lambda k: (k[1] == "/{path:path}", k[1].count("{"), k[1], k[0]))


def concrete(template: str, workspace: str = "ws_default") -> str:
    def sub(m):
        name = m.group(1)
        if name == "workspace_id":
            return workspace
        return FILL.get(name, "x1")
    return re.sub(r"\{([a-z_]+)(?::path)?\}", sub, template)


def misrouted(app: Starlette) -> list:
    """The cases whose concrete path is served by another route than the one under test (a stub that shadows another
    would make the matrix describe the wrong route): must be empty."""
    bad = []
    for key in routes():
        for label, path, _headers in cases(key):
            hit = access.route_for(app, {"type": "http", "method": key[0], "path": path, "root_path": "", "headers": [],
                                         "query_string": b""})
            if hit != key:
                bad.append((label, hit))
    return bad


def build_app(mode: str, db: Any, *, local_off: bool = False, ws_cache: Any = None) -> Starlette:
    """A stub app with the real ScopeGuard (inside) and AccessControl (outside), as server.create_app stacks them."""
    async def endpoint(request):
        s = scope.current_scope() or {}
        return JSONResponse({"mode": s.get("mode"), "workspace": s.get("workspace"), "all": s.get("all"),
                             "org_wide": s.get("org_wide"), "namespaces": sorted(s.get("namespaces") or []),
                             "cls": s.get("cls")})

    seen = set()
    rs = []
    for method, path in routes():
        if (method, path) in seen:
            continue
        seen.add((method, path))
        rs.append(Route(path, endpoint, methods=[method]))
    app = Starlette(routes=rs)
    guard_kwargs: dict = {}
    if mode == "local" and "workspaces" in inspect.signature(scope.ScopeGuard.__init__).parameters:
        guard_kwargs["workspaces"] = not local_off  # CC_LOCAL_WORKSPACES, as server.create_app resolves it
        if ws_cache is not None:
            guard_kwargs["ws_cache"] = ws_cache
    app.add_middleware(scope.ScopeGuard, routes_app=app, mode=mode, get_db=lambda: db, **guard_kwargs)
    app.add_middleware(access.AccessControl, routes_app=app, users=_Users(),
                       bind_host="127.0.0.1" if mode == "local" else "0.0.0.0", delegated=True,
                       api_key=API_KEY, push_token=PUSH, audit=None, rate_limit_per_min=10 ** 9)
    return app


def client(app: Starlette, mode: str) -> TestClient:
    if mode == "local":
        return TestClient(app, raise_server_exceptions=False, base_url="http://127.0.0.1:8741", client=("127.0.0.1", 50000))
    return TestClient(app, raise_server_exceptions=False, base_url="http://dash.example:8741", client=("203.0.113.7", 50000))


def outcome(resp) -> str:
    """One short string for a response: the status and either the refusal code or the resolved scope."""
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code == 200 and isinstance(body, dict) and "cls" in body:
        return (f"200 ws={body.get('workspace')} all={int(bool(body.get('all')))} org={int(bool(body.get('org_wide')))} "
                f"ns={','.join(body.get('namespaces') or [])} cls={body.get('cls')}")
    if isinstance(body, dict) and "error" in body:
        return f"{resp.status_code} {body['error']}"
    return str(resp.status_code)


def cases(method_path: tuple) -> list:
    """The (label, concrete path, extra headers) variants of one route: a workspace named in the path is tried as the
    default, as another (existing) workspace and as one that does not exist; a data route is also read with the
    X-CC-Workspace header naming another workspace."""
    method, template = method_path
    cls = scope.scope_class(method_path)
    if "{workspace_id}" in template:
        return [(f"{method} {template} @{w}", concrete(template, w), {}) for w in ("ws_default", "ws_other", "ws_nope")]
    base = (f"{method} {template}", concrete(template), {})
    if cls in (scope.RUNS_LIST, scope.RUN, scope.WORKSPACE):
        return [base, (f"{method} {template} @header:ws_other", concrete(template), {"X-CC-Workspace": "ws_other"})]
    return [base]


def compute(app: Starlette, mode: str, only: Optional[set] = None) -> dict:
    """{case label: {credential: outcome}} for every route and credential."""
    tk = tokens()
    c = client(app, mode)
    out = {}
    for key in routes():
        if only is not None and key not in only:
            continue
        for label, path, headers in cases(key):
            row = {}
            for cred in CREDENTIALS:
                h = dict(headers)
                if tk[cred]:
                    h["Authorization"] = "Bearer " + tk[cred]
                resp = c.request(key[0], path, headers=h, json={} if key[0] in ("POST", "PUT", "PATCH") else None)
                row[cred] = outcome(resp)
            out[label] = row
    return out


def dump(data: dict) -> str:
    """One case per line, so a diff of the fixture reads."""
    lines = [json.dumps(k) + ": " + json.dumps(v, sort_keys=True) for k, v in sorted(data.items())]
    return "{\n" + ",\n".join(lines) + "\n}\n"
