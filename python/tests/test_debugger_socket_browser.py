"""Headless check of the Debugger page's breakpoint socket against the built bundle (no port, no dashboard process):
the page opens a same-origin socket with no token in the URL, explains a 4401/4403 refusal, and still shows events
when the socket is accepted. Pages and /api calls are answered through Playwright routing, the socket by
route_web_socket."""
from __future__ import annotations

import json
import mimetypes
from pathlib import Path
from urllib.parse import urlparse

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect
pytestmark = pytest.mark.browser

STATIC = Path(__file__).resolve().parents[1] / "context_compiler" / "dashboard" / "static"
BASE = "http://cc.test"


def _serve(route, request):
    u = urlparse(request.url)
    if u.netloc != "cc.test":
        return route.abort()
    if u.path == "/api/auth/me":
        return route.fulfill(status=200, content_type="application/json",
                             body=json.dumps({"authenticated": True, "username": "tester", "role": "admin"}))
    if u.path == "/api/events":
        return route.fulfill(status=200, content_type="text/event-stream", body="")
    if u.path.startswith("/api/"):
        return route.fulfill(status=200, content_type="application/json", body="[]")
    f = STATIC / u.path.lstrip("/") if u.path.startswith("/assets/") else STATIC / "index.html"
    if not f.is_file():
        return route.fulfill(status=404, body="")
    guessed = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
    ctype = "application/wasm" if f.suffix == ".wasm" else guessed
    return route.fulfill(status=200, body=f.read_bytes(), content_type=ctype)


@pytest.fixture(scope="module")
def browser():
    if not (STATIC / "index.html").is_file():
        pytest.fail("dashboard bundle missing: run `npm run build` in dashboard/")
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:  # noqa: BLE001 - the message says how to fix it
            pytest.fail(f"Chromium did not start ({type(e).__name__}): run `python -m playwright install chromium`")
        yield b
        b.close()


def _open(browser):
    """The Debugger page and its (mocked) breakpoint socket. The socket is driven from the test thread: calling
    close/send inside the route_web_socket handler deadlocks the sync API."""
    page = browser.new_page()
    page.add_init_script("localStorage.setItem('cc_auth_token', 'test-token')")
    page.route("**/*", _serve)
    sockets = []
    page.route_web_socket("**/api/breakpoints/ws", lambda ws: sockets.append(ws))
    page.goto(BASE + "/debugger")
    expect(page.get_by_role("heading", name="Debugger")).to_be_visible()
    for _ in range(100):
        if sockets:
            break
        page.wait_for_timeout(50)
    assert [ws.url for ws in sockets] == ["ws://cc.test/api/breakpoints/ws"]  # same origin, no token in the URL
    return page, sockets[0]


@pytest.mark.parametrize("code,text", [(4403, "Your role cannot resume breakpoints"),
                                       (4401, "Live breakpoints need a signed-in session")])
def test_refused_socket_is_explained(browser, code, text):
    page, ws = _open(browser)
    try:
        ws.close(code=code, reason="refused")
        expect(page.get_by_text(text)).to_be_visible()
    finally:
        page.close()


def test_accepted_socket_shows_breakpoint_events(browser):
    hit = {"type": "breakpoint_hit", "breakpoint_id": "bp1", "reason": "pii_detected", "span_id": "abcdef0123456789"}
    page, ws = _open(browser)
    try:
        ws.send(json.dumps(hit))
        expect(page.get_by_text("Breakpoint Hit")).to_be_visible()
        expect(page.get_by_text("Your role cannot resume breakpoints")).to_have_count(0)
        expect(page.get_by_text("Live breakpoints need a signed-in session")).to_have_count(0)
    finally:
        page.close()
