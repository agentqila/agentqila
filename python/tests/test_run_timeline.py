"""Run timeline: events of a run and its subagent runs grouped by turn (pure builder, API, Postgres)."""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from context_compiler.run_timeline import build_timeline

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
CHILD = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
CHILD2 = "1a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
T0 = datetime(2026, 10, 11, 10, 0, 0, tzinfo=timezone.utc)


def at(s):
    return T0 + timedelta(seconds=s)


def run(rid=RUN, parent=None, title="Fix the flaky test", start=0, end=600, **kw):
    return {"run_id": rid, "parent_run_id": parent, "tool_use_id": kw.pop("tool_use_id", ""), "title": title,
            "started_at": at(start).isoformat(), "ended_at": at(end).isoformat(), "cost_usd": kw.pop("cost", 0.5),
            "requests": kw.pop("requests", 3), **kw}


def req(rid, turn, s, run_id=RUN, **kw):
    return {"request_id": rid, "run_id": run_id, "turn_seq": turn, "created_at": at(s).isoformat(),
            "model": "claude-opus-5-5", "traced": True, "has_usage": True, "input_tokens": 10,
            "cache_read_tokens": 100, "cache_write_tokens": 0, "cache_write_1h_tokens": 0, "output_tokens": 5,
            "cost_usd": 0.01, "miss": False, "warned": False, "blocked": False, "error": False, **kw}


def span(sid, kind, name, s, e, turn=None, run_id=RUN, calls=1, tin=50, tout=20, done=None, errors=None, tid=None,
         prompt=None):
    return (sid, run_id, turn, kind, name, at(s), at(e) if e is not None else None, calls, tin, tout, done, errors, tid,
            prompt)


def test_events_are_grouped_by_turn_newest_first_with_titles():
    d = build_timeline(
        run(), [],
        [req("r1", 1, 0), req("r2", 1, 30), req("r3", 2, 100)],
        [span("s-run1", "run", "run", 0, 60, turn=1), span("s1", "tool", "Bash", 10, 25, turn=1),
         span("s2", "tool", "Read", 110, 111, turn=2)],
        {2: "now <system-reminder>x</system-reminder>  add   a test with key " "sk-ant-" "api03-" + "A" * 40},
    )
    assert [t["turn_seq"] for t in d["turns"]] == [2, 1]  # the latest turn first
    t2, t1 = d["turns"]
    # inside a turn the newest event is first: r2 (30s), tool (10s), r1 (0s)
    assert [e.get("request_id") or e.get("span_id") for e in t1["events"]] == ["r2", "s1", "r1"]
    assert t1["title"] == "Fix the flaky test" and t1["run_span_id"] == "s-run1"
    assert "sk-ant-" not in t2["title"] and t2["title"].startswith("now add a test") and len(t2["title"]) <= 200
    tool = t1["events"][1]
    assert (tool["name"], tool["span_id"], tool["status"], tool["duration_ms"], tool["input_tokens"]) == (
        "Bash", "s1", "unknown", 15000.0, 50)  # no error status recorded: not a success
    assert tool["tracked"] is False
    assert d["truncated"] is False and d["events_total"] == 5


def test_rows_without_turn_are_placed_by_time_or_in_the_unknown_group():
    d = build_timeline(run(), [], [req("r0", 0, -5), req("r1", 1, 0), req("r3", 2, 100)],
                       [span("old-a", "tool", "Grep", 50, 51), span("old-b", "tool", "Glob", 150, 151),
                        span("old-c", "tool", "Ls", -50, -49)], {})
    by = {t["turn_seq"]: [e.get("span_id") or e.get("request_id") for e in t["events"]] for t in d["turns"]}
    assert by == {0: ["r0", "old-c"], 1: ["old-a", "r1"], 2: ["old-b", "r3"]}  # newest first
    placed = {e.get("span_id"): e["placed"] for t in d["turns"] for e in t["events"] if e.get("span_id")}
    assert placed == {"old-a": "time", "old-b": "time", "old-c": "time"}
    # no turn boundaries at all: everything in the unknown group
    d2 = build_timeline(run(), [], [], [span("x", "tool", "Bash", 5, 6)], {})
    assert [t["turn_seq"] for t in d2["turns"]] == [0] and d2["turns"][0]["events"][0]["span_id"] == "x"


def test_agent_spans_link_their_subagent_run_by_tool_use_id_then_by_time():
    children = [run(CHILD, RUN, "Investigate X", 12, 40, tool_use_id="toolu_A", cost=0.2),
                run(CHILD2, RUN, "Review Y", 205, 230, tool_use_id="toolu_B", cost=0.1)]
    reqs = [req("r1", 1, 0), req("c1", 1, 13, run_id=CHILD), req("r2", 2, 200), req("c2", 2, 206, run_id=CHILD2)]
    spans = [span("a1", "agent", "explorer", 11, 45, turn=1, tid="toolu_A"),
             span("a2", "agent", "reviewer", 204, 231)]  # older row: no tool_use_id, no turn
    d = build_timeline(run(), children, reqs, spans, {})
    agents = [e for t in d["turns"] for e in t["events"] if e["kind"] == "agent"]
    assert [(e["span_id"], e["child_run_id"], e["child_title"]) for e in agents] == [
        ("a2", CHILD2, "Review Y"), ("a1", CHILD, "Investigate X")]  # newest first
    # linked children are not repeated as separate subagent events
    assert not [e for t in d["turns"] for e in t["events"] if e["kind"] == "subagent"]
    # child requests are labelled with their agent
    c1 = next(e for t in d["turns"] for e in t["events"] if e.get("request_id") == "c1")
    assert c1["run_id"] == CHILD and c1["agent"] == "Investigate X"


def test_unlinked_children_become_subagent_events_in_their_turn():
    children = [run(CHILD, RUN, "Investigate X", 12, 40, cost=0.2, requests=4)]
    d = build_timeline(run(), children, [req("r1", 1, 0), req("c1", 1, 13, run_id=CHILD)], [], {})
    (sub,) = [e for e in d["turns"][0]["events"] if e["kind"] == "subagent"]
    assert (sub["child_run_id"], sub["title"], sub["cost_usd"], sub["duration_ms"]) == (CHILD, "Investigate X", 0.2,
                                                                                         28000.0)


def test_status_open_and_error_and_cap():
    spans = [span("o", "tool", "Bash", 1, None, turn=1), span("e", "tool", "Bash", 2, 3, turn=1,
                                                              errors=["exit 1: " "AKIA" "ABCDEFGHIJKLMNOP"])]
    d = build_timeline(run(), [], [req("r1", 1, 0)], spans, {})
    st = {e["span_id"]: e for e in d["turns"][0]["events"] if e.get("span_id")}
    assert st["o"]["status"] == "open" and st["o"]["duration_ms"] is None
    assert st["e"]["status"] == "error" and "AKIA" "ABCDEFGHIJKLMNOP" not in st["e"]["error"]
    many = [span(f"s{i}", "tool", "Bash", i, i + 1, turn=1) for i in range(30)]
    d2 = build_timeline(run(), [], [req("r1", 1, 0)], many, {}, cap=10)
    assert d2["truncated"] is True and sum(len(t["events"]) for t in d2["turns"]) == 10
    assert d2["events_total"] == 31
    # truncating keeps the NEWEST events: the request at 0s and the earliest tool calls are cut
    kept = [e.get("span_id") for t in d2["turns"] for e in t["events"]]
    assert sorted(kept, key=lambda s: int(s[1:])) == [f"s{i}" for i in range(20, 30)]
    assert build_timeline(run(), [], [], [], {}, truncated=True)["truncated"] is True


def test_output_is_json_serialisable_and_turn_totals():
    d = build_timeline(run(), [], [req("r1", 1, 0, cost_usd=0.25), req("r2", 1, 5, cost_usd=0.5)], [], {})
    json.dumps(d)
    t = d["turns"][0]
    assert t["requests"] == 2 and abs(t["cost_usd"] - 0.75) < 1e-9
    assert t["started_at"] == at(0).isoformat() and t["ended_at"] == at(5).isoformat()


def test_agent_span_from_issue_time_links_the_child_run_inside_it():
    """Realistic timing: the span starts when the model issued the Task call and ends at its result; the
    child run (no tool_use_id recorded on the older span) starts and ends inside it."""
    children = [run(CHILD, RUN, "Investigate X", 10.4, 43.0)]
    spans = [span("a1", "agent", "explorer", 10.0, 43.5, turn=1)]
    d = build_timeline(run(), children, [req("r1", 1, 0), req("c1", 1, 10.5, run_id=CHILD)], spans, {})
    (agent,) = [e for e in d["turns"][0]["events"] if e["kind"] == "agent"]
    assert agent["child_run_id"] == CHILD and agent["duration_ms"] == 33500.0
    kinds = [e["kind"] for e in d["turns"][0]["events"]]
    assert kinds == ["request", "agent", "request"]  # the agent precedes its child's first request


def test_tool_error_status_from_the_recorded_flag():
    d = build_timeline(run(), [], [req("r1", 1, 0)],
                       [span("e", "tool", "Bash", 1, 2, turn=1, done=False, errors=["tool returned an error"]),
                        span("k", "tool", "Read", 3, 4, turn=1, done=True)], {})
    st = {e["span_id"]: (e["status"], e["error"]) for e in d["turns"][0]["events"] if e.get("span_id")}
    assert st == {"e": ("error", "tool returned an error"), "k": ("ok", "")}  # task_completed recorded either way


def test_turn_titles_fall_back_to_the_legacy_run_span_prompt():
    spans = [span("run1", "run", "run", 0, 50, turn=1, prompt="first prompt text"),
             span("run2", "run", "run", 100, 150, turn=2, prompt="second  prompt " "AKIA" "ABCDEFGHIJKLMNOP")]
    reqs = [req("r1", 1, 0), req("r2", 2, 100)]
    d = build_timeline(run(title=""), [], reqs, spans, {})
    assert [t["title"] for t in d["turns"]] == ["second prompt [REDACTED:aws]", "first prompt text"]  # latest turn first
    d2 = build_timeline(run(title=""), [], reqs, spans, {2: "scored prompt"})
    assert d2["turns"][0]["title"] == "scored prompt"
    assert d["classic_span_id"] == "run1"


# ── API (fake DB) ───────────────────────────────────────────

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


class FakeDB:
    def reap_stale_spans(self, *a, **k):
        return 0

    def query_run_timeline(self, run_id, order="desc"):
        self.last_order = order
        return None if run_id != RUN else {"run_id": RUN, "turns": [], "truncated": False, "events_total": 0}


def _client(monkeypatch, db, auth=True):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    if auth:
        c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_timeline_endpoint(monkeypatch):
    c = _client(monkeypatch, FakeDB())
    assert c.get(f"/api/runs/{RUN}/timeline").json()["run_id"] == RUN
    assert c.get(f"/api/runs/{RUN.upper()}/timeline").json()["run_id"] == RUN
    assert c.get(f"/api/runs/{CHILD}/timeline").status_code == 404
    for bad in ("x", RUN.replace("-", ""), RUN + "0", "{" + RUN + "}"):
        assert c.get(f"/api/runs/{bad}/timeline").status_code == 400
    assert _client(monkeypatch, FakeDB(), auth=False).get(f"/api/runs/{RUN}/timeline").status_code == 401
    assert _client(monkeypatch, None).get(f"/api/runs/{RUN}/timeline").status_code == 503


def test_timeline_query_failure_is_503_without_leaking(monkeypatch):
    db = FakeDB()

    def boom(*a, **k):
        raise RuntimeError("connection to " "postgresql://" "u:hunter2@h failed")
    db.query_run_timeline = boom
    r = _client(monkeypatch, db).get(f"/api/runs/{RUN}/timeline")
    assert r.status_code == 503 and r.json() == {"error": "run query failed"} and "hunter2" not in r.text


# ── Postgres (insert-only, unique ids) ──────────────────────

@requires_postgres
def test_timeline_against_postgres():
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.runs import child_run_id

    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # schema
    root = str(uuid.uuid4())
    child = child_run_id(root, "toolu_" + uuid.uuid4().hex[:8])
    t0 = datetime.now(timezone.utc) - timedelta(minutes=30)
    s_tool, s_agent, s_old, s_run = (str(uuid.uuid4()) for _ in range(4))
    r1, r2, rc = (str(uuid.uuid4()) for _ in range(3))
    phash = uuid.uuid4().hex[:16]
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("INSERT INTO cc_runs (run_id, title, started_at, ended_at) VALUES (%s, 'first prompt', %s, %s)",
                     (root, t0, t0 + timedelta(minutes=5)))
        conn.execute("""INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, title, started_at, ended_at)
                        VALUES (%s, %s, 'toolu_Z', 'sub task', %s, %s)""",
                     (child, root, t0 + timedelta(seconds=20), t0 + timedelta(seconds=50)))
        for rid, run_id, turn, s in ((r1, root, 1, 0), (r2, root, 2, 120), (rc, child, 1, 21)):
            conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, cache_read_tokens,
                            cache_write_tokens, output_tokens, request_id, run_id, turn_seq)
                            VALUES (%s, 'claude-opus-5-5', 10, 100, 0, 5, %s, %s, %s)""",
                         (t0 + timedelta(seconds=s), rid, run_id, turn))
        meta = json.dumps({"tool_use_id": "toolu_Z"})
        for sid, run_id, turn, kind, name, s, e, m in (
                (s_run, root, 1, "run", "run", 0, 100, "{}"), (s_tool, root, 1, "tool", "Bash", 5, 9, "{}"),
                (s_agent, root, 1, "agent", "explorer", 19, 52, meta), (s_old, root, None, "tool", "Read", 125, 126, "{}")):
            conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, turn_seq, kind, name,
                            metadata, total_input_tokens) VALUES (%s, 'tl-test', %s, %s, %s, %s, %s, %s, %s::jsonb, 42)""",
                         (sid, t0 + timedelta(seconds=s), t0 + timedelta(seconds=e), run_id, turn, kind, name, m))
        conn.execute("""INSERT INTO cc_prompt_versions (hash, kind, text) VALUES (%s, 'user', 'ship  it now')
                        ON CONFLICT DO NOTHING""", (phash,))
        conn.execute("""INSERT INTO cc_prompt_usage (span_id, hash, kind, run_id, turn_seq)
                        VALUES (%s, %s, 'user', %s, 2)""", (str(uuid.uuid4()), phash, root))
        conn.commit()
    db = _DashboardDB(POSTGRES_DSN)
    try:
        d = db.query_run_timeline(root)
        assert db.query_run_timeline(str(uuid.uuid4())) is None
    finally:
        db._pool.close()
    json.dumps(d)
    t2, t1 = d["turns"]  # the latest turn first
    assert (t1["turn_seq"], t1["title"], t1["run_span_id"]) == (1, "first prompt", s_run)
    assert (t2["turn_seq"], t2["title"]) == (2, "ship it now")
    k1 = [(e["kind"], e.get("span_id") or e.get("request_id")) for e in t1["events"]]
    assert k1 == [("request", rc), ("agent", s_agent), ("tool", s_tool), ("request", r1)]  # newest first
    agent = t1["events"][1]
    assert agent["child_run_id"] == child and agent["input_tokens"] == 42
    assert [(e["kind"], e.get("span_id") or e.get("request_id"), e["placed"]) for e in t2["events"]] == [
        ("tool", s_old, "time"), ("request", r2, "turn")]


@requires_postgres
def test_failed_tool_shows_as_error_end_to_end():
    """Tracker -> interceptor -> PostgresSink -> cc_spans -> timeline: a tool_result with is_error=True
    is an error event; its span starts at the issue time and carries the turn and run."""
    import sys
    from pathlib import Path
    import psycopg
    from context_compiler import ContextInterceptor
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.interceptor import _set_current_run
    from context_compiler.metrics.postgres import PostgresSink

    demo = Path(__file__).resolve().parent.parent.parent / "proxy"
    if str(demo) not in sys.path:
        sys.path.insert(0, str(demo))
    from cc_runs import RunTracker

    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    rid = str(uuid.uuid4())
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("INSERT INTO cc_runs (run_id, title) VALUES (%s, 'e2e')", (rid,))
        conn.commit()
    cc = ContextInterceptor(agent_id="tl-e2e", metrics_sink=sink)
    tr = RunTracker(cc)
    first = [{"role": "user", "content": "run the tests " + rid}]
    _set_current_run(rid, 1)
    try:
        tr.begin(first)
        tr.mark_issued([{"type": "tool_use", "id": "toolu_F", "name": "Bash", "input": {}},
                        {"type": "tool_use", "id": "toolu_G", "name": "Read", "input": {}}])
        time.sleep(0.3)
        msgs = first + [{"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_F", "name": "Bash", "input": {}},
                                                          {"type": "tool_use", "id": "toolu_G", "name": "Read", "input": {}}]},
                        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_F", "content": "x"},
                                                     {"type": "tool_result", "tool_use_id": "toolu_G", "content": "y"}]}]
        arrived = time.time()
        tr.begin(msgs)
        tr.finish_result("toolu_F", is_error=True)
        tr.finish_result("toolu_G", is_error=False)
    finally:
        _set_current_run(None, None)
    assert sink.flush(10.0)
    sink.close()
    db = _DashboardDB(POSTGRES_DSN)
    try:
        d = db.query_run_timeline(rid)
    finally:
        db._pool.close()
    (t1,) = d["turns"]
    tools = {e["name"]: e for e in t1["events"] if e["kind"] == "tool"}
    assert tools["Bash"]["status"] == "error" and tools["Read"]["status"] == "ok"
    assert all(e["placed"] == "turn" for e in tools.values())
    start = datetime.fromisoformat(tools["Bash"]["time"]).timestamp()
    assert start < arrived - 0.2 and tools["Bash"]["duration_ms"] >= 250  # issue time -> result
    assert t1["title"] == "run the tests " + rid and d["classic_span_id"] == t1["run_span_id"]
