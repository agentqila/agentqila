"""The pending-fix bundle on a scratch Postgres database (never ccdb): a department admin edits budgets and feature switches of the
workspaces of their own department only (Rust delegated rules: department.policy, cross_department, never above their level;
every change audited), and the organization tree's agent and workflow leaves carry their incident dot, guard blocks and pending
approvals from existing data at a fixed number of statements. World: test_org_tree.tree_world (Finance f1 f2, Ops o1; `depadm`
department admin of Finance, `opsadm` of Ops, `member` of f1)."""
from __future__ import annotations

import uuid

import pytest

from _scratch_pg import requires_postgres

fastapi = pytest.importorskip("fastapi")

from context_compiler import catalog  # noqa: E402
from _dash import auth, remote_client  # noqa: E402
from test_org_tree import _Counting, _feature, _get, _switch, tree_world  # noqa: E402,F401

pytestmark = requires_postgres


def _audit(dsn, action):
    import psycopg
    with psycopg.connect(dsn) as conn:
        return conn.execute("SELECT actor, resource_id, detail FROM cc_audit_log WHERE action = %s ORDER BY id", (action,)).fetchall()


def test_a_department_admin_edits_budgets_of_their_own_departments_workspaces_only(tree_world):
    w = tree_world
    c = remote_client(w.app)
    dep, ops, member = (auth(w.users[n].token) for n in ("depadm", "opsadm", "member"))
    body = {"limit_usd": "40.00", "warn_pct": 70, "enforce": "warn"}
    f1, f2, o1 = w.ws["f1"], w.ws["f2"], w.ws["o1"]
    # the tree says so first: editable in their department; another department is not even visible; a member only looks
    assert _get(w, "depadm", f"?select={f1}&tab=budget").json()["tab"]["settings"][0]["editable"] is True
    assert _get(w, "depadm", f"?select={o1}&tab=budget").status_code == 403
    assert _get(w, "member", f"?select={f1}&tab=budget").json()["tab"]["settings"][0]["editable"] is False
    # the endpoint agrees: own department 200, another department 403 cross_department, others refused
    assert c.put(f"/api/account/budgets/{f1}", json=body, headers=dep).status_code == 200
    assert c.put(f"/api/account/budgets/{f2}", json=body, headers=dep).status_code == 200
    r = c.put(f"/api/account/budgets/{o1}", json=body, headers=dep)
    assert (r.status_code, r.json()["error"]) == (403, "cross_department")
    assert c.put(f"/api/account/budgets/{f1}", json=body, headers=ops).status_code == 403
    assert c.put(f"/api/account/budgets/{f1}", json=body, headers=member).status_code == 403
    assert _get(w, "depadm", f"?select={f1}&tab=budget").json()["tab"]["current"]["limit_usd"] == 40.0
    assert c.delete(f"/api/account/budgets/{o1}", headers=dep).status_code == 403
    assert c.delete(f"/api/account/budgets/{f1}", headers=dep).status_code == 200
    # the org-wide list stays an org admin's page
    assert c.get("/api/account/budgets", headers=dep).status_code == 403
    # audited: the delegated allow and the budget change itself, both by the department admin
    name = w.users["depadm"].name
    allows = [r for r in _audit(w.dsn, "delegated_allow") if r[0] == name]
    assert len(allows) >= 3 and all("delegated_role=department_admin" in r[2] for r in allows)
    assert [r[1] for r in _audit(w.dsn, "budget.set") if r[0] == name] == [f1, f2]
    assert [r[1] for r in _audit(w.dsn, "budget.delete") if r[0] == name] == [f1]


def test_a_department_admin_switches_features_of_their_own_department_never_above(tree_world):
    w = tree_world
    f1, o1 = w.ws["f1"], w.ws["o1"]
    # the organization allows workspace-level overrides of this feature first (otherwise the switch is refused as
    # override_not_allowed: the feature is set by the organization)
    allow = remote_client(w.app).post("/api/features/override", headers=auth(w.users["admin"].token),
                                      json={"id": "quality_monitor", "override_at": "workspace", "confirm": True})
    assert allow.status_code == 200, allow.text
    row, tab = _feature(w, "depadm", f1)
    assert tab["editable"] is True and row["editable"] is True, "the tree offers the control to the department's admin"
    r = _switch(w, "depadm", id="quality_monitor", desired="off", scope="workspace", workspace_id=f1)
    assert r.status_code in (200, 202), r.text
    # another department: refused with the Rust reason
    r = _switch(w, "depadm", id="quality_monitor", desired="off", scope="workspace", workspace_id=o1)
    assert (r.status_code, r.json()["error"]) == (403, "cross_department")
    # the organization, the instance and the emergency kill are an org admin's; so is a department that is not theirs
    for body in ({"scope": "org"}, {"scope": "instance"}, {"scope": "workspace", "workspace_id": f1, "kill": True},
                 {"scope": "department", "department_id": w.dept["ops"]}):
        r = _switch(w, "depadm", id="quality_monitor", desired="off", **body)
        assert r.status_code == 403, (body, r.text)
    assert _switch(w, "depadm", id="quality_monitor", desired="off", scope="org").json()["error"] == "org_level_needs_org_admin"
    # another department's admin and a plain member are refused on f1
    assert _switch(w, "opsadm", id="quality_monitor", desired="off", scope="workspace", workspace_id=f1).status_code == 403
    assert _switch(w, "member", id="quality_monitor", desired="off", scope="workspace", workspace_id=f1).status_code == 403
    # the plan preview follows the same rule
    plan = remote_client(w.app).post("/api/features/plan", json={"id": "quality_monitor", "desired": "off", "scope": "workspace", "workspace_id": o1},
                                     headers=auth(w.users["depadm"].token))
    assert plan.status_code == 403
    # audited: the feature change (or the request waiting for a second approver) and the delegated allow, by the department admin
    name = w.users["depadm"].name
    assert any(r[0] == name for r in _audit(w.dsn, "feature.set") + _audit(w.dsn, "feature.request"))
    assert any(r[0] == name for r in _audit(w.dsn, "delegated_allow"))


def test_a_leaf_shows_its_incidents_guard_blocks_and_pending_approvals(tree_world):
    import psycopg
    from context_compiler import approvals_backend as ab, org_tree_agents
    w = tree_world
    f1 = w.ws["f1"]
    run_hot, run_quiet = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(w.dsn) as conn:
        for run, agent in ((run_hot, "hot-agent"), (run_quiet, "quiet-agent")):
            conn.execute("INSERT INTO cc_run_agents (run_id, agent_name, workspace_id, application_id, requests, cost_usd, source) "
                         "VALUES (%s, %s, %s, 'app_x', 1, 0.1, 'proxy')", (run, agent, f1))
        inc = conn.execute("INSERT INTO cc_incidents (workspace_id, title, severity, signature, first_seen, last_seen) "
                           "VALUES (%s, 't', 'critical', 'sig1', NOW(), NOW()) RETURNING id", (f1,)).fetchone()[0]
        conn.execute("INSERT INTO cc_incident_links (workspace_id, incident_id, run_id) VALUES (%s, %s, %s)", (f1, inc, run_hot))
        for _ in range(2):
            conn.execute("INSERT INTO cc_guard_events (run_id, root_run_id, kind, action) VALUES (%s, %s, 'loop', 'block')", (run_hot, run_hot))
        conn.execute("INSERT INTO cc_guard_events (run_id, root_run_id, kind, action) VALUES (%s, %s, 'loop', 'warn')", (run_quiet, run_quiet))
        conn.commit()
    leaves = {n["name"]: n for n in _get(w, "admin", f"?parent=grp:{f1}:agents").json()["nodes"]}
    assert leaves["hot-agent"]["status"]["incidents"]["level"] == "bad"
    assert leaves["hot-agent"]["badges"]["incidents"] == 1 and leaves["hot-agent"]["badges"]["blocks"] == 2
    assert leaves["quiet-agent"]["status"]["incidents"]["level"] == "ok" and leaves["quiet-agent"]["badges"]["blocks"] == 0
    tab = _get(w, "admin", f"?select=agent:{f1}:hot-agent&tab=overview").json()["tab"]
    facts = {r["label"]: r["value"] for r in tab["facts"]}
    assert facts["Open incidents"] == 1 and facts["Guard blocks (7 days)"] == 2
    assert tab["status"]["incidents"]["level"] == "bad"
    assert {"label": "Open incidents", "to": f"/w/{f1}/incidents"} in tab["links"] and any(l["to"] == f"/w/{f1}/guard" for l in tab["links"])
    assert tab["pending_approvals"] is None, "no approvals backend is connected: the page says where to look"
    # a connected approvals backend: the open requests named for this agent are counted (one call, for the one selected leaf)
    fake = ab.FakeApprovalsBackend()
    fake.seed(name="hot-agent", scope=f1, org=catalog.ORG_DEFAULT)
    fake.seed(name="other", scope=f1, org=catalog.ORG_DEFAULT)
    w.app.state.approvals_backend = fake
    assert _get(w, "admin", f"?select=agent:{f1}:hot-agent&tab=overview").json()["tab"]["pending_approvals"] == 1
    # the figures cost a fixed number of statements however many agents a page holds (no N+1)
    with psycopg.connect(w.dsn) as conn:
        for i in range(30):
            conn.execute("INSERT INTO cc_run_agents (run_id, agent_name, workspace_id, application_id, requests, cost_usd, source) "
                         "VALUES (%s, %s, %s, 'app_x', 1, 0.1, 'proxy')", (str(uuid.uuid4()), f"bulk-{i}", f1))
        conn.commit()
        counted = _Counting(conn)
        items = org_tree_agents.agent_children(counted, f1, 0)
        assert len(items) >= 32 and counted.n <= 4, f"a page of {len(items)} agents cost {counted.n} statements"
        conn.rollback()
