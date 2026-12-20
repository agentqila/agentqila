"""eval_net review round 3: IPv6-embedded IPv4, exactly one resolver call, and a real HTTPS fake server with a
self-signed certificate (hostname verification, SNI, pinned address, no leaked socket)."""
from __future__ import annotations

import json
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from context_compiler import eval_net
from test_eval_judge import Fake


@pytest.mark.parametrize("host", ["[::a9fe:a9fe]", "[64:ff9b::a9fe:a9fe]", "[::ffff:169.254.169.254]", "[64:ff9b::6464:c8]"])
def test_ipv4_compatible_and_nat64_forms_of_metadata_addresses_are_refused(host):
    with pytest.raises(eval_net.NetRefused):
        eval_net.check_url(f"http://{host}/")


def test_ipv6_loopback_is_still_a_loopback_not_an_embedded_v4(monkeypatch):
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    eval_net.check_url("http://[::1]:8760/")


def test_exactly_one_resolver_call_for_the_name_per_fetch(monkeypatch):
    import socket as _s
    calls = []
    monkeypatch.setattr(_s, "getaddrinfo", lambda host, port, *a, **k: calls.append(host) or [(_s.AF_INET, _s.SOCK_STREAM, 6, "", ("127.0.0.1", port))])
    f = Fake()
    try:
        eval_net.fetch(urllib.request.Request(f"http://once.example:{f.srv.server_port}/", data=b"{}", method="POST"), 5, local_ok=True)
        assert calls.count("once.example") == 1, calls
    finally:
        f.close()


def _self_signed(tmp_path, names):
    import datetime
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False)
            .sign(key, hashes.SHA256()))
    cert_p, key_p = tmp_path / "c.pem", tmp_path / "k.pem"
    cert_p.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_p.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                        serialization.NoEncryption()))
    return cert_p, key_p


class _TlsServer:
    def __init__(self, cert, key):
        import ssl
        self.seen = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length", 0)))
                outer.seen.append(self.headers.get("host"))
                body = b'{"ok": true}'
                self.send_response(200)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cert), str(key))
        self.srv.socket = ctx.wrap_socket(self.srv.socket, server_side=True)
        self.port = self.srv.server_port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _trust(monkeypatch, cert, record):
    import ssl
    real = ssl.create_default_context

    def make(*a, **k):
        ctx = real(*a, cafile=str(cert), **k)
        record["verify_mode"], record["check_hostname"] = ctx.verify_mode, ctx.check_hostname
        orig = ctx.wrap_socket

        def wrap(sock, *wa, **wk):
            record["server_hostname"] = wk.get("server_hostname")
            return orig(sock, *wa, **wk)
        ctx.wrap_socket = wrap
        return ctx
    monkeypatch.setattr(ssl, "create_default_context", make)


def _resolve_to_loopback(monkeypatch):
    import socket as _s
    monkeypatch.setattr(_s, "getaddrinfo", lambda host, port, *a, **k: [(_s.AF_INET, _s.SOCK_STREAM, 6, "", ("127.0.0.1", port))])


def test_https_connects_to_the_pinned_address_and_verifies_the_original_hostname(tmp_path, monkeypatch):
    import ssl
    cert, key = _self_signed(tmp_path, ["judge.test.example"])
    srv = _TlsServer(cert, key)
    rec = {}
    _trust(monkeypatch, cert, rec)
    _resolve_to_loopback(monkeypatch)
    try:
        body = eval_net.fetch(urllib.request.Request(f"https://judge.test.example:{srv.port}/v1", data=b"{}", method="POST"), 10, local_ok=True)
        assert json.loads(body) == {"ok": True}
        assert rec["server_hostname"] == "judge.test.example", "SNI and certificate checks use the original hostname"
        assert rec["verify_mode"] == ssl.CERT_REQUIRED and rec["check_hostname"] is True
        assert srv.seen == [f"judge.test.example:{srv.port}"]
    finally:
        srv.close()


def test_https_refuses_a_certificate_for_another_name_and_leaks_no_socket(tmp_path, monkeypatch):
    import socket as _s
    import ssl
    cert, key = _self_signed(tmp_path, ["other.example"])
    srv = _TlsServer(cert, key)
    _trust(monkeypatch, cert, {})
    _resolve_to_loopback(monkeypatch)
    opened = []
    real = _s.create_connection
    monkeypatch.setattr(_s, "create_connection", lambda *a, **k: opened.append(real(*a, **k)) or opened[-1])
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            eval_net.fetch(urllib.request.Request(f"https://judge.test.example:{srv.port}/v1", data=b"{}", method="POST"), 10, local_ok=True)
        assert opened and all(s.fileno() == -1 for s in opened), "the raw socket is closed when the handshake fails"
    finally:
        srv.close()
