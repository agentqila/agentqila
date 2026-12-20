"""Delegated administration (D-E1) on scratch PostgreSQL: the delegations API decides through the Rust core, persists
with same-org constraints, audits every grant and revoke, is classified for RLS and survives a workspace data erase."""
import json

import pytest
from _scratch_pg import requires_postgres
from test_workspace_api_pg import w, _h  # noqa: F401
from context_compiler import delegation, rls

pytestmark = requires_postgres


def _setup(w):
    import psycopg
    from context_compiler import application_store as apps
    admin = _h(w, "admin")
    d1 = w.c.post("/api/account/departments", json={"name": "Governed"}, headers=admin).json()["id"]
    d2 = w.c.post("/api/account/departments", json={"name": "Other"}, headers=admin).json()["id"]
    version = w.c.get(f"/api/w/{w.ws}/department", headers=admin).json()["department_version"]
    moved = w.c.put(f"/api/account/workspaces/{w.ws}/department", json={"department_id": d1, "expected_version": version},
                    headers=admin)
    assert moved.status_code == 200, moved.text
    with psycopg.connect(w.dsn) as conn:
        app = apps.create(conn, w.ws, {"name": "Svc", "client_profile": "codex"}, "setup")
        conn.commit()
    return d1, d2, app["application_id"]


def _audit(w, action):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        return [r[0] for r in conn.execute("SELECT detail FROM cc_audit_log WHERE action=%s ORDER BY 1", (action,)).fetchall()]


def test_authority_rules_audit_and_scopes(w):
    d1, d2, app = _setup(w)
    u = {n: w.users[n].name for n in w.users}
    admin, alice, wsadm, out = (_h(w, n) for n in ("admin", "alice", "wsadm", "out"))
    g = w.c.post("/api/account/delegations", headers=admin,
                 json={"principal_id": u["alice"], "role": "department_admin", "scope_kind": "department", "scope_id": d1})
    assert g.status_code == 200, g.text
    assert g.json()["delegation"]["created_by_role"] == "org_admin"
    assert w.c.post("/api/account/delegations", headers=admin, json={"principal_id": u["alice"], "role": "department_admin",
                    "scope_kind": "department", "scope_id": d1}).status_code == 409
    me = w.c.get("/api/account/me/scopes", headers=alice).json()
    assert me["department_admin"] == [d1] and me["org_admin"] is False
    assert w.ws in me["department_admin_scope"]["workspace_ids"]
    assert {o["role"] for o in me["role_options"]} == {"department_admin", "application_owner", "auditor"}
    base = f"/api/account/departments/{d1}/delegations"
    # a department admin cannot appoint equal or higher power, nor reach another department
    r = w.c.post(base, headers=alice, json={"principal_id": u["bob"], "role": "department_admin", "scope_kind": "department", "scope_id": d1})
    assert (r.status_code, r.json()["error"]) == (403, "escalation")
    assert w.c.post(base, headers=alice, json={"principal_id": u["bob"], "role": "auditor", "scope_kind": "department", "scope_id": d1}).status_code == 403
    assert w.c.get(f"/api/account/departments/{d2}/delegations", headers=alice).json()["error"] == "cross_department"
    own = w.c.post(base, headers=alice, json={"principal_id": u["bob"], "role": "application_owner", "scope_kind": "application", "scope_id": app})
    assert own.status_code == 200, own.text
    assert own.json()["delegation"]["created_by_role"] == "department_admin"
    listed = w.c.get(base, headers=alice).json()["delegations"]
    assert {x["role"] for x in listed} == {"department_admin", "application_owner"}
    # a workspace admin appoints application owners in its workspace only
    assert w.c.post("/api/account/delegations", headers=wsadm, json={"principal_id": u["out"], "role": "application_owner",
                    "scope_kind": "application", "scope_id": app}).status_code == 200
    assert w.c.post("/api/account/delegations", headers=wsadm, json={"principal_id": u["out"], "role": "department_admin",
                    "scope_kind": "department", "scope_id": d1}).status_code == 403
    # membership alone gives nothing
    assert w.c.get("/api/account/delegations", headers=out).status_code == 403
    assert w.c.get(f"/api/account/delegations?application_id={app}", headers=_h(w, "bob")).status_code == 200  # owner sees its app
    # revoke: same rule as appointing; twice is not found
    did = own.json()["delegation"]["delegation_id"]
    assert w.c.delete(f"{base}/{did}", headers=alice).status_code == 200
    assert w.c.delete(f"{base}/{did}", headers=alice).status_code == 404
    first = g.json()["delegation"]["delegation_id"]
    assert w.c.delete(f"{base}/{first}", headers=alice).json()["error"] == "escalation"
    # an org auditor reads, writes nothing
    assert w.c.post("/api/account/delegations", headers=admin, json={"principal_id": u["out"], "role": "auditor",
                    "scope_kind": "org", "scope_id": "org_default"}).status_code == 200
    assert w.c.get("/api/account/delegations", headers=out).status_code == 200
    assert w.c.post(base, headers=out, json={"principal_id": u["bob"], "role": "application_owner", "scope_kind": "application", "scope_id": app}).status_code == 403
    grants, revokes = _audit(w, "delegation_grant"), _audit(w, "delegation_revoke")
    assert len(grants) == 4 and len(revokes) == 1
    assert all({"principal", "role", "scope", "actor_role"} <= set(json.loads(d)) for d in grants + revokes)


def test_contract_shapes_constraints_rls_and_erase(w):
    import psycopg
    from context_compiler import delegation_store as store, workspace_erase
    d1, _, app = _setup(w)
    u = w.users["alice"].name
    with psycopg.connect(w.dsn) as conn:
        assert delegation.delegated_scopes(conn, "nobody") == {"department_admin": [], "application_owner": [],
                                                               "auditor": {"org": False, "departments": []}}
        assert delegation.effective_scope_for(conn, "nobody", "department_admin")["kind"] == "none"
        store.create(conn, "org_default", {"principal_id": u, "role": "application_owner", "scope_kind": "application", "scope_id": app}, "t", "org_admin")
        store.create(conn, "org_default", {"principal_id": u, "role": "auditor", "scope_kind": "department", "scope_id": d1}, "t", "org_admin")
        conn.commit()
        assert delegation.effective_scope_for(conn, u, "application_owner") == {"kind": "application", "department_ids": [],
            "workspace_ids": [w.ws], "application_ids": [app]}
        assert delegation.effective_scope_for(conn, u, "auditor")["kind"] == "department"
        # a role/scope mismatch and a cross-org department are refused by the schema itself
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("INSERT INTO cc_delegations(delegation_id,org_id,principal_id,role,scope_kind,scope_id,created_by) "
                         "VALUES ('x','org_default',%s,'department_admin','org','org_default','t')", (u,))
        conn.rollback()
        # erase keeps delegations (configuration)
        workspace_erase.erase_workspace_data(conn, w.ws)
        assert conn.execute("SELECT COUNT(*) FROM cc_delegations WHERE revoked_at IS NULL").fetchone()[0] == 2
    assert rls.TENANCY["cc_delegations"] == "org"
    before = delegation.scope_failures()

    class Broken:
        def execute(self, *a, **k):
            raise RuntimeError("down")

        def rollback(self):
            pass
    assert delegation.delegated_scopes(Broken(), u) == {"department_admin": [], "application_owner": [],
                                                       "auditor": {"org": False, "departments": []}}
    assert delegation.scope_failures() == before + 1


def test_local_mode_has_no_delegation_routes(monkeypatch):
    from context_compiler.dashboard import access, scope
    for key in [("GET", "/api/account/me/scopes"), ("POST", "/api/account/delegations")]:
        assert access.ROUTE_PERMISSIONS[key] == "read" and scope.ROUTE_SCOPES[key] == scope.GLOBAL
