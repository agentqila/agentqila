"""GET/PUT/DELETE /api/connect/provider-keys: sealed store, hint only, audit first, no key in any answer."""
import datetime as dt

import pytest

pytest.importorskip("fastapi")

from context_compiler import provider_keys as PK  # noqa: E402
from test_instance_settings_api import TEST_KEY, _client  # noqa: E402,F401

KEY = "sk-ant-api03-SECRETSECRETSECRET1234"


class _Cur:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _Conn:
    def __init__(self, store):
        self.s = store

    def execute(self, sql, params=()):
        head = " ".join(sql.split()).upper()
        if head.startswith("SELECT VALUE"):
            r = self.s.get(params[0])
            return _Cur([(r[0],)] if r else [])
        if head.startswith("SELECT"):
            return _Cur([(f, h, at, by) for f, (v, h, at, by) in self.s.items()])
        if head.startswith("INSERT"):
            f, v, h, by = params
            self.s[f] = (v, h, dt.datetime(2026, 12, 12, tzinfo=dt.timezone.utc), by)
        elif head.startswith("DELETE"):
            self.s.pop(params[0], None)
        return _Cur([])

    def commit(self):
        pass


class FakeDB:
    read_only = False

    def __init__(self):
        self.store = {}
        self.audit = []
        self.audit_fails = False
        self.order = []

    def reap_stale_spans(self, *a, **k):
        return 0

    def alert_job_connection(self):
        raise RuntimeError("not used by these tests")

    def log_audit(self, **kw):
        if self.audit_fails:
            raise RuntimeError("down")
        self.order.append("audit")
        self.audit.append(kw)

    def instance_settings_load(self):
        return {}

    def provider_keys_status(self):
        return PK.status(_Conn(self.store))

    def provider_key_save(self, family, raw, actor):
        self.order.append("save")
        return PK.save(_Conn(self.store), family, raw, actor)

    def provider_key_clear(self, family, actor):
        return PK.clear(_Conn(self.store), family, actor)


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("CC_ENCRYPTION_KEY", TEST_KEY)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    from context_compiler import provider_keys_api
    monkeypatch.setattr(provider_keys_api, "fetch_proxy_status", lambda: None)  # never the live proxy
    return monkeypatch


def _client_db(env, db=None, role="admin"):
    c = _client(env, db=db or FakeDB(), role=role)
    return c


def _fam(body, name):
    return next(f for f in body["families"] if f["family"] == name)


def test_get_lists_both_families_not_set(env):
    c = _client_db(env)
    r = c.get("/api/connect/provider-keys")
    assert r.status_code == 200, r.text
    b = r.json()
    assert {f["family"] for f in b["families"]} == {"anthropic", "openai"}
    assert all(f["set"] is False and f["hint"] is None and f["source_in_use"] == "none" for f in b["families"])
    assert b["can_store"] is True and b["why_not"] is None


def test_put_stores_and_get_shows_only_hint(env):
    c = _client_db(env)
    r = c.put("/api/connect/provider-keys/anthropic", json={"key": KEY})
    assert r.status_code == 200, r.text
    assert r.json()["set"] is True and r.json()["source_in_use"] == "stored"
    g = _fam(c.get("/api/connect/provider-keys").json(), "anthropic")
    assert g["set"] is True and g["hint"] and g["updated_by"] == "test"
    assert c.db.store["anthropic"][0].startswith("ccenc1:")  # sealed at rest
    assert PK.stored_key(_Conn(c.db.store), "anthropic") == KEY


def test_no_route_ever_returns_the_key(env):
    c = _client_db(env)
    texts = [c.put("/api/connect/provider-keys/anthropic", json={"key": KEY}).text,
             c.get("/api/connect/provider-keys").text,
             c.delete("/api/connect/provider-keys/anthropic").text]
    texts += [str(a) for a in c.db.audit]
    assert not any(KEY in t or "SECRETSECRET" in t for t in texts)


def test_put_refuses_whitespace_and_unknown_family_422(env):
    c = _client_db(env)
    r = c.put("/api/connect/provider-keys/anthropic", json={"key": "sk-ant bad key"})
    assert r.status_code == 422 and "spaces" in r.json()["reason"]
    assert c.put("/api/connect/provider-keys/nope", json={"key": KEY}).status_code == 422
    assert c.db.store == {} and not [a for a in c.db.audit if a["action"] == "provider_key_set"]


def test_put_without_encryption_key_409(env):
    env.delenv("CC_ENCRYPTION_KEY")
    c = _client_db(env)
    r = c.put("/api/connect/provider-keys/anthropic", json={"key": KEY})
    assert r.status_code == 409 and r.json()["reason"] == "encryption_key_missing"
    assert c.db.store == {}
    g = c.get("/api/connect/provider-keys").json()
    assert g["can_store"] is False and "CC_ENCRYPTION_KEY" in g["why_not"]


def test_put_audits_before_storing_and_audit_has_no_key(env):
    c = _client_db(env)
    c.put("/api/connect/provider-keys/anthropic", json={"key": KEY})
    assert c.db.order.index("audit") < c.db.order.index("save")
    row = next(a for a in c.db.audit if a["action"] == "provider_key_set")
    assert row["resource_id"] == "anthropic" and "hint" in row["detail"] and KEY not in row["detail"]
    db = FakeDB()
    db.audit_fails = True
    c2 = _client_db(env, db=db)
    assert c2.put("/api/connect/provider-keys/anthropic", json={"key": KEY}).status_code == 503
    assert db.store == {}


def test_delete_clears(env):
    c = _client_db(env)
    c.put("/api/connect/provider-keys/openai", json={"key": "sk-abcdefghijklmnop1234"})
    r = c.delete("/api/connect/provider-keys/openai")
    assert r.status_code == 200 and r.json()["set"] is False
    assert c.db.store == {}


def test_viewer_gets_403(env):
    c = _client_db(env, role="viewer")
    assert c.get("/api/connect/provider-keys").status_code == 403
    assert c.put("/api/connect/provider-keys/anthropic", json={"key": KEY}).status_code == 403
    assert c.delete("/api/connect/provider-keys/anthropic").status_code == 403


def test_works_read_only_without_database_reports_can_store_false(env):
    db = FakeDB()
    db.read_only = True
    c = _client_db(env, db=db)
    g = c.get("/api/connect/provider-keys")
    assert g.status_code == 200
    b = g.json()
    assert b["can_store"] is False and "writable database" in b["why_not"]
    assert c.put("/api/connect/provider-keys/anthropic", json={"key": KEY}).status_code == 503


# ── POST /api/connect/provider-keys/check ──

def _check_client(env, db, monkeypatch_status=200, calls=None):
    from context_compiler import provider_key_check as PKC
    seen = calls if calls is not None else []

    def fake(scheme, host, path, headers):
        seen.append(headers)
        return monkeypatch_status
    real = PKC.check
    env.setattr(PKC, "check", lambda f, k, **kw: real(f, k, transport=fake))
    return _client_db(env, db)


def test_check_with_stored_key_and_without_any_key_404(env):
    db = FakeDB()
    db.provider_key_open = lambda family: PK.stored_key(_Conn(db.store), family)
    seen = []
    c = _check_client(env, db, 200, seen)
    r = c.post("/api/connect/provider-keys/check", json={"family": "anthropic"})
    assert r.status_code == 404 and r.json()["reason"] == "no_key" and seen == []
    c.put("/api/connect/provider-keys/anthropic", json={"key": KEY})
    r = c.post("/api/connect/provider-keys/check", json={"family": "anthropic"})
    assert r.status_code == 200 and r.json()["state"] == "valid" and seen[-1]["x-api-key"] == KEY
    assert KEY not in r.text
    r = c.post("/api/connect/provider-keys/check", json={"family": "anthropic", "key": "sk-ant-api03-typedtyped123456"})
    assert seen[-1]["x-api-key"] == "sk-ant-api03-typedtyped123456"


def test_check_refuses_unknown_family_and_bad_key_without_echo(env):
    c = _check_client(env, FakeDB())
    assert c.post("/api/connect/provider-keys/check", json={"family": "nope", "key": KEY}).status_code == 422
    r = c.post("/api/connect/provider-keys/check", json={"family": "anthropic", "key": "sk-ant bad key SECRETSECRET"})
    assert r.status_code == 422 and "SECRETSECRET" not in r.text


# ── more than one proxy: GET .proxies and proxy_can_read across live replicas (multi-proxy stored keys, Task 2) ──

def _sk(mode="auto", readable=True, a="set", o="unset", reason=None):
    return {"mode": mode, "readable": readable, "reason": reason, "families": {"anthropic": a, "openai": o}}


def _rows_db(rows):
    db = FakeDB()
    db.provider_keys_proxies = lambda: rows
    return db


def test_proxies_lists_live_replicas_only(env):
    rows = [{"replica": "proxy-a", "age_s": 1.0, "stored_keys": _sk("auto")},
            {"replica": "proxy-b", "age_s": 2.0, "stored_keys": _sk("on")},
            {"replica": "proxy-old", "age_s": 600.0, "stored_keys": _sk("on", readable=False)}]
    b = _client_db(env, db=_rows_db(rows)).get("/api/connect/provider-keys").json()
    assert [p["replica"] for p in b["proxies"]] == ["proxy-a", "proxy-b"]
    assert {p["mode"] for p in b["proxies"]} == {"auto", "on"} and all(p["live"] is True for p in b["proxies"])
    assert b["proxy_can_read"] is True


def test_stale_replica_ignored_for_proxy_can_read(env):
    rows = [{"replica": "proxy-a", "age_s": 0.5, "stored_keys": _sk("auto")},
            {"replica": "proxy-old", "age_s": 30.0, "stored_keys": _sk("on", a="unreadable")}]
    b = _client_db(env, db=_rows_db(rows)).get("/api/connect/provider-keys").json()
    assert b["proxy_can_read"] is True
    rows[0]["stored_keys"] = _sk("on", readable=False, reason="no database")
    b = _client_db(env, db=_rows_db(rows)).get("/api/connect/provider-keys").json()
    assert b["proxy_can_read"] is False


def test_one_proxy_without_rows_falls_back_to_status(env):
    from context_compiler import provider_keys_api
    env.setattr(provider_keys_api, "fetch_proxy_status", lambda: {"stored_keys": _sk("on", a="unreadable")})
    b = _client_db(env, db=_rows_db([])).get("/api/connect/provider-keys").json()
    assert b["proxies"] == [{"replica": "local", "mode": "on", "live": True, "readable": True, "reason": None,
                             "families": {"anthropic": "unreadable", "openai": "unset"}, "own_keys": {},
                             "in_use": {"anthropic": "unknown", "openai": "unknown"}}]
    assert b["proxy_can_read"] is False
    env.setattr(provider_keys_api, "fetch_proxy_status", lambda: None)
    b = _client_db(env).get("/api/connect/provider-keys").json()  # FakeDB without the reader, proxy unreachable
    assert b["proxies"] == [] and b["proxy_can_read"] is None


def test_off_mode_proxy_ignored_for_proxy_can_read(env):
    rows = [{"replica": "p-off", "age_s": 1.0, "stored_keys": _sk("off", readable=False, a="unset")},
            {"replica": "p-on", "age_s": 1.0, "stored_keys": _sk("on")}]
    b = _client_db(env, db=_rows_db(rows)).get("/api/connect/provider-keys").json()
    assert b["proxy_can_read"] is True and len(b["proxies"]) == 2
    b = _client_db(env, db=_rows_db(rows[:1])).get("/api/connect/provider-keys").json()
    assert b["proxy_can_read"] is None  # only a proxy that chose not to read: nothing known


class _MissingColumnConn:
    def execute(self, sql, params=()):
        raise RuntimeError('column s.stored_keys does not exist')


class _RowsConn:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    def execute(self, sql, params=()):
        self.sql.append(sql)
        return _Cur(self.rows)


def test_missing_stored_keys_column_reads_as_unknown_and_never_raises(env):
    from context_compiler import scale
    assert scale.read_stored_keys(_MissingColumnConn()) is None
    conn = _RowsConn([("proxy-a", 1.2, _sk("auto")), ("proxy-b", 2.0, None), ("proxy-c", 0.1, "not json {")])
    got = scale.read_stored_keys(conn)
    assert [r["replica"] for r in got] == ["proxy-a"] and got[0]["age_s"] == 1.2
    assert "stored_keys" in conn.sql[0] and "heartbeat_at" in conn.sql[0]

    def boom():
        raise RuntimeError("down")
    db = FakeDB()
    db.provider_keys_proxies = boom
    r = _client_db(env, db=db).get("/api/connect/provider-keys")
    assert r.status_code == 200 and r.json()["proxies"] == [] and r.json()["proxy_can_read"] is None


def test_the_replica_read_bypasses_rls_only_for_platform_tables():
    """provider_keys_proxies reads through the system connection (no tenant role): that is only sound because every
    table scale.read_stored_keys touches is a platform table (no org's rows), and the stored-key state is install-wide
    words; a tenant table in that SQL would leak another org's rows to an org admin."""
    import re
    from context_compiler import rls, scale
    conn = _RowsConn([])
    scale.read_stored_keys(conn)
    tables = set(re.findall(r"\b(cc_[a-z_]+)\b", conn.sql[0]))
    assert tables == {"cc_dataplane_replicas", "cc_dataplane_replica_state"}
    assert all(rls.TENANCY[t] == "platform" for t in tables)
    assert "_DashboardDB.provider_keys_proxies" in rls.SYSTEM_CONNECTION_CALLERS


def test_no_key_material_in_proxies(env):
    bad = {"mode": "on", "readable": True, "reason": None, "key": KEY, "sealed": "ccenc1:" + KEY,
           "families": {"anthropic": KEY, "openai": "set", KEY: "set"}}
    b = _client_db(env, db=_rows_db([{"replica": "proxy-a", "age_s": 1.0, "stored_keys": bad}]))
    t = b.get("/api/connect/provider-keys").text
    assert "SECRETSECRET" not in t and "ccenc1" not in t
    p = b.get("/api/connect/provider-keys").json()["proxies"][0]
    assert set(p) == {"replica", "mode", "live", "readable", "reason", "families", "own_keys", "in_use"}
    assert p["families"] == {"anthropic": "unknown", "openai": "set"}


# ── final review F1: each proxy's in-use word through the Rust rule over its mode, stored state and own key ──

def _own(sk, a, o=False):
    return {**sk, "own_keys": {"anthropic": a, "openai": o}}


def test_in_use_per_proxy_follows_mode_and_own_key(env):
    from context_compiler import provider_keys_api as api
    e = api._proxy_entry("p", _own(_sk("auto"), True))
    assert e["in_use"]["anthropic"] == "env" and e["own_keys"] == {"anthropic": True, "openai": False}
    assert api._proxy_entry("p", _own(_sk("auto"), False))["in_use"]["anthropic"] == "stored"
    assert api._proxy_entry("p", _own(_sk("on"), True))["in_use"]["anthropic"] == "stored"
    off = api._proxy_entry("p", _own(_sk("off", readable=False, a="unset"), True, False))["in_use"]
    assert off == {"anthropic": "env", "openai": "none"}
    assert api._proxy_entry("p", _own(_sk("auto", a="unreadable"), False))["in_use"]["anthropic"] == "none"
    # an older proxy that does not publish own_keys: unknown, never a claim
    assert api._proxy_entry("p", _sk("auto"))["in_use"] == {"anthropic": "unknown", "openai": "unknown"}
    # anything but booleans is dropped; a missing mode reads as auto
    weird = {"readable": True, "families": {"anthropic": "set"}, "own_keys": {"anthropic": KEY, "x": True}}
    w = api._proxy_entry("p", weird)
    assert w["mode"] == "auto" and w["own_keys"] == {} and w["in_use"] == {"anthropic": "unknown"}


def test_owner_setup_one_auto_proxy_with_own_key(env):
    from context_compiler import provider_keys_api
    env.setattr(provider_keys_api, "fetch_proxy_status", lambda: {"stored_keys": _own(_sk("auto"), True)})
    b = _client_db(env, db=_rows_db([])).get("/api/connect/provider-keys").json()
    assert b["proxies"][0]["in_use"]["anthropic"] == "env" and "fallback" not in b["proxies"][0]


def test_shared_mode_fallback_is_labelled(env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from context_compiler import provider_keys_api
    env.setattr(provider_keys_api, "fetch_proxy_status", lambda: {"stored_keys": _sk("on")})

    async def audit(*a, **k):
        return None
    for shared, want in ((True, True), (False, None)):
        app = FastAPI()
        db = _rows_db([{"replica": "gone", "age_s": 400.0, "stored_keys": _sk("on")}])
        provider_keys_api.register_routes(app, lambda: db, audit, shared=lambda: shared)
        p = TestClient(app).get("/api/connect/provider-keys").json()["proxies"]
        assert len(p) == 1 and p[0]["replica"] == "local" and p[0].get("fallback") is want
