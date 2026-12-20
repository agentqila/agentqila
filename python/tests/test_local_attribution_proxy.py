"""L4: the proxy of a local install with workspaces on attributes a tokenless request to a workspace (a client profile
an admin mapped, else ws_default); `require_token` refuses it; with no attribution configured (flag off, shared mode,
no database) the traffic is exactly what it was. The snapshot is injected (no database); Rust decides."""
from __future__ import annotations

import pytest

import proxy_session as ps
from context_compiler import local_attribution as la
from context_compiler.trace import TraceWriter

PROMPT = "Investigate why the release script fails"
TOOLS = [{"name": "Task", "input_schema": {"type": "object"}}]
SESSION_A = "3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c01"
SESSION_B = "5b1e0c2d-7f3a-4b9c-8d0e-1a2b3c4d5e6f"
UA_CLAUDE = {"User-Agent": "claude-cli/2.0.0 (external, cli)"}


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_local_attr_test")


def _payload(text=PROMPT):
    return {"model": "claude-opus-5-5", "max_tokens": 64, "stream": False, "tools": TOOLS,
            "system": "You are Claude Code, Anthropic's official CLI for Claude.",
            "messages": [{"role": "user", "content": text}]}


class _Snap(la.LocalAttribution):
    """A LocalAttribution over a fixed snapshot (no database)."""

    def __init__(self, maps, active, mode="attribute_only"):
        super().__init__(None)
        self._fixed = (maps, active, mode)

    def _load(self):
        return self._fixed


def _session(proxy, monkeypatch, attribution):
    sink, pg = ps.Sink(), ps.FakePg()
    s = ps.start(proxy, monkeypatch, TraceWriter(sink), pg=pg)
    monkeypatch.setattr(proxy, "API_KEY", "sk-ant-configured")
    monkeypatch.setattr(proxy, "run_identity", proxy.RunIdentity())
    monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
    monkeypatch.setattr(proxy, "LOCAL_ATTRIBUTION", attribution)
    return s, sink, pg


def _post(s, session, headers=None):
    h = {"x-api-key": "sk-ant-client-key", "X-Claude-Code-Session-Id": session, **(headers or {})}
    return s.post(_payload(), headers=h)[0]


def _which_client(proxy):
    res = proxy._client_resolution("/v1/messages", list(UA_CLAUDE.items()))
    return res["client"]


def test_a_mapped_profile_lands_in_its_workspace_and_the_rest_in_ws_default(proxy, monkeypatch):
    client = _which_client(proxy)
    s, sink, pg = _session(proxy, monkeypatch, _Snap([(client, "ws_a")], ["ws_default", "ws_a"]))
    try:
        assert _post(s, SESSION_A, UA_CLAUDE) == 200
        assert _post(s, SESSION_B, {"User-Agent": "some-unknown-tool/1.0"}) == 200
        assert s.settle(2)
        by_ws = {r["workspace"]: r for r in sink.run_workspaces}
        assert set(by_ws) == {"ws_a", "ws_default"}, sink.run_workspaces
        assert by_ws["ws_a"]["unattributed"] is False and by_ws["ws_default"]["unattributed"] is True
        assert all(r["credential"] is None for r in sink.run_workspaces)
        steps = [r for r in sink.rows if r["component"] == "attribution"]
        assert any("local attribution (profile)" in str(r) for r in steps)
    finally:
        s.close()
        monkeypatch.undo()


def test_require_token_refuses_a_tokenless_request_in_the_client_shape(proxy, monkeypatch):
    s, sink, pg = _session(proxy, monkeypatch, _Snap([], ["ws_default"], "require_token"))
    try:
        assert _post(s, SESSION_A) == 401
        assert ps.Upstream.requests == []  # nothing was forwarded
    finally:
        s.close()
        monkeypatch.undo()


def test_attribute_only_never_refuses(proxy, monkeypatch):
    s, sink, pg = _session(proxy, monkeypatch, _Snap([], ["ws_default"], "attribute_only"))
    try:
        assert _post(s, SESSION_A) == 200
    finally:
        s.close()
        monkeypatch.undo()


def test_no_snapshot_yet_behaves_as_today(proxy, monkeypatch):
    class _Down(la.LocalAttribution):
        def _load(self):
            raise RuntimeError("database down")
    s, sink, pg = _session(proxy, monkeypatch, _Down(None))
    try:
        assert _post(s, SESSION_A) == 200
        assert s.settle(1)
        assert sink.run_workspaces == []
    finally:
        s.close()
        monkeypatch.undo()


def test_a_failing_hook_is_logged_the_run_proceeds_and_is_recorded_as_default_unattributed(proxy, monkeypatch, caplog):
    class _Boom(la.LocalAttribution):
        def decide(self, client, token_workspace=None):
            raise RuntimeError("decide exploded")
    s, sink, pg = _session(proxy, monkeypatch, _Boom(None))
    try:
        with caplog.at_level("WARNING"):
            assert _post(s, SESSION_A) == 200  # still forwarded
            assert s.settle(1)
        assert any("local attribution failed" in r.getMessage() and "RuntimeError" in r.getMessage()
                   for r in caplog.records), [r.getMessage() for r in caplog.records]
        (row,) = sink.run_workspaces  # never silently without a row
        assert row["workspace"] == "ws_default" and row["unattributed"] is True and row["principal"] is None
    finally:
        s.close()
        monkeypatch.undo()


def test_without_attribution_no_workspace_row_is_written(proxy, monkeypatch):
    """Flag off, shared mode or no database never builds LOCAL_ATTRIBUTION: today's local traffic."""
    s, sink, pg = _session(proxy, monkeypatch, None)
    try:
        assert _post(s, SESSION_A, UA_CLAUDE) == 200
        assert s.settle(1)
        assert sink.run_workspaces == [] and not [r for r in sink.rows if r["component"] == "attribution"]
    finally:
        s.close()
        monkeypatch.undo()


def test_start_builds_nothing_for_shared_mode_or_without_a_database():
    assert la.start("shared", object()) is None
    assert la.start("local", None) is None
