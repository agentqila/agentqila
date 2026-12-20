"""Connect your first agent, Task 4: the proxy reads a provider key stored in the console (sealed in cc_provider_keys)
at request time. A row's own credential beats a stored key, a stored key beats the environment key, an account backend
never gets one, and any failure (no database, missing table, no CC_ENCRYPTION_KEY) keeps today's behaviour. Stub
database only: never the live proxy, a real provider or ccdb."""
import contextlib
import json
import logging
from types import SimpleNamespace

import pytest

from context_compiler import _core
from context_compiler import provider_keys as PK
from context_compiler import upstream_routes as ur
from context_compiler.upstream_deadline import Timeouts
from test_instance_settings_api import TEST_KEY
from test_proxy_multi_upstream import (  # noqa: F401 - fixtures
    ANT_KEY, OAI_KEY, _claude, _codex, _doc, _serve, fakes, proxy)

STORED_ANT = "sk-ant-api03-STOREDSTOREDSTORED0001"
STORED_OAI = "sk-proj-STOREDSTOREDSTOREDSTORED0002"


class _Cur:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class StubConn:
    def __init__(self, db):
        self.db = db

    def execute(self, sql, params=()):
        self.db.queries += 1
        if self.db.fail:
            raise self.db.fail
        v = self.db.rows.get(params[0])
        return _Cur((v,) if v else None)


class StubPool:
    """Stands for the proxy's metrics pool: `rows` maps family -> sealed value."""

    def __init__(self):
        self.rows, self.fail, self.down, self.queries, self.timeouts = {}, None, False, 0, []

    def put(self, family, raw):
        self.rows[family] = _core.provider_key_seal(family, raw, TEST_KEY)

    @contextlib.contextmanager
    def connection(self, timeout=None):
        self.timeouts.append(timeout)
        if self.down:
            raise OSError("down")
        yield StubConn(self)


@pytest.fixture
def pool(proxy, monkeypatch):
    p = StubPool()
    monkeypatch.setenv("CC_ENCRYPTION_KEY", TEST_KEY)
    monkeypatch.setattr(proxy, "_stored_key_pool", lambda: p)
    monkeypatch.setattr(proxy, "_STORED_KEY_CACHE", {})
    monkeypatch.setattr(proxy, "_STORED_KEY_REFRESHING", set(), raising=False)
    # The tests below written for the first slice cover the stored-beats-env behaviour, which is mode `on` now.
    monkeypatch.setattr(proxy, "STORED_KEYS_MODE", "on", raising=False)
    return p


def _table(a, o, doc=None, env=None):
    t = ur.Table.from_text(json.dumps(doc or _doc(a, o)), sandbox=True, env=env or {},
                           default_keys={"anthropic": ANT_KEY, "openai": OAI_KEY}, base_timeouts=Timeouts())
    assert t.ok, t.audit
    return t


@contextlib.contextmanager
def _table_proxy(proxy, monkeypatch, a, o, doc=None, env=None):
    from context_compiler import client_profiles
    client_profiles.reset()
    srv = _serve(proxy, monkeypatch, _table(a, o, doc, env))
    try:
        yield srv.server_address[:2]
    finally:
        srv.shutdown()
        srv.server_close()
        _core.upstreams_reset()
        client_profiles.reset()


@contextlib.contextmanager
def _legacy_proxy(proxy, monkeypatch, a):
    import threading
    from http.server import ThreadingHTTPServer
    monkeypatch.setattr(proxy, "UPSTREAMS", None)
    monkeypatch.setattr(proxy, "ANTHROPIC_API", a.host)
    monkeypatch.setattr(proxy, "UPSTREAM_SCHEME", "http")
    monkeypatch.setattr(proxy, "API_KEY", ANT_KEY)
    monkeypatch.setattr(proxy, "cbe", None)
    monkeypatch.setattr(proxy, "VAULT_ENABLED", False)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), proxy.CCProxyHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv.server_address[:2]
    finally:
        srv.shutdown()
        srv.server_close()


# ── precedence ──

def test_stored_key_beats_env_key(proxy, pool, fakes, monkeypatch):
    a, o = fakes
    pool.put("anthropic", STORED_ANT)
    pool.put("openai", STORED_OAI)
    with _table_proxy(proxy, monkeypatch, a, o) as addr:
        assert _claude(addr)[0] == 200 and _codex(addr)[0] == 200
    assert a.header(0, "x-api-key") == [STORED_ANT]
    assert o.header(0, "Authorization") == [f"Bearer {STORED_OAI}"]
    assert ANT_KEY not in " ".join(a.values()) and OAI_KEY not in " ".join(o.values())


def test_row_own_credential_beats_stored_key(proxy, pool, fakes, monkeypatch):
    a, o = fakes
    pool.put("anthropic", STORED_ANT)
    doc = _doc(a, o)
    doc["upstreams"][0]["key"] = {"env": "ROW_ANT_KEY"}
    with _table_proxy(proxy, monkeypatch, a, o, doc=doc, env={"ROW_ANT_KEY": "sk-ant-row-own-0009"}) as addr:
        assert _claude(addr)[0] == 200
    assert a.header(0, "x-api-key") == ["sk-ant-row-own-0009"]
    assert pool.queries == 0  # a row with its own credential never even looks


def test_no_stored_key_keeps_env_behaviour(proxy, pool, fakes, monkeypatch):
    a, o = fakes
    with _table_proxy(proxy, monkeypatch, a, o) as addr:
        assert _claude(addr)[0] == 200 and _codex(addr)[0] == 200
    assert a.header(0, "x-api-key") == [ANT_KEY]
    assert o.header(0, "Authorization") == [f"Bearer {OAI_KEY}"]


def test_database_error_falls_back_to_env_and_request_still_forwards(proxy, pool, fakes, monkeypatch, caplog):
    a, o = fakes
    pool.put("anthropic", STORED_ANT)
    pool.down = True
    with _table_proxy(proxy, monkeypatch, a, o) as addr:
        assert _claude(addr)[0] == 200
    pool.down = False
    pool.fail = RuntimeError('relation "cc_provider_keys" does not exist')
    monkeypatch.setattr(proxy, "_STORED_KEY_CACHE", {})
    with _legacy_proxy(proxy, monkeypatch, a) as addr:
        assert _claude(addr)[0] == 200
    assert a.header(0, "x-api-key") == [ANT_KEY] and a.header(1, "x-api-key") == [ANT_KEY]
    assert "does not exist" not in caplog.text


def test_account_backend_row_never_gets_a_stored_key(proxy, pool):
    pool.put("openai", STORED_OAI)
    row = ur.Upstream({"id": "chatgpt", "scheme": "https", "host": "chatgpt.com", "family": "openai_responses",
                       "account_backend": True}, {}, {"openai": OAI_KEY}, Timeouts())
    assert row.key == "" and row.own_credential is False
    assert proxy._row_provider_key(row) == ""
    assert proxy._row_provider_key(SimpleNamespace(account_backend=True, wire="openai", key="", own_credential=False)) == ""


def test_cache_expires_after_ttl_so_a_new_key_works_within_seconds(proxy, pool, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(proxy.time, "monotonic", lambda: clock[0])
    assert proxy._resolve_provider_key("anthropic", ANT_KEY, False) == ANT_KEY
    pool.put("anthropic", STORED_ANT)
    clock[0] += 5
    assert proxy._resolve_provider_key("anthropic", ANT_KEY, False) == ANT_KEY  # cached
    clock[0] += proxy.STORED_KEY_TTL
    assert proxy._resolve_provider_key("anthropic", ANT_KEY, False) == STORED_ANT
    assert proxy.STORED_KEY_TTL <= 10.0


# ── status ──

def test_status_reports_unreadable_when_no_encryption_key(proxy, pool, monkeypatch):
    pool.put("anthropic", STORED_ANT)
    st = proxy._stored_keys_status()
    own = st.pop("own_keys")
    assert st == {"mode": "on", "readable": True, "reason": None,
                  "families": {"anthropic": "set", "openai": "unset"}}
    assert set(own) == {"anthropic", "openai"} and all(isinstance(v, bool) for v in own.values())
    monkeypatch.delenv("CC_ENCRYPTION_KEY")
    monkeypatch.setattr(proxy, "_STORED_KEY_CACHE", {})
    st = proxy._stored_keys_status()
    assert st["readable"] is False and "CC_ENCRYPTION_KEY" in st["reason"]
    assert proxy._resolve_provider_key("anthropic", ANT_KEY, False) == ANT_KEY
    monkeypatch.setattr(proxy, "_stored_key_pool", lambda: None)
    st = proxy._stored_keys_status()
    assert st["readable"] is False and "database" in st["reason"]
    assert STORED_ANT not in json.dumps(st)


def test_status_reports_unreadable_for_a_saved_key_this_proxy_cannot_open(proxy, pool, monkeypatch):
    pool.put("anthropic", STORED_ANT)
    pool.rows["openai"] = "ccenc1:corrupt"  # a row exists but cannot be opened
    st = proxy._stored_keys_status()
    assert st["readable"] is True
    assert st["families"] == {"anthropic": "set", "openai": "unreadable"}
    other = "cd" * 32  # a different unlock key: the anthropic row no longer opens either
    monkeypatch.setenv("CC_ENCRYPTION_KEY", other)
    monkeypatch.setattr(proxy, "_STORED_KEY_CACHE", {})
    st = proxy._stored_keys_status()
    assert st["families"] == {"anthropic": "unreadable", "openai": "unreadable"}
    pool.rows.clear()
    monkeypatch.setattr(proxy, "_STORED_KEY_CACHE", {})
    assert proxy._stored_keys_status()["families"] == {"anthropic": "unset", "openai": "unset"}
    assert STORED_ANT not in json.dumps(st)


def test_stored_key_checkout_uses_the_short_timeout_constant(proxy, pool):
    assert proxy.STORED_KEY_CHECKOUT_TIMEOUT == 0.25
    proxy._resolve_provider_key("anthropic", ANT_KEY, False)
    assert pool.timeouts == [proxy.STORED_KEY_CHECKOUT_TIMEOUT]


# ── both paths ──

def test_legacy_single_upstream_path_and_table_row_path_both_resolve(proxy, pool, fakes, monkeypatch):
    a, o = fakes
    pool.put("anthropic", STORED_ANT)
    pool.put("openai", STORED_OAI)
    with _legacy_proxy(proxy, monkeypatch, a) as addr:
        assert _claude(addr)[0] == 200
    assert a.header(0, "x-api-key") == [STORED_ANT]
    # the token path's legacy branch resolves by family (anthropic / openai)
    assert proxy._resolve_provider_key("openai", OAI_KEY, False) == STORED_OAI
    assert proxy._resolve_provider_key("anthropic", "", False) == STORED_ANT
    with _table_proxy(proxy, monkeypatch, a, o) as addr:
        assert _codex(addr)[0] == 200
    assert o.header(0, "Authorization") == [f"Bearer {STORED_OAI}"]


# ── hardening of provider_keys.stored_key ──

def test_stored_key_never_raises_on_missing_table_or_closed_connection(caplog):
    class Bad:
        def __init__(self, exc):
            self.exc = exc

        def execute(self, *a):
            raise self.exc
    PK._LOGGED.clear()
    with caplog.at_level(logging.WARNING):
        assert PK.stored_key(Bad(RuntimeError('relation "cc_provider_keys" does not exist')), "anthropic") is None
        assert PK.stored_key(Bad(OSError("connection closed")), "openai") is None
    assert "RuntimeError" in caplog.text and "does not exist" not in caplog.text


def test_missing_table_is_logged_once_per_process(caplog):
    class Missing:
        def execute(self, *a):
            raise LookupError("no table")
    PK._LOGGED.clear()
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            assert PK.stored_key(Missing(), "anthropic") is None
    assert caplog.text.count("LookupError") == 1


def test_dashboard_reports_proxy_can_read(monkeypatch):
    from context_compiler import provider_keys_api as api
    monkeypatch.setattr(api, "fetch_proxy_status", lambda: {"stored_keys": {"readable": True}})
    assert api.proxy_can_read() is True
    monkeypatch.setattr(api, "fetch_proxy_status", lambda: {"stored_keys": {"readable": False, "reason": "x"}})
    assert api.proxy_can_read() is False
    monkeypatch.setattr(api, "fetch_proxy_status", lambda: None)
    assert api.proxy_can_read() is None
    monkeypatch.setattr(api, "fetch_proxy_status", lambda: {"stored_keys": {
        "readable": True, "families": {"anthropic": "set", "openai": "unreadable"}}})
    assert api.proxy_can_read() is False
    monkeypatch.setattr(api, "fetch_proxy_status", lambda: {"stored_keys": {
        "readable": True, "families": {"anthropic": "set", "openai": "unset"}}})
    assert api.proxy_can_read() is True

    def boom():
        raise OSError("x")
    monkeypatch.setattr(api, "fetch_proxy_status", boom)
    assert api.proxy_can_read() is None


# ── fix round 1 ──

@contextlib.contextmanager
def _auth_mode(proxy, monkeypatch, a, o, mode, default_keys):
    """A table proxy whose routes all carry `auth: mode` (the route object is wrapped, nothing else changes)."""
    from context_compiler import client_profiles
    client_profiles.reset()
    t = ur.Table.from_text(json.dumps(_doc(a, o)), sandbox=True, env={}, default_keys=default_keys,
                           base_timeouts=Timeouts())
    assert t.ok, t.audit
    real = t.route

    def route(*args, **kw):
        r = real(*args, **kw)
        if getattr(r, "upstream", None) is not None:
            r.auth = mode
        return r
    monkeypatch.setattr(t, "route", route)
    srv = _serve(proxy, monkeypatch, t)
    try:
        yield srv.server_address[:2]
    finally:
        srv.shutdown()
        srv.server_close()
        _core.upstreams_reset()
        client_profiles.reset()


def test_proxy_key_row_with_only_a_stored_key_forwards_with_it(proxy, pool, fakes, monkeypatch):
    a, o = fakes
    pool.put("anthropic", STORED_ANT)
    with _auth_mode(proxy, monkeypatch, a, o, "proxy_key", {}) as addr:
        assert _claude(addr, **{"x-api-key": "sk-ant-client-0007"})[0] == 200
    assert a.header(0, "x-api-key") == [STORED_ANT]


def test_proxy_key_row_with_no_key_anywhere_is_still_503(proxy, pool, fakes, monkeypatch):
    a, o = fakes
    with _auth_mode(proxy, monkeypatch, a, o, "proxy_key", {}) as addr:
        st, _, body = _claude(addr)
    assert st == 503 and b"provider_key_missing" in body and a.seen == []


@pytest.mark.parametrize("mode", ["passthrough", "proxy_key"])
def test_database_down_keeps_env_key_on_passthrough_and_proxy_key(proxy, pool, fakes, monkeypatch, mode):
    a, o = fakes
    pool.put("anthropic", STORED_ANT)
    pool.down = True
    with _auth_mode(proxy, monkeypatch, a, o, mode, {"anthropic": ANT_KEY, "openai": OAI_KEY}) as addr:
        assert _claude(addr)[0] == 200
    assert a.header(0, "x-api-key") == [ANT_KEY]


def test_concurrent_refresh_does_one_lookup_and_others_do_not_block(proxy, pool, monkeypatch):
    import threading
    import time as _t
    pool.put("anthropic", STORED_ANT)
    gate, entered = threading.Event(), threading.Event()
    real = pool.connection

    @contextlib.contextmanager
    def slow(timeout=None):
        entered.set()
        gate.wait(5)
        with real(timeout) as c:
            yield c
    monkeypatch.setattr(pool, "connection", slow)
    results = []
    first = threading.Thread(target=lambda: results.append(proxy._resolve_provider_key("anthropic", ANT_KEY, False)))
    first.start()
    assert entered.wait(5)
    t0 = _t.monotonic()
    others = [proxy._resolve_provider_key("anthropic", ANT_KEY, False) for _ in range(8)]
    assert _t.monotonic() - t0 < 2.0  # nobody else waited on the database (the gate is still closed)
    assert others == [ANT_KEY] * 8  # no cached value yet: "no stored key" -> env
    gate.set()
    first.join(5)
    assert results == [STORED_ANT] and pool.queries == 1
    assert [proxy._resolve_provider_key("anthropic", ANT_KEY, False) for _ in range(5)] == [STORED_ANT] * 5
    assert pool.queries == 1


# ── multi-proxy follow-up, Task 1: the per-proxy mode (CC_PROXY_STORED_KEYS) and the published state ──

def test_auto_keeps_env_key_over_stored(proxy, pool, monkeypatch):
    monkeypatch.setattr(proxy, "STORED_KEYS_MODE", "auto")
    pool.put("anthropic", STORED_ANT)
    assert proxy._resolve_provider_key("anthropic", ANT_KEY, False) == ANT_KEY


def test_auto_uses_stored_when_no_env_key(proxy, pool, monkeypatch):
    monkeypatch.setattr(proxy, "STORED_KEYS_MODE", "auto")
    pool.put("anthropic", STORED_ANT)
    assert proxy._resolve_provider_key("anthropic", "", False) == STORED_ANT
    assert proxy._resolve_provider_key("openai", "", False) == ""  # nothing anywhere


def test_on_prefers_stored(proxy, pool, monkeypatch):
    monkeypatch.setattr(proxy, "STORED_KEYS_MODE", "on")
    pool.put("anthropic", STORED_ANT)
    assert proxy._resolve_provider_key("anthropic", ANT_KEY, False) == STORED_ANT
    assert proxy._resolve_provider_key("anthropic", ANT_KEY, True) == ANT_KEY  # the row's own credential first


def test_off_makes_no_db_lookup(proxy, pool, monkeypatch):
    monkeypatch.setattr(proxy, "STORED_KEYS_MODE", "off")
    pool.put("anthropic", STORED_ANT)
    assert proxy._resolve_provider_key("anthropic", ANT_KEY, False) == ANT_KEY
    assert proxy._resolve_provider_key("anthropic", "", False) == ""
    st = proxy._stored_keys_status()
    assert st["mode"] == "off" and st["readable"] is False
    assert pool.queries == 0 and pool.timeouts == []


def test_default_mode_is_auto(proxy):
    assert proxy._stored_keys_mode({}) == "auto"
    assert proxy._stored_keys_mode({"CC_PROXY_STORED_KEYS": " On "}) == "on"
    assert proxy._stored_keys_mode({"CC_PROXY_STORED_KEYS": "off"}) == "off"


def test_invalid_mode_falls_back_to_auto_and_logs_once(proxy, caplog):
    with caplog.at_level(logging.WARNING):
        assert proxy._stored_keys_mode({"CC_PROXY_STORED_KEYS": "sometimes-secret"}) == "auto"
    lines = [r for r in caplog.records if "CC_PROXY_STORED_KEYS" in r.getMessage()]
    assert len(lines) == 1
    assert "sometimes-secret" not in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert proxy._stored_keys_mode({"CC_PROXY_STORED_KEYS": ""}) == "auto"
        assert proxy._stored_keys_mode({"CC_PROXY_STORED_KEYS": "auto"}) == "auto"
    assert caplog.text == ""


def test_status_reports_mode(proxy, pool, monkeypatch):
    for mode in ("auto", "on"):
        monkeypatch.setattr(proxy, "STORED_KEYS_MODE", mode)
        assert proxy._stored_keys_status()["mode"] == mode
    monkeypatch.setattr(proxy, "_stored_key_pool", lambda: None)
    assert proxy._stored_keys_status()["mode"] == "on"


def test_status_carries_own_keys_booleans_only(proxy, pool, monkeypatch):
    monkeypatch.setattr(proxy, "STORED_KEYS_MODE", "auto")
    monkeypatch.setattr(proxy, "PROVIDER_KEYS", {"anthropic": ANT_KEY, "openai": ""})
    monkeypatch.setattr(proxy, "API_KEY", "")
    for mode in ("auto", "on", "off"):
        monkeypatch.setattr(proxy, "STORED_KEYS_MODE", mode)
        st = proxy._stored_keys_status()
        assert st["own_keys"] == {"anthropic": True, "openai": False}
        assert ANT_KEY not in json.dumps(st)
    monkeypatch.setattr(proxy, "PROVIDER_KEYS", {"anthropic": "", "openai": ""})
    monkeypatch.setattr(proxy, "API_KEY", ANT_KEY)  # the legacy ANTHROPIC_API_KEY counts too
    assert proxy._stored_keys_status()["own_keys"]["anthropic"] is True
    monkeypatch.setattr(proxy, "API_KEY", "")
    monkeypatch.setattr(proxy, "_stored_key_pool", lambda: None)
    assert proxy._stored_keys_status()["own_keys"] == {"anthropic": False, "openai": False}


class _RecConn:
    def __init__(self):
        self.calls = []

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        return _Cur(None)


def test_replica_row_carries_stored_key_state_without_key_material(proxy, pool, monkeypatch):
    from context_compiler import scale, shared_sync
    monkeypatch.setattr(proxy, "STORED_KEYS_MODE", "auto")
    monkeypatch.setattr(proxy, "_PUBLISHED_STORED_KEYS", [], raising=False)
    pool.put("anthropic", STORED_ANT)
    pool.rows["openai"] = "ccenc1:corrupt"
    monkeypatch.setattr(proxy, "PROVIDER_KEYS", {"anthropic": ANT_KEY, "openai": ""})
    state = shared_sync.ReplicaStateParticipant("rep_a")
    proxy._wire_stored_keys(state)
    monkeypatch.setattr(scale, "read_live", lambda conn, r: [])
    monkeypatch.setattr(scale, "_STORED_KEYS_SKIP_UNTIL", [0.0])
    conn = _TxConn()
    assert state.prepare() is True
    state.execute(conn, {})
    sql, params = conn.calls[1]
    assert sql.startswith("UPDATE cc_dataplane_replica_state SET stored_keys")
    published = [json.loads(p) for p in params if isinstance(p, str) and "families" in p]
    assert published == [{"mode": "auto", "readable": True, "reason": None,
                          "families": {"anthropic": "set", "openai": "unreadable"},
                          "own_keys": {"anthropic": True, "openai": False}}]
    flat = json.dumps(params, default=str)
    assert STORED_ANT not in flat and "ccenc1" not in flat and TEST_KEY not in flat and ANT_KEY not in flat
    # the publish is failure-isolated: a status that raises publishes nothing and the row is still written
    monkeypatch.setattr(proxy, "_stored_keys_status", lambda: 1 / 0)
    monkeypatch.setattr(proxy, "_PUBLISHED_STORED_KEYS", [], raising=False)
    conn2 = _TxConn()
    state.prepare()
    state.execute(conn2, {})
    assert len(conn2.calls) == 1 and "stored_keys" not in conn2.calls[0][0]  # core row only


# ── fix round 1 (multi-proxy Task 1): the heartbeat never depends on the stored_keys column ──

class _TxConn(_RecConn):
    """Records statements; `missing` raises on any statement naming stored_keys (a database not yet migrated)."""

    def __init__(self, missing=False):
        super().__init__()
        self.missing, self.savepoints = missing, 0

    def execute(self, sql, params=()):
        if self.missing and "stored_keys" in sql:
            raise type("UndefinedColumn", (Exception,), {})('column "stored_keys" does not exist')
        return super().execute(sql, params)

    @contextlib.contextmanager
    def transaction(self):
        self.savepoints += 1
        yield


def test_core_row_statement_does_not_name_stored_keys(monkeypatch):
    from context_compiler import scale
    monkeypatch.setattr(scale, "_STORED_KEYS_SKIP_UNTIL", [0.0])
    conn = _TxConn()
    scale.upsert_replica_state(conn, "rep_b")
    assert len(conn.calls) == 1 and "stored_keys" not in conn.calls[0][0]  # None writes nothing extra
    scale.upsert_replica_state(conn, "rep_b", stored_keys={"mode": "auto"})
    assert "stored_keys" not in conn.calls[1][0]
    sql, params = conn.calls[2]
    assert sql.startswith("UPDATE cc_dataplane_replica_state SET stored_keys") and json.loads(params[0]) == {"mode": "auto"}
    assert conn.savepoints == 1


def test_missing_column_never_fails_the_tick_and_is_not_retried_every_tick(monkeypatch, caplog):
    from context_compiler import scale, shared_sync
    monkeypatch.setattr(scale, "_STORED_KEYS_SKIP_UNTIL", [0.0])
    monkeypatch.setattr(scale, "_STORED_KEYS_LOGGED", set())
    monkeypatch.setattr(scale, "read_live", lambda conn, r: [])
    state = shared_sync.ReplicaStateParticipant("rep_c")
    state.stored_keys = lambda: {"mode": "auto", "readable": True, "reason": None, "families": {}}
    conn = _TxConn(missing=True)
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            state.prepare()
            state.execute(conn, {})  # never raises
            state.committed({})
    core = [c for c in conn.calls if c[0].lstrip().startswith("INSERT INTO cc_dataplane_replica_state")]
    assert len(core) == 3 and state.confirmed
    assert conn.savepoints == 1  # tried once, then skipped for a while
    assert caplog.text.count("UndefinedColumn") == 1 and "does not exist" not in caplog.text


def test_stale_core_without_mode_binding_logs_once_and_keeps_env(proxy, pool, monkeypatch, caplog):
    class OldCore:
        def __getattr__(self, name):
            if name == "provider_key_pick_source_mode":
                raise AttributeError(name)
            return getattr(_core, name)
    monkeypatch.setattr(proxy, "_core", OldCore())
    monkeypatch.setattr(proxy, "_STALE_CORE_LOGGED", [], raising=False)
    pool.put("anthropic", STORED_ANT)
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            assert proxy._resolve_provider_key("anthropic", ANT_KEY, False) == ANT_KEY
    assert caplog.text.count("native core is older than this proxy") == 1
