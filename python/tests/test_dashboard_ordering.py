"""Newest-first ordering of the dashboard's time-based lists (runs, turns, requests, subagents), against Postgres.

The hierarchy stays: sessions (main id) -> turns -> requests / subagents / tool calls. Every level lists newest first;
explicit sort parameters still work."""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
NOW = datetime.now(timezone.utc).replace(microsecond=0)


def _at(minutes_ago):
    return NOW - timedelta(minutes=minutes_ago)


def _seed():
    """Three sessions (old started first, last active last) with known times; the middle one has 3 turns and two
    subagents spawned in different turns. Returns the ids."""
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # applies the schema
    ids = {k: str(uuid.uuid4()) for k in ("old", "mid", "new", "sub_a", "sub_b")}
    tag = uuid.uuid4().hex[:6]
    with psycopg.connect(POSTGRES_DSN) as conn:
        def run(key, started, ended, title, parent=None, tool="", cost=0.0, misses=0, comp=0):
            conn.execute("""INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, title, started_at, ended_at, turns,
                            requests, cost_usd, cache_misses, compression_tokens_saved, client)
                            VALUES (%s, %s, %s, %s, %s, %s, 3, 3, %s, %s, %s, %s)""",
                         (ids[key], ids[parent] if parent else None, tool, f"{title} {tag}", started, ended,
                          cost, misses, comp, "ord" + tag))
        # started order: old, mid, new; last activity order: mid (still going), new, old
        # rankings: cost old 5 > new 3 > mid 2.5 (with its subagents); duration mid > new > old;
        # cache misses old 9 > new 4 > mid 1; compression old 100 > new 50 > mid 10
        run("old", _at(300), _at(280), "old session", cost=5, misses=9, comp=100)
        run("mid", _at(200), _at(1), "mid session", cost=0.5, misses=1, comp=10)
        run("new", _at(100), _at(50), "new session", cost=3, misses=4, comp=50)
        run("sub_a", _at(190), _at(185), "sub a", "mid", "toolu_a", cost=1)
        run("sub_b", _at(150), _at(140), "sub b", "mid", "toolu_b", cost=1)
        for key, turn, minutes, rid in (("mid", 1, 200, "r1"), ("mid", 1, 195, "r2"), ("sub_a", 1, 190, "ra"),
                                        ("mid", 2, 160, "r3"), ("sub_b", 2, 150, "rb"), ("mid", 3, 30, "r4")):
            conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, cache_read_tokens,
                            cache_write_tokens, output_tokens, request_id, run_id, turn_seq)
                            VALUES (%s, 'claude-opus-5-5', 10, 100, 0, 5, %s, %s, %s)""",
                         (_at(minutes), str(uuid.uuid5(uuid.NAMESPACE_URL, f"{tag}{rid}")), ids[key], turn))
        # The cost sort ranks the figure shown, which is computed from the priced usage rows (the stored cc_runs.cost_usd
        # is not used): old and new each get one request, priced so that cost old > new > mid.
        for key, tokens, rid in (("old", 2_000_000, "uo"), ("new", 1_000_000, "un")):
            conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, cache_read_tokens,
                            cache_write_tokens, output_tokens, request_id, run_id, turn_seq)
                            VALUES (%s, 'claude-opus-5-5', %s, 0, 0, 5, %s, %s, 1)""",
                         (_at(290 if key == "old" else 60), tokens, str(uuid.uuid5(uuid.NAMESPACE_URL, f"{tag}{rid}")), ids[key]))
        conn.commit()
    return ids, tag


@requires_postgres
def test_runs_list_is_newest_activity_first_and_explicit_sorts_still_work():
    from context_compiler.dashboard.server import _DashboardDB
    ids, tag = _seed()
    db = _DashboardDB(POSTGRES_DSN)
    try:
        since = NOW - timedelta(days=2)

        client = "ord" + tag  # only this test's sessions, whatever else the shared database holds

        def listed(sort):
            return [r["run_id"] for r in db.query_runs(since, 1000, sort, client)]
        assert listed("recent") == [ids["mid"], ids["new"], ids["old"]]  # last activity, newest first
        assert listed("started") == [ids["new"], ids["mid"], ids["old"]]  # start time, newest first
        # explicit ranking sorts keep their own order
        assert listed("cost") == [ids["old"], ids["new"], ids["mid"]]
        assert listed("duration") == [ids["mid"], ids["new"], ids["old"]]
        assert listed("misses") == [ids["old"], ids["new"], ids["mid"]]
        assert listed("compression") == [ids["old"], ids["new"], ids["mid"]]
    finally:
        db._pool.close()


@requires_postgres
def test_run_turns_children_requests_timeline_and_health_are_newest_first():
    from context_compiler.dashboard.server import _DashboardDB
    ids, tag = _seed()
    db = _DashboardDB(POSTGRES_DSN)
    try:
        rid = lambda k: str(uuid.uuid5(uuid.NAMESPACE_URL, f"{tag}{k}"))  # noqa: E731
        d = db.query_run(ids["mid"])
        # each subagent knows the turn that spawned it (its first request's turn)
        assert {c["run_id"]: c["first_turn"] for c in d["children"]} == {ids["sub_a"]: 1, ids["sub_b"]: 2}
        assert [t["turn_seq"] for t in d["turns"]] == [3, 2, 1]  # the latest turn first
        assert [c["run_id"] for c in d["children"]] == [ids["sub_b"], ids["sub_a"]]  # newest subagent first
        reqs = db.query_run_requests(ids["mid"])["requests"]
        assert [r["request_id"] for r in reqs] == [rid("r4"), rid("rb"), rid("r3"), rid("ra"), rid("r2"), rid("r1")]
        assert [r["request_id"] for r in db.query_run_requests(ids["mid"], turn=1)["requests"]] == [
            rid("ra"), rid("r2"), rid("r1")]
        tl = db.query_run_timeline(ids["mid"])
        assert [t["turn_seq"] for t in tl["turns"]] == [3, 2, 1]
        turn2 = next(t for t in tl["turns"] if t["turn_seq"] == 2)
        # a subagent's request stays inside the turn that spawned it, newest first
        assert [e["request_id"] for e in turn2["events"] if e["kind"] == "request"] == [rid("rb"), rid("r3")]
        assert [t["turn_seq"] for t in db.query_run_health(ids["mid"])["turns"]] == [3, 2, 1]
        agents = db.query_run_agents(ids["mid"])["agents"]
        assert [a["run_id"] for a in agents] == [ids["mid"], ids["sub_b"], ids["sub_a"]]  # main, then newest first
    finally:
        db._pool.close()


@requires_postgres
def test_a_subagents_first_turn_does_not_depend_on_the_capped_request_window(monkeypatch):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.server import _DashboardDB
    ids, tag = _seed()
    monkeypatch.setattr(server, "RUN_AGGREGATE_ROWS", 2)  # only the newest 2 requests are aggregated
    monkeypatch.setattr(server, "TIMELINE_ROWS", 2)
    db = _DashboardDB(POSTGRES_DSN)
    try:
        d = db.query_run(ids["mid"])
        assert d["truncated"] is True
        assert {c["run_id"]: c["first_turn"] for c in d["children"]} == {ids["sub_a"]: 1, ids["sub_b"]: 2}
        tl = db.query_run_timeline(ids["mid"])
        turn1 = next(t for t in tl["turns"] if t["turn_seq"] == 1)
        assert any(e.get("child_run_id") == ids["sub_a"] for e in turn1["events"])
    finally:
        db._pool.close()


def test_breakpoint_events_endpoint_is_newest_first(monkeypatch):
    from fastapi.testclient import TestClient
    from context_compiler.breakpoints import BreakpointManager
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token

    monkeypatch.setattr(server, "_get_db", lambda dsn: None)
    app = server.create_app("")
    c = TestClient(app)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    assert c.post("/api/breakpoints/configure", json={"conditions": []}).status_code == 200
    mgr = app.state.breakpoint_manager()
    assert isinstance(mgr, BreakpointManager)
    mgr._event_log.extend({"n": n} for n in (1, 2, 3))
    assert [e["n"] for e in c.get("/api/breakpoints/events").json()] == [3, 2, 1]


@requires_postgres
def test_capped_reads_keep_the_newest_rows_in_every_source(monkeypatch):
    """A run with more rows than the cap in each source (usage, trace steps, tool spans, prompts): /timeline and
    /requests keep the latest turns, drop the oldest, and say so."""
    import psycopg
    from context_compiler.dashboard import server
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.runs import RunContext
    from context_compiler.trace import TraceRecorder

    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    root, tag = str(uuid.uuid4()), uuid.uuid4().hex[:8]
    turns = 8
    reqs, spans, hashes = {}, {}, {}
    try:
        with psycopg.connect(POSTGRES_DSN) as conn:
            conn.execute("INSERT INTO cc_runs (run_id, title, started_at, ended_at, client) VALUES (%s, %s, %s, %s, %s)",
                         (root, "cap run " + tag, _at(100), _at(1), "cap" + tag))
            for turn in range(1, turns + 1):
                rec = TraceRecorder(agent_id="cap-test", model="claude-opus-5-5")
                rec.link(conversation_id="c", run=RunContext(root, None, "", "", turn, True, True, ""))
                rec.step("provider_policy", "applied", "x", detail={"model": "claude-opus-5-5"})
                rec.step("forward", "passed", "x")
                sink.emit_trace_steps(rec.rows())
                assert sink.flush(10.0)
                reqs[turn] = rec.request_id
                conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, cache_read_tokens,
                                cache_write_tokens, output_tokens, request_id, run_id, turn_seq)
                                VALUES (%s, 'claude-opus-5-5', 10, 100, 0, 5, %s, %s, %s)""",
                             (_at(90 - turn), rec.request_id, root, turn))
                spans[turn] = str(uuid.uuid4())
                conn.execute("""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, turn_seq, kind, name,
                                metadata, total_input_tokens) VALUES (%s, 'cap-test', %s, %s, %s, %s, 'tool', 'Bash', '{}'::jsonb, 1)""",
                             (spans[turn], _at(90 - turn), _at(90 - turn) + timedelta(seconds=1), root, turn))
                hashes[turn] = f"{tag}{turn:02d}"
                conn.execute("INSERT INTO cc_prompt_versions (hash, kind, text) VALUES (%s, 'user', %s) ON CONFLICT DO NOTHING",
                             (hashes[turn], f"prompt of turn {turn}"))
                conn.execute("""INSERT INTO cc_prompt_usage (span_id, hash, kind, run_id, turn_seq)
                                VALUES (%s, %s, 'user', %s, %s)""", (str(uuid.uuid4()), hashes[turn], root, turn))
            conn.commit()
        monkeypatch.setattr(server, "TIMELINE_ROWS", 3)
        monkeypatch.setattr(server, "RUN_REQUEST_ROWS", 3)
        db = _DashboardDB(POSTGRES_DSN)
        try:
            rq = db.query_run_requests(root)
            assert rq["truncated"] is True
            assert [r["request_id"] for r in rq["requests"]] == [reqs[8], reqs[7], reqs[6]]  # newest first, oldest dropped
            tl = db.query_run_timeline(root)
            assert tl["truncated"] is True
            # Every turn is listed (its cost and request count are uncapped totals, so the turns add up to the
            # run); only the newest events are kept, so the older turns list none.
            assert [t["turn_seq"] for t in tl["turns"]] == [8, 7, 6, 5, 4, 3, 2, 1]
            assert [bool(t["events"]) for t in tl["turns"]] == [True] * 3 + [False] * 5
            assert all(t["requests"] == 1 and t["cost_usd"] > 0 for t in tl["turns"])
            assert rq["usage_rows"] == 3 and rq["usage_total"] == 8 and rq["totals"]["requests"] == 8
            latest = tl["turns"][0]
            assert latest["title"] == "prompt of turn 8"
            ids = {e.get("request_id") or e.get("span_id") for e in latest["events"]}
            assert {reqs[8], spans[8]} <= ids
            everything = {e.get("request_id") or e.get("span_id") for t in tl["turns"] for e in t["events"]}
            assert reqs[1] not in everything and spans[1] not in everything
            health = db.query_run_health(root)
            assert health["truncated"] is True and [t["turn_seq"] for t in health["turns"]] == [8, 7, 6]
        finally:
            db._pool.close()
    finally:
        sink.close()


@requires_postgres
def test_query_run_reads_miss_causes_with_its_own_20000_row_cap(monkeypatch):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.server import _DashboardDB
    assert server.RUN_AGGREGATE_ROWS == 20000 and server.RUN_AGGREGATE_ROWS != server.RUN_REQUEST_ROWS
    ids, _ = _seed()
    db = _DashboardDB(POSTGRES_DSN)
    seen = []
    real = server.RUN_USAGE_SQL
    try:
        class Spy:
            def __init__(self, conn):
                self.conn = conn

            def execute(self, sql, params=None):
                # The totals are uncapped (grouped in SQL); only the own calls read for miss causes are capped.
                if sql is real or (isinstance(sql, str) and server.RUN_OWN_CALLS_SQL in sql):
                    seen.append(params["limit"])
                return self.conn.execute(sql, params)

            def __getattr__(self, n):
                return getattr(self.conn, n)
        orig = db._pool.connection

        import contextlib

        @contextlib.contextmanager
        def conn():
            with orig() as c:
                yield Spy(c)
        monkeypatch.setattr(db._pool, "connection", conn)
        db.query_run(ids["mid"])
        assert seen == [20000]
    finally:
        db._pool.close()
