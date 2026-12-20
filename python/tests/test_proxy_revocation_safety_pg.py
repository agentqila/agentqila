"""Revocation safety end to end (proxy hardening, goal 3c), on a scratch Postgres database (never ccdb).

The documented bound: a token's cached facts are served only while the auth listener is healthy (a keepalive began
less than `health_s`, 5 s, ago). While it is unhealthy nothing is served from the cache and nothing is stored in it,
so a revocation is seen by the very next request. With a healthy listener a withdrawal's notification clears the
cache before the replica acknowledges it."""
from __future__ import annotations

import json

import pytest

import proxy_session as ps
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import identity, workspace_store as ws
from context_compiler.trace import TraceWriter
from test_proxy_workspace_tokens import (KEYS, _identifier, _payload, _prepare, _refusal_shape, _token,
                                         _wait, _withdraw_and_ack)


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_revocation_safety_test")


@requires_postgres
def test_a_dead_listener_serves_no_cached_fact_and_the_next_request_sees_the_revocation(proxy, monkeypatch):
    import psycopg
    with scratch_dsn("cc_pxrs") as dsn:
        _prepare(dsn)
        tok = _token(dsn)
        monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
        monkeypatch.setattr(proxy, "PROVIDER_KEYS", dict(KEYS))
        with _identifier(dsn, reconnect_s=60.0) as ident:
            s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()), identity=ident)
            try:
                r = ident.resolvers[0]
                assert s.post(_payload(), headers={"x-api-key": tok})[0] == 200
                assert s.post(_payload(), headers={"x-api-key": tok})[0] == 200
                assert r.status()["cache_hits"] >= 1 and r.status()["cache_size"] == 1
                before = proxy._attribution_status()["listener"]
                assert before["healthy"] is True and before["unhealthy_episodes"] == 0
                r.listener.close()  # the listener dies: it hears nothing from here on
                assert not r.listener.healthy()
                lookups = r.status()["lookups"]
                # still valid: answered by a lookup, never from the cache, and nothing new is cached
                assert s.post(_payload(), headers={"x-api-key": tok})[0] == 200
                assert r.status()["lookups"] == lookups + 1
                # revoked behind the listener's back (no notification can reach it)
                with psycopg.connect(dsn, autocommit=True) as c:
                    c.execute("UPDATE cc_workspace_tokens SET revoked_at = NOW() WHERE token_id = %s", (tok[5:21],))
                status, body = s.post(_payload(), headers={"x-api-key": tok})
                assert status == 401 and json.loads(body) == _refusal_shape("anthropic", "token_revoked")
                after = proxy._attribution_status()
                assert after["listener_ok"] is False and after["listener"]["healthy"] is False
                assert "postgresql" not in json.dumps(after)
            finally:
                s.close()


@requires_postgres
def test_a_lost_listener_connection_is_one_unhealthy_episode(proxy, monkeypatch):
    with scratch_dsn("cc_pxre") as dsn:
        _prepare(dsn)
        with _identifier(dsn, reconnect_s=0.2) as ident:
            lst = ident.resolvers[0].listener
            pid = lst.backend_pid()
            import psycopg
            with psycopg.connect(dsn, autocommit=True) as c:
                c.execute("SELECT pg_terminate_backend(%s)", (pid,))
            assert _wait(lambda: lst.health()["unhealthy_episodes"] == 1)
            assert lst.wait_healthy(10)  # back: reconnected, the cache was cleared before it is used again
            h = ident.listener_health()
            assert h["healthy"] is True and h["unhealthy_episodes"] == 1 and h["connects"] == 2


@requires_postgres
def test_a_healthy_listener_clears_cached_facts_on_a_withdrawal(proxy, monkeypatch):
    with scratch_dsn("cc_pxhc") as dsn:
        _prepare(dsn)
        tok = _token(dsn)
        monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
        monkeypatch.setattr(proxy, "PROVIDER_KEYS", dict(KEYS))
        with _identifier(dsn) as ident:
            s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()), identity=ident)
            try:
                r = ident.resolvers[0]
                assert s.post(_payload(), headers={"x-api-key": tok})[0] == 200
                assert r.status()["cache_size"] == 1
                _withdraw_and_ack(dsn, lambda c: ws.revoke_token(c, tok[5:21], "alice"))
                assert r.status()["cache_size"] == 0, "the notification cleared the cached facts before the ack"
                assert r.listener.health()["seconds_since_notify"] is not None
                status, body = s.post(_payload(), headers={"x-api-key": tok})
                assert status == 401 and json.loads(body) == _refusal_shape("anthropic", "token_revoked")
            finally:
                s.close()
