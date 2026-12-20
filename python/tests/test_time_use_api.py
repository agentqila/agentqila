"""Time-use endpoints: per run and per day (Rust core binding, fail-open, SQL against Postgres, routes)."""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from context_compiler import time_use as tu

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
T0 = datetime(2026, 10, 11, 10, 0, 0, tzinfo=timezone.utc)


def at(s):
    return T0 + timedelta(seconds=s)


# ── Binding and shaping (no database) ───────────────────────

def _inp():
    """Run 0-420 s: model 5-10 s, a tool 12-42 s, a missed call 402-410 s (so a 360 s gap before it)."""
    return {"run": tu.run_input(at(0), at(420)),
            "calls": [tu.call_input(at(10), 5000, 0.0, False), tu.call_input(at(410), 8000, 0.42, False)],
            "tools": [tu.tool_input(at(12), at(42), "cargo test")]}


def test_split_buckets_recache_and_copy():
    d = tu.run_time_use(_inp(), running=False)
    assert d["available"] is True and d["running"] is False
    assert (d["wall_ms"], d["model_ms"], d["tool_ms"], d["idle_ms"]) == (420_000, 13_000, 30_000, 377_000)
    assert d["model_ms"] + d["tool_ms"] + d["idle_ms"] == d["wall_ms"]
    by = {b["bucket"]: b for b in d["buckets"]}
    assert by[">5min"]["gaps"] == 1 and by[">5min"]["ms"] == 360_000
    assert by["<30s"]["gaps"] == 3  # leading 5 s, 2 s between the call and the tool, trailing 10 s
    assert d["recache_usd"] == pytest.approx(0.42) and d["recache_basis"] == "estimated"
    assert [g["recache_usd"] for g in d["gaps"] if g["cache_expired"]] == [pytest.approx(0.42)]
    assert d["slowest"] == [{"label": "cargo test", "ms": 30_000, "spans": 1}]
    assert "the proxy cannot tell whether a person or the client was waiting" in d["copy"]["idle"]
    json.dumps(d)


def test_a_call_with_nothing_to_recache_charges_nothing_after_a_long_gap():
    inp = _inp()
    inp["calls"][1] = tu.call_input(at(410), 8000, 0.0, False)
    d = tu.run_time_use(inp, running=False)
    assert d["recache_usd"] == 0.0 and any(g["cache_expired"] for g in d["gaps"])


def test_untimed_call_and_running_flag():
    inp = {"run": tu.run_input(at(0), at(60)), "calls": [tu.call_input(at(30), None, 0.0, False)], "tools": []}
    d = tu.run_time_use(inp, running=True)
    assert d["running"] is True and d["untimed_calls"] == 1 and d["idle_ms"] == 60_000


def test_daily_groups_by_day_and_drops_gaps():
    a = {"day": "2026-10-11", **_inp()}
    b = {"day": "2026-10-10", **_inp()}
    r = tu.daily_time_use([a, b, a])
    assert r["available"] is True
    days = r["days"]
    assert [d["day"] for d in days] == ["2026-10-10", "2026-10-11"]
    assert days[1]["wall_ms"] == 840_000 and days[1]["recache_usd"] == pytest.approx(0.84)
    assert "gaps" not in days[0] and days[0]["gap_count"] == 4
    assert days[0]["slowest"][0] == {"label": "cargo test", "ms": 30_000, "spans": 1}


def test_old_core_without_the_symbols_is_unavailable_not_an_error(monkeypatch):
    from context_compiler import _core
    for name in ("time_use", "time_use_days"):
        monkeypatch.delattr(_core, name, raising=False)
    d = tu.run_time_use(_inp(), running=False)
    assert d["available"] is False and "newer core" in d["reason"]
    d = tu.daily_time_use([{"day": "2026-10-11", **_inp()}])
    assert d["available"] is False and d["days"] == [] and "newer core" in d["reason"]


def test_a_bad_core_result_is_unavailable(monkeypatch):
    from context_compiler import _core
    monkeypatch.setattr(_core, "time_use", lambda s: "not json", raising=False)
    monkeypatch.setattr(_core, "time_use_days", lambda s: "{}", raising=False)
    assert tu.run_time_use(_inp(), running=False)["available"] is False
    r = tu.daily_time_use([{"day": "2026-10-11", **_inp()}])
    assert r["available"] is False and r["days"] == []


# ── Routes (fake DB) ────────────────────────────────────────

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


class FakeDB:
    def reap_stale_spans(self, *a, **k):
        return 0

    def query_run_time_use(self, run_id):
        return None if run_id != RUN else {"run_id": RUN, "available": True}

    def query_time_use_daily(self, days, f=None):
        return {"available": True, "days": [{"day": "2026-10-11", "n": days}]}


def _client(monkeypatch, db, auth=True):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    if auth:
        c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_routes(monkeypatch):
    c = _client(monkeypatch, FakeDB())
    assert c.get(f"/api/runs/{RUN}/time-use").json() == {"run_id": RUN, "available": True}
    assert c.get(f"/api/runs/{RUN.upper()}/time-use").json()["run_id"] == RUN
    assert c.get("/api/runs/0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d/time-use").status_code == 404
    assert c.get("/api/runs/x/time-use").status_code == 400
    assert c.get("/api/time-use/daily").json() == {"available": True, "days": [{"day": "2026-10-11", "n": 7}]}
    assert c.get("/api/time-use/daily?days=30").json()["days"][0]["n"] == 30
    for bad in ("0", "31", "x"):
        assert c.get(f"/api/time-use/daily?days={bad}").status_code == 422
    assert c.get("/api/time-use/daily?run=nope").status_code == 400
    for path in (f"/api/runs/{RUN}/time-use", "/api/time-use/daily"):
        assert _client(monkeypatch, FakeDB(), auth=False).get(path).status_code == 401


# ── Postgres (insert-only, unique ids; command_head is added and dropped, so use a throwaway database) ──

def _seed(conn, root, t0, command_head=None, with_head_col=False, b_write=1000):
    """A run 0-420 s with the _inp() shape: call A (hit) 5-10 s, tool 12-42 s, call B (miss) 402-410 s."""
    s = lambda x: t0 + timedelta(seconds=x)  # noqa: E731
    conn.execute("INSERT INTO cc_runs (run_id, title, started_at, ended_at, requests) VALUES (%s, 'main', %s, %s, 2)",
                 (root, s(0), s(420)))
    # A writes the 5-minute cache; B comes 6 min after the tool ended (an idle gap past the TTL) and writes
    # `b_write` tokens (0: nothing to re-cache, it reads instead).
    for rid, sec, lat, cr, cw, cw1h in ((str(uuid.uuid4()), 10, 5000, 0, 1000, 0),
                                        (str(uuid.uuid4()), 410, 8000, 0 if b_write else 500, b_write, 0)):
        conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, cache_read_tokens,
                        cache_write_tokens, cache_write_1h_tokens, output_tokens, request_id, run_id, turn_seq,
                        latency_ms) VALUES (%s, 'claude-opus-5-5', 10, %s, %s, %s, 5, %s, %s, 1, %s)""",
                     (s(sec), cr, cw, cw1h, rid, root, lat))
    cols, vals = ("command_head, ", "%s, ") if with_head_col else ("", "")
    conn.execute(f"""INSERT INTO cc_spans (span_id, agent_id, start_time, end_time, run_id, kind, name, {cols[:-2] or 'metadata'})
                    VALUES (%s, 'h-test', %s, %s, %s, 'tool', 'Bash', {vals[:-2] or "'{}'::jsonb"})""",
                 (str(uuid.uuid4()), s(12), s(42), root) + ((command_head,) if with_head_col else ()))
    conn.commit()


def _require_throwaway():
    """The tests that change the schema (DROP COLUMN) run only against a throwaway database (name cc_test*)."""
    from urllib.parse import urlparse
    name = urlparse(POSTGRES_DSN).path.lstrip("/")
    if not name.startswith("cc_test"):
        pytest.fail(f"refusing to alter the schema of database {name!r}: use a throwaway database named cc_test*")


def _db_for(dsn):
    from context_compiler.dashboard.server import _DashboardDB
    return _DashboardDB(dsn)


@requires_postgres
def test_time_use_against_postgres_with_and_without_command_head():
    import psycopg
    from context_compiler import spend as sp
    from context_compiler.metrics.postgres import PostgresSink

    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # schema
    t0 = datetime.now(timezone.utc) - timedelta(hours=1)
    labelled, null_head, plain, nowrite = (str(uuid.uuid4()) for _ in range(4))
    with psycopg.connect(POSTGRES_DSN) as conn:
        _require_throwaway()
        conn.execute("ALTER TABLE cc_spans ADD COLUMN IF NOT EXISTS command_head TEXT")
        conn.commit()
        _seed(conn, labelled, t0, "cargo test", with_head_col=True)
        _seed(conn, null_head, t0, None, with_head_col=True)
        _seed(conn, nowrite, t0, b_write=0)
    from context_compiler.llm_usage import recache_usd
    miss_cost = recache_usd("claude-opus-5-5", 1000, False)  # the priced counterfactual: write price - read price
    assert miss_cost > 0

    db = _db_for(POSTGRES_DSN)
    try:
        d = db.query_run_time_use(labelled)
        assert db.query_run_time_use(str(uuid.uuid4())) is None
        nul = db.query_run_time_use(null_head)
    finally:
        db._pool.close()
    json.dumps(d)
    assert d["available"] is True and d["running"] is False and d["run_id"] == labelled
    assert [g["cache_expired"] for g in d["gaps"]].count(True) == 1
    assert (d["wall_ms"], d["model_ms"], d["tool_ms"], d["idle_ms"]) == (420_000, 13_000, 30_000, 377_000)
    assert {b["bucket"]: b["gaps"] for b in d["buckets"]}[">5min"] == 1
    assert d["recache_usd"] == pytest.approx(miss_cost) and d["recache_basis"] == "estimated"
    assert d["slowest"][0]["label"] == "cargo test"
    assert nul["slowest"][0]["label"] == "Bash"  # NULL command_head: the tool name

    # the same run on a schema without the column: the tool name
    _require_throwaway()
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("ALTER TABLE cc_spans DROP COLUMN command_head")
        conn.commit()
        _seed(conn, plain, t0)
    db = _db_for(POSTGRES_DSN)
    try:
        assert db.query_run_time_use(labelled)["slowest"][0]["label"] == "Bash"
        daily = db.query_time_use_daily(7, {"run_ids": [labelled, plain]})["days"]
        none = db.query_run_time_use(nowrite)
    finally:
        db._pool.close()
    assert none["recache_usd"] == 0.0 and none["buckets"][2]["gaps"] == 1  # a long gap, but nothing was re-written
    day = t0.date().isoformat()
    assert [x["day"] for x in daily] == [day]
    assert daily[0]["wall_ms"] == 840_000 and daily[0]["recache_usd"] == pytest.approx(2 * miss_cost)
    assert daily[0]["slowest"][0] == {"label": "Bash", "ms": 60_000, "spans": 2}


@requires_postgres
def test_daily_groups_runs_by_utc_day_and_applies_the_window():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink

    PostgresSink(POSTGRES_DSN, pool_size=1).close()
    midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    d1, d2, old = midnight - timedelta(days=2), midnight - timedelta(days=1), midnight - timedelta(days=12)
    ids = {k: str(uuid.uuid4()) for k in ("a", "b", "old")}
    with psycopg.connect(POSTGRES_DSN) as conn:
        _require_throwaway()
        conn.execute("ALTER TABLE cc_spans DROP COLUMN IF EXISTS command_head")
        conn.commit()
        _seed(conn, ids["a"], d1 + timedelta(hours=23, minutes=50))  # starts 23:50 UTC, ends the next day
        _seed(conn, ids["b"], d2 + timedelta(hours=1))
        _seed(conn, ids["old"], old + timedelta(hours=1))
    db = _db_for(POSTGRES_DSN)
    try:
        days = {x["day"]: x for x in db.query_time_use_daily(7, None)["days"]}
        scoped = db.query_time_use_daily(1, {"run_ids": list(ids.values())})["days"]
    finally:
        db._pool.close()
    assert d1.date().isoformat() in days and d2.date().isoformat() in days  # run a is on its start day
    assert old.date().isoformat() not in days  # outside the 7-day window
    assert days[d1.date().isoformat()]["wall_ms"] >= 420_000
    # a scope is the runs' whole life: the old run is in, whatever `days` says
    assert [x["day"] for x in scoped] == sorted({d1.date().isoformat(), d2.date().isoformat(), old.date().isoformat()})


# -- Rows -> core calls: prior_1h, tiered recache price, unpriced models (no database) --

def _row(run_id, sec, model="claude-opus-5-5", cw=0, cw1h=0, latency=1000):
    return (run_id, at(sec), latency, model, cw, cw1h)


def test_prior_1h_is_a_running_or_over_earlier_calls_of_the_same_run():
    rows = [_row("a", 10, cw=1000, cw1h=1000), _row("a", 20), _row("b", 30), _row("a", 40), _row("b", 50, cw=5, cw1h=5),
            _row("b", 60)]
    calls, unpriced = tu.calls_from_rows(rows)
    flags = lambda k: [c["prior_1h"] for c in calls[k]]  # noqa: E731
    assert flags("a") == [False, True, True]  # the call that wrote 1h is not "prior" to itself
    assert flags("b") == [False, False, True]  # a different run's 1h cache does not count
    assert unpriced == 0


def test_recache_is_priced_by_tier_with_a_hand_computed_figure():
    # claude-opus-5-5 per million tokens: cache read 0.20, 5-minute write 5.00, 1-hour write 8.00.
    # 1000 5-minute tokens: 1000 * (5.00 - 0.20) / 1e6 = 0.0048; 1000 1-hour tokens: 1000 * (8.00 - 0.20) / 1e6 = 0.0078.
    calls, _ = tu.calls_from_rows([_row("a", 10, cw=2000, cw1h=1000)])
    assert calls["a"][0]["recache_if_expired_usd"] == pytest.approx(0.0126, abs=1e-12)


def test_unpriced_model_is_zero_and_flagged():
    calls, unpriced = tu.calls_from_rows([_row("a", 10, model="gpt-6.1-sol", cw=5000),
                                          _row("a", 20, model="gpt-6.1-sol", cw=0)])
    assert [c["recache_if_expired_usd"] for c in calls["a"]] == [0.0, 0.0]
    assert unpriced == 1  # only a call that had a cache write to price counts
    d = tu.run_time_use({"run": tu.run_input(at(0), at(60)), "calls": calls["a"], "tools": []}, False, unpriced=unpriced)
    assert d["recache_unpriced"] is True and d["unpriced_calls"] == 1
    d = tu.run_time_use({"run": tu.run_input(at(0), at(60)), "calls": [], "tools": []}, False)
    assert d["recache_unpriced"] is False and d["truncated"] is False


def test_truncated_and_unpriced_flags_reach_the_daily_response():
    r = tu.daily_time_use([{"day": "2026-10-11", **_inp()}], truncated=True, unpriced=2)
    assert r["truncated"] is True and r["recache_unpriced"] is True and r["unpriced_calls"] == 2


def test_lookup_of_command_head_column_is_rechecked_and_rolls_back(monkeypatch):
    from context_compiler.dashboard import server
    clock = [1000.0]
    monkeypatch.setattr(server, "_monotonic", lambda: clock[0])

    class Conn:
        def __init__(self, have, fail=False):
            self.have, self.fail, self.rollbacks = have, fail, 0

        def execute(self, sql, *a):
            if self.fail:
                raise RuntimeError("boom")
            return type("R", (), {"fetchone": lambda _s: (1,) if self.have else None})()

        def rollback(self):
            self.rollbacks += 1

    db = object.__new__(server._DashboardDB)
    assert db._spans_have_command_head(Conn(False)) is False
    assert db._spans_have_command_head(Conn(True)) is False  # the negative answer is kept for a while...
    clock[0] += 61
    assert db._spans_have_command_head(Conn(True)) is True  # ...then asked again
    clock[0] += 1000
    assert db._spans_have_command_head(Conn(False)) is True  # a positive answer is kept
    db = object.__new__(server._DashboardDB)
    failing = Conn(False, fail=True)
    assert db._spans_have_command_head(failing) is False and failing.rollbacks == 1


def test_a_core_without_the_symbol_does_not_run_the_sql(monkeypatch):
    from context_compiler import _core
    from context_compiler.dashboard import server
    monkeypatch.delattr(_core, "time_use", raising=False)
    monkeypatch.delattr(_core, "time_use_days", raising=False)

    class Pool:
        def connection(self):
            raise AssertionError("no SQL when the core cannot compute it")

    db = object.__new__(server._DashboardDB)
    db._pool = Pool()
    d = db.query_time_use_daily(7, None)
    assert d["available"] is False and d["days"] == []
    d = db.query_run_time_use(RUN)
    assert d["available"] is False and d["run_id"] == RUN


# -- Postgres: the TTL follows the earlier cache, child runs, relays, shared-mode scope --

def _usage(conn, run_id, created, latency_ms, cw=0, cw1h=0, cr=0, request_id=None):
    rid = request_id or str(uuid.uuid4())
    conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, cache_read_tokens, cache_write_tokens,
                    cache_write_1h_tokens, output_tokens, request_id, run_id, turn_seq, latency_ms)
                    VALUES (%s, 'claude-opus-5-5', 10, %s, %s, %s, 5, %s, %s, 1, %s)""",
                 (created, cr, cw, cw1h, rid, run_id, latency_ms))
    return rid


@requires_postgres
def test_gap_expiry_follows_the_earlier_one_hour_cache():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink

    PostgresSink(POSTGRES_DSN, pool_size=1).close()
    t0 = datetime.now(timezone.utc) - timedelta(hours=3)
    s = lambda x: t0 + timedelta(seconds=x)  # noqa: E731
    run = str(uuid.uuid4())
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("INSERT INTO cc_runs (run_id, title, started_at, ended_at, requests) VALUES (%s, 'm', %s, %s, 3)",
                     (run, s(0), s(4900)))
        _usage(conn, run, s(11), 1000, cw=1000, cw1h=1000)  # A writes the 1-hour cache: [10, 11]
        _usage(conn, run, s(611), 1000, cw=1000)            # B, a 10-minute gap later, writes only 5 minutes
        _usage(conn, run, s(4812), 1000, cw=1000)           # C, a 70-minute gap after B
        conn.commit()
    db = _db_for(POSTGRES_DSN)
    try:
        d = db.query_run_time_use(run)
    finally:
        db._pool.close()
    gaps = {g["ms"]: g for g in d["gaps"]}
    assert gaps[599_000]["cache_expired"] is False and gaps[599_000]["recache_usd"] == 0.0  # 1h held: B is not charged
    long = gaps[4_200_000]
    assert long["cache_expired"] is True
    # 1000 5-minute tokens on claude-opus-5-5: 1000 * (5.00 write - 0.20 read) / 1e6 = 0.0048
    assert d["recache_usd"] == pytest.approx(0.0048, abs=1e-12) and d["recache_unpriced"] is False
    assert d["truncated"] is False


@requires_postgres
def test_child_run_time_use_and_the_family_aggregate_and_relays():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink

    PostgresSink(POSTGRES_DSN, pool_size=1).close()
    t0 = datetime.now(timezone.utc) - timedelta(hours=2)
    s = lambda x: t0 + timedelta(seconds=x)  # noqa: E731
    root, child = str(uuid.uuid4()), str(uuid.uuid4())
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("INSERT INTO cc_runs (run_id, title, started_at, ended_at) VALUES (%s, 'm', %s, %s)",
                     (root, s(0), s(100)))
        conn.execute("""INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, title, started_at, ended_at)
                        VALUES (%s, %s, 'toolu_C', 'sub', %s, %s)""", (child, root, s(10), s(60)))
        _usage(conn, child, s(50), 20_000)  # [30, 50] on the child
        _usage(conn, root, s(90), 10_000)   # [80, 90] on the root
        relay = _usage(conn, root, s(100), 40_000)  # [60, 100]: a relay, already counted by the outer request
        conn.execute("INSERT INTO cc_request_gateways (request_id, gateway_id, direction, relay_of) "
                     "VALUES (%s, 'gw', 'inbound', 'outer')", (relay,))
        conn.commit()
    db = _db_for(POSTGRES_DSN)
    try:
        kid = db.query_run_time_use(child)
        fam = db.query_run_time_use(root)
    finally:
        db._pool.close()
    assert kid["available"] is True and (kid["wall_ms"], kid["model_ms"]) == (50_000, 20_000)
    assert fam["available"] is True and (fam["wall_ms"], fam["model_ms"]) == (100_000, 30_000)


@requires_postgres
def test_daily_excludes_runs_outside_the_callers_set_in_shared_mode():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink

    PostgresSink(POSTGRES_DSN, pool_size=1).close()
    db = _db_for(POSTGRES_DSN)
    try:
        midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        day = midnight - timedelta(days=25)  # a day no other test uses
        inside, outside = str(uuid.uuid4()), str(uuid.uuid4())
        ws = "ws_tu_" + uuid.uuid4().hex[:8]
        mine = {"workspace": "ws_default", "namespaces": ["ns_unassigned"]}
        key = day.date().isoformat()
        before = {x["day"]: x for x in db.query_time_use_daily(30, mine)["days"]}.get(key, {"wall_ms": 0})["wall_ms"]
        with psycopg.connect(POSTGRES_DSN) as conn:
            conn.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, 'org_default', %s)", (ws, ws))
            _seed(conn, inside, day + timedelta(hours=1))
            _seed(conn, outside, day + timedelta(hours=2))
            conn.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s, %s)", (outside, ws))
            conn.commit()
        got = {x["day"]: x for x in db.query_time_use_daily(30, mine)["days"]}
        theirs = {x["day"]: x for x in db.query_time_use_daily(30, {**mine, "workspace": ws})["days"]}
        none = {x["day"] for x in db.query_time_use_daily(30, {"namespaces": []})["days"]}
    finally:
        db._pool.close()
    assert got[key]["wall_ms"] - before == 420_000  # only the run in the caller's workspace
    assert theirs[key]["wall_ms"] == 420_000 and key not in none
