"""F-07 (a DNS name that resolves to a refused address is refused at save time) and F-08 (DNS rebinding: the address is
validated and pinned when the connection is made, Host and TLS name stay the URL's)."""
import http.server
import socket
import threading

import pytest

from context_compiler import connector_store, idp_store, outbound_url
from context_compiler.outbound_url import OutboundUrlError, pinned_opener, resolve_validated


def _answers(monkeypatch, mapping):
    """getaddrinfo answers from `mapping` (name -> list of calls' answers; the last one repeats)."""
    calls = {k: 0 for k in mapping}
    real = socket.getaddrinfo

    def fake(host, port, *a, **k):
        if host in mapping:
            seq = mapping[host]
            ip = seq[min(calls[host], len(seq) - 1)]
            calls[host] += 1
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))]
        return real(host, port, *a, **k)
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    return calls


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    monkeypatch.delenv(connector_store.ALLOWED_HOSTS_ENV, raising=False)


def test_f07_connector_host_resolving_to_metadata_is_refused_at_save(monkeypatch):
    _answers(monkeypatch, {"evil.example.com": ["169.254.169.254"], "ok.example.com": ["93.184.216.34"]})
    with pytest.raises(connector_store.ConnectorError):
        connector_store._host("https://evil.example.com")
    assert connector_store._host("https://ok.example.com/") == "https://ok.example.com"


def test_f07_private_name_refused_only_in_shared_mode(monkeypatch):
    _answers(monkeypatch, {"intra.example.com": ["10.0.0.5"]})
    assert connector_store._host("https://intra.example.com")  # local mode keeps the allowance
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    with pytest.raises(connector_store.ConnectorError):
        connector_store._host("https://intra.example.com")


def test_f07_idp_issuer_name_resolving_to_refused_address(monkeypatch):
    _answers(monkeypatch, {"idp.evil.com": ["169.254.169.254"], "idp.ok.com": ["93.184.216.34"], "lo.ok.com": ["127.0.0.1"]})
    assert not idp_store.issuer_allowed("https://idp.evil.com")
    assert idp_store.issuer_allowed("https://idp.ok.com")
    assert idp_store.issuer_allowed("https://lo.ok.com")  # loopback stays allowed in local mode
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    assert not idp_store.issuer_allowed("https://lo.ok.com")


def test_f08_rebinding_is_refused_at_connect_time(monkeypatch):
    # first answer (the save-time / pre-check) is public, the second (the connect) is the metadata address
    calls = _answers(monkeypatch, {"rebind.example.com": ["93.184.216.34", "169.254.169.254"]})
    assert outbound_url.outbound_allowed("http://rebind.example.com/hook")
    with pytest.raises(OutboundUrlError):
        pinned_opener().open("http://rebind.example.com/hook", timeout=2)
    assert calls["rebind.example.com"] == 2


def test_f08_connects_to_the_validated_address_with_the_original_host_header(monkeypatch):
    seen = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen["host"] = self.headers["Host"]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        _answers(monkeypatch, {"pinned.example.com": ["127.0.0.1"]})  # local mode: loopback allowed
        with pinned_opener().open(f"http://pinned.example.com:{port}/", timeout=3) as r:
            assert r.read() == b"ok"
        assert seen["host"] == f"pinned.example.com:{port}"
    finally:
        srv.shutdown()


def test_f08_every_resolved_answer_must_pass(monkeypatch):
    real = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", lambda h, p, *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", p)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", p))] if h == "mixed.example.com"
        else real(h, p, *a, **k))
    with pytest.raises(OutboundUrlError):
        resolve_validated("mixed.example.com", 443)


def test_f08_senders_use_the_pinned_opener():
    import inspect
    from context_compiler import alerts, breakpoints, connector_sync, oidc_api, rule_actions
    for mod in (alerts, breakpoints, oidc_api):
        assert "pinned_opener" in inspect.getsource(mod), mod.__name__
        assert "urlopen(" not in inspect.getsource(mod), mod.__name__
    assert rule_actions._OPENER is not None and connector_sync._OPENER is not None


def test_f08_sso_opener_keeps_loopback_in_shared_mode_but_not_link_local(monkeypatch):
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    assert resolve_validated("127.0.0.1", 80, loopback_ok=True) == "127.0.0.1"
    with pytest.raises(OutboundUrlError):
        resolve_validated("127.0.0.1", 80)
    with pytest.raises(OutboundUrlError):
        resolve_validated("169.254.169.254", 80, loopback_ok=True)
