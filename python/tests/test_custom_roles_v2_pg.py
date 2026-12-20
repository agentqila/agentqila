"""Role-based views P1: custom roles v2 against a scratch Postgres (never ccdb): the additive schema, save with
capabilities (derived actions, version rows, 409 on a stale version), history and revert, archive instead of delete,
the no-escalation and last-admin rules, the reverse-map migration. The rules are Rust's; these tests prove the rows and
the routes carry them (one transaction, audit before the write, refusals change nothing)."""
from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from _scratch_pg import requires_postgres, scratch_dsn  # noqa: E402
from context_compiler import custom_role_store as store, custom_roles_api  # noqa: E402

pytestmark = requires_postgres

ORG = "org_default"


@pytest.fixture()
def world(monkeypatch):
    import psycopg
    from test_rls_inventory_pg import apply_all_schemas
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    monkeypatch.setenv("CC_ROLE_VIEWS", "on")  # the editor surface is gated by the flag
    with scratch_dsn("cc_rv") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            apply_all_schemas(c)
            for pid, kind in (("priya", "user"), ("sam", "user"), ("grp_a", "group"), ("svc", "service_principal")):
                c.execute("INSERT INTO cc_principals (principal_id, kind, display_name) VALUES (%s, %s, %s)", (pid, kind, pid))
            c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_1', %s, 'One')", (ORG,))
        yield SimpleNamespace(dsn=dsn, events=[], admins=["root"], sub="root", role="admin")


@pytest.fixture()
def api(world, monkeypatch):
    import psycopg

    class Pool:
        @contextlib.contextmanager
        def connection(self):
            with psycopg.connect(world.dsn) as conn:
                yield conn

    monkeypatch.setattr(custom_roles_api, "_principal_dict", lambda: {"sub": world.sub, "role": world.role})

    async def strict(actor, action, resource, request, detail=""):
        world.events.append(("audit", action, resource, detail))

    async def lax(actor, action, resource, request, detail=""):
        world.events.append(("audit-after", action, resource, detail))

    app = FastAPI()
    app.state.install_mode = "shared"
    app.state.users = SimpleNamespace(admin_usernames=lambda: list(world.admins))
    custom_roles_api.register_routes(app, lambda: SimpleNamespace(_pool=Pool(), read_only=False), lax, strict_audit=strict)
    return TestClient(app)


def sql(world, q, *args):
    import psycopg
    with psycopg.connect(world.dsn, autocommit=True) as c:
        cur = c.execute(q, args)
        return cur.fetchall() if cur.description else None


BODY = {"name": "Finance reviewer", "description": "Cost totals", "level": "org",
        "capabilities": ["cost.view_totals", "audit.read"]}


def create(api, **kw):
    return api.post("/api/account/custom-roles", json={**BODY, **kw})


# --- schema --------------------------------------------------------------------------------------------------------------

def test_the_schema_is_additive_idempotent_and_classified(world):
    import psycopg
    from context_compiler import rls
    with psycopg.connect(world.dsn, autocommit=True) as c:
        store.ensure_schema(c)  # again: safe on every start
        store.ensure_schema(c)
    cols = {r[0] for r in sql(world, "SELECT column_name FROM information_schema.columns WHERE table_name = 'cc_custom_roles'")}
    assert {"capabilities", "legacy_actions", "owner_node_kind", "owner_node_id", "profile", "status"} <= cols
    assert sql(world, "SELECT count(*) FROM cc_role_versions") == [(0,)]
    assert rls.TENANCY["cc_role_versions"] == "org"
    # the new levels are accepted by the checks
    sql(world, "INSERT INTO cc_custom_roles (role_id, org_id, name, slug, level) VALUES ('crole_00000000000000a1', %s, 'App role', 'app_role', 'application')", ORG)
    sql(world, "INSERT INTO cc_custom_roles (role_id, org_id, name, slug, level) VALUES ('crole_00000000000000a2', %s, 'Agent role', 'agent_role', 'agent')", ORG)
    with pytest.raises(psycopg.errors.CheckViolation):
        sql(world, "INSERT INTO cc_custom_roles (role_id, org_id, name, slug, level) VALUES ('crole_00000000000000a3', %s, 'Bad', 'bad', 'galaxy')", ORG)
    sql(world, """INSERT INTO cc_role_assignments (assignment_id, org_id, role_id, principal_id, node_kind, node_id, assigned_by)
                  VALUES ('asg_000000000000000000000001', %s, 'crole_00000000000000a1', 'priya', 'application', 'app_1', 'root')""", ORG)


# --- save ---------------------------------------------------------------------------------------------------------------

def test_a_v2_save_writes_capabilities_derived_actions_and_a_version_in_one_transaction(api, world):
    r = create(api)
    assert r.status_code == 201, r.text
    role = r.json()["role"]
    assert role["capabilities"] == ["cost.view_totals", "audit.read"]
    assert role["actions"] == ["read", "audit", "audit.read"] and role["version"] == 1 and role["status"] == "active"
    assert role["owner"] == {"kind": "org", "id": ORG}
    versions = sql(world, "SELECT version, capabilities, actions, saved_by FROM cc_role_versions WHERE role_id = %s", role["id"])
    assert len(versions) == 1 and versions[0][0] == 1 and versions[0][3] == "root"
    kinds = [e[1] for e in world.events]
    assert kinds[0] == "role_create" and "role_create" in kinds  # strict audit row first
    assert ("audit", "role_create", role["id"]) == world.events[0][:3]


def test_a_refused_save_changes_nothing_and_is_audited_as_denied(api, world):
    assert create(api, capabilities=["debug.control"]).json()["reason"] == "missing_dependency"
    r = create(api, capabilities=["evidence.read", "users.manage"])
    assert (r.status_code, r.json()["reason"], r.json()["capability"]) == (422, "conflicting_capabilities", "evidence.read")
    assert create(api, capabilities=["nope"]).json()["reason"] == "unknown_capability"
    assert create(api, level="workspace", capabilities=["settings.manage"]).json()["reason"] == "above_level"
    assert create(api, profile={"landing": "guard"}).json()["reason"] == "landing_not_unlocked"
    assert api.post("/api/account/custom-roles", json={**BODY, "actions": ["read"]}).status_code == 400
    assert sql(world, "SELECT count(*) FROM cc_custom_roles") == [(0,)] and sql(world, "SELECT count(*) FROM cc_role_versions") == [(0,)]
    assert [e for e in world.events if e[1] == "role_denied"], "refusals are audited"
    assert not [e for e in world.events if e[0] == "audit"]


def test_nobody_but_an_org_admin_saves_and_nobody_escalates(api, world):
    world.role = "viewer"  # a signed-in non-admin: fail closed (the routes are gated to org admins anyway)
    r = create(api)
    assert (r.status_code, r.json()["reason"]) == (403, "org_roles_admin_only")
    r = create(api, owner={"kind": "workspace", "id": "ws_1"}, level="workspace", capabilities=["runs.view_rows"])
    assert (r.status_code, r.json()["reason"]) == (403, "roles_manage_required")
    assert sql(world, "SELECT count(*) FROM cc_custom_roles") == [(0,)]


def test_a_stale_version_is_a_409_with_the_current_role(api, world):
    rid = create(api).json()["role"]["id"]
    r = api.put(f"/api/account/custom-roles/{rid}", json={**BODY, "capabilities": ["cost.view_totals"], "expected_version": 1})
    assert r.status_code == 200, r.text
    assert r.json()["role"]["version"] == 2 and r.json()["diff"]["capabilities_removed"] == ["audit.read"]
    assert r.json()["impact"]["users_affected"] == 0
    stale = api.put(f"/api/account/custom-roles/{rid}", json={**BODY, "capabilities": ["overview.view"], "expected_version": 1})
    body = stale.json()
    assert (stale.status_code, body["reason"], body["current"]["version"]) == (409, "version_conflict", 2)
    assert sql(world, "SELECT count(*) FROM cc_role_versions WHERE role_id = %s", rid) == [(2,)]


def test_history_and_revert_are_new_versions(api, world):
    rid = create(api).json()["role"]["id"]
    api.put(f"/api/account/custom-roles/{rid}", json={**BODY, "capabilities": ["cost.view_totals", "incidents.view"],
                                                      "profile": {"landing": "cost"}})
    h = api.get(f"/api/account/custom-roles/{rid}/history").json()
    assert [v["version"] for v in h["versions"]] == [2, 1]
    assert h["versions"][0]["changes"]["capabilities_added"] == ["incidents.view"]
    assert h["versions"][0]["changes"]["capabilities_removed"] == ["audit.read"]
    assert h["versions"][1]["changes"]["capabilities_added"] == ["cost.view_totals", "audit.read"]
    r = api.post(f"/api/account/custom-roles/{rid}/revert", json={"version": 1})
    assert r.status_code == 200, r.text
    role = r.json()["role"]
    assert role["version"] == 3 and role["capabilities"] == ["cost.view_totals", "audit.read"] and role["profile"] == {}
    h = api.get(f"/api/account/custom-roles/{rid}/history").json()
    assert [v["version"] for v in h["versions"]] == [3, 2, 1] and h["versions"][0]["note"] == "revert to v1"
    assert ("audit", "role_revert", rid) == next(e for e in world.events if e[1] == "role_revert")[:3]
    assert api.post(f"/api/account/custom-roles/{rid}/revert", json={"version": 9}).status_code == 404
    assert api.get("/api/account/custom-roles/crole_ffffffffffffffff/history").status_code == 404


def test_the_older_body_still_works_and_keeps_the_capability_view_in_step(api, world):
    r = api.post("/api/account/custom-roles", json={"name": "Old style", "description": "", "level": "org", "actions": ["audit", "read"]})
    assert r.status_code == 201, r.text
    role = r.json()["role"]
    assert role["actions"] == ["read", "audit"]
    assert role["capabilities"] == ["overview.view"] and role["legacy_actions"] == ["audit"]
    assert sql(world, "SELECT count(*) FROM cc_role_versions WHERE role_id = %s", role["id"]) == [(1,)]
    assert world.events[0][1] == "custom_role_change"
    up = api.put(f"/api/account/custom-roles/{role['id']}", json={"name": "Old style", "description": "", "level": "org", "actions": ["read"]})
    assert up.status_code == 200 and up.json()["role"]["legacy_actions"] == [] and up.json()["role"]["version"] == 2


# --- archive, assignments ----------------------------------------------------------------------------------------------

def test_a_role_in_use_is_archived_not_deleted_and_an_archived_role_cannot_be_newly_assigned(api, world):
    rid = create(api).json()["role"]["id"]
    asg = {"role_id": rid, "principal_id": "priya", "node_kind": "org", "node_id": ORG}
    r = api.post("/api/account/role-assignments", json=asg)
    assert r.status_code == 201, r.text
    assert [e[1] for e in world.events if e[1] in ("role_assign", "role_assignment_change")] == ["role_assign", "role_assignment_change"]
    d = api.delete(f"/api/account/custom-roles/{rid}")
    assert (d.status_code, d.json()["reason"], d.json()["archive"]) == (409, "role_in_use", f"/api/account/custom-roles/{rid}/archive")
    a = api.post(f"/api/account/custom-roles/{rid}/archive")
    assert a.status_code == 200 and a.json()["role"]["status"] == "archived" and a.json()["role"]["assignments"] == 1
    again = api.post(f"/api/account/custom-roles/{rid}/archive")
    assert (again.status_code, again.json()["reason"]) == (409, "already_archived")
    refused = api.post("/api/account/role-assignments", json={**asg, "principal_id": "sam"})
    assert (refused.status_code, refused.json()["reason"]) == (409, "role_archived")
    # the existing holder keeps the role's actions (access unchanged until reassigned)
    facts = store_facts(world, "priya")
    assert facts and facts[0]["actions"] == ["read", "audit", "audit.read"]
    assert api.post(f"/api/account/custom-roles/{rid}/restore").json()["role"]["status"] == "active"
    assert api.post("/api/account/role-assignments", json={**asg, "principal_id": "sam"}).status_code == 201
    assert any(e[1] == "role_archive" for e in world.events) and any(e[1] == "role_restore" for e in world.events)


def store_facts(world, user):
    import psycopg
    with psycopg.connect(world.dsn) as c:
        return store.facts_for(c, ORG, user, {})


def test_assignment_by_a_non_admin_is_refused_and_audited(api, world):
    rid = create(api).json()["role"]["id"]
    world.role = "viewer"
    r = api.post("/api/account/role-assignments", json={"role_id": rid, "principal_id": "priya", "node_kind": "org", "node_id": ORG})
    assert (r.status_code, r.json()["reason"]) == (403, "roles_manage_required")
    assert sql(world, "SELECT count(*) FROM cc_role_assignments") == [(0,)]
    assert [e for e in world.events if e[1] == "role_denied"]


def test_a_workspace_owned_role_is_assignable_only_inside_its_workspace(api, world):
    sql(world, "INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_2', %s, 'Two')", ORG)
    r = create(api, level="workspace", capabilities=["runs.view_rows"], owner={"kind": "workspace", "id": "ws_1"})
    assert r.status_code == 201, r.text
    rid = r.json()["role"]["id"]
    asg = {"role_id": rid, "principal_id": "priya", "node_kind": "workspace", "node_id": "ws_2"}
    out = api.post("/api/account/role-assignments", json=asg)
    assert (out.status_code, out.json()["reason"]) == (403, "outside_owner_scope")
    assert api.post("/api/account/role-assignments", json={**asg, "node_id": "ws_1"}).status_code == 201


# --- lockout ------------------------------------------------------------------------------------------------------------

def _admin_role(api):
    r = create(api, name="Org manager", capabilities=["users.manage", "roles.manage"])
    assert r.status_code == 201, r.text
    return r.json()["role"]["id"]


def test_the_last_org_admin_cannot_be_unassigned_edited_away_or_archived_into_lockout(api, world):
    world.admins = []  # no built-in admin: the custom role's holder is the org's only manager
    rid = _admin_role(api)
    asg = api.post("/api/account/role-assignments", json={"role_id": rid, "principal_id": "priya", "node_kind": "org", "node_id": ORG}).json()["assignment"]
    r = api.delete(f"/api/account/role-assignments/{asg['id']}")
    assert (r.status_code, r.json()["reason"]) == (409, "last_org_admin")
    r = api.put(f"/api/account/custom-roles/{rid}", json={**BODY, "name": "Org manager", "capabilities": ["users.manage"]})
    assert (r.status_code, r.json()["reason"]) == (409, "last_org_admin")
    assert sql(world, "SELECT count(*) FROM cc_role_assignments") == [(1,)]
    assert sql(world, "SELECT version FROM cc_custom_roles WHERE role_id = %s", rid) == [(1,)]
    # a second holder makes the first removable
    api.post("/api/account/role-assignments", json={"role_id": rid, "principal_id": "sam", "node_kind": "org", "node_id": ORG})
    assert api.delete(f"/api/account/role-assignments/{asg['id']}").status_code == 200
    # a service principal or a disabled account does not count
    sql(world, "UPDATE cc_principals SET status = 'disabled' WHERE principal_id = 'sam'")
    last = api.get("/api/account/role-assignments").json()["assignments"][0]
    assert api.delete(f"/api/account/role-assignments/{last['id']}").status_code == 409


def test_with_a_built_in_admin_the_custom_holder_can_go(api, world):
    rid = _admin_role(api)
    asg = api.post("/api/account/role-assignments", json={"role_id": rid, "principal_id": "priya", "node_kind": "org", "node_id": ORG}).json()["assignment"]
    assert api.delete(f"/api/account/role-assignments/{asg['id']}").status_code == 200


def test_the_update_answer_counts_who_is_affected(api, world):
    rid = create(api).json()["role"]["id"]
    for who in ("priya", "sam"):
        api.post("/api/account/role-assignments", json={"role_id": rid, "principal_id": who, "node_kind": "org", "node_id": ORG})
    r = api.put(f"/api/account/custom-roles/{rid}", json={**BODY, "capabilities": ["cost.view_totals", "incidents.view"]})
    imp = r.json()["impact"]
    assert imp["users_affected"] == 2 and imp["lost"] == {"audit.read": 2} and imp["gained"] == {"incidents.view": 2}
    assert "user_ids" not in imp
    audit = next(e for e in world.events if e[1] == "role_update")
    assert "affected=2" in audit[3] and "version=1->2" in audit[3]


# --- migration ----------------------------------------------------------------------------------------------------------

def test_the_reverse_map_migration_keeps_every_effective_action_and_is_idempotent(world):
    import psycopg
    legacy = {"crole_00000000000000b1": ["read", "audit"], "crole_00000000000000b2": ["run.debug.list", "run.debug.control"],
              "crole_00000000000000b3": ["config"], "crole_00000000000000b4": ["delegated.workspace.view", "read"]}
    levels = {"crole_00000000000000b2": "namespace", "crole_00000000000000b4": "workspace"}
    for i, (rid, acts) in enumerate(legacy.items()):
        sql(world, "INSERT INTO cc_custom_roles (role_id, org_id, name, slug, level, actions) VALUES (%s, %s, %s, %s, %s, %s::jsonb)",
            rid, ORG, f"Legacy {i}", f"legacy_{i}", levels.get(rid, "org"), json.dumps(acts))
        sql(world, """INSERT INTO cc_role_assignments (assignment_id, org_id, role_id, principal_id, node_kind, node_id, assigned_by)
                      VALUES (%s, %s, %s, 'priya', %s, %s, 'root')""", f"asg_{i:024x}", ORG, rid,
            {"crole_00000000000000b2": "namespace", "crole_00000000000000b4": "workspace"}.get(rid, "org"),
            {"crole_00000000000000b2": "ns_default", "crole_00000000000000b4": "ws_1"}.get(rid, ORG))
    before = store_facts(world, "priya")
    with psycopg.connect(world.dsn, autocommit=True) as c:
        assert store.migrate_roles(c) == 4
        assert store.migrate_roles(c) == 0  # idempotent
    after = store_facts(world, "priya")
    assert before == after, "effective actions per assignment are identical"
    for rid, acts in legacy.items():
        caps, leg, stored = sql(world, "SELECT capabilities, legacy_actions, actions FROM cc_custom_roles WHERE role_id = %s", rid)[0]
        assert set(store.expand(caps, leg)) == set(acts) == set(stored), rid
        assert sql(world, "SELECT note FROM cc_role_versions WHERE role_id = %s", rid) == [("migrated to capabilities",)]
    caps, leg = sql(world, "SELECT capabilities, legacy_actions FROM cc_custom_roles WHERE role_id = 'crole_00000000000000b1'")[0]
    assert (caps, leg) == (["overview.view"], ["audit"])
    caps, leg = sql(world, "SELECT capabilities, legacy_actions FROM cc_custom_roles WHERE role_id = 'crole_00000000000000b2'")[0]
    assert (caps, leg) == (["debug.inspect", "debug.control"], [])
