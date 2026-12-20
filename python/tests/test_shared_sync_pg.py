"""C3 R3 scale-out Task 2 (SO4-SO7, SO12) on a scratch Postgres (never ccdb): the `-- C3 R3 scale-out` schema block,
the snapshot notification triggers, the replica id, and the shared tick (`shared_sync.SharedSync`) with its budget,
counter and replica-state participants. Two SharedSync objects on one database are two replicas: each sees the
other's window and gauge totals within 2 ticks, a dead replica's gauge stops counting within 5 s of its last
heartbeat, a failed tick restores every participant's deltas (no loss, no double count), and an idle replica's tick
sends no counter statement."""
from __future__ import annotations

import json
import re
import time

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import budget_sync as bsync, catalog_store as store, cost_store as cs, scale, shared_sync
from context_compiler import workspace_store as ws

pytestmark = requires_postgres

OPUS = "claude-opus-5-5"
SMALL = {"input_tokens": 1000, "output_tokens": 100}
NEW_TABLES = ("cc_counter_windows", "cc_counter_gauges", "cc_single_use", "cc_dataplane_replica_state",
              "cc_workspace_quotas")
#: SO12: every table whose write moves a snapshot, and the kind it notifies.
NOTIFY_KINDS = {"cc_catalog_meta": "catalog", "cc_rules": "rules", "cc_rule_channels": "rules",
                "cc_guard_settings": "rules", "cc_guard_stops": "rules", "cc_rule_meta": "rules",
                "cc_runtime_meta": "runtime", "cc_gateways": "gateway", "cc_gateway_keys": "gateway",
                "cc_mcp_servers": "mcp", "cc_mcp_snapshots": "mcp", "cc_workspace_quotas": "quota",
                "cc_a2a_agents": "a2a", "cc_a2a_cards": "a2a",
                "cc_workspace_runtime": "runtime"}  # C3 R3 CT25: the context budgets live in this row


@pytest.fixture
def dsn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_ssync") as d:
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            c.commit()
        yield d


@pytest.fixture
def pools(dsn):
    from psycopg_pool import ConnectionPool
    ps = [ConnectionPool(dsn, min_size=1, max_size=2, open=True) for _ in range(3)]
    try:
        yield ps
    finally:
        for p in ps:
            p.close()


@pytest.fixture
def db(pools):
    with pools[2].connection() as c:
        yield c


def _block() -> str:
    rest = store.CATALOG_SCHEMA_SQL.split("-- C3 R3 scale-out", 1)[1].split("\n", 1)[1]
    return rest.split("-- C3 R4 A2A gateway", 1)[0]  # up to the next block


# --- schema ------------------------------------------------------------------------------------------------------

def test_the_block_is_additive_last_and_applying_twice_changes_nothing(db):
    assert store.CATALOG_SCHEMA_SQL.count("-- C3 R3 scale-out") == 1
    block = _block()
    assert "\n-- " not in block  # the last block
    assert not re.search(r"\b(ALTER|DROP|UPDATE|DELETE)\b", block, re.IGNORECASE)
    for stmt in (s.strip() for s in block.split(";") if s.strip()):
        assert stmt.startswith(("CREATE TABLE IF NOT EXISTS", "CREATE INDEX IF NOT EXISTS")), stmt
    names = {r[0] for r in db.execute("SELECT table_name FROM information_schema.tables "
                                      "WHERE table_schema = current_schema()")}
    assert set(NEW_TABLES) <= names
    cols = "SELECT table_name, column_name, data_type FROM information_schema.columns ORDER BY 1, 2"
    trig = "SELECT tgrelid::regclass::text, tgname, tgtype FROM pg_trigger WHERE NOT tgisinternal ORDER BY 1, 2"
    before = db.execute(cols).fetchall(), db.execute(trig).fetchall()
    store.ensure_schema(db)
    store.ensure_schema(db)
    db.commit()
    assert (db.execute(cols).fetchall(), db.execute(trig).fetchall()) == before
    triggers = {r[0] for r in before[1] if r[1] == "cc_notify_snapshot"}
    assert triggers == set(NOTIFY_KINDS)


def test_the_new_tables_hold_no_content_columns(db):
    rows = db.execute("SELECT table_name, column_name FROM information_schema.columns WHERE table_name = ANY(%s)",
                      (list(NEW_TABLES),)).fetchall()
    cols = {c for _, c in rows}
    assert not cols & {"value_raw", "nonce", "prompt", "content", "secret", "token"}
    digest = db.execute("SELECT data_type FROM information_schema.columns WHERE table_name = 'cc_single_use' "
                        "AND column_name = 'value_digest'").fetchone()
    assert digest == ("bytea",)


# --- notifications (SO12) ------------------------------------------------------------------------------------------

def _listener(dsn):
    import psycopg
    c = psycopg.connect(dsn, autocommit=True)
    c.execute("LISTEN cc_snapshot")
    return c


def _drain(listener, wait: float = 0.4) -> list:
    return [n.payload for n in listener.notifies(timeout=wait)]


def _write(db, table: str) -> None:
    """One statement writing two rows (or, for the single-row tables, one) of `table`."""
    if table == "cc_catalog_meta":
        db.execute("UPDATE cc_catalog_meta SET version = version + 1 WHERE id = 1")
    elif table == "cc_rules":
        db.execute("INSERT INTO cc_rules (id, rule) VALUES ('t_a', '{}'), ('t_b', '{}')")
    elif table == "cc_rule_channels":
        db.execute("INSERT INTO cc_rule_channels (id, kind) VALUES ('c_a', 'log'), ('c_b', 'log')")
    elif table == "cc_guard_settings":
        db.execute("INSERT INTO cc_guard_settings (scope) VALUES ('s_a'), ('s_b')")
    elif table == "cc_guard_stops":
        db.execute("INSERT INTO cc_guard_stops (run_id) VALUES (gen_random_uuid()), (gen_random_uuid())")
    elif table == "cc_rule_meta":
        db.execute("INSERT INTO cc_rule_meta (key) VALUES ('k_a'), ('k_b')")
    elif table == "cc_workspace_quotas":
        db.execute("INSERT INTO cc_workspace_quotas (workspace_id, rpm, streams) VALUES ('ws_default', 60, 4)")
    else:  # every other table: a statement that matches no row is still one write statement
        db.execute(f"DELETE FROM {table} WHERE false")


def test_each_table_notifies_once_per_statement_at_commit(dsn, db):
    lis = _listener(dsn)
    try:
        for table, kind in NOTIFY_KINDS.items():
            _write(db, table)
            assert _drain(lis, 0.15) == [], table  # nothing before the commit
            db.commit()
            got = _drain(lis)
            assert len(got) == 1, (table, got)
            k, version = got[0].split(":", 1)
            assert k == kind and version.isdigit(), (table, got)
            if kind == "catalog":
                assert int(version) == store.hierarchy_version(db)
            else:  # tables without a version column bump cc_rule_meta('snapshot:<kind>') for the 1 s pull
                row = db.execute("SELECT value FROM cc_rule_meta WHERE key = %s", (f"snapshot:{kind}",)).fetchone()
                assert row is not None and str(row[0]["version"]) == version, table
        db.commit()
    finally:
        lis.close()


def test_a_rolled_back_write_notifies_nothing(dsn, db):
    lis = _listener(dsn)
    try:
        for table in NOTIFY_KINDS:
            _write(db, table)
            db.rollback()
        assert _drain(lis) == []
        assert db.execute("SELECT COUNT(*) FROM cc_rule_meta WHERE key LIKE 'snapshot:%'").fetchone()[0] == 0
    finally:
        lis.close()


# --- replica id ----------------------------------------------------------------------------------------------------

def test_replica_id_from_the_environment_or_random():
    assert scale.replica_id({"CC_REPLICA_ID": "proxy-7f9c_2"}) == "proxy-7f9c_2"
    assert scale.replica_id({"CC_REPLICA_ID": "  pod-1  "}) == "pod-1"
    for bad in ("Pod-1", "a" * 49, "pod 1", "pod/1", "pöd"):
        with pytest.raises(ValueError) as e:
            scale.replica_id({"CC_REPLICA_ID": bad})
        assert bad not in str(e.value)
    a, b = scale.replica_id({}), scale.replica_id({"CC_REPLICA_ID": ""})
    assert re.fullmatch(r"px_[0-9a-f]{16}", a) and re.fullmatch(r"px_[0-9a-f]{16}", b) and a != b


# --- the shared tick -----------------------------------------------------------------------------------------------

class Heartbeat:
    """A test participant standing in for the auth listener's keepalive: upserts this replica's heartbeat row."""

    name = "heartbeat"

    def __init__(self, replica):
        self.replica, self.on = replica, True

    def prepare(self, now):
        return self.on

    def execute(self, conn, ctx):
        conn.execute("""INSERT INTO cc_dataplane_replicas (replica_id) VALUES (%s)
                        ON CONFLICT (replica_id) DO UPDATE SET heartbeat_at = NOW()""", (self.replica,))

    def rolled_back(self, error):
        pass

    def committed(self, ctx):
        pass


class Boom:
    """A participant that fails inside the transaction (after the participants before it wrote)."""

    name = "boom"

    def __init__(self):
        self.on = True

    def prepare(self, now):
        return self.on

    def execute(self, conn, ctx):
        conn.execute("SELECT 1")
        raise RuntimeError("boom")

    def rolled_back(self, error):
        pass

    def committed(self, ctx):
        pass


class Replica:
    """One replica: its counter books, its SharedSync (heartbeat → counters → replica state)."""

    def __init__(self, pool, rid, *, budget=None, extra=()):
        self.id = rid
        self.windows, self.gauges = scale.window_book(), scale.gauge_book()
        self.heart = Heartbeat(rid)
        self.counters = shared_sync.CountersParticipant(rid, self.windows, self.gauges, scale.PostgresCounterStore())
        self.state = shared_sync.ReplicaStateParticipant(rid)
        parts = ([budget] if budget is not None else []) + [self.heart, self.counters, *extra, self.state]
        self.sync = shared_sync.SharedSync(pool, rid, parts)

    def rpm(self, key, now=None):
        return json.loads(self.windows.view("ws_rpm", key, 1000, time.time() if now is None else now))["count"]

    def streams(self, key):
        return json.loads(self.gauges.view("ws_streams", key, 1000, time.time()))["count"]


def _rows(db, sql, *args):
    db.commit()
    return db.execute(sql, args).fetchall()


def test_two_replicas_see_each_others_windows_and_gauges_within_two_ticks(pools, db):
    a, b = Replica(pools[0], "rep_a"), Replica(pools[1], "rep_b")
    now = time.time()
    for _ in range(3):
        assert a.windows.hit("ws_rpm", "ws_default", 1000, now) is None
    assert b.windows.hit("ws_rpm", "ws_default", 1000, now) is None
    assert a.gauges.enter("ws_streams", "ws_default", None, now) is None
    assert b.gauges.enter("ws_streams", "ws_default", None, now) is None
    assert b.gauges.enter("ws_streams", "ws_default", None, now) is None
    assert a.sync.tick() and b.sync.tick()  # tick 1: a flushes; b flushes and reads a's rows
    assert b.rpm("ws_default", now) == 4 and b.streams("ws_default") == 3
    assert a.sync.tick()  # tick 2: a reads b's rows
    assert a.rpm("ws_default", now) == 4 and a.streams("ws_default") == 3
    start = int(now) // 60 * 60
    assert _rows(db, "SELECT replica_id, value FROM cc_counter_windows WHERE window_start = %s ORDER BY 1",
                 start) == [("rep_a", 3), ("rep_b", 1)]
    assert _rows(db, "SELECT replica_id, value, workspace_id FROM cc_counter_gauges ORDER BY 1") == [
        ("rep_a", 1, "ws_default"), ("rep_b", 2, "ws_default")]
    # a stream ends on b: its row goes down, and to nothing once the level is 0
    b.gauges.leave("ws_streams", "ws_default")
    b.gauges.leave("ws_streams", "ws_default")
    assert b.sync.tick() and a.sync.tick()
    assert a.streams("ws_default") == 1
    assert _rows(db, "SELECT replica_id FROM cc_counter_gauges") == [("rep_a",)]
    # nothing new: totals stay (the flush is additive, never re-sent)
    assert a.sync.tick() and b.sync.tick() and a.sync.tick()
    assert a.rpm("ws_default", now) == 4 and b.rpm("ws_default", now) == 4


def test_running_threads_propagate_within_2_s(pools):
    import threading
    a, b = Replica(pools[0], "rep_a"), Replica(pools[1], "rep_b")
    # Only this test's threads count: sync threads that other tests' proxies started (cc-shared-sync-px_*) may still run.
    before = set(threading.enumerate())
    a.sync.start(), b.sync.start()
    mine = [t for t in threading.enumerate() if t not in before and t.name.startswith("cc-shared-sync")]
    assert {t.name for t in mine} == {"cc-shared-sync-rep_a", "cc-shared-sync-rep_b"}, mine
    try:
        t0 = time.monotonic()
        while time.monotonic() - t0 < 3:
            if a.sync.last_sync_at and b.sync.last_sync_at:
                break
            time.sleep(0.02)
        a.windows.hit("ws_rpm", "ws_x", 1000, time.time())
        b.windows.hit("ws_rpm", "ws_x", 1000, time.time())
        t0 = time.monotonic()
        while time.monotonic() - t0 < 5 and b.rpm("ws_x") < 2:
            time.sleep(0.02)
        assert b.rpm("ws_x") == 2 and time.monotonic() - t0 <= 2.0
        assert all(t.is_alive() for t in mine)
    finally:
        a.sync.stop(), b.sync.stop()
    assert not [t for t in mine if t.is_alive()]


def test_a_dead_replicas_gauge_stops_counting_within_5_s(pools, db):
    a, b = Replica(pools[0], "rep_a"), Replica(pools[1], "rep_b")
    now = time.time()
    b.gauges.enter("ws_streams", "ws_default", None, now)
    b.gauges.enter("ws_streams", "ws_default", None, now)
    a.gauges.enter("ws_streams", "ws_default", None, now)
    assert b.sync.tick() and a.sync.tick()
    assert a.streams("ws_default") == 3
    b.heart.on = False  # b crashes: no tick, no heartbeat; its row stays
    db.execute("UPDATE cc_dataplane_replicas SET heartbeat_at = NOW() - interval '4.6 seconds' "
               "WHERE replica_id = 'rep_b'")
    db.commit()
    assert a.sync.tick() and a.streams("ws_default") == 3  # 4.6 s since b's heartbeat: still live
    time.sleep(0.6)
    assert a.sync.tick() and a.streams("ws_default") == 1  # > 5 s: b's streams no longer count
    assert _rows(db, "SELECT replica_id, value FROM cc_counter_gauges WHERE replica_id = 'rep_b'") == [("rep_b", 2)]
    assert [r["replica"] for r in a.state.live] == ["rep_a"]


def test_a_failed_tick_restores_every_participants_deltas(pools, db):
    wid = ws.create_workspace(db, "Finance", "", [], None, [], [], False, "alice")
    db.commit()
    budget = bsync.BudgetSync(pools[0], "rep_a")
    boom = Boom()
    a = Replica(pools[0], "rep_a", budget=budget, extra=(boom,))
    now = time.time()
    assert a.sync.tick() is False and a.sync.sync_errors == 1 and a.sync.last_error == "RuntimeError"
    micros = budget.charge(wid, OPUS, SMALL)["micros"]
    for _ in range(5):
        a.windows.hit("ws_rpm", wid, 1000, now)
    a.gauges.enter("ws_streams", wid, None, now)
    for _ in range(2):  # the counters flushed and read inside the transaction, then it rolled back
        assert a.sync.tick() is False
    assert a.sync.sync_errors == 3 and budget.sync_errors == 3 and budget.last_error == "RuntimeError"
    assert _rows(db, "SELECT COUNT(*) FROM cc_counter_windows") == [(0,)]
    assert _rows(db, "SELECT COUNT(*) FROM cc_counter_gauges") == [(0,)]
    assert cs.ledger_totals(db, time.strftime("%Y-%m", time.gmtime())).get(wid) is None
    assert a.rpm(wid, now) == 5  # the local count never dipped or doubled
    boom.on = False
    assert a.sync.tick() is True and a.sync.last_error is None and budget.last_error is None
    assert _rows(db, "SELECT value FROM cc_counter_windows") == [(5,)]
    assert _rows(db, "SELECT value FROM cc_counter_gauges") == [(1,)]
    assert cs.ledger_totals(db, time.strftime("%Y-%m", time.gmtime()))[wid]["micros"] == micros
    assert a.rpm(wid, now) == 5  # not 10: the rolled-back reads are not counted twice
    assert a.sync.tick() and a.rpm(wid, now) == 5
    assert _rows(db, "SELECT value FROM cc_counter_windows") == [(5,)]


def test_an_unreachable_database_restores_too(pools, db):
    class DownPool:
        def connection(self, timeout=None):
            raise ConnectionError("database down")

    a = Replica(pools[0], "rep_a")
    now = time.time()
    a.windows.hit("ws_rpm", "ws_default", 10, now)
    a.sync._pool = DownPool()
    assert a.sync.tick() is False and a.sync.last_error == "ConnectionError"
    a.sync._pool = pools[0]
    assert a.sync.tick() is True
    assert _rows(db, "SELECT value FROM cc_counter_windows") == [(1,)]


class CountingPool:
    """Counts connection checkouts and statements (the k = 1 path must stay one transaction, no counter query)."""

    def __init__(self, pool):
        self.pool, self.checkouts, self.statements = pool, 0, []

    def connection(self, timeout=None):
        import contextlib
        outer = self

        class Conn:
            def __init__(self, c):
                self._c = c

            def execute(self, sql, *a, **k):
                outer.statements.append(" ".join(str(sql).split())[:60])
                return self._c.execute(sql, *a, **k)

            def cursor(self, *a, **k):
                return self._c.cursor(*a, **k)

            def transaction(self):
                return self._c.transaction()

        @contextlib.contextmanager
        def cm():
            outer.checkouts += 1
            with self.pool.connection(timeout=timeout) as c:
                yield Conn(c)
        return cm()


def test_one_transaction_per_tick_and_no_counter_query_when_idle(pools, db):
    counting = CountingPool(pools[0])
    budget = bsync.BudgetSync(counting, "rep_a")
    a = Replica(counting, "rep_a", budget=budget)
    a.sync.sweep_s = 1e9  # no sweep in this tick
    assert a.sync.tick()
    assert counting.checkouts == 1
    assert not [s for s in counting.statements if "cc_counter" in s], counting.statements
    assert budget.synced_at is not None and budget.status()["sync_errors"] == 0


def test_replica_state_is_written_and_live_replicas_read_oldest_first(pools, db):
    b = Replica(pools[1], "rep_b")
    assert b.sync.tick()
    time.sleep(0.05)
    a = Replica(pools[0], "rep_a")
    a.state.key_fps = lambda: {"checkpoint": "0a1b2c3d"}
    a.state.versions = lambda: {"catalog": 3}
    a.state.ready = lambda: True
    assert a.sync.tick() and a.sync.tick()
    row = _rows(db, """SELECT kind, snapshot_versions, key_fps, ready, sync_errors, sync_lag_ms >= 0,
                              last_sync_at IS NOT NULL FROM cc_dataplane_replica_state WHERE replica_id = 'rep_a'""")
    assert row == [("proxy", {"catalog": 3}, {"checkpoint": "0a1b2c3d"}, True, 0, True, True)]
    assert [r["replica"] for r in a.state.live] == ["rep_b", "rep_a"]
    assert a.state.live[1]["key_fps"] == {"checkpoint": "0a1b2c3d"}
    st = a.sync.status()
    assert st["sync_errors"] == 0 and st["sync_lag_ms"] >= 0 and st["last_sync_age_s"] is not None


def test_sweeps_run_under_the_advisory_lock(pools, db, dsn):
    import psycopg
    now = int(time.time())
    db.execute("INSERT INTO cc_dataplane_replicas (replica_id, heartbeat_at) VALUES ('old', NOW() - interval '2 hours')")
    db.execute("INSERT INTO cc_counter_windows (scope, key, window_start, replica_id, value) VALUES "
               "('ws_rpm', 'k', %s, 'old', 1), ('ws_rpm', 'k', %s, 'old', 2)", (now // 60 * 60 - 900, now // 60 * 60))
    db.execute("INSERT INTO cc_counter_gauges (scope, key, replica_id, value) VALUES "
               "('ws_streams', 'k', 'old', 1), ('ws_streams', 'k', 'gone', 1)")
    db.execute("INSERT INTO cc_single_use (kind, value_digest, expires_at) VALUES "
               "('nonce', %s, NOW() - interval '1 second'), ('hop', %s, NOW() + interval '1 minute')",
               (b"\x01" * 16, b"\x02" * 16))
    db.commit()
    a = Replica(pools[0], "rep_a")
    with psycopg.connect(dsn) as other:  # another replica holds the sweep lock: nothing is swept here
        other.execute("SELECT pg_advisory_xact_lock(%s)", (shared_sync.SWEEP_LOCK,))
        assert a.sync.tick() and a.sync.sweeps == 0
        other.rollback()
    a.sync._sweep_at = 0.0
    assert a.sync.tick() and a.sync.sweeps == 1
    assert _rows(db, "SELECT value FROM cc_counter_windows") == [(2,)]
    assert _rows(db, "SELECT COUNT(*) FROM cc_counter_gauges") == [(0,)]
    assert _rows(db, "SELECT kind FROM cc_single_use") == [("hop",)]
    assert a.sync.tick() and a.sync.sweeps == 1  # not due again for SWEEP_S
