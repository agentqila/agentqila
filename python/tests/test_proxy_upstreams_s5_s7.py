"""Plan 2026-11-08 S5 (per-conversation state keyed by family and upstream), S6 (prices by family; an unknown model is
unpriced and flagged, never the default price) and S7 (a circuit breaker per upstream, its state in /__cc_status and
the Sources view). Uses the recording fakes of test_proxy_multi_upstream."""
import http.client
import json
import socket
import time

import pytest

from context_compiler import _core, client_profiles, cost_tracker
from context_compiler import upstream_routes as ur
from context_compiler.upstream_deadline import Timeouts

from test_proxy_multi_upstream import (ANT_KEY, CLIENT_ANT, CLIENT_OAI, CODEX_UA, OAI_KEY, _claude, _codex,  # noqa: F401
                                       _doc, _send, _serve, fakes, proxy)


@pytest.fixture
def make(proxy, fakes, monkeypatch):
    servers = []

    def build(doc=None, **extra_oai):
        client_profiles.reset()
        a, o = fakes
        t = ur.Table.from_text(json.dumps(doc or _doc(a, o, **extra_oai)), sandbox=True, env={},
                               default_keys={"anthropic": ANT_KEY, "openai": OAI_KEY}, base_timeouts=Timeouts())
        srv = _serve(proxy, monkeypatch, t)
        servers.append(srv)
        return srv.server_address[:2], a, o, t

    yield build
    for s in servers:
        s.shutdown()
        s.server_close()
    _core.upstreams_reset()
    client_profiles.reset()
    proxy._BREAKERS.clear()


CHAT = {"model": "gpt-4.1", "messages": [{"role": "user", "content": "same words"}]}
MSG = {"model": "claude-opus-5-5", "max_tokens": 8, "messages": [{"role": "user", "content": "same words"}]}


# ── S5 ──

def test_state_scope_is_empty_for_legacy_and_the_anthropic_row(proxy):
    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    h._cc_up = h._cc_route = None
    assert h._state_scope() == ""
    assert proxy._scoped_conv("", "abc") == "abc"
    assert proxy._scoped_conv("openai_chat.openai", "abc") == "openai_chat.openai|abc"
    assert proxy._scoped_conv("openai_chat.openai", "") == ""


def _two_anthropic_rows(a):
    return {"upstreams": [
        {"id": "anthropic", "base": f"http://{a.host}", "family": "anthropic", "default_for": ["anthropic"]},
        {"id": "anthropic_eu", "base": f"http://{a.host}", "family": "anthropic"}]}


def test_identical_messages_on_two_upstreams_get_two_state_keys(make, proxy, fakes, monkeypatch):
    # OpenAI chat / Responses calls never reach the checkpoint or the cache guard (Anthropic-shaped state only), so the
    # overlap to prevent is two anthropic-family upstreams: same bytes, different rows, never one key
    a, _ = fakes
    addr, *_ = make(_two_anthropic_rows(a))
    keys, scopes = [], []
    monkeypatch.setattr(proxy.CACHE_GUARD, "check", lambda key, *x, **k: keys.append(key))
    real = proxy._checkpoint_begin
    monkeypatch.setattr(proxy, "_checkpoint_begin",
                        lambda data, ident, scope="": scopes.append(scope) or real(data, ident, scope))
    h = {"User-Agent": "claude-cli/2.1", "x-api-key": CLIENT_ANT}
    assert _send(addr, "/v1/messages", MSG, h)[0] == 200
    client_profiles.load_text(json.dumps({"clients": {"claude_code": {"upstream": "anthropic_eu"}}}))
    assert _send(addr, "/v1/messages", MSG, h)[0] == 200
    assert scopes == ["anthropic.anthropic", "anthropic.anthropic_eu"]  # empty only for the real api.anthropic.com
    assert len(keys) == 2 and keys[0] != keys[1] and "anthropic.anthropic_eu|" in keys[1]


# ── S6 ──

def test_prices_are_by_family_and_gpt5_codex_is_unpriced():
    assert cost_tracker.price_known("claude-opus-5-5", wire="anthropic")
    assert not cost_tracker.price_known("claude-opus-5-5", wire="openai")
    assert cost_tracker.price_known("gpt-4.1", wire="openai")
    assert not cost_tracker.price_known("gpt-5-codex", wire="openai")
    assert not cost_tracker.price_known("gpt-4o", wire="anthropic")


def test_a_run_delta_never_charges_the_default_price(proxy):
    from context_compiler import runs
    assert runs.request_cost("gpt-5-codex", 1000, 100, 0, 0, 0, wire="openai") == (0.0, True)
    cost, unpriced = runs.request_cost("claude-opus-5-5", 1000, 100, 0, 0, 0, wire="anthropic")
    assert cost > 0 and unpriced is False


class _Pg:
    def __init__(self):
        self.usage = []

    def emit_llm_usage(self, row):
        self.usage.append(row)


def test_usage_rows_say_unpriced_and_name_the_upstream(make, proxy, monkeypatch):
    addr, *_ = make()
    pg = _Pg()
    monkeypatch.setattr(proxy, "pg_sink", pg)
    assert _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")[0] == 200  # the fake answers model gpt-5-codex
    assert _send(addr, "/v1/messages", MSG, {"User-Agent": "claude-cli/2.1", "x-api-key": CLIENT_ANT})[0] == 200
    t0 = time.time()
    while len(pg.usage) < 2 and time.time() - t0 < 10:
        time.sleep(0.05)
    by = {r["model"]: r for r in pg.usage}
    assert by["gpt-5-codex"]["unpriced"] is True and by["gpt-5-codex"]["upstream_id"] == "openai"
    assert by["claude-opus-5-5"]["unpriced"] is False and by["claude-opus-5-5"]["upstream_id"] == "anthropic"


def test_legacy_usage_rows_are_unchanged(proxy, fakes, monkeypatch):
    a, _ = fakes
    monkeypatch.setattr(proxy, "UPSTREAMS", None)
    monkeypatch.setattr(proxy, "ANTHROPIC_API", a.host)
    monkeypatch.setattr(proxy, "UPSTREAM_SCHEME", "http")
    monkeypatch.setattr(proxy, "cbe", None)
    pg = _Pg()
    monkeypatch.setattr(proxy, "pg_sink", pg)
    srv = proxy.ThreadingHTTPServer(("127.0.0.1", 0), proxy.CCProxyHandler)
    import threading
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert _send(srv.server_address[:2], "/v1/messages", MSG, {"User-Agent": "claude-cli/2.1",
                                                                     "x-api-key": CLIENT_ANT})[0] == 200
        t0 = time.time()
        while not pg.usage and time.time() - t0 < 10:
            time.sleep(0.05)
        assert "upstream_id" not in pg.usage[0] and "unpriced" not in pg.usage[0]
    finally:
        srv.shutdown()
        srv.server_close()


# ── S7 ──

def _closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_the_breaker_opens_per_upstream_and_refuses_fast(make, proxy, fakes, monkeypatch):
    a, _ = fakes
    monkeypatch.setattr(proxy, "CIRCUIT_FAILURES", 2)
    monkeypatch.setattr(proxy, "CIRCUIT_OPEN_S", 30.0)
    dead = f"127.0.0.1:{_closed_port()}"
    doc = {"upstreams": [
        {"id": "anthropic", "base": f"http://{a.host}", "family": "anthropic", "default_for": ["anthropic"]},
        {"id": "openai", "base": f"http://{dead}", "family": "openai_responses", "default_for": ["openai_responses"],
         "timeouts": {"connect": 1}}]}
    addr, *_ = make(doc)
    for _ in range(2):
        assert _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")[0] == 502
    t0 = time.monotonic()
    st, headers, body = _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")
    assert st == 503 and json.loads(body)["error"]["code"] == "upstream_unavailable"
    assert int(headers["Retry-After"]) >= 1 and time.monotonic() - t0 < 0.5
    assert _claude(addr, **{"x-api-key": CLIENT_ANT})[0] == 200  # the other upstream is untouched
    rows = {u["id"]: u for u in proxy._upstreams_status()["upstreams"]}
    assert rows["openai"]["circuit"] == "open" and rows["anthropic"]["circuit"] == "closed"
    assert rows["openai"]["last_error_class"] and "127.0.0.1" not in json.dumps(rows["openai"]["last_error_class"])


def test_half_open_probe_closes_the_breaker_after_recovery(make, proxy, monkeypatch):
    monkeypatch.setattr(proxy, "CIRCUIT_FAILURES", 2)
    monkeypatch.setattr(proxy, "CIRCUIT_OPEN_S", 0.4)
    addr, a, o, _ = make()
    o.mode = "fail500"
    assert _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")[0] == 500
    assert _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")[0] == 500
    assert _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")[0] == 503
    o.mode = "ok"
    time.sleep(0.5)
    assert _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")[0] == 200  # the probe
    assert {u["id"]: u for u in proxy._upstreams_status()["upstreams"]}["openai"]["circuit"] == "closed"


def test_legacy_has_no_breaker(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "UPSTREAMS", None)
    assert proxy._upstreams_status() is None


def test_sources_details_list_each_upstream():
    from context_compiler import sources_api
    up = {"upstreams": [{"id": "openai", "host": "api.openai.com", "family": "openai_responses", "circuit": "open",
                         "last_error_class": "ConnectionRefusedError", "refusal": None}]}
    assert sources_api.upstream_lines({"upstreams": up}) == [
        {"id": "openai", "host": "api.openai.com", "family": "openai_responses", "circuit": "open",
         "last_error_class": "ConnectionRefusedError", "refusal": None}]
    assert sources_api.upstream_lines({}) == []


# ── fix round 2026-11-08 (opus review) ──

def test_run_delta_prices_with_the_routed_wire_and_honours_unpriced():
    from context_compiler import runs

    class _Ctx:
        run_id, parent_run_id, tool_use_id, session_id, title = "r", None, "", "", ""
        first_request, new_turn, retry, prompt_kind, prompt_sender = True, False, False, "", ""

    class _Trace:
        run, policy, identity, started_at = _Ctx(), {"client": "codex"}, None, 0.0
        _steps, tool_decisions = [], []

    def cost(row):
        t = _Trace()
        t.usage_row = row
        return runs.run_delta(t, [], now=1.0)["cost_usd"]
    base = {"input_tokens": 1000, "output_tokens": 100, "cache_read_tokens": 0, "cache_write_tokens": 0}
    assert cost({**base, "model": "claude-opus-5-5"}) > 0
    assert cost({**base, "model": "claude-opus-5-5", "upstream_wire": "openai"}) == 0.0  # another provider's row
    assert cost({**base, "model": "gpt-4.1", "upstream_wire": "openai"}) > 0
    assert cost({**base, "model": "gpt-4.1", "upstream_wire": "openai", "unpriced": True}) == 0.0
    assert cost({**base, "model": "some-unknown-model"}) == 0.0  # legacy too: never the default price


def test_spend_groups_carry_the_unpriced_flag():
    from context_compiler import spend
    row = ("k", "claude-opus-5-5", False, 2, 2, 0, 100, 0, 0, 0, 10, True)
    g, = spend.groups_of([row])
    assert g["unpriced"] is True
    out = spend.price([g])
    assert out["k"]["unpriced_requests"] == 2 and out["k"]["cost_usd"] == 0.0
    assert "m.unpriced" in spend.group_sql(spend.flagged_cte("TRUE", unpriced=True), "m.run_id", unpriced=True)
    assert "unpriced" not in spend.group_sql(spend.flagged_cte("TRUE"), "m.run_id")
    assert spend.groups_of([row[:-1]])[0]["unpriced"] is False


def test_stale_truncate_and_run_identity_keys_are_scoped(make, proxy, fakes, monkeypatch):
    a, _ = fakes
    addr, *_ = make(_two_anthropic_rows(a))
    monkeypatch.setitem(proxy.STALE, "mode", "warn")
    stale, runs_ = [], []
    real_stale, real_run = proxy._stale_truncate, proxy._resolve_run
    monkeypatch.setattr(proxy, "_stale_truncate", lambda trace, data, body, rc, conv, *r: stale.append(conv)
                        or real_stale(trace, data, body, rc, conv, *r))
    monkeypatch.setattr(proxy, "_resolve_run", lambda *x, **k: runs_.append(k.get("scope")) or real_run(*x, **k))
    h = {"User-Agent": "claude-cli/2.1", "x-api-key": CLIENT_ANT}
    assert _send(addr, "/v1/messages", MSG, h)[0] == 200
    client_profiles.load_text(json.dumps({"clients": {"claude_code": {"upstream": "anthropic_eu"}}}))
    assert _send(addr, "/v1/messages", MSG, h)[0] == 200
    assert len(stale) == 2 and stale[0] != stale[1] and stale[1].startswith("anthropic.anthropic_eu|")
    assert runs_ == ["anthropic.anthropic", "anthropic.anthropic_eu"]  # a loopback `anthropic` row is not the built-in


def _half_open(proxy, monkeypatch, make, row="openai"):
    monkeypatch.setattr(proxy, "CIRCUIT_FAILURES", 1)
    monkeypatch.setattr(proxy, "CIRCUIT_OPEN_S", 5.0)
    addr, a, o, t = make()
    br = proxy._breaker(t.rows[row])
    br.failure(time.monotonic() - 5.5)  # opened 5.5 s ago: half-open now; an unreleased probe blocks for 5 s
    return addr, br


def _probe_free(br, within=2.0):
    """True when the probe slot is free within `within` s (the response reaches the client before the handler's
    finally releases it); an unreleased probe holds the slot for the full 5 s period."""
    t0 = time.monotonic()
    while True:
        if br.admit(time.monotonic())[0] == "probe":
            return True
        if time.monotonic() - t0 > within:
            return False
        time.sleep(0.05)


def test_a_probe_refused_before_forwarding_is_released(make, proxy, monkeypatch):
    # a local refusal after the route (the budget and tool-policy refusals take the same exit; budgets need shared mode)
    addr, br = _half_open(proxy, monkeypatch, make)
    monkeypatch.setattr(proxy, "_client_tools_denied", lambda trace, data, path: True)
    assert _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")[0] == 403
    assert _probe_free(br)


def test_a_probe_ended_by_a_cache_guard_block_is_released(make, proxy, monkeypatch):
    addr, br = _half_open(proxy, monkeypatch, make, row="anthropic")  # only Anthropic calls reach the cache guard
    monkeypatch.setattr(proxy, "_cache_guard_step", lambda trace, rc, conv, body, *a: (body, object()))
    monkeypatch.setattr(proxy.CCProxyHandler, "_send_cache_miss_block",
                        lambda self, trace, conv, o: self._send_refusal("anthropic", 409, "cache_miss_blocked"))
    assert _send(addr, "/v1/messages", MSG, {"User-Agent": "claude-cli/2.1", "x-api-key": CLIENT_ANT})[0] == 409
    assert _probe_free(br)


def test_a_probe_whose_client_disconnects_is_released(make, proxy, monkeypatch):
    addr, br = _half_open(proxy, monkeypatch, make)
    s = socket.create_connection(addr, timeout=5)
    s.sendall(b"POST /v1/responses HTTP/1.1\r\nHost: p\r\nUser-Agent: " + CODEX_UA.encode()
              + b"\r\nContent-Type: application/json\r\nContent-Length: 500\r\n\r\n{\"model\":")
    s.close()
    time.sleep(1.0)  # the proxy takes the probe and sees the client gone (checking earlier would take it first)
    t0 = time.time()
    while not _probe_free(br) and time.time() - t0 < 2:
        time.sleep(0.2)
    assert time.time() - t0 < 2, "the probe was not released"


def test_a_probe_ended_by_an_exception_before_connect_is_released(make, proxy, monkeypatch):
    addr, br = _half_open(proxy, monkeypatch, make)

    def boom(self, trace, path):
        raise RuntimeError("before connect")
    monkeypatch.setattr(proxy.CCProxyHandler, "_identify", boom)
    try:
        _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")
    except Exception:
        pass
    assert _probe_free(br)


# ── review round 4 ──

def test_two_openai_rows_with_the_same_first_message_get_two_runs(make, proxy, fakes, monkeypatch):
    _, o = fakes
    doc = {"upstreams": [
        {"id": "openai", "base": f"http://{o.host}", "family": "openai_responses", "default_for": ["openai_responses", "openai_chat"]},
        {"id": "openai_b", "base": f"http://{o.host}", "family": "openai_chat"}]}
    addr, *_ = make(doc)
    pg = _Pg()
    monkeypatch.setattr(proxy, "pg_sink", pg)
    h = {"User-Agent": "OpenAI/Python 1.51", "Authorization": f"Bearer {CLIENT_OAI}"}
    assert _send(addr, "/v1/chat/completions", CHAT, h)[0] == 200
    client_profiles.load_text(json.dumps({"default_client": {"upstream": "openai_b", "level": "O0"}}))
    assert _send(addr, "/v1/chat/completions", CHAT, h)[0] == 200
    t0 = time.time()
    while len(pg.usage) < 2 and time.time() - t0 < 10:
        time.sleep(0.05)
    runs_ = [r.get("run_id") for r in pg.usage]
    assert len(runs_) == 2 and runs_[0] and runs_[1] and runs_[0] != runs_[1]


def test_a_stale_probe_token_cannot_free_a_newer_probe():
    br = _core.CircuitBreaker(1, 30.0)
    br.failure(0.0)
    v1, old = br.admit(30.0)
    v2, new = br.admit(61.0)
    assert (v1, v2) == ("probe", "probe") and old != new
    br.release(62.0, old)
    assert br.admit(62.5)[0] == "no"
    br.release(63.0, new)
    assert br.admit(63.5)[0] == "probe"
