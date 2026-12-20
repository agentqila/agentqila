"""Run Advisor endpoints (fake DB) and its SQL (throwaway Postgres via CC_TEST_POSTGRES_DSN)."""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
CHILD = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
SID = "5b0c6f3e-8a51-4c1e-9d4e-0f6f0d1b2c3a"


def _finding(key="cache_loss:cache expired", usd=0.39):
    rule, disc = key.split(":", 1)
    return {"key": key, "rule": rule, "discriminator": disc, "title": "Cache expired during idle pauses",
            "severity": "low", "occurrences": 1, "usd_saved_est": usd, "usd_per_occurrence": usd,
            "time_lost_s": None, "if_estimate": False, "assumption": "", "fix": "Resume sooner.", "snippet": None,
            "evidence": [], "evidence_total": 0, "gaps": {}}


def _result(run_id=RUN, session=None):
    return {"run_id": run_id, "findings": [_finding()], "gaps": [], "partial": False,
            "totals": {"findings": 1, "usd_saved_est": 0.39, "time_lost_s": 0.0}, "blended_input_usd_per_mtok": 2.0,
            "session": session or {"session_id": "", "is_subagent": False, "tool_runs": {}}}


class FakeDB:
    read_only = False

    def __init__(self, result=None):
        self.result = result or _result()

    def reap_stale_spans(self, *a, **k):
        return 0

    def alert_job_connection(self):  # create_app registers the alert job with it (never started in local mode)
        raise RuntimeError("no database")

    def query_run_advisor(self, run_id):
        return None if run_id != RUN else self.result


def _client(monkeypatch, db, auth=True):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    if auth:
        c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_advisor_endpoint_ids_auth_and_errors(monkeypatch):
    c = _client(monkeypatch, FakeDB())
    d = c.get(f"/api/runs/{RUN}/advisor").json()
    assert d["run_id"] == RUN and d["findings"][0]["key"] == "cache_loss:cache expired" and "session" not in d
    assert c.get(f"/api/runs/{RUN.upper()}/advisor").json()["run_id"] == RUN
    assert c.get(f"/api/runs/{CHILD}/advisor").status_code == 404
    for bad in ("x", RUN.replace("-", ""), RUN + "0", "{" + RUN + "}"):
        assert c.get(f"/api/runs/{bad}/advisor").status_code == 400
    assert _client(monkeypatch, FakeDB(), auth=False).get(f"/api/runs/{RUN}/advisor").status_code == 401
    assert _client(monkeypatch, None).get(f"/api/runs/{RUN}/advisor").status_code == 503


def test_advisor_query_failure_is_503_without_leaking(monkeypatch):
    db = FakeDB()

    def boom(*a, **k):
        raise RuntimeError("connection to " "postgresql://" "u:hunter2@h failed")
    db.query_run_advisor = boom
    r = _client(monkeypatch, db).get(f"/api/runs/{RUN}/advisor")
    assert r.status_code == 503 and r.json() == {"error": "run query failed"} and "hunter2" not in r.text


def test_payload_does_not_mutate_the_cached_result(monkeypatch):
    db = FakeDB()
    before = json.dumps(db.result, sort_keys=True)
    c = _client(monkeypatch, db)
    for _ in range(2):
        assert c.get(f"/api/runs/{RUN}/advisor").status_code == 200
    assert json.dumps(db.result, sort_keys=True) == before


# ── Postgres (throwaway DB; each test uses its own uuids) ──

@requires_postgres
def test_advisor_against_postgres():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.runs import child_run_id

    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # schema
    root = str(uuid.uuid4())
    tid = "toolu_" + uuid.uuid4().hex[:8]
    child = child_run_id(root, tid)
    t0 = datetime.now(timezone.utc) - timedelta(hours=3)
    r1, r2, r3, rc = (str(uuid.uuid4()) for _ in range(4))
    h = uuid.uuid4().hex[:16]
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("""INSERT INTO cc_runs (run_id, title, model, started_at, ended_at, requests)
                        VALUES (%s, 'main', 'claude-opus-5-5', %s, %s, 3)""", (root, t0, t0 + timedelta(minutes=75)))
        conn.execute("""INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, title, model, started_at, ended_at,
                        requests, cost_usd, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens,
                        agent_name, agent_type)
                        VALUES (%s, %s, %s, 'explore', 'claude-opus-5-5', %s, %s, 1, 0.114, 1000, 100000, 10000, 2000,
                                'Find callers', 'Explore')""",
                     (child, root, tid, t0 + timedelta(minutes=1), t0 + timedelta(minutes=3)))
        for rid, run_id, turn, s, cw, cr, cw1h in ((r1, root, 1, 0, 50_000, 0, 50_000),
                                                    (r2, root, 2, 70 * 60, 52_000, 0, 52_000),
                                                    (r3, root, 2, 70 * 60 + 20, 500, 52_000, 500),
                                                    (rc, child, 1, 90, 10_000, 100_000, 0)):
            conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, cache_read_tokens,
                            cache_write_tokens, cache_write_1h_tokens, output_tokens, request_id, run_id, turn_seq)
                            VALUES (%s, 'claude-opus-5-5', 10, %s, %s, %s, 100, %s, %s, %s)""",
                         (t0 + timedelta(seconds=s), cr, cw, cw1h, rid, run_id, turn))
        conn.execute("""INSERT INTO cc_trace_steps (request_id, run_id, turn_seq, seq, component, action, detail,
                        created_at) VALUES (%s, %s, 2, 1, 'usage_record', 'applied', %s::jsonb, %s)""",
                     (r3, root, json.dumps({"retry": True}), t0 + timedelta(seconds=70 * 60 + 20)))
        for name in ("Read", "Grep"):
            conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, turn_seq, kind, name)
                            VALUES (%s, 'h-test', %s, %s, %s, 1, 'tool', %s)""",
                         (str(uuid.uuid4()), t0 + timedelta(seconds=95), t0 + timedelta(seconds=96), child, name))
        conn.execute("INSERT INTO cc_prompt_versions (hash, kind, text, tokens) VALUES (%s, 'user', 'fix it', 2)", (h,))
        conn.execute("""INSERT INTO cc_prompt_usage (span_id, hash, kind, run_id, turn_seq)
                        VALUES (%s, %s, 'user', %s, 2)""", (str(uuid.uuid4()), h, root))
        conn.execute("""INSERT INTO cc_prompt_scores (hash, dimension, score, findings)
                        VALUES (%s, 'clarity', 40, %s::jsonb)""",
                     (h, json.dumps([{"severity": "warn", "kind": "vague", "message": "Vague", "quote": "fix it",
                                      "fix": "Name the file."}])))
        conn.commit()
    db = _DashboardDB(POSTGRES_DSN)
    try:
        d = db.query_run_advisor(root)
        assert db.query_run_advisor(root) is d  # cache hit: family unchanged
        assert db.query_run_advisor(str(uuid.uuid4())) is None
        with psycopg.connect(POSTGRES_DSN) as conn:
            conn.execute("UPDATE cc_runs SET requests = requests + 1 WHERE run_id = %s", (root,))
            conn.commit()
        assert db.query_run_advisor(root) is not d  # family changed: recomputed
    finally:
        db._pool.close()
    json.dumps(d)
    keys = {f["key"] for f in d["findings"]}
    assert {"cache_loss:cache expired", "strong_subagents:explore", "retried_turns:retry"} <= keys
    retry = next(f for f in d["findings"] if f["rule"] == "retried_turns")
    assert "Vague" in retry["fix"] and retry["evidence"][0]["turn_seq"] == 2
    assert d["session"]["tool_runs"] == {tid: child} and d["partial"] is False


@requires_postgres
def test_advisor_real_data_shapes_against_postgres():
    """Shapes seen in the real DB (Task 8): a root run carrying two proxy conversations, older usage rows without a
    request id, and older tool spans without a turn whose recorded times span hours."""
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink

    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # schema
    root = str(uuid.uuid4())
    t0 = datetime.now(timezone.utc) - timedelta(hours=5)
    span_a, span_b = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("""INSERT INTO cc_runs (run_id, title, model, started_at, ended_at, requests)
                        VALUES (%s, 'main', 'claude-opus-5-5', %s, %s, 6)""", (root, t0, t0 + timedelta(hours=4)))
        for sid, conv in ((span_a, "conv-side"), (span_b, "conv-main")):
            conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, turn_seq, kind,
                            conversation_id) VALUES (%s, 'h-test', %s, %s, %s, 1, 'run', %s)""",
                         (sid, t0, t0 + timedelta(minutes=1), root, conv))
        # (seconds, span, request id, cache read, cache write): b1 is the main conversation's first call (a cold
        # start), b3 a real miss in it; n1/n2 are older rows without a request id, 70 min apart (cache expired).
        for s, span, rid, cr, cw in ((0, span_a, str(uuid.uuid4()), 0, 60_000),
                                     (10, span_b, str(uuid.uuid4()), 5_000, 300_000),
                                     (20, span_a, str(uuid.uuid4()), 60_000, 500),
                                     (30, span_b, str(uuid.uuid4()), 300_000, 800),
                                     (40, span_b, "b3", 5_000, 301_000),
                                     (3600, None, None, 0, 50_000),
                                     (3600 + 70 * 60, None, None, 0, 52_000)):
            conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, cache_read_tokens,
                            cache_write_tokens, output_tokens, request_id, run_id, turn_seq, span_id)
                            VALUES (%s, 'claude-opus-5-5', 10, %s, %s, 100, %s, %s, 1, %s)""",
                         (t0 + timedelta(seconds=s), cr, cw,
                          str(uuid.uuid5(uuid.NAMESPACE_URL, root + rid)) if rid == "b3" else rid, root, span))
        for i in range(5):  # older tool spans: no turn, all stamped at the run start, hours long
            conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, kind, name)
                            VALUES (%s, 'h-test', %s, %s, %s, 'tool', 'Bash')""",
                         (str(uuid.uuid4()), t0, t0 + timedelta(hours=3, seconds=i), root))
        conn.commit()
    db = _DashboardDB(POSTGRES_DSN, read_only=True)
    try:
        d = db.query_run_advisor(root)
    finally:
        db._pool.close()
    by = {f["key"]: f for f in d["findings"]}
    hist = by["cache_loss:conversation history changed"]
    assert hist["occurrences"] == 1  # b1 (the main conversation's cold start) is not a miss
    assert hist["evidence"][0]["request_id"] == str(uuid.uuid5(uuid.NAMESPACE_URL, root + "b3"))
    expired = by["cache_loss:cache expired"]  # the rows without a request id are analysed
    assert expired["evidence"][0]["kind"] == "turn" and expired["evidence"][0]["request_id"] is None
    assert not any(f["rule"] == "slow_tools" for f in d["findings"])
    assert any(g["rule"] == "slow_tools" and "5 tool call(s)" in g["reason"] for g in d["gaps"])
    assert any(g["rule"] == "cache_loss" and "no request id" in g["reason"] for g in d["gaps"])
    assert d["session"]["window"][0] == t0.isoformat()


def test_payload_deep_copies_evidence_snippets_and_gaps():
    from context_compiler.dashboard.server import _advisor_payload
    res = _result()
    res["findings"][0]["evidence"] = [{"kind": "turn", "turn_seq": 1, "label": "turn 1"}]
    res["findings"][0]["snippet"] = {"path": "CLAUDE.md", "content": "x", "note": ""}
    res["gaps"] = [{"rule": "retried_turns", "reason": "none"}]
    before = json.dumps(res, sort_keys=True)
    out = _advisor_payload(res, None)
    out["findings"][0]["evidence"][0]["applied"] = True
    out["findings"][0]["snippet"]["content"] = "changed"
    out["findings"][0]["gaps"]["x"] = 1
    out["gaps"][0]["reason"] = "changed"
    out["totals"]["usd_saved_est"] = 99
    assert json.dumps(res, sort_keys=True) == before


def _fake_cache_db(monkeypatch, clock):
    """A _DashboardDB whose reads are stubbed: counts analyses, family never changes."""
    from contextlib import contextmanager
    from context_compiler import advisor
    from context_compiler.dashboard import server
    db = object.__new__(server._DashboardDB)

    class Pool:
        @contextmanager
        def connection(self):
            yield None
    db._pool = Pool()
    row = [None] * len(server._RUN_KEYS)
    row[0] = RUN
    db._run_family = lambda conn, rid, spend=False: [tuple(row)] if rid == RUN else []
    db._advisor_inputs = lambda conn, family: {}
    calls = []
    monkeypatch.setattr(advisor, "analyze", lambda inputs: calls.append(1) or {"n": len(calls)})
    monkeypatch.setattr(server, "_monotonic", lambda: clock[0])
    return db, calls


def test_advisor_cache_entries_expire(monkeypatch):
    from context_compiler.dashboard.server import ADVISOR_CACHE_TTL_S
    clock = [1000.0]
    db, calls = _fake_cache_db(monkeypatch, clock)
    d = db.query_run_advisor(RUN)
    clock[0] += ADVISOR_CACHE_TTL_S - 1
    assert db.query_run_advisor(RUN) is d and len(calls) == 1  # still fresh
    clock[0] += 2
    assert db.query_run_advisor(RUN) is not d and len(calls) == 2  # expired: recomputed
    assert ADVISOR_CACHE_TTL_S == 300.0


def test_open_run_restart_window_reaches_now():
    from context_compiler.dashboard.server import _RUN_KEYS, _advisor_window
    i_s, i_e = _RUN_KEYS.index("started_at"), _RUN_KEYS.index("ended_at")
    t0 = datetime(2026, 10, 12, 9, tzinfo=timezone.utc)
    now = t0 + timedelta(hours=5)

    def row(start, end):
        r = [None] * len(_RUN_KEYS)
        r[i_s], r[i_e] = start, end
        return tuple(r)
    closed = [row(t0, t0 + timedelta(hours=1)), row(t0 + timedelta(minutes=5), t0 + timedelta(minutes=10))]
    assert _advisor_window(closed, now) == (t0, t0 + timedelta(hours=1))
    assert _advisor_window([row(t0, None), closed[1]], now) == (t0, now)
    assert _advisor_window([closed[0], row(t0 + timedelta(minutes=5), None)], now) == (t0, now)
    assert _advisor_window([row(None, None)], now) is None
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    w = _advisor_window([row(past, None)])
    assert w[1] > past and w[1].tzinfo is not None


def test_proxy_restarts_limit():
    from context_compiler.dashboard.server import ADVISOR_RESTARTS_LIMIT, _DashboardDB
    seen = []

    class Conn:
        def execute(self, sql, params):
            seen.append((sql, params))

            class R:
                def fetchall(self):
                    return [(1,), (2,)]
            return R()
    assert _DashboardDB._proxy_restarts(Conn(), [(1,), (9,)], limit=ADVISOR_RESTARTS_LIMIT) == [1, 2]
    assert "LIMIT %s" in seen[-1][0] and seen[-1][1] == (1, 9, ADVISOR_RESTARTS_LIMIT)
    _DashboardDB._proxy_restarts(Conn(), [(1,), (9,)])
    assert "LIMIT" not in seen[-1][0] and seen[-1][1] == (1, 9)


REPORT = {"session": {"agents": [{"id": "main", "label": "main"}, {"id": "a1", "label": "Review A"},
                                 {"id": "a2", "label": "Review B"}, {"id": "a3", "label": "Review C"}]},
          "report": {"handoffs": [{"writer": "main", "reader": r, "file": "/repo/plan.md",
                                   "read_time": f"2026-10-12T09:0{i}:00Z", "tokens": 400_000}
                                  for i, r in enumerate(("a1", "a2", "a3"))]}}


def test_rule6_is_added_once_per_view(monkeypatch, tmp_path):
    from context_compiler.dashboard import server
    transcript = tmp_path / f"{SID}.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    db = FakeDB(_result(session={"session_id": SID, "is_subagent": False, "tool_runs": {"toolu_1": CHILD}}))
    monkeypatch.setattr(server, "_find_transcript", lambda sid: transcript if sid == SID else None)
    monkeypatch.setattr(server, "_handoff_report_for", lambda path, st: REPORT)
    monkeypatch.setattr(server, "_subagent_tool_ids", lambda path: {"a1": "toolu_1"})
    c = _client(monkeypatch, db)
    for _ in range(2):
        d = c.get(f"/api/runs/{RUN}/advisor").json()
        reads = [f for f in d["findings"] if f["rule"] == "repeated_reads"]
        assert len(reads) == 1 and reads[0]["evidence"][0]["run_id"] == CHILD
        assert d["totals"]["findings"] == len(d["findings"]) == 2
    assert len(db.result["findings"]) == 1  # the cached analysis never grows


def test_subagent_run_and_missing_transcript_are_rule6_gaps(monkeypatch):
    from context_compiler.dashboard import server
    monkeypatch.setattr(server, "_find_transcript", lambda sid: None)
    sub = FakeDB(_result(session={"session_id": SID, "is_subagent": True, "tool_runs": {}}))
    d = _client(monkeypatch, sub).get(f"/api/runs/{RUN}/advisor").json()
    assert any(g["rule"] == "repeated_reads" and "Subagent run" in g["reason"] for g in d["gaps"])
    gone = FakeDB(_result(session={"session_id": SID, "is_subagent": False, "tool_runs": {}}))
    d = _client(monkeypatch, gone).get(f"/api/runs/{RUN}/advisor").json()
    assert any(g["rule"] == "repeated_reads" and "not found" in g["reason"] for g in d["gaps"])


class ActionsDB(FakeDB):
    def __init__(self, read_only=False):
        super().__init__()
        self.read_only = read_only
        self.actions = {}

    def advisor_actions(self):
        return dict(self.actions)

    def set_advisor_action(self, finding_key, rule, discriminator, applied, run_id=None, note=""):
        if applied:
            self.actions[finding_key] = {"rule": rule, "discriminator": discriminator, "run_id": run_id,
                                         "applied_at": "2026-10-12T10:00:00+00:00", "note": note}
        else:
            self.actions.pop(finding_key, None)


def test_mark_applied_round_trip(monkeypatch):
    db = ActionsDB()
    c = _client(monkeypatch, db)
    r = c.post("/api/advisor/actions", json={"finding_key": "cache_loss:cache expired", "run_id": RUN})
    assert r.status_code == 200 and r.json() == {"ok": True, "finding_key": "cache_loss:cache expired", "applied": True}
    f = c.get(f"/api/runs/{RUN}/advisor").json()["findings"][0]
    assert f["applied"]["applied_at"] == "2026-10-12T10:00:00+00:00"
    assert "applied" not in db.result["findings"][0]  # cached analysis untouched
    assert c.get("/api/advisor/actions").json()["actions"]["cache_loss:cache expired"]["run_id"] == RUN
    c.post("/api/advisor/actions", json={"finding_key": "cache_loss:cache expired", "applied": False})
    assert c.get(f"/api/runs/{RUN}/advisor").json()["findings"][0]["applied"] is None


def test_post_action_validation_and_errors(monkeypatch):
    c = _client(monkeypatch, ActionsDB())
    assert c.post("/api/advisor/actions", content=b"not json", headers={"Content-Type": "application/json"}).json() == {"error": "invalid JSON body"}
    r = c.post("/api/advisor/actions", json={"finding_key": "bogus:x"})
    assert r.status_code == 400 and r.json() == {"error": "invalid finding_key"}
    assert _client(monkeypatch, ActionsDB(), auth=False).post("/api/advisor/actions", json={}).status_code == 401
    assert _client(monkeypatch, None).post("/api/advisor/actions", json={"finding_key": "cache_loss:x"}).status_code == 503


def test_post_action_on_read_only_dashboard_is_403(monkeypatch):
    r = _client(monkeypatch, ActionsDB(read_only=True)).post("/api/advisor/actions", json={"finding_key": "cache_loss:x"})
    assert r.status_code == 403 and r.json() == {"error": "dashboard is read-only"}


def test_actions_missing_table_reads_as_empty():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB

    class Conn:
        def execute(self, *a, **k):
            raise psycopg.errors.UndefinedTable("relation does not exist")

        def rollback(self):
            pass

    class Pool:
        def connection(self):
            import contextlib
            return contextlib.nullcontext(Conn())

    db = object.__new__(_DashboardDB)
    db._pool = Pool()
    assert db.advisor_actions() == {}


def test_actions_failure_never_breaks_the_advisor(monkeypatch):
    db = ActionsDB()

    def boom():
        raise RuntimeError("x")
    db.advisor_actions = boom
    d = _client(monkeypatch, db).get(f"/api/runs/{RUN}/advisor")
    assert d.status_code == 200 and d.json()["findings"][0]["applied"] is None


def test_actions_ddl_is_additive_and_in_schema_sql():
    from pathlib import Path
    from context_compiler.runs import RUN_TABLES_SQL
    schema = (Path(__file__).parent.parent / "context_compiler" / "metrics" / "schema.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS cc_advisor_actions (" in RUN_TABLES_SQL
    assert RUN_TABLES_SQL.strip() in schema


@requires_postgres
def test_actions_against_postgres():
    from context_compiler.dashboard.server import _DashboardDB
    key = f"cache_loss:test-{uuid.uuid4().hex[:8]}"
    db = _DashboardDB(POSTGRES_DSN)  # applies RUN_TABLES_SQL (creates cc_advisor_actions)
    try:
        db.set_advisor_action(key, "cache_loss", key.split(":", 1)[1], True, RUN, "first")
        first = db.advisor_actions()[key]
        db.set_advisor_action(key, "cache_loss", key.split(":", 1)[1], True, RUN, "second")
        again = db.advisor_actions()[key]
        assert again["applied_at"] == first["applied_at"] and again["note"] == "second" and again["run_id"] == RUN
        db.set_advisor_action(key, "cache_loss", key.split(":", 1)[1], False)
        assert key not in db.advisor_actions()
    finally:
        db._pool.close()
    ro = _DashboardDB(POSTGRES_DSN, read_only=True)
    try:
        with pytest.raises(PermissionError):
            ro.set_advisor_action(key, "cache_loss", "x", True)
    finally:
        ro._pool.close()


@requires_postgres
def test_read_only_dashboard_never_creates_the_actions_table():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB

    def exists():
        with psycopg.connect(POSTGRES_DSN) as conn:
            return conn.execute("SELECT to_regclass('cc_advisor_actions')").fetchone()[0] is not None

    _DashboardDB(POSTGRES_DSN)._pool.close()  # cc_runs etc. exist first
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("DROP TABLE IF EXISTS cc_advisor_actions")
        conn.commit()
    ro = _DashboardDB(POSTGRES_DSN, read_only=True)
    try:
        assert ro.advisor_actions() == {} and not exists()
    finally:
        ro._pool.close()
    rw = _DashboardDB(POSTGRES_DSN)  # the normal-mode ensure creates it
    try:
        assert exists() and rw.advisor_actions() == {}
    finally:
        rw._pool.close()


class TopDB(ActionsDB):
    def __init__(self):
        super().__init__()
        self.scans = 0

    def advisor_scan(self):
        self.scans += 1
        now = datetime.now(timezone.utc)
        return {"since": (now - timedelta(days=30)).isoformat(), "partial": False,
                "runs": [{"run_id": RUN, "title": "main", "started_at": (now - timedelta(days=1)).isoformat(),
                          "findings": [_finding("strong_subagents:explore", 6.0)]}]}


def test_top_fixes_endpoint_caches_the_scan_and_reads_actions_fresh(monkeypatch):
    db = TopDB()
    c = _client(monkeypatch, db)
    d = c.get("/api/advisor/top").json()
    assert d["fixes"][0]["key"] == "strong_subagents:explore" and d["runs_scanned"] == 1 and d["partial"] is False
    c.post("/api/advisor/actions", json={"finding_key": "strong_subagents:explore"})
    d = c.get("/api/advisor/top").json()
    assert d["fixes"][0]["applied"] is not None and d["applied"][0]["finding_key"] == "strong_subagents:explore"
    assert db.scans == 1
    assert _client(monkeypatch, None).get("/api/advisor/top").status_code == 503


def test_top_fixes_scan_failure_is_503_without_leaking(monkeypatch):
    db = TopDB()

    def boom():
        raise RuntimeError("postgresql://" "u:hunter2@h")
    db.advisor_scan = boom
    r = _client(monkeypatch, db).get("/api/advisor/top")
    assert r.status_code == 503 and "hunter2" not in r.text


def test_post_action_body_is_bounded(monkeypatch):
    c = _client(monkeypatch, ActionsDB())
    big = json.dumps({"finding_key": "cache_loss:x", "note": "a" * 9000}).encode()
    r = c.post("/api/advisor/actions", content=big, headers={"Content-Type": "application/json"})
    assert r.status_code == 413 and r.json() == {"error": "request body too large"}


@requires_postgres
def test_advisor_scan_stops_at_its_budget():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(POSTGRES_DSN, pool_size=1).close()
    rid = str(uuid.uuid4())
    t0 = datetime.now(timezone.utc) - timedelta(hours=1)
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("INSERT INTO cc_runs (run_id, title, started_at, ended_at) VALUES (%s, 'scan me', %s, %s)",
                     (rid, t0, t0 + timedelta(minutes=1)))
        conn.commit()
    db = _DashboardDB(POSTGRES_DSN)
    try:
        full = db.advisor_scan()
        assert rid in {r["run_id"] for r in full["runs"]}
        cut = db.advisor_scan(budget_s=-1)
        assert cut["runs"] == [] and cut["partial"] is True
    finally:
        db._pool.close()


@requires_postgres
def test_remark_with_empty_note_keeps_the_stored_note_and_run():
    from context_compiler.dashboard.server import _DashboardDB
    key = f"cache_loss:keep-{uuid.uuid4().hex[:8]}"
    db = _DashboardDB(POSTGRES_DSN)
    try:
        db.set_advisor_action(key, "cache_loss", key.split(":", 1)[1], True, RUN, "first")
        db.set_advisor_action(key, "cache_loss", key.split(":", 1)[1], True, None, "")
        a = db.advisor_actions()[key]
        assert a["note"] == "first" and a["run_id"] == RUN
        db.set_advisor_action(key, "cache_loss", key.split(":", 1)[1], False)
    finally:
        db._pool.close()


def test_top_fixes_passes_partial_through(monkeypatch):
    db = TopDB()
    real = db.advisor_scan

    def partial_scan():
        return {**real(), "partial": True}
    db.advisor_scan = partial_scan
    assert _client(monkeypatch, db).get("/api/advisor/top").json()["partial"] is True


def test_top_fixes_concurrent_cold_loads_run_one_scan(monkeypatch):
    import threading
    import time
    db = TopDB()
    real = db.advisor_scan
    started = threading.Event()

    def slow_scan():
        started.set()
        time.sleep(0.5)
        return real()
    db.advisor_scan = slow_scan
    c = _client(monkeypatch, db)
    codes = []

    def get():
        codes.append(c.get("/api/advisor/top").status_code)
    t1 = threading.Thread(target=get)
    t1.start()
    started.wait(5)
    t2 = threading.Thread(target=get)
    t2.start()
    t1.join(10)
    t2.join(10)
    assert codes == [200, 200] and db.scans == 1


def test_top_fixes_failure_is_cached_briefly(monkeypatch):
    db = TopDB()
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("x")
    db.advisor_scan = boom
    c = _client(monkeypatch, db)
    assert c.get("/api/advisor/top").status_code == 503
    assert c.get("/api/advisor/top").status_code == 503
    assert len(calls) == 1


def test_top_fixes_serves_the_last_good_scan_as_stale_up_to_its_max_age(monkeypatch, caplog):
    from context_compiler.dashboard import server
    clock = [1000.0]
    monkeypatch.setattr(server, "_monotonic", lambda: clock[0])
    db = TopDB()
    real = db.advisor_scan
    fail = [False]

    def scan():
        if fail[0]:
            raise RuntimeError("postgresql://" "u:hunter2@h")
        return real()
    db.advisor_scan = scan
    c = _client(monkeypatch, db)
    d = c.get("/api/advisor/top").json()
    assert d["stale"] is False and d["runs_scanned"] == 1
    fail[0] = True
    clock[0] += server.ADVISOR_SCAN_TTL_S + 1  # fresh entry expired, refresh fails
    r = c.get("/api/advisor/top")
    assert r.status_code == 200 and r.json()["stale"] is True and r.json()["partial"] is False
    for t in list(c.app.state.swr_threads):  # the refresh runs in the background
        t.join(10)
    assert "RuntimeError" in caplog.text and "hunter2" not in caplog.text
    clock[0] = 1000.0 + server.ADVISOR_SCAN_STALE_MAX_S + 1  # last good too old
    r = c.get("/api/advisor/top")
    assert r.status_code == 503 and "hunter2" not in r.text


def test_top_fixes_after_expiry_answers_at_once_from_the_last_scan_and_refreshes_once_in_the_background(monkeypatch):
    import threading
    from context_compiler.dashboard import server
    clock = [1000.0]
    monkeypatch.setattr(server, "_monotonic", lambda: clock[0])
    db = TopDB()
    real = db.advisor_scan
    gate = threading.Event()
    slow = [False]
    entered = []

    def scan():
        entered.append(1)
        if slow[0]:
            gate.wait(10)
        return real()
    db.advisor_scan = scan
    c = _client(monkeypatch, db)
    assert c.get("/api/advisor/top").json()["stale"] is False and db.scans == 1
    slow[0] = True
    clock[0] += server.ADVISOR_SCAN_TTL_S + 1
    for _ in range(3):  # the refresh is blocked, yet every request answers now, from the old scan
        r = c.get("/api/advisor/top")
        assert r.status_code == 200 and r.json()["stale"] is True and r.json()["runs_scanned"] == 1
    assert len(entered) == 2  # one refresh started, the other two requests did not start another
    gate.set()
    for t in list(c.app.state.swr_threads):
        t.join(10)
    assert c.get("/api/advisor/top").json()["stale"] is False and len(entered) == 2


def test_the_advisor_scan_reads_at_most_fifty_runs():
    from context_compiler.dashboard import server
    assert server.ADVISOR_SCAN_LIMIT == 50


def test_post_action_requires_a_json_content_type(monkeypatch):
    c = _client(monkeypatch, ActionsDB())
    body = json.dumps({"finding_key": "cache_loss:cache expired"}).encode()
    for headers in ({}, {"Content-Type": "text/plain"}, {"Content-Type": "application/x-www-form-urlencoded"}):
        r = c.post("/api/advisor/actions", content=body, headers=headers)
        assert r.status_code == 415 and r.json() == {"error": "Content-Type must be application/json"}
    ok = c.post("/api/advisor/actions", content=body, headers={"Content-Type": "application/json; charset=utf-8"})
    assert ok.status_code == 200


@requires_postgres
def test_org_wide_actions_without_a_run_under_the_tenant_role():
    """An org-wide view (`'*org'`) marks and lists a finding with no run under cc_tenant (C3 R3 RLS part 2, shape
    run_or_org); a workspace-scoped session neither sees nor writes such a row."""
    import psycopg
    from _scratch_pg import scratch_dsn
    from context_compiler import catalog, rls
    from context_compiler.dashboard import scope as dscope
    from context_compiler.dashboard.server import _DashboardDB
    key = "cache_loss:org-wide"
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_advrls") as dsn:
        with psycopg.connect(dsn) as c:  # the proxy's schema (cc_advisor_actions comes with the run block)
            c.execute(SCHEMA_SQL)
        db = _DashboardDB(dsn)
        try:
            db.use_tenant_role()
            org = {"mode": "shared", "all": False, "org_wide": True, "cls": "org", "snapshot": None,
                   "principal": {"sub": "admin", "role": "admin"}, "principal2": None}
            token = dscope._scope.set(org)
            try:
                db.set_advisor_action(key, "cache_loss", "org-wide", True, None, "n")
                assert db.advisor_actions()[key]["run_id"] is None
            finally:
                dscope._scope.reset(token)
            with psycopg.connect(dsn) as c:
                c.execute("SELECT set_config('app.workspace_ids', 'ws_default', false), "
                          "set_config('app.org_ids', %s, false)", (catalog.ORG_DEFAULT,))
                c.execute(f"SET ROLE {rls.TENANT_ROLE}")
                assert c.execute("SELECT count(*) FROM cc_advisor_actions").fetchone()[0] == 0
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute("INSERT INTO cc_advisor_actions (finding_key, rule) VALUES ('k:x', 'k')")
        finally:
            db._pool.close()


@requires_postgres
def test_advisor_names_bash_heads_through_the_real_inputs_against_postgres():
    """tool_head_stats is read by _advisor_inputs from cc_spans.command_head and reaches the slow-tools fix."""
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink

    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # schema
    root = str(uuid.uuid4())
    t0 = datetime.now(timezone.utc) - timedelta(hours=2)
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("""INSERT INTO cc_runs (run_id, title, model, started_at, ended_at, requests)
                        VALUES (%s, 'main', 'claude-opus-5-5', %s, %s, 1)""", (root, t0, t0 + timedelta(hours=1)))
        for i, (head, secs) in enumerate([("cargo test", 100 + i) for i in range(5)] + [("git status", 1)] * 3):
            s = t0 + timedelta(minutes=i)
            conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, turn_seq, kind, name,
                            command_head, task_completed, metadata)
                            VALUES (%s, 'h-test', %s, %s, %s, 1, 'tool', 'Bash', %s, TRUE, '{"error_tracked": true}')""",
                         (str(uuid.uuid4()), s, s + timedelta(seconds=secs), root, head))
        conn.commit()
    db = _DashboardDB(POSTGRES_DSN, read_only=True)
    try:
        d = db.query_run_advisor(root)
    finally:
        db._pool.close()
    [f] = [f for f in d["findings"] if f["key"] == "slow_tools:slow:Bash"]
    assert "Slowest Bash commands: cargo test (p95 " in f["fix"] and "5 calls" in f["fix"]
    assert "not recorded" not in f["fix"]
