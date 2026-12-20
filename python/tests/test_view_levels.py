"""View levels (S1 to S4 of docs/superpowers/specs/2026-11-23-view-granularity-audit.md) on a scratch Postgres database
(never ccdb): the Rust matrix covers every page, `GET /api/me/view-scopes` answers each kind of viewer, `X-CC-Level` /
`X-CC-Department` are resolved in the ScopeGuard and enforced server side (403 `level_not_allowed`, a department's run set,
roll-ups that add up), and a request with no header is exactly today's. World: Finance (ws_f1, ws_f2) and Ops (ws_o1);
`admin` org admin, `depadm` department admin of Finance (member nowhere), `opsadm` of Ops, `member` of ws_f1 only."""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

fastapi = pytest.importorskip("fastapi")

from context_compiler import catalog, catalog_store as store, view_level  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


# -- S1: the Rust matrix --------------------------------------------------------------------------------------------

def _js_keys(path: str, const: str) -> list:
    text = (ROOT / path).read_text(encoding="utf-8")
    body = text[text.index(f"export const {const} = {{"):]
    body = body[:body.index("\n}\n")]
    return re.findall(r"^  (?:'([\w-]+)'|([\w-]+)):", body, re.M)


def test_the_matrix_covers_every_nav_and_admin_page_with_no_python_copy():
    nav = [a or b for a, b in _js_keys("dashboard/src/ds/navLayout.js", "NAV_PAGES")]
    admin = [a or b for a, b in _js_keys("dashboard/src/ds/adminLayout.js", "ADMIN_PAGES")]
    assert len(nav) >= 19 and len(admin) >= 30
    rows = {r["key"]: r for r in view_level.matrix()["pages"]}
    for key in nav:
        assert key in rows, f"NAV_PAGES key {key} has no matrix row"
    for key in admin:  # a key both lists use is keyed admin:<key> for the Admin page
        assert (f"admin:{key}" if key in nav else key) in rows, f"ADMIN_PAGES key {key} has no matrix row"
    # the matrix's own rows with no NAV_PAGES/ADMIN_PAGES key: the Context catalog (/context-catalog) is looked at on three
    # levels, while the role-view key of its page stays `explore` (view_scopes.rs)
    matrix_only = {"context-catalog"}
    assert set(rows) - matrix_only == set(nav) | {(f"admin:{k}" if k in nav else k) for k in admin}, "a row names no page"
    assert matrix_only <= set(rows)
    order = view_level.LEVELS
    for key, r in rows.items():
        assert r["levels"] and set(r["levels"]) <= set(order), key
        assert r["levels"] == sorted(r["levels"], key=order.index), key  # widest first: the default is inside the set
        assert r["kind"] in ("data", "settings") and r["row_attribution"], key
    assert not any(hasattr(view_level, n) for n in ("MATRIX", "PAGES")), "the matrix is Rust's, not copied"


def test_every_leveled_route_names_a_matrix_row_and_is_a_workspace_or_org_class_route():
    from context_compiler.dashboard.scope import ORG, ROUTE_SCOPES, RUNS_LIST, WORKSPACE
    rows = {r["key"] for r in view_level.matrix()["pages"]}
    for route, page in view_level.LEVELED_ROUTES.items():
        assert page in rows, route
        assert ROUTE_SCOPES[route] in (RUNS_LIST, WORKSPACE, ORG), route  # S5 adds org-class pages whose rows carry a run


def test_run_set_params_is_always_a_list_and_a_set_keeps_its_workspaces():
    one = store.run_set_params({"workspace": "ws_a", "namespaces": ["ns_1"]})
    assert one == {"scope_workspaces": ["ws_a"], "scope_workspace": "ws_a", "scope_namespaces": ["ns_1"], "scope_owner": ""}
    many = store.run_set_params({"workspaces": ["ws_a", "ws_b"], "namespaces": ["ns_1"]})
    assert many == {"scope_workspaces": ["ws_a", "ws_b"], "scope_workspace": "", "scope_namespaces": ["ns_1"], "scope_owner": ""}
    org = store.run_set_params({"workspaces": ["ws_a"]})  # the org-level run set has no namespace filter
    assert org == {"scope_workspaces": ["ws_a"], "scope_workspace": "ws_a", "scope_owner": ""}
    mine = store.run_set_params({"workspaces": ["ws_a"], "namespaces": ["ns_1"], "owner": "alice"})  # S8: the User level
    assert mine["scope_owner"] == "alice" and "scope_owner)s" in store.RUN_WORKSPACE_FILTER
    assert "scope_workspace)s" not in store.RUN_WORKSPACE_FILTER and "ANY(%(scope_workspaces)s" in store.RUN_WORKSPACE_FILTER


# -- the world -------------------------------------------------------------------------------------------------------

def _run(conn, ws, cost=1.0):
    rid = str(uuid.uuid4())
    conn.execute("INSERT INTO cc_runs (run_id, title, cost_usd) VALUES (%s, %s, %s)", (rid, f"run {rid[:8]}", cost))
    conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id) VALUES (%s, %s, 'seed')", (rid, ws))
    conn.execute("INSERT INTO cc_llm_usage (run_id, model, input_tokens, output_tokens) VALUES (%s, 'claude-sonnet-4-5', 100, 10)", (rid,))
    conn.execute("INSERT INTO cc_guard_events (run_id, root_run_id, kind, action, message) VALUES (%s, %s, 'session_usd', 'warn', %s)",
                 (rid, rid, f"warn {ws}"))
    return rid


@pytest.fixture
def levels_world(monkeypatch):
    import psycopg
    from context_compiler import delegation_store, department_store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_test_levels") as dsn:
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
                made[key] = SimpleNamespace(id=ws_id, ns=ns, cat=cat, dept=dept)
                if key == "f1":
                    store.set_grant(conn, users["member"].name, cat, "read", "setup")
            for who, dept in (("depadm", fin), ("opsadm", ops)):
                delegation_store.create(conn, org, {"principal_id": users[who].name, "role": "department_admin",
                                                    "scope_kind": "department", "scope_id": dept}, "setup", "admin")
            runs = {"f1": [_run(conn, made["f1"].id) for _ in range(3)], "f2": [_run(conn, made["f2"].id) for _ in range(2)],
                    "o1": [_run(conn, made["o1"].id) for _ in range(4)]}
            for key, ids in runs.items():
                store.assign_runs(conn, made[key].ns, ids, "setup")
            conn.commit()
        yield SimpleNamespace(app=app, dsn=dsn, users=users, ws={k: v.id for k, v in made.items()}, dept={"fin": fin, "ops": ops},
                              runs=runs)


def _get(w, who, path, **headers):
    return remote_client(w.app).get(path, headers={**auth(w.users[who].token), **headers})


def _lvl(level, dept=None, ws=None):
    h = {"X-CC-Level": level}
    if dept:
        h["X-CC-Department"] = dept
    if ws:
        h["X-CC-Workspace"] = ws
    return h


def _listed(w, who, **headers):
    r = _get(w, who, "/api/runs", **headers)
    assert r.status_code == 200, r.text
    return {x["run_id"] for x in r.json()["runs"]}


# -- S1: GET /api/me/view-scopes (measure 6) ---------------------------------------------------------------------------

@requires_postgres
def test_view_scopes_for_each_kind_of_viewer(levels_world):
    w = levels_world
    dep = _get(w, "depadm", "/api/me/view-scopes?page=overview").json()
    assert dep["levels"] == ["department", "workspace"] and dep["default_level"] == "department"
    assert [d["name"] for d in dep["departments"]] == ["Finance"]
    assert {x["id"] for x in dep["workspaces"]} == {w.ws["f1"], w.ws["f2"]}  # Finance's only; no membership anywhere
    adm = _get(w, "admin", "/api/me/view-scopes?page=overview").json()
    assert adm["levels"] == ["org", "department", "workspace", "user"]  # S8: the person is recorded on this page's runs
    assert {d["name"] for d in adm["departments"]} >= {"Finance", "Ops"}
    assert {w.ws["f1"], w.ws["f2"], w.ws["o1"]} <= {x["id"] for x in adm["workspaces"]}
    mem = _get(w, "member", "/api/me/view-scopes?page=overview").json()
    assert mem["levels"] == ["workspace", "user"] and mem["collapsed"] is False and mem["departments"] == []
    assert [x["id"] for x in mem["workspaces"]] == [w.ws["f1"]]
    # an org-only page offers the department admin nothing
    assert _get(w, "depadm", "/api/me/view-scopes?page=debug").json()["levels"] == []
    assert _get(w, "admin", "/api/me/view-scopes?page=debug").json()["levels"] == ["org"]
    assert _get(w, "admin", "/api/me/view-scopes?page=incidents").json()["levels"] == ["org", "department", "workspace"]
    assert _get(w, "admin", "/api/me/view-scopes?page=no-such-page").status_code == 404
    assert _get(w, "admin", "/api/me/view-scopes?page=runs").json()["row_attribution"] == "run_set"


# -- S2: enforcement -------------------------------------------------------------------------------------------------

@requires_postgres
def test_a_department_admin_gets_403_level_not_allowed_for_another_department(levels_world):
    w = levels_world
    other = _lvl("department", w.dept["ops"])
    for path in ("/api/runs", "/api/overview", "/api/llm-usage", "/api/guard/summary"):
        r = _get(w, "depadm", path, **other)
        assert r.status_code == 403 and r.json()["error"] == "level_not_allowed", (path, r.status_code, r.text)
    # never an empty 200 that hides the difference; org is not theirs either
    assert _get(w, "depadm", "/api/runs", **_lvl("org")).json()["error"] == "level_not_allowed"
    own = _get(w, "depadm", "/api/runs", **_lvl("department", w.dept["fin"]))
    assert own.status_code == 200


@requires_postgres
def test_a_department_admin_reads_only_their_departments_workspaces(levels_world):
    w = levels_world
    fin = set(w.runs["f1"] + w.runs["f2"])
    assert _listed(w, "depadm", **_lvl("department", w.dept["fin"])) == fin
    assert _listed(w, "depadm", **_lvl("department")) == fin  # no department named: every one they administer
    assert _listed(w, "opsadm", **_lvl("department", w.dept["ops"])) == set(w.runs["o1"])
    # overview totals, spend and guard events: Finance only
    ov = _get(w, "depadm", "/api/overview", **_lvl("department", w.dept["fin"])).json()
    assert ov["runs"]["count"] == 5 and ov["level"] == "department" and set(ov["workspaces"]) == {w.ws["f1"], w.ws["f2"]}
    assert {x["run_id"] for x in ov["top_runs"]} == fin
    assert ov["spend"]["requests"] == 5
    usage = _get(w, "depadm", "/api/llm-usage", **_lvl("department", w.dept["fin"])).json()
    assert usage["totals"]["requests"] == 5
    series = _get(w, "depadm", "/api/series?metric=spend&range=7d", **_lvl("department", w.dept["fin"]))
    assert series.status_code == 200, series.text
    ev = _get(w, "depadm", "/api/guard/events?limit=100", **_lvl("department", w.dept["fin"])).json()["events"]
    assert len(ev) == 5 and {e["message"] for e in ev} == {f"warn {w.ws['f1']}", f"warn {w.ws['f2']}"}
    assert _get(w, "depadm", "/api/guard/summary", **_lvl("department", w.dept["fin"])).json()["warnings"] == 5
    # a department admin picking one workspace of their department, not being a member of it
    assert _listed(w, "depadm", **_lvl("workspace", ws=w.ws["f2"])) == set(w.runs["f2"])
    # a workspace of another department is not theirs: as today, nothing (never Ops' runs)
    assert _listed(w, "depadm", **_lvl("workspace", ws=w.ws["o1"])) == set()


@requires_postgres
def test_a_workspace_member_cannot_choose_the_department_or_org_level(levels_world):
    w = levels_world
    for hdr in (_lvl("org"), _lvl("department", w.dept["fin"]), _lvl("department"), _lvl("nonsense")):
        r = _get(w, "member", "/api/runs", **hdr)
        assert r.status_code == 403 and r.json()["error"] == "level_not_allowed", (hdr, r.status_code, r.text)
    # the member's workspace level is the ordinary path: byte-identical to no header
    plain = _get(w, "member", "/api/runs", **{"X-CC-Workspace": w.ws["f1"]})
    lvl = _get(w, "member", "/api/runs", **_lvl("workspace", ws=w.ws["f1"]))
    assert plain.status_code == lvl.status_code == 200 and plain.json()["runs"] == lvl.json()["runs"]
    assert {x["run_id"] for x in plain.json()["runs"]} == set(w.runs["f1"])
    for path in ("/api/overview", "/api/guard/summary"):
        a = _get(w, "member", path, **{"X-CC-Workspace": w.ws["f1"]})
        b = _get(w, "member", path, **_lvl("workspace", ws=w.ws["f1"]))
        assert a.status_code == b.status_code == 200
        assert {k: v for k, v in a.json().items() if k != "since"} == {k: v for k, v in b.json().items() if k != "since"}


@requires_postgres
def test_no_header_is_exactly_todays_behaviour_and_a_non_member_workspace_stays_404(levels_world):
    w = levels_world
    assert _listed(w, "member", **{"X-CC-Workspace": w.ws["f1"]}) == set(w.runs["f1"])
    assert _listed(w, "member", **{"X-CC-Workspace": w.ws["f2"]}) == set()  # a non-member: empty list, as today
    assert "level" not in _get(w, "member", "/api/overview", **{"X-CC-Workspace": w.ws["f1"]}).json()
    # a hidden run is a missing run, with or without a level header
    foreign = w.runs["o1"][0]
    for hdr in ({"X-CC-Workspace": w.ws["f1"]}, _lvl("workspace", ws=w.ws["f1"])):
        r = _get(w, "member", f"/api/runs/{foreign}", **hdr)
        assert r.status_code == 404 and r.json() == {"error": "run not found"}
    # a workspace route the person is not in keeps workspace_not_found
    r = _get(w, "member", f"/api/w/{w.ws['o1']}/members", **_lvl("workspace", ws=w.ws["o1"]))
    assert r.status_code == 404 and r.json()["error"] == "workspace_not_found"
    # the org admin with no header still reads one workspace (ws_default), never everything
    assert _listed(w, "admin") == set()


@requires_postgres
def test_org_roll_up_equals_the_sum_of_its_departments_and_workspaces(levels_world):
    w = levels_world
    org = _get(w, "admin", "/api/overview", **_lvl("org")).json()
    fin = _get(w, "admin", "/api/overview", **_lvl("department", w.dept["fin"])).json()
    ops = _get(w, "admin", "/api/overview", **_lvl("department", w.dept["ops"])).json()
    ws_sum = [_get(w, "admin", "/api/overview", **_lvl("workspace", ws=w.ws[k])).json() for k in ("f1", "f2", "o1")]
    assert org["runs"]["count"] == fin["runs"]["count"] + ops["runs"]["count"] == sum(o["runs"]["count"] for o in ws_sum) == 9
    assert org["spend"]["requests"] == fin["spend"]["requests"] + ops["spend"]["requests"] == sum(o["spend"]["requests"] for o in ws_sum) == 9
    assert fin["runs"]["count"] == ws_sum[0]["runs"]["count"] + ws_sum[1]["runs"]["count"] == 5
    assert round(org["spend"]["cost"], 6) == round(fin["spend"]["cost"] + ops["spend"]["cost"], 6)
    # the child table adds up to the figure above it (D5): runs, requests and spend per workspace
    for view in (org, fin, ops):
        kids = view["children"]
        assert sum(k["runs"] for k in kids) == view["runs"]["count"]
        assert sum(k["requests"] for k in kids) == view["spend"]["requests"]
        assert round(sum(k["cost"] for k in kids), 5) == round(view["spend"]["cost"], 5)
    assert {k["workspace"]: k["runs"] for k in fin["children"]} == {w.ws["f1"]: 3, w.ws["f2"]: 2}
    assert "children" not in ws_sum[0]  # a one-workspace answer has no child table
    # the runs list says which workspace each run belongs to
    rows = _get(w, "admin", "/api/runs", **_lvl("department", w.dept["ops"])).json()["runs"]
    assert {r["workspace"]["id"] for r in rows} == {w.ws["o1"]} and len(rows) == 4
    assert "workspace" not in _get(w, "member", "/api/runs", **{"X-CC-Workspace": w.ws["f1"]}).json()["runs"][0]
    g = [_get(w, "admin", "/api/guard/summary", **h).json()["warnings"] for h in (
        _lvl("org"), _lvl("department", w.dept["fin"]), _lvl("department", w.dept["ops"]))]
    assert g == [9, 5, 4]
    u = [_get(w, "admin", "/api/llm-usage", **h).json()["totals"]["requests"] for h in (
        _lvl("org"), _lvl("department", w.dept["fin"]), _lvl("department", w.dept["ops"]))]
    assert u == [9, 5, 4]
    assert _listed(w, "admin", **_lvl("org")) >= set(w.runs["f1"] + w.runs["f2"] + w.runs["o1"])


@requires_postgres
def test_levels_do_not_share_cached_answers(levels_world):
    w = levels_world
    a = _get(w, "admin", "/api/overview", **_lvl("department", w.dept["fin"])).json()["runs"]["count"]
    b = _get(w, "admin", "/api/overview", **_lvl("department", w.dept["ops"])).json()["runs"]["count"]
    c = _get(w, "admin", "/api/overview", **_lvl("department", w.dept["fin"])).json()["runs"]["count"]
    assert (a, b, c) == (5, 4, 5)


@requires_postgres
def test_a_department_admin_cannot_read_stored_content(levels_world):
    w = levels_world
    r = _get(w, "depadm", f"/api/content/{uuid.uuid4()}", **_lvl("department", w.dept["fin"]))
    assert r.status_code == 403
    r = _get(w, "depadm", f"/api/spans/{uuid.uuid4()}/messages", **_lvl("department", w.dept["fin"]))
    assert r.status_code == 403
    from context_compiler import delegated_access as da, delegation
    with __import__("psycopg").connect(w.dsn) as conn:
        actor = da.actor_facts(conn, {"sub": w.users["depadm"].name, "role": "viewer"}, ws_admin=lambda _w: False)
        mine = da.department_lineage(conn, w.dept["fin"])
        theirs = da.department_lineage(conn, w.dept["ops"])
        assert delegation.decide(actor, "delegated.department.read_metrics", mine)["allowed"] is True
        assert delegation.decide(actor, "delegated.department.read_metrics", theirs)["reason"] == "cross_department"
        assert delegation.decide(actor, "delegated.content.read", mine)["reason"] == "content_separate_grant"


@requires_postgres
def test_a_page_the_server_does_not_roll_up_says_so_instead_of_answering_for_one_workspace(levels_world):
    w = levels_world
    r = _get(w, "admin", "/api/scope/sessions", **_lvl("org"))
    assert r.status_code == 403 and r.json()["error"] == "level_not_supported"
    # the workspace level on the same route is today's
    assert _get(w, "admin", "/api/scope/sessions", **_lvl("workspace", ws=w.ws["f1"])).status_code == 200


@requires_postgres
def test_the_header_is_validated_on_every_request(levels_world):
    w = levels_world
    h = _lvl("department", w.dept["fin"])
    assert _get(w, "depadm", "/api/runs", **h).status_code == 200
    # revoking the delegation takes the level away on the next request: nothing is remembered server side
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        conn.execute("UPDATE cc_delegations SET revoked_at = NOW() WHERE principal_id = %s", (w.users["depadm"].name,))
        conn.commit()
    r = _get(w, "depadm", "/api/runs", **h)
    assert r.status_code == 403 and r.json()["error"] == "level_not_allowed"


@requires_postgres
def test_a_two_workspace_set_reaches_every_converted_metric_query(levels_world):
    """D4: the converted direct uses of the workspace parameter read the whole set, not its first workspace (the
    budget ledger and the judge tables, both through metric_sql)."""
    import psycopg
    from context_compiler import metric_sql as ms
    w = levels_world
    both = [w.ws["f1"], w.ws["f2"]]
    with psycopg.connect(w.dsn, autocommit=True) as conn:
        for ws_id, micros in ((w.ws["f1"], 3_000_000), (w.ws["f2"], 4_000_000), (w.ws["o1"], 90_000_000)):
            conn.execute("INSERT INTO cc_budget_ledger (workspace_id, period, replica_id, usd_micros) VALUES (%s, '2026-11', 'r', %s)",
                         (ws_id, micros))
        win = {"since": "%(since)s", "until": "%(until)s"}
        p = ms.plan("budget_metered", "none", None, True, win)
        assert "ANY(%(scope_workspaces)s" in p["sql"] and "scope_workspace)s" not in p["sql"]
        got = ms.run(conn, p, {"period": "2026-11", "scope_workspaces": both})
        assert got and abs(got[0]["value"] - 7.0) < 1e-9  # f1 + f2, never o1's 90 and never only the first
        one = ms.run(conn, p, {"period": "2026-11", "scope_workspaces": [w.ws["f1"]]})
        assert abs(one[0]["value"] - 3.0) < 1e-9
        judge = ms.plan("judge_executions", "none", None, True, win)["sql"]
        assert "ANY(%(scope_workspaces)s" in judge and "scope_workspace)s" not in judge


@requires_postgres
def test_evaluation_follows_the_level_and_is_refused_for_a_department_not_held(levels_world):
    w = levels_world
    assert _get(w, "depadm", "/api/evaluation?range=7d", **_lvl("department", w.dept["fin"])).status_code == 200
    r = _get(w, "depadm", "/api/evaluation?range=7d", **_lvl("department", w.dept["ops"]))
    assert r.status_code == 403 and r.json()["error"] == "level_not_allowed"
    assert _get(w, "admin", "/api/evaluation?range=7d", **_lvl("org")).status_code == 200


# -- the Control tower at three levels, for three viewers ----------------------------------------------------------

def _monitor(w, who, path, level=None, dept=None):
    h = _lvl(level, dept) if level else {}
    return _get(w, who, path, **h)


@requires_postgres
def test_control_tower_levels_for_an_org_admin(levels_world):
    w = levels_world
    org = _monitor(w, "admin", "/api/monitor/org", "org")
    assert org.status_code == 200, org.text
    fin = _monitor(w, "admin", f"/api/monitor/departments/{w.dept['fin']}", "department", w.dept["fin"])
    assert fin.status_code == 200 and fin.json()["name"] == "Finance"
    ws = _monitor(w, "admin", f"/api/monitor/workspaces/{w.ws['f1']}", "workspace")
    assert ws.status_code == 200
    # drill-down: the org roll-up lists its departments and their workspaces
    body = org.json()
    assert {d["id"] for d in body["departments"]} >= {w.dept["fin"], w.dept["ops"]}
    assert {x["id"] for x in body["workspaces"]} >= {w.ws["f1"], w.ws["f2"], w.ws["o1"]}
    # a header that names another level than the route is refused, never answered for the wrong one
    r = _monitor(w, "admin", "/api/monitor/org", "workspace")
    assert r.status_code == 403 and r.json()["error"] == "level_not_allowed"
    # no header: exactly the route as it was
    assert _monitor(w, "admin", "/api/monitor/org").json().get("scope") == body.get("scope") == "org"
    levels = _get(w, "admin", "/api/me/view-scopes?page=control-tower").json()
    assert levels["levels"] == ["org", "department", "workspace"] and levels["served"] is True


@requires_postgres
def test_control_tower_levels_for_a_department_admin(levels_world):
    w = levels_world
    assert _get(w, "depadm", "/api/me/view-scopes?page=control-tower").json()["levels"] == ["department", "workspace"]
    # their department and its workspaces
    assert _monitor(w, "depadm", f"/api/monitor/departments/{w.dept['fin']}", "department", w.dept["fin"]).status_code == 200
    assert _monitor(w, "depadm", f"/api/monitor/workspaces/{w.ws['f2']}", "workspace").status_code == 200
    dep = _monitor(w, "depadm", f"/api/monitor/departments/{w.dept['fin']}").json()
    assert {x["id"] for x in dep["workspaces"]} == {w.ws["f1"], w.ws["f2"]}  # only its own workspaces
    # not the org, not another department, not another department's workspace: 403 level_not_allowed with the header
    for path, lvl, dept in (("/api/monitor/org", "org", None),
                            (f"/api/monitor/departments/{w.dept['ops']}", "department", w.dept["ops"]),
                            (f"/api/monitor/workspaces/{w.ws['o1']}", "workspace", None)):
        r = _monitor(w, "depadm", path, lvl, dept)
        assert r.status_code == 403 and r.json()["error"] == "level_not_allowed", (path, r.status_code, r.text)
    # without the header the older answers stand (403 monitor_scope, 404 not found)
    assert _monitor(w, "depadm", "/api/monitor/org").status_code == 403
    assert _monitor(w, "depadm", f"/api/monitor/departments/{w.dept['ops']}").status_code == 404
    assert _monitor(w, "depadm", f"/api/monitor/workspaces/{w.ws['o1']}").status_code == 404


@requires_postgres
def test_control_tower_levels_for_a_workspace_member(levels_world):
    w = levels_world
    lv = _get(w, "member", "/api/me/view-scopes?page=control-tower").json()
    assert lv["levels"] == ["workspace"] and lv["collapsed"] is True
    assert _monitor(w, "member", f"/api/monitor/workspaces/{w.ws['f1']}", "workspace").status_code == 200
    for path, lvl, dept in (("/api/monitor/org", "org", None),
                            (f"/api/monitor/departments/{w.dept['fin']}", "department", w.dept["fin"]),
                            (f"/api/monitor/workspaces/{w.ws['f2']}", "workspace", None)):
        r = _monitor(w, "member", path, lvl, dept)
        assert r.status_code == 403 and r.json()["error"] == "level_not_allowed", (path, r.status_code, r.text)
