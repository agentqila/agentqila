"""IdP mapping dry-run preview and drift report (access plan, phase D): the loader against a fake connection (no
Postgres, no IdP tenant: fixture data only), the Rust answers through the core, and the two Account routes."""
from __future__ import annotations

import contextlib
import datetime as dt
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import idp_preview  # noqa: E402
from context_compiler.dashboard import access, scope  # noqa: E402

T0 = dt.datetime(2026, 11, 18, tzinfo=dt.timezone.utc)

PRINCIPALS = [("ann", "Ann", "entra"), ("bob", "Bob", "entra"), ("cy", "Cy", "local"), ("lone", "Lone", "entra")]
GROUPS = ["g_eng", "g_empty", "g_ops"]
MEMBERS = [("ann", "g_eng"), ("bob", "g_eng"), ("bob", "g_ops")]  # (member, group)
WS_MEMBERS = [("ws_1", "ann", "operator", "mapping:g_eng"), ("ws_1", "bob", "viewer", "mapping:g_eng"),
              ("ws_2", "g_ops", "viewer", "admin")]
WORKSPACES = [("ws_1", "One", "active"), ("ws_2", "Two", "active"), ("ws_old", "Old", "archived")]
GROUP_MAPS = [("g_eng", "ws_1", "operator", T0, "root"), ("g_empty", "ws_old", "viewer", T0, "root")]
ROLE_MAPS = [("g_eng", "operator", T0, "root")]
ACCOUNTS = {"ann": {"role": "operator"}, "bob": {"role": "viewer"}, "cy": {"role": "admin"}}
SSO = ["ann", "bob"]


class _Cur:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)


class FakeConn:
    def __init__(self):
        self.writes = 0

    def rollback(self):
        pass

    def execute(self, sql, params=()):
        q = " ".join(sql.split())
        assert not q.startswith(("INSERT", "UPDATE", "DELETE")), "the preview never writes: " + q[:60]
        if "FROM cc_principals WHERE kind = 'user'" in q:
            return _Cur(PRINCIPALS)
        if "FROM cc_principals WHERE kind = 'group'" in q:
            return _Cur([(g,) for g in GROUPS])
        if "FROM cc_group_members" in q:
            return _Cur(MEMBERS)
        if "FROM cc_workspace_members" in q:
            return _Cur([(w, p, r, by) for w, p, r, by in WS_MEMBERS])
        if "FROM cc_sso_accounts" in q:
            return _Cur([(u,) for u in SSO])
        if "FROM cc_workspaces" in q:
            return _Cur(WORKSPACES)
        if "FROM cc_group_mappings" in q:
            return _Cur(GROUP_MAPS)
        if "FROM cc_org_role_mappings" in q:
            return _Cur(ROLE_MAPS)
        raise AssertionError("unexpected statement: " + q[:120])


class _Pool:
    @contextlib.contextmanager
    def connection(self):
        yield FakeConn()


def _app(mode="shared"):
    app = FastAPI()
    app.state.install_mode = mode
    app.state.users = SimpleNamespace(list_users=lambda: [{"username": u, **a} for u, a in ACCOUNTS.items()])
    idp_preview.register_routes(app, lambda: SimpleNamespace(_pool=_Pool()))
    return TestClient(app)


def test_loader_sends_the_stored_facts():
    f = idp_preview.load_facts(FakeConn(), ACCOUNTS)
    by = {p["id"]: p for p in f["people"]}
    assert by["bob"]["groups"] == ["g_eng", "g_ops"]
    assert by["bob"]["account"] == {"role": "viewer", "sso": True}
    assert by["cy"]["account"] == {"role": "admin", "sso": False} and by["lone"]["account"] is None
    assert by["bob"]["group_memberships"] == [{"workspace": "ws_2", "ws_role": "viewer"}]
    assert f["group_sizes"] == {"g_eng": 2, "g_ops": 1}
    assert f["partial"] is False and f["ws_mappings"][0] == {"group": "g_eng", "workspace": "ws_1", "ws_role": "operator"}


def test_preview_route_returns_gain_lose_change_through_the_core():
    c = _app()
    r = c.post("/api/account/identity/mappings/preview",
               json={"role_set": [{"group": "g_eng", "role": "viewer"}],
                     "ws_set": [{"group": "g_ops", "workspace": "ws_2", "ws_role": "admin"}]})
    assert r.status_code == 200, r.text
    j = r.json()
    assert set(j) == {"counts", "rows", "limit", "truncated", "partial", "people_limit"}
    assert j["counts"]["people_affected"] >= 1 and j["partial"] is False
    ann_org = next(x for x in j["rows"] if x["person"] == "ann" and x["node_id"] == "org")
    assert ann_org["kind"] == "change" and ann_org["direction"] == "down"
    assert ann_org["before"]["role"] == "operator" and ann_org["after"]["role"] == "viewer"
    bob_org = next(x for x in j["rows"] if x["person"] == "bob" and x["node_id"] == "org")
    assert bob_org["before"]["role"] == "operator" and bob_org["after"]["role"] == "viewer"
    # Bob already reaches ws_2 as a viewer through g_ops; the new admin mapping is capped to viewer, so no change there
    assert not any(x["person"] == "bob" and x["node_id"] == "ws_2" for x in j["rows"])
    assert all(x["person"] != "cy" for x in j["rows"]), "a hand-made admin account is not changed by mappings"


def test_preview_refuses_bad_edits_and_keeps_reading_only():
    c = _app()
    p = "/api/account/identity/mappings/preview"
    assert c.post(p, json={"role_set": [{"group": "ghost", "role": "admin"}]}).json()["reason"] == "unknown_group"
    assert c.post(p, json={"role_set": [{"group": "g_eng", "role": "root"}]}).status_code == 422
    assert c.post(p, json={"nope": []}).status_code == 422
    assert c.post(p, json={"ws_set": "x"}).status_code == 422
    assert c.post(p, json={"ws_set": [{"group": "g_eng"}] * (idp_preview.MAX_EDITS + 1)}).status_code == 422
    assert c.post(p, content="[]", headers={"content-type": "application/json"}).status_code in (400, 422)
    assert c.post(p, json={}).status_code == 200  # an empty edit is a valid preview


def test_drift_route_lists_findings_with_reason_and_action():
    j = _app().get("/api/account/identity/drift").json()
    kinds = {(r["kind"], r["subject"]) for r in j["rows"]}
    assert ("org_role_stale", "bob") in kinds           # sso account stored viewer, groups map to operator
    assert ("no_mapped_role", "lone") in kinds          # provider-made, no group
    assert ("empty_group", "g_empty") in kinds
    assert ("archived_workspace", "g_empty/ws_old") in kinds
    assert all(r["reason"] and r["action"] for r in j["rows"])
    assert j["counts"]["total"] == len(j["rows"]) and not j["truncated"]
    assert not any(r["subject"] == "ann" for r in j["rows"])
    assert not any(r["subject"] == "cy" for r in j["rows"]), "a local person is not provider-made"


def test_both_routes_404_in_local_mode_and_the_gate_is_org_admin():
    c = _app("local")
    assert c.post("/api/account/identity/mappings/preview", json={}).status_code == 404
    assert c.get("/api/account/identity/drift").status_code == 404
    for route in idp_preview.ROUTES:
        assert access.ROUTE_PERMISSIONS[route] == "users"
        assert scope.ROUTE_SCOPES[route] == scope.ACCOUNT


def test_a_core_failure_is_a_503_not_an_empty_result(monkeypatch):
    monkeypatch.setattr(idp_preview._core, "catalog_effective_access", lambda s: (_ for _ in ()).throw(RuntimeError("x")))
    r = _app().get("/api/account/identity/drift")
    assert r.status_code == 503


def test_full_app_refuses_non_admins_and_local_mode_404(monkeypatch):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import Role
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    monkeypatch.setattr(server, "_get_db", lambda dsn: None)
    app = server.create_app("", bind_host="127.0.0.1")
    c = remote_client(app)
    admin, viewer, operator = (make_user(app, r) for r in (Role.ADMIN, Role.VIEWER, Role.OPERATOR))
    calls = (("GET", "/api/account/identity/drift"), ("POST", "/api/account/identity/mappings/preview"))
    for method, path in calls:
        for u in (viewer, operator):
            assert c.request(method, path, headers=auth(u.token), json={}).status_code == 403, (path, u.name)
        assert c.request(method, path, headers=auth(admin.token), json={}).status_code == 404, path  # local mode
