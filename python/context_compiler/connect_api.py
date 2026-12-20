"""Connect page routes (OC3). Registered by dashboard/server.py with one call (register_routes); every route is in
ROUTE_PERMISSIONS and ROUTE_SCOPES (`workspace`: the answer is about the request's workspace; X-CC-Workspace).

- `GET  /api/connect` (read): the snippet catalogue, the proxy URL to give clients (and where it came from), the status
  strip (proxy reachable, install mode, this workspace's embedded placement in shared mode) and the "not covered" lines.
- `GET  /api/connect/last-seen?since=<epoch seconds>` (read): the passive check. Reports the newest request the proxy
  has served for this workspace: time, route shape, status, client name, model name. Content-free. `seen` is true when
  one is newer than `since`. Per replica: a shared install behind a balancer may need a second look.
- `POST /api/connect/test {family?, model?, token?, confirm: true}` (config): the optional active check. One request of
  1 output token through the proxy this dashboard is configured for (never a URL from the body), with the operator's
  own workspace token typed for this call (used for one request, never stored, logged or audited). Without
  `confirm: true` nothing is sent (400 `confirm_required`). It reaches the provider through the proxy, so it can cost a
  fraction of a cent; the passive check costs nothing. Audit-logged (`connect_test`: workspace, family, status, code).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import connect
from context_compiler.catalog_api import _bad, _json_body, _principal_dict

logger = logging.getLogger("context_compiler.connect_api")

ROUTES = (("GET", "/api/connect"), ("GET", "/api/connect/last-seen"), ("POST", "/api/connect/test"))
_TOKEN_OK = re.compile(r"^[\x21-\x7e]{1,200}$")  # printable, no space: it becomes one header value


def _own_proxy_url(env: dict) -> Optional[str]:
    """The proxy this dashboard talks to (never a request-supplied URL)."""
    return connect._clean_url(env.get("CC_PROXY_URL")) or connect.LOCAL_PROXY_DEFAULT


def fetch_status(env: Optional[dict] = None, timeout: float = 1.0) -> Optional[dict]:
    """The proxy's /__cc_status (CC_PROXY_URL, else the IPv4 loopback default), or None when it does not answer."""
    import urllib.request
    base = _own_proxy_url(dict(env if env is not None else os.environ))
    if not base:
        return None
    try:
        with urllib.request.urlopen(base + "/__cc_status", timeout=timeout) as r:  # noqa: S310 - the operator's proxy
            d = json.loads(r.read(2_000_000))
        return d if isinstance(d, dict) else None
    except Exception:  # noqa: BLE001
        return None


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Callable] = None,
                    get_status: Optional[Callable[[], Optional[dict]]] = None,
                    transport: Optional[connect.Transport] = None) -> None:
    """`get_status` and `transport` are injectable for tests (default: the proxy over HTTP)."""
    from context_compiler import runtime_store as rs
    status_of = get_status or (lambda: fetch_status(os.environ))

    def mode() -> str:
        return getattr(app.state, "install_mode", "local")

    def workspace(request: Request) -> str:
        from context_compiler.dashboard.scope import request_workspace
        return request_workspace(request.headers)

    def placement(ws: str) -> tuple:
        """(placement, known) for the workspace; (None, False) when it cannot be read (no database, not shared)."""
        db = get_db()
        if mode() != "shared" or db is None or not hasattr(db, "_pool"):
            return None, False
        try:
            with db._pool.connection() as conn:
                try:
                    cur = rs.get_runtime(conn, ws)
                finally:
                    conn.rollback()
            return (cur or {}).get("placement"), cur is not None
        except Exception as e:  # noqa: BLE001 - a fixed note, never driver text
            logger.warning("connect placement read failed: %s", type(e).__name__)
            return None, False

    @app.get("/api/connect")
    async def connect_page(request: Request):
        ws = workspace(request)

        def build() -> dict:
            st = status_of()
            proxy = {"reachable": st is not None, "version": (st or {}).get("version")}
            place, known = placement(ws)
            return connect.page_payload(os.environ, mode(), proxy, place, known,
                                        getattr(app.state, "public_url", None), ws)

        return await run_in_threadpool(build)

    @app.get("/api/connect/last-seen")
    async def connect_last_seen(request: Request):
        ws = workspace(request)
        try:
            since = float(request.query_params.get("since") or 0)
        except ValueError:
            return _bad(400, "since must be a number (epoch seconds)")
        if not (0 <= since < 4e9):
            return _bad(400, "since must be a number (epoch seconds)")
        st = await run_in_threadpool(status_of)
        rows = (st or {}).get("recent_clients") if isinstance(st, dict) else None
        return connect.last_seen(rows if isinstance(rows, list) else [], ws, since, mode(), reachable=st is not None)

    @app.post("/api/connect/test")
    async def connect_test(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        if body.get("confirm") is not True:
            return _bad(400, "confirm_required")
        family = body.get("family") or "anthropic"
        if family not in connect.FAMILIES:
            return _bad(400, "unknown_family")
        model = body.get("model")
        if model is not None and not (isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,80}", model)):
            return _bad(400, "invalid_model")
        token = body.get("token") or ""
        if token and not (isinstance(token, str) and _TOKEN_OK.match(token)):
            return _bad(400, "invalid_token")
        if mode() == "shared" and not token:
            return _bad(400, "token_required")  # a shared proxy refuses an unattributed request; say so up front
        ws = workspace(request)
        result = await run_in_threadpool(
            lambda: connect.send_test(_own_proxy_url(dict(os.environ)), str(token), family, model, transport=transport))
        if audit is not None:  # the token is not in `result`, and not in this line
            actor = str(_principal_dict().get("sub") or "unknown")
            await audit(actor, "connect_test", ws, request,
                        f"family={family}; status={result['status']}; code={result['code'] or '-'}")
        return {**result, "workspace": ws, "token_used": bool(token), "at": round(time.time(), 3)}
