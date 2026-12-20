"""Client profiles in the proxy (client-profiles Task 4a): resolution once per request on /v1/messages and
/v1/responses, the recorded client, hot reload of CC_CLIENTS_FILE, /__cc_status.clients. No profile field is enforced."""
from __future__ import annotations

import json
import os

import pytest
import proxy_session as ps
from context_compiler import client_profiles as cp
from context_compiler.trace import TraceWriter

UNKNOWN_UA = "my-own-tool/9.9"
MSG = {"model": "claude-opus-5-5", "max_tokens": 16, "messages": [{"role": "user", "content": "hello"}]}
RESP = {"model": "gpt-6.1-sol", "input": [{"role": "user", "content": "hello"}]}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(cp, "_clock", c)
    yield c


@pytest.fixture
def fresh(monkeypatch):
    monkeypatch.delenv("CC_CLIENTS_FILE", raising=False)
    cp.reset()
    yield
    monkeypatch.delenv("CC_CLIENTS_FILE", raising=False)
    cp.reset()


def _bump(path, text):
    """Rewrite with a later mtime (coarse filesystems)."""
    st = os.stat(path)
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


# ---- reload_if_changed (unit) ----

def test_reload_picks_up_a_change_at_most_once_per_second(fresh, clock, tmp_path, monkeypatch):
    f = tmp_path / "clients.json"
    f.write_text('{"clients":{"codex":{"level":"O1"}}}', encoding="utf-8")
    monkeypatch.setenv("CC_CLIENTS_FILE", str(f))
    assert cp.resolve("/v1/responses", "codex")["profile"]["level"] == "O1"
    d1 = cp.effective()["digest"]
    assert cp.reload_if_changed() is False  # unchanged
    _bump(f, '{"clients":{"codex":{"level":"O2"}}}')
    assert cp.reload_if_changed() is False  # within the second: not even stat'ed
    clock.t += 1.5
    assert cp.reload_if_changed() is True
    assert cp.resolve("/v1/responses", "codex")["profile"]["level"] == "O2"
    assert cp.effective()["digest"] != d1


def test_a_refused_reload_keeps_the_previous_table(fresh, clock, tmp_path, monkeypatch):
    f = tmp_path / "clients.json"
    f.write_text('{"clients":{"codex":{"level":"O1"}}}', encoding="utf-8")
    monkeypatch.setenv("CC_CLIENTS_FILE", str(f))
    d1 = cp.effective()["digest"]
    _bump(f, '{"clients":{"codex":{"level":"O9"}}}')
    clock.t += 2
    assert cp.reload_if_changed() is True
    assert cp.effective()["digest"] == d1
    assert cp.last_audit()["ok"] is False


def test_reload_never_raises(fresh, clock, monkeypatch, tmp_path):
    monkeypatch.setenv("CC_CLIENTS_FILE", str(tmp_path / "missing.json"))
    clock.t += 5
    assert cp.reload_if_changed() is False


def test_the_route_is_normalized_in_the_proxy():
    proxy = ps.load_proxy("cc_client_route_test")
    assert proxy._client_route("/v1/messages?beta=true") == "/v1/messages"
    assert proxy._client_route("/v1/responses/") == "/v1/responses"
    assert proxy._client_route("/") == "/"


# ---- through the proxy ----

@pytest.fixture
def live(fresh, monkeypatch):
    proxy = ps.load_proxy("cc_client_profiles_proxy_test")
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, "block"))
    sink = ps.Sink()
    session = ps.start(proxy, monkeypatch, TraceWriter(sink))
    yield proxy, session, sink
    session.close()


def _clients(sink):
    """The recorded client of each request, in order (the provider_policy step's policy)."""
    out = []
    for r in sink.rows:
        if r.get("component") == "provider_policy":
            d = r.get("detail")
            out.append((json.loads(d) if isinstance(d, str) else d or {}).get("client"))
    return out


def _status(session):
    s, raw = session.get("/__cc_status")
    assert s == 200
    return json.loads(raw)["clients"]


def _post(session, ua, path="/v1/messages", body=None):
    body = body or (MSG if "messages" in path else RESP)
    status, _ = session.post(body, headers={"User-Agent": ua}, path=path)
    assert status == 200, status


def _capture(proxy, monkeypatch):
    """Every per-request resolution, in order."""
    got, real = [], proxy._client_resolution

    def wrap(path, headers):
        r = real(path, headers)
        got.append(r)
        return r
    monkeypatch.setattr(proxy, "_client_resolution", wrap)
    return got


def _today(proxy, ua, path="/v1/messages", body=None):
    """The legacy client today's policy resolution gives (no profile involved)."""
    body = body or (MSG if "messages" in path else RESP)
    return proxy.resolve_policy(body["model"], path, [("User-Agent", ua), ("anthropic-version", "2023-06-01")],
                                proxy._system_prefix(body.get("system")), proxy.POLICY_OVERRIDES)["client"]


def test_operator_default_never_replaces_the_legacy_client(fresh, tmp_path, monkeypatch):
    f = tmp_path / "clients.json"
    f.write_text('{"default_client":{"level":"O1"}}', encoding="utf-8")
    monkeypatch.setenv("CC_CLIENTS_FILE", str(f))
    proxy = ps.load_proxy("cc_client_profiles_legacy_test")
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, "block"))
    got = _capture(proxy, monkeypatch)
    sink = ps.Sink()
    session = ps.start(proxy, monkeypatch, TraceWriter(sink))
    sys_body = {**MSG, "system": "You are Claude Code, Anthropic's official CLI."}
    cases = [(UNKNOWN_UA, sys_body, "claude_code"), ("claude-code/1.0", None, "claude_code"),
             ("cursor/0.50", None, "cursor"), ("anthropic-python/0.40", None, "sdk")]
    try:
        for ua, body, _ in cases:
            _post(session, ua, body=body)
        assert session.settle(len(cases))
        recorded = _clients(sink)
        for i, (ua, body, legacy) in enumerate(cases):
            assert recorded[i] == legacy == _today(proxy, ua, body=body)
            # vault types (and the PII fallback keyed on client != claude_code) follow the legacy client
            assert proxy.vault_types_for(recorded[i]) == proxy.vault_types_for(legacy)
        prof = [(r["client"], r["matched_by"], r["applied"]) for r in got]
        assert prof[0] == ("unknown", "default", True)  # system-prompt detection is legacy-only
        assert prof[2] == ("unknown", "default", True) and prof[3] == ("unknown", "default", True)
        assert prof[1][0] in ("claude_code", "unknown")
        assert _status(session)["default_applied"] is True
    finally:
        session.close()


def test_known_clients_routes_and_unknown_without_a_file(live, monkeypatch):
    proxy, session, sink = live
    got = _capture(proxy, monkeypatch)
    _post(session, "claude-cli/2.1.0 (external, cli)")
    _post(session, "codex_cli_rs/0.46.0", "/v1/responses")
    _post(session, "claude-cli/2.1.0 (external, cli)", "/v1/messages?beta=true")
    _post(session, "codex_cli_rs/0.46.0", "/v1/responses/")
    _post(session, UNKNOWN_UA)
    assert session.settle(5)
    recorded = _clients(sink)
    assert recorded[:4] == ["claude_code", "codex", "claude_code", "codex"]
    assert recorded[4] == _today(proxy, UNKNOWN_UA)  # no file: exactly today's legacy client
    assert [r["client"] for r in got] == ["claude_code", "codex", "claude_code", "codex", "unknown"]
    assert [r["applied"] for r in got] == [True, True, True, True, False]
    st = _status(session)
    assert st["default_applied"] is False and st["digest"] == cp.builtin_digest()
    assert isinstance(st["profiles"], int) and st["profiles"] >= 2
    assert set(st) == {"digest", "profiles", "default_applied", "last_audit"}


def test_operator_default_hot_reload_and_refusal(fresh, clock, tmp_path, monkeypatch):
    f = tmp_path / "clients.json"
    f.write_text('{"clients":{"codex":{"level":"O1"}},"default_client":{"level":"O1"}}', encoding="utf-8")
    monkeypatch.setenv("CC_CLIENTS_FILE", str(f))
    proxy = ps.load_proxy("cc_client_profiles_reload_test")
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, "block"))
    sink = ps.Sink()
    session = ps.start(proxy, monkeypatch, TraceWriter(sink))
    try:
        got = _capture(proxy, monkeypatch)
        _post(session, UNKNOWN_UA)
        assert session.settle(1)
        assert _clients(sink)[-1] == _today(proxy, UNKNOWN_UA)  # legacy client untouched
        assert (got[-1]["client"], got[-1]["matched_by"], got[-1]["applied"]) == ("unknown", "default", True)
        st = _status(session)
        assert st["default_applied"] is True
        d1 = st["digest"]
        _bump(f, '{"clients":{"codex":{"level":"O2"}},"default_client":{"level":"O1"}}')
        clock.t += 2
        _post(session, "codex_cli_rs/0.46.0", "/v1/responses")
        assert session.settle(2)
        assert cp.resolve("/v1/responses", "codex_cli_rs/0.46.0")["profile"]["level"] == "O2"
        d2 = _status(session)["digest"]
        assert d2 != d1
        _bump(f, '{"clients":{"codex":{"level":"O9"}}}')
        clock.t += 2
        _post(session, "codex_cli_rs/0.46.0", "/v1/responses")
        assert session.settle(3)
        st = _status(session)
        assert st["digest"] == d2 and st["last_audit"]["ok"] is False
    finally:
        session.close()


# ---- Task 4b: enforcement, narrow-only ----

from embedded_golden import SECRET  # noqa: E402

LONG = ("The deployment pipeline builds the service, runs the unit tests, then publishes the image. " * 30)
MSG_LONG = {**MSG, "messages": [{"role": "user", "content": LONG}]}
RESP_LONG = {**RESP, "input": [{"role": "user", "content": LONG}]}
CLAUDE_UA, CODEX_UA = "claude-cli/2.1.0 (external, cli)", "codex_cli_rs/0.46.0"


class FakeStore:
    def __init__(self):
        self.pairs = []

    def store(self, pair):
        self.pairs.append(pair)


def _levels(proxy, monkeypatch):
    """Every level the interceptor hands the core, in order."""
    got, real = [], proxy.cc._process_kwargs

    def wrap(*a, **k):
        kw = real(*a, **k)
        got.append(kw["level"])
        return kw
    monkeypatch.setattr(proxy.cc, "_process_kwargs", wrap)
    return got


def _scored(proxy, monkeypatch, enabled):
    """Install prompt scoring on/off; returns the list of requests whose prompt was extracted for scoring."""
    import types
    got, real = [], proxy._prompt_parts
    monkeypatch.setattr(proxy, "PROMPT_CFG", types.SimpleNamespace(enabled=enabled, ask_first="off"))
    monkeypatch.setattr(proxy, "_prompt_parts", lambda *a, **k: (got.append(1), real(*a, **k))[1])
    return got


def _session_with_file(monkeypatch, tmp_path, name, text):
    f = tmp_path / "clients.json"
    f.write_text(text, encoding="utf-8")
    monkeypatch.setenv("CC_CLIENTS_FILE", str(f))
    proxy = ps.load_proxy(name)
    monkeypatch.setattr(proxy, "_safety_overrides", lambda policy: (None, "block"))
    return proxy, ps.start(proxy, monkeypatch, TraceWriter(ps.Sink())), f


def test_builtin_claude_code_is_unchanged(live, monkeypatch):
    proxy, session, _ = live
    levels = _levels(proxy, monkeypatch)
    _post(session, CLAUDE_UA, body=MSG_LONG)
    assert levels and set(levels) == {"O2"}  # the built-in profile is O2: exactly today's level
    levels.clear()
    _post(session, UNKNOWN_UA, body={**MSG, "messages": [{"role": "user", "content": "Other. " + LONG}]})
    assert set(levels) == {"O2"}


def test_builtin_codex_is_o0_and_storage_follows_the_install(live, monkeypatch):
    proxy, session, _ = live
    levels = _levels(proxy, monkeypatch)
    store = FakeStore()
    monkeypatch.setattr(proxy.cc, "_content_store", store)  # install content storage ON
    _post(session, CODEX_UA, "/v1/responses", RESP_LONG)
    assert levels and set(levels) == {"O1"}
    assert store.pairs  # fix round 1: the built-in allows storage, so the install setting decides (ON here)


def test_content_storage_is_narrow_only(fresh, tmp_path, monkeypatch):
    proxy, session, _ = _session_with_file(monkeypatch, tmp_path, "cc_cp_store_test",
                                           '{"clients":{"claude_code":{"content_storage":true},'
                                           '"codex":{"content_storage":false}}}')
    try:
        store = FakeStore()
        monkeypatch.setattr(proxy.cc, "_content_store", store)  # install ON, profile false: nothing stored
        _post(session, CODEX_UA, "/v1/responses", RESP_LONG)
        assert store.pairs == []
        _post(session, CLAUDE_UA, body=MSG_LONG)  # install ON, profile true: stored
        assert store.pairs
        rec = _recording(proxy, monkeypatch)
        monkeypatch.setattr(proxy, "STORE_CONTENT", False)  # install OFF, profile true: still nothing
        monkeypatch.setattr(proxy.cc, "_content_store", None)
        _post(session, CLAUDE_UA, body={**MSG, "messages": [{"role": "user", "content": LONG + "y"}]})
        assert session.settle(3)
        assert rec and rec[-1]["store_content"] is False
    finally:
        session.close()


def test_prompt_scoring_is_narrow_only(fresh, tmp_path, monkeypatch):
    proxy, session, _ = _session_with_file(monkeypatch, tmp_path, "cc_cp_scoring_test",
                                           '{"clients":{"claude_code":{"prompt_scoring":"off"}}}')
    try:
        got = _scored(proxy, monkeypatch, True)  # install on + profile off: not scored
        _post(session, CLAUDE_UA)
        assert got == []
        _post(session, UNKNOWN_UA)  # not applied: today's behaviour (scored)
        assert got == [1]
    finally:
        session.close()
    cp.reset()
    proxy, session, _ = _session_with_file(monkeypatch, tmp_path, "cc_cp_scoring2_test",
                                           '{"clients":{"claude_code":{"prompt_scoring":"on"}}}')
    try:
        got = _scored(proxy, monkeypatch, False)  # install off + profile on: not scored
        _post(session, CLAUDE_UA)
        assert got == []
    finally:
        session.close()


def test_operator_default_deny_all_refuses_tools(fresh, tmp_path, monkeypatch):
    proxy, session, _ = _session_with_file(monkeypatch, tmp_path, "cc_cp_deny_test",
                                           '{"default_client":{"tools":{"mode":"deny_all"}}}')
    tools = [{"type": "function", "name": "ls", "parameters": {"type": "object"}}]
    try:
        n = len(ps.Upstream.bodies)
        status, raw = session.post({**RESP, "tools": tools}, headers={"User-Agent": UNKNOWN_UA}, path="/v1/responses")
        assert status == 403
        err = json.loads(raw)["error"]
        assert err["code"] == "client_tools_denied" and "deny_all" not in json.dumps(err)
        assert len(ps.Upstream.bodies) == n  # nothing forwarded
        status, _ = session.post({**RESP, "tools": tools}, headers={"User-Agent": UNKNOWN_UA})
        assert status == 403  # Anthropic shape too
        status, _ = session.post({**RESP, "tools": tools}, headers={"User-Agent": CODEX_UA}, path="/v1/responses")
        assert status == 200  # built-in codex (gate): as before
        _post(session, UNKNOWN_UA, "/v1/responses")  # no tools: passes
    finally:
        session.close()


def test_level_change_at_runtime_takes_effect(fresh, clock, tmp_path, monkeypatch):
    proxy, session, f = _session_with_file(monkeypatch, tmp_path, "cc_cp_level_reload_test", '{"clients":{}}')
    try:
        levels = _levels(proxy, monkeypatch)
        _post(session, CODEX_UA, "/v1/responses", RESP_LONG)
        assert set(levels) == {"O1"}
        _bump(f, '{"clients":{"codex":{"level":"O2"}}}')
        clock.t += 2
        levels.clear()
        _post(session, CODEX_UA, "/v1/responses", {**RESP_LONG, "input": [{"role": "user", "content": LONG + "z"}]})
        assert levels and set(levels) == {"O2"}
    finally:
        session.close()


def test_inline_mcp_profile_denial_prevents_provider_dispatch(fresh, tmp_path, monkeypatch):
    proxy, session, _ = _session_with_file(monkeypatch, tmp_path, "cc_cp_mcp_deny_test",
        '{"default_client":{"tools":{"mode":"gate"},"mcp":{"mode":"deny"}}}')
    try:
        for path, payload in (("/v1/messages", {**MSG,"mcp_servers":[{"name":"private-server","url":"https://example.org/mcp"}]}),
                              ("/v1/responses", {**RESP,"tools":[{"type":"mcp","server_label":"private-server","server_url":"https://example.org/mcp"}]})):
            before = len(ps.Upstream.bodies)
            status, _ = session.post(payload, headers={"User-Agent":UNKNOWN_UA}, path=path)
            assert status == 403 and len(ps.Upstream.bodies) == before
    finally:
        session.close()


def test_safety_still_blocks_a_secret_at_o0(live):
    proxy, session, _ = live
    body = {**RESP, "input": [{"role": "user", "content": f"deploy with key {SECRET} please"}]}
    n = len(ps.Upstream.bodies)
    session.post(body, headers={"User-Agent": CODEX_UA}, path="/v1/responses")
    sent = [b if isinstance(b, str) else b.decode("utf-8", "replace") for b in ps.Upstream.bodies[n:] if b]
    # the secret guard still runs at O0: the item is replaced by the guardrail's block marker (today's behaviour)
    assert all("BLOCKED by guardrail" in b for b in sent)
    assert not any(SECRET in (b if isinstance(b, str) else b.decode("utf-8", "replace"))
                   for b in ps.Upstream.bodies if b)


def _recording(proxy, monkeypatch):
    """The keyword arguments of every request's recording step."""
    got, real = [], proxy.pipeline_steps.recording_steps

    def wrap(trace, **kw):
        got.append(kw)
        return real(trace, **kw)
    monkeypatch.setattr(proxy.pipeline_steps, "recording_steps", wrap)
    return got


class FakeDebug:
    def __init__(self):
        self.lines = []

    def debug(self, *a, **k):
        self.lines.append(a)

    def flush(self):
        pass


def _debug_on(proxy, monkeypatch):
    d = FakeDebug()
    monkeypatch.setattr(proxy, "_debug_handler", d)  # install debug log ON
    monkeypatch.setattr(proxy, "debug_logger", d)
    return d


def test_no_file_builtins_keep_install_storage_and_debug_log(live, monkeypatch):
    proxy, session, _ = live
    monkeypatch.setattr(proxy, "STORE_CONTENT", True)
    store, dbg, rec = FakeStore(), _debug_on(proxy, monkeypatch), _recording(proxy, monkeypatch)
    monkeypatch.setattr(proxy.cc, "_content_store", store)
    _post(session, CLAUDE_UA, body={**MSG, "messages": [{"role": "user", "content": "Built-in. " + LONG}]})
    assert session.settle(1)
    assert store.pairs and dbg.lines  # the unchanged case: built-in claude_code stores and logs as today
    assert rec[-1]["store_content"] is True and rec[-1]["debug_log"] is True
    n = len(store.pairs)
    _post(session, CODEX_UA, "/v1/responses", {**RESP, "input": [{"role": "user", "content": "Cx. " + LONG}]})
    assert len(store.pairs) > n  # built-in codex (O1) still stores with the install on


def test_file_codex_content_storage_false_narrows_codex_only(fresh, tmp_path, monkeypatch):
    proxy, session, _ = _session_with_file(monkeypatch, tmp_path, "cc_cp_codex_store_test",
                                           '{"clients":{"codex":{"content_storage":false}}}')
    try:
        monkeypatch.setattr(proxy, "STORE_CONTENT", True)
        store = FakeStore()
        monkeypatch.setattr(proxy.cc, "_content_store", store)
        _post(session, CODEX_UA, "/v1/responses", RESP_LONG)
        assert store.pairs == []
        _post(session, CLAUDE_UA, body=MSG_LONG)
        assert store.pairs
    finally:
        session.close()


def test_debug_log_is_narrow_only(fresh, tmp_path, monkeypatch):
    proxy, session, _ = _session_with_file(monkeypatch, tmp_path, "cc_cp_debug_test",
                                           '{"clients":{"claude_code":{"debug_logs":false},'
                                           '"codex":{"debug_logs":true}}}')
    try:
        rec = _recording(proxy, monkeypatch)
        dbg = _debug_on(proxy, monkeypatch)  # install ON + profile false: no debug record
        _post(session, CLAUDE_UA, body=MSG_LONG)
        assert session.settle(1)
        assert dbg.lines == [] and rec[-1]["debug_log"] is False
        _post(session, UNKNOWN_UA, body={**MSG, "messages": [{"role": "user", "content": "Unk. " + LONG}]})
        assert session.settle(2)
        assert dbg.lines and rec[-1]["debug_log"] is True  # not applied: today's behaviour
        monkeypatch.setattr(proxy, "_debug_handler", None)  # install OFF + profile true: none
        dbg.lines.clear()
        _post(session, CODEX_UA, "/v1/responses", RESP_LONG)
        assert session.settle(3)
        assert dbg.lines == [] and rec[-1]["debug_log"] is False
    finally:
        session.close()


def test_cbe_content_free_follows_the_profile(fresh, tmp_path, monkeypatch):
    proxy, session, _ = _session_with_file(monkeypatch, tmp_path, "cc_cp_cbe_test",
                                           '{"clients":{"claude_code":{"content_storage":false}}}')
    got = []

    class AnySink:
        def __getattr__(self, name):
            return lambda *a, **k: None
    try:
        monkeypatch.setattr(proxy, "STORE_CONTENT", True)
        monkeypatch.setattr(proxy, "pg_sink", AnySink())
        monkeypatch.setattr(proxy, "cbe", AnySink())
        monkeypatch.setattr(proxy, "_run_cbe_evaluation", lambda *a: got.append(a[-2]))  # (..., content_free, workspace)
        _post(session, CLAUDE_UA, body=MSG_LONG)  # install ON + profile false: content-free
        _post(session, UNKNOWN_UA, body={**MSG, "messages": [{"role": "user", "content": "Cbe. " + LONG}]})
        assert session.settle(2)
        import time
        for _ in range(50):
            if len(got) >= 2:
                break
            time.sleep(0.05)
        assert got[:2] == [True, False]
    finally:
        session.close()
