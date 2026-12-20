"""Agent map: the run's agent tree with per-agent stats, status and live flag (builder, API, Postgres)."""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from context_compiler.run_agents import RUNNING_WINDOW_S, build_agent_map

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
A = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
B = "1a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
C = "2a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
SIDE = "3a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
T0 = datetime(2026, 10, 11, 10, 0, 0, tzinfo=timezone.utc)


def at(s):
    return T0 + timedelta(seconds=s)


def run(rid=RUN, parent=None, title="Fix the flaky test", start=0, end=600, **kw):
    base = {"run_id": rid, "parent_run_id": parent, "tool_use_id": "", "title": title, "agent_name": "",
            "agent_type": "", "started_at": at(start).isoformat(), "ended_at": at(end).isoformat(),
            "duration_s": float(end - start), "cost_usd": 0.5, "requests": 3, "input_tokens": 10,
            "cache_read_tokens": 100, "cache_write_tokens": 20, "cache_write_1h_tokens": 0, "output_tokens": 5,
            "cache_misses": 0, "warned": 0, "blocked": 0, "errors": 0, "retries": 0, "model": "claude-opus-5-5"}
    base.update(kw)
    return base


def span(sid, kind, name, s, e, run_id=RUN, done=None, errors=None, tid=None, tracked=False):
    return (sid, run_id, 1, kind, name, at(s), at(e) if e is not None else None, 1, 0, 0, done, errors, tid, None,
            "true" if tracked else None)


def family():
    children = [run(A, RUN, "You are a reviewer. Read the long prompt...", 10, 100, tool_use_id="toolu_A",
                    agent_name="Review report", agent_type="code-reviewer", cost_usd=0.2, cache_misses=1),
                run(B, RUN, "Investigate the flaky test", 20, 90, tool_use_id="toolu_B", cost_usd=0.9),
                run(C, RUN, "Nested helper", 30, 60, tool_use_id="toolu_C", agent_name="Helper", blocked=1),
                run(SIDE, RUN, "quota check", 5, 6)]
    spans = [span("agA", "agent", "Task", 9, 101, tid="toolu_A", done=True, tracked=True),
             span("agB", "agent", "Task", 19, 91, tid="toolu_B"),
             span("agC", "agent", "Task", 29, 61, run_id=B, tid="toolu_C", done=True, tracked=True),
             span("a1", "tool", "Bash", 11, 12, run_id=A, done=False, errors=["boom"], tracked=True),
             span("a2", "tool", "Read", 13, 14, run_id=A, done=True, tracked=True),
             span("b1", "tool", "Read", 21, 22, run_id=B),  # untracked: error status unknown
             span("m1", "tool", "Bash", 1, 2, done=True, tracked=True)]
    return run(), children, spans


def test_tree_names_stats_and_nesting():
    root, children, spans = family()
    d = build_agent_map(root, children, spans, now=at(3600))
    a = {x["run_id"]: x for x in d["agents"]}
    assert d["run_id"] == RUN and d["agents"][0]["run_id"] == RUN
    assert a[RUN]["kind"] == "main" and a[RUN]["parent_id"] is None and a[RUN]["depth"] == 0
    assert (a[A]["name"], a[A]["agent_type"], a[A]["named"]) == ("Review report", "code-reviewer", True)
    assert (a[B]["name"], a[B]["named"]) == ("Investigate the flaky test", False)  # title fallback
    # C was spawned by B's Task call: a sub-branch of B
    assert (a[C]["parent_id"], a[C]["depth"]) == (B, 2) and (a[B]["parent_id"], a[B]["depth"]) == (RUN, 1)
    assert a[SIDE]["kind"] == "side" and a[A]["kind"] == "subagent"
    # The kinds stay apart: total input (10 + 100 + 20) and output (5), never one summed "tokens" figure.
    assert "tokens" not in a[A]
    assert (a[A]["total_input_tokens"], a[A]["output_tokens"], a[A]["cache_write_1h_tokens"]) == (130, 5, 0)
    assert a[A]["cost_usd"] == 0.2 and a[A]["duration_s"] == 90.0
    assert (a[A]["tool_calls"], a[A]["tool_errors"], a[A]["error_data"]) == (2, 1, "tracked")
    assert (a[B]["tool_calls"], a[B]["tool_errors"], a[B]["error_data"]) == (1, 0, "not_recorded")
    assert a[RUN]["error_data"] == "tracked"
    assert a[SIDE]["tool_calls"] == 0 and a[SIDE]["error_data"] == "none"
    assert a[A]["children"] == [] and a[B]["children"] == [C] and set(a[RUN]["children"]) == {A, B, SIDE}
    json.dumps(d)


def test_status_dots_failed_warn_done_and_counts():
    root, children, spans = family()
    d = build_agent_map(root, children, spans, now=at(3600))
    a = {x["run_id"]: x for x in d["agents"]}
    assert a[C]["dot"] == "failed" and a[C]["status"] == "failed"  # blocked (the Health tab's rule)
    assert a[A]["dot"] == "warn" and a[A]["status"] == "ok"        # recovered error, but a cache miss
    assert a[B]["dot"] == "done" and a[B]["status"] == "unknown"
    assert not any(x["running"] for x in d["agents"])
    assert d["counts"] == {"agents": 5, "running": 0, "failed": 1, "warn": 1, "done": 3}
    retried = build_agent_map(run(retries=2), [], [], now=at(3600))
    assert retried["agents"][0]["dot"] == "warn"


def test_running_agents_are_recent_and_propagate_to_their_parents():
    root, children, spans = family()
    now = at(100 + RUNNING_WINDOW_S - 1)   # A's last activity (ended_at 100) is within the window
    early = {**root, "ended_at": at(50).isoformat()}
    d = build_agent_map(early, children, spans, now=now)
    a = {x["run_id"]: x for x in d["agents"]}
    assert a[A]["running"] and a[A]["dot"] == "running"
    assert a[RUN]["running"]          # waiting on a running subagent
    assert not a[B]["running"] and not a[C]["running"]
    assert d["counts"]["running"] == 2
    # an open tool call that started recently keeps an agent running
    open_span = span("b9", "tool", "Bash", 200, None, run_id=B)
    d2 = build_agent_map(early, children, spans + [open_span], now=at(230))
    assert {x["run_id"]: x["running"] for x in d2["agents"]}[B] is True
    stale = build_agent_map(early, children, spans + [open_span], now=at(5000))
    assert not any(x["running"] for x in stale["agents"])


def test_parent_cycles_and_unknown_spawners_fall_back_to_the_root():
    children = [run(A, RUN, tool_use_id="toolu_A"), run(B, RUN, tool_use_id="toolu_B")]
    spans = [span("x", "agent", "Task", 1, 2, run_id=B, tid="toolu_A"),
             span("y", "agent", "Task", 1, 2, run_id=A, tid="toolu_B")]
    d = build_agent_map(run(), children, spans, now=at(9999))
    parents = {x["run_id"]: x["parent_id"] for x in d["agents"]}
    assert RUN in (parents[A], parents[B])  # the cycle is broken at the root
    d = build_agent_map(run(), [run(A, RUN, tool_use_id="toolu_A")],
                        [span("x", "agent", "Task", 1, 2, run_id="9" * 8 + RUN[8:], tid="toolu_A")], now=at(9999))
    assert {x["run_id"]: x["parent_id"] for x in d["agents"]}[A] == RUN


def test_two_hundred_agents_build_quickly():
    import time
    kids = [run(str(uuid.UUID(int=i + 1)), RUN, f"agent {i}", i, i + 5, tool_use_id=f"toolu_{i}") for i in range(200)]
    spans = [span(f"s{i}", "agent", "Task", i, i + 6, tid=f"toolu_{i}") for i in range(200)]
    spans += [span(f"t{i}", "tool", "Bash", i + 1, i + 2, run_id=kids[i]["run_id"]) for i in range(200)]
    t = time.perf_counter()
    d = build_agent_map(run(), kids, spans, now=at(99999))
    assert time.perf_counter() - t < 1.0 and len(d["agents"]) == 201


# ── API (fake DB) ───────────────────────────────────────────

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


class FakeDB:
    def reap_stale_spans(self, *a, **k):
        return 0

    def query_run_agents(self, run_id):
        return None if run_id != RUN else {"run_id": RUN, "agents": [], "counts": {}, "truncated": False}


def _client(monkeypatch, db, auth=True):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    if auth:
        c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_agents_endpoint(monkeypatch):
    c = _client(monkeypatch, FakeDB())
    assert c.get(f"/api/runs/{RUN}/agents").json()["run_id"] == RUN
    assert c.get(f"/api/runs/{RUN.upper()}/agents").json()["run_id"] == RUN
    assert c.get(f"/api/runs/{A}/agents").status_code == 404
    for bad in ("x", RUN.replace("-", ""), RUN + "0", "{" + RUN + "}"):
        assert c.get(f"/api/runs/{bad}/agents").status_code == 400
    assert _client(monkeypatch, FakeDB(), auth=False).get(f"/api/runs/{RUN}/agents").status_code == 401
    assert _client(monkeypatch, None).get(f"/api/runs/{RUN}/agents").status_code == 503


def test_agents_query_failure_is_503_without_leaking(monkeypatch):
    db = FakeDB()

    def boom(*a, **k):
        raise RuntimeError("connection to " "postgresql://" "u:hunter2@h failed")
    db.query_run_agents = boom
    r = _client(monkeypatch, db).get(f"/api/runs/{RUN}/agents")
    assert r.status_code == 503 and r.json() == {"error": "run query failed"} and "hunter2" not in r.text


# ── Postgres (insert-only, unique ids) ──────────────────────

@requires_postgres
def test_agents_against_postgres():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.runs import child_run_id

    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # schema
    root = str(uuid.uuid4())
    tid = "toolu_" + uuid.uuid4().hex[:8]
    child = child_run_id(root, tid)
    now = datetime.now(timezone.utc)
    t0 = now - timedelta(minutes=30)
    tracked = json.dumps({"error_tracked": True})
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("INSERT INTO cc_runs (run_id, title, started_at, ended_at, requests) VALUES (%s, 'main', %s, %s, 3)",
                     (root, t0, now - timedelta(seconds=5)))
        conn.execute("""INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, title, agent_name, agent_type,
                        started_at, ended_at, requests, cost_usd, output_tokens)
                        VALUES (%s, %s, %s, 'long prompt', 'Review report', 'code-reviewer', %s, %s, 2, 0.4, 70)""",
                     (child, root, tid, t0 + timedelta(seconds=20), t0 + timedelta(seconds=50)))
        # the agent map's tokens and cost come from the usage rows (the cc_runs figures above are a cache)
        conn.execute("""INSERT INTO cc_llm_usage (created_at, agent_id, model, input_tokens, cache_read_tokens,
                        cache_write_tokens, output_tokens, run_id, turn_seq)
                        VALUES (%s, 'm-test', 'claude-opus-5-5', 10, 0, 0, 70, %s, 1)""",
                     (t0 + timedelta(seconds=40), child))
        conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, kind, name, metadata,
                        task_completed) VALUES (%s, 'm-test', %s, %s, %s, 'tool', 'Bash', %s::jsonb, false)""",
                     (str(uuid.uuid4()), t0 + timedelta(seconds=30), t0 + timedelta(seconds=31), child, tracked))
        conn.commit()
    db = _DashboardDB(POSTGRES_DSN)
    try:
        d = db.query_run_agents(root)
        assert db.query_run_agents(str(uuid.uuid4())) is None
        detail = db.query_run(root)
    finally:
        db._pool.close()
    json.dumps(d)
    a = {x["run_id"]: x for x in d["agents"]}
    assert a[root]["running"] and a[root]["dot"] == "running"
    assert (a[child]["name"], a[child]["agent_type"], a[child]["output_tokens"]) == ("Review report", "code-reviewer", 70)
    assert a[child]["dot"] == "failed" and a[child]["tool_errors"] == 1 and a[child]["parent_id"] == root
    assert detail["children"][0]["agent_name"] == "Review report"


@requires_postgres
def test_agents_are_exact_beyond_the_span_cap():
    """> 5000 tool spans in a family: counts, last-call status, nesting and liveness come from per-run SQL
    aggregates and agent spans, not from a capped span list."""
    import psycopg
    from context_compiler.dashboard.server import TIMELINE_ROWS, _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.runs import child_run_id

    PostgresSink(POSTGRES_DSN, pool_size=1).close()
    root = str(uuid.uuid4())
    t1, t2 = "toolu_" + uuid.uuid4().hex[:8], "toolu_" + uuid.uuid4().hex[:8]
    busy, nested = child_run_id(root, t1), child_run_id(root, t2)
    now = datetime.now(timezone.utc)
    t0 = now - timedelta(hours=2)
    n = TIMELINE_ROWS + 1500
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("INSERT INTO cc_runs (run_id, title, started_at, ended_at) VALUES (%s, 'main', %s, %s)",
                     (root, t0, t0 + timedelta(minutes=30)))
        for rid, tid in ((busy, t1), (nested, t2)):
            conn.execute("""INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, title, started_at, ended_at)
                            VALUES (%s, %s, %s, 'sub', %s, %s)""", (rid, root, tid, t0, t0 + timedelta(minutes=30)))
        # busy: n tracked tool calls, the last one failed
        conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, kind, name, metadata,
                        task_completed)
                        SELECT gen_random_uuid(), 'cap-test', %(t0)s + make_interval(secs => g),
                               %(t0)s + make_interval(secs => g + 0.5), %(rid)s, 'tool', 'Bash',
                               '{"error_tracked": true}'::jsonb, g < %(n)s
                        FROM generate_series(1, %(n)s) AS g""", {"t0": t0, "rid": busy, "n": n})
        # busy spawns nested late (after every tool span); nested has a recent open tool call
        conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, kind, name, metadata,
                        task_completed) VALUES (%s, 'cap-test', %s, %s, %s, 'agent', 'Task', %s::jsonb, true)""",
                     (str(uuid.uuid4()), t0 + timedelta(seconds=n + 10), t0 + timedelta(seconds=n + 20), busy,
                      json.dumps({"tool_use_id": t2, "error_tracked": True})))
        conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, run_id, kind, name)
                        VALUES (%s, 'cap-test', %s, %s, 'tool', 'Bash')""",
                     (str(uuid.uuid4()), now - timedelta(minutes=3), nested))
        conn.commit()
    db = _DashboardDB(POSTGRES_DSN)
    try:
        d = db.query_run_agents(root)
    finally:
        db._pool.close()
    a = {x["run_id"]: x for x in d["agents"]}
    assert (a[busy]["tool_calls"], a[busy]["tool_errors"], a[busy]["tracked_tool_calls"]) == (n, 1, n)
    assert a[busy]["status"] == "failed" and a[busy]["error_data"] == "tracked"
    assert a[nested]["parent_id"] == busy and a[nested]["depth"] == 2
    assert a[nested]["running"] and a[busy]["running"] and a[root]["running"]
    assert d["truncated"] is False
