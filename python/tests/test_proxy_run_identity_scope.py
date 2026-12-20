"""G2 (tm-frameworks report): a proxied run is scoped by the credential, not only by the message text. Two
applications (or two workspaces) that send the same opening prompt get two runs, each attributed to its own caller;
a Claude Code session keeps grouping by its session id. No database: the identity resolver and the application
lookup are stubbed per request; run ids and workspace rows are read where the trace writer hands them to the sink."""
from __future__ import annotations

import contextlib
import time
import uuid
from types import SimpleNamespace

import pytest

import proxy_session as ps
from context_compiler import application_store, identity
from context_compiler.runs import RUN_NAMESPACE
from context_compiler.trace import TraceWriter

TOKEN = "ccwt_0123456789abcdef_" + "a" * 32
SESSION = "3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c01"
PROMPT = "Summarise the release notes"


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_run_identity_scope_test")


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


def _app(app_id):
    return {"application_id": app_id, "client_profile": "embedded_sdk", "version": 1, "environment": "dev"}


def _session(proxy, monkeypatch):
    """A proxy whose caller is `who["ws"]` / `who["app"]` at the time of each request."""
    who = {"ws": "ws_1", "app": "app_1", "principal": "svc_1"}

    def resolve(*a):
        return identity.Identity(org="org_1", workspace=who["ws"], principal={"sub": who["principal"]},
                                 chain=(who["principal"],), credential_id="0123456789abcdef",
                                 kind="workspace_token", role="operator")
    ident = SimpleNamespace(pool=_Pool(), resolve=resolve, record=lambda *a, **k: None, run_owners=lambda ids: {})
    sink = _RunSink()
    s = ps.start(proxy, monkeypatch, TraceWriter(sink), identity=ident)
    monkeypatch.setattr(proxy, "API_KEY", "sk-ant-configured")
    monkeypatch.setattr(proxy, "run_identity", proxy.RunIdentity())
    monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
    monkeypatch.setitem(proxy.PROVIDER_KEYS, "anthropic", "sk-ant-provider-key")
    monkeypatch.setattr(application_store, "resolve",
                        lambda conn, ws, principal: _app(who["app"]) if who["app"] else None)
    monkeypatch.setattr(proxy.CCProxyHandler, "_scope", lambda self, trace, family, headers, r: (None, ""),
                        raising=False)
    return s, sink, who


def _post(s, text=PROMPT, session=None, history=()):
    payload = {"model": "claude-opus-5-5", "max_tokens": 64, "stream": False,
               "messages": [{"role": "user", "content": text}, *history]}
    h = {"X-CC-Token": TOKEN}
    if session:
        h["X-Claude-Code-Session-Id"] = session
    return s.post(payload, headers=h)


def _runs(sink, n, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end and len(sink.runs) < n:
        time.sleep(0.02)
    assert len(sink.runs) >= n, sink.runs
    return [r["run_id"] for r in sink.runs[:n]]


def _ws_of(sink, run_id):
    return {r["workspace"] for r in sink.run_workspaces if r.get("run_id") == run_id}


def test_two_applications_with_the_same_first_prompt_get_two_runs(proxy, monkeypatch):
    s, sink, who = _session(proxy, monkeypatch)
    try:
        _post(s)
        who["app"], who["principal"] = "app_2", "svc_2"
        _post(s)
        who["app"], who["principal"] = "app_1", "svc_1"
        _post(s, history=[{"role": "assistant", "content": "ok"}, {"role": "user", "content": "more"}])
        a, b, a2 = _runs(sink, 3)
        assert a != b, "two applications must never share a run"
        assert a2 == a, "the first application's next turn continues its own run"
    finally:
        s.close()


def test_same_application_id_in_two_workspaces_gets_two_runs(proxy, monkeypatch):
    s, sink, who = _session(proxy, monkeypatch)
    try:
        _post(s)
        who["ws"] = "ws_2"
        _post(s)
        a, b = _runs(sink, 2)
        assert a != b
        assert _ws_of(sink, a) <= {"ws_1"} and _ws_of(sink, b) <= {"ws_2"}
    finally:
        s.close()


def test_a_principal_without_an_application_is_scoped_too(proxy, monkeypatch):
    s, sink, who = _session(proxy, monkeypatch)
    try:
        who["app"] = None
        _post(s)
        who["principal"] = "svc_2"
        _post(s)
        a, b = _runs(sink, 2)
        assert a != b
    finally:
        s.close()


def test_claude_code_session_grouping_is_unchanged(proxy, monkeypatch):
    s, sink, who = _session(proxy, monkeypatch)
    try:
        _post(s, text="first prompt", session=SESSION)
        who["app"], who["principal"] = "app_2", "svc_2"
        _post(s, text="another prompt", session=SESSION)
        a, b = _runs(sink, 2)
        want = str(uuid.uuid5(RUN_NAMESPACE, f"workspace:ws_1:session:{SESSION}"))
        assert a == b == want, "a session's run id is the session's, whatever application sent the call"
    finally:
        s.close()
