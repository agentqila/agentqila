"""View levels S5 (docs/superpowers/specs/2026-11-23-view-granularity-audit.md): the ORG-class pages whose rows carry a
workspace (through their run) answer at the department and org levels: Safety totals, Tool decisions, Attachments, Quality
alerts and monitor, Audit rows, the scope summary, stuck-run alerts and the runs ops queue. Same world as
test_view_levels (Finance: ws_f1 3 runs, ws_f2 2 runs; Ops: ws_o1 4 runs; `admin` org admin, `depadm` department admin of
Finance, `opsadm` of Ops, `member` of ws_f1). Per measure: a department admin cannot read another department's rows (403
`level_not_allowed`), an org admin sees everything and the roll-up adds up, no header is today's answer, a workspace member
cannot pick department or org."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

import psycopg
import pytest

from _scratch_pg import requires_postgres
from test_view_levels import _get, _lvl, levels_world  # noqa: F401 - the fixture and helpers of the S1 to S4 tests

FIN, OPS = "fin", "ops"


def _seed(w):
    """One row of every kind per run: telemetry (1 PII), a guardrail event, a tool decision, an attachment inclusion; per
    workspace: an eval quality alert, a stuck alert, an audit row; plus agent-level (CBE) alert and an open span."""
    now = datetime.now(timezone.utc)
    with psycopg.connect(w.dsn, autocommit=True) as conn:
        for key, ids in w.runs.items():
            for rid in ids:
                conn.execute("INSERT INTO cc_telemetry (packet_id, agent_id, input_tokens, output_tokens, compression_ratio, quality_score,"
                             " latency_ms, pii_count, run_id) VALUES (%s, 'a', 1, 1, 1, 1, 1, 1, %s)", (str(uuid.uuid4()), rid))
                conn.execute("INSERT INTO cc_guardrail_events (agent_id, rule_name, action_taken, source_type, run_id)"
                             " VALUES ('a', 'r', 'warn', 'llm_call', %s)", (rid,))
                conn.execute("INSERT INTO cc_tool_decisions (request_id, run_id, tool, outcome) VALUES (%s, %s, 'Bash', 'approved')",
                             (str(uuid.uuid4()), rid))
                conn.execute("INSERT INTO cc_attachment_events (request_id, run_id, event, block) VALUES (%s, %s, 'inclusion', 'image')",
                             (str(uuid.uuid4()), rid))
            ws = w.ws[key]
            conn.execute("INSERT INTO cc_quality_alerts (agent_id, recent_avg, baseline_avg, delta_pct, recent_count, baseline_count,"
                         " window_minutes, baseline_hours, source, workspace_id) VALUES (%s, .5, .9, -40, 10, 10, 60, 24, 'eval', %s)",
                         (f"agent-{key}", ws))
            conn.execute("INSERT INTO cc_stuck_alerts (dedup_key, workspace_id, detector, root_run_id, quiet_since, threshold_min)"
                         " VALUES (%s, %s, 'tool', %s, %s, 5)", (f"k-{key}", ws, ids[0], now))
            conn.execute("INSERT INTO cc_audit_log (action, resource_id, actor, username, org_id) VALUES ('ws_setting', %s, 'x', 'x', 'org_default')",
                         (ws,))
            conn.execute("INSERT INTO cc_spans (span_id, agent_id, start_time, run_id, kind, name) VALUES (%s, 'a', %s, %s, 'tool', 'Bash')",
                         (str(uuid.uuid4()), now, ids[0]))
        conn.execute("INSERT INTO cc_quality_alerts (agent_id, recent_avg, baseline_avg, delta_pct, recent_count, baseline_count,"
                     " window_minutes, baseline_hours, source) VALUES ('agent-wide', .5, .9, -40, 10, 10, 60, 24, 'cbe')")


@pytest.fixture
def s5(levels_world):
    _seed(levels_world)
    return levels_world


def _fin(w):
    return _lvl("department", w.dept["fin"])


def _ops(w):
    return _lvl("department", w.dept["ops"])


# -- Safety totals ---------------------------------------------------------------------------------------------------

@requires_postgres
def test_safety_totals_roll_up_and_a_department_cannot_read_another(s5):
    w = s5
    org = _get(w, "admin", "/api/safety", **_lvl("org")).json()
    fin = _get(w, "admin", "/api/safety", **_fin(w)).json()
    ops = _get(w, "admin", "/api/safety", **_ops(w)).json()
    assert (org["total_pii"], fin["total_pii"], ops["total_pii"]) == (9, 5, 4)
    assert org["total_pii"] == fin["total_pii"] + ops["total_pii"]
    assert len(fin["guardrail_events"]) == 5 and fin["level"] == "department" and set(fin["workspaces"]) == {w.ws["f1"], w.ws["f2"]}
    # the department admin reads their own department, never another
    assert _get(w, "depadm", "/api/safety", **_fin(w)).json()["total_pii"] == 5
    r = _get(w, "depadm", "/api/safety", **_ops(w))
    assert r.status_code == 403 and r.json()["error"] == "level_not_allowed"
    assert _get(w, "depadm", "/api/safety", **_lvl("org")).json()["error"] == "level_not_allowed"
    # one workspace of a department, picked by an org admin (not a member of it)
    assert _get(w, "admin", "/api/safety", **_lvl("workspace", ws=w.ws["f2"])).json()["total_pii"] == 2


@requires_postgres
def test_safety_without_a_header_is_todays_org_only_answer(s5):
    w = s5
    assert _get(w, "member", "/api/safety").json()["error"] == "org_wide_view"  # a workspace member: still org only
    assert _get(w, "depadm", "/api/safety").status_code == 403
    plain = _get(w, "admin", "/api/safety")
    assert plain.status_code == 200 and "level" not in plain.json() and plain.json()["total_pii"] == 9
    for hdr in (_lvl("org"), _fin(w), _lvl("user")):  # a workspace member cannot pick a wider level (or a personal one)
        r = _get(w, "member", "/api/safety", **hdr)
        assert r.status_code == 403 and r.json()["error"] == "level_not_allowed", hdr


# -- Tool decisions and attachments ----------------------------------------------------------------------------------

@requires_postgres
def test_tool_decisions_and_attachments_follow_the_level(s5):
    w = s5
    for path, key in (("/api/tool-decisions/summary", "total"), ("/api/attachments/summary", "inclusions")):
        got = [_get(w, "admin", path, **h).json()[key] for h in (_lvl("org"), _fin(w), _ops(w))]
        assert got == [9, 5, 4], (path, got)
        assert _get(w, "depadm", path, **_fin(w)).json()[key] == 5
        r = _get(w, "depadm", path, **_ops(w))
        assert r.status_code == 403 and r.json()["error"] == "level_not_allowed"
        assert _get(w, "member", path, **_fin(w)).json()["error"] == "level_not_allowed"
        assert _get(w, "admin", path, **_lvl("workspace", ws=w.ws["o1"])).json()[key] == 4
    assert _get(w, "admin", "/api/tool-decisions/summary", **_fin(w)).json()["level"] == "department"
    assert _get(w, "admin", "/api/tool-decisions/summary").json()["total"] == 9  # no header: unchanged, install-wide


# -- Quality alerts and monitor --------------------------------------------------------------------------------------

@requires_postgres
def test_quality_alerts_are_the_levels_workspaces_only_and_cbe_alerts_are_org_level(s5):
    w = s5
    org = {a["agent_id"] for a in _get(w, "admin", "/api/quality-alerts", **_lvl("org")).json()}
    assert org == {"agent-f1", "agent-f2", "agent-o1", "agent-wide"}
    fin = {a["agent_id"] for a in _get(w, "admin", "/api/quality-alerts", **_fin(w)).json()}
    assert fin == {"agent-f1", "agent-f2"}  # the agent-level alert has no workspace: organization level only
    assert {a["agent_id"] for a in _get(w, "depadm", "/api/quality-alerts", **_fin(w)).json()} == {"agent-f1", "agent-f2"}
    assert _get(w, "depadm", "/api/quality-alerts", **_ops(w)).json()["error"] == "level_not_allowed"
    assert {a["agent_id"] for a in _get(w, "admin", "/api/quality-alerts", **_lvl("workspace", ws=w.ws["o1"])).json()} == {"agent-o1"}


@requires_postgres
def test_quality_monitor_reads_the_levels_runs(s5):
    w = s5
    with psycopg.connect(w.dsn, autocommit=True) as conn:
        for key, ids in w.runs.items():
            conn.execute("INSERT INTO cc_quality_signals (window_start, scope, workspace_id, run_id, arm, requests, calls)"
                         " VALUES (NOW(), 'run', %s, %s, 'MAIN', 10, 10)", (w.ws[key], ids[0]))
    def main_requests(who, hdr):
        r = _get(w, who, "/api/quality-monitor", **hdr)
        assert r.status_code == 200, r.text
        return r.json()["features"][0]["arms"]["MAIN"]["requests"]
    assert main_requests("admin", _lvl("org")) == 30
    assert main_requests("admin", _fin(w)) == 20
    assert main_requests("depadm", _fin(w)) == 20
    assert _get(w, "depadm", "/api/quality-monitor", **_ops(w)).json()["error"] == "level_not_allowed"
    assert main_requests("member", {"X-CC-Workspace": w.ws["f1"]}) == 10  # a member: today's one-workspace read


# -- Audit -----------------------------------------------------------------------------------------------------------

@requires_postgres
def test_audit_rows_follow_the_level(s5):
    w = s5
    def rows(hdr):
        r = _get(w, "admin", "/api/audit?limit=200", **hdr)
        assert r.status_code == 200, r.text
        return {x["resource_id"] for x in r.json() if x["action"] == "ws_setting"}
    assert rows({}) >= {w.ws["f1"], w.ws["o1"]}  # no header: today's, the whole organization
    assert rows(_lvl("org")) >= {w.ws["f1"], w.ws["f2"], w.ws["o1"]}
    assert rows(_fin(w)) == {w.ws["f1"], w.ws["f2"]}
    assert rows(_ops(w)) == {w.ws["o1"]}
    assert rows(_lvl("workspace", ws=w.ws["f2"])) == {w.ws["f2"]}
    # a department admin without the audit read permission still gets nothing from another department's level
    r = _get(w, "depadm", "/api/audit?limit=50", **_ops(w))
    assert r.status_code == 403


# -- Incidents (the detector runs per workspace; its incidents carry the workspace) -------------------------------------------

@requires_postgres
def test_incident_rows_follow_the_level(s5):
    import psycopg
    from context_compiler import incident_store as st
    w = s5
    now = int(__import__("time").time())

    def an(series, start):
        return {"series": series, "scope": "all", "window_start": start, "window_end": start + 3600, "observed": 0.4,
                "baseline": 0.05, "mad": 0.01, "robust_z": 9.0, "index": 1}
    with psycopg.connect(w.dsn) as c:
        for i, key in enumerate(("f1", "f2", "o1")):
            st.record_anomalies(c, [an("tool_error_rate", now - (5 + i) * 3600)], now, ws=w.ws[key])

    def ws_of(hdr):
        r = _get(w, "admin", "/api/incidents", **hdr)
        assert r.status_code == 200, r.text
        return {x["workspace_id"] for x in r.json()["incidents"]}
    assert ws_of(_lvl("org")) >= {w.ws["f1"], w.ws["f2"], w.ws["o1"]}
    assert ws_of(_fin(w)) == {w.ws["f1"], w.ws["f2"]}
    assert ws_of(_ops(w)) == {w.ws["o1"]}
    assert ws_of(_lvl("workspace", ws=w.ws["f2"])) == {w.ws["f2"]}
    assert _get(w, "admin", "/api/incidents/summary", **_ops(w)).json()["unresolved"] == 1
    assert _get(w, "depadm", "/api/incidents", **_ops(w)).status_code == 403  # another department's level


# -- Scope summary, stuck alerts, runs ops ----------------------------------------------------------------------------

@requires_postgres
def test_scope_summary_is_limited_to_the_levels_runs(s5):
    w = s5
    mine, theirs = w.runs["f1"][0], w.runs["o1"][0]
    ok = _get(w, "depadm", f"/api/scope/summary?run={mine}", **_fin(w))
    assert ok.status_code == 200 and ok.json()["level"] == "department"
    # a run of another department is not in the set: the answer for an unknown run
    assert _get(w, "depadm", f"/api/scope/summary?run={theirs}", **_fin(w)).status_code == 404
    assert _get(w, "admin", f"/api/scope/summary?run={theirs}", **_lvl("org")).status_code == 200
    r = _get(w, "depadm", f"/api/scope/summary?run={theirs}", **_ops(w))
    assert r.status_code == 403 and r.json()["error"] == "level_not_allowed"
    assert _get(w, "member", f"/api/scope/summary?run={mine}", **_lvl("org")).json()["error"] == "level_not_allowed"


@requires_postgres
def test_stuck_alerts_and_the_runs_ops_queue_follow_the_level(s5):
    w = s5
    def stuck(who, hdr):
        r = _get(w, who, "/api/alerts/stuck", **hdr)
        assert r.status_code == 200, r.text
        return {a["workspace_id"] for a in r.json()["alerts"]}
    assert stuck("admin", _lvl("org")) == {w.ws["f1"], w.ws["f2"], w.ws["o1"]}
    assert stuck("admin", _fin(w)) == {w.ws["f1"], w.ws["f2"]}
    assert stuck("depadm", _fin(w)) == {w.ws["f1"], w.ws["f2"]}
    assert _get(w, "depadm", "/api/alerts/stuck", **_ops(w)).json()["error"] == "level_not_allowed"
    assert stuck("member", {"X-CC-Workspace": w.ws["f1"]}) == {w.ws["f1"]}  # no header: today's one-workspace read
    assert _get(w, "member", "/api/alerts/stuck", **_lvl("department", w.dept["fin"])).json()["error"] == "level_not_allowed"

    def ops_runs(who, hdr):
        r = _get(w, who, "/api/runs/ops?view=all", **hdr)
        assert r.status_code == 200, r.text
        return {x["run_id"] for x in r.json()["rows"]}
    fin_ids, ops_ids = set(w.runs["f1"] + w.runs["f2"]), set(w.runs["o1"])
    assert ops_runs("depadm", _fin(w)) <= fin_ids
    assert ops_runs("admin", _ops(w)) <= ops_ids
    assert {w.runs["f1"][0], w.runs["o1"][0]} <= ops_runs("admin", _lvl("org"))  # an open span in each department
    assert _get(w, "depadm", "/api/runs/ops?view=all", **_ops(w)).json()["error"] == "level_not_allowed"


@requires_postgres
def test_the_matrix_says_audit_is_served_and_pages_without_a_workspace_stay_org_only(s5):
    w = s5
    assert _get(w, "admin", "/api/me/view-scopes?page=audit").json()["served"] is True
    assert _get(w, "admin", "/api/me/view-scopes?page=incidents").json()["served"] is True  # the detector runs per workspace now
    for page in ("debug",):
        assert _get(w, "admin", f"/api/me/view-scopes?page={page}").json()["levels"] == ["org"]
        assert _get(w, "depadm", f"/api/me/view-scopes?page={page}").json()["levels"] == []
