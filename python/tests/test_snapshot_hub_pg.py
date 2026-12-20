"""C3 R3 scale-out Task 3 (SO11, SO13): snapshot distribution on a scratch Postgres (never ccdb). Three replicas on
one database, in process: each has its own pool, its own `identity.AuthListener` (which also LISTENs `cc_snapshot`),
a `scale.SnapshotHub` (push from the listener, a version pull every second) and a `tool_access.ToolAccess` whose
policy cache asks `cc_scale`'s freshness gate. A grant write reaches every replica by push within 0.5 s, by the pull
within 1.2 s when notifications are dropped; with the database link cut (a TCP relay) an access decision denies
once its snapshot is unconfirmed for more than 5 s and never while the listener is healthy; a guard stop request
reaches the `GuardLoader` within 2 s. The hub's dispatch (by kind, all on a reset, stats) is checked without a
database."""
from __future__ import annotations

import time
import uuid

import pytest

from _scratch_pg import POSTGRES_DSN, requires_postgres, scratch_dsn
from _tcp_relay import TcpRelay
from context_compiler import catalog_store as store
from context_compiler import identity, scale, tool_access
from context_compiler import tool_access_store as tas

USERS = [("alice", "admin", True), ("bob", "viewer", True), ("carol", "viewer", True)]
TOOLS = {"tools": [{"name": "refund_payment", "input_schema": {"type": "object"}}]}
CAROL = {"org": "org_default", "workspace": "ws_default", "principal": "carol", "role": "viewer",
         "credential_id": None, "chain": ["carol"], "unattributed": False}


def _write(dsn, fn):
    import psycopg
    with psycopg.connect(dsn) as c:
        out = fn(c)
        c.commit()
    return out


def _allowed(ta) -> bool:
    """carol's request with refund_payment: True when it passes, False when it is withheld or refused."""
    try:
        out = ta.gate(CAROL, "anthropic_messages").filter(TOOLS)
    except tool_access.PolicyUnavailable:
        return False
    assert out["ok"] is True, out
    return not out["report"]["withheld"]


def _until(pred, timeout: float, step: float = 0.01) -> float:
    """Seconds until pred() held (polled every `step`); pytest.fail after `timeout`."""
    t0 = time.monotonic()
    while True:
        if pred():
            return time.monotonic() - t0
        if time.monotonic() - t0 > timeout:
            pytest.fail(f"not within {timeout} s")
        time.sleep(step)


# --- the hub without a database ---------------------------------------------------------------------------------------

class _Listener:
    def __init__(self, healthy=True):
        self.ok, self.sinks = healthy, []

    def healthy(self):
        return self.ok

    def add_snapshot_sink(self, sink):
        self.sinks.append(sink)


def test_the_hub_dispatches_by_kind_resets_all_and_counts():
    lst = _Listener()
    hub = scale.SnapshotHub(None, listener=lst)
    assert lst.sinks == [hub] and hub.healthy() is True
    seen = []
    hub.register("catalog", lambda: seen.append("catalog"))
    hub.register("rules", lambda: seen.append("rules"))
    hub.register("rules", lambda: 1 / 0)  # a failing callback never stops the others
    with pytest.raises(ValueError):
        hub.register("nope", lambda: None)
    hub.notify("catalog:7")
    assert seen == ["catalog"]
    hub.notify("rules:123")
    hub.notify("garbage")  # unknown kind or shape: every callback (never a missed invalidation)
    assert seen == ["catalog", "rules", "catalog", "rules"]
    seen.clear()
    hub.reset()
    assert sorted(seen) == ["catalog", "rules"]
    st = hub.status()
    assert st["kinds"]["catalog"]["version"] == 7 and st["kinds"]["catalog"]["pushes"] == 1
    assert st["kinds"]["rules"]["version"] == 123 and st["kinds"]["rules"]["pulls_moved"] == 0
    assert set(st["kinds"]) == set(scale.SNAPSHOT_KINDS)
    seen.clear()
    hub.push_paused = True
    hub.notify("catalog:8")
    assert seen == [] and hub.status()["kinds"]["catalog"]["version"] == 7
    lst.ok = False
    assert hub.healthy() is False and hub.confirm_age() is None


def test_a_late_or_repeated_push_invalidates_nothing_again():
    """A push of a version the hub already acted on (by a pull or an earlier push) runs no callback; a newer one
    does, and a payload without a version always does."""
    hub = scale.SnapshotHub(None, listener=_Listener())
    seen = []
    hub.register("catalog", lambda: seen.append("catalog"))
    hub.notify("catalog:7")
    hub.notify("catalog:7")
    hub.notify("catalog:6")
    assert seen == ["catalog"] and hub.status()["kinds"]["catalog"]["pushes"] == 3
    hub.notify("catalog:8")
    hub.notify("catalog")
    assert seen == ["catalog"] * 3 and hub.status()["kinds"]["catalog"]["version"] == 8


# --- three replicas on one database -------------------------------------------------------------------------------

@pytest.fixture
def dsn():
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    with scratch_dsn("cc_hub") as d:
        def world(c):
            from context_compiler.metrics.postgres import SCHEMA_SQL
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, USERS)
            c.commit()
            tas.register_tool(c, "ns_default", "tool", "refund_payment", "", "alice")
        _write(d, world)
        yield d


@pytest.fixture
def replicas(dsn):
    from psycopg_pool import ConnectionPool
    made = []

    def make(n=3, *, via=None, listen_via=None, pull_s=scale.PULL_S):
        out = []
        target = via.dsn(dsn) if via is not None else dsn
        listen_target = listen_via.dsn(dsn) if listen_via is not None else target
        for _ in range(n):
            pool = ConnectionPool(target, min_size=1, max_size=3, open=True, timeout=1.0)
            listener = identity.AuthListener(listen_target, "px_" + uuid.uuid4().hex[:12], lambda: None)
            hub = scale.SnapshotHub(pool, listener=listener, pull_s=pull_s)
            ta = tool_access.ToolAccess(pool, listener, mode="shared", hub=hub)
            made.append((ta, hub, listener, pool))
            out.append((ta, hub, listener))
        for _, hub, listener in out:
            assert listener.wait_healthy(10)
            _until(lambda h=hub: h.confirm_age() is not None, 5)
        return out

    yield make
    for ta, hub, listener, pool in made:
        hub.close()
        ta.close()
        listener.close()
        pool.close()


def test_read_versions_names_every_kind(dsn):
    import psycopg
    with psycopg.connect(dsn) as c:
        v = scale.read_versions(c)
        assert set(v) == set(scale.SNAPSHOT_KINDS) and v["catalog"] > 0
        c.execute("INSERT INTO cc_guard_stops (run_id, note) VALUES (%s, '')", (str(uuid.uuid4()),))
        c.commit()
        moved = scale.read_versions(c)
    assert moved["rules"] > v["rules"] and moved["catalog"] == v["catalog"]


def test_a_grant_reaches_three_replicas_by_push_within_half_a_second(dsn, replicas):
    reps = replicas(pull_s=60.0)  # no pull: only the push can deliver it
    for ta, _, _ in reps:
        assert _allowed(ta) is False  # warm: a snapshot without carol's grant, carol's facts cached
    pushes = [hub.status()["kinds"]["catalog"]["pushes"] for _, hub, _ in reps]
    t0 = time.monotonic()
    _write(dsn, lambda c: store.set_grant(c, "carol", "ns_default", "read", "alice"))  # no cc_auth: a new grant
    for ta, _, _ in reps:
        _until(lambda t=ta: _allowed(t), 0.5 - (time.monotonic() - t0) + 0.01, step=0.005)
    assert time.monotonic() - t0 <= 0.5
    assert [hub.status()["kinds"]["catalog"]["pushes"] for _, hub, _ in reps] > pushes


def test_with_notifications_dropped_the_pull_delivers_within_1_2_s(dsn, replicas):
    reps = replicas()
    for ta, hub, _ in reps:
        assert _allowed(ta) is False
        hub.push_paused = True
    t0 = time.monotonic()
    _write(dsn, lambda c: store.set_grant(c, "carol", "ns_default", "read", "alice"))
    for ta, _, _ in reps:
        _until(lambda t=ta: _allowed(t), 1.2 - (time.monotonic() - t0) + 0.01, step=0.01)
    assert time.monotonic() - t0 <= 1.2
    for _, hub, _ in reps:
        k = hub.status()["kinds"]["catalog"]
        assert k["pulls_moved"] >= 1 and k["age_s"] is not None and k["age_s"] <= 1.5


def _watch(ta, listener, seconds: float, unconfirmed_since: float) -> list:
    """Decisions every 50 ms for `seconds`: (seconds unconfirmed when the decision began, listener healthy then,
    allowed). A denial that waits for the pool returns up to a second later."""
    log, end = [], time.monotonic() + seconds
    while time.monotonic() < end:
        age, healthy = time.monotonic() - unconfirmed_since, listener.healthy()
        ok = _allowed(ta)
        log.append((age, healthy, ok))
        time.sleep(0.05)
    return log


def _denies_after_5_s_never_while_healthy(log: list) -> float:
    assert not [e for e in log if e[1] and not e[2]], "denied while the listener was healthy"
    denied = [age for age, _, ok in log if not ok]
    assert denied, "never denied"
    first = denied[0]
    # No answer from a snapshot unconfirmed for more than 5 s when the decision began, and once denied it stays
    # denied while the link is down (no stale answer comes back).
    assert not [age for age, _, ok in log if ok and age > 5.0 + 0.1], "allowed on a snapshot unconfirmed > 5 s"
    assert all(not ok for age, _, ok in log if age >= first)
    return first


def test_with_the_link_cut_decisions_deny_at_once(dsn, replicas):
    """A real cut (resets, refused connects): the listener notices at once, the gate denies at once."""
    relay = TcpRelay.for_dsn(dsn)
    try:
        (ta, hub, listener), = replicas(1, via=relay)
        _write(dsn, lambda c: store.set_grant(c, "carol", "ns_default", "read", "alice"))
        _until(lambda: _allowed(ta) and ta.policy.peek() is not None and ta.facts.size() == 1, 2)
        relay.cut()
        first = _denies_after_5_s_never_while_healthy(_watch(ta, listener, 3.0, time.monotonic()))
        assert first <= 1.5 and ta.policy.denials >= 1
    finally:
        relay.close()


def test_with_a_half_open_listener_link_decisions_deny_once_unconfirmed_over_5_s(dsn, replicas):
    """The listener's link goes silent without an error (no keepalive answer, no reset) and the pool's link is cut:
    decisions keep using the snapshot while the listener counts as healthy (its last keepalive is under 5 s old) and
    deny from the moment it is not, i.e. once the snapshot is unconfirmed for more than 5 s; never before."""
    pool_relay, listen_relay = TcpRelay.for_dsn(dsn), TcpRelay.for_dsn(dsn)
    try:
        (ta, hub, listener), = replicas(1, via=pool_relay, listen_via=listen_relay)
        pushes = hub.status()["kinds"]["catalog"]["pushes"]
        _write(dsn, lambda c: store.set_grant(c, "carol", "ns_default", "read", "alice"))
        # settled: the write's own push has arrived (no invalidation still in flight when the link goes) and the
        # policy rebuilt after it is the one in use
        _until(lambda: hub.status()["kinds"]["catalog"]["pushes"] > pushes and _allowed(ta)
               and ta.policy.peek() is not None and ta.facts.size() == 1, 3)
        listen_relay.stall()
        pool_relay.cut()
        confirmed = listener._ok_at  # the last keepalive that began before the link went silent
        assert confirmed is not None
        log = _watch(ta, listener, 7.0, confirmed)
        first = _denies_after_5_s_never_while_healthy(log)
        assert 4.9 <= first <= 5.0 + 0.5, first
        assert any(ok for age, _, ok in log if age > 3.0), "the snapshot was not used while the listener was healthy"
    finally:
        pool_relay.close()
        listen_relay.close()


def test_a_guard_stop_reaches_the_loader_within_2_s(dsn, replicas):
    from context_compiler.guard import RunawayGuard
    from context_compiler.guard_store import STOP_UPSERT_SQL, GuardLoader
    (ta, hub, _), = replicas(1)
    g = RunawayGuard()
    pool = ta.policy._pool
    loader = GuardLoader(g, pool.connection, boot=time.time(), interval=5.0, hub=hub).start()
    try:
        _until(lambda: loader.loaded_at is not None, 5)
        time.sleep(0.2)
        run = str(uuid.uuid4())
        t0 = time.monotonic()
        _write(dsn, lambda c: c.execute(STOP_UPSERT_SQL, (run, "stop")))
        _until(lambda: run in g._stops, 2.0)
        assert time.monotonic() - t0 <= 2.0
        assert loader.status()["stale"] is False
    finally:
        loader.stop()


def test_every_access_cache_registers_with_the_hub():
    """The gateway caches, the dashboard-side snapshot caches and the project snapshot cache drop on their kind."""
    from context_compiler import catalog_store, gateway_inbound, gateway_upstream, tool_access_api
    hub = scale.SnapshotHub(None, listener=_Listener())
    inbound = gateway_inbound.GatewayInbound(None, None, None, writer=False, hub=hub)
    upstream = gateway_upstream.GatewayUpstream(None, "https://api.anthropic.com", None, None, writer=False, hub=hub)
    snap, tools = catalog_store.SnapshotCache("shared"), tool_access_api._ToolSnapshotCache("shared")
    snap.register(hub)
    tools.register(hub)
    ident = identity.Identifier([], None)
    ident.attach_hub(hub)
    snap._snap, tools._entry, ident._project_cache._snap = object(), (1, object(), "allow"), object()
    gens = (inbound._gen, upstream._gen)
    hub.notify("gateway:5")
    assert (inbound._gen, upstream._gen) == (gens[0] + 1, gens[1] + 1)
    assert snap._snap is not None and tools._entry is not None
    hub.notify("catalog:9")
    assert inbound._gen == gens[0] + 2 and upstream._gen == gens[1] + 1
    assert snap._snap is None and tools._entry is None and ident._project_cache._snap is None
