"""C3 R3 Task 13 carries, without Postgres:
- `/__cc_status.scale` (Task 11 added it untested): null in local mode; in shared mode exactly the documented shape,
  built from the replica's real readiness and cc_scale books, with fingerprints and numbers only (never a key);
  `mode` "unshared" under the harness's CC_SCALE_SHARED=0; an error answers {"error": "unavailable"}, never raises.
- `scale.link_dsn`: the TCP keepalive / tcp_user_timeout settings the proxy's Postgres connections get.
- `scale.shared_state_on` and the proxy's wiring of CC_SCALE_SHARED=0 (no shared single-use store, checkpoint sync off,
  no counters participant). Fix round 1 (C1): the switch is honoured only with CC_SCALE_TEST_HARNESS=1; alone it is
  ignored; while it is active outside the harness `/__cc_ready` is 503 `scale_unshared`.
- The single-use sweep repeats full batches, bounded in count and time; SharedSync runs it after the tick has committed
  and applied its read, each batch in its own transaction (fix round 1, I3)."""
from __future__ import annotations

import http.client
import json
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

import proxy_session as ps
from context_compiler import scale

KEY = "ab" * 32
EXPECTED_KEYS = {"replica_id", "live_replicas", "mode", "ready", "checks", "snapshot", "sync", "counters",
                 "single_use", "checkpoint_sync", "keys", "pool_budget"}


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_scale_status")


class _Hub:
    def status(self):
        return {"kinds": {"catalog": {"version": 7, "age_s": 0.4, "pushes": 3, "pulls_moved": 1},
                          "quota": {"version": 2, "age_s": 0.4, "pushes": 0, "pulls_moved": 0}}}


class _Sync:
    def status(self):
        return {"sync_errors": 1, "last_error": "OperationalError", "last_sync_age_s": 0.3, "sync_lag_ms": 12.5,
                "sweeps": 2}


class _SharedSingleUse:
    def status(self):
        return {"keyed": True, "pending": 0, "inserted": 5, "conflict": 1, "error": 2, "timeout": 1}


def _shared(proxy, monkeypatch, *, shared_state=True):
    from context_compiler import gateway_inbound
    state = SimpleNamespace(replica_id="px_status_a", live=[{"replica": "px_status_a"}, {"replica": "px_b"}],
                            confirmed=True)
    ready = scale.Readiness(listener=lambda: True, policy=lambda: True, tick=lambda: True, mismatch=lambda: [])
    nonces = gateway_inbound.SingleUse(shared=_SharedSingleUse(), kind="nonce")
    monkeypatch.setattr(proxy, "SHARED", _Sync())
    monkeypatch.setattr(proxy, "READY", ready)
    monkeypatch.setattr(proxy, "SCALE_STATE", state)
    monkeypatch.setattr(proxy, "SCALE_WINDOWS", scale.window_book())
    monkeypatch.setattr(proxy, "SCALE_GAUGES", scale.gauge_book())
    monkeypatch.setattr(proxy, "HUB", _Hub())
    monkeypatch.setattr(proxy, "GATEWAY_INBOUND", SimpleNamespace(nonces=nonces))
    monkeypatch.setattr(proxy, "KEY_FPS", scale.key_fingerprints({"vault": KEY, "checkpoint": KEY}))
    monkeypatch.setattr(proxy, "POOL_BUDGET", {"state": "ok", "live": 2, "per_replica": 17, "max_connections": 100})
    monkeypatch.setattr(proxy, "SHARED_STATE", shared_state)


def test_scale_status_is_null_in_local_mode(proxy):
    assert proxy.SHARED is None and proxy._scale_status() is None


def test_scale_status_has_the_documented_shape_and_no_key(proxy, monkeypatch):
    _shared(proxy, monkeypatch)
    st = proxy._scale_status()
    assert set(st) == EXPECTED_KEYS
    assert st["replica_id"] == "px_status_a" and st["live_replicas"] == 2 and st["mode"] == "shared"
    assert st["ready"] is True and st["checks"] == []
    assert st["snapshot"] == {"catalog": {"version": 7, "age_s": 0.4}, "quota": {"version": 2, "age_s": 0.4}}
    assert st["sync"] == {"last_age_s": 0.3, "lag_ms": 12.5, "errors": 1}
    assert st["counters"] == {"mode": "local", "keys": 0}  # books that never read a shared total
    assert st["single_use"] == {"held": 0, "unavailable": 3}  # error + timeout of the shared store
    assert set(st["checkpoint_sync"]) == {"mode", "readthrough", "writethrough_late"}
    assert st["keys"]["mismatch"] == [] and st["keys"]["vault"] == scale.key_fingerprint(KEY)
    assert all(len(v) == 8 for k, v in st["keys"].items() if k != "mismatch")
    assert st["pool_budget"]["state"] == "ok"
    raw = json.dumps(st)
    assert KEY not in raw and KEY[:12] not in raw


def test_scale_status_reports_counted_keys_and_a_failing_check(proxy, monkeypatch):
    import time
    _shared(proxy, monkeypatch, shared_state=False)
    proxy.SCALE_WINDOWS.hit("ws_rpm", "ws_a", 600, time.time())
    monkeypatch.setattr(proxy, "READY", scale.Readiness(listener=lambda: False, policy=lambda: True,
                                                        tick=lambda: True, mismatch=lambda: ["vault"]))
    st = proxy._scale_status()
    assert st["mode"] == "unshared" and st["counters"]["keys"] == 1
    assert st["ready"] is False and "listener_unhealthy" in st["checks"] and st["keys"]["mismatch"] == ["vault"]


def test_scale_status_never_raises(proxy, monkeypatch):
    _shared(proxy, monkeypatch)

    class Boom:
        def status(self):
            raise RuntimeError("x")
    monkeypatch.setattr(proxy, "SHARED", Boom())
    assert proxy._scale_status() == {"error": "unavailable"}


def test_the_status_route_carries_scale(proxy, monkeypatch):
    _shared(proxy, monkeypatch)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), proxy.CCProxyHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
        c.request("GET", "/__cc_status")
        r = c.getresponse()
        body = json.loads(r.read())
        c.close()
    finally:
        srv.shutdown()
    assert r.status == 200 and set(body["scale"]) == EXPECTED_KEYS and body["scale"]["replica_id"] == "px_status_a"


# ── CC_SCALE_SHARED and the proxy's wiring ───────────────────────────────────────────────────────────────────────

def test_shared_state_is_on_unless_switched_off_inside_the_harness():
    h = {"CC_SCALE_TEST_HARNESS": "1"}
    assert scale.shared_state_on({}) and scale.shared_state_on({"CC_SCALE_SHARED": "1", **h})
    assert scale.shared_state_mode({}) == (True, None)
    for v in ("0", " off ", "FALSE", "no"):
        assert not scale.shared_state_on({"CC_SCALE_SHARED": v, **h})
        assert scale.shared_state_mode({"CC_SCALE_SHARED": v, **h}) == (False, "unshared")


def test_the_switch_alone_is_ignored():
    """C1: production config cannot reach it - without CC_SCALE_TEST_HARNESS=1 the shared state stays on."""
    for harness in (None, "0", "", "true", "yes"):
        env = {"CC_SCALE_SHARED": "0"} | ({} if harness is None else {"CC_SCALE_TEST_HARNESS": harness})
        assert scale.shared_state_mode(env) == (True, "ignored") and scale.shared_state_on(env)


def test_readiness_is_503_scale_unshared_outside_the_harness():
    def ready(unshared):
        return scale.Readiness(listener=lambda: True, policy=lambda: True, tick=lambda: True, mismatch=lambda: [],
                               unshared=unshared)
    assert ready(lambda: scale.unshared_unguarded(True, {})).ready()
    assert ready(lambda: scale.unshared_unguarded(False, {"CC_SCALE_TEST_HARNESS": "1"})).ready()
    r = ready(lambda: scale.unshared_unguarded(False, {}))
    assert not r.ready() and r.status()["checks"] == ["scale_unshared"]
    assert "scale_unshared" in scale.READY_CODES

    def boom():
        raise RuntimeError("x")
    assert ready(boom).status()["checks"] == ["scale_unshared"]  # a check that cannot say fails closed


def test_the_proxy_reads_the_guarded_switch():
    src = (ps.DEMO / "cc_proxy.py").read_text(encoding="utf-8")
    assert "SHARED_STATE, _SHARED_STATE_NOTE = _scale.shared_state_mode(os.environ)" in src
    assert "unshared=lambda: _scale.unshared_unguarded(SHARED_STATE)" in src
    assert "shared_state_on(" not in src  # the unguarded reader is never used by the product
    for f in (ps.DEMO.parent / "docs" / "deployment").glob("*.md"):
        assert "CC_SCALE_SHARED" not in f.read_text(encoding="utf-8"), f  # never documented as a setting


def test_shared_state_off_gives_the_inbound_path_no_shared_store(proxy, monkeypatch):
    monkeypatch.setenv("CC_SINGLE_USE_KEY", KEY)
    ident = SimpleNamespace(pool=object(), resolvers=[SimpleNamespace(listener=None, set_inbound=lambda i: None)])
    for on in (True, False):
        monkeypatch.setattr(proxy, "SHARED_STATE", on)
        inbound = proxy._start_gateway_inbound(ident, "shared")
        assert inbound is not None
        shared = inbound.nonces.shared
        assert (isinstance(shared, scale.PostgresSingleUse) if on else shared is None)
        assert inbound.hops.shared is shared


def test_the_honesty_switch_is_wired_where_the_plan_says():
    """CC_SCALE_SHARED=0 drops the counters participant and the checkpoint sync, nothing else (source check: those
    two need a database to run)."""
    src = (ps.DEMO / "cc_proxy.py").read_text(encoding="utf-8")
    assert "if SHARED_STATE else [])" in src
    assert "shared = _shared_sync.SharedSync(pool, replica, [budget, *counters, state])" in src
    assert 'if not SHARED_STATE:  # shared state off (honesty run, G10): no write-through / read-through\n    ' \
           'CHECKPOINT.sync_mode = "off"' in src


# ── link options ─────────────────────────────────────────────────────────────────────────────────────────────────

def test_link_dsn_adds_keepalives_and_tcp_user_timeout():
    from psycopg.conninfo import conninfo_to_dict
    d = conninfo_to_dict(scale.link_dsn("postgresql://u:pw@db.example:5433/cc"))
    assert (d["host"], d["port"], d["dbname"], d["user"], d["password"]) == ("db.example", "5433", "cc", "u", "pw")
    assert {k: d[k] for k in scale.LINK_OPTIONS} == scale.LINK_OPTIONS
    kept = conninfo_to_dict(scale.link_dsn("host=h dbname=d keepalives_idle=30 tcp_user_timeout=0"))
    assert kept["keepalives_idle"] == "30" and kept["tcp_user_timeout"] == "0" and kept["keepalives"] == "1"


def test_link_dsn_leaves_empty_disabled_and_unparsable_dsns_alone():
    assert scale.link_dsn("") == ""
    assert scale.link_dsn("postgresql://a@b/c", {"CC_PG_LINK_OPTIONS": "0"}) == "postgresql://a@b/c"
    assert scale.link_dsn("not a = dsn = at all") == "not a = dsn = at all"


def test_the_proxy_dsn_carries_the_link_options(proxy, monkeypatch):
    from psycopg.conninfo import conninfo_to_dict
    got = scale.link_dsn(proxy._resolve_dsn({"CC_PROXY_DSN": "postgresql://u@h/d"}, ""))
    assert conninfo_to_dict(got)["tcp_user_timeout"] == "5000"
    src = (ps.DEMO / "cc_proxy.py").read_text(encoding="utf-8")
    assert 'dsn = _scale.link_dsn(_resolve_dsn(os.environ, _config_value("metrics_dsn", "")))' in src


# ── the single-use sweep ─────────────────────────────────────────────────────────────────────────────────────────

class _Conn:
    def __init__(self, counts):
        self.counts = list(counts)
        self.sql = []

    def execute(self, sql, *a):
        self.sql.append(sql)
        return SimpleNamespace(rowcount=self.counts.pop(0) if self.counts else 0)


def test_the_single_use_sweep_repeats_full_batches_up_to_the_cap():
    c = _Conn([scale.SWEEP_LIMIT] * 10)
    assert scale._sweep_single_use(c) == scale.SWEEP_LIMIT * scale.SINGLE_USE_SWEEP_BATCHES
    assert len(c.sql) == scale.SINGLE_USE_SWEEP_BATCHES and all("cc_single_use" in s for s in c.sql)


def test_the_single_use_sweep_stops_on_a_short_batch_or_out_of_time():
    c = _Conn([scale.SWEEP_LIMIT, 12, scale.SWEEP_LIMIT])
    assert scale._sweep_single_use(c) == scale.SWEEP_LIMIT + 12 and len(c.sql) == 2
    ticks = iter([0.0, 1.0, 2.0, 3.0])
    c = _Conn([scale.SWEEP_LIMIT] * 4)
    assert scale._sweep_single_use(c, clock=lambda: next(ticks)) == scale.SWEEP_LIMIT and len(c.sql) == 1


def test_the_sweep_keeps_up_with_the_scaling_test_load():
    from context_compiler import shared_sync
    per_s = scale.SINGLE_USE_SWEEP_BATCHES * scale.SWEEP_LIMIT / shared_sync.SWEEP_S
    assert per_s >= 2000 > 300  # the scaling test's peak: 100 requests/s x 3 replicas
    c = _Conn([0])
    scale.sweep(c)  # every table once, single-use stops after an empty batch
    assert len(c.sql) == 4


class _TxConn:
    """A connection recording statements and transaction boundaries; the advisory lock answers `lock`."""

    def __init__(self, lock=True, counts=()):
        self.lock, self.counts, self.log = lock, list(counts), []

    def execute(self, sql, *a):
        self.log.append(sql.split()[0] if "advisory" not in sql else "LOCK")
        if "advisory" in sql:
            return SimpleNamespace(fetchone=lambda: (self.lock,))
        return SimpleNamespace(rowcount=self.counts.pop(0) if self.counts and "cc_single_use" in sql else 0)

    def transaction(self):
        conn = self

        class _Tx:
            def __enter__(self):
                conn.log.append("BEGIN")

            def __exit__(self, *exc):
                conn.log.append("COMMIT" if exc[0] is None else "ROLLBACK")
        return _Tx()


class _OnePool:
    def __init__(self, conn):
        self.conn = conn

    def connection(self, timeout=None):
        conn = self.conn

        class _Ctx:
            def __enter__(self):
                return conn

            def __exit__(self, *exc):
                return False
        return _Ctx()


class _Part:
    def __init__(self, conn):
        self.conn, self.seen = conn, []

    def prepare(self, started):
        return True

    def execute(self, conn, ctx):
        conn.log.append("PART")

    def committed(self, ctx):
        self.seen.append(list(self.conn.log))

    def rolled_back(self, error):
        pass


def test_the_sweep_runs_after_the_tick_committed_each_batch_in_its_own_transaction():
    from context_compiler import shared_sync
    conn = _TxConn(counts=[scale.SWEEP_LIMIT, 7])
    part = _Part(conn)
    sync = shared_sync.SharedSync(_OnePool(conn), "px_a", [part], sweep_s=0)
    assert sync.tick() and sync.sweeps == 1
    tick_end = conn.log.index("COMMIT")
    assert conn.log[:tick_end + 1] == ["BEGIN", "SET", "PART", "COMMIT"]  # no sweep inside the tick
    assert part.seen == [conn.log[:tick_end + 1]]  # the read was applied before any sweep statement ran
    rest = conn.log[tick_end + 1:]
    txs = [rest[i:rest.index("COMMIT", i) + 1] for i in range(len(rest)) if rest[i] == "BEGIN"]
    assert txs[0][:3] == ["BEGIN", "SET", "LOCK"] and len(txs) == 3  # the rows, then 2 single-use batches
    assert all(t[1:3] == ["SET", "LOCK"] and t[-1] == "COMMIT" for t in txs)


def test_no_sweep_without_the_advisory_lock():
    from context_compiler import shared_sync
    conn = _TxConn(lock=False)
    sync = shared_sync.SharedSync(_OnePool(conn), "px_a", [_Part(conn)], sweep_s=0)
    assert sync.tick() and sync.sweeps == 0
    assert "DELETE" not in conn.log


def test_a_failed_sweep_batch_never_fails_the_tick():
    from context_compiler import shared_sync

    class Boom(_TxConn):
        def execute(self, sql, *a):
            if "cc_single_use" in sql:
                raise RuntimeError("statement timeout")
            return super().execute(sql, *a)
    conn = Boom()
    part = _Part(conn)
    sync = shared_sync.SharedSync(_OnePool(conn), "px_a", [part], sweep_s=0)
    assert sync.tick() and sync.sync_errors == 0 and len(part.seen) == 1 and sync.sweeps == 0


def test_the_checkpoint_sync_deadline_is_250ms_outside_the_scaling_harness():
    """G1 fix: CC_CHECKPOINT_SYNC_DEADLINE_S lengthens the read-through deadline / write-through wait only under
    CC_SCALE_TEST_HARNESS=1, never shortens it, and is capped at 30 s; production keeps 250 ms."""
    from context_compiler.checkpoint import SYNC_DEADLINE_ENV, sync_deadline_s
    h = {"CC_SCALE_TEST_HARNESS": "1"}
    assert sync_deadline_s(0.25, {SYNC_DEADLINE_ENV: "5"}) == 0.25
    assert sync_deadline_s(0.25, {**h, SYNC_DEADLINE_ENV: "5"}) == 5.0
    assert sync_deadline_s(0.25, {**h, SYNC_DEADLINE_ENV: "0.01"}) == 0.25
    assert sync_deadline_s(0.25, {**h, SYNC_DEADLINE_ENV: "999"}) == 30.0
    assert sync_deadline_s(0.25, {**h, SYNC_DEADLINE_ENV: "nan"}) == 0.25
    assert sync_deadline_s(0.25, {**h, SYNC_DEADLINE_ENV: "x"}) == 0.25
    assert sync_deadline_s(0.25, h) == 0.25


def test_a_read_that_finds_every_loader_busy_waits_for_one_within_its_deadline():
    """G1 fix: all loaders in use used to answer `busy` at once (a cold compile, and the conversation then stayed cold on
    that replica for its retry window: 23 turns of one conversation differed from k = 1 on a loaded runner). The read
    now waits for a free loader inside the same deadline and answers `busy` only when none frees up in time."""
    import threading
    import time
    from context_compiler.checkpoint_pg import PgStore
    st = PgStore("postgresql://unused", "proxy", load_deadline_s=0.5, loaders=1)
    st._read = lambda *a: "ok"  # no database needed: the loader answers at once
    try:
        assert st._slots.acquire(blocking=False)  # the only loader is in use ...
        threading.Timer(0.1, st._slots.release).start()  # ... and frees up after 100 ms
        t0 = time.monotonic()
        assert st.load("s", "ws", b"id", 0) == "ok"
        assert time.monotonic() - t0 < 0.45
        assert st._slots.acquire(blocking=False)  # in use for good: busy after the deadline, not before
        t0 = time.monotonic()
        assert st.load("s", "ws", b"id", 0) == "busy"
        assert 0.45 <= time.monotonic() - t0 < 1.5
    finally:
        st.close()


def test_link_dsn_sets_a_connect_timeout():
    """A pool reconnect must fail fast, not hang in connect(): without connect_timeout the pool recovered only
    ~70 s after the database returned (hardening, 2026-11-07)."""
    from psycopg.conninfo import conninfo_to_dict
    assert conninfo_to_dict(scale.link_dsn("postgresql://u:pw@h/cc"))["connect_timeout"] == "5"
    assert conninfo_to_dict(scale.link_dsn("host=h dbname=d connect_timeout=12"))["connect_timeout"] == "12"
