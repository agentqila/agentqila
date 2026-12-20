"""Control Tower additions: the Rust roll-up marks 'nothing set up' signals configured=false, the platform status carries
upstream/telemetry/checkpoint parts (whitelisted), monitoring.insights over a fake connection, and the Runs list's
`outcome` filter is in the SQL. No database, no real proxy."""
from __future__ import annotations

import pytest

from context_compiler import monitoring
from context_compiler.dashboard import platform_status as ps
from context_compiler.dashboard import server

NOW = 1_800_000_000.0


def test_rollup_marks_unconfigured_signals():
    pytest.importorskip("context_compiler._core")
    facts = {"budget": {"spent_micros": 5, "limit_micros": None}, "runs": {"total": 16, "failed": 5},
             "applications": [], "agents": {"expected": 0, "connected": 0}, "evaluation": {"runs": 0, "failed": 0},
             "privacy": {"pending_reident": 0, "mode_changes": 1}}
    v = monitoring.verdict("org", "org", "org_default", facts, int(NOW), NOW)
    s = v["signals"]
    for k in ("budget", "applications", "agents", "evaluation"):
        assert s[k]["configured"] is False and s[k]["status"] == "green", k
    assert s["runs"]["configured"] is True and s["runs"]["status"] == "red"
    assert s["privacy"]["configured"] is True
    assert v["status"] == "red" and v["reason"] == "failure_rate_high"


def test_platform_extras_are_whitelisted_and_absent_when_unavailable():
    raw = {"core_build": {"status": "match"}, "guard_enabled": True, "rules": {"count": 2},
           "upstreams": {"ok": False, "issues": ["secret host"], "upstreams": [
               {"id": "anthropic", "host": "api.anthropic.com", "enabled": True, "key_configured": True, "circuit": "open",
                "last_error_class": "x"}]},
           "otel": {"enabled": True, "available": False, "reason": "no endpoint at C:/secret"},
           "readiness": {"breaker": "closed", "dropped": 3, "destination": "https://internal"},
           "checkpoint": {"enabled": True, "dirty": 2, "flush_errors": 1, "load_errors": 0, "key_fp": "abc", "store": "file"},
           "notices": [{"text": "free text"}]}
    d = ps.reduce(raw, NOW)
    assert d["upstreams"] == {"ok": False, "rows": [{"id": "anthropic", "enabled": True, "key_configured": True, "circuit": "open"}]}
    assert d["telemetry"] == {"export_enabled": True, "export_available": False, "breaker": "closed", "dropped": 3}
    assert d["checkpoint"] == {"enabled": True, "dirty": 2, "flush_errors": 1, "load_errors": 0}
    assert d["notices"] == 1
    text = str(d)
    for leak in ("secret", "internal", "api.anthropic.com", "abc", "free text"):
        assert leak not in text
    u = ps.reduce(None, NOW)
    assert u["upstreams"] is None and u["telemetry"] is None and u["checkpoint"] is None and u["notices"] is None


class _Cur:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0]


class FakeConn:
    def __init__(self):
        self.sql = []

    def execute(self, sql, params=()):
        self.sql.append((sql, params))
        s = " ".join(sql.split())
        if "GROUP BY 1, 2" in s:
            return _Cur([("codex", "gpt-6.1-sol", 2, 10), ("claude_code", "claude-sonnet-5-5", 3, 8)])
        if "t.started_at < %s" in s:
            return _Cur([(10, 1, 40)])
        if "ORDER BY r.blocked DESC" in s:
            return _Cur([("b9d17b67-eb98-577e-9a9e-7a41783454d5", "codex", 290)])
        if "COUNT(*) FILTER (WHERE r.blocked > 0)" in s:
            return _Cur([(397, 3)])
        if "FROM (SELECT s.request_id" in s:  # the widget catalogue's per-request facts: tokens, then dollars saved
            return _Cur([("", 3_156_630 if "x.tok" in s else 1.0206276949)])
        if s.startswith("SELECT COALESCE(SUM(r.input_tokens"):
            return _Cur([(646_654_110, 25)])
        raise AssertionError(s)


def test_insights_shape_and_scope():
    c = FakeConn()
    out = monitoring.insights(c, ["ws_default"], "7d", NOW)
    assert out["failed"][0] == {"client": "codex", "model": "gpt-6.1-sol", "runs": 2, "errors": 10}
    assert out["denied"] == [{"run_id": "b9d17b67-eb98-577e-9a9e-7a41783454d5", "client": "codex", "denied": 290}]
    assert out["denied_total"] == 397 and out["denied_runs"] == 3
    assert out["savings"] == {"tokens_saved": 3_156_630, "usd_saved": 1.0206, "input_tokens": 646_654_110, "runs": 25}
    assert out["previous"] == {"runs": 10, "failed": 1, "denied": 40}
    # every run query is bounded by the scope's workspaces; the compression facts go through the org run set of them
    assert all("rw.workspace_id = ANY" in s for s, _ in c.sql if "cc_trace_steps" not in s)
    assert all(p.get("scope_workspaces") == ["ws_default"] for s, p in c.sql if "cc_trace_steps" in s)
    empty = monitoring.insights(FakeConn(), [], "7d", NOW)
    assert empty["failed"] == [] and empty["savings"]["usd_saved"] == 0.0


def test_runs_list_sql_has_the_outcome_filter():
    sql = server.RUN_LIST_SQL
    assert "%(outcome)s" in sql and "r.errors > 0" in sql and "r.blocked > 0" in sql
    assert sql.format(order="r.started_at DESC").count("%(outcome)s") >= 2
