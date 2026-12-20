"""Scope-tree sidebar preferences (scope_prefs_api.py): Rust owns every rule (tested in cc-policy::scope_prefs); these tests prove the thin
route stores the Rust answer in the caller's own preferences, never serves one person's document to another, and is covered by the
access matrix. No Postgres: a local install's tree (Organization > General > Default workspace) is enough to name visible ids."""
from __future__ import annotations

import json

import pytest

fastapi = pytest.importorskip("fastapi")

from context_compiler import scope_prefs_api as sp  # noqa: E402
from context_compiler.dashboard import access, scope, server  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402
from test_password_reset import FakeDB  # noqa: E402

URL = "/api/account/scope-prefs"
EMPTY = {"v": 1, "stars": [], "hidden": [], "order": {}, "page_order": {}, "recent": []}


class DB(FakeDB):
    def local_workspaces_upgrade(self, users):
        return None


@pytest.fixture
def app(monkeypatch):
    FakeDB.audit, FakeDB.fail_audit = [], False
    monkeypatch.setattr(server, "_get_db", lambda dsn: DB())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return server.create_app("")


def test_get_is_the_empty_document_until_something_is_saved(app):
    c = remote_client(app)
    u = make_user(app, "viewer")
    r = c.get(URL, headers=auth(u.token))
    assert r.status_code == 200 and r.json() == EMPTY and r.headers["cache-control"] == "no-store"


def test_put_round_trip_returns_what_get_returns(app):
    c = remote_client(app)
    u = make_user(app, "viewer")
    body = {"v": 1, "stars": ["ws_default"], "hidden": ["p:ws|Runs", "g:admin|Settings"], "order": {}, "page_order": {"Observe": ["Runs", "Cost"]}, "recent": ["ws_default"]}
    r = c.put(URL, headers=auth(u.token), json=body)
    assert r.status_code == 200 and r.json() == body
    assert c.get(URL, headers=auth(u.token)).json() == body
    # stored in the person's own preferences, and not in the Profile page's preference list
    assert json.loads(app.state.users.get_user(u.name).prefs[sp.PREF]) == body
    assert sp.PREF not in c.get("/api/profile", headers=auth(u.token)).json()["preferences"]


def test_put_drops_unknown_ids_keys_and_never_stars_or_hides_the_organization(app):
    c = remote_client(app)
    u = make_user(app, "viewer")
    r = c.put(URL, headers=auth(u.token), json={"stars": ["ghost", "ws_default", "ws_default", "org_default"], "hidden": ["n:ghost", "n:org_default", "bogus", "n:ws_default"],
                                                "recent": ["ghost"], "theme": "x"})
    assert r.status_code == 200
    assert r.json() == {**EMPTY, "stars": ["ws_default"], "hidden": ["n:ws_default"]}


def test_put_413_on_oversize_and_400_on_a_non_object(app):
    c = remote_client(app)
    u = make_user(app, "viewer")
    big = {"stars": [f"ghost-id-{i}" for i in range(4000)]}
    assert c.put(URL, headers=auth(u.token), json=big).status_code == 413
    assert c.put(URL, headers=auth(u.token), json=[1]).status_code == 400
    assert c.get(URL, headers=auth(u.token)).json() == EMPTY  # nothing was stored


def test_one_person_cannot_read_or_overwrite_another_persons_document(app):
    c = remote_client(app)
    a, b = make_user(app, "viewer"), make_user(app, "viewer")
    assert c.put(URL, headers=auth(a.token), json={"stars": ["ws_default"]}).json()["stars"] == ["ws_default"]
    assert c.get(URL, headers=auth(b.token)).json() == EMPTY
    c.put(URL, headers=auth(b.token), json={"recent": ["ws_default"]})
    assert c.get(URL, headers=auth(a.token)).json() == {**EMPTY, "stars": ["ws_default"]}
    # a username in the query or body is ignored: there is no way to name another person
    assert c.get(URL + f"?user={a.name}", headers=auth(b.token)).json()["stars"] == []


def test_unauthenticated_is_401(app):
    c = remote_client(app)
    assert c.get(URL).status_code == 401 and c.put(URL, json={}).status_code == 401


def test_an_api_key_session_reads_the_empty_document_and_cannot_write(monkeypatch):
    key = "k-" + "x" * 30
    monkeypatch.setenv("CC_DASHBOARD_API_KEY", key)
    FakeDB.audit, FakeDB.fail_audit = [], False
    monkeypatch.setattr(server, "_get_db", lambda dsn: DB())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    c = remote_client(server.create_app(""))
    assert c.get(URL, headers=auth(key)).json() == EMPTY
    assert c.put(URL, headers=auth(key), json={"stars": ["ws_default"]}).status_code == 403


def test_the_routes_are_in_the_access_tables_as_read_and_global():
    for m in ("GET", "PUT"):
        assert access.ROUTE_PERMISSIONS[(m, URL)] == "read" and scope.ROUTE_SCOPES[(m, URL)] == scope.GLOBAL
