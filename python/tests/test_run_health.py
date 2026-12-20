"""Run health: tool latency/failures, agents and turn health of a run family (builder, API, Postgres)."""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from context_compiler.run_health import build_health

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
CHILD = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
CHILD2 = "1a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
T0 = datetime(2026, 10, 11, 10, 0, 0, tzinfo=timezone.utc)


def at(s):
    return T0 + timedelta(seconds=s)


def run(rid=RUN, parent=None, title="Fix the flaky test", start=0, end=600, **kw):
    base = {"run_id": rid, "parent_run_id": parent, "tool_use_id": "", "title": title,
            "started_at": at(start).isoformat(), "ended_at": at(end).isoformat(), "duration_s": float(end - start),
            "cost_usd": 0.5, "requests": 3, "cache_misses": 0, "warned": 0, "blocked": 0, "errors": 0, "retries": 0}
    base.update(kw)
    return base


def req(rid, turn, s, run_id=RUN, **kw):
    return {"request_id": rid, "run_id": run_id, "turn_seq": turn, "created_at": at(s).isoformat(),
            "miss": False, "warned": False, "blocked": False, "error": False, "retry": False, **kw}


def span(sid, kind, name, s, e, turn=None, run_id=RUN, done=None, errors=None, tid=None, tracked=False):
    return (sid, run_id, turn, kind, name, at(s), at(e) if e is not None else None, 1, 0, 0, done, errors, tid, None,
            "true" if tracked else None)


def stats(name, calls, p50, p95, mx, errors=0, tracked=0, open_=0):
    return (name, calls, open_, p50, p95, mx, errors, tracked)


def slow(name, sid, turn, ms, s, run_id=RUN):
    return (name, sid, turn, ms, at(s), run_id)


def test_tools_sorted_by_p95_with_rates_and_slowest_calls():
    d = build_health(run(), [], [req("r1", 1, 0)], [],
                     [stats("Read", 4, 10.0, 20.0, 25.0, errors=0, tracked=4),
                      stats("Bash", 3, 100.0, 900.0, 1000.0, errors=1, tracked=2)],
                     [slow("Bash", "b1", 1, 1000.0, 5), slow("Bash", "b2", None, 100.0, 7),
                      slow("Read", "x1", 1, 25.0, 3)])
    assert [t["name"] for t in d["tools"]] == ["Bash", "Read"]
    bash = d["tools"][0]
    assert (bash["calls"], bash["p50_ms"], bash["p95_ms"], bash["max_ms"], bash["errors"]) == (3, 100.0, 900.0, 1000.0, 1)
    assert bash["error_tracked"] is True and bash["tracked_calls"] == 2 and bash["error_rate"] == 0.5
    assert [s["span_id"] for s in bash["slowest"]] == ["b1", "b2"]
    assert bash["slowest"][0] == {"span_id": "b1", "turn_seq": 1, "duration_ms": 1000.0, "started_at": at(5).isoformat(),
                                  "run_id": RUN}
    assert bash["slowest"][1]["turn_seq"] == 1  # no turn recorded: placed by time
    untracked = build_health(run(), [], [], [], [stats("Grep", 2, 5.0, 9.0, 9.0)], [])["tools"][0]
    assert untracked["error_tracked"] is False and untracked["error_rate"] is None


def test_failure_data_states_come_from_the_full_tool_stats():
    def fd(*rows):
        return build_health(run(), [], [], [], list(rows), [])["failure_data"]
    assert fd(stats("Bash", 2, 1, 2, 2, tracked=2)) == "tracked"
    # open calls (no result yet) count neither way
    assert fd(stats("Bash", 3, 1, 2, 2, tracked=2, open_=1)) == "tracked"
    assert fd(stats("Bash", 2, 1, 2, 2, tracked=2), stats("Read", 2, 1, 2, 2, tracked=0)) == "partial"
    assert fd(stats("Read", 2, 1, 2, 2)) == "not_recorded"
    assert fd() == "not_recorded"
    # the capped span list does not decide it (agent spans neither)
    tracked_agent = [span("a", "agent", "explorer", 1, 2, turn=1, tracked=True, done=True)]
    assert build_health(run(), [], [], tracked_agent, [stats("Read", 2, 1, 2, 2)], [])["failure_data"] == "not_recorded"


def test_untracked_spans_are_not_successes():
    spans = [span("old", "tool", "Read", 1, 2, turn=1),  # no error status recorded
             span("pre", "tool", "Bash", 3, 4, turn=1, done=True),  # task_completed set before the marker existed
             span("new", "tool", "Bash", 5, 6, turn=1, done=False, errors=["e"], tracked=True)]
    d = build_health(run(), [], [req("r1", 1, 0)], spans, [], [])
    (t1,) = d["turns"]
    assert (t1["tool_calls"], t1["tracked_tool_calls"], t1["tool_errors"]) == (3, 2, 1)
    main = d["agents"][0]
    assert (main["tool_calls"], main["tracked_tool_calls"], main["tool_errors"]) == (3, 2, 1)
    only_old = build_health(run(), [], [req("r1", 1, 0)], spans[:1], [], [])
    assert only_old["turns"][0]["tracked_tool_calls"] == 0 and only_old["agents"][0]["status"] == "unknown"


def test_proxy_internal_errors_are_neither_failures_nor_wrong_turns():
    child = run(CHILD, RUN, "Investigate X", 12, 40, errors=2)
    spans = [span("c1", "tool", "Read", 13, 14, run_id=CHILD, done=True, tracked=True)]
    d = build_health(run(errors=1), [child], [req("r1", 1, 0, error=True), req("r2", 2, 50)], spans, [], [])
    a = {x["run_id"]: x for x in d["agents"]}
    assert a[CHILD]["status"] == "ok" and a[CHILD]["cc_errors"] == 2
    assert a[RUN]["status"] == "unknown" and a[RUN]["cc_errors"] == 1
    t1 = next(t for t in d["turns"] if t["turn_seq"] == 1)
    assert [t["turn_seq"] for t in d["turns"]] == [2, 1]  # the latest turn first
    assert t1["cc_errors"] == 1 and t1["reasons"] == [] and not t1["wrong"]


def test_wrong_turns_carry_their_reasons():
    reqs = [req("r1", 1, 0), req("r2", 1, 10, retry=True), req("r3", 2, 100, warned=True, miss=True),
            req("r4", 3, 200), req("r5", 4, 300, blocked=True)]
    spans = [span("t1", "tool", "Bash", 2, 4, turn=1, done=False, errors=["tool returned an error"], tracked=True),
             span("t2", "tool", "Read", 102, 103, turn=2, done=True, tracked=True),
             span("t3", "tool", "Read", 205, 215, done=True, tracked=True)]  # no turn: placed in turn 3
    d = build_health(run(), [], reqs, spans, [], [])
    by = {t["turn_seq"]: t for t in d["turns"]}
    assert by[1]["wrong"] and by[1]["reasons"] == ["tool_error", "retry"]
    assert (by[1]["requests"], by[1]["tool_calls"], by[1]["tool_errors"], by[1]["retries"]) == (2, 1, 1, 1)
    assert by[2]["reasons"] == ["warned", "cache_miss"] and by[2]["cache_misses"] == 1 and by[2]["warned"] == 1
    assert not by[3]["wrong"] and by[3]["reasons"] == [] and by[3]["tool_calls"] == 1
    assert by[3]["duration_s"] == 15.0 and by[3]["started_at"] == at(200).isoformat()
    assert by[4]["reasons"] == ["blocked"] and by[4]["blocked"] == 1


def test_agents_status_ok_failed_unknown():
    children = [run(CHILD, RUN, "Investigate X", 12, 40, tool_use_id="toolu_A", requests=4, cost_usd=0.2),
                run(CHILD2, RUN, "Review Y", 50, 80, tool_use_id="toolu_B", requests=2, cost_usd=0.1),
                run("2a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", RUN, "Old Z", 90, 95, tool_use_id="toolu_C"),
                run("3a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", RUN, "Blocked W", 96, 99, blocked=1)]
    spans = [span("ag1", "agent", "explorer", 11, 41, turn=1, tid="toolu_A", done=True, tracked=True),
             span("c1", "tool", "Bash", 13, 14, run_id=CHILD, done=False, errors=["x"], tracked=True),
             span("c2", "tool", "Read", 15, 16, run_id=CHILD, done=True, tracked=True),  # recovered: last ok
             span("ag2", "agent", "reviewer", 49, 81, turn=1, tid="toolu_B", done=False, tracked=True),
             span("m1", "tool", "Bash", 1, 2, turn=1, done=True, tracked=True)]
    d = build_health(run(), children, [req("r1", 1, 0)], spans, [], [])
    a = {x["run_id"]: x for x in d["agents"]}
    assert d["agents"][0]["run_id"] == RUN and d["agents"][0]["main"] is True
    assert a[RUN]["status"] == "ok" and a[RUN]["tool_calls"] == 1
    assert a[CHILD]["status"] == "ok" and (a[CHILD]["tool_calls"], a[CHILD]["tool_errors"]) == (2, 1)
    assert (a[CHILD]["title"], a[CHILD]["requests"], a[CHILD]["cost_usd"], a[CHILD]["duration_s"]) == (
        "Investigate X", 4, 0.2, 28.0)
    assert a[CHILD2]["status"] == "failed"  # its agent span finished with task_completed = false
    assert a["2a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"]["status"] == "unknown"
    assert a["3a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"]["status"] == "failed"
    last_err = build_health(run(), [children[0]], [],
                            [span("c1", "tool", "Bash", 13, 14, run_id=CHILD, done=True, tracked=True),
                             span("c2", "tool", "Read", 15, 16, run_id=CHILD, done=False, errors=["e"], tracked=True)],
                            [], [])
    assert {x["run_id"]: x["status"] for x in last_err["agents"]}[CHILD] == "failed"
    json.dumps(d)


# ── API (fake DB) ───────────────────────────────────────────

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


class FakeDB:
    def reap_stale_spans(self, *a, **k):
        return 0

    def query_run_health(self, run_id):
        return None if run_id != RUN else {"run_id": RUN, "tools": [], "agents": [], "turns": [],
                                           "failure_data": "not_recorded", "truncated": False}


def _client(monkeypatch, db, auth=True):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    if auth:
        c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_health_endpoint(monkeypatch):
    c = _client(monkeypatch, FakeDB())
    assert c.get(f"/api/runs/{RUN}/health").json()["run_id"] == RUN
    assert c.get(f"/api/runs/{RUN.upper()}/health").json()["run_id"] == RUN
    assert c.get(f"/api/runs/{CHILD}/health").status_code == 404
    for bad in ("x", RUN.replace("-", ""), RUN + "0", "{" + RUN + "}"):
        assert c.get(f"/api/runs/{bad}/health").status_code == 400
    assert _client(monkeypatch, FakeDB(), auth=False).get(f"/api/runs/{RUN}/health").status_code == 401
    assert _client(monkeypatch, None).get(f"/api/runs/{RUN}/health").status_code == 503


def test_health_query_failure_is_503_without_leaking(monkeypatch):
    db = FakeDB()

    def boom(*a, **k):
        raise RuntimeError("connection to " "postgresql://" "u:hunter2@h failed")
    db.query_run_health = boom
    r = _client(monkeypatch, db).get(f"/api/runs/{RUN}/health")
    assert r.status_code == 503 and r.json() == {"error": "run query failed"} and "hunter2" not in r.text


# ── Postgres (insert-only, unique ids) ──────────────────────

@requires_postgres
def test_retries_are_added_by_the_run_upsert():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    rid = str(uuid.uuid4())
    for retries in (0, 1, 1):
        sink.emit_run({"run_id": rid, "requests": 1, "retries": retries})
    sink.emit_run({"run_id": rid, "requests": 1})  # older delta shape: no retries key
    assert sink.flush(10.0)
    sink.close()
    with psycopg.connect(POSTGRES_DSN) as conn:
        assert conn.execute("SELECT requests, retries FROM cc_runs WHERE run_id = %s", (rid,)).fetchone() == (4, 2)


@requires_postgres
def test_span_end_marks_error_tracking_only_when_the_flag_is_known():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    known, unknown = str(uuid.uuid4()), str(uuid.uuid4())
    for sid in (known, unknown):
        sink.emit_span({"span_id": sid, "agent_id": "h", "environment": "test", "start_time": 1.0e9, "is_start": True,
                        "kind": "tool", "name": "Bash", "metadata": json.dumps({"tool_use_id": "toolu_" + sid[:4]})})
    end = {"agent_id": "h", "environment": "test", "start_time": 1.0e9, "duration_ms": 5}
    sink.emit_span({**end, "span_id": known, "is_error": False})
    sink.emit_span({**end, "span_id": unknown})
    assert sink.flush(10.0)
    sink.close()
    with psycopg.connect(POSTGRES_DSN) as conn:
        rows = dict(conn.execute("SELECT span_id::text, metadata FROM cc_spans WHERE span_id = ANY(%s::uuid[])",
                                 ([known, unknown],)).fetchall())
    assert rows[known]["error_tracked"] is True and rows[known]["tool_use_id"] == "toolu_" + known[:4]
    assert "error_tracked" not in rows[unknown] and rows[unknown]["tool_use_id"] == "toolu_" + unknown[:4]


@requires_postgres
def test_health_against_postgres():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.runs import child_run_id

    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # schema
    root = str(uuid.uuid4())
    child = child_run_id(root, "toolu_" + uuid.uuid4().hex[:8])
    t0 = datetime.now(timezone.utc) - timedelta(minutes=30)
    r1, r2, r3, rc = (str(uuid.uuid4()) for _ in range(4))
    tracked = json.dumps({"error_tracked": True})
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("INSERT INTO cc_runs (run_id, title, started_at, ended_at, requests, retries) "
                     "VALUES (%s, 'main', %s, %s, 3, 1)", (root, t0, t0 + timedelta(minutes=5)))
        conn.execute("""INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, title, started_at, ended_at, requests)
                        VALUES (%s, %s, 'toolu_Z', 'sub task', %s, %s, 1)""",
                     (child, root, t0 + timedelta(seconds=20), t0 + timedelta(seconds=50)))
        for rid, run_id, turn, s in ((r1, root, 1, 0), (r2, root, 1, 10), (r3, root, 2, 120), (rc, child, 1, 21)):
            conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, cache_read_tokens,
                            cache_write_tokens, output_tokens, request_id, run_id, turn_seq)
                            VALUES (%s, 'claude-opus-5-5', 10, 100, 0, 5, %s, %s, %s)""",
                         (t0 + timedelta(seconds=s), rid, run_id, turn))
        conn.execute("""INSERT INTO cc_trace_steps (request_id, run_id, turn_seq, seq, component, action, detail,
                        created_at) VALUES (%s, %s, 1, 1, 'usage_record', 'applied', %s::jsonb, %s)""",
                     (r2, root, json.dumps({"retry": True}), t0 + timedelta(seconds=10)))
        # Bash: 100, 200, ..., 1000 ms (one failed); Read: older rows without error tracking
        for i in range(10):
            conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, turn_seq, kind, name,
                            metadata, task_completed, error_patterns)
                            VALUES (%s, 'h-test', %s, %s, %s, 1, 'tool', 'Bash', %s::jsonb, %s, %s)""",
                         (str(uuid.uuid4()), t0 + timedelta(seconds=1 + i),
                          t0 + timedelta(seconds=1 + i, milliseconds=100 * (i + 1)), root,
                          # the failed call predates the marker: task_completed alone makes it tracked
                          tracked if i != 3 else "{}", i != 3,
                          ["tool returned an error"] if i == 3 else None))
        for i in range(2):
            conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, kind, name)
                            VALUES (%s, 'h-test', %s, %s, %s, 'tool', 'Read')""",
                         (str(uuid.uuid4()), t0 + timedelta(seconds=125 + i), t0 + timedelta(seconds=125.5 + i), root))
        conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, turn_seq, kind, name,
                        metadata, task_completed) VALUES (%s, 'h-test', %s, %s, %s, 1, 'agent', 'explorer', %s::jsonb,
                        false)""", (str(uuid.uuid4()), t0 + timedelta(seconds=19), t0 + timedelta(seconds=52), root,
                                    json.dumps({"tool_use_id": "toolu_Z", "error_tracked": True})))
        conn.commit()
    db = _DashboardDB(POSTGRES_DSN)
    try:
        d = db.query_run_health(root)
        assert db.query_run_health(str(uuid.uuid4())) is None
    finally:
        db._pool.close()
    json.dumps(d)
    bash, read = d["tools"]
    assert (bash["name"], bash["calls"], bash["errors"], bash["error_tracked"]) == ("Bash", 10, 1, True)
    assert bash["p50_ms"] == pytest.approx(550.0) and bash["p95_ms"] == pytest.approx(955.0)
    assert bash["max_ms"] == pytest.approx(1000.0) and bash["error_rate"] == pytest.approx(0.1)
    assert len(bash["slowest"]) == 10 and bash["slowest"][0]["duration_ms"] == pytest.approx(1000.0)
    assert (read["name"], read["error_tracked"], read["error_rate"]) == ("Read", False, None)
    assert bash["tracked_calls"] == 10 and d["failure_data"] == "partial"
    by = {t["turn_seq"]: t for t in d["turns"]}
    assert by[1]["reasons"] == ["tool_error", "retry"] and by[1]["retries"] == 1
    assert by[2]["tool_calls"] == 2 and not by[2]["wrong"]
    agents = {a["run_id"]: a for a in d["agents"]}
    assert agents[child]["status"] == "failed"  # its agent span ended with task_completed = false
    assert agents[root]["status"] == "ok" and agents[root]["tool_calls"] == 12 and agents[root]["tool_errors"] == 1


def test_health_agents_list_the_main_agent_first_then_subagents_newest_first():
    kids = [run(CHILD, RUN, "Early", 10, 20), run(CHILD2, RUN, "Late", 300, 320)]
    d = build_health(run(), kids, [req("r1", 1, 0)], [], [], [])
    assert [a["run_id"] for a in d["agents"]] == [RUN, CHILD2, CHILD]
