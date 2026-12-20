"""Access plan phase C: custom roles and the namespace-admin template. The rules are Rust's (`cc_catalog::custom_roles`,
decide, delegated, effective_access, through `_core`); the routes carry rows to them. No Postgres: the store row
functions the routes call are replaced by an in-memory model; `facts_for` runs on a scripted connection."""
from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import access_view, catalog_store, custom_role_store as store, custom_roles_api, rls  # noqa: E402
from context_compiler.dashboard import access, scope  # noqa: E402

RID = "crole_0123456789abcdef"

# --- the Rust rules through the wrapper ---------------------------------------------------------------------------------


def _role(**kw):
    return {"id": RID, "name": "Security reviewer", "description": "", "level": "org", "actions": ["read", "audit"], **kw}


def test_content_actions_are_never_in_a_role():
    for a in ("content", "write", "export", "restore", "content.view", "run.debug.list_content", "delegated.content.read"):
        got = store.validate(_role(actions=["read", a]), [])
        assert (got["allowed"], got["reason"], got["action"]) == (False, "content_action", a)


def test_unknown_level_reserved_and_taken_names():
    assert store.validate(_role(actions=["nope"]), [])["reason"] == "unknown_action"
    assert store.validate(_role(level="namespace", actions=["read"]), [])["reason"] == "above_level"
    assert store.validate(_role(name="Namespace admin"), [])["reason"] == "reserved_name"
    assert store.validate(_role(id="admin"), [])["reason"] == "builtin_immutable"
    assert store.validate(_role(), [{"id": "crole_ffffffffffffffff", "name": "security reviewer"}])["reason"] == "name_taken"
    ok = store.validate(_role(actions=["audit", "read"]), [])
    assert ok["allowed"] and ok["role"]["actions"] == ["read", "audit"] and ok["role"]["slug"] == "security_reviewer"


def test_the_catalog_offers_actions_with_a_reason_when_not_allowed():
    c = store.catalog()
    acts = {a["id"]: a for a in c["actions"]}
    assert acts["content"]["eligible"] is False and acts["content"]["reason"] == "content_action"
    assert acts["read"]["eligible"] is True and acts["read"]["summary"]
    assert any(b["id"] == "namespace_admin" and b["assignable"] for b in c["builtin"])
    assert c["levels"] == ["org", "department", "workspace", "namespace"]


def test_assignment_and_delete_checks():
    assert store.assign_check(RID, "namespace", "namespace", "user")["allowed"]
    assert store.assign_check(RID, "namespace", "org", "user")["reason"] == "level_mismatch"
    assert store.assign_check("namespace_admin", "namespace", "namespace", "group")["allowed"]
    assert store.assign_check("auditor", "org", "org", "user")["reason"] == "builtin_not_assignable"
    assert store.delete_check(RID, 3)["reason"] == "role_in_use"
    assert store.delete_check("viewer", 0)["reason"] == "builtin_immutable"
    assert store.delete_check(RID, 0)["allowed"]


# --- decide and effective access honour an assignment ---------------------------------------------------------------

def _decide(subject, action, resource=None):
    from context_compiler import _core
    req = {"op": "decide", "subject": subject, "action": action, "resource": resource or {}, "context": {"mode": "shared"}}
    return json.loads(_core.catalog_decide(json.dumps(req)))


def test_decide_unions_the_assignment_under_the_ceiling():
    nodes = [{"id": "org_default", "name": "o"}, {"id": "cat_a", "parent": "org_default", "name": "a"},
             {"id": "ns_a", "parent": "cat_a", "name": "a"}]
    role = {"role": RID, "name": "Debugger", "level": "namespace", "node": "ns_a",
            "actions": ["run.debug.list", "run.debug.control"]}
    viewer = {"role": "viewer", "custom": [role]}
    got = _decide(viewer, "run.debug.list", {"id": "ns_a"} | {"lineage": ["ns_a", "cat_a", "org_default"]})
    assert (got["allowed"], got["reason"]) == (True, "custom_role")
    assert not _decide(viewer, "run.debug.control", {"id": "ns_a", "lineage": ["ns_a", "cat_a", "org_default"]})["allowed"]
    assert not _decide(viewer, "run.debug.list", {"id": "ns_b", "lineage": ["ns_b", "cat_a", "org_default"]})["allowed"]
    assert nodes  # the hierarchy shape the host would send


def test_the_namespace_admin_template_is_capped_like_a_grant():
    tmpl = {"role": "namespace_admin", "name": "Namespace admin", "level": "namespace", "node": "ns_a"}
    res = {"id": "ns_a", "lineage": ["ns_a", "cat_a", "org_default"]}
    assert _decide({"role": "admin", "custom": [tmpl]}, "run.debug.control", res)["allowed"]
    assert _decide({"role": "operator", "custom": [tmpl]}, "run.debug.list", res)["allowed"]
    assert not _decide({"role": "operator", "custom": [tmpl]}, "run.debug.control", res)["allowed"]


def test_effective_access_names_the_custom_source():
    facts = {"op": "effective_access", "sub": "priya", "org": {"id": "org_default", "name": "Acme"}, "org_role": "viewer",
             "nodes": [{"id": "org_default", "name": "Acme"}, {"id": "cat_a", "parent": "org_default", "name": "a"},
                       {"id": "ns_a", "parent": "cat_a", "name": "a"}],
             "workspaces": [{"id": "ws_1", "name": "One"}],
             "custom_roles": [
                 {"role": RID, "name": "Debugger", "level": "namespace", "node": "ns_a", "actions": ["run.debug.list"], "via": "manual"},
                 {"role": RID, "name": "Ws reader", "level": "workspace", "node": "ws_1",
                  "actions": ["delegated.workspace.view", "content"], "via": "group:Eng"}]}
    out = access_view._call(facts)
    by = {n["id"]: n for n in out["nodes"]}
    assert by["ns_a"]["source"] == "custom:Debugger" and "run.debug.list" in by["ns_a"]["actions"]
    assert by["ws_1"]["source"] == "custom:Ws reader"
    assert "delegated.workspace.view" in by["ws_1"]["actions"] and "content" not in by["ws_1"]["actions"]


# --- rows ---------------------------------------------------------------------------------------------------------------

class _Cur:
    def __init__(self, rows=()):
        self._rows = list(rows)

    def fetchall(self):
        return list(self._rows)


def test_facts_for_names_the_group_and_skips_a_deleted_role():
    class C:
        def execute(self, sql, params=()):
            assert "cc_role_assignments" in sql and params[1] == ["priya", "grp_a"]
            return _Cur([(RID, "priya", "namespace", "ns_a", "Debugger", "namespace", ["run.debug.list"]),
                         (RID, "grp_a", "workspace", "ws_1", "Ws", "workspace", json.dumps(["read"])),
                         ("crole_00000000000000aa", "priya", "org", "org_default", None, None, None),
                         ("namespace_admin", "priya", "namespace", "ns_b", None, None, None)])
    got = store.facts_for(C(), "org_default", "priya", {"grp_a": "Analysts"})
    assert [(g["role"], g["via"], g["actions"]) for g in got] == [
        (RID, "manual", ["run.debug.list"]), (RID, "group:Analysts", ["read"]), ("namespace_admin", "manual", [])]
    assert got[2]["name"] == "Namespace admin" and got[2]["level"] == "namespace"


def test_the_migration_is_additive_in_ensure_schema_and_classified_by_org():
    sql = store.SCHEMA
    assert "CREATE TABLE IF NOT EXISTS cc_custom_roles" in sql and "CREATE TABLE IF NOT EXISTS cc_role_assignments" in sql
    assert "DROP" not in sql and "DELETE" not in sql and "ALTER" not in sql
    assert rls.TENANCY["cc_custom_roles"] == "org" and rls.TENANCY["cc_role_assignments"] == "org"

    class Rec:
        def __init__(self):
            self.sql = []

        def execute(self, q, params=()):
            self.sql.append(q)
            return SimpleNamespace(fetchone=lambda: (None,), fetchall=lambda: [], rowcount=0)

    c = Rec()
    try:
        catalog_store.ensure_schema(c)
    except Exception:  # noqa: BLE001 - later steps may need a real connection; ours runs before them
        pass
    assert store.SCHEMA in c.sql


# --- the routes ---------------------------------------------------------------------------------------------------------

class Model:
    def __init__(self):
        self.roles = {}      # id -> row
        self.assign = {}     # id -> row
        self.events = []
        self.audit_fails = False
        self.principals = {"priya": "user", "grp_a": "group", "agent1": "agent"}
        self.nodes = {("org", "org_default"), ("department", "dept_1"), ("workspace", "ws_1"), ("namespace", "ns_a")}
        self.n = 0


@pytest.fixture()
def env(monkeypatch):
    m = Model()

    class Conn:
        def execute(self, sql, params=()):  # the epoch bump asks whether the workspace tables exist: not in this model
            return SimpleNamespace(fetchone=lambda: (None,), fetchall=lambda: [])

        def commit(self):
            m.events.append(("commit",))

        def rollback(self):
            pass

    class Pool:
        @contextlib.contextmanager
        def connection(self):
            yield Conn()

    def view(r):
        return {**r, "assignments": sum(1 for a in m.assign.values() if a["role_id"] == r["id"])}

    def insert_role(c, org, role, actor):
        m.events.append(("insert", role["id"]))
        m.roles[role["id"]] = {**role, "version": 1, "created_by": actor, "updated_by": actor}

    def update_role(c, org, role, actor):
        m.events.append(("update", role["id"]))
        m.roles[role["id"]] = {**m.roles[role["id"]], **role}
        return True

    def delete_role(c, org, rid):
        m.events.append(("delete", rid))
        return m.roles.pop(rid, None) is not None

    def add(c, org, rid, who, kind, node, actor):
        if any((a["role_id"], a["principal_id"], a["node_kind"], a["node_id"]) == (rid, who, kind, node) for a in m.assign.values()):
            return None
        m.n += 1
        aid = f"asg_{m.n:024x}"
        m.events.append(("add", aid))
        m.assign[aid] = {"id": aid, "role_id": rid, "principal_id": who, "node_kind": kind, "node_id": node}
        return aid

    def remove(c, org, aid):
        m.events.append(("remove", aid))
        return m.assign.pop(aid, None) is not None

    # role-based views: the lockout world reads rows; here the org always has its built-in admin
    monkeypatch.setattr(store, "org_world", lambda c, o, admins, **kw: {"org": [{"id": "root", "org_admin": True}]})
    monkeypatch.setattr(store, "list_roles", lambda c, o: [view(r) for r in m.roles.values()])
    monkeypatch.setattr(store, "get_role", lambda c, o, i: view(m.roles[i]) if i in m.roles else None)
    monkeypatch.setattr(store, "role_names", lambda c, o: [{"id": r["id"], "name": r["name"]} for r in m.roles.values()])
    monkeypatch.setattr(store, "insert_role", insert_role)
    monkeypatch.setattr(store, "update_role", update_role)
    monkeypatch.setattr(store, "delete_role", delete_role)
    monkeypatch.setattr(store, "assignment_count", lambda c, o, i: sum(1 for a in m.assign.values() if a["role_id"] == i))
    monkeypatch.setattr(store, "principal_kind", lambda c, p: m.principals.get(p))
    monkeypatch.setattr(store, "node_exists", lambda c, o, k, n: (k, n) in m.nodes)
    monkeypatch.setattr(store, "add_assignment", add)
    monkeypatch.setattr(store, "remove_assignment", remove)
    monkeypatch.setattr(store, "get_assignment", lambda c, o, a: m.assign.get(a))
    monkeypatch.setattr(store, "list_assignments", lambda c, o, **kw: [
        a for a in m.assign.values() if all(a.get(k) == v for k, v in kw.items() if v is not None)])
    monkeypatch.setattr(custom_roles_api, "_principal_dict", lambda: {"sub": "root", "role": "admin"})

    async def strict(actor, action, resource, request, detail=""):
        if m.audit_fails:
            raise RuntimeError("audit down")
        m.events.append(("audit", action, detail))

    async def lax(actor, action, resource, request, detail=""):
        m.events.append(("audit-after", action))

    app = FastAPI()
    app.state.install_mode = "shared"
    custom_roles_api.register_routes(app, lambda: SimpleNamespace(_pool=Pool(), read_only=False), lax, strict_audit=strict)
    return m, TestClient(app)


BODY = {"name": "Security reviewer", "description": "Reads audit", "level": "org", "actions": ["audit", "read"]}


def _create(c, **kw):
    return c.post("/api/account/custom-roles", json={**BODY, **kw})


def test_create_lists_and_audits_before_the_write(env):
    m, c = env
    r = _create(c)
    assert r.status_code == 201, r.text
    role = r.json()["role"]
    assert role["id"].startswith("crole_") and role["actions"] == ["read", "audit"] and role["assignments"] == 0
    kinds = [e[0] for e in m.events]
    assert kinds.index("audit") < kinds.index("insert") and m.events[0][1] == "custom_role_change"
    got = c.get("/api/account/custom-roles").json()
    assert [r["name"] for r in got["roles"]] == ["Security reviewer"]
    assert {"builtin", "actions", "levels"} <= set(got)
    assert next(a for a in got["actions"] if a["id"] == "content")["eligible"] is False


def test_refusals_change_nothing(env):
    m, c = env
    assert _create(c, actions=["read", "content"]).status_code == 422
    r = _create(c, actions=["read", "content"]).json()
    assert (r["reason"], r["action"]) == ("content_action", "content")
    assert _create(c, name="Admin").json()["reason"] == "reserved_name"
    assert _create(c, level="namespace").json()["reason"] == "above_level"
    assert _create(c, level="galaxy").json()["reason"] == "invalid_level"
    assert c.post("/api/account/custom-roles", json={**BODY, "extra": 1}).status_code == 400
    assert c.post("/api/account/custom-roles", json={"name": "x"}).status_code == 400
    assert not [e for e in m.events if e[0] in ("insert", "audit")]
    assert _create(c).status_code == 201
    r = _create(c)
    assert (r.status_code, r.json()["reason"]) == (409, "name_taken")


def test_without_an_audit_row_nothing_changes(env):
    m, c = env
    m.audit_fails = True
    r = _create(c)
    assert r.status_code == 503 and r.json()["error"] == "audit_unavailable"
    assert not m.roles


def test_update_and_level_lock(env):
    m, c = env
    rid = _create(c).json()["role"]["id"]
    r = c.put(f"/api/account/custom-roles/{rid}", json={**BODY, "name": "Security lead", "actions": ["read"]})
    assert r.status_code == 200 and r.json()["role"]["name"] == "Security lead"
    assert c.put("/api/account/custom-roles/crole_ffffffffffffffff", json=BODY).status_code == 404
    assert c.put("/api/account/custom-roles/admin", json=BODY).status_code == 403, "built-in roles are immutable"
    assert c.post("/api/account/role-assignments", json={
        "role_id": rid, "principal_id": "priya", "node_kind": "org", "node_id": "org_default"}).status_code == 201
    r = c.put(f"/api/account/custom-roles/{rid}", json={**BODY, "level": "workspace", "actions": ["read"]})
    assert (r.status_code, r.json()["reason"]) == (409, "level_locked")


def test_a_role_in_use_cannot_be_deleted(env):
    m, c = env
    rid = _create(c).json()["role"]["id"]
    aid = c.post("/api/account/role-assignments", json={
        "role_id": rid, "principal_id": "grp_a", "node_kind": "org", "node_id": "org_default"}).json()["assignment"]["id"]
    r = c.delete(f"/api/account/custom-roles/{rid}")
    assert (r.status_code, r.json()["reason"]) == (409, "role_in_use")
    assert rid in m.roles
    assert c.delete(f"/api/account/role-assignments/{aid}").status_code == 200
    assert c.delete(f"/api/account/custom-roles/{rid}").status_code == 200 and rid not in m.roles
    assert c.delete("/api/account/custom-roles/viewer").status_code == 403
    assert c.delete(f"/api/account/custom-roles/{rid}").status_code == 404
    assert ("audit", "role_assignment_change") in [e[:2] for e in m.events]


def test_assignment_follows_level_principal_and_node(env):
    m, c = env
    rid = _create(c, level="workspace", actions=["read"]).json()["role"]["id"]
    post = lambda **kw: c.post("/api/account/role-assignments", json={
        "role_id": rid, "principal_id": "priya", "node_kind": "workspace", "node_id": "ws_1", **kw})  # noqa: E731
    assert post(node_kind="org", node_id="org_default").json()["reason"] == "level_mismatch"
    assert post(principal_id="nobody").json()["error"] == "unknown_principal"
    assert post(principal_id="agent1").json()["reason"] == "principal_kind"
    assert post(node_id="ws_zz").json()["error"] == "unknown_node"
    assert c.post("/api/account/role-assignments", json={"role_id": "crole_ffffffffffffffff", "principal_id": "priya",
                                                         "node_kind": "workspace", "node_id": "ws_1"}).json()["error"] == "unknown_role"
    assert c.post("/api/account/role-assignments", json={"role_id": "admin", "principal_id": "priya",
                                                         "node_kind": "org", "node_id": "org_default"}).status_code == 400
    assert not m.assign
    assert post().status_code == 201
    assert post().status_code == 409
    got = c.get("/api/account/role-assignments", params={"role_id": rid}).json()["assignments"]
    assert len(got) == 1 and got[0]["principal_id"] == "priya"
    assert c.get("/api/account/role-assignments", params={"principal_id": "bad id"}).status_code == 400


def test_the_namespace_admin_template_assigns_at_a_namespace_only(env):
    m, c = env
    post = lambda kind, node: c.post("/api/account/role-assignments", json={  # noqa: E731
        "role_id": "namespace_admin", "principal_id": "grp_a", "node_kind": kind, "node_id": node})
    assert post("org", "org_default").json()["reason"] == "level_mismatch"
    assert post("namespace", "ns_a").status_code == 201


def test_assignment_without_an_audit_row_changes_nothing(env):
    m, c = env
    m.audit_fails = True
    r = c.post("/api/account/role-assignments", json={"role_id": "namespace_admin", "principal_id": "priya",
                                                      "node_kind": "namespace", "node_id": "ns_a"})
    assert r.status_code == 503 and not m.assign


def test_local_mode_answers_404(env):
    m, c = env
    c.app.state.install_mode = "local"
    assert c.get("/api/account/custom-roles").status_code == 404
    assert c.get("/api/account/role-assignments").status_code == 404
    assert _create(c).status_code == 404


# --- the gates ---------------------------------------------------------------------------------------------------------

def test_every_route_is_org_admin_only():
    for method, path in custom_roles_api.ROUTES:
        assert access.ROUTE_PERMISSIONS[(method, path)] == "users", (method, path)
        assert scope.ROUTE_SCOPES[(method, path)] == scope.ACCOUNT, (method, path)
    for role in ("operator", "viewer"):
        out = scope.check_workspace_class(None, {"role": role}, {"role": role}, scope.ACCOUNT, None)
        assert out is not None and out.status_code == 403
