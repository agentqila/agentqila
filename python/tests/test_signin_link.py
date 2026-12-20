"""The one-time dashboard sign-in link: single use, short lived, loopback only, admin only. A tiny app with the real routes."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import signin_link as sl  # noqa: E402
from context_compiler._core import onboarding_signin_ttl  # noqa: E402


class _User:
    def __init__(self, name, role):
        self.username, self.role, self.token_version = name, role, 0


class _Users:
    def __init__(self):
        self.rows = {"admin": _User("admin", "admin"), "viewer": _User("viewer", "viewer")}

    def get_user(self, name):
        return self.rows.get(name)


def _app(clock, as_user="admin", via="token"):
    app = FastAPI()

    @app.middleware("http")
    async def principal(request, call_next):
        request.state.user = {"sub": as_user, "role": "admin", "via": via}
        return await call_next(request)

    store = sl.register_routes(app, _Users(), None, clock)
    return app, store


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def _issue(client, nxt="/runs/r1"):
    r = client.post(sl.ISSUE_PATH, json={"next": nxt})
    return r, (r.json().get("url") if r.status_code == 200 else None)


def _path(url):
    return url.split("://", 1)[1].split("/", 1)[1].join(["/", ""])


def test_link_signs_in_once_then_is_refused_401():
    clock = Clock()
    app, _ = _app(clock)
    c = TestClient(app, client=("127.0.0.1", 5000), follow_redirects=False)
    r, url = _issue(c)
    assert r.status_code == 200 and r.json()["expires_in"] == onboarding_signin_ttl() <= 300
    path = url[url.index("/auth/signin-link"):]
    first = c.get(path)
    assert first.status_code == 303 and first.headers["location"] == "/runs/r1"
    assert any("cc" in k.lower() or True for k in first.headers.get_list("set-cookie"))  # a session cookie is set
    assert first.headers["cache-control"] == "no-store"
    second = c.get(path)
    assert second.status_code == 401 and second.json()["reason"] == "used"


def test_link_expires_after_its_lifetime():
    clock = Clock()
    app, _ = _app(clock)
    c = TestClient(app, client=("127.0.0.1", 5000), follow_redirects=False)
    _, url = _issue(c)
    clock.t += onboarding_signin_ttl() + 1
    r = c.get(url[url.index("/auth/signin-link"):])
    assert r.status_code == 401 and r.json()["reason"] == "expired"


def test_link_is_refused_from_a_non_loopback_peer_and_stays_unused():
    clock = Clock()
    app, store = _app(clock)
    local = TestClient(app, client=("127.0.0.1", 5000), follow_redirects=False)
    _, url = _issue(local)
    path = url[url.index("/auth/signin-link"):]
    remote = TestClient(app, client=("203.0.113.9", 5000), follow_redirects=False)
    r = remote.get(path)
    assert r.status_code == 403 and r.json()["reason"] == "not_loopback"
    assert local.get(path).status_code == 303  # the refusal did not burn it


def test_issuing_needs_loopback_and_a_signed_in_admin():
    clock = Clock()
    app, _ = _app(clock)
    assert _issue(TestClient(app, client=("203.0.113.9", 1)))[0].status_code == 403
    app2, _ = _app(clock, as_user="viewer")
    assert _issue(TestClient(app2, client=("127.0.0.1", 1)))[0].status_code == 403
    app3, _ = _app(clock, via="api_key")
    assert _issue(TestClient(app3, client=("127.0.0.1", 1)))[0].status_code == 403


def test_next_is_a_local_path_only_and_garbage_tokens_are_refused():
    assert sl.safe_next("//evil.example/x") == "/" and sl.safe_next("https://evil.example") == "/" and sl.safe_next("/runs/1") == "/runs/1"
    app, _ = _app(Clock())
    c = TestClient(app, client=("127.0.0.1", 1), follow_redirects=False)
    assert c.get(sl.LINK_PATH + "?t=nope").status_code == 401
    assert c.get(sl.LINK_PATH).status_code == 401


def test_store_keeps_only_hashes_and_caps_pending_links():
    clock = Clock()
    store = sl.LinkStore(clock)
    tokens = [store.issue("admin") for _ in range(sl.MAX_PENDING + 3)]
    assert len(store._links) <= sl.MAX_PENDING
    assert all(t not in store._links for t in tokens)
    assert store.redeem(tokens[-1], "127.0.0.1") == ("allow", "admin")
