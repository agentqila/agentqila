"""Tool decision API (fake DB), the Advisor wiring, and the store's SQL (throwaway Postgres)."""
import os
import time
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

import pytest

from context_compiler import tool_decisions_api as tda
from context_compiler import tool_decisions_store as store
from context_compiler.llm_usage import cost_of

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
REQ = "11111111-2222-4333-8444-555555555555"


class FakePool:
    def connection(self, timeout=None):
        return nullcontext(object())


class FakeDB:
    read_only = False
    _pool = FakePool()

    def reap_stale_spans(self, *a, **k):
        return 0

    def alert_job_connection(self):  # create_app registers the scheduled alert evaluator with this; the fake never runs it
        raise RuntimeError("not used by these tests")

    def advisor_scan(self, *a, **k):
        return {"runs": [], "partial": False, "since": "2026-10-06T00:00:00+00:00"}

    def advisor_actions(self):
        return {}


def _client(monkeypatch, db, auth=True):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    if auth:
        c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_summary_validates_and_passes_filters(monkeypatch):
    calls = []

    def fake(conn, since, client=None, run_id=None):
        calls.append((since, client, run_id))
        return {"total": 3}

    monkeypatch.setattr(store, "summary", fake)
    c = _client(monkeypatch, FakeDB())
    assert c.get("/api/tool-decisions/summary").json() == {"total": 3}
    since, client, run = calls[0]
    assert client is None and run is None
    assert timedelta(days=7) - timedelta(minutes=1) < datetime.now(timezone.utc) - since < timedelta(days=7, minutes=1)
    c.get(f"/api/tool-decisions/summary?client=claude_code&run_id={RUN.upper()}&since=2026-10-10T00:00:00Z")
    assert calls[1][1:] == ("claude_code", RUN)
    for q in ("client=alice", "run_id=x", "since=yesterday"):
        assert c.get("/api/tool-decisions/summary?" + q).status_code == 400
    c.get("/api/tool-decisions/summary?since=1970-01-01T00:00:00Z")
    assert datetime.now(timezone.utc) - calls[-1][0] <= timedelta(days=30, minutes=1)  # clamped


def test_rows_need_exactly_one_id(monkeypatch):
    monkeypatch.setattr(store, "list_rows", lambda conn, run_id=None, request_id=None, limit=500:
                        {"rows": [{"run_id": run_id, "request_id": request_id}], "truncated": False})
    c = _client(monkeypatch, FakeDB())
    assert c.get(f"/api/tool-decisions?run_id={RUN}").json()["rows"] == [{"run_id": RUN, "request_id": None}]
    assert c.get(f"/api/tool-decisions?request_id={REQ}").json()["rows"][0]["request_id"] == REQ
    assert c.get("/api/tool-decisions").status_code == 400
    assert c.get(f"/api/tool-decisions?run_id={RUN}&request_id={REQ}").status_code == 400
    assert c.get("/api/tool-decisions?run_id=nope").status_code == 400


def test_no_database_auth_and_failures(monkeypatch):
    assert _client(monkeypatch, None).get("/api/tool-decisions/summary").status_code == 503
    assert _client(monkeypatch, FakeDB(), auth=False).get("/api/tool-decisions/summary").status_code == 401

    def boom(*a, **k):
        raise RuntimeError("connection to " "postgresql://" "u:hunter2@h failed")

    monkeypatch.setattr(store, "summary", boom)
    r = _client(monkeypatch, FakeDB()).get("/api/tool-decisions/summary")
    assert r.status_code == 503 and "hunter2" not in r.text


def test_advisor_top_carries_tool_fixes(monkeypatch):
    monkeypatch.setattr(tda, "weekly_tool_report", lambda db, now=None: {
        "fixes": [{"key": "tool_allow_rule:Bash(ls:*)"}], "decisions": 20000, "partial": True, "limit": 20000})
    d = _client(monkeypatch, FakeDB()).get("/api/advisor/top").json()
    assert d["tool_fixes"] == [{"key": "tool_allow_rule:Bash(ls:*)"}]
    assert d["tool_decisions"] == {"decisions": 20000, "partial": True, "limit": 20000}


def test_tool_fixes_are_cached_beside_the_scan(monkeypatch):
    calls = []
    monkeypatch.setattr(tda, "weekly_tool_report", lambda db, now=None: calls.append(1) or {"fixes": []})
    c = _client(monkeypatch, FakeDB())
    assert c.get("/api/advisor/top").status_code == 200 and c.get("/api/advisor/top").status_code == 200
    assert calls == [1]


def test_weekly_tool_fixes_cannot_be_marked_applied(monkeypatch):
    c = _client(monkeypatch, FakeDB())
    for key in ("tool_allow_rule:Bash(ls:*)", "approval_drag:daily", "tool_repeated_rejection_week:Bash:rm"):
        assert c.post("/api/advisor/actions", json={"finding_key": key}).status_code == 400, key


def test_weekly_tool_fixes_fails_soft(monkeypatch):
    class Broken:
        @property
        def _pool(self):
            raise RuntimeError("x")

    assert tda.weekly_tool_fixes(Broken()) == [] and tda.weekly_tool_fixes(None) == []
    now = datetime(2026, 10, 13, 12, tzinfo=timezone.utc)
    rows = [{"created_at": now - timedelta(days=i % 3, minutes=i), "request_id": f"r{i}", "run_id": RUN,
             "client": "claude_code", "tool": "Bash", "command_class": "git status", "outcome": "approved",
             "interrupted": False, "gap_ms": 30_000, "proposal_usd": None} for i in range(20)]
    monkeypatch.setattr(store, "fetch_decisions", lambda conn, since=None, run_ids=None, limit=0: rows)
    (fix,) = tda.weekly_tool_fixes(FakeDB(), now=now)
    assert fix["key"] == "tool_allow_rule:Bash(git status:*)" and fix["runs"][0]["run_id"] == RUN


def test_reads_on_a_database_without_the_table_are_empty():  # Review Focus 4
    psycopg = pytest.importorskip("psycopg")

    class Conn:
        rolled = 0

        def execute(self, *a, **k):
            raise psycopg.errors.UndefinedTable("relation cc_tool_decisions does not exist")

        def rollback(self):
            Conn.rolled += 1

    since = datetime.now(timezone.utc) - timedelta(days=7)
    assert store.fetch_decisions(Conn(), run_ids=[RUN]) == []
    s = store.summary(Conn(), since)
    assert s["total"] == 0 and s["by_outcome"] == {} and s["rejection_rate"] is None
    assert store.list_rows(Conn(), run_id=RUN) == {"rows": [], "truncated": False}
    assert Conn.rolled >= 3


@requires_postgres
def test_store_round_trip_against_postgres():
    psycopg = pytest.importorskip("psycopg")
    from context_compiler.metrics.postgres import PostgresSink
    run, prev, req1, req2 = (str(uuid.uuid4()) for _ in range(4))
    base = {"conversation_id": "c", "agent_id": "claude-code", "client": "claude_code", "client_version": "2.1.291",
            "tool": "Bash", "interrupted": False, "run_id": run}
    sink = PostgresSink(POSTGRES_DSN)
    try:
        sink.emit_llm_usage({"model": "claude-opus-5-5", "input_tokens": 1000, "cache_read_tokens": 0,
                             "cache_write_tokens": 0, "output_tokens": 500, "request_id": prev, "run_id": run})
        now = time.time()
        sink.emit_tool_decisions([
            {**base, "created_at": now, "request_id": req1, "tool_use_id": "t1", "command_class": "git status",
             "outcome": "approved", "gap_ms": 1000, "prev_request_id": prev},
            {**base, "created_at": now, "request_id": req1, "tool_use_id": "t2", "command_class": "git diff",
             "outcome": "approved", "gap_ms": 1000, "prev_request_id": prev},
            {**base, "created_at": now, "request_id": req2, "tool_use_id": "t3", "command_class": "rm",
             "outcome": "rejected_user", "interrupted": True, "gap_ms": 5000, "prev_request_id": prev}])
    finally:
        sink.close()
    with psycopg.connect(POSTGRES_DSN) as conn:
        rows = store.fetch_decisions(conn, run_ids=[run])
        s = store.summary(conn, datetime.now(timezone.utc) - timedelta(hours=1), None, run)
        by_run = store.list_rows(conn, run_id=run)
        by_req = store.list_rows(conn, request_id=req2)
    assert len(rows) == 3
    rej = next(r for r in rows if r["outcome"] == "rejected_user")
    assert rej["proposal_usd"] == pytest.approx(cost_of("claude-opus-5-5", 1000, 500)["cost"])
    assert all(r["proposal_usd"] is None for r in rows if r["outcome"] == "approved")
    assert s["total"] == 3 and s["by_outcome"] == {"approved": 2, "rejected_user": 1}
    assert s["rejection_rate"] == round(1 / 3, 4) and s["failed"] == 0
    assert s["gap_ms"]["requests"] == 1 and s["gap_ms"]["p50"] == 1000.0
    assert len(by_run["rows"]) == 3 and len(by_req["rows"]) == 1 and by_req["rows"][0]["command_class"] == "rm"


def test_rows_route_needs_auth_and_an_empty_summary_says_why(monkeypatch):
    assert _client(monkeypatch, FakeDB(), auth=False).get(f"/api/tool-decisions?run_id={RUN}").status_code == 401
    monkeypatch.setattr(store, "summary", lambda conn, since, client=None, run_id=None: {"total": 0})
    d = _client(monkeypatch, FakeDB()).get("/api/tool-decisions/summary").json()
    assert d["total"] == 0 and "CC_PROXY_TOOL_DECISIONS=0" in d["note"]


def test_weekly_report_says_how_many_decisions_and_when_the_cap_was_hit(monkeypatch):
    now = datetime(2026, 10, 13, 12, tzinfo=timezone.utc)
    got, size = [], [3]

    def fetch(conn, since=None, run_ids=None, limit=0):
        got.append(limit)
        return [{"created_at": now, "request_id": "r", "run_id": RUN, "client": "claude_code", "tool": "Read",
                 "command_class": "", "outcome": "approved", "interrupted": False, "gap_ms": None,
                 "proposal_usd": None}] * size[0]

    monkeypatch.setattr(store, "fetch_decisions", fetch)
    r = tda.weekly_tool_report(FakeDB(), now=now)
    assert r["decisions"] == 3 and r["partial"] is False and got == [store.DECISION_ROWS]
    size[0] = store.DECISION_ROWS
    assert tda.weekly_tool_report(FakeDB(), now=now)["partial"] is True
    assert tda.weekly_tool_report(None)["decisions"] is None


def test_a_refusal_pattern_is_one_row_on_the_overview(monkeypatch):  # Task 10 review I1
    from context_compiler.advisor_tool_decisions import run_findings
    now = datetime.now(timezone.utc)
    rows = [{"created_at": now - timedelta(minutes=i), "request_id": f"r{i}", "run_id": RUN, "client": "claude_code",
             "tool": "Bash", "command_class": "rm", "outcome": "rejected_user", "interrupted": False, "gap_ms": 1000,
             "proposal_usd": 0.5} for i in range(4)]
    assert run_findings(RUN, rows)  # the per-run finding exists in the scan

    class ScanDB(FakeDB):
        def advisor_scan(self, *a, **k):
            return {"runs": [{"run_id": RUN, "title": "t", "started_at": now.isoformat(),
                              "findings": run_findings(RUN, rows)}], "partial": False, "since": now.isoformat()}

    monkeypatch.setattr(store, "fetch_decisions", lambda conn, since=None, run_ids=None, limit=0: rows)
    d = _client(monkeypatch, ScanDB()).get("/api/advisor/top").json()
    shown = [g["key"] for g in d["fixes"] + d["tool_fixes"] if g["key"].startswith("tool_repeated_rejection")]
    assert shown == ["tool_repeated_rejection_week:Bash:rm"]
