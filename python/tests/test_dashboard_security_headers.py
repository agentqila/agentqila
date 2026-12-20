"""F-02 (ent-security-review): every dashboard response carries CSP, framing, sniffing and referrer headers; HSTS only
over https. A header a route sets itself is not overwritten."""
import asyncio

from context_compiler.dashboard.security import (CONTENT_SECURITY_POLICY, SecurityHeaders, security_headers)


async def _call(scope, inner_headers=()):
    sent = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": list(inner_headers)})
        await send({"type": "http.response.body", "body": b"x"})

    async def send(m):
        sent.append(m)

    await SecurityHeaders(app)(scope, None, send)
    return {k.decode(): v.decode() for k, v in sent[0]["headers"]}


def test_headers_present_without_hsts_over_http():
    h = asyncio.run(_call({"type": "http", "scheme": "http"}))
    assert h["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert "frame-ancestors 'none'" in h["content-security-policy"]
    assert "script-src 'self' 'wasm-unsafe-eval'" in h["content-security-policy"]
    assert "'unsafe-eval'" not in h["content-security-policy"].replace("wasm-unsafe-eval", "")
    assert h["x-frame-options"] == "DENY" and h["x-content-type-options"] == "nosniff"
    assert h["referrer-policy"] == "no-referrer"
    assert "strict-transport-security" not in h


def test_hsts_only_over_https():
    h = asyncio.run(_call({"type": "http", "scheme": "https"}))
    assert h["strict-transport-security"].startswith("max-age=")
    assert "Strict-Transport-Security" in security_headers(True)
    assert "Strict-Transport-Security" not in security_headers(False)


def test_route_set_header_is_kept_and_websocket_untouched():
    h = asyncio.run(_call({"type": "http", "scheme": "http"}, [(b"x-frame-options", b"SAMEORIGIN")]))
    assert h["x-frame-options"] == "SAMEORIGIN"

    seen = []

    async def app(scope, receive, send):
        seen.append(scope["type"])

    asyncio.run(SecurityHeaders(app)({"type": "websocket"}, None, None))
    assert seen == ["websocket"]


def test_repeated_failed_sign_ins_are_refused_before_scrypt():
    """F-03: more than 10 failed sign-ins a minute from one address or for one account answer 429, not 401."""
    from _dash import make_user, remote_client
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import Role
    app = server.create_app("")
    v = make_user(app, Role.VIEWER)
    c = remote_client(app)
    codes = [c.post("/api/auth/login", json={"username": v.name, "password": "wrong-wrong-wrong"}).status_code
             for _ in range(14)]
    assert codes[:10] == [401] * 10 and set(codes[11:]) == {429}
    r = c.post("/api/auth/login", json={"username": v.name, "password": v.password})
    assert r.status_code == 429 and r.headers["retry-after"] == "60"
    assert "Invalid credentials" not in r.text and v.name not in r.text  # says nothing about the account
