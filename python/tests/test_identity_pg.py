"""identity.py on a scratch Postgres database (never ccdb): the workspace token resolver, its cache, the cc_auth
listener and revocation across replicas (two resolvers on one database are two proxy replicas), the failure limiter
and header stripping (spec 6.2-6.4)."""
from __future__ import annotations

import contextlib
import re
import time

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog, catalog_store as store, identity, workspace_store as ws

pytestmark = requires_postgres

USERS = [("alice", "admin", True), ("bob", "viewer", True), ("carol", "operator", True)]


class CountingPool:
    """A pool wrapper counting token lookups; `down = True` makes every checkout fail like an unreachable DB."""

    def __init__(self, pool):
        self._pool, self.lookups, self.down = pool, 0, False
        self.conninfo = pool.conninfo

    @contextlib.contextmanager
    def connection(self, timeout=None):
        import psycopg
        if self.down:
            raise psycopg.OperationalError("down")
        with self._pool.connection(timeout=timeout) as conn:
            yield _CountingConn(conn, self)


class _CountingConn:
    def __init__(self, conn, owner):
        self._conn, self._owner = conn, owner

    def execute(self, sql, *a, **k):
        if "FROM cc_workspace_tokens t" in str(sql):
            self._owner.lookups += 1
        return self._conn.execute(sql, *a, **k)

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.fixture
def dsn():
    with scratch_dsn("cc_id") as d:
        import psycopg
        from context_compiler.metrics.postgres import SCHEMA_SQL
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, USERS)
            c.commit()
        yield d


@pytest.fixture
def pool(dsn):
    from psycopg_pool import ConnectionPool
    p = ConnectionPool(dsn, min_size=1, max_size=4, open=True)
    yield CountingPool(p)
    identity.close_auth_events()
    p.close()


@pytest.fixture
def resolvers():
    made = []

    def make(pool, **kw):
        kw.setdefault("mode", "shared")
        r = identity.WorkspaceTokenResolver(pool, **kw)
        made.append(r)
        if r.listener is not None:
            assert r.listener.wait_healthy(10)
        return r

    yield make
    for r in made:
        r.close()


def _write(dsn, fn):
    import psycopg
    with psycopg.connect(dsn) as c:
        out = fn(c)
        c.commit()
    return out


def _token(dsn, principal="bob", workspace="ws_default", name="t"):
    return _write(dsn, lambda c: ws.create_token(c, workspace, principal, name, 30, None, actor=principal))["token"]


def _epoch(dsn) -> int:
    return _write(dsn, lambda c: int(c.execute("SELECT epoch FROM cc_auth_meta").fetchone()[0]))


def _until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def test_a_valid_token_resolves_to_its_workspace_and_principal(dsn, pool, resolvers):
    tok = _token(dsn)
    r = resolvers(pool)
    assert r.claims({"x-api-key": tok})
    assert not r.claims({"x-api-key": "sk-ant-xyz", "Authorization": "Bearer sub-oauth"})
    for headers in ({"x-api-key": tok}, {"Authorization": f"Bearer {tok}"}, {"X-CC-Token": tok},
                    {"x-api-key": tok, "X-CC-Token": tok}):
        out = r.resolve(headers, "10.0.0.1")
        assert isinstance(out, identity.Identity), out
        assert out.workspace == "ws_default" and out.org == "org_default"
        assert out.principal["sub"] == "bob" and out.chain == ("bob",)
        assert out.credential_id == tok[5:21] and out.kind == "workspace_token"
        assert out.role == "viewer"
        assert out.principal["memberships"] == [{"workspace": "ws_default", "ws_role": "operator", "via": None}]
    roles = resolvers(pool, listen=False, role_of={"bob": "operator"}.get)
    assert roles.resolve({"x-api-key": tok}, "10.0.0.1").role == "operator"
    assert tok not in repr(r.status())


def test_each_refusal_reason(dsn, pool, resolvers):
    r = resolvers(pool)
    good = _token(dsn, "bob")

    def reason(headers):
        out = r.resolve(headers, "10.0.0.2")
        assert isinstance(out, identity.Refusal), out
        return out.status, out.reason

    unknown = catalog.token_mint()["token"]
    wrong = good[:22] + catalog.token_mint()["token"][22:]
    for bad in ("ccwt_zz", "ccwt_" + "0" * 16 + "_short", unknown, wrong):
        assert reason({"x-api-key": bad}) == (401, "invalid_credential")
    assert reason({"x-api-key": good, "X-CC-Token": unknown}) == (401, "ambiguous_credential")

    revoked = _token(dsn, "bob", name="revoked")
    _write(dsn, lambda c: ws.revoke_token(c, revoked[5:21], "alice"))
    assert reason({"x-api-key": revoked}) == (401, "token_revoked")

    expired = _token(dsn, "bob", name="expired")
    _write(dsn, lambda c: c.execute("UPDATE cc_workspace_tokens SET expires_at = NOW() - INTERVAL '1 day' "
                                    "WHERE token_id = %s", (expired[5:21],)))
    assert reason({"x-api-key": expired}) == (401, "token_expired")

    carol = _token(dsn, "carol")
    _write(dsn, lambda c: ws.set_principal_status(c, "carol", "disabled", "alice"))
    assert reason({"x-api-key": carol}) == (401, "principal_disabled")

    alice = _token(dsn, "alice")
    _write(dsn, lambda c: ws.remove_member(c, "ws_default", "alice", "alice"))
    assert reason({"Authorization": f"Bearer {alice}"}) == (401, "not_a_member")

    wid = _write(dsn, lambda c: ws.create_workspace(c, "Payments", "", [{"catalog": "cat_default",
                                                                          "access": "read_write"}],
                                                    None, ["bob"], [], False, "alice"))
    archived = _token(dsn, "bob", wid)
    assert isinstance(r.resolve({"x-api-key": archived}, "10.0.0.2"), identity.Identity)
    _write(dsn, lambda c: ws.update_workspace(c, wid, "alice", status="archived"))
    assert _until(lambda: r.status()["cache_size"] == 0)
    assert reason({"x-api-key": archived}) == (401, "workspace_archived")

    assert isinstance(r.resolve({"x-api-key": good}, "10.0.0.2"), identity.Identity)
    outcomes = r.status()["outcomes"]
    assert outcomes["invalid_credential"] == 4 and outcomes["not_a_member"] == 1


def test_the_cache_serves_a_hit_without_a_query(dsn, pool, resolvers):
    tok = _token(dsn)
    r = resolvers(pool)
    unknown = catalog.token_mint()["token"]
    assert isinstance(r.resolve({"x-api-key": tok}, "a"), identity.Identity)
    assert pool.lookups == 1
    for _ in range(5):
        assert isinstance(r.resolve({"x-api-key": tok}, "a"), identity.Identity)
    assert pool.lookups == 1 and r.status()["cache_hits"] == 5
    # Unknown ids are never cached: every presentation is looked up.
    r.resolve({"x-api-key": unknown}, "b")
    r.resolve({"x-api-key": unknown}, "b")
    assert pool.lookups == 3
    # The TTL bounds an entry's life.
    now = [time.time()]
    t2 = resolvers(pool, clock=lambda: now[0], ttl=60.0)
    t2.resolve({"x-api-key": tok}, "c")
    now[0] += 59
    t2.resolve({"x-api-key": tok}, "c")
    assert pool.lookups == 4
    now[0] += 2
    t2.resolve({"x-api-key": tok}, "c")
    assert pool.lookups == 5


def test_a_notification_clears_the_cache_on_both_replicas_and_acks(dsn, pool, resolvers):
    import psycopg
    tok = _token(dsn)
    a, b = resolvers(pool), resolvers(pool)
    for r in (a, b):
        assert isinstance(r.resolve({"x-api-key": tok}, "a"), identity.Identity)
        assert r.status()["cache_size"] == 1
    rows = _write(dsn, lambda c: c.execute("SELECT replica_id FROM cc_dataplane_replicas ORDER BY 1").fetchall())
    assert sorted(x[0] for x in rows) == sorted([a.replica_id, b.replica_id])

    started = time.monotonic()
    epoch = _write(dsn, lambda c: (ws.revoke_token(c, tok[5:21], "alice"), _epoch_of(c))[1])
    ack = identity.wait_for_ack(lambda: psycopg.connect(dsn, autocommit=True), epoch, timeout=3.0)
    elapsed = time.monotonic() - started
    assert ack == {"acked": 2, "pending": 0}
    print(f"\nrevoke acknowledgement with 2 replicas: {elapsed * 1000:.1f} ms")
    for r in (a, b):
        assert r.status()["cache_size"] == 0 and r.status()["auth_epoch"] >= epoch
        out = r.resolve({"x-api-key": tok}, "a")
        assert out == identity.Refusal(401, "token_revoked")


def _epoch_of(c) -> int:
    return int(c.execute("SELECT epoch FROM cc_auth_meta").fetchone()[0])


def test_wait_for_ack_reports_pending_for_a_silent_replica(dsn, pool, resolvers):
    import psycopg
    resolvers(pool)
    _write(dsn, lambda c: c.execute(
        """INSERT INTO cc_dataplane_replicas (replica_id, heartbeat_at, auth_epoch) VALUES
           ('px_silent', NOW(), 0), ('px_gone', NOW() - INTERVAL '1 minute', 0)"""))
    epoch = _write(dsn, ws.withdraw)
    ack = identity.wait_for_ack(lambda: psycopg.connect(dsn, autocommit=True), epoch, timeout=0.5)
    assert ack == {"acked": 1, "pending": 1}
    # A row silent for more than a day is deleted when a replica starts.
    _write(dsn, lambda c: c.execute("UPDATE cc_dataplane_replicas SET heartbeat_at = NOW() - INTERVAL '2 days' "
                                    "WHERE replica_id = 'px_gone'"))
    resolvers(pool)
    ids = _write(dsn, lambda c: [x[0] for x in c.execute("SELECT replica_id FROM cc_dataplane_replicas")])
    assert "px_gone" not in ids and "px_silent" in ids


def test_without_a_healthy_listener_every_request_is_looked_up(dsn, pool, resolvers):
    import psycopg
    tok = _token(dsn)
    r = resolvers(pool, reconnect_s=3.0)
    r.resolve({"x-api-key": tok}, "a")
    r.resolve({"x-api-key": tok}, "a")
    assert pool.lookups == 1
    pid = r.listener.backend_pid()
    with psycopg.connect(dsn, autocommit=True) as c:
        app = c.execute("SELECT application_name FROM pg_stat_activity WHERE pid = %s", (pid,)).fetchone()[0]
        assert app == r.listener.application_name
        assert c.execute("SELECT pg_terminate_backend(%s)", (pid,)).fetchone()[0] is True
    assert _until(lambda: not r.listener.healthy(), 6)
    assert r.status()["listener_ok"] is False
    for i in range(3):
        assert isinstance(r.resolve({"x-api-key": tok}, "a"), identity.Identity)
        assert pool.lookups == 2 + i
    # Recovery: the cache was cleared once and is used again.
    assert r.listener.wait_healthy(10)
    assert r.listener.connects == 2
    r.resolve({"x-api-key": tok}, "a")
    r.resolve({"x-api-key": tok}, "a")
    assert pool.lookups == 5


def test_the_database_down_with_no_usable_cache_is_503(dsn, pool, resolvers):
    tok = _token(dsn)
    r = resolvers(pool, listen=False)
    assert isinstance(r.resolve({"x-api-key": tok}, "a"), identity.Identity)
    pool.down = True
    # Without a listener the cache is never usable.
    for _ in range(25):
        assert r.resolve({"x-api-key": tok}, "a") == identity.Refusal(503, "attribution_unavailable")
    # A 503 is not the caller's failure: the limiter did not count it.
    pool.down = False
    assert isinstance(r.resolve({"x-api-key": tok}, "a"), identity.Identity)
    # A real unreachable server: the pool cannot connect.
    from psycopg_pool import ConnectionPool
    dead = ConnectionPool("postgresql://postgres:x@127.0.0.1:9/postgres?connect_timeout=1", min_size=0, max_size=1,
                          open=False)
    dead.open(wait=False)
    try:
        r2 = resolvers(dead, listen=False, last_used=False)
        assert r2.resolve({"x-api-key": tok}, "a") == identity.Refusal(503, "attribution_unavailable")
    finally:
        dead.close()


def test_the_21st_failure_from_one_address_is_429(dsn, pool, resolvers):
    tok = _token(dsn)
    r = resolvers(pool)
    unknown = catalog.token_mint()["token"]
    for _ in range(20):
        assert r.resolve({"x-api-key": unknown}, "10.9.9.9") == identity.Refusal(401, "invalid_credential")
    assert r.resolve({"x-api-key": unknown}, "10.9.9.9") == identity.Refusal(429, "too_many_auth_failures")
    # Blocked: even a valid token from that address waits; another address is unaffected.
    assert r.resolve({"x-api-key": tok}, "10.9.9.9") == identity.Refusal(429, "too_many_auth_failures")
    assert isinstance(r.resolve({"x-api-key": tok}, "10.9.9.8"), identity.Identity)
    # Successes never count as failures.
    for _ in range(30):
        assert isinstance(r.resolve({"x-api-key": tok}, "10.9.9.7"), identity.Identity)


def test_strip_removes_every_cc_credential_and_keeps_a_subscription_bearer():
    tok = "ccwt_" + "a" * 16 + "_" + "b" * 43
    other = "ccwt_" + "c" * 16 + "_" + "d" * 43
    headers = {"X-CC-Token": tok, "Authorization": "Bearer sk-ant-oat01-subscription",
               "Content-Type": "application/json", "anthropic-version": "2023-06-01"}
    assert identity.presented_tokens(headers) == [tok]
    assert identity.strip_cc_credentials(headers) == {"Authorization": "Bearer sk-ant-oat01-subscription",
                                                      "Content-Type": "application/json",
                                                      "anthropic-version": "2023-06-01"}
    headers = {"x-api-key": tok, "authorization": f"bearer  {other}", "x-cc-token": "garbage", "X-Other": tok}
    assert identity.presented_tokens(headers) == [tok, other]
    assert identity.strip_cc_credentials(headers) == {}
    # http.client / email.message headers (case-insensitive, possibly repeated).
    from email.message import Message
    m = Message()
    m["X-Api-Key"] = tok
    m["Accept"] = "*/*"
    assert identity.presented_tokens(m) == [tok]
    assert identity.strip_cc_credentials(m) == {"Accept": "*/*"}
    assert identity.presented_tokens({"x-api-key": "sk-ant-api03-key"}) == []


def test_last_used_and_auth_events_are_written_off_the_request_path(dsn, pool, resolvers):
    tok = _token(dsn)
    r = resolvers(pool)
    for _ in range(3):
        r.resolve({"x-api-key": tok}, "a")
    assert _until(lambda: _write(dsn, lambda c: c.execute(
        "SELECT last_used_at FROM cc_workspace_tokens WHERE token_id = %s", (tok[5:21],)).fetchone()[0]) is not None)
    assert r._last_used.writes == 1
    identity.record_auth_event(pool, "token_revoked", "ws_default", tok[5:21])
    identity.record_auth_event(pool, "token_revoked", "ws_default", tok)  # a token is never recorded
    identity.close_auth_events(pool)
    rows = _write(dsn, lambda c: c.execute(
        "SELECT outcome, workspace_id, token_id, count FROM cc_auth_events ORDER BY token_id").fetchall())
    assert rows == [("token_revoked", "ws_default", "", 1), ("token_revoked", "ws_default", tok[5:21], 1)]


def test_no_token_secret_is_logged_or_stored(dsn, pool, resolvers, caplog):
    import psycopg
    caplog.set_level("DEBUG")
    tok = _token(dsn)
    r = resolvers(pool)
    r.resolve({"x-api-key": tok}, "a")
    r.resolve({"x-api-key": tok[:22] + "x" * 43}, "a")
    pool.down = True
    r.listener.close()
    r.resolve({"x-api-key": tok}, "a")
    pool.down = False
    identity.close_auth_events()
    secret = re.compile(r"ccwt_[0-9a-f]{16}_")
    assert not secret.search(caplog.text)
    assert not secret.search(repr(r.status()))
    with psycopg.connect(dsn) as c:
        for t in ("cc_dataplane_replicas", "cc_auth_events", "cc_workspace_tokens"):
            assert not secret.search(repr(c.execute(f"SELECT * FROM {t}").fetchall()))


def test_a_service_principal_token_resolves_with_its_kind(dsn, pool, resolvers):
    def add_sp(c):
        c.execute("INSERT INTO cc_principals (principal_id, kind, display_name) VALUES ('sp_ci', 'service_principal', 'CI')")
        ws.set_member(c, "ws_default", "sp_ci", "user", "alice")
    _write(dsn, add_sp)
    tok = _token(dsn, "sp_ci")
    out = resolvers(pool).resolve({"x-api-key": tok}, "a")
    assert isinstance(out, identity.Identity), out
    assert out.principal["kind"] == "service_principal" and out.principal_id == "sp_ci"
    assert isinstance(resolvers(pool).resolve({"x-api-key": _token(dsn)}, "a"), identity.Identity)


def test_a_gateway_key_is_refused_by_the_plain_resolver(dsn, pool, resolvers):
    """G9/G13: a gateway key is accepted only through its gateway's inbound policy, never as a workspace token."""
    from context_compiler import gateway_store as gs, idp_store

    def add(c):
        sp = idp_store.create_service_principal(c, "gw", "alice")["principal_id"]
        ws.set_member(c, "ws_default", sp, "user", "alice")
        gid = gs.create_gateway(c, "org_default", {"name": "g", "kind": "litellm", "base_url": "https://gw.example.com",
                                                   "inbound": True, "principal_id": sp}, "alice")
        return gs.issue_gateway_key(c, gid, "ws_default", "k", "alice")["token"]
    tok = _write(dsn, add)
    r = resolvers(pool)
    for _ in range(2):  # the second answer comes from the cache
        out = r.resolve({"x-api-key": tok}, "10.0.0.9")
        assert isinstance(out, identity.Refusal) and (out.status, out.reason) == (403, "gateway_not_inbound"), out
    assert r.status()["outcomes"]["gateway_not_inbound"] == 2
    assert all(re.fullmatch(r"[a-z_]{1,32}", o) for o in identity.GATEWAY_OUTCOMES)
    assert isinstance(r.resolve({"x-api-key": _token(dsn)}, "10.0.0.9"), identity.Identity)


class _SlowConn:
    """A listener connection whose round trip takes `delay` seconds (an answer held up on the network)."""

    def __init__(self, delay):
        self.delay = delay

    def execute(self, *a, **k):
        time.sleep(self.delay)


def _bare_listener(health_s=0.3):
    lst = object.__new__(identity.AuthListener)  # no thread: _keepalive driven by hand
    lst.replica_id, lst.kind, lst._epoch, lst.health_s = "px_t", "proxy", 0, health_s
    lst._ok_at, lst._stop = None, __import__("threading").Event()
    lst.clears = 0

    def clear():
        lst.clears += 1
    lst._on_invalidate = clear
    return lst


def test_listener_health_counts_from_the_keepalive_start_and_recovery_clears_once():
    lst = _bare_listener(health_s=0.3)
    lst._keepalive(_SlowConn(0.0))
    assert lst.healthy() and lst.clears == 1  # first success after unhealthy: cleared once
    lst._keepalive(_SlowConn(0.0))
    assert lst.clears == 1  # healthy -> healthy: no clear
    # An answer delayed past the health window never makes the replica healthy (its heartbeat is that old).
    lst._keepalive(_SlowConn(0.35))
    assert not lst.healthy()
    # Recovery on the same connection clears the cache before the cache is usable again.
    before = lst.clears
    lst._keepalive(_SlowConn(0.0))
    assert lst.healthy() and lst.clears == before + 1


def test_the_cache_is_bounded(dsn, pool, resolvers, monkeypatch):
    monkeypatch.setattr(identity.WorkspaceTokenResolver, "MAX_CACHE", 2)
    toks = [_token(dsn, name=f"t{i}") for i in range(3)]
    r = resolvers(pool)
    for t in toks:
        assert isinstance(r.resolve({"x-api-key": t}, "a"), identity.Identity)
    assert r.status()["cache_size"] == 2
    lookups = pool.lookups
    assert isinstance(r.resolve({"x-api-key": toks[2]}, "a"), identity.Identity)
    assert pool.lookups == lookups + 1  # not cached: looked up again, still resolved


def test_the_inbound_path_takes_gateway_keys_and_a_user_token_must_be_a_person(dsn, pool, resolvers):
    """C3 R3 Task 7: with an inbound path the resolver hands a gateway key (or any credential with a forwarded identity
    header) to it; X-CC-User-Token resolves only to a person's own workspace token, never a gateway key or an SP's."""
    from context_compiler import gateway_inbound as gi, gateway_store as gs, idp_store

    def add(c):
        sp = idp_store.create_service_principal(c, "gw", "alice")["principal_id"]
        other = idp_store.create_service_principal(c, "other", "alice")["principal_id"]
        for p in (sp, other):
            ws.set_member(c, "ws_default", p, "user", "alice")
        gid = gs.create_gateway(c, "org_default", {"name": "g", "kind": "litellm", "base_url": "https://gw.example.com",
                                                   "inbound": True, "inbound_identity": "user_token",
                                                   "principal_id": sp}, "alice")
        key = gs.issue_gateway_key(c, gid, "ws_default", "k", "alice")["token"]
        sp_tok = ws.create_token(c, "ws_default", other, "t", None, None, actor="alice", kind="sp_access",
                                 expires_minutes=60)["token"]
        return sp, gid, key, sp_tok
    sp, gid, key, sp_tok = _write(dsn, add)
    bob = _token(dsn)
    r = resolvers(pool, listen=False)
    r.set_inbound(gi.GatewayInbound(pool, None, writer=False))
    out = r.resolve({"x-api-key": key, "X-CC-User-Token": bob}, "10.0.0.9")
    assert isinstance(out, identity.Identity), out
    assert out.chain == ("bob", sp) and out.principal_id == "bob" and out.kind == "gateway_key"
    assert out.gateway == {"gateway_id": gid, "mode": "user_token", "attributed": "user_token", "relay_of": None,
                           "call_id": None}  # no X-CC-Gateway-Call-Id header sent (3a8e4131)
    for user in (key, sp_tok):
        out = r.resolve({"x-api-key": key, "x-cc-user-token": user}, "10.0.0.9")
        assert (out.status, out.reason) == (403, "forwarded_identity_not_permitted"), out
    out = r.resolve([("x-api-key", key), ("X-CC-User-Token", bob), ("x-CC-user-TOKEN", bob)], "10.0.0.9")
    assert (out.status, out.reason) == (400, "ambiguous_forwarded_identity")
    out = r.resolve({"x-api-key": bob, "X-CC-Assertion": "v1.a.b"}, "10.0.0.9")  # an ordinary token + a header
    assert (out.status, out.reason) == (403, "forwarded_identity_not_permitted")
    assert isinstance(r.resolve({"x-api-key": bob}, "10.0.0.9"), identity.Identity)  # without one: as before
    # the user token is not a second credential of the caller, and none of the headers is ever forwarded
    h = {"x-api-key": key, "X-CC-User-Token": bob, "X-CC-Assertion": "v1.a.b", "x-cc-hop": "v1.r.1.x", "keep": "1"}
    assert identity.presented_tokens(h) == [key]
    assert identity.strip_cc_credentials(h) == {"keep": "1"}
    assert identity.forwarded_counts(h) == {"user_token": 1, "assertion": 1, "hop": 1}
