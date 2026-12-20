"""Hardening review of plan 2026-11-08 S1-S4: path escapes, credential headers named in Connection, gateway hosts in a
table, extra provider credential headers, honest trace steps, readiness on a refused table, bounded key files, and a
refusal on a keep-alive socket with a large unread body. Uses the recording fakes of test_proxy_multi_upstream."""
import http.client
import json
import logging
import socket
import time

import pytest

from context_compiler import _core, client_profiles
from context_compiler import upstream_routes as ur
from context_compiler.upstream_deadline import Timeouts

from test_proxy_multi_upstream import (ANT_KEY, CLIENT_ANT, CLIENT_OAI, CODEX_UA, OAI_KEY, _claude, _codex,  # noqa: F401
                                       _doc, _send, _serve, fakes, proxy)


@pytest.fixture
def make(proxy, fakes, monkeypatch):
    servers = []

    def build(profiles=None, default_keys=None, env=None, **extra_oai):
        client_profiles.reset()
        if profiles:
            client_profiles.load_text(json.dumps({"clients": profiles}))
        a, o = fakes
        t = ur.Table.from_text(json.dumps(_doc(a, o, **extra_oai)), sandbox=True, env=env or {},
                               default_keys={"anthropic": ANT_KEY, "openai": OAI_KEY} if default_keys is None
                               else default_keys, base_timeouts=Timeouts())
        srv = _serve(proxy, monkeypatch, t)
        servers.append(srv)
        return srv.server_address[:2], a, o, t

    yield build
    for s in servers:
        s.shutdown()
        s.server_close()
    _core.upstreams_reset()
    client_profiles.reset()


# ── (1) path escapes ──

@pytest.mark.parametrize("path", ["/v1/responses/../../x", "/v1//messages", "/v1/responses/..%2f..",
                                  "/v1/responses/%2E%2E/admin", "/V1/messages", "/openai/v1/responses"])
def test_escaping_paths_are_refused_and_never_sent(make, path):
    addr, a, o, _ = make()
    st, _, body = _send(addr, path, {"model": "m", "input": "x"}, {"User-Agent": CODEX_UA,
                                                                   "Authorization": f"Bearer {CLIENT_OAI}"})
    assert st == 400 and b"unsupported_path" in body
    assert a.seen == [] and o.seen == []


def test_the_target_comes_from_the_core(make):
    _, _, _, t = make()
    t.rows["openai"].base_path = "/should-not-be-used"  # the Python copy is never the rule
    assert t.rows["openai"].target("/v1/responses") == "/v1/responses"


# ── (4) Connection never strips credential or content headers ──

def test_connection_cannot_name_away_credential_or_content_headers(proxy):
    items = [("Connection", "x-api-key, Authorization, api-key, x-goog-api-key, chatgpt-account-id, Content-Type, "
                            "Host, X-Hop"),
             ("x-api-key", "k1"), ("Authorization", "Bearer t"), ("api-key", "a"), ("x-goog-api-key", "g"),
             ("chatgpt-account-id", "c"), ("Content-Type", "application/json"), ("X-Hop", "1"), ("Host", "h")]
    out = {k.lower(): v for k, v in proxy._upstream_headers(items, 2, "up.example").items()}
    for kept in ("x-api-key", "authorization", "api-key", "x-goog-api-key", "chatgpt-account-id", "content-type"):
        assert kept in out, kept
    assert "x-hop" not in out and "connection" not in out
    assert out["host"] == "up.example" and out["content-length"] == "2"


def test_connection_x_api_key_live(make):
    addr, a, _, _ = make()
    assert _claude(addr, Connection="x-api-key", **{"x-api-key": CLIENT_ANT})[0] == 200
    assert a.header(0, "x-api-key") == [CLIENT_ANT]


# ── (5) gateway hosts and shared mode ──

class _Gateways:
    def __init__(self, hosts):
        self._hosts = hosts

    def gateway_hosts(self):
        return self._hosts


def test_a_row_on_a_registered_gateway_host_is_refused(make, proxy):
    from context_compiler import gateway_upstream as gu
    _, a, o, t = make()
    gw = _Gateways({gu.host_key(f"http://{o.host.upper()}")})
    assert proxy._gateway_row_refusal(t.rows["openai"], gw) == "gateway_host"
    assert proxy._gateway_row_refusal(t.rows["anthropic"], gw) is None


def test_same_host_is_normalised(proxy):
    assert proxy._same_host("API.anthropic.com:443", "api.anthropic.com")
    assert proxy._same_host("api.anthropic.com", "api.anthropic.com:443")
    assert not proxy._same_host("api.anthropic.com:8443", "api.anthropic.com")


def test_shared_mode_warns_about_a_multi_row_table(make, proxy, caplog):
    _, _, _, t = make()
    with caplog.at_level(logging.WARNING):
        proxy._warn_shared_table(t, "shared")
        proxy._warn_shared_table(t, "local")
    hits = [r for r in caplog.records if "per-workspace" in r.getMessage()]
    assert len(hits) == 1


# ── (6) more provider credential headers ──

def test_proxy_key_drops_azure_and_google_key_headers(make):
    addr, _, o, _ = make({"codex": {"auth": "proxy_key"}})
    assert _codex(addr, **{"api-key": "azure-secret", "x-goog-api-key": "goog-secret"})[0] == 200
    assert o.header(0, "api-key") == [] and o.header(0, "x-goog-api-key") == []
    assert o.header(0, "Authorization") == [f"Bearer {OAI_KEY}"]


def test_mismatch_sees_duplicate_and_mixed_case_credential_headers(make):
    addr, a, o, _ = make()
    c = http.client.HTTPConnection(*addr, timeout=30)
    body = json.dumps({"model": "claude-opus-5-5", "max_tokens": 8, "messages": [{"role": "user", "content": "x"}]})
    c.putrequest("POST", "/v1/messages")
    for k, v in (("Content-Type", "application/json"), ("User-Agent", "claude-cli/2.1"), ("X-API-KEY", CLIENT_ANT),
                 ("AUTHORIZATION", "Bearer sk-ant-api03-fine"), ("authorization", "Bearer sk-proj-duplicate-0007"),
                 ("Content-Length", str(len(body)))):
        c.putheader(k, v)
    c.endheaders(body.encode())
    r = c.getresponse()
    assert r.status == 400 and b"credential_provider_mismatch" in r.read()
    assert a.seen == [] and o.seen == []


# ── (7) the trace step names the real status and reason ──

class _Trace:
    def __init__(self):
        self.steps = []

    def step(self, *a, **k):
        self.steps.append((a, k))


@pytest.mark.parametrize("headers,status,reason", [
    ({"User-Agent": CODEX_UA, "Upgrade": "websocket", "Connection": "Upgrade"}, 400, "unsupported_transport"),
    ({"User-Agent": CODEX_UA, "Authorization": f"Bearer {CLIENT_OAI}"}, 503, "provider_key_missing"),
])
def test_trace_step_has_the_real_status_and_reason(make, proxy, headers, status, reason):
    import io
    make({"codex": {"auth": "proxy_key"}}, default_keys={})
    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    msg = http.client.HTTPMessage()
    for k, v in {**headers, "Content-Length": "2"}.items():
        msg[k] = v
    h.path, h.headers, h.wfile, h.rfile = "/v1/responses", msg, io.BytesIO(), io.BytesIO(b"{}")
    h.client_address, h.connection, h.request_version, h.command = ("127.0.0.1", 1), None, "HTTP/1.1", "POST"
    h.requestline, h.close_connection, h._cc_request_id = "POST /v1/responses HTTP/1.1", False, None
    tr = _Trace()
    h._do_post(tr)
    assert h.wfile.getvalue().split(b"\r\n", 1)[0].endswith(str(status).encode() + b" " + (
        b"Bad Request" if status == 400 else b"Service Unavailable"))
    (args, kw), = [s for s in tr.steps if s[0][0] == "provider_policy"]
    assert kw["detail"] == {"reason": reason, "status": status}
    assert str(status) in args[2] and "not a supported provider" not in args[2]


# ── (10) readiness, key file bound, no key value anywhere ──

def test_a_refused_table_takes_the_proxy_out_of_readiness(proxy, monkeypatch):
    t = ur.Table.from_text('{"upstreams": []}', sandbox=True, env={}, default_keys={}, base_timeouts=Timeouts())
    monkeypatch.setattr(proxy, "UPSTREAMS", t)
    monkeypatch.setattr(proxy, "READY", None)
    out = {}
    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    h._send_json = lambda status, body: out.update(status=status, body=body)
    h._handle_ready()
    assert out["status"] == 503 and "upstreams_file_invalid" in out["body"]["checks"]
    assert t.status()["issues"] == ["no_upstreams"]
    _core.upstreams_reset()


def test_a_large_key_file_is_not_read(tmp_path):
    f = tmp_path / "k.txt"
    f.write_bytes(b"k" * 100_000)
    doc = {"upstreams": [{"id": "anthropic", "base": "https://api.anthropic.com", "family": "anthropic",
                          "default_for": ["anthropic"], "key": {"file": str(f)}}]}
    t = ur.Table.from_text(json.dumps(doc), sandbox=False, env={}, default_keys={}, base_timeouts=Timeouts())
    assert t.rows["anthropic"].key == ""
    _core.upstreams_reset()


def test_status_and_log_never_show_a_ref_file_key(make, tmp_path, caplog):
    secret = "sk-openai-ref-file-value-0009"
    f = tmp_path / "ref.txt"
    f.write_text(secret, encoding="utf-8")
    with caplog.at_level(logging.DEBUG):
        addr, _, o, _ = make({"codex": {"auth": "ref:team"}}, refs={"team": {"file": str(f)}})
        assert _codex(addr)[0] == 200
        c = http.client.HTTPConnection(*addr, timeout=30)
        c.request("GET", "/__cc_status")
        status = c.getresponse().read().decode()
    assert o.header(0, "Authorization") == [f"Bearer {secret}"]
    assert secret not in status and secret not in caplog.text


# ── a refusal before a large unread body on a keep-alive socket ──

def test_refusal_with_a_large_unread_body_closes_the_keep_alive_socket(make):
    addr, a, o, _ = make({"codex": {"auth": "proxy_key"}}, default_keys={})
    body = b"x" * (4 << 20)
    s = socket.create_connection(addr, timeout=30)
    try:
        s.sendall(b"POST /v1/responses HTTP/1.1\r\nHost: 127.0.0.1\r\nUser-Agent: " + CODEX_UA.encode()
                  + b"\r\nContent-Type: application/json\r\nConnection: keep-alive\r\nContent-Length: "
                  + str(len(body)).encode() + b"\r\n\r\n")
        try:
            s.sendall(body[:65536])
        except OSError:
            pass
        buf, t0 = b"", time.time()
        while b"\r\n\r\n" not in buf and time.time() - t0 < 20:
            d = s.recv(65536)
            if not d:
                break
            buf += d
        assert buf.split(b" ", 2)[1] == b"503" and b"provider_key_missing" in buf + s.recv(65536)
        try:  # the next request on the same socket is never read as a request (the connection is closed)
            s.sendall(b"GET /__cc_status HTTP/1.1\r\nHost: p\r\n\r\n")
            rest = b""
            while True:
                d = s.recv(65536)
                if not d:
                    break
                rest += d
        except OSError:
            rest = b""
        assert b" 200 " not in rest and b" 400 " not in rest
    finally:
        s.close()
    assert a.seen == [] and o.seen == []


# ── re-review (2026-11-08) ──

def test_a_trailing_dot_row_host_is_refused_at_load():
    t = ur.Table.from_text(json.dumps({"upstreams": [{"id": "a", "base": "https://api.anthropic.com.",
                                                      "family": "anthropic"}]}), sandbox=False, env={},
                           default_keys={}, base_timeouts=Timeouts())
    assert not t.ok and t.status()["issues"] == ["bad_base"]
    _core.upstreams_reset()


def test_an_ipv6_literal_row_on_a_gateway_host_is_refused(proxy):
    from context_compiler import gateway_upstream as gu
    t = ur.Table.from_text(json.dumps({"upstreams": [{"id": "a", "base": "https://[2606:4700::6810:84e5]",
                                                      "family": "anthropic", "default_for": ["anthropic"]}]}),
                           sandbox=False, env={}, default_keys={}, base_timeouts=Timeouts())
    up = t.rows["a"]
    gw = _Gateways({gu.host_key("https://[2606:4700::6810:84E5]:443")})
    assert proxy._gateway_row_refusal(up, gw) == "gateway_host"
    assert proxy._gateway_row_refusal(up, _Gateways(set())) is None
    _core.upstreams_reset()


class _LiveGateways:
    def __init__(self):
        self.hosts, self.fail = set(), 0

    def gateway_hosts(self):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("registry down")
        return set(self.hosts)


def test_a_gateway_registered_after_start_stops_the_row_and_a_blip_is_not_permanent(make, proxy, monkeypatch):
    from context_compiler import gateway_upstream as gu
    addr, a, o, _ = make()
    gws = _LiveGateways()
    monkeypatch.setattr(proxy, "GATEWAYS", gws)
    assert _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")[0] == 200
    gws.hosts.add(gu.host_key(f"http://{o.host}"))  # registered after start, on the openai row's host
    st, _, body = _codex(addr, Authorization=f"Bearer {CLIENT_OAI}")
    assert st == 400 and b"gateway_host" in body and len(o.seen) == 1
    gws.hosts.clear()
    gws.fail = 1  # a transient registry blip: that request is refused, the next one is not
    st, _, body = _claude(addr, **{"x-api-key": CLIENT_ANT})
    assert st == 503 and b"gateway_registry_unavailable" in body
    assert _claude(addr, **{"x-api-key": CLIENT_ANT})[0] == 200
    out = {}
    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    h._send_json = lambda status, b: out.update(status=status, body=b)
    monkeypatch.setattr(proxy, "READY", None)
    h._handle_ready()
    assert out["status"] == 200  # only a refused TABLE takes readiness down
    rr = proxy._upstreams_status()["upstream_rows_refused"]
    assert rr["count"] >= 0 and isinstance(rr["reasons"], dict)


def test_if_headers_exempt_only_get_and_head_from_the_redirect_rule(make):
    addr, a, o, _ = make()
    a.mode = "redirect"
    st, headers, body = _claude(addr, **{"x-api-key": CLIENT_ANT, "If-None-Match": '"e0"'})
    assert st == 502 and b"upstream_redirect" in body and "Location" not in headers


def test_connection_cannot_name_away_openai_org_headers(proxy):
    items = [("Connection", "openai-organization, openai-project"), ("openai-organization", "org"),
             ("openai-project", "p")]
    out = {k.lower() for k in proxy._upstream_headers(items, 0, "h")}
    assert {"openai-organization", "openai-project"} <= out


def test_an_empty_upgrade_header_is_ignored(make):
    addr, a, _, _ = make()
    assert _claude(addr, Upgrade="", **{"x-api-key": CLIENT_ANT})[0] == 200
