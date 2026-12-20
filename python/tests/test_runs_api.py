"""Run endpoints (fake DB) and their SQL (live Postgres, insert-only)."""
from __future__ import annotations

import os
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler.llm_usage import cost_of, cost_parts  # noqa: E402

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
CHILD = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
REQ = "5b0c6f3e-8a51-4c1e-9d4e-0f6f0d1b2c3a"
SPAN = "11111111-2222-4333-8444-555555555555"


def _run(run_id=RUN, parent=None, **kw):
    d = {"run_id": run_id, "parent_run_id": parent, "tool_use_id": "", "session_id": "", "client": "claude_code",
         "provider": "anthropic", "title": "Fix the flaky test", "cwd": "", "model": "claude-opus-5-5",
         "started_at": "2026-10-10T10:00:00+00:00", "ended_at": "2026-10-10T10:30:00+00:00", "duration_s": 1800.0,
         "requests": 12, "turns": 3, "input_tokens": 100, "cache_read_tokens": 90000, "cache_write_tokens": 5000,
         "cache_write_1h_tokens": 0, "output_tokens": 2000, "cost_usd": 1.25, "cache_misses": 1,
         "miss_cost_usd": 0.2, "warned": 1, "blocked": 0, "errors": 0}
    d.update(kw)
    return d


class FakeDB:
    def __init__(self):
        self.calls = []

    def reap_stale_spans(self, *a, **k):
        return 0

    def alert_job_connection(self):  # create_app registers the alert job with it (never started in local mode)
        raise RuntimeError("no database")

    def query_runs(self, since, limit, sort, client, origin=""):
        self.last_origin = origin
        self.calls.append(("runs", since, limit, sort, client))
        return [{**_run(), "subagents": 1, "total_cost_usd": 1.5, "total_cache_misses": 1, "total_warnings": 1}]

    def query_run(self, run_id):
        if run_id != RUN:
            return None
        return {"run": {**_run(), "subagents": 1, "total_cost_usd": 1.5},
                "children": [_run(CHILD, RUN, tool_use_id="toolu_A", title="Investigate X")],
                "turns": [{"turn_seq": 1, "started_at": "2026-10-10T10:00:00+00:00",
                           "ended_at": "2026-10-10T10:05:00+00:00", "requests": 4, "cost_usd": 0.5, "agents": 2}],
                "cost_split": {"input": 0.1, "cache_read": 0.4, "cache_write": 0.6, "output": 0.4},
                "cache_health": {"status": "ok", "misses": 1}, "truncated": False}

    def query_run_requests(self, run_id, turn=None, agent="", can_view_content=False):
        self.calls.append(("requests", run_id, turn, agent))
        return None if run_id != RUN else {"requests": [{"request_id": REQ, "run_id": RUN, "turn_seq": 1}],
                                           "truncated": False}

    def query_run_context(self, run_id, request_id=None):
        self.calls.append(("context", run_id, request_id))
        return None if run_id != RUN else {"run_id": RUN, "request_id": request_id}

    def query_run_quality(self, run_id, can_view_content=False):
        return None if run_id != RUN else {"run_id": RUN, "prompts": {}, "ask_first": [], "evaluations": {}}

    def run_for_span(self, span_id):
        return {"run_id": RUN, "turn_seq": 3} if span_id == SPAN else None


def _client(monkeypatch, db, auth=True):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""))
    if auth:
        c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


@pytest.fixture
def db():
    return FakeDB()


@pytest.fixture
def client(db, monkeypatch):
    return _client(monkeypatch, db)


def test_cost_parts_sum_to_cost():
    parts = cost_parts("claude-opus-5-5", 10, 20, 300, 400, 100)
    assert abs(sum(parts.values()) - cost_of("claude-opus-5-5", 10, 20, 300, 400, 100)["cost"]) < 1e-12


def test_list_runs_defaults_to_a_week_and_recent(client, db):
    d = client.get("/api/runs").json()
    assert d["runs"][0]["run_id"] == RUN
    _, since, limit, sort, cl = db.calls[-1]
    assert (limit, sort, cl) == (100, "recent", "")
    assert timedelta(days=6, hours=23) < datetime.now(timezone.utc) - since < timedelta(days=7, minutes=1)
    client.get("/api/runs?sort=cost&limit=5&client=claude_code&since=2026-10-01T00:00:00Z")
    assert db.calls[-1][2:] == (5, "cost", "claude_code")


@pytest.mark.parametrize("q", ["sort=bogus", "since=yesterday", "limit=0", "limit=5000"])
def test_list_runs_bad_input_is_4xx(client, q):
    assert 400 <= client.get(f"/api/runs?{q}").status_code < 500


def test_get_run_and_unknown_run(client):
    d = client.get(f"/api/runs/{RUN}").json()
    assert d["run"]["run_id"] == RUN and d["children"][0]["tool_use_id"] == "toolu_A"
    assert client.get(f"/api/runs/{CHILD}").status_code == 404


@pytest.mark.parametrize("bad", ["x", "{" + RUN + "}", RUN.replace("-", ""), RUN + "0"])
def test_noncanonical_run_ids_are_400(client, bad):
    for tail in ("", "/requests", "/context", "/quality"):
        assert client.get(f"/api/runs/{bad}{tail}").status_code == 400


def test_requests_filters(client, db):
    assert client.get(f"/api/runs/{RUN}/requests?turn=2&agent={CHILD}").json()["requests"]
    assert db.calls[-1] == ("requests", RUN, 2, CHILD)
    assert client.get(f"/api/runs/{RUN}/requests?agent=nope").status_code == 400
    assert client.get(f"/api/runs/{RUN}/requests?turn=-1").status_code == 422
    assert client.get(f"/api/runs/{CHILD}/requests").status_code == 404


def test_context_quality_and_by_span(client, db):
    d = client.get(f"/api/runs/{RUN}/context").json()
    assert d["run_id"] == RUN and d["request_id"] is None and d["can_view_content"] is True  # the admin key
    assert client.get(f"/api/runs/{RUN}/context?request_id={REQ.upper()}").json()["request_id"] == REQ.lower()
    assert client.get(f"/api/runs/{RUN}/context?request_id=nope").status_code == 400
    assert client.get(f"/api/runs/{CHILD}/context").status_code == 404
    assert client.get(f"/api/runs/{RUN}/quality").json()["run_id"] == RUN
    assert client.get(f"/api/runs/{CHILD}/quality").status_code == 404
    assert client.get(f"/api/runs/by-span/{SPAN}").json() == {"run_id": RUN, "turn_seq": 3}
    assert client.get(f"/api/runs/by-span/{RUN}").status_code == 404
    assert client.get("/api/runs/by-span/x").status_code == 400


def test_runs_require_auth(db, monkeypatch):
    assert _client(monkeypatch, db, auth=False).get("/api/runs").status_code == 401


def test_no_database_is_503(monkeypatch):
    c = _client(monkeypatch, None)
    for p in ("/api/runs", f"/api/runs/{RUN}", f"/api/runs/{RUN}/requests", f"/api/runs/{RUN}/context",
              f"/api/runs/{RUN}/quality", f"/api/runs/by-span/{SPAN}"):
        assert c.get(p).status_code == 503


def test_query_errors_are_503_without_leaking(monkeypatch, db):
    def boom(*a, **k):
        raise RuntimeError("connection to " "postgresql://" "u:hunter2@h failed")

    for name in ("query_runs", "query_run", "query_run_requests", "query_run_context", "query_run_quality",
                 "run_for_span"):
        setattr(db, name, boom)
    c = _client(monkeypatch, db)
    for p in ("/api/runs", f"/api/runs/{RUN}", f"/api/runs/{RUN}/requests", f"/api/runs/{RUN}/context",
              f"/api/runs/{RUN}/quality", f"/api/runs/by-span/{SPAN}"):
        r = c.get(p)
        assert r.status_code == 503 and "hunter2" not in r.text


def _delta(run_id, **kw):
    now = time.time()
    d = {"run_id": run_id, "parent_run_id": None, "tool_use_id": "", "session_id": "", "client": "claude_code",
         "provider": "anthropic", "title": "api test", "model": "claude-opus-5-5", "started_at": now - 60,
         "ended_at": now, "requests": 1, "turns": 1, "input_tokens": 10, "cache_read_tokens": 100,
         "cache_write_tokens": 50, "cache_write_1h_tokens": 0, "output_tokens": 5, "cost_usd": 0.01,
         "cache_misses": 0, "miss_cost_usd": 0.0, "warned": 0, "blocked": 0, "errors": 0}
    d.update(kw)
    return d


@requires_postgres
def test_run_queries_against_postgres():
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.llm_usage import usage_row
    from context_compiler.metrics.base import TelemetryPacket
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.runs import RunContext, child_run_id
    from context_compiler.trace import TraceRecorder

    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    root = str(uuid.uuid4())
    tool = "toolu_" + uuid.uuid4().hex[:8]
    child = child_run_id(root, tool)
    span = str(uuid.uuid4())
    try:
        sink.emit_run(_delta(root))
        sink.emit_run(_delta(child, parent_run_id=root, tool_use_id=tool, turns=1, cost_usd=0.02))
        reqs = {}
        for rid, warned in ((root, True), (child, False)):
            t = TraceRecorder(agent_id="test-runs-api", model="claude-opus-5-5")
            t.link(conversation_id="c", run=RunContext(rid, None, "", "", 1, True, True, ""))
            t.step("provider_policy", "applied", "anthropic+claude_code", detail={"model": "claude-opus-5-5"})
            t.step("forward", "warned" if warned else "passed", "x")
            sink.emit_trace_steps(t.rows())
            sink.emit_llm_usage({**usage_row("claude-opus-5-5", {"input_tokens": 10, "cache_read_input_tokens": 100,
                                                                 "cache_creation_input_tokens": 50,
                                                                 "output_tokens": 5}),
                                 "run_id": rid, "turn_seq": 1, "request_id": t.request_id})
            reqs[rid] = t.request_id
        sink.emit(TelemetryPacket(agent_id="test-runs-api", source_type="tool", source_name="Bash",
                                  input_tokens=100, output_tokens=20, run_id=root, turn_seq=1))
        sink.emit_span({"span_id": span, "agent_id": "t", "environment": "dev", "start_time": time.time(),
                        "is_start": True, "name": "run", "kind": "run", "conversation_id": "c", "run_id": child,
                        "turn_seq": 2})
        assert sink.flush(10.0)
        db = _DashboardDB(POSTGRES_DSN)
        since = datetime.now(timezone.utc) - timedelta(hours=1)
        listed = {r["run_id"]: r for r in db.query_runs(since, 1000, "recent", "")}
        assert root in listed and child not in listed and listed[root]["subagents"] == 1
        # from the usage rows (one per run), not the stored deltas (0.01 + 0.02)
        row = cost_of("claude-opus-5-5", 10, 5, 100, 50)["cost"]
        assert abs(listed[root]["total_cost_usd"] - 2 * row) < 1e-9
        d = db.query_run(root)
        assert [c["run_id"] for c in d["children"]] == [child] and d["turns"][0]["agents"] == 2
        assert abs(sum(d["cost_split"].values()) - 2 * cost_of("claude-opus-5-5", 10, 5, 100, 50)["cost"]) < 1e-9
        r = db.query_run_requests(root)["requests"]
        assert {x["request_id"] for x in r} == set(reqs.values())
        assert next(x for x in r if x["request_id"] == reqs[root])["warned"]
        assert [x["run_id"] for x in db.query_run_requests(root, agent=child)["requests"]] == [child]
        assert db.query_run_requests(root, turn=2)["requests"] == []
        assert db.query_run_context(root)["distinct"]["content"] == 100
        assert db.query_run_quality(root)["evaluations"]["count"] == 0
        tr = db.query_trace_request(reqs[child])
        assert (tr["run_id"], tr["turn_seq"], tr["root_run_id"]) == (child, 1, root)
        assert db.run_for_span(span) == {"run_id": root, "turn_seq": 2}
        # the run's own first legacy run span (the span above belongs to the child run)
        assert db.query_run(child)["classic_span_id"] == span and d["classic_span_id"] is None
        assert db.query_run(str(uuid.uuid4())) is None
    finally:
        sink.close()


def test_dashboard_db_read_only_skips_schema_and_sets_session_option(monkeypatch):
    import psycopg_pool
    from context_compiler.dashboard import server

    made = []

    class Pool:
        def __init__(self, dsn, **kw):
            made.append(kw)

        def connection(self):
            raise AssertionError("read-only start must not touch the schema")

    monkeypatch.setattr(psycopg_pool, "ConnectionPool", Pool)
    server._DashboardDB("postgresql://" "localhost/x", read_only=True)
    assert made[0]["kwargs"] == {"options": "-c jit=off -c default_transaction_read_only=on"}


def test_dashboard_start_applies_run_tables_never_index_builds(monkeypatch):
    import psycopg_pool
    from context_compiler.dashboard import server
    from context_compiler.runs import RUN_TABLES_SQL

    sql = []

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, q, *a):
            sql.append(q)
            return self

        def fetchone(self):
            return None

        def commit(self):
            pass

    class Pool:
        def __init__(self, dsn, **kw):
            pass

        def connection(self):
            return Conn()

    monkeypatch.setattr(psycopg_pool, "ConnectionPool", Pool)
    server._DashboardDB("postgresql://" "localhost/x")
    assert RUN_TABLES_SQL in sql
    assert not any("CONCURRENTLY" in q for q in sql)


def test_get_db_read_only_env(monkeypatch):
    from context_compiler.dashboard import server
    seen = []
    monkeypatch.setattr(server, "_DashboardDB", lambda dsn, read_only=False, users=None: seen.append(read_only) or object())
    monkeypatch.setenv("CC_DASHBOARD_READ_ONLY", "1")
    assert server._get_db("postgresql://" "localhost/x") is not None
    monkeypatch.delenv("CC_DASHBOARD_READ_ONLY")
    server._get_db("postgresql://" "localhost/x")
    assert seen == [True, False]


def test_get_db_does_not_log_exception_text(monkeypatch, caplog):
    from context_compiler.dashboard import server

    def boom(dsn, read_only=False, users=None):
        raise RuntimeError("connection to " "postgresql://" "u:hunter2@h failed")

    monkeypatch.setattr(server, "_DashboardDB", boom)
    with caplog.at_level("WARNING"):
        assert server._get_db("postgresql://" "u:hunter2@h") is None
    assert "hunter2" not in caplog.text


@requires_postgres
def test_read_only_db_refuses_writes():
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # schema
    db = _DashboardDB(POSTGRES_DSN, read_only=True)
    with pytest.raises(Exception):
        with db._pool.connection() as conn:
            conn.execute("CREATE TABLE cc_t6_read_only_probe (x int)")
    assert db.query_run(str(uuid.uuid4())) is None


def test_dataset_run_endpoint_uses_dataset_query(monkeypatch, db):
    # The dataset-run lookup was renamed query_dataset_run so query_run can mean a cc_runs run.
    db.query_dataset_run = lambda run_id: {"id": run_id, "status": "complete"}
    c = _client(monkeypatch, db)
    # These routes enforce UUID identifiers. Exercise the lookup, rather than its validation error.
    response = c.get(f"/api/datasets/{RUN}/runs/{CHILD}")
    assert response.status_code == 200
    assert response.json() == {"id": CHILD, "status": "complete"}
    assert c.get("/api/datasets/d1/runs/r1").status_code == 404


def test_duration_sort_has_a_stable_tiebreak():
    from context_compiler.dashboard.server import RUN_SORTS
    assert all(v.endswith(", r.started_at DESC") for k, v in RUN_SORTS.items() if k != "started")


def test_trace_request_query_failure_is_503_with_fixed_message(monkeypatch, db):
    def boom(*a, **k):
        raise RuntimeError("connection to " "postgresql://" "u:hunter2@h failed")

    db.query_trace_request = boom
    r = _client(monkeypatch, db).get(f"/api/trace/request/{REQ}")
    assert r.status_code == 503 and r.json() == {"error": "trace query failed"} and "hunter2" not in r.text


def test_trace_request_root_lookup_failure_falls_back_to_run_id():
    from contextlib import contextmanager
    from context_compiler.dashboard.server import _DashboardDB

    now = datetime.now(timezone.utc)
    step = (1, "forward", "passed", "", 0, 0, 1.0, {}, now, "c", None, "a", uuid.UUID(CHILD), 2)

    class Res:
        def __init__(self, rows):
            self.rows = rows

        def fetchall(self):
            return self.rows

        def fetchone(self):
            return self.rows[0] if self.rows else None

    class Conn:
        @contextmanager
        def transaction(self):
            yield

        def execute(self, q, *a):
            if "FROM cc_runs" in q:
                raise RuntimeError("lock timeout")
            return Res([step] if "FROM cc_trace_steps" in q else [])

    class Pool:
        @contextmanager
        def connection(self):
            yield Conn()

    db = object.__new__(_DashboardDB)
    db._pool = Pool()
    d = db.query_trace_request(REQ)
    assert d["run_id"] == CHILD and d["root_run_id"] == CHILD and d["turn_seq"] == 2


@requires_postgres
def test_request_miss_flag_matches_run_delta_cold_start_rule():
    """Side call on another model first, then the main model's first call: cold, not a miss; a later main-model
    call that read nothing from the cache while the first call's write was still warm is (cc_rules::spend's one
    rule). The per-request flag and the run total agree."""
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.llm_usage import usage_row
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.runs import RunIdentity, run_delta
    from context_compiler.trace import TraceRecorder

    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    session = str(uuid.uuid4())
    ri = RunIdentity()
    md = {"user_id": "user_x_session_" + session}
    calls = [("claude-haiku-4-5", [{"role": "user", "content": "title"}], 0, 0),
             ("claude-opus-5-5", [{"role": "user", "content": "hi"}], 0, 4000),
             ("claude-opus-5-5", [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "a"},
                                  {"role": "user", "content": "more"}], 0, 5000)]
    try:
        reqs = []
        for i, (model, msgs, cr, cw) in enumerate(calls):
            ctx = ri.resolve([], {"model": model, "messages": msgs, "metadata": md}, f"k{i % 2}")
            t = TraceRecorder(agent_id="test-runs-api", model=model)
            t.link(conversation_id="c", run=ctx)
            t.step("forward", "passed", "x")
            t.usage_row = {**usage_row(model, {"input_tokens": 10, "cache_read_input_tokens": cr,
                                                "cache_creation_input_tokens": cw, "output_tokens": 5}),
                           "run_id": ctx.run_id, "turn_seq": ctx.turn_seq, "request_id": t.request_id}
            sink.emit_trace_steps(t.rows())
            sink.emit_llm_usage(t.usage_row)
            sink.emit_run(run_delta(t, t.rows()))
            reqs.append(t.request_id)
            time.sleep(0.01)
        assert sink.flush(10.0)
        db = _DashboardDB(POSTGRES_DSN)
        flags = {r["request_id"]: r["miss"] for r in db.query_run_requests(session)["requests"]}
        assert [flags[r] for r in reqs] == [False, False, True]
        assert db.query_run(session)["run"]["cache_misses"] == 1
        # a turn filter does not turn the later call into a cold start
        later = db.query_run_requests(session, agent=session)["requests"]
        assert sum(r["miss"] for r in later) == 1
    finally:
        sink.close()


@requires_postgres
def test_run_context_counts_each_piece_once_and_reports_fill_compression_and_waste():
    """History re-sent on every request is counted once (distinct pieces), the prompt is one request's own
    telemetry, fill is the root run's LLM calls (peak + compaction), strategies cover the run family."""
    import json as _json
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.runs import child_run_id

    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # schema
    root = str(uuid.uuid4())
    child = child_run_id(root, "toolu_" + uuid.uuid4().hex[:8])
    t0 = datetime.now(timezone.utc) - timedelta(hours=1)
    reqs = [str(uuid.uuid4()) for _ in range(4)]
    totals = [400_000, 900_000, 100_000, 120_000]  # request 3 follows a compaction
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("INSERT INTO cc_runs (run_id) VALUES (%s)", (root,))
        conn.execute("INSERT INTO cc_runs (run_id, parent_run_id) VALUES (%s, %s)", (child, root))

        def piece(rid, req, i, ts, src, name, size, after=None):
            conn.execute("""INSERT INTO cc_telemetry (packet_id, agent_id, timestamp, input_tokens, output_tokens,
                            compression_ratio, quality_score, latency_ms, source_type, source_name, run_id, turn_seq,
                            request_id) VALUES (%s, 'ctx-test', %s, %s, %s, 1, 1, 1, %s, %s, %s, 1, %s)""",
                         (str(uuid.uuid4()), ts, size, size if after is None else after, src, name, rid, req))

        for k, req in enumerate(reqs):  # each request re-sends the system prompt and all earlier tool results
            ts = t0 + timedelta(minutes=k)
            piece(root, req, 0, ts, "system", "system", 5_000)
            for j in range(k + 1):
                piece(root, req, j, ts, "tool", "Read", 2_000 + j, 1_000 + j)
            piece(root, req, 9, ts, "", "user", 300)
            conn.execute("""INSERT INTO cc_llm_usage (agent_id, created_at, model, input_tokens, cache_read_tokens,
                            cache_write_tokens, cache_write_1h_tokens, output_tokens, run_id, request_id)
                            VALUES ('ctx-test', %s, 'claude-opus-5-5', 10, %s, 40, 0, 5, %s, %s)""",
                         (ts + timedelta(seconds=5), totals[k] - 50, root, req))
        piece(root, reqs[-1], 1, t0 + timedelta(minutes=3), "llm_call", "user", 300)  # a duplicate in the last one
        piece(child, None, 0, t0, "tool", "Bash", 700)
        conn.execute("""INSERT INTO cc_trace_steps (request_id, seq, component, action, run_id, created_at, detail)
                        VALUES (%s, 1, 'dedup', 'applied', %s, %s, %s)""",
                     (reqs[0], child, t0, _json.dumps({"actions": {"applied": 1, "skipped": 2},
                        "groups": {"llm_call/user": {"items": 2, "decision": "protected: user"}},
                        "packets": [{"action": "applied", "tokens_before": 90, "tokens_after": 30}]})))
        conn.commit()
    db = _DashboardDB(POSTGRES_DSN)
    try:
        d = db.query_run_context(root)
        first = db.query_run_context(root, reqs[0])
        missing = db.query_run_context(root, str(uuid.uuid4()))
    finally:
        db._pool.close()
    dist = d["distinct"]
    # system 5,000 + Read 2,000..2,003 + user 300 — once each, though written 4 + 10 + 5 times
    assert dist["pieces"] == 6 and dist["content"] == 5_000 + sum(2_000 + j for j in range(4)) + 300
    assert dist["rows"] == 4 + 10 + 5 and dist["sent_content"] > 3 * dist["content"]
    assert {s["kind"] for s in dist["by_source"]} == {"system", "tool", "history"}
    assert d["family"] == {"runs": 2, "pieces": 7, "content": dist["content"] + 700}
    assert d["prompt"]["request_id"] == reqs[-1] and d["request_found"]
    assert d["prompt"]["content"] == 5_000 + sum(2_000 + j for j in range(4)) + 600
    assert d["waste"]["request_duplicate_count"] == 1 and d["waste"]["run_duplicate_count"] == 1
    assert d["waste"]["resent"][0]["name"] == "system" and d["waste"]["resent"][0]["sends"] == 4
    a = d["model_input"]
    assert a["latest"]["tokens"] == 120_000 and a["latest"]["pct"] == 12.0
    assert (a["peak"]["index"], a["peak"]["pct"]) == (1, 90.0) and a["peak"]["request_id"] == reqs[1]
    assert [c["index"] for c in a["compactions"]] == [2]
    assert [r["key"] for r in d["recommendations"]] == ["peak_fill"]
    st = d["strategies"][0]
    assert (st["component"], st["changed"], st["saved"], st["skipped"], st["protected"]) == ("dedup", 1, 60, 2, 2)
    assert d["strategy_labels"]["dedup"] == "Dedup" and d["scope"]["fill"] == "root run"
    assert first["prompt"]["content"] == 5_000 + 2_000 + 300 and first["prompt"]["largest"][0]["stored"] is False
    assert not missing["request_found"] and missing["prompt"]["content"] == 0


@requires_postgres
def test_a_user_refusing_a_tool_does_not_flag_the_request_warned_and_an_unreadable_decisions_table_is_empty(
        monkeypatch):
    """runs.OBSERVE_COMPONENTS: the tool_decisions step's `warned` (a user said no) is not a safety warning, so
    the run view's per-request warned flag ignores it. A failing cc_tool_decisions read (no SELECT grant) leaves
    the per-run Advisor working with no decisions."""
    import psycopg
    from context_compiler import tool_decisions_store
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.runs import RunContext
    from context_compiler.trace import TraceRecorder

    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    root = str(uuid.uuid4())
    try:
        sink.emit_run(_delta(root))
        reqs = {}
        for kind in ("refused", "guard"):
            t = TraceRecorder(agent_id="test-runs-api", model="claude-opus-5-5")
            t.link(conversation_id="c", run=RunContext(root, None, "", "", 1, True, True, ""))
            t.step("tool_decisions", "warned", "1 rejected_user")
            if kind == "guard":
                t.step("runaway_guard", "warned", "spend")
            t.step("forward", "passed", "HTTP 200")
            sink.emit_trace_steps(t.rows())
            reqs[kind] = t.request_id
        assert sink.flush(10.0)
        db = _DashboardDB(POSTGRES_DSN)
        flags = {r["request_id"]: r["warned"] for r in db.query_run_requests(root)["requests"]}
        assert flags == {reqs["refused"]: False, reqs["guard"]: True}

        def denied(*a, **k):
            raise psycopg.errors.InsufficientPrivilege("permission denied for table cc_tool_decisions")
        monkeypatch.setattr(tool_decisions_store, "fetch_decisions", denied)
        assert db.query_run_advisor(root) is not None
    finally:
        sink.close()


def test_what_if_compress_is_404_without_stored_text_and_409_without_an_original(client, db):
    pid = "11111111-2222-4333-8444-555555555555"
    db.query_content = lambda packet_id: None
    r = client.post("/api/context-analytics/compress-piece", json={"packet_id": pid})
    assert r.status_code == 404 and r.json()["stored"] is False and "Content storage is off" in r.json()["error"]
    db.query_content = lambda packet_id: {"original": ""}
    assert client.post("/api/context-analytics/compress-piece", json={"packet_id": pid}).status_code == 409
    db.query_content = lambda packet_id: {"original": '{"a": 1, "b": [1, 2, 3]}'}
    d = client.post("/api/context-analytics/compress-piece", json={"packet_id": pid}).json()
    assert d["hypothetical"] is True and d["original_chars"] == 24
    assert client.post("/api/context-analytics/compress-piece", json={"packet_id": "x"}).status_code == 400


def test_removed_context_routes_are_gone(client):
    for p in ("/api/context-analytics/optimize", "/api/context-analytics/reorder"):
        assert client.post(p, json={}).status_code in (403, 404, 405)


def test_content_permission_gates_the_what_if_button():
    from types import SimpleNamespace
    from context_compiler.dashboard.server import _can_view_content
    req = lambda role: SimpleNamespace(state=SimpleNamespace(user={"role": role}))  # noqa: E731
    assert _can_view_content(req("admin")) and _can_view_content(req("operator"))
    assert not _can_view_content(req("viewer")) and not _can_view_content(SimpleNamespace(state=SimpleNamespace()))
