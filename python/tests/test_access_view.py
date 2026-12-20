"""Effective access of one person (access plan, phase A): the Rust `effective_access` against `decide`, the loader
(fake connection, no Postgres), and the two Account routes (gate, 404s, JSON shape, no secrets)."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import access_view, delegation  # noqa: E402
from context_compiler.dashboard import access, permissions, scope  # noqa: E402

ORG = "org_default"
NODES = [("org_default", None, "Acme"), ("cat_a", "org_default", "Cat A"), ("cat_b", "org_default", "Cat B"),
         ("ns_a", "cat_a", "A1"), ("ns_a2", "cat_a", "A2"), ("ns_b", "cat_b", "B1")]
DEPTS = [("dept_1", "Eng"), ("dept_2", "Ops")]
WORKSPACES = [("ws_1", "One", "dept_1"), ("ws_2", "Two", "dept_2"), ("ws_3", "Three", "dept_1"), ("ws_4", "Four", "")]
GROUPS = {"grp_eng": "Eng-Leads", "grp_an": "Analysts", "grp_ops": "Ops"}
T0 = dt.datetime(2026, 11, 18, tzinfo=dt.timezone.utc)

# persona -> (account {role, sso} | None, group ids, direct grants, direct memberships, group grants,
#             group memberships, delegations, org role mappings of its groups)
PERSONAS = {
    "root": dict(account={"role": "admin", "sso": False}),
    "op": dict(account={"role": "operator", "sso": False}, grants=[("cat_a", "manage")],
               members=[("ws_1", "user", "manual")]),
    "vw": dict(account={"role": "viewer", "sso": False}, groups=["grp_eng", "grp_an"],
               members=[("ws_1", "admin", "mapping:grp_eng")], group_grants=[("ns_a", "read", "grp_an")]),
    "da": dict(account={"role": "viewer", "sso": False}, delegations=[("department_admin", "department", "dept_2")]),
    "aud": dict(account={"role": "operator", "sso": False}, delegations=[("auditor", "org", ORG)]),
    "sso": dict(account={"role": "viewer", "sso": True}, groups=["grp_ops"], role_maps=[("grp_ops", "operator")],
                group_members=[("ws_3", "admin", "grp_ops")]),
    "nobody": dict(account=None),
}


class _Cur:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConn:
    """Answers the statements access_view runs, from one persona's rows."""

    def __init__(self, user: str, extra: dict | None = None):
        self.user, self.p, self.extra = user, PERSONAS.get(user, {}), extra or {}

    def rollback(self):
        pass

    def execute(self, sql, params=()):
        q = " ".join(sql.split())
        p = self.p
        gids = p.get("groups", [])
        if "FROM cc_principals WHERE principal_id" in q:
            return _Cur([("user", "active", self.user.title())] if self.user in PERSONAS or self.extra.get("sp") else [])
        if "FROM cc_group_members" in q:
            return _Cur([(g, GROUPS[g]) for g in gids])
        if "FROM cc_org_role_mappings" in q:
            return _Cur([m for m in p.get("role_maps", [])])
        if "FROM cc_workspace_members" in q and "ANY" in q and "principal_id, workspace_id" in q:
            return _Cur([(sp, ws) for sp, ws in self.extra.get("sp_ws", [])])
        if "FROM cc_workspace_members" in q:
            rows = [(w, r, self.user, by) for w, r, by in p.get("members", [])]
            rows += [(w, r, g, "x") for w, r, g in p.get("group_members", [])]
            return _Cur(rows)
        if "FROM cc_role_assignments" in q:
            return _Cur(list(p.get("custom", [])))  # (role_id, principal, node_kind, node_id, name, level, actions)
        if "FROM cc_catalog_grants" in q:
            rows = [(s, pr, self.user) for s, pr in p.get("grants", [])]
            rows += [(s, pr, g) for s, pr, g in p.get("group_grants", [])]
            return _Cur(rows)
        if "FROM cc_organizations" in q and "SELECT name" in q:
            return _Cur([("Acme",)])
        if "FROM cc_catalog_meta" in q:
            return _Cur([(1,)])
        if "FROM cc_organizations" in q:
            return _Cur([(i, par, n) for i, par, n in NODES if par is None])
        if "UNION ALL" in q:
            return _Cur([(i, par, n) for i, par, n in NODES if par is not None])
        if "FROM cc_workspaces" in q:
            return _Cur(list(WORKSPACES))
        if "FROM cc_departments" in q:
            return _Cur(list(DEPTS))
        if "FROM cc_delegations" in q:
            return _Cur(list(p.get("delegations", [])))
        if "FROM cc_sso_accounts" in q:
            return _Cur([(1,)] if (p.get("account") or {}).get("sso") else [])
        if "FROM cc_service_credentials" in q:
            return _Cur(self.extra.get("creds", []))
        if "MAX(last_used_at)" in q:
            return _Cur(self.extra.get("sp_last", []))
        if "FROM cc_workspace_tokens" in q:
            return _Cur(self.extra.get("tokens", []))
        raise AssertionError("unexpected statement: " + q[:120])


class _UnionFix(FakeConn):
    def execute(self, sql, params=()):
        q = " ".join(sql.split())
        if q.startswith("SELECT org_id, NULL, name FROM cc_organizations UNION ALL"):
            return _Cur(list(NODES))
        return super().execute(sql, params)


def _view(user, **extra):
    c = _UnionFix(user, extra)
    return access_view.view(c, user, account=PERSONAS.get(user, {}).get("account"))


def _by_id(out):
    return {n["id"]: n for n in out["nodes"]}


# --- the equivalence with decide ------------------------------------------------------------------------------------

def _registry_ids():
    return [a["id"] for a in permissions.registry() if not a["open"]]


def _kind(action_id):
    return next(a["kind"] for a in permissions.registry() if a["id"] == action_id)


def _facts_of(user):
    """The persona's role, grants and delegated scopes, from the PERSONAS table (independent of access_view)."""
    p = PERSONAS[user]
    acc = p.get("account")
    maps = [r for _g, r in p.get("role_maps", [])]
    role = "" if acc is None else acc["role"]
    if (acc is None or acc.get("sso")) and maps:
        role = "admin" if "admin" in maps else "operator" if "operator" in maps else "viewer"
    grants = [{"scope": s, "privilege": pr} for s, pr in p.get("grants", [])] + \
             [{"scope": s, "privilege": pr} for s, pr, _g in p.get("group_grants", [])]
    members = [(w, r) for w, r, _by in p.get("members", [])] + [(w, r) for w, r, _g in p.get("group_members", [])]
    scopes = {"department_admin": [s for r, k, s in p.get("delegations", []) if r == "department_admin"],
              "application_owner": [],
              "auditor": {"org": any(r == "auditor" and k == "org" for r, k, _s in p.get("delegations", [])),
                          "departments": [s for r, k, s in p.get("delegations", []) if r == "auditor" and k == "department"]},
              # a workspace role is capped by the org role (admin: any; operator: at most operator; else viewer)
              "workspace_admin": [w for w, r in members if r == "admin" and role == "admin"]}
    return role, grants, members, scopes


def _expect_registry(role, grants, action_id, resource):
    nodes = [{"id": i, "parent": par, "name": n} for i, par, n in NODES]
    out = permissions.decide({"sub": "x", "role": role, "grants": grants}, action_id, resource=resource, nodes=nodes)
    return out.get("allowed") is True


def _expect_delegated(role, scopes, action_label, lineage):
    action, _, target = action_label.partition(":")
    actor = {"sub": "x", "role": role, "org_id": ORG, "scopes": scopes}
    return delegation.decide(actor, action, lineage, target)["allowed"]


def _delegated_labels():
    out = []
    for a in delegation.core_op("delegated_actions")["actions"]:
        if a["id"] in ("delegated.grant", "delegated.revoke"):
            out += [f"{a['id']}:{t}" for t in ("department_admin", "auditor", "workspace_admin", "application_owner")]
        else:
            out.append(a["id"])
    return out


def test_effective_access_allowed_actions_equal_decide_on_every_sampled_triple():
    ws_dept = {w: d for w, _n, d in WORKSPACES}
    triples = 0
    for user in PERSONAS:
        out = _view(user)
        role, grants, members, scopes = _facts_of(user)
        mine = {w for w, _r in members}
        for n in out["nodes"]:
            listed = set(n["actions"])
            if n["kind"] == "namespace":
                for aid in _registry_ids():
                    if _kind(aid) == "dashboard":
                        continue
                    want = _expect_registry(role, grants, aid, {"id": n["id"]})
                    assert (aid in listed) == want, (user, n["id"], aid)
                    triples += 1
            elif n["kind"] == "org":
                for aid in _registry_ids():
                    if aid.startswith("delegated."):
                        continue
                    res = {} if _kind(aid) == "dashboard" else {"id": ORG}
                    want = _expect_registry(role, grants, aid, res or None)
                    assert (aid in listed) == want, (user, "org", aid)
                    triples += 1
                for label in _delegated_labels():
                    want = _expect_delegated(role, scopes, label, {"org_id": ORG})
                    assert (label in listed) == want, (user, "org", label)
                    triples += 1
            elif n["kind"] in ("department", "workspace"):
                dept = n["id"] if n["kind"] == "department" else ws_dept[n["id"]]
                lin = {"org_id": ORG, "department_id": dept, "workspace_id": n["id"] if n["kind"] == "workspace" else ""}
                for label in _delegated_labels():
                    want = _expect_delegated(role, scopes, label, lin)
                    assert (label in listed) == want, (user, n["id"], label)
                    triples += 1
                if n["kind"] == "workspace":
                    reach = role == "admin" or dept in scopes["department_admin"] or n["id"] in mine
                    for aid in _registry_ids():
                        if _kind(aid) != "dashboard" or aid.startswith("delegated."):
                            continue
                        want = reach and _expect_registry(role, grants, aid, None)
                        assert (aid in listed) == want, (user, n["id"], aid)
                        triples += 1
    assert triples >= 50, triples


def test_roles_and_sources_name_where_each_role_comes_from():
    root = _by_id(_view("root"))
    assert root["org_default"]["source"] == "manual"
    assert {root[i]["source"] for i in ("dept_1", "dept_2", "ws_1", "ws_4", "ns_a")} == {"org-admin"}
    vw = _by_id(_view("vw"))
    # stored admin through a group, but the org role is viewer: capped, and the node says so
    assert (vw["ws_1"]["role"], vw["ws_1"]["source"], vw["ws_1"]["capped"]) == ("viewer", "group:Eng-Leads", True)
    assert vw["ws_1"]["via"][0]["stored_role"] == "admin"
    assert (vw["ns_a"]["role"], vw["ns_a"]["source"], vw["ns_a"]["granted_on"]) == ("read", "group:Analysts", "ns_a")
    assert "dept_1" not in vw and "ws_2" not in vw and "ns_b" not in vw
    da = _by_id(_view("da"))
    assert (da["dept_2"]["role"], da["dept_2"]["source"]) == ("department_admin", "delegation")
    assert (da["ws_2"]["role"], da["ws_2"]["source"]) == ("department_admin", "delegation")
    assert "ws_1" not in da
    op = _by_id(_view("op"))
    assert (op["ns_a"]["role"], op["ns_a"]["source"], op["ns_a"]["capped"]) == ("content", "manual", True)
    assert (op["ws_1"]["role"], op["ws_1"]["source"]) == ("operator", "manual"), "the stored `user` reads as operator"
    assert "capped" not in op["ws_1"]
    sso = _view("sso")
    assert sso["org_role"]["role"] == "operator" and _by_id(sso)["org_default"]["source"] == "group:Ops"
    assert (_by_id(sso)["ws_3"]["role"], _by_id(sso)["ws_3"]["source"]) == ("operator", "group:Ops")  # admin capped to the operator org role
    assert [n["id"] for n in _view("nobody")["nodes"]] == []


def test_content_is_never_listed_through_delegation():
    for user in PERSONAS:
        for n in _view(user)["nodes"]:
            assert "delegated.content.read" not in n["actions"]


def test_unknown_principal_is_none():
    assert access_view.view(_UnionFix("ghost"), "ghost") is None


# --- credentials ----------------------------------------------------------------------------------------------------

def test_credentials_list_owner_scope_expiry_and_last_use_and_no_secret():
    exp = T0 + dt.timedelta(days=30)
    extra = {
        "creds": [("ccsp_00000000000000aa", "sp_ci", "ci-pipeline", "op", T0)],
        "sp_ws": [("sp_ci", "ws_1"), ("sp_ci", "ws_3")], "sp_last": [("sp_ci", T0)],
        "tokens": [("aaaaaaaaaaaaaaaa", "workspace_token", "laptop", "op", "ws_1", exp, T0),
                   ("bbbbbbbbbbbbbbbb", "workspace_token", "cc login", "op", "ws_1", exp, None),
                   ("cccccccccccccccc", "gateway_key", "gw", "sp_ci", "ws_3", exp, None),
                   ("dddddddddddddddd", "workspace_token", "old", "op", "ws_1", T0 - dt.timedelta(days=1), None)]}
    out = _view("op", **extra)
    cr = {c["id"]: c for c in out["credentials"]}
    assert set(cr) == {"ccsp_00000000000000aa", "aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb", "cccccccccccccccc", "dddddddddddddddd"}
    sp = cr["ccsp_00000000000000aa"]
    assert (sp["kind"], sp["label"], sp["owner"], sp["scope"], sp["expires_at"]) == (
        "service_principal", "ci-pipeline", "op", "workspaces: ws_1, ws_3", None)
    assert sp["last_used_at"] == T0.isoformat()
    assert (cr["aaaaaaaaaaaaaaaa"]["kind"], cr["aaaaaaaaaaaaaaaa"]["scope"], cr["aaaaaaaaaaaaaaaa"]["owner"]) == (
        "workspace_token", "workspace: ws_1", "op")
    assert cr["aaaaaaaaaaaaaaaa"]["expires_at"] == exp.isoformat() and cr["aaaaaaaaaaaaaaaa"]["last_used_at"] == T0.isoformat()
    assert cr["bbbbbbbbbbbbbbbb"]["kind"] == "device_login" and cr["cccccccccccccccc"]["kind"] == "api_key"
    assert cr["dddddddddddddddd"]["status"] == "expired"
    for c in out["credentials"]:
        assert set(c) == {"kind", "id", "label", "owner", "scope", "expires_at", "last_used_at", "status"}
    text = json.dumps(out)
    for word in ("hash", "secret", "prefix", "token_hash"):
        assert word not in text


# --- routes ---------------------------------------------------------------------------------------------------------

class _Pool:
    def __init__(self, user_for):
        self.user_for = user_for

    @contextlib.contextmanager
    def connection(self):
        yield _UnionFix(self.user_for["u"])


def _app(mode, user="op"):
    app = FastAPI()
    app.state.install_mode = mode
    users = {n: SimpleNamespace(role=p["account"]["role"]) for n, p in PERSONAS.items() if p.get("account")}
    app.state.users = SimpleNamespace(get_user=lambda n: users.get(n))
    holder = {"u": user}
    db = SimpleNamespace(_pool=_Pool(holder))
    access_view.register_routes(app, lambda: db)

    def get(path):
        holder["u"] = path.split("/")[4] if "/users/" in path else user
        return TestClient(app).get(path)
    return get


def test_access_route_shape_and_unknown_user_404():
    get = _app("shared")
    r = get("/api/account/users/op/access")
    assert r.status_code == 200, r.text
    j = r.json()
    assert set(j) == {"user", "name", "kind", "status", "org_role", "mode", "nodes", "groups", "credentials"}
    assert j["org_role"] == {"role": "operator", "source": "manual", "managed": False}
    assert set(j["nodes"][0]) >= {"kind", "id", "name", "parent", "role", "source", "via", "actions"}
    assert get("/api/account/users/ghost/access").status_code == 404
    assert get("/api/account/users/bad%20id/access").status_code == 404


def test_both_routes_404_in_local_mode():
    get = _app("local")
    assert get("/api/account/users/op/access").status_code == 404
    assert get("/api/account/roles").status_code == 404


def test_roles_route_is_the_rust_registry_matrix():
    j = _app("shared")("/api/account/roles").json()
    roles = {r["role"]: r for r in j["roles"]}
    assert set(roles) == {"admin", "operator", "viewer", "pusher", "custodian"}
    for role, r in roles.items():
        assert r["permissions"] == sorted(permissions.permissions_for(role), key=r["permissions"].index) or \
            set(r["permissions"]) == set(permissions.permissions_for(role)), role
    assert "config" in roles["admin"]["permissions"] and "config" not in roles["viewer"]["permissions"]
    assert {a["id"] for a in j["actions"]} == {a["id"] for a in permissions.registry()}
    assert j["delegated_roles"] and j["delegated_actions"]


def test_gate_is_org_admin_only():
    for route in (("GET", "/api/account/users/{user_id}/access"), ("GET", "/api/account/roles")):
        assert access.ROUTE_PERMISSIONS[route] == "users"
        assert scope.ROUTE_SCOPES[route] == scope.ACCOUNT
    # `users` is held by the admin ceiling only
    assert permissions.allowed("admin", "users")
    for role in ("operator", "viewer", "pusher", "custodian"):
        assert not permissions.allowed(role, "users"), role
    # and the account scope refuses a non-admin in shared mode
    for role in ("operator", "viewer"):
        out = scope.check_workspace_class(None, {"role": role}, {"role": role}, scope.ACCOUNT, None)
        assert out is not None and out.status_code == 403
    assert scope.check_workspace_class(None, {"role": "admin"}, {"role": "admin"}, scope.ACCOUNT, None) is None


def test_full_app_refuses_non_admins_and_local_mode_404(monkeypatch):
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import Role
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    monkeypatch.setenv("CC_LOCAL_WORKSPACES", "off")  # with workspaces on, a local install has these routes (test_local_workspaces_pg)
    monkeypatch.setattr(server, "_get_db", lambda dsn: None)
    app = server.create_app("", bind_host="127.0.0.1")
    c = remote_client(app)
    admin, viewer, operator = (make_user(app, r) for r in (Role.ADMIN, Role.VIEWER, Role.OPERATOR))
    for path in ("/api/account/users/someone/access", "/api/account/roles"):
        for u in (viewer, operator):
            assert c.get(path, headers=auth(u.token)).status_code == 403, (path, u.name)
        assert c.get(path, headers=auth(admin.token)).status_code == 404, path  # local mode: no Account console


def test_registry_kind_is_lowercase_as_the_matrix_grouping_assumes():
    """dashboard/src/ds/accessView.js groups actions by these exact kind strings."""
    kinds = {a["kind"] for a in access_view.role_matrix()["actions"]}
    assert kinds <= {"dashboard", "org", "namespace"} and {"dashboard", "namespace"} <= kinds, kinds
