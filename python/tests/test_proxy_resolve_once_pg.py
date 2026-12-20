"""Shared mode resolves the caller's token and application once per request (proxy hardening, goal 2).

The upstream routing step (`_refuse_unsupported_upstream`, with an upstream table) and the identify step (`_identify`)
both need the identity and the application; the first resolves them and carries them on the request, the second reuses
both. A revoked token is still refused, a failing application lookup still fails closed, and local mode never calls
either. Database tests run on a scratch Postgres database (CC_TEST_POSTGRES_DSN, never ccdb)."""
from __future__ import annotations

import json

import pytest

import proxy_session as ps
from _scratch_pg import POSTGRES_DSN, scratch_dsn
from context_compiler import application_store
from context_compiler.trace import TraceWriter
from test_proxy_workspace_tokens import KEYS, _identifier, _payload, _prepare, _refusal_shape, _token, _write


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_resolve_once_test")


@pytest.fixture(scope="module")
def db():
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    with scratch_dsn("cc_pxro") as dsn:
        _prepare(dsn)
        with _identifier(dsn) as ident:
            yield {"dsn": dsn, "ident": ident}


@pytest.fixture
def counted(proxy, db, monkeypatch, tmp_path):
    """A shared-mode session behind an upstream table (so routing resolves the caller too), counting both lookups."""
    calls = {"identity": 0, "application": 0}
    ident = db["ident"]
    ident.resolvers[0].clear_cache()
    real_identity, real_application = ident.resolve, application_store.resolve

    def identity_resolve(*a, **k):
        calls["identity"] += 1
        return real_identity(*a, **k)

    def application_resolve(*a, **k):
        calls["application"] += 1
        return real_application(*a, **k)

    monkeypatch.setattr(ident, "resolve", identity_resolve)
    monkeypatch.setattr(application_store, "resolve", application_resolve)
    monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
    monkeypatch.setattr(proxy, "PROVIDER_KEYS", dict(KEYS))
    monkeypatch.setattr(proxy, "_ATTR_OUTCOMES", {})
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()), identity=ident)
    doc = {"upstreams": [{"id": "anthropic", "base": f"http://{proxy.ANTHROPIC_API}", "family": "anthropic",
                          "default_for": ["anthropic"]}]}
    f = tmp_path / "upstreams.json"
    f.write_text(json.dumps(doc), encoding="utf-8")
    table = proxy._load_upstreams({"CC_UPSTREAMS_FILE": str(f), "CC_SANDBOX": "1"})
    assert table is not None and table.ok
    monkeypatch.setattr(proxy, "UPSTREAMS", table)
    yield s, calls, db
    s.close()


def test_a_token_request_resolves_identity_and_application_once(counted):
    s, calls, db = counted
    tok = _token(db["dsn"])
    status, _ = s.post(_payload(), headers={"x-api-key": tok})
    assert status == 200
    assert calls == {"identity": 1, "application": 1}, calls
    status, _ = s.post(_payload("again"), headers={"x-api-key": tok})
    assert status == 200
    assert calls == {"identity": 2, "application": 2}, "one of each per request, on every request"


def test_a_revoked_token_is_still_refused(counted):
    import psycopg
    s, calls, db = counted
    tok = _token(db["dsn"])
    assert s.post(_payload(), headers={"x-api-key": tok})[0] == 200
    with psycopg.connect(db["dsn"], autocommit=True) as c:
        c.execute("UPDATE cc_workspace_tokens SET revoked_at = NOW() WHERE token_id = %s", (tok[5:21],))
    db["ident"].resolvers[0].clear_cache()  # what the listener's notification does
    status, body = s.post(_payload(), headers={"x-api-key": tok})
    assert status == 401 and json.loads(body) == _refusal_shape("anthropic", "token_revoked")
    assert calls == {"identity": 2, "application": 1}, "a refused token never reaches the application lookup"


def test_a_failing_application_lookup_still_fails_closed(counted, monkeypatch):
    s, calls, db = counted
    tok = _token(db["dsn"])

    def broken(*a, **k):
        calls["application"] += 1
        raise RuntimeError("application table unreadable")

    monkeypatch.setattr(application_store, "resolve", broken)
    status, body = s.post(_payload(), headers={"x-api-key": tok})
    assert status == 503 and b"application_unavailable" in body
    assert calls["application"] == 1


def test_local_mode_resolves_nothing(proxy, monkeypatch):
    calls = {"application": 0}
    real = application_store.resolve

    def application_resolve(*a, **k):
        calls["application"] += 1
        return real(*a, **k)

    monkeypatch.setattr(application_store, "resolve", application_resolve)
    monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    try:
        assert s.post(_payload(), headers={"x-api-key": "sk-ant-client-key"})[0] == 200
    finally:
        s.close()
    assert calls["application"] == 0
