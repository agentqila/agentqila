"""Role-based views P2 against a scratch Postgres (never ccdb): the rows carry what the Rust view needs
(`view_facts_for`), a role or assignment write moves `cc_auth_meta.epoch` in its own transaction (and a refusal does not),
and the real ScopeGuard over real tables narrows a person holding a custom role, answers `/api/me/view` and stamps
`X-CC-Epoch` with the epoch the write made."""
from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from _scratch_pg import requires_postgres  # noqa: E402
from test_custom_roles_v2_pg import BODY, ORG, api, create, sql, world  # noqa: E402,F401  (fixtures)
from context_compiler import custom_role_access, custom_role_store as store, role_view, role_view_api  # noqa: E402
from context_compiler.dashboard import access, scope  # noqa: E402
from context_compiler.dashboard.auth import create_token  # noqa: E402

pytestmark = requires_postgres

FINANCE = {"name": "Finance reviewer", "description": "Cost totals", "level": "workspace",
           "capabilities": ["overview.view", "cost.view_totals"], "profile": {"landing": "cost"}}


def epoch(world) -> int:
    return sql(world, "SELECT epoch FROM cc_auth_meta WHERE id = 1")[0][0]


def test_a_role_or_assignment_write_bumps_the_epoch_and_a_refusal_does_not(api, world):
    e0 = epoch(world)
    r = create(api, **FINANCE)
    assert r.status_code == 201, r.text
    rid = r.json()["role"]["id"]
    assert epoch(world) == e0 + 1
    assert create(api, capabilities=["debug.control"]).status_code == 422
    assert epoch(world) == e0 + 1, "a refused write changes nothing, the epoch included"
    a = api.post("/api/account/role-assignments", json={"role_id": rid, "principal_id": "priya", "node_kind": "workspace", "node_id": "ws_1"})
    assert a.status_code == 201, a.text
    assert epoch(world) == e0 + 2
    assert api.put(f"/api/account/custom-roles/{rid}", json={**FINANCE, "capabilities": ["overview.view"], "profile": {}}).status_code == 200
    assert epoch(world) == e0 + 3
    assert api.delete(f"/api/account/role-assignments/{a.json()['assignment']['id']}").status_code == 200
    assert epoch(world) == e0 + 4


def test_view_facts_carry_the_role_definition_oldest_first(api, world):
    import psycopg
    rid = create(api, **FINANCE).json()["role"]["id"]
    sql(world, "INSERT INTO cc_custom_roles (role_id, org_id, name, slug, level, actions) VALUES ('crole_00000000000000b1', %s, 'Old', 'old', 'org', '[\"read\"]')", ORG)
    for n, (role, node_kind, node) in enumerate((("crole_00000000000000b1", "org", ORG), (rid, "workspace", "ws_1"), ("namespace_admin", "namespace", "ns_x"))):
        sql(world, """INSERT INTO cc_role_assignments (assignment_id, org_id, role_id, principal_id, node_kind, node_id, assigned_by, assigned_at)
                      VALUES (%s, %s, %s, 'priya', %s, %s, 'root', NOW() + (%s || ' seconds')::interval)""",
            f"asg_{n:024d}", ORG, role, node_kind, node, str(n))
    with psycopg.connect(world.dsn) as c:
        rows = store.view_facts_for(c, ORG, "priya", {})
    assert [r["role"] for r in rows] == ["crole_00000000000000b1", rid, "namespace_admin"]
    old, fin, ns = rows
    assert old["capabilities"] == [] and old["legacy_actions"] == ["read"], "a role older than capabilities: its actions pass through"
    assert fin["capabilities"] == FINANCE["capabilities"] and fin["profile"] == {"landing": "cost"} and fin["node"] == "ws_1"
    assert ns["capabilities"] == ["debug.inspect", "debug.control"]


@pytest.fixture()
def stack(world, monkeypatch):
    """The real ScopeGuard and AccessControl over the scratch tables: stub routes, `/api/me/view`."""
    import psycopg

    class Pool:
        @contextlib.contextmanager
        def connection(self):
            with psycopg.connect(world.dsn) as conn:
                yield conn

    audits: list = []

    class DB:
        read_only = False
        _pool = Pool()

        def log_audit(self, action, resource, *a, actor="", detail="", **k):
            audits.append((action, resource, actor))

    class Users:
        def session_revoked(self, token):
            return False  # a sign-out record (UserStore): none in this test

        def get_user(self, name):
            return SimpleNamespace(username=name, role="admin" if name == "root" else "operator", active=True, token_version=0)

    async def reached(request=None):
        return {"reached": True}

    monkeypatch.setattr(role_view, "enabled", lambda: True)
    role_view.forget_epoch()
    role_view.reset_audit_state()
    custom_role_access.invalidate()
    app = FastAPI()
    app.add_api_route("/api/overview", reached, methods=["GET"])
    app.add_api_route("/api/findings/{key}/action", reached, methods=["POST"])
    role_view_api.register_routes(app, lambda: DB())
    app.add_middleware(scope.ScopeGuard, routes_app=app, mode="shared", get_db=lambda: DB())
    app.add_middleware(access.AccessControl, routes_app=app, users=Users(), bind_host="0.0.0.0", delegated=True,
                       rate_limit_per_min=10 ** 9)
    client = TestClient(app, raise_server_exceptions=False, base_url="http://dash.example:8741", client=("203.0.113.7", 50000))
    h = {"Authorization": "Bearer " + create_token("priya", "operator"), "X-CC-Workspace": "ws_1"}
    return SimpleNamespace(client=client, h=h, audits=audits)


def test_the_real_guard_narrows_a_custom_role_holder_and_follows_the_epoch(api, world, stack):
    c, h = stack.client, stack.h
    # before any assignment: an operator, as today
    assert c.post("/api/findings/k1/action", headers=h).status_code == 200
    v = c.get("/api/me/view", headers=h).json()
    assert v["restricted"] is False and v["roles"] == [{"id": "operator", "kind": "preset", "source": "org-role"}]
    rid = create(api, **FINANCE).json()["role"]["id"]
    api.post("/api/account/role-assignments", json={"role_id": rid, "principal_id": "priya", "node_kind": "workspace", "node_id": "ws_1"})
    r = c.post("/api/findings/k1/action", headers=h)
    assert r.status_code == 403 and r.json() == {"error": "capability_required", "capability": ""}
    assert r.headers["x-cc-epoch"] == str(epoch(world))
    v = c.get("/api/me/view", headers=h).json()
    assert v["restricted"] is True and v["landing"] == "cost" and v["capabilities"] == FINANCE["capabilities"]
    assert v["roles"][0]["name"] == "Finance reviewer" and v["epoch"] == epoch(world)
    assert c.get("/api/overview", headers=h).status_code == 200
    # another workspace: the assignment does not reach it
    assert c.post("/api/findings/k1/action", headers={**h, "X-CC-Workspace": "ws_default"}).status_code == 200
    # an edit takes effect on the next request, and the header moves with the epoch
    before = c.get("/api/overview", headers=h).headers["x-cc-epoch"]
    api.put(f"/api/account/custom-roles/{rid}", json={**FINANCE, "capabilities": ["overview.view"], "profile": {}})
    after = c.get("/api/overview", headers=h).headers["x-cc-epoch"]
    assert int(after) == int(before) + 1 == epoch(world)
    assert c.get("/api/me/view", headers=h).json()["pages"] == ["overview", "control-tower"]


def test_a_preview_of_a_stored_role_from_the_real_tables(api, world, stack):
    rid = create(api, **FINANCE).json()["role"]["id"]
    admin = {"Authorization": "Bearer " + create_token("root", "admin"), "X-CC-Workspace": "ws_1", "X-CC-Preview-Role": rid + ";ws_1"}
    r = stack.client.get("/api/me/view", headers=admin)
    v = r.json()
    assert r.status_code == 200 and v["preview"] == {"role": rid, "name": "Finance reviewer", "honoured": True, "node": "ws_1"}
    assert v["pages"] == ["overview", "control-tower", "cost"] and v["landing"] == "cost"
    assert stack.client.post("/api/findings/k1/action", headers=admin).json() == {"error": "preview_read_only"}
    assert stack.client.get("/api/overview", headers=admin).status_code == 200
    assert [a[:3] for a in stack.audits if a[0] == "role_preview"] == [("role_preview", rid, "root")], "once per start"
    # another organization's (or an unknown) role is not found
    r = stack.client.get("/api/overview", headers={**admin, "X-CC-Preview-Role": "crole_ffffffffffffffff"})
    assert r.status_code == 404 and r.json() == {"error": "preview_role_not_found"}
    # the operator's header is ignored and audited
    op = {**stack.h, "X-CC-Preview-Role": rid}
    assert stack.client.get("/api/overview", headers=op).status_code == 200
    assert any(a[0] == "role_denied" and a[2] == "priya" for a in stack.audits)
