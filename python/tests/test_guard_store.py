"""Guard settings/stops storage, validation and the 5 s loader (fake connection + throwaway Postgres)."""
import os
import time
import uuid

import pytest

from context_compiler.guard import DEFAULT_SETTINGS, GuardRequest, Limit, RunawayGuard
from context_compiler.guard_store import (GuardLoader, bases_from, load_snapshot, parse_settings, settings_rows,
                                          validate_setting)
from context_compiler.llm_usage import cost_of
from context_compiler.runs import RUN_TABLES_SQL

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
ROOT = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
CHILD = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
OPUS = "claude-opus-5-5"


def test_validate_setting_bounds_and_shape():
    assert validate_setting("session_usd", {"warn": 20, "block": 50, "enabled": True}) == Limit(20.0, 50.0, True)
    assert validate_setting("session_usd", {"warn": None, "block": None, "enabled": False}) == Limit(None, None, False)
    assert validate_setting("loop", {"warn": 3, "block": None}) == Limit(3.0, None, True)
    assert validate_setting("nope", {}) == "unknown guard setting"
    assert validate_setting("session_usd", {"warn": 20, "extra": 1}).startswith("body must be")
    assert validate_setting("session_usd", ["x"]).startswith("body must be")
    assert validate_setting("session_usd", {"warn": 0}).startswith("warn must be a number from 0.01")
    assert validate_setting("session_usd", {"warn": True}).startswith("warn must be")
    assert validate_setting("session_usd", {"warn": float("nan")}).startswith("warn must be")
    assert validate_setting("loop", {"warn": 11}).startswith("warn must be a number from 2 to 10")
    assert validate_setting("session_usd", {"warn": 10, "block": 5}) == "block must be at least warn"
    assert validate_setting("session_usd", {"warn": 10, "enabled": "yes"}) == "enabled must be true or false"


def test_parse_and_rows_merge_over_defaults_and_drop_bad_rows():
    rows = [("session_usd", 30.0, 60.0, True), ("loop", 99.0, None, True), ("bogus", 1.0, None, True)]
    assert parse_settings(rows) == {"session_usd": Limit(30.0, 60.0, True)}
    out = {r["scope"]: r for r in settings_rows(rows)}
    assert list(out) == list(DEFAULT_SETTINGS)
    assert out["session_usd"]["warn"] == 30.0 and out["session_usd"]["custom"] is True
    assert out["loop"]["warn"] == 3.0 and out["loop"]["custom"] is True  # stored but invalid: default shown
    assert out["day_usd"]["default"] == {"warn": 100.0, "block": None, "enabled": True}
    assert out["session_usd"]["label"] and out["session_usd"]["unit"] == "usd"


def test_bases_from_prices_rows_per_family():
    fam = [(CHILD, ROOT)]
    usage = [(ROOT, OPUS, 1000, 100, 0, 0, 0), (CHILD, OPUS, 500, 50, 0, 0, 0)]
    b = bases_from([ROOT], fam, usage, [(ROOT, 7)])[ROOT]
    c1, c2 = cost_of(OPUS, 1000, 100)["cost"], cost_of(OPUS, 500, 50)["cost"]
    assert abs(b["family_cost"] - (c1 + c2)) < 1e-12 and b["turns"] == 7 and b["runs"] == {ROOT: c1, CHILD: c2}


def test_bases_turns_are_the_pre_boot_maximum():
    """TURNS_SQL returns the highest turn stored before this process; the base is that number (never negative)."""
    assert bases_from([ROOT], [], [], [(ROOT, 80)])[ROOT]["turns"] == 80
    assert bases_from([ROOT], [], [], [(uuid.UUID(ROOT), 83)])[ROOT]["turns"] == 83
    assert bases_from([ROOT], [], [], [(ROOT, None)])[ROOT]["turns"] == 0
    assert bases_from([ROOT], [], [], [])[ROOT]["turns"] == 0


class _Cur:
    def __init__(self, rows):
        self.rows = rows
        self.rowcount = 0

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class FakeConn:
    def __init__(self, fail=False):
        self.fail, self.sql = fail, []

    def __enter__(self):
        if self.fail:
            raise OSError("db down")
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sql.append(sql)
        if "to_regclass" in sql:
            return _Cur([(None,)])  # no auth tables: nothing to withdraw
        if "cc_guard_settings" in sql:
            return _Cur([("session_usd", 1.0, None, True)])
        if "cc_guard_stops" in sql:
            return _Cur([(uuid.UUID(ROOT),)])
        return _Cur([])

    def rollback(self):
        pass

    def commit(self):
        pass


def test_loader_applies_settings_and_stops():
    g = RunawayGuard()
    assert GuardLoader(g, lambda: FakeConn(), boot=time.time()).load_once() is True
    assert g.settings["session_usd"] == Limit(1.0, None, True) and ROOT in g._stops


def test_loader_failure_keeps_last_snapshot():
    g = RunawayGuard()
    loader = GuardLoader(g, lambda: FakeConn(), boot=time.time())
    loader.load_once()
    bad = GuardLoader(g, lambda: FakeConn(fail=True), boot=time.time())
    assert bad.load_once() is False and bad.failures == 1
    assert g.settings["session_usd"] == Limit(1.0, None, True) and ROOT in g._stops


class SpendFails(FakeConn):
    """Settings and stops read fine; the spend queries fail."""
    def execute(self, sql, params=None):
        if "cc_runs" in sql or "cc_llm_usage" in sql:
            self.sql.append(sql)
            raise OSError("spend query failed")
        return super().execute(sql, params)


def test_loader_bounds_every_step_with_a_statement_timeout():
    g = RunawayGuard()
    g.roots_needing_base = lambda limit=50: [ROOT]
    conn = FakeConn()
    loader = GuardLoader(g, lambda: conn, boot=time.time())
    loader._migrated = True  # the migration has its own transaction (test_rules_store)
    loader.load_once()
    steps = [i for i, q in enumerate(conn.sql) if q == "SET LOCAL statement_timeout = '3s'"]
    assert len(steps) == 5 and steps[0] == 0  # controls, rules, channels, fallback channels, spend: one per step (SET LOCAL ends with it)
    assert all("cc_guard" in q for q in conn.sql[1:steps[1]]) and "cc_rule_channels" in conn.sql[steps[2] + 1]
    assert "fallback_only" in conn.sql[steps[3] + 1] and "cc_rule_channels" in conn.sql[steps[3] + 1]
    assert "cc_runs" in conn.sql[steps[4] + 1]


def test_failing_spend_query_still_reloads_settings_and_stops():
    g = RunawayGuard()
    g.roots_needing_base = lambda limit=50: [ROOT]
    loader = GuardLoader(g, lambda: SpendFails(), boot=time.time())
    assert loader.status() == {"failures": 0, "last_error": None, "loaded_at": None, "spend_loaded_at": None,
                               "rules_error": None, "migration": None,
                               "rule_history": loader.rule_history_status}  # key_unconfigured or pending before a load
    assert loader.load_once() is False
    assert g.settings["session_usd"] == Limit(1.0, None, True) and ROOT in g._stops
    st = loader.status()
    assert st["failures"] == 1 and st["last_error"] == "OSError" and st["spend_loaded_at"] is None
    assert abs(st["loaded_at"] - time.time()) < 5
    loader._connect = lambda: FakeConn()
    assert loader.load_once() is True
    st = loader.status()
    assert st["failures"] == 1 and st["last_error"] is None and st["spend_loaded_at"] is not None


def test_loader_status_counts_a_connect_failure():
    loader = GuardLoader(RunawayGuard(), lambda: FakeConn(fail=True), boot=time.time())
    loader.load_once()
    assert loader.status() == {"failures": 1, "last_error": "OSError", "loaded_at": None, "spend_loaded_at": None,
                               "rules_error": None, "migration": None, "rule_history": loader.rule_history_status}


def test_loader_thread_reloads_until_stopped():
    g = RunawayGuard()
    calls = []

    def connect():
        calls.append(1)
        return FakeConn()
    loader = GuardLoader(g, connect, boot=time.time(), interval=0.05).start()
    deadline = time.monotonic() + 5
    while len(calls) < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    loader.stop()
    assert len(calls) >= 3


def test_guard_ddl_is_additive():
    for t in ("cc_guard_events", "cc_guard_settings", "cc_guard_stops"):
        assert f"CREATE TABLE IF NOT EXISTS {t}" in RUN_TABLES_SQL
    assert "ALTER TABLE cc_guard" not in RUN_TABLES_SQL


@requires_postgres
def test_loader_reads_pre_boot_spend_settings_and_stops():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(POSTGRES_DSN, pool_size=1).close()  # applies schema.sql
    root, child = str(uuid.uuid4()), str(uuid.uuid4())
    boot = time.time()
    try:
        with psycopg.connect(POSTGRES_DSN) as conn:
            # cc_runs.turns is a cumulative counter (read here it includes this process's turns): not the base
            conn.execute("INSERT INTO cc_runs (run_id, turns) VALUES (%s, 13)", (root,))
            conn.execute("INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id) VALUES (%s, %s, 'toolu_x')",
                         (child, root))
            for rid, ts, turn in ((root, boot - 600, 4), (child, boot - 300, 4), (root, boot + 5, 9)):
                conn.execute("""INSERT INTO cc_llm_usage (agent_id, model, input_tokens, cache_read_tokens,
                                cache_write_tokens, cache_write_1h_tokens, output_tokens, run_id, turn_seq, created_at)
                                VALUES ('t', %s, 1000, 0, 0, 0, 100, %s, %s, to_timestamp(%s))""",
                             (OPUS, rid, turn, ts))
            conn.execute("""INSERT INTO cc_guard_settings (scope, warn, block, enabled) VALUES ('session_usd', 3, 9, true)
                            ON CONFLICT (scope) DO UPDATE SET warn = 3, block = 9, enabled = true""")
            conn.execute("INSERT INTO cc_guard_stops (run_id) VALUES (%s) ON CONFLICT DO NOTHING", (child,))
            conn.commit()
            day = ("2026-10-12", boot - 3600)  # a window that surely holds both pre-boot rows (not midnight-dependent)
            snap = load_snapshot(conn, [root], day, boot)
            assert conn.execute("SHOW statement_timeout").fetchone()[0] != "3s"  # SET LOCAL ended with the load
            conn.rollback()
        c = cost_of(OPUS, 1000, 100)["cost"]
        # base = the highest turn stored before boot: the pre-boot root row's 4 (the post-boot row's 9 is live, the
        # child's rows are not the root's, cc_runs.turns 13 is not used)
        assert abs(snap["bases"][root]["family_cost"] - 2 * c) < 1e-9 and snap["bases"][root]["turns"] == 4
        assert snap["settings"]["session_usd"] == Limit(3.0, 9.0, True) and child in snap["stops"]
        assert snap["day"][0] == "2026-10-12" and snap["day"][1] >= 2 * c - 1e-9  # other tests' rows may add
    finally:
        with psycopg.connect(POSTGRES_DSN) as conn:
            conn.execute("DELETE FROM cc_guard_settings WHERE scope = 'session_usd'")
            conn.execute("DELETE FROM cc_guard_stops WHERE run_id = %s", (child,))
            conn.execute("DELETE FROM cc_llm_usage WHERE run_id = ANY(%s::uuid[])", ([root, child],))
            conn.execute("DELETE FROM cc_runs WHERE run_id = ANY(%s::uuid[])", ([child, root],))
            conn.commit()


@requires_postgres
def test_turn_base_is_the_highest_turn_stored_before_boot_and_never_added_to_the_live_turn():
    """Earlier processes stored turns 1-50 (and old, reused numbers 1-30); cc_runs.turns is 80. The base is the
    pre-boot maximum, 50. The live tracker continues the numbering from its seed (GREATEST(cc_runs.turns, MAX) = 80),
    so this process's turns are 81, 82: post-boot rows never raise the base, and session turns = max(base, live)."""
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(POSTGRES_DSN, pool_size=1).close()
    root = str(uuid.uuid4())
    boot = time.time()

    def usage(conn, turn, ts):
        conn.execute("""INSERT INTO cc_llm_usage (agent_id, model, input_tokens, cache_read_tokens,
                        cache_write_tokens, cache_write_1h_tokens, output_tokens, run_id, turn_seq, created_at)
                        VALUES ('t', %s, 10, 0, 0, 0, 1, %s, %s, to_timestamp(%s))""", (OPUS, root, turn, ts))
    try:
        with psycopg.connect(POSTGRES_DSN) as conn:
            conn.execute("INSERT INTO cc_runs (run_id, turns) VALUES (%s, 80)", (root,))
            for turn, ts in [(t, boot - 7200 + t) for t in range(1, 51)] + [(t, boot - 3600 + t) for t in range(1, 31)]:
                usage(conn, turn, ts)
            conn.commit()
            assert load_snapshot(conn, [root], None, boot)["bases"][root]["turns"] == 50
            conn.execute("UPDATE cc_runs SET turns = 82 WHERE run_id = %s", (root,))  # this process: turns 81, 82
            for turn in (81, 82):
                usage(conn, turn, boot + turn)
            conn.commit()
            assert load_snapshot(conn, [root], None, boot)["bases"][root]["turns"] == 50
            conn.rollback()
        g = RunawayGuard()
        g.check(GuardRequest(run_id=root, root_run_id=root, turn_seq=81, conv="c", model=OPUS, body_bytes=10))
        with psycopg.connect(POSTGRES_DSN) as conn:
            g.apply_snapshot(**load_snapshot(conn, [root], None, boot))
        assert g.status(root)["session"]["turns"] == 81  # max(50, 81), not 50 + 81
        g.check(GuardRequest(run_id=root, root_run_id=root, turn_seq=82, conv="c", model=OPUS, body_bytes=10))
        assert g.status(root)["session"]["turns"] == 82
    finally:
        with psycopg.connect(POSTGRES_DSN) as conn:
            conn.execute("DELETE FROM cc_llm_usage WHERE run_id = %s", (root,))
            conn.execute("DELETE FROM cc_runs WHERE run_id = %s", (root,))
            conn.commit()


@requires_postgres
def test_loader_statement_timeout_cancels_a_slow_spend_query_but_settings_still_load():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(POSTGRES_DSN, pool_size=1).close()
    g = RunawayGuard()
    g.roots_needing_base = lambda limit=50: [ROOT]

    class SlowSpend:
        """A real connection whose spend query sleeps past the 3 s statement timeout."""
        def __init__(self):
            self.conn = psycopg.connect(POSTGRES_DSN)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.conn.close()
            return False

        def execute(self, sql, params=None):
            if "FROM cc_runs" in sql:
                return self.conn.execute("SELECT pg_sleep(10)")
            return self.conn.execute(sql, params)

        def rollback(self):
            self.conn.rollback()
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute("""INSERT INTO cc_guard_settings (scope, warn, block, enabled) VALUES ('session_turns', 7, null, true)
                        ON CONFLICT (scope) DO UPDATE SET warn = 7, block = null, enabled = true""")
        conn.commit()
    try:
        loader = GuardLoader(g, SlowSpend, boot=time.time())
        t = time.monotonic()
        assert loader.load_once() is False
        assert time.monotonic() - t < 8  # cancelled at ~3 s, not the 10 s sleep
        assert g.settings["session_turns"] == Limit(7.0, None, True)
        st = loader.status()
        assert st["failures"] == 1 and st["last_error"] == "QueryCanceled" and st["loaded_at"] is not None
        assert st["spend_loaded_at"] is None
    finally:
        with psycopg.connect(POSTGRES_DSN) as conn:
            conn.execute("DELETE FROM cc_guard_settings WHERE scope = 'session_turns'")
            conn.commit()


@requires_postgres
def test_missing_guard_tables_read_as_defaults():
    import psycopg
    schema = "guard_bare_" + uuid.uuid4().hex[:8]
    with psycopg.connect(POSTGRES_DSN) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
        conn.execute(f"SET search_path TO {schema}")
        conn.execute("CREATE TABLE cc_runs (run_id UUID PRIMARY KEY, parent_run_id UUID, turns INT DEFAULT 0)")
        conn.execute("""CREATE TABLE cc_llm_usage (run_id UUID, model TEXT, input_tokens INT, output_tokens INT,
                        cache_read_tokens INT, cache_write_tokens INT, cache_write_1h_tokens INT, turn_seq INT,
                        created_at TIMESTAMPTZ DEFAULT NOW())""")
        conn.commit()  # committed: load_snapshot's rollback after a missing table must not undo the search_path
        try:
            snap = load_snapshot(conn, [ROOT], None, time.time())
            assert snap["settings"] == {} and snap["stops"] == set() and snap["bases"][ROOT]["family_cost"] == 0.0
        finally:
            conn.rollback()
            conn.execute(f"DROP SCHEMA {schema} CASCADE")
            conn.commit()


def test_loader_keeps_running_after_an_engine_panic_in_apply_snapshot():
    g = RunawayGuard()
    loader = GuardLoader(g, lambda: FakeConn(), boot=time.time())
    g.engine._arm_test_panic("cc-rules: panic on the next engine call (tests only)")
    assert loader.load_once() is False and loader.failures == 1  # a RuntimeError, caught like any other error
    assert loader.load_once() is True
    assert g.settings["session_usd"] == Limit(1.0, None, True) and ROOT in g._stops
