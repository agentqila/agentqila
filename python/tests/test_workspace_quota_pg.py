"""C3 R3 scale-out Task 4 (SO6-SO9, SO14) on a scratch Postgres (never ccdb): per-workspace quotas as the
`builtin.workspace_quota` guard rule over the shared counters, across two in-process replicas (two SharedSyncs, two
guards, one database). Each replica runs the proxy's request path: `scale.quota_input` -> `RunawayGuard.check` ->
429 on a `workspace_quota` block, else `scale.count_request` (and `scale.release` when the request ends).

Measured: a 60 rpm quota with 120 rpm offered admits <= 60 + 2 s x rate in the window; a streams quota of 2 holds
across the replicas within 2 s; with the database link cut each replica admits <= its local share (limit / 2); a
quota edit takes effect on a replica within 2 s (the snapshot hub's 1 s pull, no listener); and the store side
(read / write, audit row, the `quota` snapshot kind)."""
from __future__ import annotations

import json
import time
import uuid

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from _tcp_relay import TcpRelay
from context_compiler import catalog_store as store, scale, shared_sync
from context_compiler import workspace_store as ws
from context_compiler.guard import QUOTA_KIND, GuardRequest, RunawayGuard

pytestmark = requires_postgres

WS = "ws_default"


@pytest.fixture
def dsn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_quota") as d:
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            c.commit()
        yield d


@pytest.fixture
def db(dsn):
    import psycopg
    with psycopg.connect(dsn) as c:
        yield c


def _pool(dsn):
    from psycopg_pool import ConnectionPool
    return ConnectionPool(dsn, min_size=1, max_size=3, open=True, timeout=1.0)


def _set_quota(db, **q):
    assert ws.put_quota(db, WS, q, "alice") in (True, False)
    db.commit()


class Heartbeat:
    """Stands in for the auth listener's keepalive (cc_dataplane_replicas), inside the tick."""

    name = "heartbeat"

    def __init__(self, replica):
        self.replica = replica

    def prepare(self, now):
        return True

    def execute(self, conn, ctx):
        conn.execute("""INSERT INTO cc_dataplane_replicas (replica_id) VALUES (%s)
                        ON CONFLICT (replica_id) DO UPDATE SET heartbeat_at = NOW()""", (self.replica,))

    def rolled_back(self, error):
        pass

    def committed(self, ctx):
        pass


class Replica:
    """One proxy replica in process: its books, its SharedSync (heartbeat -> counters -> replica state), its guard,
    its quota snapshot (with a SnapshotHub pulling every 1 s when `hub`)."""

    def __init__(self, pool, rid, hub=False):
        self.id, self.pool = rid, pool
        self.windows, self.gauges = scale.window_book(), scale.gauge_book()
        self.state = shared_sync.ReplicaStateParticipant(rid)
        self.sync = shared_sync.SharedSync(pool, rid, [
            Heartbeat(rid), shared_sync.CountersParticipant(rid, self.windows, self.gauges,
                                                            scale.PostgresCounterStore()), self.state])
        self.hub = scale.SnapshotHub(pool, listener=None) if hub else None
        self.quotas = ws.QuotaCache(pool, hub=self.hub)
        self.guard = RunawayGuard()
        self.root = str(uuid.uuid4())
        self.turn = 0

    def request(self, streaming=False, now=None):
        """('ok', held levels) or (429, retry_after): the proxy's quota path for one request of WS."""
        t = time.time() if now is None else now
        self.turn += 1
        quota = scale.quota_input(self.windows, self.gauges, self.quotas.get(WS), WS, streaming, t)
        d = self.guard.check(GuardRequest(run_id=self.root, root_run_id=self.root, turn_seq=self.turn, conv="c",
                                          model="claude-opus-5-5", body_bytes=100, request_id=f"r{self.turn}",
                                          now=t, quota=quota))
        if d.block is not None:
            assert d.block.kind == QUOTA_KIND, d.block
            return 429, d.quota["retry_after"]
        return "ok", scale.count_request(self.windows, self.gauges, WS, streaming, None, t)

    def stop(self):
        self.sync.stop()
        if self.hub is not None:
            self.hub.close()


def _wait(pred, timeout, step=0.02):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return time.monotonic() - t0
        time.sleep(step)
    return None


def _both_live(a, b):
    """Both replicas ticked and each sees the other live."""
    return _wait(lambda: len(a.state.live) == 2 and len(b.state.live) == 2, 5) is not None


def _window_with(seconds_left):
    """Wait until the current minute has at least `seconds_left` seconds to go; returns the minute's start."""
    while True:
        now = time.time()
        if 60 - now % 60 >= seconds_left:
            return int(now) // 60 * 60
        time.sleep(60 - now % 60 + 0.05)


# --- the store ------------------------------------------------------------------------------------------------------

def test_quota_read_write_is_audited_and_moves_the_quota_snapshot(db):
    assert ws.get_quota(db, WS) == {"rpm": None, "streams": None, "updated_at": None, "updated_by": None}
    before = scale.read_versions(db).get("quota")
    assert ws.put_quota(db, WS, {"rpm": 60}, "alice") is True
    db.commit()
    q = ws.get_quota(db, WS)
    assert (q["rpm"], q["streams"], q["updated_by"]) == (60, None, "alice")
    assert scale.read_versions(db).get("quota") != before
    assert ws.put_quota(db, WS, {"rpm": 60}, "alice") is False  # unchanged: no write, no audit row
    assert ws.put_quota(db, WS, {"streams": 2}, "bob") is True
    db.commit()
    assert ws.read_quotas(db) == {WS: {"rpm": 60, "streams": 2}}
    rows = db.execute("SELECT action, resource_id, detail FROM cc_audit_log WHERE action = 'quota.set' "
                      "ORDER BY id").fetchall()
    details = [json.loads(r[2]) if isinstance(r[2], str) else r[2] for r in rows]
    assert [r[1] for r in rows] == [WS, WS]
    assert details[0] == {"old": {"rpm": None, "streams": None}, "new": {"rpm": 60, "streams": None}}
    assert details[1] == {"old": {"rpm": 60, "streams": None}, "new": {"rpm": 60, "streams": 2}}
    # both null: the row goes (no quotas)
    assert ws.put_quota(db, WS, {"rpm": None, "streams": None}, "alice") is True
    db.commit()
    assert ws.read_quotas(db) == {}
    for bad in ({"rpm": -1}, {"rpm": 1.5}, {"rpm": True}, {"tokens": 5}, {}, {"rpm": ws.QUOTA_MAX + 1}):
        with pytest.raises(ws.WorkspaceWriteError):
            ws.put_quota(db, WS, bad, "alice")
        db.rollback()
    with pytest.raises(ws.WorkspaceWriteError, match="^workspace_not_found$"):
        ws.put_quota(db, "ws_nope", {"rpm": 1}, "alice")


def test_quota_cache_keeps_the_last_snapshot_when_the_store_fails(dsn, db):
    _set_quota(db, rpm=5)
    relay = TcpRelay.for_dsn(dsn)
    pool = _pool(relay.dsn(dsn))
    try:
        cache = ws.QuotaCache(pool, retry_s=0.2)
        assert cache.get(WS) == {"rpm": 5, "streams": None} and cache.get("ws_other") is None
        relay.cut()
        cache.invalidate()
        assert cache.get(WS) == {"rpm": 5, "streams": None}  # the failed reload keeps the last snapshot
        assert cache.status()["errors"] == 1
    finally:
        pool.close()
        relay.close()


# --- across two replicas ---------------------------------------------------------------------------------------------

def test_a_60_rpm_quota_with_120_rpm_offered_admits_at_most_60_plus_2_s_of_rate(dsn, db):
    _set_quota(db, rpm=60)
    pa, pb = _pool(dsn), _pool(dsn)
    a, b = Replica(pa, "rep_a"), Replica(pb, "rep_b")
    a.sync.start(), b.sync.start()
    try:
        assert _both_live(a, b)
        start = _window_with(40)  # 2 requests/s for the rest of a window with >= 40 s left: > 60 offered
        admitted = refused = 0
        retry = set()
        i = 0
        t0 = time.monotonic()
        while time.time() < start + 59.5:
            r = (a if i % 2 == 0 else b).request()
            i += 1
            if r[0] == "ok":
                admitted += 1
            else:
                refused += 1
                retry.add(r[1])
            time.sleep(max(0.0, t0 + i * 0.5 - time.monotonic()))  # 120 per minute across the two replicas
        rate = 2.0
        assert i > 70, i
        assert admitted <= 60 + 2 * rate, (admitted, refused)
        assert admitted >= 56, (admitted, refused)
        assert refused >= i - 64
        assert retry and all(1 <= x <= 60 for x in retry)
        sent = db.execute("SELECT COALESCE(SUM(value), 0) FROM cc_counter_windows WHERE scope = 'ws_rpm' "
                          "AND window_start = %s", (start,)).fetchone()[0]
        assert sent <= admitted  # only admitted requests are counted (the last tick may still be pending)
    finally:
        a.stop(), b.stop()
        pa.close(), pb.close()


def test_a_streams_quota_of_2_holds_across_replicas_within_2_s(dsn, db):
    _set_quota(db, streams=2)
    pa, pb = _pool(dsn), _pool(dsn)
    a, b = Replica(pa, "rep_a"), Replica(pb, "rep_b")
    a.sync.start(), b.sync.start()
    try:
        assert _both_live(a, b)
        s1, s2 = a.request(streaming=True), a.request(streaming=True)
        assert s1[0] == "ok" and s2[0] == "ok"
        assert a.request(streaming=True) == (429, 1)  # its own two
        assert b.request()[0] == "ok"  # not streamed: holds no stream slot
        # within 2 s b sees a's two open streams (b watched the key at its first view); a probe b admits before
        # that (the stated over-admission) is closed again at once

        def refused_on_b():
            r = b.request(streaming=True)
            if r[0] == "ok":
                scale.release(b.gauges, r[1])
                return False
            return r == (429, 1)

        took = _wait(refused_on_b, 2.0, step=0.1)
        assert took is not None and took <= 2.0
        # a's stream ends: within 2 s b may open one
        scale.release(a.gauges, s1[1])
        held = []

        def admitted():
            r = b.request(streaming=True)
            if r[0] == "ok":
                held.append(r[1])
                return True
            return False

        took = _wait(admitted, 2.0, step=0.1)
        assert took is not None and took <= 2.0
        # one open on each replica now: within 2 s a third is refused on a as well

        def refused_on_a():
            r = a.request(streaming=True)
            if r[0] == "ok":
                scale.release(a.gauges, r[1])
                return False
            return True

        took = _wait(refused_on_a, 2.0, step=0.1)
        assert took is not None and took <= 2.0
    finally:
        a.stop(), b.stop()
        pa.close(), pb.close()


def test_with_the_database_link_cut_each_replica_admits_its_local_share(dsn, db):
    _set_quota(db, rpm=10)
    relay = TcpRelay.for_dsn(dsn)
    pa, pb = _pool(relay.dsn(dsn)), _pool(relay.dsn(dsn))
    a, b = Replica(pa, "rep_a"), Replica(pb, "rep_b")
    try:
        a.quotas.get(WS), b.quotas.get(WS)  # the quota snapshot is loaded while the store is up
        a.sync.start(), b.sync.start()
        assert _both_live(a, b)
        _window_with(20)
        relay.cut()
        assert _wait(lambda: json.loads(a.windows.status(time.time()))["mode"] == "degraded"
                     and json.loads(b.windows.status(time.time()))["mode"] == "degraded", 7.0) is not None
        got = {r.id: sum(1 for _ in range(10) if r.request()[0] == "ok") for r in (a, b)}
        assert got == {"rep_a": 5, "rep_b": 5}, got  # 10 / 2 live replicas each, never more
        assert json.loads(a.windows.status(time.time()))["live"] == 2
    finally:
        a.stop(), b.stop()
        pa.close(), pb.close()
        relay.close()


def test_a_quota_edit_takes_effect_within_2_s(dsn, db):
    _set_quota(db, rpm=1)
    pa = _pool(dsn)
    a = Replica(pa, "rep_a", hub=True)
    a.sync.start()
    try:
        _window_with(10)
        assert a.request()[0] == "ok"
        assert a.request()[0] == 429
        t0 = time.monotonic()
        _set_quota(db, rpm=100)
        took = _wait(lambda: a.request()[0] == "ok", 3.0, step=0.05)
        assert took is not None and time.monotonic() - t0 <= 2.0, took
        # removing every quota: no quota input at all (the rule is not even asked)
        _set_quota(db, rpm=None)
        assert _wait(lambda: a.quotas.get(WS) is None, 3.0) is not None
    finally:
        a.stop()
        pa.close()


# --- SO14: guard bases of the roots active here, refreshed every 1 s from what every replica recorded ---------------

def test_bases_of_active_roots_carry_the_other_replicas_spend(dsn, db):
    from context_compiler.guard_store import GuardLoader
    from context_compiler.llm_usage import cost_of
    opus = "claude-opus-5-5"
    root = str(uuid.uuid4())
    guard = RunawayGuard()
    guard.check(GuardRequest(run_id=root, root_run_id=root, turn_seq=1, conv="c", model=opus, body_bytes=100))
    c = cost_of(opus, 100_000, 1000)["cost"]
    # block once 1.5 such calls are spent (in the database: the loader applies its settings)
    db.execute("""INSERT INTO cc_guard_settings (scope, warn, block, enabled) VALUES ('session_usd', NULL, %s, true)
                  ON CONFLICT (scope) DO UPDATE SET warn = NULL, block = EXCLUDED.block, enabled = true""", (c * 1.5,))
    # another replica served two calls of this session (recorded after this process started)
    db.execute("INSERT INTO cc_runs (run_id, turns) VALUES (%s, 7)", (root,))
    for turn in (2, 3):
        db.execute("""INSERT INTO cc_llm_usage (agent_id, model, input_tokens, cache_read_tokens, cache_write_tokens,
                        cache_write_1h_tokens, output_tokens, run_id, turn_seq) VALUES ('t', %s, 100000, 0, 0, 0, 1000,
                        %s, %s)""", (opus, root, turn))
    db.commit()
    pool = _pool(dsn)
    multi = [False]
    try:
        loader = GuardLoader(guard, pool.connection, boot=time.time() - 60, interval=3600, bases_when=lambda: multi[0],
                             bases_s=0.2)
        assert loader.refresh_bases_once() is False  # one replica: nothing is read
        assert "bases" in loader.status() and loader.status()["bases"]["refreshes"] == 0
        multi[0] = True
        loader.start()
        assert _wait(lambda: loader.bases_refreshes > 0, 2.0) is not None
        d = guard.check(GuardRequest(run_id=root, root_run_id=root, turn_seq=4, conv="c", model=opus, body_bytes=100))
        assert d.block is not None and d.block.kind == "session_usd", d.block
        assert guard.status(root)["session"]["turns"] >= 3  # the other replica's turn numbers are a floor
        loader.stop()
    finally:
        pool.close()
