"""Rule preview: recorded calls replayed through a separate engine with only the draft rule on (rule_replay), its
bounds (time budget, sample cap), the single-flight cache, and the database loader (guard_replay.load_recorded,
throwaway Postgres)."""
from __future__ import annotations

import os
import threading
import time
import uuid

import pytest

from context_compiler import rule_replay
from context_compiler.rule_replay import FlightCache, PreviewBusy, PreviewService, preview, preview_rules

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
T = 1_790_000_000.0


def _call(root, t, run=None, turn=1, cr=20_000_000, model="claude-opus-5-5"):
    return {"time": t, "run_id": run or root, "root_run_id": root, "conv": root, "turn_seq": turn, "model": model,
            "body_bytes": 400_000, "request_id": f"r{t}", "client": "claude_code", "starts_turn": True,
            "usage": {"input_tokens": 10, "output_tokens": 50, "cache_read_input_tokens": cr,
                      "cache_creation_input_tokens": 0}}


def _data(sessions=3, calls=4, titles=True):
    roots = [str(uuid.UUID(int=i + 1)) for i in range(sessions)]
    cs = [_call(r, T + i * 60 + j, turn=j + 1) for i, r in enumerate(roots) for j in range(calls)]
    return {"calls": cs, "tool_events": [], "titles": {r: f"session {i}" for i, r in enumerate(roots)} if titles else {},
            "runs": sessions, "truncated": False}


SPEND = {"id": "spend-1", "name": "Spend over $1", "on": "before_request", "scope": "session",
         "when": {"metric": "session.cost_usd", "op": ">", "value": 1}, "then": [{"action": "warn"}]}


def test_preview_counts_the_draft_rule_only_with_samples_and_titles():
    out = preview({**SPEND, "enabled": False}, _data())  # a disabled draft is still previewed
    assert out["would_fire_count"] == 3 * 3  # each call after a session's first is over $1 ($4 per call)
    assert out["sessions"] == 3 and len(out["samples"]) == 3
    s = out["samples"][0]
    assert s["title"].startswith("session ") and s["count"] == 3 and s["first_at"] >= T
    assert out["truncated"] is False and out["runs_replayed"] == 3 and out["window_days"] == 7 and out["limits"]


def test_builtins_are_off_during_a_preview():
    rules = preview_rules(SPEND)
    assert [r["id"] for r in rules if r.get("enabled", True)] == ["spend-1"]
    # a session far over the built-in $20 warning: the built-in does not fire, the draft is all that counts
    big = {"calls": [_call("a" * 8 + "-0000-4000-8000-" + "0" * 12, T + i, cr=200_000_000) for i in range(3)],
           "tool_events": [], "titles": {}, "runs": 1, "truncated": False}
    never = {**SPEND, "id": "never", "when": {"metric": "session.cost_usd", "op": ">", "value": 1e9}}
    assert preview(never, big)["would_fire_count"] == 0
    # a built-in draft replaces its built-in and runs alone
    b = {**[r for r in rules if r["id"] == "builtin.session_usd"][0], "enabled": True}
    b["when"] = {**b["when"], "value": 1.0}
    assert preview(b, big)["would_fire_count"] >= 1


def test_samples_are_capped_and_ordered_by_count():
    d = _data(sessions=8, calls=2)
    d["calls"] += [_call(d["calls"][0]["root_run_id"], T + 5000 + i, turn=10 + i) for i in range(5)]
    out = preview(SPEND, d)
    assert out["sessions"] == 8 and len(out["samples"]) == rule_replay.SAMPLES
    assert out["samples"][0]["root_run_id"] == d["calls"][0]["root_run_id"]


def test_the_time_budget_truncates():
    ticks = iter(range(10_000))
    out = preview(SPEND, _data(sessions=5, calls=20), budget_s=3, clock=lambda: float(next(ticks)))
    assert out["truncated"] is True and out["events_replayed"] < 100
    assert preview(SPEND, {**_data(), "truncated": True})["truncated"] is True  # the load was cut short


def test_shadow_counts_and_tick_rules_replay():
    out = preview({**SPEND, "mode": "shadow"}, _data())
    assert out["would_fire_count"] == 9
    idle = {"id": "idle", "on": "tick", "scope": "session", "once": True,
            "when": {"metric": "session.idle_s", "op": ">", "value": 120}, "then": [{"action": "warn"}]}
    d = _data(sessions=1, calls=2)
    d["calls"].append(_call(d["calls"][0]["root_run_id"], T + 3600, turn=9))
    out = preview(idle, d)
    assert out["would_fire_count"] == 1 and out["samples"][0]["root_run_id"] == d["calls"][0]["root_run_id"]


def test_flight_cache_single_flight_ttl_and_failures():
    now = [0.0]
    c = FlightCache(ttl=10, max_entries=2, clock=lambda: now[0])
    calls, gate = [], threading.Event()

    def slow():
        calls.append(1)
        gate.wait(5)
        return "v"
    out = []
    ts = [threading.Thread(target=lambda: out.append(c.get("k", slow))) for _ in range(4)]
    for t in ts:
        t.start()
    time.sleep(0.2)
    gate.set()
    for t in ts:
        t.join(5)
    assert len(calls) == 1 and sorted(o[1] for o in out) == [False, True, True, True]
    assert c.get("k", slow) == ("v", True)
    now[0] = 11
    assert c.get("k", lambda: "w") == ("w", False)  # expired
    c.get("a", lambda: 1)
    c.get("b", lambda: 2)
    assert len(c._data) == 2  # LRU bound
    with pytest.raises(RuntimeError):
        c.get("x", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    assert c.get("x", lambda: 3) == (3, False)  # a failure is not cached


def test_flight_cache_waiter_gives_up():
    c = FlightCache()
    gate = threading.Event()
    t = threading.Thread(target=lambda: c.get("k", lambda: gate.wait(5)))
    t.start()
    time.sleep(0.1)
    with pytest.raises(PreviewBusy):
        c.get("k", lambda: 1, wait_s=0.1)
    gate.set()
    t.join(5)


def test_service_loads_once_and_caches_per_rule():
    loads = []

    def load(since, n, deadline):
        loads.append((since, n))
        assert deadline - time.monotonic() <= rule_replay.BUDGET_S  # the load gets the preview's own budget
        return _data()
    svc = PreviewService(load, wall=lambda: T + 86400)
    a = svc.run(SPEND)
    assert a["cached"] is False and a["would_fire_count"] == 9 and "budget_cut" not in a
    assert svc.run(dict(reversed(list(SPEND.items()))))["cached"] is True  # same rule, other key order
    assert svc.run({**SPEND, "name": "other"})["cached"] is False
    assert len(loads) == 1 and loads[0] == (T + 86400 - 7 * 86400, rule_replay.MAX_RUNS)


def test_a_result_cut_short_by_the_time_budget_is_not_cached_but_a_data_truncated_one_is():
    now = [0.0]
    svc = PreviewService(lambda s, n, d: (now.__setitem__(0, now[0] + 31.0), _data())[1], clock=lambda: now[0])
    out = svc.run(SPEND)  # the load used up the 30 s budget: nothing replayed
    assert out["truncated"] is True and out["would_fire_count"] == 0 and out["cached"] is False
    assert svc.run(SPEND)["cached"] is False  # not served from the cache
    svc2 = PreviewService(lambda s, n, d: {**_data(), "truncated": True})
    assert svc2.run(SPEND)["truncated"] is True and svc2.run(SPEND)["cached"] is True  # cut by the row cap: kept


def test_a_load_past_its_deadline_is_a_timeout_and_nothing_is_cached():
    calls = []

    def slow(since, n, deadline):
        calls.append(1)
        raise TimeoutError("statement cancelled")
    svc = PreviewService(slow)
    for _ in range(2):
        with pytest.raises(rule_replay.PreviewTimeout):
            svc.run(SPEND)
    assert len(calls) == 2


def test_busy_slots_answer_at_once_instead_of_queueing(monkeypatch):
    gate, started = threading.Event(), threading.Event()

    def load(since, n, deadline):
        started.set()
        gate.wait(10)
        return _data()
    svc = PreviewService(load)
    outcomes = []

    def run(rule):
        try:
            outcomes.append(svc.run(rule)["would_fire_count"])
        except PreviewBusy:  # the second waits on the first's data flight longer than WAIT_S
            outcomes.append("busy")
    threads = [threading.Thread(target=run, args=({**SPEND, "id": f"r{i}"},)) for i in range(2)]
    for t in threads:
        t.start()
    assert started.wait(5)
    time.sleep(0.2)  # both slots taken (one loading, one waiting on the data flight up to WAIT_S)
    t0 = time.monotonic()
    with pytest.raises(PreviewBusy):
        svc.run({**SPEND, "id": "third"})
    assert time.monotonic() - t0 < rule_replay.WAIT_S + 1.0
    gate.set()
    for t in threads:
        t.join(10)
    assert sorted(outcomes, key=str) == [9, "busy"]


@requires_postgres
def test_load_recorded_reads_sessions_usage_and_tool_spans():
    import psycopg
    from context_compiler.guard_replay import load_recorded
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(POSTGRES_DSN, pool_size=1).close()
    root, child, old = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    span = str(uuid.uuid4())
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("INSERT INTO cc_runs (run_id, title, client, started_at, ended_at) VALUES (%s, 'preview me', "
                     "'claude_code', NOW() - interval '1 hour', NOW()), "
                     "(%s, 'old', '', NOW() - interval '30 days', NOW() - interval '29 days')", (root, old))
        conn.execute("INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, agent_type, started_at) "
                     "VALUES (%s, %s, 't', 'Explore', NOW())", (child, root))
        for rid, turn, ago in ((root, 1, "50 minutes"), (root, 1, "49 minutes"), (child, 1, "40 minutes"),
                               (old, 1, "29 days")):
            conn.execute("""INSERT INTO cc_llm_usage (created_at, agent_id, model, input_tokens, output_tokens,
                            cache_read_tokens, cache_write_tokens, cache_write_1h_tokens, run_id, turn_seq,
                            request_bytes_sent) VALUES (NOW() - %s::interval, 'a', 'claude-opus-5-5', 10, 5, 100,
                            40, 30, %s, %s, 1000)""", (ago, rid, turn))
        conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, kind, name, run_id,
                        task_completed, metadata) VALUES (%s, 'a', NOW() - interval '45 minutes',
                        NOW() - interval '44 minutes', 'tool', 'Bash', %s, false, '{"tool_use_id": "toolu_9"}')""",
                     (span, child))
        conn.commit()
        d = load_recorded(conn, time.time() - 7 * 86400, 200)
        conn.rollback()
    calls = [c for c in d["calls"] if c["root_run_id"] == root]
    assert d["titles"][root] == "preview me" and old not in d["titles"]
    assert [c["starts_turn"] for c in calls] == [True, False, True]
    assert calls[2]["run_id"] == child and calls[2]["subagent_type"] == "Explore" and calls[2]["client"] == "claude_code"
    assert calls[0]["usage"]["cache_creation"] == {"ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 30}
    ev = [e for e in d["tool_events"] if e["run_id"] == child]
    assert [(e["kind"], e["id"], e["is_error"]) for e in ev] == [("tool_call", "toolu_9", None),
                                                                ("tool_result", "toolu_9", True)]
    assert ev[0]["root_run_id"] == root
    small = None
    with psycopg.connect(POSTGRES_DSN) as conn:
        small = load_recorded(conn, time.time() - 7 * 86400, 1)
    assert small["runs"] == 1 and (small["truncated"] or len(d["titles"]) == 1)


@requires_postgres
def test_load_recorded_statements_end_by_the_deadline():
    import psycopg
    from context_compiler.guard_replay import LoadTimeout, load_recorded
    with psycopg.connect(POSTGRES_DSN) as conn:
        with pytest.raises(LoadTimeout):
            load_recorded(conn, time.time() - 86400, 5, deadline=time.monotonic() + 0.01)
        conn.rollback()
        load_recorded(conn, time.time() - 86400, 5, deadline=time.monotonic() + 4)
        ms = conn.execute("SELECT current_setting('statement_timeout')").fetchone()[0]
        conn.rollback()
    assert ms.endswith("ms") and 0 < int(ms[:-2]) <= 4000 or ms.endswith("s") and 0 < int(ms[:-1]) <= 4
