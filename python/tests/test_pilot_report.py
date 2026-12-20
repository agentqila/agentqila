"""Pilot value report (Slice 10): the Python side moves grouped rows to Rust and prints what Rust renders.

Rust's own numbers are pinned in crates/cc-catalog/src/report.rs; here: the JSON shape through the real binding, the markdown
headline numbers, the CLI exit codes, the route (workspace scope, 422 on a bad window, no content), and the missing-table path
(`unavailable`, never zero). No database: a fake connection answers by the table each statement names."""
from __future__ import annotations

import io
import json

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from context_compiler import pilot_report as pr

NOW_MS = 1_800_000_000_000


class _Cur:
    def __init__(self, rows): self._rows = rows
    def fetchall(self): return self._rows


class _Conn:
    """Answers each statement by the table it reads; `absent` names tables that do not exist."""

    def __init__(self, absent=()):
        self.absent, self.sql = set(absent), []

    def execute(self, sql, params=None):
        if sql.startswith("SET LOCAL"):
            return _Cur([])
        self.sql.append((sql, params))
        for table, rows in (("cc_application_use_minutes", [("mcp__db__query", "would_deny", 5), ("Bash", "allow", 2)]),
                            ("cc_tool_decisions", [("Bash", "approved", 40), ("mcp__github__list_prs", "approved", 3)]),
                            ("cc_telemetry", [(4, 9)]), ("cc_runs", [(1200, 0.0361), (800, 0.0244)])):
            if table in sql:
                if table in self.absent:
                    raise psycopg.errors.UndefinedTable(table)
                return _Cur(rows)
        raise AssertionError(sql)

    def rollback(self): ...
    def __enter__(self): return self
    def __exit__(self, *a): return False


def test_build_json_shape_and_numbers():
    rep = pr.build(_Conn(), "7d", now_ms=NOW_MS)
    assert set(rep) == {"tokens_saved", "cost_saved", "top_tools", "mcp_servers", "would_deny", "secrets_pii_caught", "period",
                        "runs_counted", "enforce_pointer", "enforce_path", "since_choices"}
    assert rep["tokens_saved"] == {"available": True, "value": 2000}
    assert rep["cost_saved"]["estimate"] is True and rep["cost_saved"]["value"] == 0.06 and "price table" in rep["cost_saved"]["basis"]
    assert rep["would_deny"]["value"] == 5
    assert rep["secrets_pii_caught"]["total"] == 13
    assert [s["server"] for s in rep["mcp_servers"]["value"]] == ["db", "github"]
    assert rep["period"]["label"] == "last 7 days"


def test_markdown_carries_the_four_headline_numbers():
    md = pr.render(pr.build(_Conn(), "7d", now_ms=NOW_MS), "md")
    for needle in ("**Tokens saved:** 2,000", "**Cost saved (estimate):** $0.06", "**Would be denied under enforce:** 5",
                   "**Secrets and personal data caught:** 13", "the Setup page (/account/setup)"):
        assert needle in md, md


def test_a_missing_table_is_unavailable_not_zero():
    rep = pr.build(_Conn(absent=("cc_application_use_minutes", "cc_telemetry")), "24h", now_ms=NOW_MS)
    assert rep["would_deny"]["available"] is False and "value" not in rep["would_deny"] and rep["would_deny"]["reason"]
    assert rep["secrets_pii_caught"]["available"] is False and "total" not in rep["secrets_pii_caught"]
    assert rep["tokens_saved"]["available"] is True
    assert "unavailable (" in pr.render(rep, "md")


def test_no_content_columns_are_read():
    c = _Conn()
    pr.build(c, "7d", now_ms=NOW_MS)
    text = " ".join(s for s, _ in c.sql).lower()
    for banned in ("content", "prompt", "response", "matched", "body", "message", "detail"):
        assert banned not in text, banned


def test_shared_mode_reads_only_the_callers_run_set():
    c = _Conn()
    pr.build(c, "7d", {"workspace": "ws_a", "namespaces": ["ns_1"]}, now_ms=NOW_MS)
    by = {t: (s, p) for s, p in c.sql for t in ("cc_runs r", "cc_tool_decisions", "cc_application_use_minutes", "cc_telemetry") if t in s}
    for table in ("cc_runs r", "cc_tool_decisions", "cc_telemetry"):
        assert "scope_workspace" in by[table][0] or "scope_namespaces" in by[table][0], table
    assert "u.workspace_id = ANY(%(scope_workspaces)s" in by["cc_application_use_minutes"][0]
    assert by["cc_runs r"][1]["scope_workspaces"] == ["ws_a"]
    local = _Conn()
    pr.build(local, "7d", None, now_ms=NOW_MS)
    assert not any("scope_" in s for s, _ in local.sql), "local mode adds no scope"


def test_bad_since_is_refused():
    for bad in ("0d", "91d", "7w", ""):
        with pytest.raises(ValueError):
            pr.build(_Conn(), bad, now_ms=NOW_MS)


def test_cli_formats_and_exit_codes(monkeypatch, capsys):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    assert pr.report_cli("pilot", "7d", "md", None) == 2  # no database: say so, never guess
    assert "no database" in capsys.readouterr().err
    monkeypatch.setattr(psycopg, "connect", lambda dsn: _Conn())
    for fmt, needle in (("md", "# Pilot value report"), ("html", "<h1>Pilot value report</h1>"), ("json", '"tokens_saved"')):
        out = io.StringIO()
        assert pr.report_cli("pilot", "7d", fmt, "postgresql://x", out) == 0
        assert needle in out.getvalue(), fmt
    json.loads(out.getvalue())
    assert pr.report_cli("pilot", "99d", "md", "postgresql://x", io.StringIO()) == 2
    assert "secret" not in capsys.readouterr().err.lower()


def test_cli_is_wired_into_aq(monkeypatch, capsys):
    from context_compiler import cli
    monkeypatch.setattr(psycopg, "connect", lambda dsn: _Conn())
    assert cli.main(["report", "pilot", "--since", "3d", "--format", "json", "--dsn", "postgresql://x"]) == 0
    assert json.loads(capsys.readouterr().out)["period"]["label"] == "last 3 days"


def _app(rf=lambda: None, db=True):
    class _Pool:
        def connection(self): return _Conn()

    class _Db:
        _pool = _Pool()

    app = FastAPI()
    pr.register_routes(app, lambda: _Db() if db else None, rf)
    return TestClient(app)


def test_route_answers_the_same_report_and_validates_since():
    c = _app()
    r = c.get("/api/reports/pilot?since=7d")
    assert r.status_code == 200 and r.json()["tokens_saved"]["value"] == 2000
    assert c.get("/api/reports/pilot?since=nope").status_code == 422
    assert _app(db=False).get("/api/reports/pilot").status_code == 503


def test_the_dashboard_fixture_is_what_the_route_answers():
    """dashboard/src/pages/pilotReport.fixture.json feeds the page's render test; it must stay the route's real answer."""
    from pathlib import Path
    fx = json.loads((Path(__file__).resolve().parents[2] / "dashboard" / "src" / "pages" / "pilotReport.fixture.json").read_text("utf-8"))
    assert fx == pr.build(_Conn(), "7d", now_ms=NOW_MS)
