"""Capability coverage route (`GET /api/w/{ws}/governance/capability-coverage`): the gates, the filters, the caller contract
(roll-up refresh before the activity facts, one subject per (kind, id), no decision in the route) over a stub store, and the
seeded workspace on scratch Postgres (CC_TEST_POSTGRES_DSN; never ccdb)."""
from __future__ import annotations

import datetime as dt

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import capability_coverage as cc
from context_compiler import capability_coverage_api as api
from context_compiler import enforcement_coverage as ec
from context_compiler.dashboard import access, scope

NOW = int(dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
URL = "/api/w/ws_a/governance/capability-coverage"
ANGLES = ["observability", "data_guard", "tool_governance", "compression", "evaluation", "finops", "audit", "identity", "reliability"]


class _Conn:
    def commit(self): ...
    def rollback(self): ...
    def __enter__(self): return self
    def __exit__(self, *a): return False


class _Pool:
    def connection(self): return _Conn()


class _Db:
    read_only = False
    _pool = _Pool()


def _row(id, kind="agent", app="app_a", mode="proxy", dept=""):
    return {"id": id, "kind": kind, "application_id": app if kind == "agent" else "", "application_name": app, "mode": mode,
            "department": dept, "environment": ""}


def _app(monkeypatch, roster=(), *, enabled=True, scoped_refusal=None, db="ok", read_only=False, scoped_ws="ws_a"):
    calls: list = []
    monkeypatch.setattr(ec, "flag_on", lambda env=None: enabled)
    monkeypatch.setattr(ec, "enabled_for", lambda conn, ws, env=None: enabled)
    monkeypatch.setattr(ec, "refresh_and_alert", lambda c, ws, now: calls.append("refresh") or {})
    monkeypatch.setattr(cc, "roster", lambda c, ws: calls.append("roster") or [dict(r) for r in roster])

    def act(c, ws, subjects, d_from, d_to):
        calls.append(("activity", [s["id"] for s in subjects], d_from, d_to))
        return {s["id"]: {"observability": {"runs": 3, "tool_events": 1}} for s in subjects}

    def conf(c, ws, subjects, d_from, d_to):
        calls.append(("config", [s["id"] for s in subjects]))
        return {s["id"]: {"audit": {"audit_events": 2}} for s in subjects}
    monkeypatch.setattr(cc, "facts_activity", act)
    monkeypatch.setattr(cc, "facts_config", conf)
    monkeypatch.setattr(cc, "snapshot", lambda conn, ws, now: 0)  # the trend has its own tests below
    monkeypatch.setattr(cc, "read_trend", lambda conn, ws, days, now=None: [])

    def scoped(request, write=False):
        return (None, scoped_refusal) if scoped_refusal is not None else (scoped_ws, None)

    d = _Db()
    d.read_only = read_only
    app = FastAPI()
    api.register_routes(app, lambda: (d if db == "ok" else None), scoped, clock=lambda: NOW)
    return TestClient(app), calls


def _cells(body, kind, id):
    (s,) = [s for s in body["subjects"] if s["kind"] == kind and s["id"] == id]
    return s["cells"]


def test_route_returns_matrix_for_a_roster(monkeypatch):
    c, calls = _app(monkeypatch, [_row("a1"), _row("t1", "tool")])
    r = c.get(URL)
    assert r.status_code == 200
    b = r.json()
    assert b["days"] == 30 and b["filters"] == {"application": None, "mode": None, "department": None}
    assert isinstance(b["generated_at"], int) and b["generated_at"] == NOW
    assert [(s["kind"], s["id"]) for s in b["subjects"]] == [("agent", "a1"), ("tool", "t1")]
    assert sorted(b["subjects"][0]["cells"]) == sorted(ANGLES)
    assert set(b["subjects"][0]["cells"]["observability"]) == {"state", "reason"}
    assert sorted(b["totals"]) == sorted(ANGLES)
    assert set(b["totals"]["observability"]) == {"covered", "gap", "not_supported", "not_applicable", "pct", "status"}
    assert b["subjects"][0]["application_id"] == "app_a" and b["subjects"][0]["mode"] == "proxy"


def test_roll_up_refreshes_before_the_activity_facts(monkeypatch):
    c, calls = _app(monkeypatch, [_row("a1")])
    assert c.get(URL).status_code == 200
    names = [x if isinstance(x, str) else x[0] for x in calls]
    assert names.index("refresh") < names.index("activity")


def test_read_only_database_does_not_refresh(monkeypatch):
    c, calls = _app(monkeypatch, [_row("a1")], read_only=True)
    assert c.get(URL).status_code == 200
    assert "refresh" not in calls


def test_window_is_the_requested_days(monkeypatch):
    c, calls = _app(monkeypatch, [_row("a1")])
    b = c.get(URL + "?days=7").json()
    act = next(x for x in calls if isinstance(x, tuple) and x[0] == "activity")
    assert b["days"] == 7 and (act[3] - act[2]).days == 6 and act[3] == dt.date(2026, 12, 3)


@pytest.mark.parametrize("days", ["0", "91", "-3", "abc"])
def test_days_out_of_range_is_422(monkeypatch, days):
    c, calls = _app(monkeypatch, [_row("a1")])
    assert c.get(URL + f"?days={days}").status_code == 422
    assert calls == []


def test_days_bounds_are_accepted(monkeypatch):
    c, _ = _app(monkeypatch, [_row("a1")])
    assert c.get(URL + "?days=1").status_code == 200 and c.get(URL + "?days=90").status_code == 200


def test_route_requires_workspace_access(monkeypatch):
    c, calls = _app(monkeypatch, [_row("a1")],
                    scoped_refusal=JSONResponse({"error": "workspace_not_in_scope"}, status_code=403))
    r = c.get(URL)
    assert r.status_code == 403 and r.json()["error"] == "workspace_not_in_scope"
    assert calls == []


def test_a_workspace_other_than_the_callers_is_refused(monkeypatch):
    c, calls = _app(monkeypatch, [_row("a1")], scoped_ws="ws_b")
    assert c.get(URL).status_code == 403
    assert calls == []


def test_flag_off_is_404_and_nothing_runs(monkeypatch):
    c, calls = _app(monkeypatch, [_row("a1")], enabled=False)
    r = c.get(URL)
    assert (r.status_code, r.json()) == (404, {"error": "coverage_disabled"})
    assert calls == []


def test_no_database_is_503(monkeypatch):
    c, calls = _app(monkeypatch, [_row("a1")], db=None)
    assert c.get(URL).status_code == 503
    assert calls == []


def test_a_failing_read_is_503_without_detail(monkeypatch):
    c, _ = _app(monkeypatch, [_row("a1")])
    monkeypatch.setattr(cc, "roster", lambda c, ws: (_ for _ in ()).throw(RuntimeError("secret detail")))
    r = c.get(URL)
    assert r.status_code == 503 and "secret" not in r.text


def test_filters_by_application_and_mode_before_facts_are_read(monkeypatch):
    roster = [_row("a1", app="app_a", mode="proxy"), _row("a2", app="app_b", mode="embedded"),
              _row("a3", app="app_a", mode="embedded"), _row("t1", "tool")]
    c, calls = _app(monkeypatch, roster)
    b = c.get(URL + "?application=app_a").json()
    assert [s["id"] for s in b["subjects"]] == ["a1", "a3", "t1"] and b["filters"]["application"] == "app_a"
    b = c.get(URL + "?mode=embedded").json()
    assert [s["id"] for s in b["subjects"]] == ["a2", "a3", "t1"]
    b = c.get(URL + "?application=app_a&mode=embedded").json()
    assert [s["id"] for s in b["subjects"]] == ["a3", "t1"]
    asked = [x[1] for x in calls if isinstance(x, tuple) and x[0] == "activity"]
    assert sorted(i for a in asked for i in a) == sorted(["a1", "a3", "t1", "a2", "a3", "t1", "a3", "t1"])  # facts only for the filtered roster
    assert [s["id"] for s in c.get(URL + "?mode=hybrid").json()["subjects"]] == ["t1"]


def test_application_filter_keeps_tool_rows_and_totals_cover_them(monkeypatch):
    c, _ = _app(monkeypatch, [_row("a1", app="app_a"), _row("a2", app="app_b"), _row("t1", "tool")])
    b = c.get(URL + "?application=app_a").json()
    assert ("tool", "t1") in [(s["kind"], s["id"]) for s in b["subjects"]] and ("agent", "a2") not in [(s["kind"], s["id"]) for s in b["subjects"]]
    assert b["totals"]["tool_governance"]["status"] != "no_data"


def test_mode_embedded_keeps_tool_rows(monkeypatch):
    c, _ = _app(monkeypatch, [_row("a1", mode="proxy"), _row("a2", mode="embedded"), _row("t1", "tool")])
    assert [(s["kind"], s["id"]) for s in c.get(URL + "?mode=embedded").json()["subjects"]] == [("agent", "a2"), ("tool", "t1")]


def test_unknown_mode_message_lists_both(monkeypatch):
    c, _ = _app(monkeypatch, [])
    assert "proxy, embedded, hybrid, both or observe_only" in c.get(URL + "?mode=weird").text


def test_mode_both_means_hybrid_and_an_unknown_mode_is_422(monkeypatch):
    c, _ = _app(monkeypatch, [_row("a1", mode="hybrid")])
    assert [s["id"] for s in c.get(URL + "?mode=hybrid").json()["subjects"]] == ["a1"]
    assert c.get(URL + "?mode=weird").status_code == 422


def test_filter_by_department(monkeypatch):
    c, _ = _app(monkeypatch, [_row("a1", dept="d1"), _row("a2", dept="d2")])
    assert [s["id"] for s in c.get(URL + "?department=d2").json()["subjects"]] == ["a2"]


def test_empty_workspace_is_no_data(monkeypatch):
    c, _ = _app(monkeypatch, [])
    b = c.get(URL).json()
    assert b["subjects"] == []
    for angle in ANGLES:
        t = b["totals"][angle]
        assert t["pct"] is None and t["status"] == "no_data" and t["covered"] == 0 and t["gap"] == 0


def test_an_agent_and_a_tool_with_the_same_id_both_appear(monkeypatch):
    seen = {}

    c, calls = _app(monkeypatch, [_row("same"), _row("same", "tool")])

    def act(conn, ws, subjects, d_from, d_to):  # facts per kind, so one subject's facts cannot overwrite the other's
        seen.setdefault("activity", []).append([s["kind"] for s in subjects])
        return {s["id"]: ({"observability": {"runs": 5, "tool_events": 1}} if s["kind"] == "agent"
                          else {"observability": {"tool_events": 0}}) for s in subjects}
    monkeypatch.setattr(cc, "facts_activity", act)
    b = c.get(URL).json()
    assert [(s["kind"], s["id"]) for s in b["subjects"]] == [("agent", "same"), ("tool", "same")]
    assert _cells(b, "agent", "same")["data_guard"]["state"] != "not_applicable"
    assert _cells(b, "tool", "same")["data_guard"]["state"] == "not_applicable"
    assert _cells(b, "agent", "same")["observability"] != _cells(b, "tool", "same")["observability"]
    assert sorted(seen["activity"], key=len) == [["agent"], ["tool"]]


def test_route_classes_are_declared_in_the_access_and_scope_tables():
    route = ("GET", "/api/w/{workspace_id}/governance/capability-coverage")
    assert access.ROUTE_PERMISSIONS[route] == "read"
    assert scope.ROUTE_SCOPES[route] == scope.WS_MEMBER


# ------------------------------------------------------------------------------------------------ a real seeded workspace
@pytest.fixture
def pg_app(monkeypatch):
    import psycopg
    from context_compiler import agent_presence, application_store, catalog_store, custom_role_store, runs
    from context_compiler.metrics.postgres import SCHEMA_SQL
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    ec.reset_cache()
    with scratch_dsn("cc_test_capapi") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            c.execute(runs.RUN_TABLES_SQL)
            catalog_store.ensure_schema(c)
            c.execute(application_store.SCHEMA)
            c.execute(agent_presence.SCHEMA)
            c.execute(custom_role_store.SCHEMA)
            c.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_t', 'T') ON CONFLICT DO NOTHING")
            for ws in ("ws_a", "ws_b"):
                c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, 'org_t', %s) ON CONFLICT DO NOTHING", (ws, ws))
            c.execute("INSERT INTO cc_principals (principal_id, kind, display_name, created_by) VALUES ('sp_a', 'service_principal', 'a', 't')")
            c.execute("INSERT INTO cc_applications (application_id, workspace_id, principal_id, name, environment, client_profile, "
                      "created_by, integration_mode) VALUES ('app_a', 'ws_a', 'sp_a', 'billing', 'production', 'codex', 't', 'embedded')")
            c.execute("INSERT INTO cc_workspace_members (workspace_id, principal_id, added_by) VALUES ('ws_a', 'sp_a', 't')")
            c.execute("INSERT INTO cc_agents (workspace_id, name) VALUES ('ws_a', 'seeded')")
            c.execute("INSERT INTO cc_agent_applications (workspace_id, agent_name, application_id) VALUES ('ws_a', 'seeded', 'app_a')")
            c.commit()

        class Pool:
            def connection(self): return psycopg.connect(dsn)

        class Db:
            read_only = False
            _pool = Pool()

        monkeypatch.setattr(ec, "flag_on", lambda env=None: True)
        monkeypatch.setattr(ec, "enabled_for", lambda conn, ws, env=None: True)

        def scoped(request, write=False):
            return ("ws_a", None)
        app = FastAPI()
        api.register_routes(app, lambda: Db(), scoped, clock=lambda: NOW)
        client = TestClient(app)
        client.dsn = dsn
        yield client


@requires_postgres
def test_route_returns_matrix_for_seeded_workspace(pg_app):
    b = pg_app.get(URL).json()
    assert [(s["kind"], s["id"]) for s in b["subjects"] if s["kind"] == "agent"] == [("agent", "seeded")]
    s = b["subjects"][0]
    assert s["application_id"] == "app_a" and s["mode"] == "embedded"
    assert sorted(s["cells"]) == sorted(ANGLES)
    assert all(set(c) == {"state", "reason"} for c in s["cells"].values())
    assert b["totals"]["observability"]["status"] != "no_data"
    assert pg_app.get(URL + "?application=nope").json()["subjects"] == []
    assert pg_app.get(URL + "?mode=proxy").json()["subjects"] == []


# ------------------------------------------------------------------------------------------------------------ trend
def _trend_app(monkeypatch, **kw):
    c, calls = _app(monkeypatch, [_row("a1")], **kw)
    monkeypatch.setattr(cc, "snapshot", lambda conn, ws, now: calls.append(("snapshot", ws, now)) or 9)
    monkeypatch.setattr(cc, "read_trend", lambda conn, ws, days, now=None: calls.append(("trend", ws, days)) or
                        [{"day": "2026-12-03", "angle": "audit", "covered": 1, "gap": 0, "not_supported": 0, "pct": 100.0}])
    return c, calls


def test_route_returns_the_trend_and_snapshots_once_per_day(monkeypatch):
    c, calls = _trend_app(monkeypatch)
    b = c.get(URL).json()
    assert b["trend"] == [{"day": "2026-12-03", "angle": "audit", "covered": 1, "gap": 0, "not_supported": 0, "pct": 100.0}]
    c.get(URL)
    c.get(URL + "?days=7")
    assert [x for x in calls if isinstance(x, tuple) and x[0] == "snapshot"] == [("snapshot", "ws_a", NOW)]


def test_read_only_database_takes_no_snapshot_but_reads_the_trend(monkeypatch):
    c, calls = _trend_app(monkeypatch, read_only=True)
    b = c.get(URL).json()
    assert len(b["trend"]) == 1
    assert not [x for x in calls if isinstance(x, tuple) and x[0] == "snapshot"]


def test_a_trend_failure_does_not_fail_the_route(monkeypatch):
    c, calls = _app(monkeypatch, [_row("a1")])
    def boom(*a, **k): raise RuntimeError("no")
    monkeypatch.setattr(cc, "snapshot", boom)
    monkeypatch.setattr(cc, "read_trend", boom)
    r = c.get(URL)
    assert r.status_code == 200 and r.json()["trend"] == [] and len(r.json()["subjects"]) == 1


def test_a_failed_snapshot_is_retried_and_the_stored_trend_still_returned(monkeypatch):
    c, calls = _trend_app(monkeypatch)
    state = {"n": 0}
    def flaky(conn, ws, now):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("no")
        return 9
    monkeypatch.setattr(cc, "snapshot", flaky)
    assert len(c.get(URL).json()["trend"]) == 1
    c.get(URL)
    c.get(URL)
    assert state["n"] == 2


@requires_postgres
def test_route_returns_a_registered_tool_with_cells(pg_app):
    import psycopg
    from context_compiler import catalog_store
    with psycopg.connect(pg_app.dsn) as c:
        c.execute("INSERT INTO cc_tool_policy (org_id) VALUES ('org_t') ON CONFLICT DO NOTHING")
        catalog_store.add_asset(c, "ns_default", "tool", "search", "", "t")
        c.commit()
    b = pg_app.get(URL)
    assert b.status_code == 200
    body = b.json()
    (tool,) = [s for s in body["subjects"] if s["kind"] == "tool"]
    assert tool["id"] == "search" and sorted(tool["cells"]) == sorted(ANGLES)
    assert tool["cells"]["tool_governance"]["state"] in ("covered", "gap")
    assert body["totals"]["tool_governance"]["status"] != "no_data"


@requires_postgres
def test_route_snapshots_the_seeded_workspace_once_per_day(pg_app):
    import psycopg
    first = pg_app.get(URL).json()
    assert len(first["trend"]) == 9 and {t["day"] for t in first["trend"]} == {"2026-12-03"}
    pg_app.get(URL)
    with psycopg.connect(pg_app.dsn) as c:
        assert c.execute("SELECT count(*) FROM cc_capability_coverage_daily WHERE workspace_id = 'ws_a'").fetchone()[0] == 9


def test_mode_observe_only_filters_on_the_gathered_facts(monkeypatch):
    c, calls = _app(monkeypatch, [_row("a1", mode="embedded"), _row("a2", mode="embedded"), _row("t1", "tool")])
    monkeypatch.setattr(cc, "facts_activity", lambda conn, ws, subjects, d_from, d_to: {
        "a1": {"observability": {"runs": 2, "observe_only": True}}, "a2": {"observability": {"runs": 2, "observe_only": False}}})
    b = c.get(URL + "?mode=observe_only").json()
    assert b["filters"]["mode"] == "observe_only"
    assert [(s["kind"], s["id"], s["mode"]) for s in b["subjects"]] == [("agent", "a1", "observe_only"), ("tool", "t1", "proxy")]
    assert _cells(b, "agent", "a1")["data_guard"] == {"state": "not_supported", "reason": "observe_only"}
    # the observed agent is no longer an embedded one; the mixed agent still is
    assert [s["id"] for s in c.get(URL + "?mode=embedded").json()["subjects"] if s["kind"] == "agent"] == ["a2"]
    assert {s["id"]: s["mode"] for s in c.get(URL).json()["subjects"] if s["kind"] == "agent"} == {"a1": "observe_only", "a2": "embedded"}
