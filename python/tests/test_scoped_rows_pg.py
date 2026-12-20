"""Workspace, department and owner filters of the admin lists (org Tools, Reconciliation by workspace, the audit log) on a
scratch Postgres database (never ccdb). Which workspaces and departments a row belongs to, who may see it and the filter are
Rust's answer (`view_scopes.row_scopes`); these tests drive the Python gatherers and routes over the same world as the view
level tests: Finance (ws_f1, ws_f2), Ops (ws_o1), a department admin of each."""
from __future__ import annotations

import json

from _scratch_pg import requires_postgres
from test_view_levels import _get, levels_world  # noqa: F401 - the fixture and helpers of the view level tests

from context_compiler import reconcile as rc
from context_compiler import scoped_rows
from context_compiler import tool_access_store as tstore


def _ns(w, key):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        return conn.execute("SELECT namespace_id FROM cc_namespaces WHERE name = %s", (f"ns {key}",)).fetchone()[0]


def _register_tools(w):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        fin = tstore.register_tool(conn, _ns(w, "f1"), "tool", "fin_lookup", "", w.users["admin"].name)
        ops = tstore.register_tool(conn, _ns(w, "o1"), "tool", "ops_lookup", "", "someone-else")
        conn.commit()
    return fin, ops


def _tools(w, query=""):
    r = _get(w, "admin", "/api/account/tools" + query)
    assert r.status_code == 200, r.text
    return r.json()


@requires_postgres
def test_org_tools_carry_workspace_department_and_owner_and_filter_on_each(levels_world):
    w = levels_world
    fin, ops = _register_tools(w)
    body = _tools(w)
    assert {t["asset_id"] for t in body["tools"]} >= {fin, ops} and body["filtered"] is False
    by_id = {t["asset_id"]: t for t in body["tools"]}
    assert [x["name"] for x in by_id[fin]["scope"]["departments"]] == ["Finance"]
    assert [x["name"] for x in by_id[ops]["scope"]["departments"]] == ["Ops"]
    # the options are the server's: every workspace and department, the owners of the rows shown
    assert {x["id"] for x in body["options"]["workspaces"]} >= {w.ws["f1"], w.ws["f2"], w.ws["o1"]}
    assert {x["name"] for x in body["options"]["departments"]} >= {"Finance", "Ops"}
    assert {x["id"] for x in body["options"]["owners"]} >= {w.users["admin"].name, "someone-else"}
    # workspace, department and owner narrow it; all three together are an intersection
    got = lambda q: {t["asset_id"] for t in _tools(w, q)["tools"]} & {fin, ops}  # noqa: E731
    assert got(f"?workspace={w.ws['f1']}") == {fin}
    assert got(f"?workspace={w.ws['o1']}") == {ops}
    assert got(f"?department={w.dept['ops']}") == {ops}
    assert got(f"?workspace={w.ws['f1']},{w.ws['o1']}") == {fin, ops}
    assert got("?owner=someone-else") == {ops}
    assert got(f"?department={w.dept['fin']}&owner=someone-else") == set()
    assert _tools(w, f"?workspace={w.ws['f1']}")["filtered"] is True
    # a filter that matches nothing is an empty list, never an error
    assert _tools(w, "?workspace=ws_nope")["tools"] == []


@requires_postgres
def test_the_tools_route_stays_an_org_admin_read(levels_world):
    w = levels_world
    for who in ("depadm", "member"):
        assert _get(w, who, "/api/account/tools").status_code == 403, who


@requires_postgres
def test_audit_rows_say_which_workspace_and_department_they_are_about(levels_world):
    import psycopg
    from context_compiler import catalog
    w = levels_world
    with psycopg.connect(w.dsn) as conn:
        for res, action in ((w.ws["f1"], "ws_edit"), (w.ws["o1"], "ws_edit"), (w.dept["fin"], "dept_edit"), ("some-user", "user_edit")):
            conn.execute("INSERT INTO cc_audit_log (org_id, action, resource_id, actor, detail) VALUES (%s, %s, %s, 'seed', %s)",
                         (catalog.ORG_DEFAULT, action, res, f"seed {res}"))
        conn.commit()
    plain = _get(w, "admin", "/api/audit?limit=100")
    assert plain.status_code == 200 and all("scope" not in r for r in plain.json())  # no filter: today's rows, untouched
    rows = _get(w, "admin", "/api/audit?limit=100&scopes=1").json()
    seeded = {r["resource_id"]: r for r in rows if r["actor"] == "seed"}
    assert [x["name"] for x in seeded[w.ws["f1"]]["scope"]["departments"]] == ["Finance"]
    assert [x["id"] for x in seeded[w.ws["o1"]]["scope"]["workspaces"]] == [w.ws["o1"]]
    assert seeded[w.dept["fin"]]["scope"]["workspaces"] == [] and seeded[w.dept["fin"]]["scope"]["departments"][0]["name"] == "Finance"
    assert seeded["some-user"]["scope"] == {**seeded["some-user"]["scope"], "workspaces": [], "departments": []}
    ids = lambda q: {r["resource_id"] for r in _get(w, "admin", "/api/audit?limit=100&" + q).json() if r["actor"] == "seed"}  # noqa: E731
    assert ids(f"workspace={w.ws['f1']}") == {w.ws["f1"]}
    assert ids(f"department={w.dept['fin']}") == {w.ws["f1"], w.dept["fin"]}
    assert ids("workspace=__none__") == {"some-user", w.dept["fin"]}
    assert ids(f"workspace={w.ws['o1']}&department={w.dept['fin']}") == set()


@requires_postgres
def test_the_recorded_side_of_an_import_is_split_by_workspace_and_rolled_up_by_department(levels_world):
    import psycopg
    w = levels_world
    imp = {"period_start": "2000-01-01", "period_end": "2100-01-01"}
    org = {"org_wide": True, "workspaces": [], "departments": []}
    with psycopg.connect(w.dsn) as conn:
        full = rc.workspace_split(conn, imp, org, None)
        by_ws = {r["workspace_id"]: r for r in full["rows"]}
        assert by_ws[w.ws["f1"]]["requests"] == 3 and by_ws[w.ws["f2"]]["requests"] == 2 and by_ws[w.ws["o1"]]["requests"] == 4
        assert [x["name"] for x in by_ws[w.ws["f1"]]["scope"]["departments"]] == ["Finance"]
        roll = {d["name"]: d for d in full["rollup"]["by_department"]}
        assert roll["Finance"]["sums"]["requests"] == 5 and roll["Ops"]["sums"]["requests"] == 4
        assert full["rollup"]["total"]["sums"]["requests"] == 9 and full["filtered"] is False
        # the filter: by department, by workspace; the roll-up covers what is kept
        fin = rc.workspace_split(conn, imp, org, scoped_rows.filter_of("", w.dept["fin"]))
        assert {r["workspace_id"] for r in fin["rows"]} == {w.ws["f1"], w.ws["f2"]} and fin["filtered"] is True
        assert fin["rollup"]["total"]["sums"]["requests"] == 5
        one = rc.workspace_split(conn, imp, org, scoped_rows.filter_of(w.ws["o1"], ""))
        assert [r["workspace_id"] for r in one["rows"]] == [w.ws["o1"]]
        # a department admin: only their department is shown and offered, a filter outside it matches nothing
        dep = {"org_wide": False, "workspaces": [w.ws["f1"], w.ws["f2"]], "departments": [w.dept["fin"]]}
        mine = rc.workspace_split(conn, imp, dep, None)
        assert {r["workspace_id"] for r in mine["rows"]} == {w.ws["f1"], w.ws["f2"]}
        assert {x["id"] for x in mine["options"]["workspaces"]} == {w.ws["f1"], w.ws["f2"]}
        assert [x["name"] for x in mine["options"]["departments"]] == ["Finance"]
        assert [d["name"] for d in mine["rollup"]["by_department"]] == ["Finance"]
        out = rc.workspace_split(conn, imp, dep, scoped_rows.filter_of(w.ws["o1"], ""))
        assert out["rows"] == []
        # no period yet (a pulled import with nothing stored): an empty split, never an error
        assert rc.workspace_split(conn, {}, org, None)["rows"] == []
        conn.rollback()


@requires_postgres
def test_what_a_department_admin_may_see_comes_from_the_view_scope_resolver(levels_world):
    w = levels_world
    dep = _get(w, "depadm", "/api/me/view-scopes?page=reconciliation").json()
    assert dep["levels"] == ["department"] and {x["id"] for x in dep["workspaces"]} == {w.ws["f1"], w.ws["f2"]}
    # and the Rust call over exactly those facts shows and offers nothing outside them
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        viewer = {"org_wide": False, "workspaces": [x["id"] for x in dep["workspaces"]], "departments": [d["id"] for d in dep["departments"]]}
        out = scoped_rows.row_scopes(conn, [{"id": "a", "workspaces": [w.ws["f1"]]}, {"id": "b", "workspaces": [w.ws["o1"]]}], viewer)
        assert out["hidden"] == ["b"] and list(out["rows"]) == ["a"]
        assert w.ws["o1"] not in json.dumps(out["options"]) and w.dept["ops"] not in json.dumps(out["options"])
        conn.rollback()
