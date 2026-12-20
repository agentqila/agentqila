"""C3 R3 scale-out Task 6 (SO15, SO27): gateway assertion nonces and relay hop markers are single-use across every
replica, through the shared `cc_single_use` table, and the store fails closed.

Each replica here is its own `GatewayInbound` with its own local set and its own pool, on one scratch Postgres (never
ccdb): one assertion sent to three replicas at once admits exactly one; a hop marker honoured on one replica is not
honoured on another (charged again); a cut database link (connections reset, or packets dropped through a fault
relay) refuses 503 `attribution_unavailable` and admits nothing; a row locked by another transaction makes the
250 ms statement timeout refuse within 0.3 s; the table holds 16-byte keyed digests, never a raw nonce or marker."""
from __future__ import annotations

import contextlib
import socket
import threading
import time
import types

import pytest

from _scratch_pg import POSTGRES_DSN, requires_postgres, scratch_dsn
from context_compiler import _core, gateway_core, scale
from context_compiler import gateway_inbound as gi, gateway_store as gs, gateway_upstream as gu
from context_compiler import identity
from context_compiler.identity import Refusal
from test_proxy_gateway_inbound import ASSERT_SECRET, HOP_SECRET, SECRETS, _register, _sign, _update, _world

pytestmark = requires_postgres

KEY = "5e" * 32
OTHER_KEY = "a7" * 32


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv(gs.LOOPBACK_ENV, "1")


# ── a fault relay: forward, reset every connection, or stall (drop packets, keep the sockets) ───────────────────

class Relay:
    def __init__(self, host, port):
        self.target = (host, port)
        self.mode = "forward"
        self._lsock = socket.socket()
        self._lsock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._lsock.bind(("127.0.0.1", 0))
        self._lsock.listen(64)
        self.port = self._lsock.getsockname()[1]
        self._socks, self._lock, self._closed = [], threading.Lock(), False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self._closed:
            try:
                c, _ = self._lsock.accept()
            except OSError:
                return
            if self.mode == "cut":
                c.close()
                continue
            try:
                u = socket.create_connection(self.target, timeout=5)
            except OSError:
                c.close()
                continue
            with self._lock:
                self._socks += [c, u]
            for a, b in ((c, u), (u, c)):
                threading.Thread(target=self._pipe, args=(a, b), daemon=True).start()

    def _pipe(self, a, b):
        try:
            while True:
                data = a.recv(65536)
                if not data:
                    break
                while self.mode == "stall" and not self._closed:
                    time.sleep(0.01)
                if self.mode == "cut" or self._closed:
                    break
                b.sendall(data)
        except OSError:
            pass
        for s in (a, b):
            with contextlib.suppress(OSError):
                s.close()

    def cut(self):
        self.mode = "cut"
        with self._lock:
            socks, self._socks = self._socks, []
        for s in socks:
            with contextlib.suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                s.close()

    def close(self):
        self._closed = True
        self.cut()
        with contextlib.suppress(OSError):
            self._lsock.close()


def _via_relay(dsn, port):
    """`dsn` (a URL or a `key=value` conninfo string) with its host and port replaced by 127.0.0.1:`port`."""
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    return make_conninfo(**{**conninfo_to_dict(dsn), "host": "127.0.0.1", "port": port})


def _target(dsn):
    from psycopg.conninfo import conninfo_to_dict
    info = conninfo_to_dict(dsn)
    return info.get("host") or "localhost", int(info.get("port") or 5432)


# ── the world: one database, replicas each with a pool, a resolver and a GatewayInbound ────────────────────────

class CountingStore:
    """A PostgresSingleUse that counts its inserts (a local replay must not reach it)."""

    def __init__(self, inner):
        self.inner, self.calls = inner, 0

    def insert(self, kind, value):
        self.calls += 1
        return self.inner.insert(kind, value)


@pytest.fixture(scope="module")
def db():
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    with scratch_dsn("cc_suse") as dsn:
        info = _world(dsn)
        yield {"dsn": dsn, **info}


@pytest.fixture
def replicas(db):
    """`make(single_use_dsn=None, key=KEY, hop_key=None)` -> a replica namespace; all closed at the end."""
    from psycopg_pool import ConnectionPool
    made = []

    def make(single_use_dsn=None, key=KEY, hop_key=None):
        pool = ConnectionPool(db["dsn"], min_size=1, max_size=6, open=True)
        su_pool = pool if single_use_dsn is None else ConnectionPool(single_use_dsn, min_size=1, max_size=4,
                                                                     open=True)
        r = identity.WorkspaceTokenResolver(pool, mode="shared", dsn=db["dsn"])
        assert r.listener.wait_healthy(10)
        store = CountingStore(scale.PostgresSingleUse(su_pool, key))
        inbound = gi.GatewayInbound(pool, r.listener, hop_key, writer=False,
                                    nonces=gi.SingleUse(shared=store, kind="nonce"),
                                    hops=gi.SingleUse(shared=store, kind="hop"))
        r.set_inbound(inbound)
        rep = types.SimpleNamespace(pool=pool, su_pool=su_pool, resolver=r, inbound=inbound, store=store)
        made.append(rep)
        return rep
    try:
        yield make
    finally:
        for rep in made:
            rep.inbound.close()
            rep.resolver.close() if hasattr(rep.resolver, "close") else None
            if rep.su_pool is not rep.pool:
                rep.su_pool.close()
            rep.pool.close()


def _rows(db):
    import psycopg
    with psycopg.connect(db["dsn"]) as c:
        return [(k, bytes(v)) for k, v in c.execute("SELECT kind, value_digest FROM cc_single_use").fetchall()]


def _clear_rows(db):
    import psycopg
    with psycopg.connect(db["dsn"]) as c:
        c.execute("DELETE FROM cc_single_use")
        c.commit()


def _call(rep, key, assertion=None):
    headers = {"x-api-key": key["token"]}
    if assertion is not None:
        headers["X-CC-Assertion"] = assertion
    return rep.resolver.resolve(headers, "127.0.0.1")


def _nonce(db, gid, assertion):
    v = gateway_core.assert_verify(assertion=assertion, secret=gateway_core.secret_b64(ASSERT_SECRET), gw=gid,
                                   now=int(time.time()))
    return str(v["claims"]["nonce"])


def _admitted(res):
    return not isinstance(res, Refusal)


def _replayed(rep):
    return rep.inbound.status()["assertion_reasons"].get("replayed", 0)


# ── nonces ───────────────────────────────────────────────────────────────────────────────────────────────────────

def test_one_assertion_sent_to_three_replicas_at_once_admits_exactly_one(db, replicas):
    gid, key = _register(db, mode="asserted")
    reps = [replicas() for _ in range(3)]
    for rep in reps:
        assert _call(rep, key, "v1.bad.mac") == Refusal(401, "invalid_assertion")  # warms the caches
    for _ in range(5):
        a = _sign(db, gid)
        before = sum(_replayed(r) for r in reps)
        results, start = [None] * 3, threading.Barrier(3)

        def go(i):
            start.wait()
            results[i] = _call(reps[i], key, a)
        threads = [threading.Thread(target=go, args=(i,)) for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert sum(map(_admitted, results)) == 1, results
        assert [r for r in results if not _admitted(r)] == [Refusal(401, "invalid_assertion")] * 2
        assert sum(_replayed(r) for r in reps) - before == 2  # the two others saw the nonce (seen_nonce)
    assert len([k for k, _ in _rows(db) if k == "nonce"]) >= 5


def test_a_local_replay_never_queries_and_a_value_costs_one_insert(db, replicas):
    gid, key = _register(db, mode="asserted")
    rep = replicas()
    a = _sign(db, gid)
    assert _admitted(_call(rep, key, a))
    assert rep.store.calls == 1  # SO3: one INSERT per inbound nonce
    assert _call(rep, key, a) == Refusal(401, "invalid_assertion")
    assert rep.store.calls == 1  # the local set answered: no query


def test_a_refused_request_burns_its_nonce_on_every_replica(db, replicas):
    gid, key = _register(db, mode="asserted", source_cidrs=["192.0.2.0/24"])
    a, b = replicas(), replicas()
    t = _sign(db, gid)
    assert _call(a, key, t) == Refusal(403, "gateway_source_not_allowed")  # inserted before the decision
    _update(db, gid, {"source_cidrs": []})
    b.inbound.clear()
    assert _call(b, key, t) == Refusal(401, "invalid_assertion")  # burned on replica a, refused on replica b
    assert _replayed(b) == 1


def test_a_cut_database_link_refuses_503_and_admits_nothing(db, replicas):
    gid, key = _register(db, mode="asserted")
    relay = Relay(*_target(db["dsn"]))
    try:
        rep = replicas(single_use_dsn=_via_relay(db["dsn"], relay.port))
        assert _admitted(_call(rep, key, _sign(db, gid)))  # through the relay while it forwards
        relay.cut()  # every connection reset, new ones refused
        for _ in range(3):
            t0 = time.monotonic()
            assert _call(rep, key, _sign(db, gid)) == Refusal(503, "attribution_unavailable")
            assert time.monotonic() - t0 < 1.0
        st = rep.inbound.status()
        assert st["single_use_unavailable"] == 3 and st["allowed"].get("asserted", 0) == 1
    finally:
        relay.close()


def test_a_stalled_database_link_refuses_503_within_the_deadline(db, replicas):
    gid, key = _register(db, mode="asserted")
    relay = Relay(*_target(db["dsn"]))
    try:
        rep = replicas(single_use_dsn=_via_relay(db["dsn"], relay.port))
        assert _admitted(_call(rep, key, _sign(db, gid)))
        relay.mode = "stall"  # packets held: the server never sees the statement, so only the client deadline acts
        for _ in range(3):
            t0 = time.monotonic()
            assert _call(rep, key, _sign(db, gid)) == Refusal(503, "attribution_unavailable")
            assert time.monotonic() - t0 < 0.5
        assert rep.inbound.status()["single_use_unavailable"] == 3
    finally:
        relay.close()


def test_a_locked_row_times_out_and_refuses_within_0_3_s(db, replicas):
    import psycopg
    gid, key = _register(db, mode="asserted")
    rep = replicas()
    assert _call(rep, key, "v1.bad.mac") == Refusal(401, "invalid_assertion")  # warm
    a = _sign(db, gid)
    digest = bytes.fromhex(_core.scale_single_use_digest(KEY, "nonce", _nonce(db, gid, a)))
    with psycopg.connect(db["dsn"]) as holder:  # another transaction inserted the digest and has not committed
        holder.execute("INSERT INTO cc_single_use (kind, value_digest, expires_at) "
                       "VALUES ('nonce', %s, NOW() + interval '120 seconds')", (digest,))
        t0 = time.monotonic()
        res = _call(rep, key, a)
        elapsed = time.monotonic() - t0
        holder.rollback()
    assert res == Refusal(503, "attribution_unavailable")
    assert elapsed < 0.3, elapsed
    assert rep.inbound.status()["single_use_unavailable"] == 1
    assert _call(rep, key, a) == Refusal(401, "invalid_assertion")  # burned locally: never a second admission


def test_without_a_single_use_key_every_nonce_is_refused(db, replicas):
    gid, key = _register(db, mode="asserted")
    rep = replicas(key=None)
    assert _call(rep, key, _sign(db, gid)) == Refusal(503, "attribution_unavailable")
    assert rep.inbound.status()["single_use_unavailable"] == 1


# ── hop markers ──────────────────────────────────────────────────────────────────────────────────────────────────

def _hop(hop_key, rid):
    return {"X-CC-Hop": gateway_core.hop_sign(key=hop_key, request_id=rid, iat=int(time.time()))["hop"]}


def test_a_hop_marker_honoured_on_one_replica_is_charged_on_another(db, replicas):
    hop_key = gu.hop_key_value({"env": "CC_TEST_HOP"}, env={"CC_TEST_HOP": HOP_SECRET})
    a, b = replicas(hop_key=hop_key), replicas(hop_key=hop_key)
    h = _hop(hop_key, "outer-cross-1")
    assert a.inbound.hop(h) == "outer-cross-1"
    assert b.inbound.hop(h) is None  # reused on another replica: charged again
    st = b.inbound.status()
    assert st["hop_reused"] == 1 and st["hop_rejected"] == 1 and st["hop_verified"] == 0
    assert b.inbound.hop(_hop(hop_key, "outer-cross-2")) == "outer-cross-2"


def test_a_cut_link_charges_a_hop_marker(db, replicas):
    hop_key = gu.hop_key_value({"env": "CC_TEST_HOP"}, env={"CC_TEST_HOP": HOP_SECRET})
    relay = Relay(*_target(db["dsn"]))
    try:
        rep = replicas(single_use_dsn=_via_relay(db["dsn"], relay.port), hop_key=hop_key)
        relay.cut()
        assert rep.inbound.hop(_hop(hop_key, "outer-cut-1")) is None  # not honoured: over-count, never under
        st = rep.inbound.status()
        assert st["hop_rejected"] == 1 and st["single_use_unavailable"] == 1 and st["hop_verified"] == 0
    finally:
        relay.close()


# ── at rest: keyed digests only ──────────────────────────────────────────────────────────────────────────────────

def test_the_table_holds_keyed_digests_never_a_raw_value(db, replicas):
    _clear_rows(db)
    hop_key = gu.hop_key_value({"env": "CC_TEST_HOP"}, env={"CC_TEST_HOP": HOP_SECRET})
    gid, key = _register(db, mode="asserted")
    rep = replicas(hop_key=hop_key)
    nonces = []
    for _ in range(4):
        a = _sign(db, gid)
        nonces.append(_nonce(db, gid, a))
        assert _admitted(_call(rep, key, a))
    markers = [f"outer-raw-{i}" for i in range(3)]
    for m in markers:
        assert rep.inbound.hop(_hop(hop_key, m)) == m
    rows = _rows(db)
    want = {("nonce", bytes.fromhex(_core.scale_single_use_digest(KEY, "nonce", n))) for n in nonces}
    want |= {("hop", bytes.fromhex(_core.scale_single_use_digest(KEY, "hop", m))) for m in markers}
    assert set(rows) == want and all(len(d) == 16 for _, d in rows)
    import psycopg
    with psycopg.connect(db["dsn"]) as c:  # every byte of the table, as Postgres stores it
        dump = b"".join(bytes(r[0]) for r in c.execute(
            "SELECT convert_to(t::text, 'UTF8') FROM cc_single_use t").fetchall())
        dump += b"".join(bytes(r[0]) for r in c.execute("SELECT value_digest FROM cc_single_use").fetchall())
    for raw in nonces + markers:
        for form in (raw.encode(), raw.encode().hex().encode(), raw[:12].encode()):
            assert form not in dump, raw
    # another key gives other digests: the stored value says nothing without the install's key
    assert _core.scale_single_use_digest(OTHER_KEY, "nonce", nonces[0]) not in dump.decode("latin-1")


def test_an_expired_row_admits_again_and_the_sweep_bounds_the_table(db):
    import psycopg
    from psycopg_pool import ConnectionPool
    _clear_rows(db)
    with ConnectionPool(db["dsn"], min_size=1, max_size=2, open=True) as pool:
        store = scale.PostgresSingleUse(pool, KEY, ttl_s=120)
        assert store.insert("nonce", "n-1") == "inserted"
        assert store.insert("nonce", "n-1") == "conflict"
        assert store.insert("hop", "n-1") == "inserted"  # kinds are separate
        with psycopg.connect(db["dsn"]) as c:
            c.execute("UPDATE cc_single_use SET expires_at = NOW() - interval '1 second'")
            c.commit()
        assert store.insert("nonce", "n-1") == "inserted"  # expired, not yet swept: a fresh value (as locally)
        with psycopg.connect(db["dsn"]) as c:
            c.execute("UPDATE cc_single_use SET expires_at = NOW() - interval '1 second'")
            scale.sweep(c)
            c.commit()
            assert c.execute("SELECT count(*) FROM cc_single_use").fetchone()[0] == 0


def test_the_store_bounds_waiting_inserts(db):
    from psycopg_pool import ConnectionPool
    relay = Relay(*_target(db["dsn"]))
    try:
        pool = ConnectionPool(_via_relay(db["dsn"], relay.port), min_size=1, max_size=2, open=True)
        store = scale.PostgresSingleUse(pool, KEY, max_pending=2)
        assert store.insert("nonce", "b-0") == "inserted"
        relay.mode = "stall"
        t0 = time.monotonic()
        outs = [store.insert("nonce", f"b-{i}") for i in range(1, 7)]
        assert set(outs) <= {"timeout", "error"} and "inserted" not in outs
        assert time.monotonic() - t0 < 6 * 0.4
        assert store.pending <= 2  # stalled inserts never pile up beyond the bound
    finally:
        relay.close()
    pool.close(timeout=5)


# ── key loading (SO15) and the fingerprint the replica publishes (SO27) ─────────────────────────────────────────

def test_the_single_use_key_is_the_env_key_else_derived_from_the_checkpoint_key():
    ck = "c4" * 32
    assert scale.single_use_key({"CC_SINGLE_USE_KEY": f"  {KEY.upper()} "}, ck) == KEY
    assert scale.single_use_key({}, ck) == _core.scale_single_use_derive_key(ck)
    assert scale.single_use_key({}, None) is None
    assert scale.single_use_key({"CC_SINGLE_USE_KEY": "not-hex"}, ck) is None  # malformed: none (fail closed)
    fps = scale.key_fingerprints({"single_use": scale.single_use_key({}, ck)})
    assert fps["single_use"] == _core.scale_single_use_fingerprint(_core.scale_single_use_derive_key(ck))
    assert KEY not in str(fps) and ck not in str(fps)


def test_without_a_shared_store_the_local_set_decides_as_before():
    now = [0.0]
    s = gi.SingleUse(ttl_s=120, max_items=2, clock=lambda: now[0])
    assert s.insert("x") is True and s.insert("x") is False
    assert s.insert("y") is True and s.insert("z") is gi.SingleUse.FULL


def test_the_outcome_is_cc_scale_s(monkeypatch):
    seen = []
    real = _core.scale_single_use_decide

    def spy(local_hit, shared):
        seen.append((local_hit, shared))
        return real(local_hit, shared)
    monkeypatch.setattr(_core, "scale_single_use_decide", spy)
    for answer, want in (("inserted", True), ("conflict", False), ("error", gi.SingleUse.UNAVAILABLE),
                         ("timeout", gi.SingleUse.UNAVAILABLE), ("bogus", gi.SingleUse.UNAVAILABLE)):
        s = gi.SingleUse(shared=types.SimpleNamespace(insert=lambda kind, value, a=answer: a), kind="nonce")
        assert s.insert("v") == want, answer
    assert ("inserted" in [x for _, x in seen]) and all(not hit for hit, _ in seen)


def test_the_proxy_wires_the_shared_store_in_shared_mode(db, monkeypatch):
    import proxy_session as ps
    from psycopg_pool import ConnectionPool
    proxy = ps.load_proxy("cc_proxy_single_use_test")
    monkeypatch.setenv("CC_SINGLE_USE_KEY", KEY)
    with ConnectionPool(db["dsn"], min_size=1, max_size=2, open=True) as pool:
        r = types.SimpleNamespace(set_inbound=lambda i: None, listener=None)
        inbound = proxy._start_gateway_inbound(types.SimpleNamespace(pool=pool, resolvers=[r]), "shared")
        try:
            assert isinstance(inbound.nonces.shared, scale.PostgresSingleUse) and inbound.nonces.kind == "nonce"
            assert inbound.hops.shared is inbound.nonces.shared and inbound.hops.kind == "hop"
            _clear_rows(db)
            assert inbound.nonces.insert("wired-1") is True and inbound.nonces.insert("wired-1") is False
            assert _rows(db) == [("nonce", bytes.fromhex(_core.scale_single_use_digest(KEY, "nonce", "wired-1")))]
            assert proxy._key_material({"CC_SINGLE_USE_KEY": KEY})["single_use"] == KEY  # the fingerprinted key
            assert inbound.status()["single_use_shared"] is True
        finally:
            inbound.close()
        assert proxy._start_gateway_inbound(types.SimpleNamespace(pool=pool, resolvers=[r]), "local") is None


def test_stored_expiry_carries_a_30_s_skew_margin(db):
    # Task 7 carry: a replica whose clock runs behind still finds the row while its own TTL window is open.
    from psycopg_pool import ConnectionPool
    with ConnectionPool(db["dsn"], min_size=1, max_size=4, open=True) as pool:
        su = scale.PostgresSingleUse(pool, KEY)
        assert su.insert("nonce", "skew-margin-probe") == "inserted"
        digest = bytes.fromhex(_core.scale_single_use_digest(KEY, "nonce", "skew-margin-probe"))
        with pool.connection() as c:
            left = c.execute("SELECT EXTRACT(EPOCH FROM expires_at - NOW()) FROM cc_single_use "
                             "WHERE kind = 'nonce' AND value_digest = %s", (digest,)).fetchone()[0]
    assert scale.SINGLE_USE_SKEW_S == 30
    assert scale.SINGLE_USE_TTL_S + 29 <= float(left) <= scale.SINGLE_USE_TTL_S + 30.5


def test_stalled_inserts_stay_below_the_pool_size():
    # Task 7 carry: stalled inserts never hold every connection of the identity pool they share.
    class FakePool:
        def __init__(self, n):
            self.max_size = n

    assert scale.PostgresSingleUse(FakePool(6), KEY).max_pending == 4
    assert scale.PostgresSingleUse(FakePool(2), KEY).max_pending == 1
    assert scale.PostgresSingleUse(FakePool(40), KEY).max_pending == scale.SINGLE_USE_MAX_PENDING
    assert scale.PostgresSingleUse(object(), KEY).max_pending == scale.SINGLE_USE_MAX_PENDING


def test_one_sweep_deletes_several_full_batches_of_expired_rows(db):
    """Task 13: the sweep repeats full batches (up to SINGLE_USE_SWEEP_BATCHES x SWEEP_LIMIT per sweep, within
    SINGLE_USE_SWEEP_S), so the table keeps up with ~2,000 inbound values per second; unexpired rows stay."""
    import psycopg
    _clear_rows(db)
    n = scale.SINGLE_USE_SWEEP_BATCHES * scale.SWEEP_LIMIT + 3000
    with psycopg.connect(db["dsn"]) as c:
        c.execute("""INSERT INTO cc_single_use (kind, value_digest, expires_at)
                     SELECT 'nonce', substring(decode(md5(g::text), 'hex') from 1 for 16),
                            NOW() - interval '1 minute' FROM generate_series(1, %s) g""", (n,))
        c.execute("INSERT INTO cc_single_use (kind, value_digest, expires_at) VALUES ('hop', %s, "
                  "NOW() + interval '1 minute')", (b"\x07" * 16,))
        c.commit()
        c.execute("SET statement_timeout = '1s'")  # the tick's limit applies to each batch
        scale.sweep(c)
        c.commit()
        left = c.execute("SELECT kind, COUNT(*) FROM cc_single_use GROUP BY kind ORDER BY kind").fetchall()
    capped = n - scale.SINGLE_USE_SWEEP_BATCHES * scale.SWEEP_LIMIT
    assert dict(left).get("hop") == 1
    assert 0 < dict(left).get("nonce", 0) <= n - scale.SWEEP_LIMIT  # more than one batch went in one sweep
    assert dict(left).get("nonce", 0) >= capped  # never more than the cap
    _clear_rows(db)
