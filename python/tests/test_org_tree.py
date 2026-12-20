"""The organization tree (plan docs/superpowers/specs/2026-11-23-organization-tree.md) on a scratch Postgres database
(never ccdb): `GET /api/account/org-tree` answers each kind of viewer through the Rust model, the route only gathers facts,
and the facts cost a fixed number of statements however many nodes there are. World: Finance (f1, f2) and Ops (o1);
`admin` org admin, `depadm` department admin of Finance, `opsadm` of Ops, `member` of f1 only."""
from __future__ import annotations

import inspect
import time
import uuid
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

fastapi = pytest.importorskip("fastapi")

from context_compiler import catalog, catalog_store as store, org_tree_api, view_level  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402

pytestmark = requires_postgres


@pytest.fixture
def tree_world(monkeypatch):
    import psycopg
    from context_compiler import delegation_store, department_store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_test_tree") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            conn.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        names = (("admin", Role.ADMIN), ("depadm", Role.VIEWER), ("opsadm", Role.VIEWER), ("member", Role.OPERATOR))
        users = {n: make_user(app, r) for n, r in names}
        with psycopg.connect(dsn) as conn:
            department_store.ensure_schema(conn)
            delegation_store.ensure_schema(conn)
            wstore.mirror_users(conn, [(users[n].name, r, True) for n, r in names], complete=False)
            org = catalog.ORG_DEFAULT
            fin = department_store.create(conn, org, {"name": "Finance"}, "setup")["id"]
            ops = department_store.create(conn, org, {"name": "Ops"}, "setup")["id"]
            made = {}
            for key, dept in (("f1", fin), ("f2", fin), ("o1", ops)):
                cat = store.create_catalog(conn, f"cat {key}", "setup")
                ns = store.create_namespace(conn, cat, f"ns {key}", "setup")
                members = [users["member"].name] if key == "f1" else []
                ws_id = wstore.create_workspace(conn, f"WS {key}", "", [{"catalog": cat, "access": "read_write"}], ns, members, [], False, "setup")
                department_store.assign(conn, org, ws_id, dept, "setup")
                made[key] = SimpleNamespace(id=ws_id, cat=cat)
            for who, dept in (("depadm", fin), ("opsadm", ops)):
                delegation_store.create(conn, org, {"principal_id": users[who].name, "role": "department_admin",
                                                    "scope_kind": "department", "scope_id": dept}, "setup", "admin")
            conn.commit()
        yield SimpleNamespace(app=app, dsn=dsn, users=users, ws={k: v.id for k, v in made.items()}, cat={k: v.cat for k, v in made.items()},
                              dept={"fin": fin, "ops": ops})


def _get(w, who, query="", **headers):
    return remote_client(w.app).get("/api/account/org-tree" + query, headers={**auth(w.users[who].token), **headers})


def _ids(r):
    return [n["id"] for n in r.json()["nodes"]]


def test_the_route_only_gathers_facts_and_calls_the_rust_binding():
    src = inspect.getsource(org_tree_api)
    handler = src[src.index("async def org_tree"):src.index("@app.put")]  # the read route only; the rename route has its own checks
    assert "_core_call" in handler
    for word in ("org_admin", "departments", "metrics", "narrow", "member_of"):
        assert word not in handler, f"decision logic in the route: {word}"
    assert "_core.org_tree_json" in src and "def tree(" not in src


def test_every_kind_of_viewer_gets_exactly_their_tree(tree_world):
    w = tree_world
    org = catalog.ORG_DEFAULT
    r = _get(w, "admin")
    assert r.status_code == 200, r.text
    got = _ids(r)
    assert {org, w.dept["fin"], w.dept["ops"]} <= set(got)
    assert r.json()["selected"]["id"] == org
    r = _get(w, "admin", f"?select={w.dept['fin']}")
    assert {w.ws["f1"], w.ws["f2"]} <= set(_ids(r)) and w.ws["o1"] not in _ids(r)
    # department admin of Finance: Finance and its workspaces; Ops and the org's totals are absent
    r = _get(w, "depadm")
    assert r.status_code == 200, r.text
    body = r.json()
    ids = _ids(r)
    assert w.dept["fin"] in ids and w.dept["ops"] not in ids
    assert body["selected"]["id"] == w.dept["fin"]
    root = next(n for n in body["nodes"] if n["id"] == org)
    assert root["selectable"] is False and root["badges"] is None
    assert "WS o1" not in r.text and w.ws["o1"] not in r.text
    assert _get(w, "depadm", f"?select={w.dept['ops']}").status_code == 403
    assert _get(w, "depadm", f"?select={org}").status_code == 403
    # a plain member: their workspace only, read-only
    r = _get(w, "member")
    assert r.status_code == 200, r.text
    assert w.ws["f1"] in _ids(r) and w.ws["f2"] not in _ids(r) and w.dept["ops"] not in _ids(r)
    assert r.json()["selected"]["editable"] is False
    # an org admin may learn a node is missing; the response code for others is 403
    assert _get(w, "admin", "?select=nope").status_code == 404
    assert _get(w, "member", "?select=nope").status_code == 403
    assert remote_client(w.app).get("/api/account/org-tree").status_code in (401, 403)


def test_the_workspace_groups_and_data_branch_load_on_expand_and_a_foreign_workspace_leaks_nothing(tree_world):
    w = tree_world
    groups = _get(w, "admin", f"?parent={w.ws['f1']}").json()["nodes"]
    assert [g["name"] for g in groups] == ["Data"] and groups[0]["id"] == f"grp:{w.ws['f1']}:data"
    kids = _get(w, "admin", f"?parent={groups[0]['id']}").json()["nodes"]
    assert [k["kind"] for k in kids] == ["catalog"] and kids[0]["name"] == "cat f1"
    ns = _get(w, "admin", f"?parent={kids[0]['id']}").json()["nodes"]
    assert [n["kind"] for n in ns] == ["namespace"] and ns[0]["name"] == "ns f1"
    # the Finance department admin cannot open an Ops workspace's groups, catalogs or agents
    assert _get(w, "depadm", f"?parent={w.ws['o1']}").status_code == 403
    assert _get(w, "depadm", f"?parent=grp:{w.ws['o1']}:data").status_code == 403
    assert _get(w, "depadm", f"?parent=cat:{w.ws['o1']}:{w.cat['o1']}").status_code == 403
    assert _get(w, "depadm", f"?parent=grp:{w.ws['o1']}:agents").status_code == 403


def _seen(dsn, ws, agent, *, cost=0.5, ago="0 seconds"):
    import psycopg
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO cc_run_agents (run_id, agent_name, workspace_id, application_id, requests, cost_usd, recorded_at, source) "
                     f"VALUES (%s, %s, %s, 'app_x', 3, %s, NOW() - INTERVAL '{ago}', 'proxy')", (str(uuid.uuid4()), agent, ws, cost))
        conn.commit()


def test_a_new_agent_appears_under_its_workspace_by_itself_with_a_new_chip(tree_world):
    w = tree_world
    f1 = w.ws["f1"]
    # no agents yet: no Agents group, and the workspace says how they get here
    assert [g["name"] for g in _get(w, "admin", f"?parent={f1}").json()["nodes"]] == ["Data"]
    note = _get(w, "admin", f"?select={f1}&tab=overview").json()["tab"]["agents_note"]
    assert note.startswith("No agents yet. They appear here automatically")
    # the first run of a new agent lands: nothing is registered, the next load shows it
    _seen(w.dsn, f1, "fresh-agent")
    groups = _get(w, "admin", f"?parent={f1}").json()["nodes"]
    assert [g["name"] for g in groups] == ["Agents", "Data"] and groups[0]["child_count"] == 1
    leaves = _get(w, "admin", f"?parent=grp:{f1}:agents").json()["nodes"]
    assert [(n["kind"], n["name"], n["chip"]) for n in leaves] == [("agent", "fresh-agent", "New")]
    assert leaves[0]["badges"]["runs"] == 1 and leaves[0]["status"]["activity"]["level"] == "ok"
    # an agent seen long ago is not new and is idle; a second run of the first one does not make a second leaf
    _seen(w.dsn, f1, "old-agent", ago="30 days")
    _seen(w.dsn, f1, "fresh-agent")
    leaves = {n["name"]: n for n in _get(w, "admin", f"?parent=grp:{f1}:agents").json()["nodes"]}
    assert set(leaves) == {"fresh-agent", "old-agent"} and leaves["fresh-agent"]["badges"]["runs"] == 2
    assert leaves["old-agent"].get("chip") is None and leaves["old-agent"]["status"]["activity"]["level"] == "none"
    # selecting it: an Overview with the figures and read-only tool provenance, links into the existing pages
    sel = _get(w, "admin", f"?select=agent:{f1}:fresh-agent&tab=overview")
    assert sel.status_code == 200, sel.text
    body = sel.json()
    assert body["selected"]["kind"] == "agent" and [c["name"] for c in body["selected"]["breadcrumb"]][-2:] == ["WS f1", "Agents"]
    assert body["tab"]["new"] is True and body["tab"]["links"][0]["to"] == f"/w/{f1}/agents"
    # visibility: Finance's department admin sees Finance agents; Ops's workspace stays closed; a member sees their workspace's
    assert _get(w, "depadm", f"?select=agent:{f1}:fresh-agent").status_code == 200
    assert _get(w, "opsadm", f"?select=agent:{f1}:fresh-agent").status_code == 403
    assert _get(w, "member", f"?parent=grp:{f1}:agents").status_code == 200
    assert _get(w, "admin", f"?select=agent:{f1}:no-such").status_code == 404


def test_agents_with_no_workspace_are_unassigned_for_org_admins_only(tree_world):
    w = tree_world
    _seen(w.dsn, "", "stray-agent")
    _seen(w.dsn, "ws_gone", "other-stray")
    root = _get(w, "admin").json()["nodes"]
    un = next(n for n in root if n["id"] == "grp:_unassigned:agents")
    assert un["name"] == "Unassigned" and un["child_count"] == 2
    kids = _get(w, "admin", "?parent=grp:_unassigned:agents").json()["nodes"]
    assert {k["name"] for k in kids} == {"stray-agent", "other-stray"} and all(k["chip"] == "New" for k in kids)
    assert not any(n["id"] == "grp:_unassigned:agents" for n in _get(w, "depadm").json()["nodes"])
    assert _get(w, "depadm", "?parent=grp:_unassigned:agents").status_code == 403


def test_search_and_counts_and_unknown_tab(tree_world):
    w = tree_world
    r = _get(w, "admin", "?q=ws f2")
    assert w.ws["f2"] in _ids(r) and w.dept["fin"] in _ids(r)
    assert _get(w, "depadm", "?q=ws o1").json()["nodes"] == []
    r = _get(w, "admin")
    fin = next(n for n in r.json()["nodes"] if n["id"] == w.dept["fin"])
    assert fin["badges"]["workspaces"] == 2
    assert _get(w, "admin", "?tab=nope").status_code == 422


class _Counting:
    """A connection wrapper that counts statements."""

    def __init__(self, conn):
        self.conn, self.n = conn, 0

    def execute(self, *a, **k):
        self.n += 1
        return self.conn.execute(*a, **k)

    def rollback(self):
        return self.conn.rollback()

    def __getattr__(self, name):
        return getattr(self.conn, name)


def test_a_large_tree_costs_a_fixed_number_of_statements(monkeypatch):
    """50 departments and 1,000 workspaces: the fact groups are one statement each, none per node; first screen is fast."""
    import psycopg
    from context_compiler import department_store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_test_treebig") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(SCHEMA_SQL)
            store.ensure_schema(conn)
            department_store.ensure_schema(conn)
            org = catalog.ORG_DEFAULT
            for d in range(50):
                conn.execute("INSERT INTO cc_departments(department_id, org_id, name, created_by) VALUES (%s, %s, %s, 'setup')", (f"dep_{d:02}", org, f"Dept {d:02}"))
                for k in range(20):
                    wid = f"ws_{d:02}_{k:02}"
                    conn.execute("INSERT INTO cc_workspaces(workspace_id, org_id, name, created_by) VALUES (%s, %s, %s, 'setup')", (wid, org, wid))
                    conn.execute("INSERT INTO cc_workspace_departments(workspace_id, org_id, department_id, updated_by) VALUES (%s, %s, %s, 'setup')", (wid, org, f"dep_{d:02}"))
            conn.commit()
            from context_compiler.dashboard import scope
            principal = {"sub": "admin", "role": "admin"}
            snap = store.SnapshotCache("shared").get(conn)
            _who, who2 = scope.principal_of(conn, principal)
            counted = _Counting(conn)
            t0 = time.perf_counter()
            facts = view_level.gather_facts(counted, snap, principal, who2, frozenset())
            gather_statements = counted.n
            counted.n = 0
            facts["data"] = org_tree_api.node_data(counted)
            from context_compiler import org_tree_tabs
            org_tree_tabs.add_facts(counted, facts, {"parent": "", "select": ""}, {}, True)
            data_statements = counted.n
            out = org_tree_api._core_call({"facts": {**facts, "org": {"id": org, "name": "Org"}}, "request": {}})
            took = time.perf_counter() - t0
            conn.rollback()
    assert len(facts["workspaces"]) == 1000 and len(facts["departments"]) == 51  # 50 plus the default General
    assert gather_statements <= 4, f"facts cost {gather_statements} statements: one per group, never per node"
    assert data_statements <= 12, f"node data cost {data_statements} statements"
    assert len(out["nodes"]) == 51 and out["pages"][catalog.ORG_DEFAULT]["next"] == "50"  # the root and the first page of 50 departments, no workspace
    assert took < 3.0, f"first screen took {took:.2f}s (SQL included, scratch database)"


def test_members_tab_carries_provenance_from_every_layer(tree_world):
    w = tree_world
    r = _get(w, "admin", f"?select={w.ws['f1']}&tab=members")
    assert r.status_code == 200, r.text
    tab = r.json()["tab"]
    rows = {x["person"]: x for x in tab["rows"]}
    member, depadm, admin = rows[w.users["member"].name], rows[w.users["depadm"].name], rows[w.users["admin"].name]
    assert (member["here"], member["level"], member["editable"]) == ("set_here", "Workspace", True)
    assert (depadm["here"], depadm["level"], depadm["editable"]) == ("inherited", "Department", False)
    assert (admin["here"], admin["level"]) == ("inherited", "Organization")
    assert {o["value"] for o in tab["options"]["roles"]} == {"user", "admin"}, "roles are a dropdown from Rust"
    # the department node lists the workspace members below it
    d = _get(w, "admin", f"?select={w.dept['fin']}&tab=members").json()["tab"]["rows"]
    assert {x["here"] for x in d if x["person"] == w.users["member"].name} == {"below"}
    assert any(x["here"] == "set_here" and x["person"] == w.users["depadm"].name for x in d)
    # a plain member sees the list read-only; another department's tab is refused
    m = _get(w, "member", f"?select={w.ws['f1']}&tab=members").json()["tab"]
    assert m["editable"] is False and not any(x["editable"] for x in m["rows"])
    assert _get(w, "depadm", f"?select={w.ws['o1']}&tab=members").status_code == 403


def test_budget_connectors_and_compliance_tabs(tree_world):
    w = tree_world
    c = remote_client(w.app)
    for ws, limit in ((w.ws["f1"], "100.00"), (w.ws["f2"], "50.00")):
        r = c.put(f"/api/account/budgets/{ws}", json={"limit_usd": limit, "warn_pct": 80, "enforce": "block"}, headers=auth(w.users["admin"].token))
        assert r.status_code == 200, r.text
    b = _get(w, "admin", f"?select={w.ws['f1']}&tab=cost").json()["tab"]
    assert b["current"]["limit_usd"] == 100.0 and b["current"]["enforce"] == "block"
    assert b["settings"][0]["editable"] is True and {o["value"] for o in b["options"]["enforce"]} == {"warn", "block"}
    d = _get(w, "admin", f"?select={w.dept['fin']}&tab=cost").json()["tab"]
    assert d["derived"]["limit_usd"] == 150.0 and d["settings"][0]["here"] == "not_overridable" and d["settings"][0]["editable"] is False
    assert {x["id"] for x in d["children"]} == {w.ws["f1"], w.ws["f2"]}
    o = _get(w, "admin", f"?select={w.dept['ops']}&tab=cost").json()["tab"]
    assert o["derived"]["limit_usd"] is None and o["derived"]["unbudgeted"] == 1
    # the dot in the tree comes from the same budgets
    tree = _get(w, "admin").json()["nodes"]
    assert next(n for n in tree if n["id"] == w.dept["fin"])["status"]["budget"]["level"] == "ok"
    # a plain member reads their workspace's budget, read-only with a reason
    m = _get(w, "member", f"?select={w.ws['f1']}&tab=cost").json()["tab"]
    assert m["settings"][0]["editable"] is False and m["settings"][0]["why"]
    # connectors and compliance: org-level, never editable below the organization, with the reason
    for tab in ("connectors", "compliance"):
        t = _get(w, "admin", f"?select={w.dept['fin']}&tab={tab}")
        assert t.status_code == 200, t.text
        assert t.json()["tab"]["editable"] is False and "Not overridable here" in t.json()["tab"]["why"]
        assert _get(w, "depadm", f"?select={w.ws['o1']}&tab={tab}").status_code == 403


def _switch(w, who, **body):
    return remote_client(w.app).post("/api/features/switch", json={"confirm": True, **body}, headers=auth(w.users[who].token))


def _feature(w, who, node, fid="quality_monitor"):
    tab = _get(w, who, f"?select={node}&tab=features").json()["tab"]
    return next(r for r in tab["rows"] if r["key"] == fid), tab


def test_features_tab_cascades_org_department_workspace_with_provenance(tree_world):
    w = tree_world
    org = catalog.ORG_DEFAULT
    row, tab = _feature(w, "admin", w.ws["f1"])
    assert (row["value"], row["here"], row["editable"]) == ("on", "inherited", True)
    assert tab["department_rung"] is True and tab["scope"] == {"level": "workspace", "id": w.ws["f1"], "org_id": org}
    r = remote_client(w.app).post("/api/features/override", json={"id": "quality_monitor", "override_at": "workspace", "confirm": True}, headers=auth(w.users["admin"].token))
    assert r.status_code == 200, r.text  # the organization allows overriding down to workspaces
    # the department rung: switching Finance off is stored, shows set on the department and not overridable below
    r = _switch(w, "admin", id="quality_monitor", desired="off", scope="department", department_id=w.dept["fin"])
    assert r.status_code == 200, r.text
    row, _ = _feature(w, "admin", w.dept["fin"])
    assert (row["value"], row["here"], row["source"]["node_id"]) == ("off", "overridden", w.dept["fin"])
    row, _ = _feature(w, "admin", w.ws["f1"])
    assert (row["value"], row["here"], row["editable"], row["code"]) == ("off", "not_overridable", False, "above_policy")
    assert row["source"] == {"level": "department", "node_id": w.dept["fin"], "name": "Finance"}
    row, _ = _feature(w, "admin", w.ws["o1"])
    assert row["value"] == "on", "a sibling department is untouched"
    # a workspace under an off department cannot widen it: the existing endpoint refuses with the Rust reason
    r = _switch(w, "admin", id="quality_monitor", desired="on", scope="workspace", workspace_id=w.ws["f1"])
    assert r.status_code == 409 and r.json()["plan"]["blocks"][0]["code"] == "not_narrowing"
    # an org-level off wins over everything below and shows as the org's
    assert _switch(w, "admin", id="quality_monitor", desired="off", scope="org").status_code == 200
    row, _ = _feature(w, "admin", w.dept["fin"])
    assert (row["here"], row["source"]["level"]) == ("not_overridable", "org")
    # the request gate sees the department rung too: the narrowing resolves for a workspace of that department
    from context_compiler import feature_control as fc
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        assert fc.narrowings_for_workspace(conn, w.ws["f2"], org)["quality_monitor"] == "org"
        assert fc.narrowings(conn, org, w.ws["f2"])["quality_monitor"] == "org"


def test_the_organization_has_an_editable_name_everywhere_it_is_shown(tree_world):
    w = tree_world
    c = remote_client(w.app)
    org = catalog.ORG_DEFAULT
    # a fresh organization carries the seed placeholder: the tree says "Your organization" and invites a name
    first = _get(w, "admin").json()
    root = next(n for n in first["nodes"] if n["id"] == org)
    assert root["name"] == "Your organization" and root["named"] is False
    assert first["selected"]["can_rename"] is True and first["selected"]["named"] is False
    # only an org admin renames; the Rust rule trims and bounds
    h = auth(w.users["admin"].token)
    assert c.put("/api/account/org-name", json={"name": "   "}, headers=h).status_code == 422
    assert c.put("/api/account/org-name", json={"name": "x" * 81}, headers=h).json()["code"] == "too_long"
    assert c.put("/api/account/org-name", json={"name": "a\nb"}, headers=h).json()["code"] == "control_chars"
    assert c.put("/api/account/org-name", json={"name": "Acme", "extra": 1}, headers=h).status_code == 422
    assert c.put("/api/account/org-name", json={"name": "Acme"}, headers=auth(w.users["depadm"].token)).status_code == 403
    assert c.put("/api/account/org-name", json={"name": "Acme"}, headers=auth(w.users["member"].token)).status_code == 403
    r = c.put("/api/account/org-name", json={"name": "  Acme Corp  "}, headers=h)
    assert r.status_code == 200 and r.json() == {"ok": True, "name": "Acme Corp"}
    # the name reaches the tree root, the breadcrumb of a department admin, and the context the dashboard reads
    again = _get(w, "admin").json()
    assert next(n for n in again["nodes"] if n["id"] == org)["name"] == "Acme Corp" and again["selected"]["named"] is True
    dep = _get(w, "depadm").json()
    assert next(n for n in dep["nodes"] if n["id"] == org)["name"] == "Acme Corp" and dep["selected"]["can_rename"] is False
    assert c.get("/api/catalog/context", headers=h).json()["org_name"] == "Acme Corp"
    # the change is in the audit log
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        rows = conn.execute("SELECT detail FROM cc_audit_log WHERE action = 'org.rename'").fetchall()
    assert len(rows) == 1 and "Acme Corp" in rows[0][0]


def test_view_as_shows_exactly_the_tree_of_the_previewed_role_read_only(tree_world):
    w = tree_world
    c = remote_client(w.app)
    r = c.post("/api/me/view-as", json={"kind": "department", "department": w.dept["fin"], "workspace": ""}, headers=auth(w.users["admin"].token))
    assert r.status_code == 200, r.text
    va = {"X-CC-View-As": r.json()["session"]}
    preview = _get(w, "admin", "", **va)
    real = _get(w, "depadm")
    assert preview.status_code == 200, preview.text
    assert [n["id"] for n in preview.json()["nodes"]] == [n["id"] for n in real.json()["nodes"]], "the same node ids as the real department admin's"
    assert preview.json()["viewer"]["read_only"] is True and preview.json()["selected"]["editable"] is False
    assert preview.json()["selected"]["can_rename"] is False
    tab = _get(w, "admin", f"?select={w.dept['fin']}&tab=features", **va).json()["tab"]
    assert not any(row["editable"] for row in tab["rows"]), "nothing can be changed in a preview"
    assert _get(w, "admin", f"?select={w.dept['ops']}", **va).status_code == 403, "the sibling department stays closed"
    # a write is refused by the preview itself
    assert c.put("/api/account/org-name", json={"name": "Nope"}, headers={**auth(w.users["admin"].token), **va}).status_code == 403


def test_monitor_and_cost_tabs_are_per_node_and_lazy(tree_world, monkeypatch):
    """The Monitor and Cost tabs of each node: offered by level and viewer, 403 level_not_allowed where the node is not the viewer's, and
    the old `tab=budget` key still opens Cost. Model spend is read only when the Cost tab is asked for."""
    from context_compiler import cost_store
    w = tree_world
    keys = lambda who, node: [t["key"] for t in _get(w, who, f"?select={node}").json()["tabs"]]  # noqa: E731
    for node in (catalog.ORG_DEFAULT, w.dept["fin"], w.ws["f1"]):
        assert "monitor" in keys("admin", node) and "cost" in keys("admin", node) and "budget" not in keys("admin", node)
    assert "monitor" in keys("depadm", w.dept["fin"]) and "monitor" in keys("depadm", w.ws["f1"])
    assert "monitor" not in keys("member", w.ws["f1"]) and "cost" in keys("member", w.ws["f1"])
    assert _get(w, "member", f"?select={w.ws['f1']}&tab=monitor").status_code == 403
    assert _get(w, "depadm", f"?select={w.ws['o1']}&tab=monitor").status_code == 403
    assert _get(w, "depadm", f"?select={w.ws['o1']}&tab=cost").status_code == 403
    mon = _get(w, "admin", f"?select={w.dept['fin']}&tab=monitor").json()["tab"]
    assert mon["api"] == f"/api/monitor/departments/{w.dept['fin']}" and mon["links"][0]["to"].endswith("?looking=department")
    org = _get(w, "admin", f"?select={catalog.ORG_DEFAULT}&tab=cost").json()["tab"]
    assert org["key"] == "cost" and {d["id"] for d in org["departments"]} >= {w.dept["fin"], w.dept["ops"]}
    assert _get(w, "admin", f"?select={w.ws['f1']}&tab=budget").json()["tab"]["key"] == "cost"
    calls = []
    real = cost_store.workspace_spend
    monkeypatch.setattr(cost_store, "workspace_spend", lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    _get(w, "admin", f"?select={w.ws['f1']}&tab=members")
    base = len(calls)
    _get(w, "admin", f"?select={w.ws['f1']}&tab=cost")
    assert len(calls) - base == base + 1, "the Cost tab reads month spend once more than any other tab"
