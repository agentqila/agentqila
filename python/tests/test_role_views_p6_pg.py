"""Role-based views P6 (hardening and flag) against a scratch Postgres (never ccdb): the flag gates the editor surface
(404 with it off, legacy routes unchanged), cross-org and cross-workspace probes answer 404 and never 403 with a hint,
workspace-owned roles are filtered by owner node, and the refusal vocabulary has no 200-with-empty-body."""
from __future__ import annotations

import pytest

from _scratch_pg import requires_postgres
from test_custom_roles_v2_pg import BODY, api, create, sql, world  # noqa: F401  (fixtures)
from test_role_views_p2_pg import stack  # noqa: F401
from context_compiler import custom_role_store as store

pytestmark = requires_postgres

ROLE_ROUTES = (("GET", "/api/account/role-schema", None), ("GET", "/api/account/custom-roles/{r}/history", None),
               ("POST", "/api/account/custom-roles/{r}/revert", {"version": 1}),
               ("POST", "/api/account/custom-roles/{r}/archive", {}), ("POST", "/api/account/custom-roles/{r}/restore", {}),
               ("POST", "/api/account/custom-roles/{r}/impact", BODY))


def _call(api, method, url, body):
    return api.request(method, url, json=body) if body is not None else api.request(method, url)


def _other_org_role(world):
    """A role that belongs to another organization (inserted below the API)."""
    import psycopg
    role = {"id": "crole_00000000000000b1", "name": "B only", "slug": "b-only", "description": "", "level": "org", "actions": ["read"],
            "capabilities": ["overview.view"], "legacy_actions": [], "profile": {}}
    with psycopg.connect(world.dsn) as c:
        c.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_b', 'B') ON CONFLICT DO NOTHING")
        store.insert_role(c, "org_b", role, "root")
        c.commit()
    return role["id"]


def test_flag_off_the_editor_surface_is_404_and_the_legacy_routes_are_unchanged(api, world, monkeypatch):
    rid = create(api).json()["role"]["id"]
    monkeypatch.delenv("CC_ROLE_VIEWS", raising=False)
    for method, url, body in ROLE_ROUTES:
        r = _call(api, method, url.format(r=rid), body)
        assert r.status_code == 404, (url, r.status_code)
    assert api.post("/api/account/custom-roles", json=BODY).status_code == 404            # v2 body: capabilities
    assert api.put(f"/api/account/custom-roles/{rid}", json=BODY).status_code == 404
    legacy = {"name": "Old style", "description": "", "level": "org", "actions": ["read"]}
    assert api.post("/api/account/custom-roles", json=legacy).status_code == 201
    got = api.get("/api/account/custom-roles")
    assert got.status_code == 200 and len(got.json()["roles"]) == 2
    assert api.put(f"/api/account/custom-roles/{rid}", json={**legacy, "name": "Renamed"}).status_code == 200
    assert api.delete(f"/api/account/custom-roles/{rid}").status_code == 200
    monkeypatch.setenv("CC_ROLE_VIEWS", "on")
    assert api.get("/api/account/role-schema").status_code == 200


def test_the_flag_is_shared_mode_only(api, world, monkeypatch):
    api.app.state.install_mode = "local"
    api.app.state.workspace_ui = True  # a local install with workspaces: the hierarchy is there, the editor surface is not
    assert api.get("/api/account/role-schema").status_code == 404
    assert api.post("/api/account/custom-roles", json=BODY).status_code == 404


def test_cross_org_probes_are_404_never_403(api, world):
    other = _other_org_role(world)
    for method, url, body in ROLE_ROUTES[1:]:
        r = _call(api, method, url.format(r=other), body)
        missing = _call(api, method, url.format(r="crole_ffffffffffffffff"), body)
        assert r.status_code == 404 and (r.status_code, r.json()) == (missing.status_code, missing.json()), url
    assert api.put(f"/api/account/custom-roles/{other}", json=BODY).status_code == 404
    assert api.delete(f"/api/account/custom-roles/{other}").status_code == 404
    assert other not in [r["id"] for r in api.get("/api/account/custom-roles").json()["roles"]]
    # an assignment to it is the same answer as to a role that does not exist; a foreign assignment id is a 404
    sql(world, "INSERT INTO cc_principals (principal_id, kind, display_name) VALUES ('zed', 'user', 'zed') ON CONFLICT DO NOTHING")
    body = {"role_id": other, "principal_id": "zed", "node_kind": "workspace", "node_id": "ws_1"}
    ghost = {**body, "role_id": "crole_ffffffffffffffff"}
    a, b = api.post("/api/account/role-assignments", json=body), api.post("/api/account/role-assignments", json=ghost)
    assert a.status_code == b.status_code and a.json() == b.json() and a.status_code != 403
    assert api.delete("/api/account/role-assignments/asg_000000000000000000000001").status_code == 404


def test_a_workspace_admin_of_a_cannot_list_or_read_bs_roles(api, world):
    sql(world, "INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_a', 'org_default', 'A'), ('ws_b', 'org_default', 'B')")
    sql(world, "INSERT INTO cc_principals (principal_id, kind, display_name) VALUES ('alice', 'user', 'alice')")
    sql(world, "INSERT INTO cc_workspace_members (workspace_id, principal_id, ws_role, added_by) VALUES ('ws_a', 'alice', 'admin', 'root')")
    ra = create(api, name="A role", level="workspace", capabilities=["overview.view"], owner={"kind": "workspace", "id": "ws_a"})
    rb = create(api, name="B role", level="workspace", capabilities=["overview.view"], owner={"kind": "workspace", "id": "ws_b"})
    assert ra.status_code == 201 and rb.status_code == 201, (ra.text, rb.text)
    ida, idb = ra.json()["role"]["id"], rb.json()["role"]["id"]
    assert {ida, idb} <= {r["id"] for r in api.get("/api/account/custom-roles").json()["roles"]}  # the org admin sees both
    world.sub, world.role = "alice", "viewer"
    ids = [r["id"] for r in api.get("/api/account/custom-roles").json()["roles"]]
    assert ids == [ida]
    assert api.get(f"/api/account/custom-roles/{idb}/history").status_code == 404
    assert api.get(f"/api/account/custom-roles/{ida}/history").status_code == 200
    # and she cannot save at the org (fail closed: a delegated administrator's capabilities are not resolved)
    assert api.post("/api/account/custom-roles", json=BODY).status_code == 403


def _narrow_priya(api, stack):
    from test_role_views_p2_pg import FINANCE
    rid = create(api, **FINANCE).json()["role"]["id"]
    api.post("/api/account/role-assignments", json={"role_id": rid, "principal_id": "priya", "node_kind": "workspace", "node_id": "ws_1"})
    return rid


def test_the_refusal_vocabulary_has_no_empty_200(api, world, stack):
    from context_compiler.dashboard.auth import create_token
    _narrow_priya(api, stack)
    c, h = stack.client, stack.h
    refused = c.post("/api/findings/k1/action", headers=h)
    assert refused.status_code == 403 and refused.json()["error"] == "capability_required" and refused.json()
    rid = next(r["id"] for r in api.get("/api/account/custom-roles").json()["roles"])
    admin = {"Authorization": "Bearer " + create_token("root", "admin"), "X-CC-Workspace": "ws_1", "X-CC-Preview-Role": rid + ";ws_1"}
    ro = c.post("/api/findings/k1/action", headers=admin)
    assert ro.status_code == 403 and ro.json() == {"error": "preview_read_only"}
    # an unknown role is a 404 with a fixed body, not an empty 200 and not a 403
    gone = c.get("/api/overview", headers={**admin, "X-CC-Preview-Role": "crole_ffffffffffffffff"})
    assert gone.status_code == 404 and gone.json()


def test_failure_mode_an_engine_error_is_a_denial(api, world, stack, monkeypatch):
    from context_compiler import role_view
    _narrow_priya(api, stack)
    monkeypatch.setattr(role_view, "_call", lambda request: {"ok": False, "error": "engine_error"})
    r = stack.client.post("/api/findings/k1/action", headers=stack.h)
    assert r.status_code in (403, 503) and r.json(), r.text  # never a pass-through


def test_failure_mode_a_lost_landing_falls_back_to_a_page_the_role_reaches(api, world, stack):
    _narrow_priya(api, stack)
    assert stack.client.get("/api/me/view", headers=stack.h).json()["landing"] == "cost"
    sql(world, "UPDATE cc_custom_roles SET capabilities = '[\"overview.view\"]'::jsonb WHERE name = 'Finance reviewer'")
    from context_compiler import custom_role_access, role_view
    custom_role_access.invalidate()
    role_view.forget_epoch()
    v = stack.client.get("/api/me/view", headers=stack.h).json()  # the profile still names `cost`, which the role no longer reaches
    assert v["landing"] in v["pages"] and v["landing"] != "cost", v
