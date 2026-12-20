"""Who may call which dashboard route: the route table, and every deny path (spec S1, S2, S7)."""
from __future__ import annotations

import contextlib
import secrets

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.routing import APIRoute  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.routing import WebSocketRoute  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import COOKIE_NAME, ROUTE_PERMISSIONS, bearer_from  # noqa: E402
from context_compiler.dashboard.auth import Role, create_token  # noqa: E402
from _dash import auth, local_client, make_user, remote_client  # noqa: E402

ZERO = "00000000-0000-0000-0000-000000000000"


class _Conn:
    def execute(self, *a, **k):
        return self

    def fetchone(self):
        return None

    def commit(self):
        pass

    def rollback(self):
        pass


class _Pool:
    @contextlib.contextmanager
    def connection(self):
        yield _Conn()


class FakeDB:
    read_only = False
    _pool = _Pool()

    def reap_stale_spans(self, *a, **k):
        return 0

    def alert_job_connection(self):  # create_app registers the scheduled alert evaluator with this; the fake never runs it
        raise RuntimeError("not used by these tests")

    def set_guard_stop(self, *a, **k):
        return None

    def run_guard(self, run_id):
        return {"run_id": run_id}

    def guard_settings(self):
        from context_compiler.guard_store import settings_rows
        return settings_rows([])


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(server, "_get_db", lambda dsn: FakeDB())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return server.create_app("")


def test_every_route_declares_a_permission_and_no_entry_is_stale(app):
    served = {(m, r.path) for r in app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}}
    served |= {("WS", r.path) for r in app.routes if isinstance(r, WebSocketRoute)}  # APIWebSocketRoute too
    assert ("WS", "/api/breakpoints/ws") in served
    assert not served - set(ROUTE_PERMISSIONS), "routes without a declared permission"
    assert not set(ROUTE_PERMISSIONS) - served, "table entries for routes that do not exist"
    # the custodian's re-identification approve/release are held by the custodian role only (an admin is not one)
    assert set(ROUTE_PERMISSIONS.values()) <= {"public", "runtime"} | Role.PERMISSIONS[Role.ADMIN] | Role.PERMISSIONS[Role.CUSTODIAN]
    # `runtime` (the embedded SDK's CC-token routes) is held by no role, and only /api/runtime/* (and the OTLP traces paths) declare it
    assert all(not Role.has_permission(r, "runtime") for r in Role.PERMISSIONS)
    assert {p for (_, p), v in ROUTE_PERMISSIONS.items() if v == "runtime"} == {
        "/api/runtime/keys", "/api/runtime/policy", "/api/runtime/epoch", "/api/runtime/lease", "/api/runtime/records",
        "/api/runtime/application", "/api/runtime/skills", "/api/runtime/agents/heartbeat",
        "/api/runtime/application/evaluate", "/api/runtime/evaluations", "/api/runtime/application/proposals", "/api/runtime/agent/proposals",
        # observe-only sources (spec 2026-12-03): OTLP traces and the managed Bedrock routes authenticate the same token
        "/api/runtime/managed/bedrock/tool-check", "/api/runtime/managed/bedrock/traces", "/v1/traces",
        "/api/otlp/v1/traces", "/api/otlp/v1/steps"}


def test_undeclared_route_is_refused_even_for_admin(app):
    def undeclared():
        return {"leak": True}
    app.router.routes.insert(0, APIRoute("/api/zz-undeclared", undeclared, methods=["GET"]))
    a = make_user(app, Role.ADMIN)
    r = remote_client(app).get("/api/zz-undeclared", headers=auth(a.token))
    assert r.status_code == 403 and "leak" not in r.text


def test_unauthenticated_user_creation_is_refused_off_loopback(app):
    r = remote_client(app).post("/api/auth/users",
                                json={"username": "mallory", "password": "x" * 20, "role": "admin"})
    assert r.status_code == 401
    assert app.state.users.get_user("mallory") is None


def test_auth_routes_other_than_login_need_a_session_on_and_off_loopback(app):
    for c in (remote_client(app), local_client(app)):
        assert c.get("/api/auth/users").status_code == 401
        assert c.get("/api/auth/audit").status_code == 401
        assert c.get("/api/auth/me").status_code == 401
        assert c.post("/api/auth/users", json={"username": "m2", "password": "x" * 20}).status_code == 401


def test_login_is_public_and_sets_a_scoped_httponly_cookie(app):
    v = make_user(app, Role.VIEWER)
    c = remote_client(app)
    assert c.post("/api/auth/login", json={"username": v.name, "password": "nope-nope-nope"}).status_code == 401
    assert c.post("/api/auth/login", json=[1]).status_code == 400
    r = c.post("/api/auth/login", json={"username": v.name, "password": v.password})
    assert r.status_code == 200 and r.json()["role"] == Role.VIEWER
    cookie = r.headers["set-cookie"]
    assert f"{COOKIE_NAME}=" in cookie and "HttpOnly" in cookie and "Path=/api/events" in cookie
    assert "samesite=strict" in cookie.lower()
    me = c.get("/api/auth/me", headers=auth(r.json()["token"]))
    assert me.json() == {"authenticated": True, "username": v.name, "role": Role.VIEWER}
    assert "set-cookie" in me.headers  # a page load re-arms the live-stream cookie
    assert "Max-Age=0" in c.post("/api/auth/logout").headers["set-cookie"]


VIEWER_REFUSED = [
    ("GET", f"/api/content/{ZERO}"), ("GET", "/api/spans/x/messages"), ("GET", "/api/handoffs/sessions"),
    ("GET", "/api/config"), ("GET", "/api/config/otel"), ("GET", "/api/guardrails/config"),
    ("GET", "/api/auth/users"), ("POST", "/api/auth/users"), ("GET", "/api/auth/audit"), ("GET", "/api/audit"),
    ("POST", "/api/admin/purge"), ("DELETE", "/api/spans/x"), ("POST", "/api/rules"),
    ("PUT", "/api/guard/settings/session_usd"), ("POST", "/api/annotations"), ("POST", "/api/compliance/verify"),
]


@pytest.mark.parametrize("method,path", VIEWER_REFUSED)
def test_viewer_is_refused_content_config_users_audit_and_writes(app, method, path):
    v = make_user(app, Role.VIEWER)
    r = remote_client(app).request(method, path, headers=auth(v.token), json={})
    assert r.status_code == 403, r.text
    assert "viewer" in r.json()["error"]


ADMIN_ONLY = [
    ("POST", "/api/rules"), ("DELETE", "/api/rules/r1"), ("POST", "/api/rules/r1/reset"),
    ("PUT", "/api/guard/settings/session_usd"), ("DELETE", "/api/guard/settings/session_usd"),
    ("POST", "/api/rules/channels"), ("DELETE", "/api/rules/channels/c1"), ("POST", "/api/rules/channels/c1/test"),
    ("POST", "/api/breakpoints/configure"), ("POST", "/api/ab/reset"), ("POST", "/api/admin/purge"),
    ("DELETE", "/api/spans/x"), ("GET", "/api/auth/users"), ("POST", "/api/auth/users"), ("GET", "/api/audit"),
    ("GET", "/api/config"), ("POST", "/api/compliance/verify"),
]


@pytest.mark.parametrize("method,path", ADMIN_ONLY)
def test_operator_cannot_change_settings_rules_users_or_purge(app, method, path):
    o = make_user(app, Role.OPERATOR)
    r = remote_client(app).request(method, path, headers=auth(o.token), json={})
    assert r.status_code == 403, r.text


def test_operator_reaches_content_and_operational_writes(app):
    o = make_user(app, Role.OPERATOR)
    c = remote_client(app)
    assert c.get(f"/api/content/{ZERO}", headers=auth(o.token)).status_code != 403
    assert c.post("/api/annotations", headers=auth(o.token), json={}).status_code != 403


def test_viewer_reads_metrics_and_sees_settings_as_read_only(app):
    v, a = make_user(app, Role.VIEWER), make_user(app, Role.ADMIN)
    c = remote_client(app)
    r = c.get("/api/guard/settings", headers=auth(v.token))
    assert r.status_code == 200 and r.json()["read_only"] is True
    assert c.get("/api/guard/settings", headers=auth(a.token)).json()["read_only"] is False


def test_forged_expired_and_garbage_tokens_are_401(app):
    a = make_user(app, Role.ADMIN)
    body, _ = a.token.split(".")
    c = remote_client(app)
    for bad in (create_token(a.name, Role.ADMIN, ttl_s=-1), body + "." + "0" * 64, "garbage", body):
        assert c.get("/api/stats", headers=auth(bad)).status_code == 401, bad


def test_token_signed_with_another_secret_is_401(app, monkeypatch):
    a = make_user(app, Role.ADMIN)
    monkeypatch.setenv("CC_SECRET_KEY", "z" * 48)
    assert remote_client(app).get("/api/stats", headers=auth(a.token)).status_code == 401


def test_token_of_deleted_user_is_rejected(app):
    v = make_user(app, Role.VIEWER)
    assert app.state.users.delete_user(v.name)
    assert remote_client(app).get("/api/stats", headers=auth(v.token)).status_code == 401


def test_store_role_wins_over_token_claim(app):
    v = make_user(app, Role.VIEWER)
    claims_admin = create_token(v.name, Role.ADMIN)
    c = remote_client(app)
    assert c.get("/api/auth/users", headers=auth(claims_admin)).status_code == 403
    a = make_user(app, Role.ADMIN)
    assert app.state.users.update_role(a.name, Role.VIEWER)
    # a role change bumps token_version, so the token issued under the old role ends (401); a new sign-in carries the new role
    assert c.get("/api/auth/users", headers=auth(a.token)).status_code == 401
    fresh = create_token(a.name, Role.VIEWER, version=app.state.users.get_user(a.name).token_version)
    assert c.get("/api/auth/users", headers=auth(fresh)).status_code == 403


def test_api_key_is_admin_and_push_token_only_pushes(monkeypatch):
    monkeypatch.setenv("CC_DASHBOARD_API_KEY", "k" * 40)
    monkeypatch.setenv("CC_DASHBOARD_PUSH_TOKEN", "p" * 40)
    monkeypatch.setattr(server, "_get_db", lambda dsn: FakeDB())
    c = remote_client(server.create_app(""))
    assert c.get("/api/auth/users", headers=auth("k" * 40)).status_code == 200
    assert c.post("/api/push", json={"type": "x"}, headers=auth("p" * 40)).status_code == 200
    assert c.get("/api/stats", headers=auth("p" * 40)).status_code == 403
    assert c.post("/api/push", json={"type": "x"}, headers=auth("q" * 40)).status_code == 401


def test_unauthenticated_push_is_401_off_loopback(app):
    assert remote_client(app).post("/api/push", json={"type": "x"}).status_code == 401


def test_push_from_this_machine_needs_no_token(app):
    assert local_client(app).post("/api/push", json={"type": "x"}).status_code == 200


def test_forwarded_request_is_not_local(app):
    for h in ({"X-Forwarded-For": "203.0.113.9"}, {"Forwarded": "for=203.0.113.9"}, {"X-Real-IP": "203.0.113.9"},
              {"x-FORWARDED-for": "203.0.113.9"}, {"FORWARDED": ""}, {"x-real-ip": "203.0.113.9"}):
        assert local_client(app).post("/api/push", json={"type": "x"}, headers=h).status_code == 401


def test_rebound_host_is_not_local(app, monkeypatch):
    c = TestClient(app, base_url="http://evil.example:8741", client=("127.0.0.1", 50000))
    assert c.post("/api/push", json={"type": "x"}).status_code == 400  # the Host allowlist refuses it first
    # even a name the allowlist accepts is not a loopback Host: no local push relaxation
    monkeypatch.setenv("CC_DASHBOARD_ALLOWED_HOSTS", "evil.example")
    allowed = TestClient(server.create_app(""), base_url="http://evil.example:8741", client=("127.0.0.1", 50000))
    assert allowed.post("/api/push", json={"type": "x"}).status_code == 401


def test_push_from_loopback_peer_to_public_bind_needs_a_token(monkeypatch, tmp_path):
    monkeypatch.setenv("CC_SECRET_KEY", "s" * 40)
    monkeypatch.setenv("CC_ADMIN_PASSWORD", "a-long-admin-password")
    monkeypatch.setenv("CC_DASHBOARD_USERS_PATH", str(tmp_path / "users.json"))
    monkeypatch.setattr(server, "_get_db", lambda dsn: FakeDB())
    monkeypatch.setenv("CC_DASHBOARD_ALLOWED_HOSTS", "127.0.0.1")  # so the request reaches authentication
    app = server.create_app("", bind_host="0.0.0.0")
    assert local_client(app).post("/api/push", json={"type": "x"}).status_code == 401


def test_live_stream_needs_a_session(app):
    assert remote_client(app).get("/api/events").status_code == 401
    assert local_client(app).get("/api/events").status_code == 401


def test_session_cookie_counts_only_for_the_live_stream():
    cookies = {COOKIE_NAME: "tok"}
    assert bearer_from({}, cookies, "GET", "/api/events") == "tok"
    assert bearer_from({}, cookies, "GET", "/api/stats") == ""
    assert bearer_from({}, cookies, "POST", "/api/events") == ""
    assert bearer_from({"authorization": "Bearer abc"}, cookies, "GET", "/api/events") == "abc"
    assert bearer_from({}, cookies, "WS", "/api/breakpoints/ws") == "tok"
    assert bearer_from({}, cookies, "GET", "/api/breakpoints/ws") == ""
    assert bearer_from({}, cookies, "WS", "/api/events") == ""


def test_user_creation_validates_role_and_password(app):
    a = make_user(app, Role.ADMIN)
    c = remote_client(app)
    n = "u" + secrets.token_hex(3)
    assert c.post("/api/auth/users", headers=auth(a.token),
                  json={"username": n, "password": "admin", "role": "viewer"}).status_code == 400
    assert c.post("/api/auth/users", headers=auth(a.token),
                  json={"username": n, "password": "a-long-password-2", "role": "root"}).status_code == 400
    r = c.post("/api/auth/users", headers=auth(a.token),
               json={"username": n, "password": "a-long-password-3", "role": "viewer"})
    assert r.status_code == 200 and r.json() == {"username": n, "role": "viewer"}


def test_pages_static_files_and_login_stay_public(app):
    c = remote_client(app)
    assert c.get("/").status_code == 200
    assert c.get("/runs/abc").status_code == 200
    r = c.get("/openapi.json")  # the API map is off: the SPA fallback answers instead
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")


def test_routes_registered_outside_server_py_are_in_the_table(app, monkeypatch):
    # GET /api/tool-decisions* come from tool_decisions_api.register_routes, not a decorator in server.py; the
    # route-table test reads app.routes so they are covered, and here: viewers read them, anonymous callers do not.
    from context_compiler import tool_decisions_store
    monkeypatch.setattr(tool_decisions_store, "summary", lambda *a, **k: {"total": 1})
    v = make_user(app, Role.VIEWER)
    c = remote_client(app)
    assert ROUTE_PERMISSIONS[("GET", "/api/tool-decisions/summary")] == "read"
    assert ROUTE_PERMISSIONS[("GET", "/api/tool-decisions")] == "read"
    assert c.get("/api/tool-decisions/summary", headers=auth(v.token)).status_code == 200
    assert c.get("/api/tool-decisions/summary").status_code == 401
    assert c.get(f"/api/tool-decisions?run_id={ZERO}").status_code == 401
    assert local_client(app).get("/api/tool-decisions/summary").status_code == 401
    assert c.get("/api/tool-decisions?run_id=bad", headers=auth(v.token)).status_code == 400  # reached the route


def test_operator_keeps_run_stops_but_not_settings(app):
    o, v = make_user(app, Role.OPERATOR), make_user(app, Role.VIEWER)
    c = remote_client(app)
    r = c.post("/api/guard/stops", headers=auth(o.token), json={"run_id": ZERO, "note": "stop"})
    assert r.status_code == 200, r.text
    assert c.delete(f"/api/guard/stops/{ZERO}", headers=auth(o.token)).status_code == 200
    assert c.get(f"/api/runs/{ZERO}/guard", headers=auth(o.token)).json()["read_only"] is False
    # settings and rules stay read-only for the operator, and the viewer cannot stop runs at all
    assert c.get("/api/guard/settings", headers=auth(o.token)).json()["read_only"] is True
    assert c.post("/api/guard/stops", headers=auth(v.token), json={"run_id": ZERO}).status_code == 403
    assert c.get(f"/api/runs/{ZERO}/guard", headers=auth(v.token)).json()["read_only"] is True


def test_role_mapping_comes_from_role_has_permission():
    # every non-public permission in the table is one Role.has_permission knows; admin has all of them except the
    # custodian-only ones (privacy re-identification approve/release: an admin is not a custodian), which the custodian has
    for perm in set(ROUTE_PERMISSIONS.values()) - {"public", "runtime"}:
        if perm in ("privacy_reident_approve", "privacy_reident_release"):
            assert Role.has_permission(Role.CUSTODIAN, perm) and not Role.has_permission(Role.ADMIN, perm), perm
        else:
            assert Role.has_permission(Role.ADMIN, perm), perm
        assert not Role.has_permission("nobody", perm)


def test_token_of_deactivated_user_is_rejected(app):
    v = make_user(app, Role.VIEWER)
    c = remote_client(app)
    assert c.get("/api/stats", headers=auth(v.token)).status_code != 401
    app.state.users.get_user(v.name).active = False
    assert c.get("/api/stats", headers=auth(v.token)).status_code == 401


# ── WebSockets: deny by default, same origin, a session ──

WS_PATH = "/api/breakpoints/ws"
REMOTE_ORIGIN = {"origin": "http://dash.example:8741"}
LOCAL_ORIGIN = {"origin": "http://127.0.0.1:8741"}


def _ws_url(client, path=WS_PATH) -> str:
    # TestClient.websocket_connect joins a relative path onto ws://testserver, ignoring base_url: give it the full URL
    return str(client.base_url).replace("http", "ws", 1).rstrip("/") + path


def _ws_close_code(client, path=WS_PATH, headers=None) -> int:
    """The close code the server sent right after the handshake (0 if it kept the connection open)."""
    with client.websocket_connect(_ws_url(client, path), headers=headers or {}) as ws:
        try:
            ws.receive_text()
        except WebSocketDisconnect as e:
            return e.code
    return 0


def _connected(app, timeout_s=5.0) -> bool:
    """The breakpoint handler accepted and registered one connection (it runs on the TestClient's portal thread)."""
    import time
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if len(app.state.bp_ws_manager._connections) == 1:
            return True
        time.sleep(0.01)
    return False


def _signed_in(client, app, role):
    u = make_user(app, role)
    r = client.post("/api/auth/login", json={"username": u.name, "password": u.password})
    assert r.status_code == 200
    assert f"Path={WS_PATH}" in r.headers["set-cookie"]
    return u


def test_websocket_anonymous_is_refused_on_and_off_loopback(app):
    assert _ws_close_code(remote_client(app), headers=REMOTE_ORIGIN) == 4401
    assert _ws_close_code(local_client(app), headers=LOCAL_ORIGIN) == 4401


def test_websocket_never_takes_a_query_string_token(app):
    a = make_user(app, Role.ADMIN)
    assert _ws_close_code(remote_client(app), f"{WS_PATH}?token={a.token}", REMOTE_ORIGIN) == 4401


def test_websocket_wrong_or_missing_origin_is_refused_even_signed_in_on_loopback(app):
    c = local_client(app)
    _signed_in(c, app, Role.ADMIN)
    for h in ({"origin": "http://evil.example"}, {"origin": "http://127.0.0.1:9999"},
              {"origin": "https://127.0.0.1:8741"}, {"origin": "null"}, {}):
        assert _ws_close_code(c, headers=h) == 4403, h


def test_websocket_viewer_is_forbidden(app):
    c = remote_client(app)
    _signed_in(c, app, Role.VIEWER)
    assert _ws_close_code(c, headers=REMOTE_ORIGIN) == 4403


def test_websocket_operator_and_admin_with_cookie_and_same_origin_connect(app):
    for role, c, origin in ((Role.OPERATOR, remote_client(app), REMOTE_ORIGIN),
                            (Role.ADMIN, local_client(app), LOCAL_ORIGIN)):
        _signed_in(c, app, role)
        with c.websocket_connect(_ws_url(c), headers=origin) as ws:
            ws.send_json({"type": "noop"})
            ws.send_json({"type": "noop"})  # a second round trip: the handler is running and holds the connection
            assert _connected(app), role
            ws.close()
        app.state.bp_ws_manager._connections.clear()


def test_websocket_bearer_header_works_for_non_browser_clients(app):
    o = make_user(app, Role.OPERATOR)
    c = remote_client(app)
    with c.websocket_connect(_ws_url(c), headers={**REMOTE_ORIGIN, **auth(o.token)}) as ws:
        ws.send_json({"type": "noop"})
        assert _connected(app)


def test_undeclared_websocket_is_refused_even_for_admin(app):
    reached = []

    async def undeclared(ws):
        reached.append(True)
        await ws.accept()
        await ws.send_text("leak")
    app.router.routes.insert(0, WebSocketRoute("/api/zz-ws", undeclared))
    a = make_user(app, Role.ADMIN)
    assert _ws_close_code(remote_client(app), "/api/zz-ws", {**REMOTE_ORIGIN, **auth(a.token)}) == 4403
    assert _ws_close_code(remote_client(app), "/api/no-such-ws", {**REMOTE_ORIGIN, **auth(a.token)}) == 4403
    assert not reached


def test_logout_clears_both_cookies(app):
    h = remote_client(app).post("/api/auth/logout").headers.get_list("set-cookie")
    assert {c.split("Path=")[1].split(";")[0] for c in h} == {"/api/events", WS_PATH, "/api/auth/logout", "/api", "/v1"}
    assert all("Max-Age=0" in c for c in h)


# ── Host allowlist: defence in depth against DNS rebinding ──

def _host_app(monkeypatch, bind_host="127.0.0.1", allowed=None):
    if allowed is None:
        monkeypatch.delenv("CC_DASHBOARD_ALLOWED_HOSTS", raising=False)
    else:
        monkeypatch.setenv("CC_DASHBOARD_ALLOWED_HOSTS", allowed)
    return server.create_app("", bind_host=bind_host)


def _status(app, host, path="/api/stats", headers=None, peer=("127.0.0.1", 50000)):
    c = TestClient(app, base_url="http://127.0.0.1:8741", client=peer, raise_server_exceptions=False)
    return c.get(path, headers={"host": host, **(headers or {})}).status_code


def test_loopback_bind_accepts_only_loopback_host_names_on_its_port(app, monkeypatch):
    a = _host_app(monkeypatch)
    for host in ("127.0.0.1:8741", "localhost:8741", "LOCALHOST:8741", "[::1]:8741", "localhost:5173",
                 "127.0.0.1", "[::1]"):
        assert _status(a, host) == 401, host  # reached authentication (any port: the Vite dev proxy keeps 5173)
    for host in ("evil.example:8741", "127.0.0.1.evil.example:8741", "localhost.:8741", "::1", "127.0.0.2:8741",
                 "testserver", "10.0.0.5:8741", "localhost:08741", "localhost:0", "localhost:99999", ""):
        assert _status(a, host) == 400, host


def test_host_refusal_comes_before_authentication(app, monkeypatch):
    a = _host_app(monkeypatch)
    admin = make_user(a, Role.ADMIN)
    assert _status(a, "evil.example:8741", headers=auth(admin.token)) == 400
    assert _status(a, "evil.example:8741", path="/") == 400  # public pages too
    assert _status(a, "127.0.0.1:8741", path="/api/auth/me", headers=auth(admin.token)) == 200


def test_public_bind_requires_and_uses_the_allowed_hosts(app, monkeypatch, tmp_path):
    from context_compiler.dashboard.security import InsecureStartup
    monkeypatch.setenv("CC_SECRET_KEY", "s" * 40)
    monkeypatch.setenv("CC_ADMIN_PASSWORD", "a-long-admin-password")
    monkeypatch.setenv("CC_DASHBOARD_USERS_PATH", str(tmp_path / "users.json"))
    with pytest.raises(InsecureStartup, match="CC_DASHBOARD_ALLOWED_HOSTS"):
        _host_app(monkeypatch, bind_host="0.0.0.0")
    for bad in ("*", "dash.example,*.example", "dash.example:http", "user@dash.example"):
        with pytest.raises(InsecureStartup, match="CC_DASHBOARD_ALLOWED_HOSTS"):
            _host_app(monkeypatch, bind_host="0.0.0.0", allowed=bad)
    a = _host_app(monkeypatch, bind_host="0.0.0.0", allowed="dash.example, other.example:443")
    remote = ("203.0.113.7", 50000)
    assert _status(a, "dash.example:8741", peer=remote) == 401
    assert _status(a, "dash.example", peer=remote) == 401  # an entry without a port matches any port
    assert _status(a, "other.example:443", peer=remote) == 401
    for host in ("other.example:8741", "127.0.0.1:8741", "localhost:8741", "evil.example:8741"):
        assert _status(a, host, peer=remote) == 400, host  # off loopback nothing is allowed by default


def test_bad_allowed_hosts_entry_refuses_a_loopback_start_too(app, monkeypatch):
    from context_compiler.dashboard.security import InsecureStartup
    with pytest.raises(InsecureStartup, match="CC_DASHBOARD_ALLOWED_HOSTS"):
        _host_app(monkeypatch, allowed="*")
    a = _host_app(monkeypatch, allowed="my-alias")  # a hosts-file alias for this machine
    assert _status(a, "my-alias:8741") == 401 and _status(a, "127.0.0.1:8741") == 401


def test_websocket_with_a_foreign_host_is_refused_before_authentication(app, monkeypatch):
    a = _host_app(monkeypatch)
    admin = make_user(a, Role.ADMIN)
    c = TestClient(a, base_url="http://evil.example:8741", client=("127.0.0.1", 50000))
    assert _ws_close_code(c, headers={"origin": "http://evil.example:8741", **auth(admin.token)}) == 4400


def test_websocket_resume_is_audited_with_the_actor_and_never_the_edited_text(app, monkeypatch):
    rows = []
    monkeypatch.setattr(FakeDB, "log_audit", lambda self, **k: rows.append(k), raising=False)
    c = local_client(app)
    a = make_user(app, Role.ADMIN)
    assert c.post("/api/breakpoints/configure", headers=auth(a.token), json={"conditions": []}).status_code == 200
    _signed_in(c, app, Role.OPERATOR)
    secret = "EDITED-SECRET-TEXT-123"
    with c.websocket_connect(_ws_url(c), headers=LOCAL_ORIGIN) as ws:
        ws.send_json({"type": "resume", "breakpoint_id": "bp-1", "resolution": "resume", "edited_text": secret})
        assert ws.receive_json()["type"] == "breakpoint_resumed"
        ws.close()
    hit = [r for r in rows if r["action"] == "breakpoint_resume"]
    assert len(hit) == 1 and hit[0]["resource_id"] == "bp-1"
    assert hit[0]["actor"] and hit[0]["actor"] != "unknown"
    assert secret not in repr(hit[0])


# --- debug mode: /v1/debug/* is reachable from the dashboard origin and forwarded to the proxy ---------------------

@pytest.fixture
def debug_calls(monkeypatch):
    calls = []

    def fake(method, url, headers, body):
        calls.append((method, url, headers, body))
        return 200, b'{"paused": []}'

    monkeypatch.setattr(server, "_debug_proxy_call", fake)
    monkeypatch.setenv("CC_PROXY_URL", "http://proxy.test:8760")
    return calls


def test_debug_routes_are_404_and_never_forwarded_unless_debug_mode_is_on(app, debug_calls, monkeypatch):
    monkeypatch.delenv("CC_PROXY_DEBUG", raising=False)
    a = make_user(app, Role.ADMIN)
    c = remote_client(app)
    for method, path in (("GET", "/v1/debug/paused"), ("GET", "/v1/debug/breakpoints"),
                         ("POST", "/v1/debug/breakpoints"), ("POST", "/v1/debug/paused/h1/continue")):
        r = c.request(method, path, headers=auth(a.token))
        assert r.status_code == 404 and r.json() == {"error": "debug_mode_off"}, path
    assert debug_calls == []


def test_debug_routes_need_a_dashboard_session_and_the_write_permission(app, debug_calls, monkeypatch):
    monkeypatch.setenv("CC_PROXY_DEBUG", "1")
    v = make_user(app, Role.VIEWER)
    c = remote_client(app)
    assert c.get("/v1/debug/paused").status_code == 401
    assert c.post("/v1/debug/paused/h1/continue").status_code == 401
    assert c.post("/v1/debug/paused/h1/continue", headers=auth(v.token), json={}).status_code == 403
    assert c.post("/v1/debug/breakpoints", headers=auth(v.token), json={}).status_code == 403
    assert debug_calls == []


def test_debug_calls_are_forwarded_with_the_callers_credentials_and_the_proxy_answer_is_kept(app, debug_calls, monkeypatch):
    monkeypatch.setenv("CC_PROXY_DEBUG", "1")
    o = make_user(app, Role.OPERATOR)
    c = remote_client(app)
    r = c.get("/v1/debug/paused?content=1", headers={**auth(o.token), "X-CC-Token": "ccwt_abc", "Cookie": "x=1"})
    assert r.status_code == 200 and r.json() == {"paused": []}
    method, url, headers, body = debug_calls[-1]
    assert (method, url) == ("GET", "http://proxy.test:8760/v1/debug/paused?content=1") and body is None
    low = {k.lower(): v for k, v in headers.items()}
    assert low["authorization"] == auth(o.token)["Authorization"] and low["x-cc-token"] == "ccwt_abc"
    assert "cookie" not in low and "host" not in low
    r = c.post("/v1/debug/paused/h1/step", headers=auth(o.token), json={})
    assert r.status_code == 200
    assert debug_calls[-1][0:2] == ("POST", "http://proxy.test:8760/v1/debug/paused/h1/step")


def test_a_proxy_refusal_passes_through_unchanged_and_an_unreachable_proxy_is_502(app, monkeypatch):
    # Hermetic: never ask a real proxy on this machine (a live one on :8760 reports debug off and answered 404).
    monkeypatch.setenv("CC_PROXY_DEBUG", "1")
    a = make_user(app, Role.ADMIN)
    c = remote_client(app)
    # (a) the proxy answers and reports debug on -> forwarded; its refusal passes through unchanged
    monkeypatch.setattr(server, "_proxy_status_raw", lambda: {"reachable": True, "debug": {"enabled": True}})
    monkeypatch.setattr(server, "_debug_state_cache", {"at": 0.0, "fn": None, "url": "", "raw": None})
    monkeypatch.setattr(server, "_debug_proxy_call", lambda *x: (403, b'{"error":"forbidden","reason":"debug.view"}'))
    r = c.get("/v1/debug/paused", headers=auth(a.token))
    assert r.status_code == 403 and r.json()["reason"] == "debug.view"

    # (c) the proxy does not answer -> the dashboard's own CC_PROXY_DEBUG=1 decides -> forwarded; unreachable is 502
    monkeypatch.setattr(server, "_proxy_status_raw", lambda: {"reachable": False})
    monkeypatch.setattr(server, "_debug_state_cache", {"at": 0.0, "fn": None, "url": "", "raw": None})

    def down(*x):
        raise OSError("refused")

    monkeypatch.setattr(server, "_debug_proxy_call", down)
    assert c.get("/v1/debug/paused", headers=auth(a.token)).status_code == 502


def test_a_proxy_that_reports_debug_off_wins_over_the_dashboard_env_setting(app, monkeypatch):
    monkeypatch.setenv("CC_PROXY_DEBUG", "1")
    a = make_user(app, Role.ADMIN)
    c = remote_client(app)
    monkeypatch.setattr(server, "_proxy_status_raw", lambda: {"reachable": True, "debug": {"enabled": False}})
    monkeypatch.setattr(server, "_debug_state_cache", {"at": 0.0, "fn": None, "url": "", "raw": None})
    monkeypatch.setattr(server, "_debug_proxy_call", lambda *x: (200, b"{}"))
    assert c.get("/v1/debug/paused", headers=auth(a.token)).status_code == 404


# ── CC_DASHBOARD_PUBLIC_URL (C3 R3 final fix wave) ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", ["dash.example", "ftp://dash.example", "http://dash.example", "https://dash.example/",
                                 "https://dash.example/app", "https://dash.example?x=1", "https://dash.example#f",
                                 "https://", "https://u:p@dash.example", "https://dash.example:99999"])
def test_an_invalid_public_url_refuses_the_start(app, monkeypatch, bad):
    from context_compiler.dashboard.security import InsecureStartup
    monkeypatch.setenv("CC_DASHBOARD_PUBLIC_URL", bad)
    with pytest.raises(InsecureStartup, match="CC_DASHBOARD_PUBLIC_URL"):
        server.create_app("")


@pytest.mark.parametrize("good,want", [("https://dash.example", "https://dash.example"),
                                       ("https://Dash.Example:8443", "https://dash.example:8443"),
                                       ("http://127.0.0.1:8741", "http://127.0.0.1:8741"),
                                       ("http://localhost:5173", "http://localhost:5173"),
                                       ("http://[::1]:8741", "http://[::1]:8741")])
def test_a_valid_public_url_is_read_once_at_startup(app, monkeypatch, good, want):
    monkeypatch.setenv("CC_DASHBOARD_PUBLIC_URL", good)
    a = server.create_app("")
    assert a.state.public_url == want
    monkeypatch.setenv("CC_DASHBOARD_PUBLIC_URL", "https://changed.example")
    assert a.state.public_url == want


def test_shared_mode_without_a_public_url_warns_once(app, monkeypatch, caplog):
    import logging
    monkeypatch.delenv("CC_DASHBOARD_PUBLIC_URL", raising=False)
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    caplog.set_level(logging.WARNING)
    a = server.create_app("")
    assert a.state.public_url is None
    assert sum("CC_DASHBOARD_PUBLIC_URL" in r.getMessage() for r in caplog.records) == 1


def test_oidc_callback_query_is_redacted_in_the_access_log():
    import logging
    from context_compiler.oidc_api import CallbackQueryRedactor
    rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                            ("1.2.3.4:5", "GET", "/auth/oidc/callback?code=SECRET&state=S", "1.1", 302), None)
    assert CallbackQueryRedactor().filter(rec) is True
    assert "SECRET" not in rec.getMessage() and "/auth/oidc/callback?[redacted]" in rec.getMessage()
    other = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                              ("1.2.3.4:5", "GET", "/api/runs?limit=5", "1.1", 200), None)
    CallbackQueryRedactor().filter(other)
    assert "/api/runs?limit=5" in other.getMessage()
    assert any(isinstance(f, CallbackQueryRedactor) for f in logging.getLogger("uvicorn.access").filters)


# --- the proxy's reported state decides whether debug is on (not the dashboard's own environment) -------------------

def _fake_proxy(monkeypatch, raw):
    monkeypatch.setattr(server, "_proxy_status_raw", lambda: raw)


def test_debug_on_in_the_proxy_but_not_in_the_dashboard_environment_is_forwarded(app, debug_calls, monkeypatch):
    monkeypatch.delenv("CC_PROXY_DEBUG", raising=False)
    _fake_proxy(monkeypatch, {"reachable": True, "debug": {"enabled": True, "held": 1}})
    a = make_user(app, Role.ADMIN)
    c = remote_client(app)
    r = c.get("/v1/debug/paused", headers=auth(a.token))
    assert r.status_code == 200 and debug_calls
    d = c.get("/api/debug/setup", headers=auth(a.token)).json()
    assert d["dashboard_forwards"] is True and d["decided_by"] == "proxy" and d["debug"]["enabled"] is True


def test_debug_off_in_the_proxy_wins_over_the_dashboard_environment(app, debug_calls, monkeypatch):
    monkeypatch.setenv("CC_PROXY_DEBUG", "1")
    _fake_proxy(monkeypatch, {"reachable": True, "debug": {"enabled": False}})
    a = make_user(app, Role.ADMIN)
    c = remote_client(app)
    r = c.get("/v1/debug/paused", headers=auth(a.token))
    assert r.status_code == 404 and r.json() == {"error": "debug_mode_off"} and debug_calls == []
    assert c.get("/api/debug/setup", headers=auth(a.token)).json()["dashboard_forwards"] is False


@pytest.mark.parametrize("env,want", [("1", True), ("", False)])
def test_an_unreachable_proxy_falls_back_to_the_dashboard_environment_and_says_unknown(app, debug_calls, monkeypatch, env, want):
    monkeypatch.setenv("CC_PROXY_DEBUG", env)
    _fake_proxy(monkeypatch, {"reachable": False})
    a = make_user(app, Role.ADMIN)
    c = remote_client(app)
    d = c.get("/api/debug/setup", headers=auth(a.token)).json()
    assert d["reachable"] is False and d["debug"] is None and d["decided_by"] == "env" and d["dashboard_forwards"] is want
    assert (c.get("/v1/debug/paused", headers=auth(a.token)).status_code == 200) is want


def test_the_proxy_state_is_cached_for_a_few_seconds(app, monkeypatch):
    calls = []

    def raw():
        calls.append(1)
        return {"reachable": True, "debug": {"enabled": True}}

    monkeypatch.setattr(server, "_proxy_status_raw", raw)
    assert server._debug_enabled() and server._debug_enabled() and server._debug_enabled()
    assert len(calls) == 1
