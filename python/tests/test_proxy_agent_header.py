"""X-CC-Agent on a proxied request: read from the headers, bounded to 64 characters, stored on the run only when an
application token made it, and never forwarded to the provider. No database: the identity resolver, the application
lookup and the scope are stubbed; the run delta is read where the trace writer hands it to the sink."""
from __future__ import annotations

import contextlib
import time
from types import SimpleNamespace

import pytest

import proxy_session as ps
from context_compiler import application_store, identity
from context_compiler.trace import TraceWriter

TOKEN = "ccwt_0123456789abcdef_" + "a" * 32
APP = {"application_id": "app_1", "client_profile": "claude_code", "version": 1, "environment": "dev"}


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_agent_header_test")


class _RunSink(ps.Sink):
    def __init__(self):
        super().__init__()
        self.runs = []

    def emit_run(self, delta):
        self.runs.append(delta)


class _Conn:
    def rollback(self):
        pass


class _Pool:
    @contextlib.contextmanager
    def connection(self, timeout=None):
        yield _Conn()


def _session(proxy, monkeypatch, application):
    res = identity.Identity(org="org_1", workspace="ws_1", principal={"sub": "svc_1"}, chain=("svc_1",),
                            credential_id="0123456789abcdef", kind="workspace_token", role="operator")
    ident = SimpleNamespace(pool=_Pool(), resolve=lambda *a: res, record=lambda *a, **k: None,
                            run_owners=lambda ids: {})
    sink = _RunSink()
    s = ps.start(proxy, monkeypatch, TraceWriter(sink), identity=ident)
    monkeypatch.setattr(proxy, "API_KEY", "sk-ant-configured")
    monkeypatch.setattr(proxy, "run_identity", proxy.RunIdentity())
    monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
    monkeypatch.setitem(proxy.PROVIDER_KEYS, "anthropic", "sk-ant-provider-key")
    monkeypatch.setattr(application_store, "resolve", lambda conn, ws, principal: application)
    monkeypatch.setattr(proxy.CCProxyHandler, "_scope", lambda self, trace, family, headers, r: (None, ""),
                        raising=False)
    return s, sink


def _post(s, **extra):
    payload = {"model": "claude-opus-5-5", "max_tokens": 64, "stream": False,
               "messages": [{"role": "user", "content": "hello"}]}
    return s.post(payload, headers={"X-CC-Token": TOKEN, **extra})


def _run_header(sink, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end and not sink.runs:
        time.sleep(0.02)
    assert sink.runs, "no run delta reached the sink"
    return sink.runs[-1].get("agent_header")


def test_agent_header_helper_takes_first_value_and_bounds_length(proxy):
    assert proxy._agent_header([("x-cc-agent", "planner"), ("X-CC-Agent", "writer")]) == "planner"
    assert proxy._agent_header({"X-CC-AGENT": "planner"}) == "planner"
    assert proxy._agent_header([("accept", "*/*")]) is None
    assert proxy._agent_header([("x-cc-agent", "  ")]) is None
    assert proxy._agent_header([("x-cc-agent", "a" * 100)]) == "a" * 64


def test_agent_header_is_stored_on_the_run_with_an_application_token(proxy, monkeypatch):
    s, sink = _session(proxy, monkeypatch, APP)
    try:
        _post(s, **{"X-CC-Agent": "planner"})
        assert _run_header(sink) == "planner"
    finally:
        s.close()


def test_agent_header_without_application_is_not_stored(proxy, monkeypatch):
    s, sink = _session(proxy, monkeypatch, None)
    try:
        _post(s, **{"X-CC-Agent": "planner"})
        assert _run_header(sink) is None
    finally:
        s.close()


def test_agent_header_is_not_forwarded_upstream(proxy, monkeypatch):
    s, sink = _session(proxy, monkeypatch, APP)
    try:
        _post(s, **{"X-CC-Agent": "planner"})
        _run_header(sink)
        assert ps.Upstream.requests, "the request never reached the upstream"
        assert "x-cc-agent" not in {k.lower() for k, _ in ps.Upstream.requests[-1][2]}
    finally:
        s.close()


def test_overlong_agent_header_is_truncated_to_64(proxy, monkeypatch):
    s, sink = _session(proxy, monkeypatch, APP)
    try:
        _post(s, **{"X-CC-Agent": "a" * 100})
        assert _run_header(sink) == "a" * 64
    finally:
        s.close()
