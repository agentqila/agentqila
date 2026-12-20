"""Access plan phase B: workspace roles admin|operator|viewer capped by the org role, last-admin protection, ownership
transfer and workspace delete. The decisions are Rust's (`cc_catalog::ws_roles`, through `_core`); the routes carry
facts to it and apply its answer. No Postgres: the store functions the routes call are replaced by an in-memory model,
and `delete_workspace` runs against a scripted connection."""
from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import access_view, catalog_store, identity, workspace_api, ws_roles  # noqa: E402
from context_compiler import workspace_store as ws_store  # noqa: E402
from context_compiler.dashboard import access, scope  # noqa: E402

# --- the Rust deciders through the wrapper ------------------------------------------------------------------------------


def test_the_cap_follows_the_org_role_and_names_the_reason():
    assert ws_roles.role_set("admin", "admin")["allowed"] is True
    got = ws_roles.role_set("operator", "admin")
    assert (got["allowed"], got["reason"], got["cap"]) == (False, "above_org_role", "operator")
    assert ws_roles.role_set("viewer", "operator")["reason"] == "above_org_role"
    assert ws_roles.role_set("viewer", "viewer")["allowed"] is True
    assert ws_roles.role_set(None, "admin")["allowed"] is True, "a group or service principal has no org role"
    assert ws_roles.role_set("operator", "user")["ws_role"] == "operator", "legacy `user` reads as operator"


def test_last_admin_and_delete_rules():
    assert ws_roles.member_change(["a"], "a", None)["reason"] == "last_workspace_admin"
    assert ws_roles.member_change(["a", "b"], "a", None)["allowed"] is True
    assert ws_roles.delete_check("ws_default", "Default", "archived", "Default", {})["reason"] == "default_workspace"
    assert ws_roles.delete_check("ws_x", "X", "active", "X", {})["reason"] == "not_archived"
    assert ws_roles.delete_check("ws_x", "X", "archived", "x", {})["reason"] == "confirm_mismatch"
    assert ws_roles.delete_check("ws_x", "X", "archived", "X", {"applications": 1})["reason"] == "has_applications"
    assert ws_roles.delete_check("ws_x", "X", "archived", "X", {})["allowed"] is True


def test_store_role_helpers():
    assert ws_store.WS_ROLES == ("admin", "operator", "viewer")
    assert [ws_store.norm_ws_role(r) for r in ("user", "operator", "viewer", "admin", "root", None)] == [
        "operator", "operator", "viewer", "admin", None, None]
    assert ws_store.is_demotion("admin", "operator") and ws_store.is_demotion("operator", "viewer")
    assert ws_store.is_demotion("user", "viewer") and not ws_store.is_demotion("operator", "admin")
    assert not ws_store.is_demotion(None, "viewer") and not ws_store.is_demotion("user", "operator")


# --- the migration ----------------------------------------------------------------------------------------------------

def test_the_migration_is_additive_idempotent_and_part_of_ensure_schema():
    sql = catalog_store.WS_ROLE_MIGRATION_SQL
    assert "SET LOCAL lock_timeout = '5s'" in sql
    assert "LIKE '%viewer%'" in sql, "the CHECK is replaced only while its definition lacks viewer"
    assert "''user''" in sql and "SET ws_role = ''operator'' WHERE ws_role = ''user''" in sql
    assert "cc_workspace_members" in sql and "cc_group_mappings" in sql
    assert "DELETE" not in sql and "DROP TABLE" not in sql

    class Rec:
        def __init__(self):
            self.sql = []

        def execute(self, q, params=()):
            self.sql.append(q)
            return SimpleNamespace(fetchone=lambda: (None,), fetchall=lambda: [], rowcount=0)

    c = Rec()
    try:
        catalog_store.ensure_schema(c)
    except Exception:  # noqa: BLE001 - later steps may need a real connection; the migration runs before them
        pass
    assert catalog_store.WS_ROLE_MIGRATION_SQL in c.sql
    assert c.sql.index(catalog_store.WS_ROLE_MIGRATION_SQL) > c.sql.index(catalog_store.SINGLE_USE_KIND_SQL)


# --- delete_workspace on a scripted connection --------------------------------------------------------------------------

class _Cur:
    def __init__(self, rows=(), rowcount=0):
        self._rows, self.rowcount = list(rows), rowcount

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class ScriptConn:
    """Answers the statements delete_workspace and the data erase run; a table that another one points at refuses
    its delete until that one is empty (a foreign key)."""
    def __init__(self):
        self.sql = []
        self.alive = {"cc_workspace_tokens": 2, "cc_workspace_members": 3, "cc_projects": 1, "cc_project_members": 1}
        self.deleted = []

    def commit(self):
        self.sql.append("COMMIT")

    def rollback(self):
        self.sql.append("ROLLBACK")

    def execute(self, sql, params=None):
        q = " ".join(sql.split())
        self.sql.append(q)
        if q.startswith("SELECT current_user"):
            return _Cur([("postgres", None)])  # rls.unscoped reads the session's role and scope first
        if q.startswith("SELECT 1 FROM cc_workspaces WHERE"):
            return _Cur([(1,)])
        if "array_agg(attname" in q:  # audit_chain._state: a plain, unchained audit table
            return _Cur([(["action", "actor"], False, False)])
        if q.startswith("SELECT to_regclass") or "to_regclass" in q:
            return _Cur([(False,)])  # no activity tables: the erase has nothing to do in this script
        if "FROM pg_constraint" in q:
            return _Cur([("cc_workspace_tokens", "workspace_id"), ("cc_projects", "workspace_id"),
                         ("cc_workspace_members", "workspace_id"), ("cc_evil;drop", "workspace_id")])
        if q.startswith("DELETE FROM cc_projects"):
            if self.alive.get("cc_project_members"):
                raise RuntimeError("foreign key")
        if q.startswith("DELETE FROM "):
            table = q.split()[2]
            n = self.alive.pop(table, 0)
            self.deleted.append(table)
            return _Cur(rowcount=n)
        if q.startswith("SELECT cc_bump_epoch"):
            return _Cur([(7,)])
        return _Cur()


def test_delete_workspace_erases_then_removes_references_then_the_row():
    c = ScriptConn()
    c.alive.pop("cc_project_members")  # the child table is emptied elsewhere; the first projects delete succeeds
    out = ws_store.delete_workspace(c, "ws_x", "root")
    assert out["removed"]["cc_workspace_tokens"] == 2 and out["removed"]["cc_workspace_members"] == 3
    assert "cc_evil;drop" not in " ".join(c.sql), "table names come from the catalog and are checked"
    assert c.deleted[-1] == "cc_workspaces", c.deleted
    assert "COMMIT" not in c.sql, "the caller owns the transaction"


def test_delete_workspace_retries_a_table_a_foreign_key_refused():
    c = ScriptConn()  # cc_projects is refused until cc_project_members is gone: nothing here removes it
    with pytest.raises(ws_store.WorkspaceWriteError):
        ws_store.delete_workspace(c, "ws_x", "root")
    assert "cc_workspaces" not in c.deleted, "the workspace row stays when something still references it"


# --- the routes --------------------------------------------------------------------------------------------------------

ORG_ROLES = {"root": "admin", "dave": "admin", "bob": "operator", "carol": "viewer"}
KINDS = {"root": "user", "dave": "user", "bob": "user", "carol": "user", "grp_aaaaaaaaaaaaaaaa": "group",
         "agent1": "agent"}


class Model:
    def __init__(self):
        self.members = {("ws_1", "alice"): "admin", ("ws_1", "bob"): "operator"}
        self.org = {**ORG_ROLES, "alice": "admin"}
        self.kinds = {**KINDS, "alice": "user"}
        self.ws = {"ws_1": {"name": "One", "status": "archived"}, "ws_default": {"name": "Default", "status": "archived"}}
        self.blockers = {"applications": 0, "delegations": 0}
        self.events = []  # ("audit", action) and ("set", ws, pid, role) in order
        self.deleted = []
        self.audit_fails = False


@pytest.fixture()
def env(monkeypatch):
    m = Model()
    me = {"sub": "alice", "role": "admin"}

    class Conn:
        def commit(self):
            m.events.append(("commit",))

        def rollback(self):
            pass

    class Pool:
        @contextlib.contextmanager
        def connection(self):
            yield Conn()

    def set_member(conn, ws, pid, role, actor):
        m.events.append(("set", ws, pid, role))
        m.members[(ws, pid)] = role

    def remove_member(conn, ws, pid, actor):
        m.events.append(("remove", ws, pid))
        return m.members.pop((ws, pid), None) is not None

    def summary(conn, ws):
        w = m.ws.get(ws)
        return None if w is None else {"id": ws, "name": w["name"], "status": w["status"]}

    def delete_workspace(conn, ws, actor):
        m.events.append(("delete", ws))
        m.deleted.append(ws)
        return {"erased": 5, "removed": {"cc_workspace_members": 2}}

    def org_roles(conn, ids, accounts):
        return {i: {"role": m.org.get(i, ""), "managed": False} for i in ids}

    monkeypatch.setattr(workspace_api, "_principal_dict", lambda: me)
    monkeypatch.setattr(ws_store, "_kind", lambda c, p: m.kinds.get(p))
    monkeypatch.setattr(ws_store, "_workspace_exists", lambda c, w: w in m.ws)
    monkeypatch.setattr(ws_store, "admin_ids", lambda c, w: sorted(p for (ww, p), r in m.members.items() if ww == w and r == "admin"))
    monkeypatch.setattr(ws_store, "set_member", set_member)
    monkeypatch.setattr(ws_store, "remove_member", remove_member)
    monkeypatch.setattr(ws_store, "workspace_summary", summary)
    monkeypatch.setattr(ws_store, "delete_blockers", lambda c, w: dict(m.blockers))
    monkeypatch.setattr(ws_store, "delete_workspace", delete_workspace)
    monkeypatch.setattr(ws_store, "current_epoch", lambda c: 1)
    monkeypatch.setattr(ws_store, "list_members", lambda c, w: [
        {"principal": p, "kind": m.kinds[p], "name": p.title(), "status": "active", "ws_role": r, "added_at": "x",
         "added_by": "y"} for (ww, p), r in sorted(m.members.items()) if ww == w])
    monkeypatch.setattr(ws_store, "group_members_in", lambda c, w: [])
    monkeypatch.setattr(access_view, "org_roles", org_roles)
    monkeypatch.setattr(identity, "wait_for_ack", lambda f, e: {"acked": 1, "pending": 0})

    async def strict(actor, action, resource, request, detail=""):
        if m.audit_fails:
            raise RuntimeError("audit down")
        m.events.append(("audit", action))

    async def lax(actor, action, resource, request, detail=""):
        m.events.append(("audit-after", action))

    app = FastAPI()
    app.state.install_mode = "shared"
    app.state.users = SimpleNamespace(get_user=lambda n: SimpleNamespace(role=m.org[n]) if n in m.org else None)
    workspace_api.register_routes(app, lambda: SimpleNamespace(_pool=Pool(), read_only=False), lax, strict_audit=strict)
    return m, TestClient(app)


def test_set_member_is_capped_by_the_org_role(env):
    m, c = env
    r = c.put("/api/w/ws_1/members/carol", json={"ws_role": "admin"})
    assert r.status_code == 422 and r.json()["reason"] == "above_org_role" and r.json()["cap"] == "viewer", r.text
    assert c.put("/api/w/ws_1/members/carol", json={"ws_role": "operator"}).status_code == 422
    assert c.put("/api/w/ws_1/members/bob", json={"ws_role": "admin"}).status_code == 422
    assert ("ws_1", "carol") not in m.members
    assert c.put("/api/w/ws_1/members/carol", json={"ws_role": "viewer"}).status_code == 200
    assert c.put("/api/w/ws_1/members/dave", json={"ws_role": "admin"}).status_code == 200
    assert m.members[("ws_1", "dave")] == "admin"


def test_legacy_user_input_is_operator_and_unknown_roles_are_400(env):
    m, c = env
    assert c.put("/api/w/ws_1/members/bob", json={"ws_role": "user"}).status_code == 200
    assert m.members[("ws_1", "bob")] == "operator"
    assert c.put("/api/w/ws_1/members/bob", json={}).status_code == 200  # the default role is operator
    assert c.put("/api/w/ws_1/members/bob", json={"ws_role": "root"}).status_code == 400


def test_groups_and_service_principals_are_not_capped(env):
    m, c = env
    assert c.put("/api/w/ws_1/members/grp_aaaaaaaaaaaaaaaa", json={"ws_role": "admin"}).status_code == 200


def test_the_last_workspace_admin_cannot_be_removed_or_demoted(env):
    m, c = env
    r = c.delete("/api/w/ws_1/members/alice")
    assert r.status_code == 409 and r.json()["reason"] == "last_workspace_admin", r.text
    r = c.put("/api/w/ws_1/members/alice", json={"ws_role": "viewer"})
    assert r.status_code == 409 and r.json()["reason"] == "last_workspace_admin"
    assert m.members[("ws_1", "alice")] == "admin"
    assert c.put("/api/w/ws_1/members/alice", json={"ws_role": "admin"}).status_code == 200
    assert c.put("/api/w/ws_1/members/dave", json={"ws_role": "admin"}).status_code == 200
    assert c.delete("/api/w/ws_1/members/alice").status_code == 200  # another admin remains
    assert ("ws_1", "alice") not in m.members


def test_members_list_carries_rusts_options_cap_and_lock(env):
    m, c = env
    m.members[("ws_1", "carol")] = "admin"  # stored above its cap (an older write)
    rows = {r["principal_id"]: r for r in c.get("/api/w/ws_1/members").json()["members"]}
    alice, carol, bob = rows["alice"], rows["carol"], rows["bob"]
    assert alice["locked"] is None, "two admins: alice is not the last"
    assert (carol["ws_role"], carol["effective_role"], carol["capped"], carol["cap"]) == ("admin", "viewer", True, "viewer")
    assert [o["allowed"] for o in carol["options"]] == [False, False, True]
    assert carol["options"][0]["reason"] == "above_org_role"
    assert (bob["cap"], bob["capped"]) == ("operator", False)
    del m.members[("ws_1", "carol")]
    assert {r["principal_id"]: r for r in c.get("/api/w/ws_1/members").json()["members"]}["alice"]["locked"] == "last_workspace_admin"


def test_transfer_makes_the_target_admin_and_demotes_the_caller_after_the_audit(env):
    m, c = env
    r = c.post("/api/account/workspaces/ws_1/transfer-ownership", json={"to_principal": "dave"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert (j["owner"], j["demoted"]) == ({"principal": "dave", "ws_role": "admin"},
                                          {"principal": "alice", "ws_role": "operator"})
    assert m.members[("ws_1", "dave")] == "admin" and m.members[("ws_1", "alice")] == "operator"
    kinds = [e[0] for e in m.events]
    assert kinds.index("audit") < kinds.index("set"), m.events
    assert ("audit", "ws_ownership_transfer") in m.events


def test_transfer_refusals_change_nothing(env):
    m, c = env
    url = "/api/account/workspaces/ws_1/transfer-ownership"
    r = c.post(url, json={"to_principal": "bob"})
    assert r.status_code == 422 and r.json()["reason"] == "above_org_role"
    assert c.post(url, json={"to_principal": "alice"}).json()["reason"] == "same_principal"
    assert c.post(url, json={"to_principal": "nobody"}).status_code == 400
    assert c.post(url, json={"to_principal": "agent1"}).status_code == 400
    assert c.post(url, json={}).status_code == 400
    assert c.post("/api/account/workspaces/ws_zz/transfer-ownership", json={"to_principal": "dave"}).status_code == 404
    assert not [e for e in m.events if e[0] in ("set", "audit")]


def test_transfer_without_an_audit_row_changes_nothing(env):
    m, c = env
    m.audit_fails = True
    r = c.post("/api/account/workspaces/ws_1/transfer-ownership", json={"to_principal": "dave"})
    assert r.status_code == 503 and r.json()["error"] == "audit_unavailable"
    assert not [e for e in m.events if e[0] == "set"]


def test_an_org_admin_who_is_not_a_member_demotes_nobody(env, monkeypatch):
    m, c = env
    monkeypatch.setattr(workspace_api, "_principal_dict", lambda: {"sub": "root", "role": "admin"})
    r = c.post("/api/account/workspaces/ws_1/transfer-ownership", json={"to_principal": "dave"})
    assert r.status_code == 200 and r.json()["demoted"] is None
    assert m.members[("ws_1", "alice")] == "admin" and m.members[("ws_1", "dave")] == "admin"


def test_delete_needs_archived_the_typed_name_and_no_blockers(env):
    m, c = env
    url = "/api/account/workspaces/ws_1"

    def delete(body):
        return c.request("DELETE", url, json=body)

    m.ws["ws_1"]["status"] = "active"
    r = delete({"confirm": "One"})
    assert r.status_code == 409 and r.json()["reason"] == "not_archived"
    m.ws["ws_1"]["status"] = "archived"
    assert delete({"confirm": "one"}).status_code == 422
    assert delete({}).json()["reason"] == "confirm_mismatch"
    m.blockers["applications"] = 2
    assert delete({"confirm": "One"}).json()["reason"] == "has_applications"
    m.blockers = {"applications": 0, "delegations": 1}
    assert delete({"confirm": "One"}).json()["reason"] == "has_delegations"
    assert c.request("DELETE", "/api/account/workspaces/ws_default", json={"confirm": "Default"}).status_code == 403
    assert c.request("DELETE", "/api/account/workspaces/ws_nope", json={"confirm": "x"}).status_code == 404
    assert not m.deleted
    m.blockers = {"applications": 0, "delegations": 0}
    r = delete({"confirm": "One"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert (j["ok"], j["workspace_id"], j["erased_rows"], j["removed"]) == (True, "ws_1", 5, {"cc_workspace_members": 2})
    assert m.deleted == ["ws_1"]
    kinds = [e[0] for e in m.events]
    assert kinds.index("audit") < kinds.index("delete"), "the audit row comes first"
    assert ("audit", "workspace_delete") in m.events and ("audit-after", "workspace_deleted") in m.events


def test_delete_without_an_audit_row_deletes_nothing(env):
    m, c = env
    m.audit_fails = True
    r = c.request("DELETE", "/api/account/workspaces/ws_1", json={"confirm": "One"})
    assert r.status_code == 503 and not m.deleted


# --- the gates ---------------------------------------------------------------------------------------------------------

def test_delete_is_org_admin_only_and_transfer_is_workspace_admin_or_org_admin():
    d = ("DELETE", "/api/account/workspaces/{workspace_id}")
    t = ("POST", "/api/account/workspaces/{workspace_id}/transfer-ownership")
    assert access.ROUTE_PERMISSIONS[d] == "config" and scope.ROUTE_SCOPES[d] == scope.ACCOUNT
    assert access.ROUTE_PERMISSIONS[t] == "read" and scope.ROUTE_SCOPES[t] == scope.WS_MANAGE
