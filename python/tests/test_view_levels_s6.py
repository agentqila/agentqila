"""View levels S6 (docs/superpowers/specs/2026-11-23-view-granularity-audit.md): the Admin lists state the level each row sits
at (GET /api/account/levels, decided by Rust `view_scopes.principal_levels`), the console's scope words include
`department`, and the write side stays inside the layer: a department admin cannot change the organization layer or
another department (the Rust delegated rules `cross_department` and the route table, reused, not re-implemented)."""
from __future__ import annotations

import re
from pathlib import Path

from _scratch_pg import requires_postgres
from test_view_levels import _get, levels_world  # noqa: F401 - the fixture and helpers of the S1 to S4 tests

ROOT = Path(__file__).resolve().parents[2]


def test_the_console_knows_the_department_scope_word():
    text = (ROOT / "dashboard/src/ds/adminLayout.js").read_text(encoding="utf-8")
    assert re.search(r"export const SCOPES = \{[^}]*department: 'Department'", text)
    assert re.search(r"^  departments: \{[^\n]*scope: 'department'", text, re.M)


@requires_postgres
def test_the_level_of_each_person_is_the_highest_grant(levels_world):
    w = levels_world
    body = _get(w, "admin", "/api/account/levels").json()
    users = body["users"]
    assert users[w.users["admin"].name]["level"] == "organization"
    dep = users[w.users["depadm"].name]
    assert dep["level"] == "department" and dep["detail"] == "Finance" and dep["label"] == "Department"
    assert users[w.users["opsadm"].name]["detail"] == "Ops"
    mem = users[w.users["member"].name]
    assert mem["level"] == "workspace" and mem["label"] == "Workspace"
    assert body["groups"] == {} or all(v["level"] in ("workspace", "personal") for v in body["groups"].values())


@requires_postgres
def test_the_levels_route_is_an_admin_console_read(levels_world):
    w = levels_world
    for who in ("member", "depadm"):
        assert _get(w, who, "/api/account/levels").status_code == 403, who


@requires_postgres
def test_a_department_admin_stays_inside_their_layer_on_the_write_side(levels_world):
    w = levels_world
    # another department's policy: refused by the delegated rules (cross_department), never written
    r = _get(w, "depadm", f"/api/account/departments/{w.dept['ops']}/policy")
    assert r.status_code == 403, r.text
    # the organization layer: settings the org admin owns are not reachable by delegation at all
    for path in ("/api/account/settings", "/api/account/org-name"):
        r = _get(w, "depadm", path)
        assert r.status_code in (403, 404, 405), (path, r.status_code)
    # their own department's policy is readable by them (the layer they manage)
    assert _get(w, "depadm", f"/api/account/departments/{w.dept['fin']}/policy").status_code == 200
    # writes: another department is refused whatever the body; their own is admitted by the delegated decision (it may
    # still answer 400/409 for the body, never 403)
    from _dash import auth, remote_client
    c, h = remote_client(w.app), auth(w.users["depadm"].token)
    body = {"expected_version": 1, "policy": {}}
    assert c.put(f"/api/account/departments/{w.dept['ops']}/policy", json=body, headers=h).status_code == 403
    assert c.put(f"/api/account/departments/{w.dept['fin']}/policy", json=body, headers=h).status_code != 403
    assert c.put("/api/account/org-name", json={"name": "Hijacked"}, headers=h).status_code in (403, 404)


@requires_postgres
def test_workspace_and_department_columns_options_and_filter(levels_world):
    """The Users and Groups pages' Workspace and Department columns, the filter options and the filter predicate: derived,
    never stored (workspaces from membership, departments from the workspaces' departments and delegations); decided by
    Rust (`view_scopes.principal_levels`), gathered here."""
    w = levels_world
    body = _get(w, "admin", "/api/account/levels").json()
    mem = body["users"][w.users["member"].name]
    assert [x["id"] for x in mem["workspaces"]] == [w.ws["f1"]]
    assert [x["name"] for x in mem["departments"]] == ["Finance"]  # the department of a workspace they belong to
    assert mem["workspace_chips"]["more"] == 0 and len(mem["workspace_chips"]["shown"]) == 1
    ops = body["users"][w.users["opsadm"].name]
    assert ops["workspaces"] == [] and [x["name"] for x in ops["departments"]] == ["Ops"]  # a delegation alone
    # the options are what the viewer may see: an org admin sees every workspace and department
    opts = body["options"]
    assert set(w.ws.values()) <= {x["id"] for x in opts["workspaces"]}  # (and the install's own default workspace)
    assert {"Finance", "Ops"} <= {x["name"] for x in opts["departments"]}
    assert "matches" not in body
    # the filter: any-of within a dimension, both dimensions together
    assert _get(w, "admin", f"/api/account/levels?workspace={w.ws['f1']}").json()["matches"] == [w.users["member"].name]
    assert _get(w, "admin", f"/api/account/levels?department={w.dept['ops']}").json()["matches"] == [w.users["opsadm"].name]
    both = _get(w, "admin", f"/api/account/levels?workspace={w.ws['f1']}&department={w.dept['ops']}").json()["matches"]
    assert both == []
    nobody = set(_get(w, "admin", "/api/account/levels?workspace=__none__").json()["matches"])
    assert w.users["depadm"].name in nobody and w.users["member"].name not in nobody
