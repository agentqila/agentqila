"""One proxy, many providers (plan 2026-11-08, slice S2): the upstream of each request is chosen by route(path family,
profile) against the install allow-list (CC_UPSTREAMS_FILE); the client never picks it; each upstream gets its own
connection, timeouts and install key; hop-by-hop headers and Upgrade never pass; a redirect is never followed.

Two recording fake upstreams on loopback stand for Anthropic and OpenAI. Without a table the proxy is unchanged
(the legacy tests in this file, and every existing proxy test, run in that mode)."""
import http.client
import importlib.util
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from context_compiler import _core, client_profiles
from context_compiler import upstream_routes as ur
from context_compiler.upstream_deadline import Timeouts

_DEMO = Path(__file__).resolve().parents[2] / "proxy"
ANT_KEY = "sk-ant-install-key-0001"
OAI_KEY = "sk-openai-install-key-0002"
CLIENT_ANT = "sk-ant-client-key-0003"
CLIENT_OAI = "sk-openai-client-key-0004"
CLAUDE_UA = "claude-cli/2.1.291 (external, cli)"
CODEX_UA = "codex_cli_rs/0.50.0 (Windows 10.0.26200; x86_64)"
MESSAGES = {"model": "claude-opus-5-5", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
RESPONSES = {"model": "gpt-5-codex", "input": "hi"}


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_multi_upstream_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


class Fake:
    """A recording upstream: every request's method, path and headers; replies by `mode`."""

    def __init__(self, name):
        self.name, self.seen, self.mode = name, [], "ok"
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _any(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                fake.seen.append({"method": self.command, "path": self.path, "headers": list(self.headers.items()),
                                  "body": body})
                if fake.mode == "stall":
                    time.sleep(3)
                if fake.mode == "fail500":
                    out = b'{"type":"error","error":{"type":"api_error","message":"boom"}}'
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                    return
                if fake.mode == "not_modified":
                    self.send_response(304)
                    self.send_header("ETag", '"e1"')
                    self.end_headers()
                    return
                if fake.mode == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "https://evil.example.org/steal")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path.endswith("/responses"):
                    out = json.dumps({"id": "resp_1", "object": "response", "status": "completed", "model": "gpt-5-codex",
                                      "output": [{"type": "message", "role": "assistant",
                                                  "content": [{"type": "output_text", "text": "ok"}]}],
                                      "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4}}).encode()
                else:
                    out = json.dumps({"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                                      "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                                      "usage": {"input_tokens": 3, "output_tokens": 1}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            do_POST = do_GET = do_DELETE = _any

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.host = "127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def values(self):
        return [v for r in self.seen for _, v in r["headers"]]

    def header(self, i, name):
        return [v for k, v in self.seen[i]["headers"] if k.lower() == name.lower()]

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _doc(ant, oai, **extra_oai):
    return {"upstreams": [
        {"id": "anthropic", "base": f"http://{ant.host}", "family": "anthropic", "default_for": ["anthropic"]},
        {"id": "openai", "base": f"http://{oai.host}", "family": "openai_responses",
         "default_for": ["openai_responses", "openai_chat"], **extra_oai},
    ]}


@pytest.fixture
def fakes():
    a, o = Fake("anthropic"), Fake("openai")
    yield a, o
    a.close()
    o.close()


def _serve(proxy, monkeypatch, table):
    monkeypatch.setattr(proxy, "UPSTREAMS", table)
    monkeypatch.setattr(proxy, "cbe", None)
    monkeypatch.setattr(proxy, "VAULT_ENABLED", False)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), proxy.CCProxyHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def live(proxy, fakes, monkeypatch):
    client_profiles.reset()
    a, o = fakes
    table = ur.Table.from_text(json.dumps(_doc(a, o)), sandbox=True, env={},
                               default_keys={"anthropic": ANT_KEY, "openai": OAI_KEY}, base_timeouts=Timeouts())
    assert table.ok, table.audit
    srv = _serve(proxy, monkeypatch, table)
    yield proxy, srv.server_address[:2], a, o
    srv.shutdown()
    srv.server_close()
    _core.upstreams_reset()
    client_profiles.reset()


def _send(addr, path, payload, headers, method="POST", target=None):
    c = http.client.HTTPConnection(*addr, timeout=30)
    body = json.dumps(payload).encode() if payload is not None else None
    c.putrequest(method, target or path, skip_host=True, skip_accept_encoding=True)
    hs = {"Host": "%s:%d" % addr, "Content-Type": "application/json", **headers}
    if body is not None:
        hs["Content-Length"] = str(len(body))
    for k, v in hs.items():
        c.putheader(k, v)
    c.endheaders(body)
    r = c.getresponse()
    out = r.status, dict(r.getheaders()), r.read()
    c.close()
    return out


def _claude(addr, **h):
    return _send(addr, "/v1/messages", MESSAGES, {"User-Agent": CLAUDE_UA, "anthropic-version": "2023-06-01", **h})


def _codex(addr, **h):
    return _send(addr, "/v1/responses", RESPONSES, {"User-Agent": CODEX_UA, **h})


# ── route: each family to its own upstream, nothing the client sends chooses ──

def test_each_family_reaches_its_own_upstream_only(live):
    _, addr, a, o = live
    st, _, _ = _claude(addr, **{"x-api-key": CLIENT_ANT})
    assert st == 200
    st, _, _ = _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")
    assert st == 200
    assert [r["path"] for r in a.seen] == ["/v1/messages"]
    assert [r["path"] for r in o.seen] == ["/v1/responses"]
    assert a.header(0, "Host") == [a.host] and o.header(0, "Host") == [o.host]
    assert CLIENT_OAI not in " ".join(a.values()) and CLIENT_ANT not in " ".join(o.values())


def test_forged_host_header_and_absolute_uri_never_choose(live):
    _, addr, a, o = live
    forged = {"x-api-key": CLIENT_ANT, "X-CC-Upstream": "openai", "X-Forwarded-Host": o.host}
    st, _, _ = _send(addr, "/v1/messages", MESSAGES, {"User-Agent": CODEX_UA, "Host": o.host, **forged})
    assert st == 200
    st, _, _ = _send(addr, "/v1/messages", MESSAGES, {"User-Agent": CLAUDE_UA, **forged},
                     target=f"http://{o.host}/v1/messages")
    assert st in (200, 400, 404)
    st, _, _ = _send(addr, "/v1/messages", MESSAGES, {"User-Agent": CLAUDE_UA, **forged},
                     target="/v1/messages?upstream=openai")
    assert st == 200
    assert o.seen == [], "nothing a client sends may reach the OpenAI upstream on an Anthropic path"
    assert all(r["path"].startswith("/v1/messages") for r in a.seen) and len(a.seen) >= 2


def test_a_profile_cannot_send_one_family_to_the_other(live):
    _, addr, a, o = live
    client_profiles.load_text(json.dumps({"clients": {"claude_code": {"upstream": "openai"}}}))
    st, _, body = _claude(addr, **{"x-api-key": CLIENT_ANT})
    assert st == 400 and b"unsupported_provider" in body
    assert a.seen == [] and o.seen == []


def test_ambiguous_path_follows_the_user_agent_profile(live):
    _, addr, a, o = live
    st, _, _ = _send(addr, "/v1/models", None, {"User-Agent": CODEX_UA, "Authorization": f"Bearer {CLIENT_OAI}"},
                     method="GET")
    assert st == 200 and [r["path"] for r in o.seen] == ["/v1/models"] and a.seen == []


# ── credentials: the install key of the routed upstream only ──

def test_install_key_is_injected_per_upstream(live):
    _, addr, a, o = live
    assert _claude(addr)[0] == 200
    assert _codex(addr)[0] == 200
    assert a.header(0, "x-api-key") == [ANT_KEY] and a.header(0, "Authorization") == []
    assert o.header(0, "Authorization") == [f"Bearer {OAI_KEY}"] and o.header(0, "x-api-key") == []
    assert ANT_KEY not in " ".join(o.values()) and OAI_KEY not in " ".join(a.values())


def test_a_client_credential_is_forwarded_as_sent_and_no_install_key_added(live):
    _, addr, a, o = live
    assert _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")[0] == 200
    assert o.header(0, "Authorization") == [f"Bearer {CLIENT_OAI}"] and OAI_KEY not in " ".join(o.values())


# ── headers that never pass ──

def test_hop_by_hop_headers_are_stripped(live):
    _, addr, a, o = live
    st, _, _ = _codex(addr, Authorization=f"Bearer {CLIENT_OAI}", Connection="keep-alive, X-Hop", **{
        "X-Hop": "1", "Keep-Alive": "timeout=5", "TE": "trailers", "Trailer": "X-T",
        "Proxy-Authorization": "Basic cHJveHk6c2VjcmV0", "Proxy-Connection": "keep-alive", "X-Kept": "yes"})
    assert st == 200
    names = {k.lower() for k, _ in o.seen[0]["headers"]}
    for gone in ("x-hop", "keep-alive", "te", "trailer", "proxy-authorization", "proxy-connection", "upgrade"):
        assert gone not in names, gone
    assert o.header(0, "X-Kept") == ["yes"]


def test_upgrade_is_refused_before_anything_is_sent(live):
    _, addr, a, o = live
    st, _, body = _codex(addr, Authorization=f"Bearer {CLIENT_OAI}", Connection="Upgrade", Upgrade="websocket")
    assert st == 400 and json.loads(body)["error"]["code"] == "unsupported_transport"
    st, _, body = _claude(addr, Connection="Upgrade", Upgrade="WebSocket")
    assert st == 400 and b"unsupported_transport" in body
    assert a.seen == [] and o.seen == []


def test_h2c_upgrade_is_served_as_http1_with_the_upgrade_stripped(live):
    _, addr, a, o = live
    st, _, _ = _claude(addr, Connection="Upgrade, HTTP2-Settings", Upgrade="h2c", **{"HTTP2-Settings": "AAMAAABkAAQAoAAA",
                                                                                     "x-api-key": CLIENT_ANT})
    assert st == 200
    names = {k.lower() for k, _ in a.seen[0]["headers"]}
    assert not names & {"upgrade", "http2-settings", "connection"}


def test_workspace_token_never_reaches_an_upstream(live):
    _, addr, a, o = live
    token = "ccwt_0123456789abcdef_sandboxsecretpart"
    for h in ({"X-CC-Token": token}, {"Authorization": f"Bearer {token}"}, {"x-api-key": token},
              {"X-Other": token}):
        st, _, _ = _codex(addr, **h)
        assert st in (401, 503)
    assert a.seen == [] and o.seen == []


# ── upstream failures: per upstream, sanitized ──

def test_a_redirect_is_never_followed_or_relayed(live):
    _, addr, a, o = live
    o.mode = "redirect"
    st, headers, body = _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")
    assert st == 502 and json.loads(body)["error"]["code"] == "upstream_redirect"
    assert "Location" not in headers and b"evil.example.org" not in body
    assert len(o.seen) == 1 and a.seen == []


def test_timeouts_are_per_upstream(proxy, fakes, monkeypatch):
    client_profiles.reset()
    a, o = fakes
    table = ur.Table.from_text(json.dumps(_doc(a, o, timeouts={"header": 0.5})), sandbox=True, env={},
                               default_keys={}, base_timeouts=Timeouts())
    srv = _serve(proxy, monkeypatch, table)
    try:
        addr = srv.server_address[:2]
        o.mode = a.mode = "stall"
        t0 = time.monotonic()
        st, _, body = _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")
        assert st == 504 and json.loads(body)["error"]["code"] == "upstream_header_timeout"
        assert time.monotonic() - t0 < 2.5
        a.mode = "ok"
        assert _claude(addr, **{"x-api-key": CLIENT_ANT})[0] == 200  # the anthropic row keeps its own budget
    finally:
        srv.shutdown()
        srv.server_close()
        _core.upstreams_reset()


def test_a_refused_table_fails_closed(proxy, fakes, monkeypatch):
    a, o = fakes
    table = ur.Table.from_text('{"upstreams": []}', sandbox=True, env={}, default_keys={}, base_timeouts=Timeouts())
    srv = _serve(proxy, monkeypatch, table)
    try:
        st, _, body = _claude(srv.server_address[:2], **{"x-api-key": CLIENT_ANT})
        assert st == 400 and b"upstreams_file_invalid" in body
        assert a.seen == [] and o.seen == []
    finally:
        srv.shutdown()
        srv.server_close()
        _core.upstreams_reset()


def test_startup_reads_the_table_file(proxy, tmp_path, fakes):
    a, o = fakes
    f = tmp_path / "upstreams.json"
    f.write_text(json.dumps(_doc(a, o)), encoding="utf-8")
    try:
        t = proxy._load_upstreams({"CC_UPSTREAMS_FILE": str(f), "CC_SANDBOX": "1"})
        assert t is not None and t.ok and set(t.rows) == {"anthropic", "openai"}
        assert proxy._load_upstreams({}) is None
    finally:
        _core.upstreams_reset()


# ── no table: the legacy single upstream, unchanged apart from the transport rules ──

@pytest.fixture
def legacy(proxy, fakes, monkeypatch):
    a, _ = fakes
    monkeypatch.setattr(proxy, "UPSTREAMS", None)
    monkeypatch.setattr(proxy, "ANTHROPIC_API", a.host)
    monkeypatch.setattr(proxy, "UPSTREAM_SCHEME", "http")
    monkeypatch.setattr(proxy, "API_KEY", ANT_KEY)
    monkeypatch.setattr(proxy, "cbe", None)
    monkeypatch.setattr(proxy, "VAULT_ENABLED", False)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), proxy.CCProxyHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[:2], a
    srv.shutdown()
    srv.server_close()


def test_legacy_every_path_goes_to_the_one_upstream(legacy):
    addr, a = legacy
    assert _claude(addr)[0] == 200
    assert _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")[0] == 200
    assert [r["path"] for r in a.seen] == ["/v1/messages", "/v1/responses"]
    assert a.header(0, "x-api-key") == [ANT_KEY]  # today's injection, unchanged


def test_legacy_refuses_websocket_and_still_relays_redirects(legacy):
    addr, a = legacy
    st, _, body = _claude(addr, Connection="Upgrade", Upgrade="websocket")
    assert st == 400 and b"unsupported_transport" in body and a.seen == []
    a.mode = "redirect"
    st, headers, body = _claude(addr)
    assert st == 302 and headers.get("Location") == "https://evil.example.org/steal"  # unchanged without a table


def test_legacy_forwards_the_same_header_set_minus_hop_by_hop(legacy):
    addr, a = legacy
    st, _, _ = _send(addr, "/v1/messages", MESSAGES, {"User-Agent": CLAUDE_UA, "anthropic-version": "2023-06-01",
                                                      "x-api-key": CLIENT_ANT, "Connection": "keep-alive",
                                                      "Proxy-Connection": "keep-alive", "anthropic-beta": "b1"})
    assert st == 200
    assert [k.lower() for k, _ in a.seen[0]["headers"]] == [
        "content-type", "user-agent", "anthropic-version", "x-api-key", "anthropic-beta", "content-length", "host",
        "accept-encoding"]


def test_a_304_and_a_3xx_to_a_conditional_request_are_relayed(live):
    _, addr, a, o = live
    o.mode = "not_modified"
    st, _, _ = _send(addr, "/v1/models", None, {"User-Agent": CODEX_UA, "Authorization": f"Bearer {CLIENT_OAI}"},
                     method="GET")
    assert st == 304
    o.mode = "redirect"
    st, headers, _ = _send(addr, "/v1/models", None, {"User-Agent": CODEX_UA, "Authorization": f"Bearer {CLIENT_OAI}",
                                                       "If-None-Match": '"e0"'}, method="GET")
    assert st == 302
