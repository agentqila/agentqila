"""D-E2 monitoring roll-ups on scratch PostgreSQL: scope isolation (department A admin sees nothing of department B,
a workspace member only their workspace, the org admin everything), with and without the delegated-roles module;
aggregate-only floors on person-level numbers; single-flight caching without cross-scope leakage; warm timing."""
from __future__ import annotations

import json
import sys
import time
import types
import uuid
from datetime import datetime, timezone

import pytest

from _scratch_pg import requires_postgres
from test_workspace_api_pg import w, _h  # noqa: F401
from context_compiler import application_store as apps, department_store as departments
from context_compiler import monitoring, monitoring_scope, privacy_stage as ps, telemetry_rules as tr
from context_compiler import workspace_store as wstore

pytestmark = requires_postgres
ORG = "org_default"


def _prof(mode):
    return {"version": 1, "catalog_version": str(tr.options()["catalog_version"]), "mode": mode, "min_group_size": 5}


@pytest.fixture
def m(w, monkeypatch):  # noqa: F811
    """ws (Alpha, dep_a: alice, bob, wsadm) and ws_b (Beta, dep_b: out), one application each, runs, spend, budget,
    agents, would-deny minutes. No delegation module unless a test installs one."""
    import psycopg
    monkeypatch.setitem(sys.modules, "context_compiler.delegation", None)  # import fails: the fallback path
    with psycopg.connect(w.dsn) as conn:
        departments.ensure_schema(conn)
        ws_b = wstore.create_workspace(conn, "Beta", "", [{"catalog": w.fin_cat, "access": "read_write"}], w.fin_ns,
                                       [w.users["out"].name], [], False, "setup")
        for dep, name in (("dep_a", "Alpha dept"), ("dep_b", "Beta dept")):
            conn.execute("INSERT INTO cc_departments(department_id, org_id, name, created_by) VALUES (%s, %s, %s, 'test')",
                         (dep, ORG, name))
        for ws, dep in ((w.ws, "dep_a"), (ws_b, "dep_b")):
            conn.execute("""INSERT INTO cc_workspace_departments(workspace_id, org_id, department_id, updated_by)
                            VALUES (%s, %s, %s, 'test') ON CONFLICT (workspace_id) DO UPDATE SET department_id = EXCLUDED.department_id""",
                         (ws, ORG, dep))
        app_a = apps.create(conn, w.ws, {"name": "Alpha app", "client_profile": "codex", "agents": {"r": {}}}, "setup")
        app_b = apps.create(conn, ws_b, {"name": "Beta app", "client_profile": "codex"}, "setup")
        conn.execute("""INSERT INTO cc_agent_instances(workspace_id, application_id, agent_id, instance_id, sdk_version,
                        config_version, workspace_config_version, sequence) VALUES (%s, %s, 'r', 'i1', '1', 99, 1, 1)""",
                     (w.ws, app_a["application_id"]))
        period = time.strftime("%Y-%m", time.gmtime())
        conn.execute("INSERT INTO cc_budget_ledger(workspace_id, period, replica_id, usd_micros) VALUES (%s, %s, 'r1', 9000000)",
                     (w.ws, period))
        # (the budget limit is set below from the priced usage: the Control Tower's spend is priced usage, not the ledger)
        conn.execute("INSERT INTO cc_budget_ledger(workspace_id, period, replica_id, usd_micros) VALUES (%s, %s, 'r1', 1000000)",
                     (ws_b, period))
        for ws, n, failed in ((w.ws, 20, 1), (ws_b, 10, 5)):
            for i in range(n):
                rid = str(uuid.uuid4())
                conn.execute("INSERT INTO cc_runs(run_id, errors) VALUES (%s, %s)", (rid, 1 if i < failed else 0))
                conn.execute("INSERT INTO cc_run_workspaces(run_id, workspace_id) VALUES (%s, %s)", (rid, ws))
                if ws == w.ws and i == 0:
                    first = rid
        # Spend = priced usage (shared definitions): one usage row this month; the limit makes it 90% of the budget.
        conn.execute("""INSERT INTO cc_llm_usage (created_at, agent_id, model, input_tokens, output_tokens, run_id, turn_seq, request_id)
                        VALUES (NOW(), 'agent', 'claude-opus-5-5', 100000, 100000, %s, 1, %s)""", (first, str(uuid.uuid4())))
        from context_compiler import cost_store
        month = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        priced = cost_store.workspace_spend(conn, month)[w.ws]["cost_usd"]
        conn.execute("INSERT INTO cc_workspace_budgets(workspace_id, limit_usd) VALUES (%s, %s)", (w.ws, round(priced / 0.9, 2)))
        conn.execute("""INSERT INTO cc_application_use_minutes(minute, workspace_id, application_id, tool, verdict, count)
                        VALUES (date_trunc('minute', NOW()), %s, %s, 'bash', 'would_deny', 7)""", (ws_b, app_b["application_id"]))
        conn.commit()
    ps._reset_for_tests()
    yield types.SimpleNamespace(w=w, ws_a=w.ws, ws_b=ws_b, app_a=app_a["application_id"], app_b=app_b["application_id"])
    ps._reset_for_tests()


def _get(m, who, path):
    return m.w.c.get(path, headers=_h(m.w, who))


def _ids(view, key):
    return {r["id"] for r in view.get(key) or ()}


def test_routes_are_in_both_tables():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES, CATALOG
    for path in ("/api/monitor/org", "/api/monitor/departments/{department_id}", "/api/monitor/workspaces/{workspace_id}",
                 "/api/monitor/applications/{application_id}", "/api/monitor/alerts"):
        assert ROUTE_PERMISSIONS[("GET", path)] == "read" and ROUTE_SCOPES[("GET", path)] == CATALOG


def test_org_admin_sees_everything_and_drills_down(m):
    r = _get(m, "admin", "/api/monitor/org")
    assert r.status_code == 200, r.text
    v = r.json()
    assert {m.ws_a, m.ws_b} <= _ids(v, "workspaces") and {"dep_a", "dep_b"} <= _ids(v, "departments")
    assert v["as_of"] and v["freshness"] == "fresh" and v["status"] in ("green", "amber", "red", "unknown")
    dep_a = next(d for d in v["departments"] if d["id"] == "dep_a")
    assert dep_a["drill"] == "/api/monitor/departments/dep_a" and dep_a["reason"] == "budget_warn"  # 90% of the budget, priced usage
    assert v["figures"]["runs"] == 30 and v["figures"]["failed_runs"] == 6
    assert any(a["rule"] == "budget_threshold" for a in v["alerts"])
    d = _get(m, "admin", "/api/monitor/departments/dep_b").json()
    assert _ids(d, "workspaces") == {m.ws_b} and d["signals"]["runs"]["reason"] == "failure_rate_high"
    assert d["conformance"][0]["id"] == m.app_b  # would be denied under the use list
    a = _get(m, "admin", f"/api/monitor/applications/{m.app_a}").json()
    assert a["connection"]["state"] in ("connected", "first_run_captured") and a["config"]["drifting_instances"] == 1


def test_workspace_member_sees_only_their_workspace_fallback_path(m):
    assert _get(m, "alice", "/api/monitor/org").status_code == 403
    assert _get(m, "alice", f"/api/monitor/workspaces/{m.ws_a}").status_code == 200
    for path in (f"/api/monitor/workspaces/{m.ws_b}", "/api/monitor/departments/dep_a", "/api/monitor/departments/dep_b",
                 f"/api/monitor/applications/{m.app_b}"):
        r = _get(m, "alice", path)
        assert r.status_code == 404 and m.ws_b not in r.text, path
    feed = _get(m, "alice", f"/api/monitor/alerts?scope=workspace:{m.ws_b}").status_code
    assert feed == 404
    assert _get(m, "out",f"/api/monitor/workspaces/{m.ws_a}").status_code == 404


def test_department_admin_through_delegation_sees_nothing_of_the_other_department(m, monkeypatch):
    fake = types.ModuleType("context_compiler.delegation")
    alice = m.w.users["alice"].name

    def effective_scope_for(conn, principal_id, role):
        if principal_id == alice:
            return {"kind": "department", "department_ids": ["dep_a"], "workspace_ids": [], "application_ids": []}
        return {"kind": "none", "department_ids": [], "workspace_ids": [], "application_ids": []}

    fake.effective_scope_for = effective_scope_for
    fake.delegated_scopes = lambda conn, principal_id: {}
    monkeypatch.setitem(sys.modules, "context_compiler.delegation", fake)
    d = _get(m, "alice", "/api/monitor/departments/dep_a")
    assert d.status_code == 200, d.text
    assert _ids(d.json(), "workspaces") == {m.ws_a}
    for path in ("/api/monitor/departments/dep_b", f"/api/monitor/workspaces/{m.ws_b}",
                 f"/api/monitor/applications/{m.app_b}"):
        assert _get(m, "alice", path).status_code == 404, path
    assert _get(m, "alice", "/api/monitor/org").status_code == 403
    alerts = _get(m, "alice", "/api/monitor/alerts?scope=department:dep_a").json()["alerts"]
    assert all(a["subject"]["id"] not in (m.ws_b, m.app_b, "dep_b") for a in alerts)
    # a principal the authority answers `none` for keeps its workspace membership (fallback), nothing more
    assert _get(m, "out", f"/api/monitor/workspaces/{m.ws_b}").status_code == 200
    assert _get(m, "out", "/api/monitor/departments/dep_b").status_code == 404


def test_scope_for_both_paths(m, monkeypatch):
    import psycopg
    with psycopg.connect(m.w.dsn) as conn:
        admin = monitoring_scope.scope_for(conn, m.w.users["admin"].name, "admin")
        assert admin["kind"] == "org" and {m.ws_a, m.ws_b} <= set(admin["workspace_ids"])
        mem = monitoring_scope.scope_for(conn, m.w.users["alice"].name, "viewer")
        assert mem["kind"] == "workspace" and mem["workspace_ids"] == [m.ws_a] and mem["application_ids"] == [m.app_a]
        assert monitoring_scope.scope_for(conn, "nobody", "viewer")["kind"] == "none"
        fake = types.ModuleType("context_compiler.delegation")
        fake.effective_scope_for = lambda c, p, r: {"kind": "application", "application_ids": [m.app_b, "app_foreign"]}
        monkeypatch.setitem(sys.modules, "context_compiler.delegation", fake)
        owner = monitoring_scope.scope_for(conn, "anyone", "viewer")
        assert owner["kind"] == "application" and owner["application_ids"] == [m.app_b] and owner["workspace_ids"] == []
        fake.effective_scope_for = lambda c, p, r: {"kind": "everything"}
        assert monitoring_scope.scope_for(conn, "anyone", "viewer")["kind"] == "none"  # malformed never widens
        local = monitoring_scope.scope_for(conn, "x", "viewer", local=True)
        assert local["kind"] == "org" and local["workspace_ids"] == ["ws_default"] and local["department_ids"] == []


def test_aggregate_only_floor_withholds_person_numbers(m):
    import psycopg
    with psycopg.connect(m.w.dsn) as c:
        c.execute("""INSERT INTO cc_workspace_settings (workspace_id, settings) VALUES (%s,
                     jsonb_build_object('telemetry_schema', %s::jsonb)) ON CONFLICT (workspace_id) DO UPDATE SET
                     settings = EXCLUDED.settings""", (m.ws_a, json.dumps(_prof("aggregate_only"))))
        c.commit()
    ps._reset_for_tests()
    v = _get(m, "admin", f"/api/monitor/workspaces/{m.ws_a}").json()
    assert v["people"] == {"members": None, "disabled_identities": None, "expiring_tokens": None, "withheld": "aggregate_only"}
    assert "identity" in v["not_reported"] and v["figures"]["runs"] == 20  # aggregates still shown
    b = _get(m, "admin", f"/api/monitor/workspaces/{m.ws_b}").json()
    assert b["people"]["withheld"] is None and b["people"]["members"] >= 1
    org = _get(m, "admin", "/api/monitor/org").json()
    assert next(d for d in org["departments"] if d["id"] == "dep_a")["people"]["withheld"] == "aggregate_only"  # 3 < 5
    assert next(d for d in org["departments"] if d["id"] == "dep_b")["people"]["withheld"] is None


def test_single_flight_cache_never_crosses_scopes(m):
    from context_compiler import monitoring_api
    calls = []
    cached = monitoring_api._local_cached()
    v1, _ = cached("k", 60, lambda: calls.append(1) or "a")
    v2, _ = cached("k", 60, lambda: calls.append(1) or "b")
    assert (v1, v2, len(calls)) == ("a", "a", 1)
    s1 = {"kind": "workspace", "department_ids": [], "workspace_ids": [m.ws_a], "application_ids": []}
    s2 = {**s1, "workspace_ids": [m.ws_b]}
    assert monitoring_scope.cache_key(s1) != monitoring_scope.cache_key(s2)
    # the admin fills the org cache, then a member asks: the member's answer is still only their workspace
    assert _get(m, "admin", "/api/monitor/org").status_code == 200
    assert _get(m, "admin", f"/api/monitor/workspaces/{m.ws_a}").status_code == 200
    v = _get(m, "alice", f"/api/monitor/workspaces/{m.ws_a}").json()
    assert [a["id"] for a in v["applications"]] == [m.app_a]
    assert _get(m, "alice", f"/api/monitor/workspaces/{m.ws_b}").status_code == 404


def test_rollups_stay_under_a_second_warm_on_thousands_of_rows(m):
    import psycopg
    with psycopg.connect(m.w.dsn) as conn:
        conn.execute("""WITH ids AS (SELECT gen_random_uuid() AS id, g FROM generate_series(1, 4000) g),
                        r AS (INSERT INTO cc_runs(run_id, errors, started_at) SELECT id, (g %% 17 = 0)::int,
                              NOW() - (g || ' seconds')::interval FROM ids RETURNING run_id)
                        INSERT INTO cc_run_workspaces(run_id, workspace_id)
                        SELECT run_id, CASE WHEN random() < .5 THEN %s ELSE %s END FROM r""", (m.ws_a, m.ws_b))
        conn.execute("""INSERT INTO cc_application_use_minutes(minute, workspace_id, application_id, tool, verdict, count)
                        SELECT date_trunc('minute', NOW()) - (g || ' minutes')::interval, %s, %s, 't' || (g %% 20), 'allow', 3
                        FROM generate_series(1, 3000) g""", (m.ws_a, m.app_a))
        conn.commit()
    paths = ["/api/monitor/org", "/api/monitor/departments/dep_a", f"/api/monitor/workspaces/{m.ws_a}",
             f"/api/monitor/applications/{m.app_a}", "/api/monitor/alerts?scope=org"]
    for p in paths:  # cold
        assert _get(m, "admin", p).status_code == 200, p
    for p in paths:
        t = time.perf_counter()
        assert _get(m, "admin", p).status_code == 200
        assert time.perf_counter() - t < 1.0, p
    # uncached too: the fact queries themselves
    with psycopg.connect(m.w.dsn) as conn:
        s = monitoring_scope.scope_for(conn, m.w.users["admin"].name, "admin")
        t = time.perf_counter()
        monitoring.gather(conn, s["workspace_ids"], s["application_ids"], "30d")
        assert time.perf_counter() - t < 1.0
