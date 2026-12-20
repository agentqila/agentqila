"""Capability coverage activity evidence on scratch Postgres (never ccdb): run, guard, compression and identity facts of an
agent over a window, scoped by workspace. Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import datetime as dt
import json
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres

from context_compiler import capability_coverage as cc, catalog_store as store, enforcement_coverage as ec  # noqa: E402

NOW = int(dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
D_FROM, D_TO = cc.window(30, NOW)


@pytest.fixture
def conn(monkeypatch):
    import psycopg
    from context_compiler import agent_presence, application_store, custom_role_store, runs
    from context_compiler.metrics.postgres import SCHEMA_SQL
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    ec.reset_cache()
    with scratch_dsn("cc_test_capact") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            c.execute(runs.RUN_TABLES_SQL)
            store.ensure_schema(c)
            c.execute(application_store.SCHEMA)
            c.execute(agent_presence.SCHEMA)
            c.execute(custom_role_store.SCHEMA)
            c.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_t', 'T') ON CONFLICT DO NOTHING")
            for ws in ("ws_a", "ws_b"):
                c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, 'org_t', %s) ON CONFLICT DO NOTHING",
                          (ws, ws))
            c.execute("INSERT INTO cc_principals (principal_id, kind, display_name, created_by) VALUES ('sp_a', 'service_principal', 'a', 't')")
            c.execute("INSERT INTO cc_applications (application_id, workspace_id, principal_id, name, environment, client_profile, "
                      "created_by, integration_mode) VALUES ('app_a', 'ws_a', 'sp_a', 'billing', 'production', 'codex', 't', 'embedded')")
            c.execute("INSERT INTO cc_workspace_members (workspace_id, principal_id, added_by) VALUES ('ws_a', 'sp_a', 't')")
            for ag in ("fresh", "stale", "bedrocker"):
                c.execute("INSERT INTO cc_agents (workspace_id, name) VALUES ('ws_a', %s)", (ag,))
                c.execute("INSERT INTO cc_agent_applications (workspace_id, agent_name, application_id) VALUES ('ws_a', %s, 'app_a')", (ag,))
            c.commit()
            yield c


def _run(c, agent, days_ago, *, requests=4, provider="anthropic", saved=0, chain=None, ws="ws_a", app="app_a"):
    run = str(uuid.uuid4())
    at = dt.datetime.fromtimestamp(NOW / 1000, dt.timezone.utc) - dt.timedelta(days=days_ago)
    c.execute("INSERT INTO cc_runs (run_id, client, provider, started_at, ended_at, compression_tokens_saved) "
              "VALUES (%s, 'embedded-lab', %s, %s, %s, %s)", (run, provider, at, at, saved))
    c.execute("INSERT INTO cc_run_agents (run_id, agent_name, workspace_id, application_id, requests) VALUES (%s, %s, %s, %s, %s)",
              (run, agent, ws, app, requests))
    c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id, chain) VALUES (%s, %s, 'sp_a', %s::jsonb)",
              (run, ws, json.dumps(chain or ["sp_a"])))
    return run


def _subjects(c):
    return cc.roster(c, "ws_a")


def test_runs_in_window_not_outside_it(conn):
    _run(conn, "fresh", 3)
    _run(conn, "stale", 45)
    conn.commit()
    f = cc.facts_activity(conn, "ws_a", _subjects(conn), D_FROM, D_TO)
    assert f["fresh"]["observability"]["runs"] > 0
    assert f["stale"]["observability"]["runs"] == 0
    assert f["fresh"]["observability"]["heartbeat"] is False  # embedded application, no instance has beaten


def test_heartbeat_inside_window(conn):
    conn.execute("INSERT INTO cc_agent_instances (workspace_id, application_id, agent_id, instance_id, sdk_version, config_version, "
                 "workspace_config_version, sequence) VALUES ('ws_a', 'app_a', 'fresh', 'i1', '1', 1, 1, 1)")
    conn.commit()
    f = cc.facts_activity(conn, "ws_a", _subjects(conn), D_FROM, D_TO)
    assert f["fresh"]["observability"]["heartbeat"] is True and f["stale"]["observability"]["heartbeat"] is False


def test_bedrock_application_compression_is_provider_supported(conn):
    _run(conn, "bedrocker", 2, provider="Bedrock")
    _run(conn, "fresh", 2, provider="anthropic", saved=50)
    conn.commit()
    f = cc.facts_activity(conn, "ws_a", _subjects(conn), D_FROM, D_TO)
    assert f["bedrocker"]["compression"]["provider_supported"] is True  # Converse is compressed (UNSUPPORTED_COMPRESSION is empty)
    assert f["fresh"]["compression"]["provider_supported"] is True
    assert f["fresh"]["compression"] == {"eligible_calls": 4, "compressed_calls": 4, "provider_supported": True}
    assert "provider_supported" not in f["stale"]["compression"]  # no run, no evidence either way


def test_acting_calls_never_exceed_calls(conn):
    _run(conn, "fresh", 1, requests=5, chain=["alice", "sp_a"])
    _run(conn, "fresh", 2, requests=3, chain=["sp_a"])
    conn.commit()
    i = cc.facts_activity(conn, "ws_a", _subjects(conn), D_FROM, D_TO)["fresh"]["identity"]
    assert i == {"acting_calls": 5, "calls": 8, "role_policy": False}
    conn.execute("INSERT INTO cc_custom_roles (role_id, org_id, name, slug, level) VALUES ('r1', 'org_t', 'R', 'r', 'workspace')")
    conn.execute("INSERT INTO cc_role_assignments (assignment_id, org_id, role_id, principal_id, node_kind, node_id, assigned_by) "
                 "VALUES ('as1', 'org_t', 'r1', 'sp_a', 'workspace', 'ws_a', 't')")
    conn.commit()
    assert cc.facts_activity(conn, "ws_a", _subjects(conn), D_FROM, D_TO)["fresh"]["identity"]["role_policy"] is True


def test_guard_counts_come_from_the_application_rollup(conn):
    run = _run(conn, "fresh", 1)
    for i in range(3):
        conn.execute("INSERT INTO cc_exec_events (workspace_id, event_id, run_id, exec_id, type, phase, ts, links, fact) "
                     "VALUES ('ws_a', %s, %s::uuid, %s, 'model_call', 'succeeded', %s, '{}', %s::jsonb)",
                     (f"e{i}", run, f"x{i}", dt.datetime.fromtimestamp(NOW / 1000, dt.timezone.utc) - dt.timedelta(days=1),
                      json.dumps({"basis": "explicit"})))
    conn.execute("INSERT INTO cc_run_applications (run_id, workspace_id, application_id, config_version, config_snapshot) "
                 "VALUES (%s, 'ws_a', 'app_a', 1, '{}')", (run,))
    ec.rollup(conn, "ws_a", D_FROM, D_TO + dt.timedelta(days=1))
    conn.commit()
    f = cc.facts_activity(conn, "ws_a", _subjects(conn), D_FROM, D_TO)
    assert f["fresh"]["data_guard"] == {"guarded_calls": 3, "bypass_calls": 0, "guard_visible": True}


def test_no_rollup_rows_means_no_guard_facts(conn):
    _run(conn, "fresh", 1)
    conn.commit()
    assert "data_guard" not in cc.facts_activity(conn, "ws_a", _subjects(conn), D_FROM, D_TO)["fresh"]


def test_other_workspace_runs_are_not_counted(conn):
    _run(conn, "stale", 2, ws="ws_b", app="")
    conn.commit()
    assert cc.facts_activity(conn, "ws_a", _subjects(conn), D_FROM, D_TO)["stale"]["observability"]["runs"] == 0


def _shared_run(c, agents, saved, chain):
    run = str(uuid.uuid4())
    at = dt.datetime.fromtimestamp(NOW / 1000, dt.timezone.utc) - dt.timedelta(days=1)
    c.execute("INSERT INTO cc_runs (run_id, client, provider, started_at, ended_at, compression_tokens_saved) "
              "VALUES (%s, 'embedded-lab', 'anthropic', %s, %s, %s)", (run, at, at, saved))
    c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id, principal_id, chain) VALUES (%s, 'ws_a', 'sp_a', %s::jsonb)",
              (run, json.dumps(chain)))
    for ag in agents:
        c.execute("INSERT INTO cc_run_agents (run_id, agent_name, workspace_id, application_id, requests) "
                  "VALUES (%s, %s, 'ws_a', 'app_a', 2)", (run, ag))
    return run, at


def test_multi_agent_run_credits_run_level_facts_to_no_agent(conn):
    run, at = _shared_run(conn, ["fresh", "stale"], saved=99, chain=["alice", "sp_a"])
    for i, (xid, ty, parent, label) in enumerate([("a1", "agent", None, "fresh"), ("t1", "tool", "a1", "files"),
                                                   ("a2", "agent", None, "stale")]):
        conn.execute("INSERT INTO cc_exec_events (workspace_id, event_id, run_id, exec_id, parent_exec_id, type, phase, label, "
                     "ts, links, fact) VALUES ('ws_a', %s, %s::uuid, %s, %s, %s, 'succeeded', %s, %s, '{}', '{}')",
                     (f"e{i}", run, xid, parent, ty, label, at))
    conn.commit()
    f = cc.facts_activity(conn, "ws_a", _subjects(conn), D_FROM, D_TO)
    for ag in ("fresh", "stale"):
        assert f[ag]["observability"]["runs"] == 1
        assert "compressed_calls" not in f[ag].get("compression", {}) and "identity" not in f[ag]  # run-level facts: no_evidence, not a sibling's
    assert f["fresh"]["observability"]["tool_events"] == 1  # the exec tree links the tool to its agent
    assert f["stale"]["observability"]["tool_events"] == 0


def test_unlinked_agent_matched_by_name_without_guard(conn):
    run = _run(conn, "proxied", 2, app="")
    conn.execute("INSERT INTO cc_agents (workspace_id, name) VALUES ('ws_a', 'proxied')")
    conn.commit()
    subs = [s for s in _subjects(conn) if s["id"] == "proxied"]
    assert subs[0]["application_id"] == ""
    f = cc.facts_activity(conn, "ws_a", subs, D_FROM, D_TO)["proxied"]
    assert f["observability"]["runs"] == 1 and "heartbeat" not in f["observability"] and "data_guard" not in f
    assert f["identity"]["role_policy"] is False


def test_unattributed_rollup_bucket_is_not_an_unlinked_agents_guard(conn):
    run = _run(conn, "proxied", 1, app="")
    conn.execute("INSERT INTO cc_agents (workspace_id, name) VALUES ('ws_a', 'proxied')")
    conn.execute("INSERT INTO cc_exec_events (workspace_id, event_id, run_id, exec_id, type, phase, ts, links, fact) "
                 "VALUES ('ws_a', 'u1', %s::uuid, 'x1', 'model_call', 'succeeded', %s, '{}', %s::jsonb)",
                 (run, dt.datetime.fromtimestamp(NOW / 1000, dt.timezone.utc) - dt.timedelta(days=1),
                  json.dumps({"basis": "explicit"})))
    ec.rollup(conn, "ws_a", D_FROM, D_TO + dt.timedelta(days=1))
    conn.commit()
    assert any(r["application_id"] == "" and r["governed"] for r in ec.read_daily(conn, "ws_a", D_FROM, D_TO))
    subs = [s for s in _subjects(conn) if s["id"] == "proxied"]
    assert "data_guard" not in cc.facts_activity(conn, "ws_a", subs, D_FROM, D_TO)["proxied"]


def test_missing_role_table_keeps_the_transaction(conn):
    conn.execute("DROP TABLE cc_role_assignments")
    _run(conn, "fresh", 1)
    conn.commit()
    f = cc.facts_activity(conn, "ws_a", _subjects(conn), D_FROM, D_TO)
    assert f["fresh"]["identity"]["role_policy"] is False
    assert conn.execute("SELECT 1").fetchone() == (1,)


# ---------------------------------------------------------------------------------------------- configuration evidence
def _cfg(c, subs=None):
    return cc.facts_config(c, "ws_a", subs if subs is not None else _subjects(c), D_FROM, D_TO)


def _attribute(c, run, app="app_a", ws="ws_a"):
    c.execute("INSERT INTO cc_run_applications (run_id, workspace_id, application_id, config_version, config_snapshot) "
              "VALUES (%s, %s, %s, 1, '{}')", (run, ws, app))


def test_evaluation_enabled_without_results_is_zero_results(conn):
    conn.execute("UPDATE cc_applications SET config = %s::jsonb WHERE application_id = 'app_a'",
                 (json.dumps({"evaluation": {"enabled": True}}),))
    run = _run(conn, "fresh", 2)
    _attribute(conn, run)
    conn.commit()
    assert _cfg(conn)["fresh"]["evaluation"] == {"enabled": True, "results": 0}
    at = dt.datetime.fromtimestamp(NOW / 1000, dt.timezone.utc) - dt.timedelta(days=1)
    conn.execute("INSERT INTO cc_eval_runs (run_id, workspace_id, dataset_name, dataset_version, dataset_hash, target_config, created_at) "
                 "VALUES ('ev1', 'ws_a', 'd', '1', 'h', %s::jsonb, %s)",
                 (json.dumps({"recorded_evaluation": {"source_run_id": run}}), at))
    conn.execute("INSERT INTO cc_eval_runs (run_id, workspace_id, dataset_name, dataset_version, dataset_hash, target_config, created_at) "
                 "VALUES ('ev2', 'ws_b', 'd', '1', 'h', %s::jsonb, %s)",
                 (json.dumps({"recorded_evaluation": {"source_run_id": run}}), at))  # another workspace: not counted
    conn.commit()
    assert _cfg(conn)["fresh"]["evaluation"] == {"enabled": True, "results": 1}


def test_finops_owner_false_without_owner_with_budget_and_cost(conn):
    run = _run(conn, "fresh", 2)
    conn.execute("UPDATE cc_run_agents SET cost_usd = 1.5 WHERE run_id = %s", (run,))
    conn.execute("INSERT INTO cc_workspace_budgets (workspace_id, limit_usd) VALUES ('ws_a', 100)")
    conn.commit()
    assert _cfg(conn)["fresh"]["finops"] == {"cost_rows": 1, "owner": False, "budget": True}
    conn.execute("UPDATE cc_agents SET owner = 'pat' WHERE workspace_id = 'ws_a' AND name = 'fresh'")
    conn.commit()
    f = _cfg(conn)
    assert f["fresh"]["finops"]["owner"] is True and f["stale"]["finops"] == {"cost_rows": 0, "owner": False, "budget": True}


def _use_list_tool(c, name="search"):
    from context_compiler import workspace_store
    cat = c.execute("SELECT catalog_id FROM cc_namespaces WHERE namespace_id = 'ns_default'").fetchone()[0]
    workspace_store.set_binding(c, "ws_a", cat, "read_only", "t")
    c.execute("INSERT INTO cc_tool_policy (org_id) VALUES ('org_t') ON CONFLICT DO NOTHING")  # the roster reads the org's policy row
    asset = store.add_asset(c, "ns_default", "tool", name, "", "t")
    c.execute("INSERT INTO cc_catalog_grants (principal, scope_id, privilege, granted_by) VALUES ('sp_a', %s, 'read', 't')", (asset,))
    return asset


def _decision(c, run, tool, agent="", days_ago=1):
    at = dt.datetime.fromtimestamp(NOW / 1000, dt.timezone.utc) - dt.timedelta(days=days_ago)
    c.execute("INSERT INTO cc_tool_decisions (created_at, request_id, run_id, agent_id, tool, outcome) "
              "VALUES (%s, %s::uuid, %s::uuid, %s, %s, 'allow')", (at, str(uuid.uuid4()), run, agent, tool))


def test_tool_on_use_list_with_decisions_in_window(conn):
    _use_list_tool(conn)
    store.add_asset(conn, "ns_default", "tool", "other", "", "t")
    run = _run(conn, "fresh", 2)
    _decision(conn, run, "search", "fresh")
    _decision(conn, run, "search", "fresh", days_ago=60)  # outside the window
    _decision(conn, None, "search")                       # no run: cannot be placed in a workspace
    conn.commit()
    f = _cfg(conn)
    assert f["search"]["tool_governance"] == {"tools_registered": True, "on_use_list": True, "decisions": 1}
    assert f["other"]["tool_governance"] == {"tools_registered": True, "on_use_list": False, "decisions": 0}


def test_agent_tool_facts_follow_its_declared_tools(conn):
    _use_list_tool(conn)
    conn.execute("UPDATE cc_agents SET tools = '[\"search\"]'::jsonb WHERE workspace_id = 'ws_a' AND name = 'fresh'")
    conn.execute("UPDATE cc_agents SET tools = '[\"search\", \"ghost\"]'::jsonb WHERE workspace_id = 'ws_a' AND name = 'stale'")
    run = _run(conn, "fresh", 2)
    _decision(conn, run, "search", "fresh")
    conn.commit()
    f = _cfg(conn)
    assert f["fresh"]["tool_governance"] == {"tools_registered": True, "on_use_list": True, "decisions": 1}
    assert f["stale"]["tool_governance"] == {"tools_registered": False, "on_use_list": False, "decisions": 0}
    assert "tool_governance" in f["bedrocker"] and "tools_registered" not in f["bedrocker"]["tool_governance"]  # no declared tools


def test_unlinked_agent_gets_no_application_scoped_facts(conn):
    _use_list_tool(conn)
    conn.execute("UPDATE cc_applications SET config = %s::jsonb WHERE application_id = 'app_a'",
                 (json.dumps({"evaluation": {"enabled": True}}),))
    conn.execute("INSERT INTO cc_agents (workspace_id, name, tools) VALUES ('ws_a', 'proxied', '[\"search\"]'::jsonb)")
    conn.execute("INSERT INTO cc_audit_log (action, resource_id) VALUES ('application_update', 'app_a')")
    conn.commit()
    subs = [s for s in _subjects(conn) if s["id"] == "proxied"]
    assert subs and subs[0]["application_id"] == ""
    f = _cfg(conn, subs)["proxied"]
    assert "evaluation" not in f
    assert "on_use_list" not in f["tool_governance"]
    assert f["audit"].get("audit_events", 0) == 0  # the application's audit rows are not the unlinked agent's


def test_audit_events_and_retention(conn):
    at = dt.datetime.fromtimestamp(NOW / 1000, dt.timezone.utc) - dt.timedelta(days=2)
    conn.execute("INSERT INTO cc_audit_log (action, resource_id, timestamp) VALUES ('application_update', 'app_a', %s)", (at,))
    conn.execute("INSERT INTO cc_audit_log (action, resource_id, timestamp) VALUES ('workspace_update', 'ws_a', %s)", (at,))
    conn.execute("INSERT INTO cc_audit_log (action, resource_id, timestamp) VALUES ('workspace_update', 'ws_b', %s)", (at,))
    conn.commit()
    a = _cfg(conn)["fresh"]["audit"]
    assert a == {"audit_events": 2, "retention_set": False}
    conn.execute("INSERT INTO cc_workspace_settings (workspace_id, settings) VALUES ('ws_a', %s::jsonb)",
                 (json.dumps({"telemetry_schema": {"retention_days": 30}}),))
    conn.commit()
    assert _cfg(conn)["fresh"]["audit"]["retention_set"] is True


def test_reliability_detection_and_route(conn, monkeypatch):
    from context_compiler import anomaly_tick
    monkeypatch.setattr(anomaly_tick, "enabled", lambda env=None: True)
    assert _cfg(conn)["fresh"]["reliability"] == {"detection_on": True, "alert_route": False}
    conn.execute("INSERT INTO cc_rule_channels (id, kind, config) VALUES ('c1', 'webhook', '{}')")
    conn.commit()
    monkeypatch.setattr(cc, "_org_count", lambda c: 1)
    assert _cfg(conn)["fresh"]["reliability"]["alert_route"] is True


def test_missing_optional_tables_keep_the_transaction(conn):
    conn.execute("DROP TABLE cc_workspace_budgets")
    conn.execute("DROP TABLE cc_department_budgets")
    conn.execute("DROP TABLE cc_workspace_settings")
    conn.execute("DROP TABLE cc_rule_channels")
    conn.commit()
    f = _cfg(conn)["fresh"]
    assert "budget" not in f["finops"] and "retention_set" not in f["audit"] and "alert_route" not in f["reliability"]
    assert conn.execute("SELECT 1").fetchone() == (1,)


def test_org_channel_counts_only_in_a_single_org_install(conn, monkeypatch):
    from context_compiler import anomaly_tick
    monkeypatch.setattr(anomaly_tick, "enabled", lambda env=None: True)
    conn.execute("INSERT INTO cc_rule_channels (id, kind, config) VALUES ('c1', 'webhook', '{}')")  # org scope
    conn.commit()
    monkeypatch.setattr(cc, "_org_count", lambda c: 1)  # the fixture's catalog schema always holds a second org
    assert _cfg(conn)["fresh"]["reliability"]["alert_route"] is True
    monkeypatch.undo()
    monkeypatch.setattr(anomaly_tick, "enabled", lambda env=None: True)
    assert conn.execute("SELECT count(*) FROM cc_organizations").fetchone()[0] > 1
    assert "alert_route" not in _cfg(conn)["fresh"]["reliability"]
    conn.execute("INSERT INTO cc_rule_channels (id, kind, config, scope_kind, scope_id) VALUES ('c2', 'webhook', '{}', 'workspace', 'ws_a')")
    conn.commit()
    assert _cfg(conn)["fresh"]["reliability"]["alert_route"] is True


def test_unlinked_agent_counts_only_its_applicationless_rows(conn):
    _use_list_tool(conn)
    conn.execute("INSERT INTO cc_agents (workspace_id, name) VALUES ('ws_a', 'proxied')")
    linked = _run(conn, "proxied", 2)  # same name, run under app_a
    free = _run(conn, "proxied", 2, app="")
    conn.execute("UPDATE cc_run_agents SET cost_usd = 1 WHERE run_id IN (%s, %s)", (linked, free))
    _decision(conn, linked, "search", "proxied")
    _decision(conn, free, "search", "proxied")
    conn.commit()
    subs = [s for s in _subjects(conn) if s["id"] == "proxied"]
    assert subs[0]["application_id"] == ""
    f = _cfg(conn, subs)["proxied"]
    assert f["finops"]["cost_rows"] == 1 and f["tool_governance"]["decisions"] == 1


def test_retention_must_be_positive_number(conn):
    for v, want in ((0, False), ("abc", False), (30, True), ("30", True), ("0", False), ("1.5", False), ("-1", False),
                    ("²", False), ("①", False), ("9" * 5000, False)):
        conn.execute("DELETE FROM cc_workspace_settings WHERE workspace_id = 'ws_a'")
        conn.execute("INSERT INTO cc_workspace_settings (workspace_id, settings) VALUES ('ws_a', %s::jsonb)",
                     (json.dumps({"telemetry_schema": {"retention_days": v}}),))
        conn.commit()
        assert _cfg(conn)["fresh"]["audit"]["retention_set"] is want, v


def test_other_workspaces_channel_in_multi_org_is_false_not_omitted(conn, monkeypatch):
    from context_compiler import anomaly_tick
    monkeypatch.setattr(anomaly_tick, "enabled", lambda env=None: True)
    conn.execute("INSERT INTO cc_rule_channels (id, kind, config, scope_kind, scope_id) VALUES ('c9', 'webhook', '{}', 'workspace', 'ws_b')")
    conn.commit()
    assert conn.execute("SELECT count(*) FROM cc_organizations").fetchone()[0] > 1
    assert _cfg(conn)["fresh"]["reliability"]["alert_route"] is False


# ------------------------------------------------------------------------------------------------------ daily trend
def _rows(c, ws="ws_a"):
    return c.execute("SELECT day, angle, covered, gap, not_supported FROM cc_capability_coverage_daily WHERE workspace_id = %s "
                     "ORDER BY day, angle", (ws,)).fetchall()


def test_snapshot_is_idempotent_per_day(conn):
    _run(conn, "fresh", 1)
    conn.commit()
    n = cc.snapshot(conn, "ws_a", NOW)
    conn.commit()
    assert n == 9
    first = _rows(conn)
    assert len(first) == 9 and {r[0] for r in first} == {dt.date(2026, 12, 3)}
    assert cc.snapshot(conn, "ws_a", NOW + 3600_000) == 9  # same UTC day: rewritten, not duplicated
    conn.commit()
    assert _rows(conn) == first
    _run(conn, "stale", 1)  # the data changed: the same day's rows are replaced by the new counts
    conn.commit()
    cc.snapshot(conn, "ws_a", NOW)
    conn.commit()
    assert len(_rows(conn)) == 9
    cc.snapshot(conn, "ws_a", NOW + 86400_000)  # the next day adds a row set
    conn.commit()
    assert len(_rows(conn)) == 18
    assert _rows(conn, "ws_b") == []  # nothing for another workspace
    trend = cc.read_trend(conn, "ws_a", 30, NOW + 86400_000)
    assert len(trend) == 18 and set(trend[0]) == {"day", "angle", "covered", "gap", "not_supported", "pct"}
    assert [t["day"] for t in trend] == sorted(t["day"] for t in trend)


def test_trend_pct_is_null_without_applicable_subjects(conn):
    conn.execute("DELETE FROM cc_agent_applications WHERE workspace_id = 'ws_a'")
    conn.execute("DELETE FROM cc_agents WHERE workspace_id = 'ws_a'")
    conn.commit()
    assert cc.snapshot(conn, "ws_a", NOW) == 9
    conn.commit()
    trend = cc.read_trend(conn, "ws_a", 7, NOW)
    assert len(trend) == 9
    assert all(t["covered"] == 0 and t["gap"] == 0 and t["pct"] is None for t in trend)


def test_trend_pct_is_the_rust_percentage(conn):
    conn.execute("INSERT INTO cc_capability_coverage_daily (workspace_id, day, angle, covered, gap, not_supported, pct) "
                 "VALUES ('ws_a', '2026-12-03', 'audit', 1, 3, 2, 25.0)")
    conn.commit()
    (t,) = cc.read_trend(conn, "ws_a", 7, NOW)
    assert t["pct"] == 25.0 and t["not_supported"] == 2


def test_read_trend_without_the_table_keeps_the_transaction(conn):
    conn.execute("DROP TABLE cc_capability_coverage_daily")
    conn.commit()
    assert cc.read_trend(conn, "ws_a", 7, NOW) == []
    assert cc.snapshot(conn, "ws_a", NOW) == 0
    assert conn.execute("SELECT 1").fetchone() == (1,)


# --- observe-only sources (OTLP, Bedrock trace import) ----------------------------------------------------------------

def _observed_step(c, run):
    c.execute("INSERT INTO cc_trace_steps (request_id, seq, component, action, run_id) VALUES (%s, 1, 'observe_only', 'imported', %s)",
              (str(uuid.uuid4()), run))


def _managed_checks(c, n, ws="ws_a", principal="sp_a"):
    token = f"tok_{ws}_{principal}"[:16].ljust(16, "x")
    c.execute("INSERT INTO cc_workspace_tokens (token_id, principal_id, workspace_id, name, prefix, token_hash, created_by, expires_at) "
              "VALUES (%s, %s, %s, 't', 'ccwt_x', %s, 't', NOW() + INTERVAL '30 days') ON CONFLICT DO NOTHING",
              (token, principal, ws, "0" * 64))
    at = dt.datetime.fromtimestamp(NOW / 1000, dt.timezone.utc) - dt.timedelta(days=1)
    c.execute("INSERT INTO cc_auth_events (minute, outcome, workspace_id, token_id, count) VALUES (%s, 'managed_tool_check', %s, %s, %s)",
              (at.replace(second=0, microsecond=0), ws, token, n))


def _cells(c, kind_ids):
    rows = cc.roster(c, "ws_a")
    facts = cc.gather_facts(c, "ws_a", rows, D_FROM, D_TO)
    out = cc.matrix([{**r, "mode": cc.effective_mode(r, facts.get((r["kind"], r["id"]), {})),
                      "facts": facts.get((r["kind"], r["id"]), {})} for r in rows])
    return {(x["id"], x["angle"]): (x["state"], x["reason"]) for x in out["cells"] if x["id"] in kind_ids}, facts, rows


def test_coverage_marks_otlp_agent_observe_only(conn):
    for _ in range(2):  # every run of `bedrocker` is an observed import
        _observed_step(conn, _run(conn, "bedrocker", 1))
    _observed_step(conn, _run(conn, "fresh", 2))  # `fresh` has an observed run and a normal one: mixed
    _run(conn, "fresh", 1)
    _managed_checks(conn, 5)
    conn.commit()
    cells, facts, rows = _cells(conn, {"bedrocker", "fresh"})
    assert facts[("agent", "bedrocker")]["observability"]["observe_only"] is True
    assert facts[("agent", "fresh")]["observability"]["observe_only"] is False
    assert cells[("bedrocker", "observability")] == ("covered", "evidence")  # embedded application, no heartbeat needed
    assert cells[("bedrocker", "data_guard")] == ("not_supported", "observe_only")
    assert cells[("bedrocker", "compression")] == ("not_supported", "observe_only")
    # tool checks were recorded for its application and it is the application's only observed agent: normal tool rules
    assert facts[("agent", "bedrocker")]["tool_governance"]["managed_tool_check"] == 5
    assert cells[("bedrocker", "tool_governance")][1] != "observe_only"
    # the mixed agent follows the normal rules and is not credited with the checks
    assert "managed_tool_check" not in facts[("agent", "fresh")].get("tool_governance", {})
    assert cells[("fresh", "compression")][1] != "observe_only"
    assert cells[("fresh", "tool_governance")][1] != "observe_only" or cells[("fresh", "tool_governance")][0] != "not_supported"
    modes = {r["id"]: cc.effective_mode(r, facts.get((r["kind"], r["id"]), {})) for r in rows}
    assert modes["bedrocker"] == "observe_only" and modes["fresh"] == "embedded"


def test_observe_only_without_tool_checks_and_other_workspace_checks(conn):
    _observed_step(conn, _run(conn, "bedrocker", 1))
    _managed_checks(conn, 7, ws="ws_b", principal="sp_a")  # another workspace's count is never read
    conn.commit()
    cells, facts, _ = _cells(conn, {"bedrocker"})
    assert "tool_governance" not in facts[("agent", "bedrocker")] or "managed_tool_check" not in facts[("agent", "bedrocker")]["tool_governance"]
    assert cells[("bedrocker", "tool_governance")] == ("not_supported", "observe_only")


def test_two_observed_agents_share_checks_unattributed(conn):
    _observed_step(conn, _run(conn, "bedrocker", 1))
    _observed_step(conn, _run(conn, "stale", 1))
    _managed_checks(conn, 4)
    conn.commit()
    cells, facts, _ = _cells(conn, {"bedrocker", "stale"})
    for a in ("bedrocker", "stale"):  # a check names no agent: not credited to either
        assert cells[(a, "tool_governance")] == ("not_supported", "observe_only")


def _agent_checks(c, agent, n, ws="ws_a", principal="sp_a"):
    at = dt.datetime.fromtimestamp(NOW / 1000, dt.timezone.utc) - dt.timedelta(days=1)
    c.execute("INSERT INTO cc_managed_checks (minute, workspace_id, principal_id, agent, count) VALUES (%s, %s, %s, %s, %s)",
              (at.replace(second=0, microsecond=0), ws, principal, agent, n))


def test_checks_that_name_their_agent_are_credited_to_that_agent_only(conn):
    _observed_step(conn, _run(conn, "bedrocker", 1))
    _observed_step(conn, _run(conn, "stale", 1))
    _managed_checks(conn, 4)  # the application-level count would credit neither (two observed agents)
    _agent_checks(conn, "bedrocker", 4)
    conn.commit()
    cells, facts, _ = _cells(conn, {"bedrocker", "stale"})
    assert facts[("agent", "bedrocker")]["tool_governance"]["managed_tool_check"] == 4
    assert cells[("bedrocker", "tool_governance")][1] != "observe_only"
    assert cells[("stale", "tool_governance")] == ("not_supported", "observe_only")


def test_other_workspace_agent_checks_are_never_read(conn):
    _observed_step(conn, _run(conn, "bedrocker", 1))
    _agent_checks(conn, "bedrocker", 9, ws="ws_b")
    conn.commit()
    cells, facts, _ = _cells(conn, {"bedrocker"})
    assert "managed_tool_check" not in facts[("agent", "bedrocker")].get("tool_governance", {})
    assert cells[("bedrocker", "tool_governance")] == ("not_supported", "observe_only")
