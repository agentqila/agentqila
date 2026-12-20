"""CC_OUTBOUND_PROXY: outbound calls through an explicit corporate proxy, and HTTPS pinning (TLS name check, rebinding).

A local fake proxy (HTTP CONNECT and plain forwarding) and a local TLS server with a self-signed certificate stand in
for the internet. The destination name is a made-up one that the tests resolve to 127.0.0.1 (local mode allows it)."""
import http.server
import shutil
import socket
import socketserver
import ssl
import subprocess
import threading
import urllib.error

import pytest

from context_compiler import outbound_url
from context_compiler.outbound_url import OutboundUrlError, pinned_opener

HOST = "app.example.test"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("CC_INSTALL_MODE", "CC_OUTBOUND_PROXY", "NO_PROXY", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(k, raising=False)


def _answers(monkeypatch, mapping):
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


class FakeProxy:
    """Accepts `CONNECT ip:port` (tunnels to `upstream`, whatever the target says) and absolute-URI plain requests
    (answers itself). Records what the client asked for."""

    def __init__(self, upstream=None):
        self.upstream, self.connects, self.requests = upstream, [], []
        outer = self

        class H(socketserver.BaseRequestHandler):
            def handle(self):
                buf = b""
                while b"\r\n\r\n" not in buf:
                    c = self.request.recv(1)
                    if not c:
                        return
                    buf += c
                head = buf.decode("latin-1").split("\r\n")
                method, target = head[0].split()[:2]
                headers = {ln.split(":", 1)[0].lower(): ln.split(":", 1)[1].strip() for ln in head[1:] if ":" in ln}
                if method == "CONNECT":
                    outer.connects.append(target)
                    up = socket.create_connection(outer.upstream)
                    self.request.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    done = threading.Event()

                    def pump(a, b):
                        try:
                            while (d := a.recv(4096)):
                                b.sendall(d)
                        except OSError:
                            pass
                        done.set()
                    threading.Thread(target=pump, args=(up, self.request), daemon=True).start()
                    pump(self.request, up)
                    up.close()
                else:
                    outer.requests.append((method, target, headers.get("host"), headers.get("proxy-authorization")))
                    self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nproxy")

        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"


@pytest.fixture
def tls_server(tmp_path):
    """A TLS server whose self-signed certificate is valid for HOST only; yields (port, cafile)."""
    if not shutil.which("openssl"):
        pytest.skip("openssl is not available")
    key, crt = tmp_path / "k.pem", tmp_path / "c.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(crt),
                    "-days", "2", "-subj", f"/CN={HOST}", "-addext", f"subjectAltName=DNS:{HOST}"],
                   check=True, capture_output=True)

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "6")
            self.end_headers()
            self.wfile.write(b"secure")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(crt), str(key))
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], str(crt)
    srv.shutdown()


@pytest.fixture
def trust(tls_server, monkeypatch):
    ca = tls_server[1]
    monkeypatch.setattr(ssl, "_create_default_https_context", lambda: ssl.create_default_context(cafile=ca))
    return tls_server[0]


# --- HTTPS pinning without a proxy (the test the F-08 work lacked) -------------------------------------------------------

def test_https_right_name_is_accepted_via_the_self_signed_ca(monkeypatch, trust):
    _answers(monkeypatch, {HOST: ["127.0.0.1"]})
    with pinned_opener().open(f"https://{HOST}:{trust}/", timeout=5) as r:
        assert r.read() == b"secure"


def test_https_wrong_name_is_refused(monkeypatch, trust):
    _answers(monkeypatch, {"other.example.test": ["127.0.0.1"]})  # same server, a name the certificate is not for
    with pytest.raises((urllib.error.URLError, ssl.SSLError)):
        pinned_opener().open(f"https://other.example.test:{trust}/", timeout=5)


def test_https_rebinding_is_refused(monkeypatch, trust):
    # the save-time check sees a reachable address, the connect-time answer is the metadata address
    calls = _answers(monkeypatch, {HOST: ["127.0.0.1", "169.254.169.254"]})
    assert outbound_url.outbound_allowed(f"https://{HOST}:{trust}/")
    with pytest.raises(OutboundUrlError):
        pinned_opener().open(f"https://{HOST}:{trust}/", timeout=5)
    assert calls[HOST] == 2


# --- through the proxy ---------------------------------------------------------------------------------------------------

def test_https_goes_through_connect_to_the_validated_ip_with_the_name_checked(monkeypatch, trust):
    proxy = FakeProxy(("127.0.0.1", trust))
    try:
        _answers(monkeypatch, {HOST: ["127.0.0.1"]})
        monkeypatch.setenv("CC_OUTBOUND_PROXY", proxy.url)
        with pinned_opener().open(f"https://{HOST}:{trust}/", timeout=5) as r:
            assert r.read() == b"secure"
        assert proxy.connects == [f"127.0.0.1:{trust}"]  # the validated IP, never the name
        # the certificate is still checked against the URL's host name inside the tunnel
        _answers(monkeypatch, {"other.example.test": ["127.0.0.1"]})
        with pytest.raises((urllib.error.URLError, ssl.SSLError)):
            pinned_opener().open(f"https://other.example.test:{trust}/", timeout=5)
    finally:
        proxy.close()


def test_https_rebinding_is_refused_before_the_proxy_sees_anything(monkeypatch, trust):
    proxy = FakeProxy(("127.0.0.1", trust))
    try:
        _answers(monkeypatch, {HOST: ["169.254.169.254"]})
        monkeypatch.setenv("CC_OUTBOUND_PROXY", proxy.url)
        with pytest.raises(OutboundUrlError):
            pinned_opener().open(f"https://{HOST}:{trust}/", timeout=5)
        assert proxy.connects == []
    finally:
        proxy.close()


def test_plain_http_uses_the_validated_ip_as_target_and_the_name_in_host(monkeypatch):
    proxy = FakeProxy()
    try:
        _answers(monkeypatch, {HOST: ["127.0.0.1"]})
        monkeypatch.setenv("CC_OUTBOUND_PROXY", "http://user:pw@" + proxy.url[len("http://"):])
        with pinned_opener().open(f"http://{HOST}:8080/hook?x=1", timeout=5) as r:
            assert r.read() == b"proxy"
        method, target, host, auth = proxy.requests[0]
        assert (method, target, host) == ("GET", "http://127.0.0.1:8080/hook?x=1", f"{HOST}:8080")
        assert auth and auth.startswith("Basic ")
    finally:
        proxy.close()


def test_no_proxy_hosts_go_direct_and_environment_proxies_are_ignored(monkeypatch, trust):
    proxy = FakeProxy(("127.0.0.1", trust))
    try:
        _answers(monkeypatch, {HOST: ["127.0.0.1"]})
        monkeypatch.setenv("HTTPS_PROXY", proxy.url)  # never used
        with pinned_opener().open(f"https://{HOST}:{trust}/", timeout=5) as r:
            assert r.read() == b"secure"
        monkeypatch.setenv("CC_OUTBOUND_PROXY", proxy.url)
        monkeypatch.setenv("NO_PROXY", "localhost, .example.test")
        with pinned_opener().open(f"https://{HOST}:{trust}/", timeout=5) as r:
            assert r.read() == b"secure"
        assert proxy.connects == []
    finally:
        proxy.close()


def test_no_proxy_does_not_widen_what_may_be_reached(monkeypatch):
    monkeypatch.setenv("CC_OUTBOUND_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "*")
    _answers(monkeypatch, {HOST: ["169.254.169.254"]})
    with pytest.raises(OutboundUrlError):
        pinned_opener().open(f"http://{HOST}/", timeout=2)


def test_refused_tunnel_is_a_failure(monkeypatch, trust):
    class Deny(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.recv(4096)
            self.request.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Deny)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        _answers(monkeypatch, {HOST: ["127.0.0.1"]})
        monkeypatch.setenv("CC_OUTBOUND_PROXY", f"http://127.0.0.1:{srv.server_address[1]}")
        with pytest.raises((urllib.error.URLError, OSError)):
            pinned_opener().open(f"https://{HOST}:{trust}/", timeout=5)
    finally:
        srv.shutdown()


# --- the proxy address itself --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("value", [
    "http://169.254.169.254:3128", "http://metadata.google.internal", "http://0.0.0.0:3128", "ftp://proxy:21",
    "proxy.corp:3128", "http://", "http://proxy.corp:3128/path", "file:///etc/passwd", "http://224.0.0.1:80",
    "http://2852039166:3128"])  # the last: 169.254.169.254 as a decimal integer
def test_bad_proxy_addresses_are_refused_at_start(monkeypatch, value):
    monkeypatch.setenv("CC_OUTBOUND_PROXY", value)
    with pytest.raises(OutboundUrlError):
        outbound_url.validate_outbound_proxy()


def test_proxy_name_resolving_to_link_local_is_refused(monkeypatch):
    _answers(monkeypatch, {"proxy.corp": ["169.254.169.254"]})
    monkeypatch.setenv("CC_OUTBOUND_PROXY", "http://proxy.corp:3128")
    with pytest.raises(OutboundUrlError):
        outbound_url.validate_outbound_proxy()


def test_good_proxy_addresses_and_default_off(monkeypatch):
    assert outbound_url.validate_outbound_proxy() is None
    monkeypatch.setenv("CC_OUTBOUND_PROXY", "https://proxy.corp:3129")
    _answers(monkeypatch, {"proxy.corp": ["10.1.2.3"]})
    p = outbound_url.validate_outbound_proxy()
    assert (p.scheme, p.host, p.port, p.auth) == ("https", "proxy.corp", 3129, None)
    monkeypatch.setenv("CC_OUTBOUND_PROXY", "http://10.1.2.3")
    assert outbound_url.validate_outbound_proxy().port == 80


def test_a_bad_proxy_refuses_the_dashboard_start(monkeypatch, tmp_path):
    from context_compiler.dashboard.security import InsecureStartup
    from context_compiler.dashboard.server import create_app
    monkeypatch.setenv("CC_DASHBOARD_USERS_PATH", str(tmp_path / "u.json"))
    monkeypatch.setenv("CC_DASHBOARD_SECRET_PATH", str(tmp_path / "s.key"))
    monkeypatch.setenv("CC_OUTBOUND_PROXY", "http://169.254.169.254:3128")
    with pytest.raises(InsecureStartup):
        create_app("")
