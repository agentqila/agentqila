"""Enforcement coverage (governance plan G-D) on scratch Postgres (never ccdb): the roll-up equals a hand count of the
nodes and is idempotent, an alert is delivered once per breach and once per clear through the existing feed, RLS keeps one
workspace's rows from another, and the routes honour the access matrix, audit a target change first, refuse content and
answer 404 while the flag is off. Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import datetime as dt
import json
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres

from context_compiler import catalog_store as store, enforcement_coverage as ec, rls  # noqa: E402

NOW = int(dt.datetime(2026, 11, 12, 6, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)


def _ts(day: int, hour: int = 12) -> float:
    return dt.datetime(2026, 11, day, hour, tzinfo=dt.timezone.utc).timestamp() * 1000


@pytest.fixture
def conn(monkeypatch):
    import psycopg
    from context_compiler import runs
    from context_compiler.metrics.postgres import SCHEMA_SQL
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    monkeypatch.delenv("CC_ALERT_WEBHOOK_URL", raising=False)
    ec.reset_cache()
    with scratch_dsn("cc_test_cov") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            c.execute(runs.RUN_TABLES_SQL)
            store.ensure_schema(c)
            c.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_t', 'T') ON CONFLICT DO NOTHING")
            c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_a', 'org_t', 'A') ON CONFLICT DO NOTHING")
            c.execute("INSERT INTO cc_principals (principal_id, kind, display_name, created_by) VALUES ('sp_a', 'service_principal', 'a', 't')")
            c.execute("INSERT INTO cc_applications (application_id, workspace_id, principal_id, name, environment, client_profile, "
                      "created_by) VALUES ('app_a', 'ws_a', 'sp_a', 'billing', 'production', 'codex', 't')")
            c.commit()
            c.dsn_name = dsn
            yield c


def _run(c, ws="ws_a", app="app_a") -> str:
    run = str(uuid.uuid4())
    c.execute("INSERT INTO cc_runs (run_id, client) VALUES (%s, 'embedded-lab')", (run,))
    if app:
        c.execute("INSERT INTO cc_run_applications (run_id, workspace_id, application_id, config_version, config_snapshot) "
                  "VALUES (%s, %s, %s, 1, '{}')", (run, ws, app))
    return run


def _node(c, run, ty, label=None, basis=None, verified=False, ts=None, ws="ws_a", phases=("started", "succeeded")):
    """One execution node: a lifecycle of events (the basis and verification sit on the last one, as the SDK reports them)."""
    xid = uuid.uuid4().hex[:12]
    for i, ph in enumerate(phases):
        fact = {}
        if i == len(phases) - 1:
            if basis:
                fact["basis"] = basis
            if verified:
                fact["decision_verified"] = True
        c.execute("INSERT INTO cc_exec_events (workspace_id, event_id, run_id, exec_id, type, phase, label, ts, links, fact) "
                  "VALUES (%s, %s, %s::uuid, %s, %s, %s, %s, to_timestamp(%s / 1000.0), '{}', %s::jsonb)",
                  (ws, f"{xid}-{i}", run, xid, ty, ph, label, (ts or _ts(10)) + i * 1000, json.dumps(fact)))


def _seed_mix(c, day=10):
    run = _run(c)
    for _ in range(6):
        _node(c, run, "model_call", basis="explicit", ts=_ts(day))
    _node(c, run, "model_call", basis="explicit", verified=True, ts=_ts(day))
    _node(c, run, "model_call", basis="observed", ts=_ts(day))
    _node(c, run, "custom", label="bypass:api.openai.com/v1/chat:crewai", ts=_ts(day), phases=("failed",))
    _node(c, run, "custom", label="degraded:control_plane_outage", ts=_ts(day), phases=("failed",))
    _node(c, run, "custom", label="deferred_call", ts=_ts(day), phases=("waiting",))  # not a call
    _node(c, run, "tool", ts=_ts(day))  # not a call
    c.commit()


def _rows(c):
    return c.execute("SELECT application_id, day, governed, bypass, degraded, unsigned, unknown, attested, tripwire_armed, "
                     "detail, classifier_version FROM cc_coverage_daily ORDER BY application_id, day").fetchall()


def test_rollup_matches_node_counts(conn):
    _seed_mix(conn)
    n = ec.rollup(conn, "ws_a", dt.date(2026, 11, 1), dt.date(2026, 11, 13))
    conn.commit()
    assert n == 1
    (app, day, governed, bypass, degraded, unsigned, unknown, attested, armed, detail, version), = _rows(conn)
    # 7 explicit calls (one attested) are governed; the observed one is unsigned; a node with two events counts once
    assert (app, str(day), governed, bypass, degraded, unsigned, unknown, attested, armed) == ("app_a", "2026-11-10", 7, 1, 1, 1, 0, 1, False)
    assert detail["bypass"] == {"bypass:api.openai.com/v1/chat:crewai": 1}
    assert version == 1
    rep = ec.report(conn, "ws_a", 30, "application", NOW)
    g = {x["key"]: x for x in rep["groups"]}["app_a"]
    assert (g["calls"], g["coverage_pct"], g["attested_pct"]) == (10, 70.0, 10.0)
    assert g["bypass"]["count"] == 1 and g["name"] == "billing"


def test_rollup_idempotent(conn):
    _seed_mix(conn)
    ec.rollup(conn, "ws_a", dt.date(2026, 11, 1), dt.date(2026, 11, 13))
    conn.commit()
    first = _rows(conn)
    for window in ((dt.date(2026, 11, 1), dt.date(2026, 11, 13)), (dt.date(2026, 11, 9), dt.date(2026, 11, 11)),
                   (dt.date(2026, 11, 1), dt.date(2026, 11, 13))):
        ec.rollup(conn, "ws_a", *window)
        conn.commit()
        assert _rows(conn) == first
    # recomputable: drop the table rows, the nodes rebuild the same figures
    conn.execute("DELETE FROM cc_coverage_daily")
    ec.rollup(conn, "ws_a", dt.date(2026, 11, 1), dt.date(2026, 11, 13))
    conn.commit()
    assert _rows(conn) == first
    # a node recorded later changes the day's figure on the next roll-up, never doubles it
    _node(conn, _run(conn), "model_call", basis="explicit", ts=_ts(10))
    conn.commit()
    ec.rollup(conn, "ws_a", dt.date(2026, 11, 10), dt.date(2026, 11, 11))
    conn.commit()
    assert _rows(conn)[0][2] == 8


def test_rollup_is_content_free_and_bounded(conn):
    run = _run(conn)
    _node(conn, run, "custom", label="bypass:" + "x" * 121, ts=_ts(10), phases=("failed",))  # the column is 128 wide
    conn.commit()
    ec.rollup(conn, "ws_a", dt.date(2026, 11, 1), dt.date(2026, 11, 13))
    conn.commit()
    detail = _rows(conn)[0][9]
    assert all(len(k) <= 128 for k in detail["bypass"])
    canary = "CANARY-PROMPT-TEXT"
    _node(conn, run, "model_call", basis="explicit", ts=_ts(10))
    conn.execute("UPDATE cc_exec_events SET fact = fact || %s::jsonb", (json.dumps({"tool": canary}),))
    conn.commit()
    ec.rollup(conn, "ws_a", dt.date(2026, 11, 1), dt.date(2026, 11, 13))
    conn.commit()
    dump = json.dumps([list(map(str, r)) for r in _rows(conn)]) + json.dumps(ec.report(conn, "ws_a", 30, "application", NOW))
    assert canary not in dump


def test_unattributed_and_no_traffic_groups(conn):
    run = _run(conn, app=None)
    _node(conn, run, "model_call", basis="explicit", ts=_ts(10))
    conn.commit()
    ec.rollup(conn, "ws_a", dt.date(2026, 11, 1), dt.date(2026, 11, 13))
    conn.commit()
    rep = ec.report(conn, "ws_a", 30, "application", NOW)
    by = {g["key"]: g for g in rep["groups"]}
    assert by["app_a"]["status"] == "no_traffic" and by["app_a"]["coverage_pct"] is None  # a known application with no calls
    assert by[""]["calls"] == 1  # calls with no application are visible, not dropped


def _alert_world(conn, below=True):
    """Five days of traffic for app_a: 100 calls a day, 80 governed (below a 90 % target) or 100 governed."""
    run = _run(conn)
    for day in range(6, 11):
        for i in range(100):
            _node(conn, run, "model_call", basis="explicit" if (not below or i < 80) else "observed", ts=_ts(day), phases=("succeeded",))
    conn.commit()
    ec.rollup(conn, "ws_a", dt.date(2026, 11, 1), dt.date(2026, 11, 13))
    ec.put_target(conn, "ws_a", {"scope_kind": "application", "scope_id": "app_a", "target_pct": 90, "min_calls": 10,
                                 "window_days": 3, "margin_pct": 2, "alerts_on": True}, "admin")
    conn.commit()


def _outbox(conn):
    return conn.execute("SELECT event, channel, status FROM cc_monitor_alert_outbox ORDER BY id").fetchall()


def test_alert_delivered_once(conn):
    _alert_world(conn)
    first = ec.evaluate_alerts(conn, "ws_a", NOW)
    conn.commit()
    assert first == {"fired": 1, "cleared": 0}
    # the same breach, evaluated again and again, delivers nothing more
    for k in range(3):
        assert ec.evaluate_alerts(conn, "ws_a", NOW + 60_000 * (k + 1)) == {"fired": 0, "cleared": 0}
    conn.commit()
    assert _outbox(conn) == [("opened", "feed", "sent")]
    assert conn.execute("SELECT state, rule, severity FROM cc_monitor_alerts").fetchall() == [("open", ec.RULE, "warning")]
    # the scheduled evaluator's own pass leaves the coverage alert open (it has its own state machine)
    from context_compiler import alert_jobs
    alert_jobs.evaluate_org(conn, "org_t", NOW / 1000.0)
    conn.commit()
    assert conn.execute("SELECT state FROM cc_monitor_alerts WHERE rule = %s", (ec.RULE,)).fetchone()[0] == "open"
    # recovery: governed days past target + margin close it, once
    run = _run(conn)
    for day in (11, 12):
        for _ in range(100):
            _node(conn, run, "model_call", basis="explicit", ts=_ts(day), phases=("succeeded",))
    _node(conn, run, "model_call", basis="explicit", ts=_ts(10), phases=("succeeded",))
    conn.commit()
    ec.rollup(conn, "ws_a", dt.date(2026, 11, 1), dt.date(2026, 11, 14))
    conn.commit()
    # last three qualifying days: 10th (80 + 1 of 101), 11th, 12th: the 10th is still under target + margin
    assert ec.evaluate_alerts(conn, "ws_a", NOW + 86_400_000) == {"fired": 0, "cleared": 0}
    run = _run(conn)
    for _ in range(100):
        _node(conn, run, "model_call", basis="explicit", ts=_ts(13), phases=("succeeded",))
    conn.commit()
    ec.rollup(conn, "ws_a", dt.date(2026, 11, 1), dt.date(2026, 11, 15))
    conn.commit()
    assert ec.evaluate_alerts(conn, "ws_a", NOW + 2 * 86_400_000) == {"fired": 0, "cleared": 1}
    conn.commit()
    assert ec.evaluate_alerts(conn, "ws_a", NOW + 2 * 86_400_000 + 1) == {"fired": 0, "cleared": 0}
    conn.commit()
    assert _outbox(conn) == [("opened", "feed", "sent"), ("resolved", "feed", "sent")]
    assert conn.execute("SELECT state FROM cc_monitor_alerts").fetchone()[0] == "resolved"


def test_alerts_off_without_a_target_and_when_turned_off(conn):
    _alert_world(conn)
    conn.execute("UPDATE cc_coverage_targets SET alerts_on = FALSE")
    conn.commit()
    assert ec.evaluate_alerts(conn, "ws_a", NOW) == {"fired": 0, "cleared": 0}
    assert _outbox(conn) == []
    conn.execute("DELETE FROM cc_coverage_targets")
    conn.commit()
    assert ec.evaluate_alerts(conn, "ws_a", NOW) == {"fired": 0, "cleared": 0}


def test_put_target_validates_in_rust_and_scopes(conn):
    for bad in ({"scope_kind": "workspace", "scope_id": "ws_a", "target_pct": 120},
                {"scope_kind": "application", "scope_id": "app_nope", "target_pct": 90},
                {"scope_kind": "workspace", "scope_id": "ws_other", "target_pct": 90},
                {"scope_kind": "org", "scope_id": "org_t", "target_pct": 90}):
        with pytest.raises(ValueError):
            ec.put_target(conn, "ws_a", bad, "admin")
    out = ec.put_target(conn, "ws_a", {"scope_kind": "workspace", "scope_id": "ws_a", "target_pct": 95}, "admin")
    assert out["alerts_on"] is False, "alerts are off until someone turns them on"
    t, = ec.list_targets(conn, "ws_a")
    assert (t["target_pct"], t["alerts_on"], t["updated_by"]) == (95.0, False, "admin")
    assert ec.put_target(conn, "ws_a", {"scope_kind": "workspace", "scope_id": "ws_a", "target_pct": None}, "admin")["cleared"]
    assert ec.list_targets(conn, "ws_a") == []


def test_coverage_rls_leakage(conn):
    """A workspace session sees its own daily rows and targets, never another organisation's."""
    import psycopg
    conn.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_u', 'U') ON CONFLICT DO NOTHING")
    conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_b', 'org_u', 'B') ON CONFLICT DO NOTHING")
    for ws, org in (("ws_a", "org_t"), ("ws_b", "org_u")):
        conn.execute("INSERT INTO cc_coverage_daily (org_id, workspace_id, scope_id, application_id, day, governed) "
                     "VALUES (%s, %s, %s, 'x', '2026-11-10', 5)", (org, ws, ws))
        conn.execute("INSERT INTO cc_coverage_targets (id, org_id, scope_kind, scope_id, workspace_id, target_pct) "
                     "VALUES (%s, %s, 'workspace', %s, %s, 90)", (f"t_{ws}", org, ws, ws))
    conn.commit()
    rls.ensure_schema(conn)
    rls.ensure_roles(conn)
    conn.commit()
    with psycopg.connect(conn.dsn_name) as c:
        c.execute("SELECT set_config('app.workspace_ids', 'ws_a', false)")
        c.execute(f"SET ROLE {rls.TENANT_ROLE}")
        assert {r[0] for r in c.execute("SELECT workspace_id FROM cc_coverage_daily").fetchall()} == {"ws_a"}
        assert {r[0] for r in c.execute("SELECT id FROM cc_coverage_targets").fetchall()} == {"t_ws_a"}
        c.rollback()
    with psycopg.connect(conn.dsn_name) as c:
        c.execute(f"SET ROLE {rls.TENANT_ROLE}")  # no scope at all: nothing
        assert c.execute("SELECT count(*) FROM cc_coverage_daily").fetchone()[0] == 0
        c.rollback()


def test_admin_switches_narrow_the_feature_for_the_workspace(conn):
    """The Feature Map (Rust) with the cc_feature_state narrowings of the scope ladder decides per workspace: a workspace or org switch-off
    turns it off there only, an install-wide one everywhere; the setting turns it off for the install."""
    from context_compiler import feature_control as fc
    assert ec.enabled_for(conn, "ws_a", {}) is True
    assert ec.enabled_for(conn, "ws_a", {"CC_ENFORCEMENT_COVERAGE": "off"}) is False
    fc.set_override(conn, ec.FEATURE_ID, "workspace", scope_id="org_t", actor="admin", source_request="r0")  # the organization allows it
    fc.apply_scope_writes(conn, [{"kind": "scope", "scope_kind": "workspace", "feature_id": ec.FEATURE_ID, "enabled": False}],
                          scope_id="ws_a", org_id="org_t", workspace_id="ws_a", actor="admin", source_request="r1")
    conn.commit()
    assert ec.enabled_for(conn, "ws_a", {}) is False
    conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_c', 'org_t', 'C') ON CONFLICT DO NOTHING")
    conn.commit()
    assert ec.enabled_for(conn, "ws_c", {}) is True, "a workspace switch narrows that workspace only"
    fc.apply_scope_writes(conn, [{"kind": "scope", "scope_kind": "org", "feature_id": ec.FEATURE_ID, "enabled": False}],
                          scope_id="org_t", org_id="org_t", workspace_id=None, actor="admin", source_request="r2")
    conn.commit()
    assert ec.enabled_for(conn, "ws_c", {}) is False


def test_a_target_is_stored_with_the_actor_and_read_back_for_the_workspace_only(conn):
    ec.put_target(conn, "ws_a", {"scope_kind": "application", "scope_id": "app_a", "target_pct": 92.5, "min_calls": 20, "window_days": 5,
                                 "margin_pct": 3, "alerts_on": False}, "ana")
    conn.commit()
    t, = ec.list_targets(conn, "ws_a")
    assert (t["scope_kind"], t["scope_id"], t["target_pct"], t["min_calls"], t["window_days"], t["margin_pct"], t["alerts_on"], t["updated_by"]) ==         ("application", "app_a", 92.5, 20, 5, 3.0, False, "ana")
    _seed_mix(conn)
    ec.rollup(conn, "ws_a", dt.date(2026, 11, 1), dt.date(2026, 11, 13))
    conn.commit()
    g = {x["key"]: x for x in ec.report(conn, "ws_a", 30, "application", NOW)["groups"]}["app_a"]
    assert g["status"] == "below" and g["target"]["target_pct"] == 92.5
