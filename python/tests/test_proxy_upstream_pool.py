"""Upstream connection reuse (docs/proxy-connections.md): a bounded pool of idle connections per (scheme, host,
port), with strict rules for what may go back into it and when a failed reuse may be retried.

Live in-process proxy on an ephemeral port; the provider is the load test's stub (benchmarks/proxy_load, HTTP/1.1
with keep-alive, counts the connections it accepted) or a scripted raw-socket provider for the failure cases."""
import json
import socket
import ssl
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

import proxy_session as ps
from context_compiler.trace import TraceWriter
from proxy_raw import BODY, Client

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "benchmarks" / "proxy_load"))
import stub_upstream  # noqa: E402

STREAM = {**BODY, "stream": True}


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_upstream_pool_test")


@pytest.fixture
def live(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "KEEPALIVE", True)
    monkeypatch.setattr(proxy, "KEEPALIVE_IDLE_S", 5.0)
    pool = proxy._UpstreamPool(True, 32, 128, 30.0)
    monkeypatch.setattr(proxy, "_UPSTREAM_POOL", pool)
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    s.pool = pool
    yield s
    s.close()
    pool.close_all()


@pytest.fixture
def stub(live, proxy, monkeypatch):
    made = []

    def make(point=True, **cfg):
        srv, stats = stub_upstream.build(latency_ms=cfg.pop("latency_ms", 1.0), **cfg)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        srv.stats = stats
        srv.host = "127.0.0.1:%d" % srv.server_address[1]
        made.append(srv)
        if point:
            monkeypatch.setattr(proxy, "ANTHROPIC_API", srv.host)
        return srv

    yield make
    for srv in made:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def client(live):
    made = []

    def make(**k):
        c = Client(live.addr, **k)
        made.append(c)
        return c

    yield make
    for c in made:
        c.close()


def _settled(pool, n, timeout=3.0):
    """The pool holds `n` idle connections (a connection goes back after the client's answer was written)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pool.status()["idle"] == n:
            return True
        time.sleep(0.01)
    return pool.status()["idle"] == n


# ── reuse ──

def test_requests_share_one_upstream_connection(live, stub, client):
    up = stub()
    c = client()
    for _ in range(5):
        r = c.ask(c.messages())
        assert r.status == 200 and json.loads(r.body)["id"] == "msg_stub"
    snap = up.stats.snapshot()
    assert snap["requests"] == 5 and snap["connections"] == 1
    assert _settled(live.pool, 1)
    st = live.pool.status()
    assert st["opened"] == 1 and st["reused"] == 4 and st["idle"] == 1


def test_a_finished_stream_goes_back_and_an_abandoned_one_never_does(live, stub, client):
    up = stub(stream_ms=600.0)
    c = client()
    for _ in range(2):
        r = c.ask(c.messages(STREAM, **{"x-stub-chunks": "2"}))
        assert r.status == 200 and b"message_stop" in r.body
        c = client()  # a streamed answer closes the client's connection; the upstream one is reused
        assert _settled(live.pool, 1)
    assert up.stats.snapshot()["connections"] == 1
    gone = client()
    gone.send(gone.messages(STREAM, **{"x-stub-chunks": "40"}))
    assert gone.f.readline().startswith(b"HTTP/1.1 200")
    gone.close()  # the client leaves mid-stream
    deadline = time.monotonic() + 5
    while live.pool.status()["discarded"] < 1 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert live.pool.status()["idle"] == 0  # the half-read connection was closed, not pooled
    r = c.ask(c.messages())
    assert r.status == 200 and up.stats.snapshot()["connections"] == 2  # a fresh one for the next request


def test_concurrent_requests_never_share_a_connection_in_flight(live, stub, client):
    up = stub(latency_ms=150.0)
    out = []

    def one():
        c = Client(live.addr)
        try:
            out.append(c.ask(c.messages()).status)
        finally:
            c.close()

    ts = [threading.Thread(target=one) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out == [200] * 6 and up.stats.snapshot()["connections"] == 6
    assert _settled(live.pool, 6)
    c = client()
    for _ in range(4):
        assert c.ask(c.messages()).status == 200
    assert up.stats.snapshot()["connections"] == 6  # the later requests reused idle ones


def test_the_switch_restores_a_connection_per_request(live, proxy, monkeypatch, stub, client):
    monkeypatch.setattr(proxy, "_UPSTREAM_POOL", proxy._UpstreamPool(False, 32, 128, 30.0))
    up = stub()
    c = client()
    for _ in range(3):
        assert c.ask(c.messages()).status == 200
    time.sleep(0.1)
    assert up.stats.snapshot()["connections"] == 3 and proxy._UPSTREAM_POOL.status()["idle"] == 0


def test_no_reuse_across_hosts_or_ports_and_no_key_in_the_pool(live, proxy, monkeypatch, stub, client):
    a, b = stub(), stub(point=False)
    c = client()
    assert c.ask(c.messages(**{"x-api-key": "sk-ant-secret-one"})).status == 200
    monkeypatch.setattr(proxy, "ANTHROPIC_API", b.host)
    assert c.ask(c.messages(**{"x-api-key": "sk-ant-secret-two"})).status == 200
    assert (a.stats.snapshot()["requests"], b.stats.snapshot()["requests"]) == (1, 1)
    assert b.stats.snapshot()["connections"] == 1  # its own connection, not the one idle for the other port
    assert _settled(live.pool, 2)
    keys = sorted(live.pool._idle)
    assert keys == sorted([("http", "127.0.0.1", a.server_address[1], ""), ("http", "127.0.0.1", b.server_address[1], "")])
    assert "secret" not in repr(live.pool._idle) and "secret" not in repr(live.pool.status())
    monkeypatch.setattr(proxy, "ANTHROPIC_API", a.host)  # two callers' keys share the idle connection to one host
    assert c.ask(c.messages(**{"x-api-key": "sk-ant-secret-two"})).status == 200
    assert a.stats.snapshot()["connections"] == 1


def test_an_idle_connection_past_its_age_is_replaced(live, proxy, monkeypatch, stub, client):
    pool = proxy._UpstreamPool(True, 32, 128, 0.3)
    monkeypatch.setattr(proxy, "_UPSTREAM_POOL", pool)
    up = stub()
    c = client()
    assert c.ask(c.messages()).status == 200
    time.sleep(0.5)
    assert c.ask(c.messages()).status == 200
    assert up.stats.snapshot()["connections"] == 2 and _settled(pool, 1)
    pool.close_all()


# ── a scripted provider for the failure cases ──

def _ok(body=b'{"id": "msg_raw", "type": "message", "content": []}', extra=b""):
    return b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n%sContent-Length: %d\r\n\r\n%s" % (extra, len(body), body)


class Scripted:
    """An HTTP/1.1 keep-alive provider over raw sockets. `script(conn, n, method)` (connection number, request number
    on that connection, both from 0) returns the bytes to answer with; None closes without answering; a tuple
    (bytes, "close") answers then closes; (bytes, "reset") answers and resets the connection a moment later."""

    def __init__(self, script):
        self.script, self.accepts, self.seen = script, 0, []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(32)
        self.host = "127.0.0.1:%d" % self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            idx, self.accepts = self.accepts, self.accepts + 1
            threading.Thread(target=self._serve, args=(conn, idx), daemon=True).start()

    def _serve(self, conn, idx):
        f = conn.makefile("rb")
        n = 0
        try:
            while True:
                line = f.readline()
                if not line:
                    return
                method, length = line.split()[0].decode(), 0
                while True:
                    h = f.readline()
                    if h in (b"\r\n", b"\n", b""):
                        break
                    if h.lower().startswith(b"content-length:"):
                        length = int(h.split(b":")[1])
                body = f.read(length) if length else b""
                self.seen.append((idx, n, method, body))
                out = self.script(idx, n, method)
                n += 1
                if out is None:
                    return
                how = None
                if isinstance(out, tuple):
                    out, how = out
                conn.sendall(out)
                if how == "reset":  # a moment later: after the proxy has read the reply and put the connection away
                    time.sleep(0.25)
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if sys.platform == "win32" else "ii", 1, 0))
                if how:
                    return
        except OSError:
            pass
        finally:
            try:
                f.close()
            finally:
                conn.close()

    def close(self):
        self.sock.close()


@pytest.fixture
def scripted(live, proxy, monkeypatch):
    made = []

    def make(script):
        up = Scripted(script)
        made.append(up)
        monkeypatch.setattr(proxy, "ANTHROPIC_API", up.host)
        return up

    yield make
    for up in made:
        up.close()


def test_a_connection_the_server_closed_while_idle_is_replaced(live, scripted, client):
    up = scripted(lambda conn, n, method: (_ok(), "close"))  # keep-alive is implied, then the server hangs up
    c = client()
    for _ in range(3):
        assert c.ask(c.messages()).status == 200
        time.sleep(0.15)  # the close has arrived: the health check on reuse sees it
    assert up.accepts == 3 and [s[2] for s in up.seen] == ["POST"] * 3
    assert live.pool.status()["retried"] == 0


def test_a_reset_seen_only_while_sending_is_retried_once_on_a_fresh_connection(live, proxy, monkeypatch, scripted, client):
    """The close is not visible to the health check (forced here), so the request is written to a dead connection:
    the write fails, the server cannot have received the request whole, and it is sent again on a new connection,
    whatever the method."""
    up = scripted(lambda conn, n, method: (_ok(), "reset") if conn == 0 else _ok())
    c = client()
    assert c.ask(c.messages()).status == 200
    assert _settled(live.pool, 1)
    time.sleep(0.6)  # the reset has arrived
    monkeypatch.setattr(proxy, "_socket_quiet", lambda sock: True)
    big = {**BODY, "messages": [{"role": "user", "content": "x" * 400_000}]}
    r = c.ask(c.messages(big))
    assert r.status == 200
    assert up.accepts == 2 and len(up.seen) == 2  # the provider saw the second request once
    assert live.pool.status()["retried"] == 1


def test_a_post_that_was_sent_whole_is_never_sent_twice(live, proxy, monkeypatch, scripted, client):
    """The provider reads the whole second request on the reused connection and closes without answering: it may
    have processed it, so a POST is answered 502 and not repeated; a GET is repeated once on a new connection."""
    up = scripted(lambda conn, n, method: _ok() if (conn, n) != (0, 1) and (conn, n) != (1, 1) else None)
    c = client()
    assert c.ask(c.messages()).status == 200
    r = c.ask(c.messages())
    assert r.status == 502 and json.loads(r.body)["error"]["code"] in ("upstream_protocol_error", "upstream_unreachable")
    assert [s[:3] for s in up.seen] == [(0, 0, "POST"), (0, 1, "POST")]
    assert live.pool.status()["retried"] == 0
    c = client()
    assert c.ask(c.messages()).status == 200  # connection 1, request 0: pooled
    r = c.ask(c.req("GET", "/v1/models"))  # connection 1, request 1: closed unanswered, repeated on connection 2
    assert r.status == 200
    assert [s[:3] for s in up.seen][2:] == [(1, 0, "POST"), (1, 1, "GET"), (2, 0, "GET")]
    assert live.pool.status()["retried"] == 1


def test_a_fresh_connection_that_fails_is_not_retried(live, scripted, client):
    up = scripted(lambda conn, n, method: None)
    c = client()
    assert c.ask(c.req("GET", "/v1/models")).status == 502
    assert up.accepts == 1 and live.pool.status()["retried"] == 0


@pytest.mark.parametrize("first", [
    (_ok(extra=b"Connection: close\r\n"), None),  # announced close, connection left open by the server
    (_ok() + b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\nPOISON", None),  # bytes beyond the reply
    (b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}", None),
    (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n{}", "close"),  # no length: ends at the close
    (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 50\r\n\r\n{}", "close"),  # cut short
    (b"HTTP/1.1 500 Internal Server Error\r\nConnection: close\r\nContent-Length: 2\r\n\r\n{}", None),
], ids=["connection-close", "extra-bytes", "http-1.0", "no-length", "cut-short", "500-close"])
def test_a_reply_that_did_not_end_cleanly_is_not_pooled_and_does_not_poison_the_next(live, scripted, client, first):
    reply, how = first
    up = scripted(lambda conn, n, method: ((reply, how) if how else reply) if conn == 0 else _ok())
    c = client()
    c.ask(c.messages())
    c.close()
    time.sleep(0.1)
    assert live.pool.status()["idle"] == 0
    c = client()
    r = c.ask(c.messages())
    assert r.status == 200 and json.loads(r.body)["id"] == "msg_raw" and b"POISON" not in r.body
    assert up.accepts == 2


def test_upstream_errors_with_a_clean_end_keep_the_connection_usable(live, scripted, client):
    replies = [b"HTTP/1.1 500 Internal Server Error\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}",
               b"HTTP/1.1 429 Too Many Requests\r\nRetry-After: 1\r\nContent-Length: 2\r\n\r\n{}",
               b"HTTP/1.1 204 No Content\r\n\r\n", _ok()]
    up = scripted(lambda conn, n, method: replies[n])
    c = client()
    got = [c.ask(c.messages()).status for _ in range(4)]
    assert got == [500, 429, 204, 200] and up.accepts == 1


# ── the pool itself ──

def _pair():
    a, b = socket.socketpair()
    return a, b


def test_pool_limits_age_and_close(proxy):
    pool = proxy._UpstreamPool(True, 2, 3, 30.0)
    k1, k2 = ("http", "a.example", 80, ""), ("http", "b.example", 80, "")
    pairs = [_pair() for _ in range(6)]
    try:
        assert pool.take(k1) is None
        assert all(pool.give(k1, p[0]) for p in pairs[:3])  # per-host cap 2: the oldest is closed
        assert pool.status()["idle"] == 2 and pairs[0][0].fileno() == -1
        assert pool.give(k2, pairs[3][0]) and pool.give(k2, pairs[4][0])  # total cap 3: the oldest anywhere is closed
        assert pool.status()["idle"] == 3 and pairs[1][0].fileno() == -1
        assert pool.take(("https", "a.example", 80, "")) is None and pool.take(("http", "a.example", 81, "")) is None
        assert pool.take(k1) is pairs[2][0] and pool.take(k1) is None
        assert pool.take(k2) is pairs[4][0]  # the most recently used first
        pairs[3][1].close()  # the server closed this idle one
        assert pool.take(k2) is None and pairs[3][0].fileno() == -1
        pool.give(k1, pairs[5][0])
        pool.close_all()
        assert pairs[5][0].fileno() == -1 and pool.status()["idle"] == 0
        extra = _pair()
        pairs.append(extra)
        assert pool.give(k1, extra[0]) is False  # closed: nothing is kept any more
    finally:
        for a, b in pairs:
            a.close()
            b.close()


def test_pool_drops_a_connection_with_unread_bytes(proxy):
    pool = proxy._UpstreamPool(True, 4, 8, 30.0)
    a, b = _pair()
    try:
        assert pool.give(("http", "a.example", 80, ""), a)
        b.sendall(b"unsolicited")
        time.sleep(0.05)
        assert pool.take(("http", "a.example", 80, "")) is None and a.fileno() == -1
    finally:
        a.close()
        b.close()


def test_settings_and_tls_are_unchanged(proxy, monkeypatch):
    assert proxy.upstream_pool_settings({}) == (True, 32, 128, 30.0)
    assert proxy.upstream_pool_settings({"CC_PROXY_UPSTREAM_POOL": "0"})[0] is False
    assert proxy.upstream_pool_settings({"CC_PROXY_UPSTREAM_POOL_PER_HOST": "4", "CC_PROXY_UPSTREAM_POOL_TOTAL": "9",
                                         "CC_PROXY_UPSTREAM_POOL_IDLE_S": "12"}) == (True, 4, 9, 12.0)
    assert proxy.upstream_pool_settings({"CC_PROXY_UPSTREAM_POOL_PER_HOST": "many"})[1] == 32
    monkeypatch.setattr(proxy, "UPSTREAM_SCHEME", "https")
    monkeypatch.setattr(proxy, "ANTHROPIC_API", "api.example.com")
    conn = proxy._connect()
    ctx = conn._context
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True
    assert conn._cc_pool_key() == ("https", "api.example.com", 443, "default")
    monkeypatch.setattr(proxy, "ANTHROPIC_API", "API.example.com:8443")
    assert proxy._connect()._cc_pool_key() == ("https", "api.example.com", 8443, "default")


# ── TLS: the same verification, and reuse only for the verified host ──

def _self_signed(tmp_path):
    """A certificate for IP 127.0.0.1 only (PEM cert and key files)."""
    import datetime
    import ipaddress
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "cc pool test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .sign(key, hashes.SHA256()))
    cert_file, key_file = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return cert_file, key_file


def test_tls_connections_are_reused_and_still_verified(live, proxy, monkeypatch, client, tmp_path):
    pytest.importorskip("cryptography")
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    cert_file, key_file = _self_signed(tmp_path)
    handshakes = []

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            super().setup()
            handshakes.append(self.connection.version())

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            out = json.dumps({**ps.REPLY, "id": "msg_tls"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_file, key_file)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        monkeypatch.setattr(proxy, "UPSTREAM_SCHEME", "https")
        monkeypatch.setattr(proxy, "ANTHROPIC_API", "127.0.0.1:%d" % port)
        c = client()
        # not trusted yet: the certificate is checked exactly as before, and nothing is pooled
        r = c.ask(c.messages())
        assert r.status == 502 and live.pool.status()["idle"] == 0
        monkeypatch.setenv("SSL_CERT_FILE", str(cert_file))  # the default (verifying) context now trusts it
        c = client()
        for _ in range(4):
            r = c.ask(c.messages())
            assert r.status == 200 and json.loads(r.body)["id"] == "msg_tls"
        assert len(handshakes) == 1 and handshakes[0].startswith("TLS")  # one connection, one handshake
        assert _settled(live.pool, 1) and list(live.pool._idle) == [("https", "127.0.0.1", port, "default")]
        # another name for the same server: its own key, so the verified connection is not handed over; the
        # certificate does not cover the name, so the call fails verification as it always did
        monkeypatch.setattr(proxy, "ANTHROPIC_API", "localhost:%d" % port)
        r = c.ask(c.messages())
        assert r.status == 502
        assert len(handshakes) == 1 and live.pool.status()["reused"] == 3
    finally:
        srv.shutdown()
        srv.server_close()


# ── a reply cut short, and interim replies ──

def _cut(ctype=b"application/json", announced=50, sent=b"{}"):
    return b"HTTP/1.1 200 OK\r\nContent-Type: %s\r\nContent-Length: %d\r\n\r\n%s" % (ctype, announced, sent)


def test_a_reply_cut_before_its_content_length_is_a_502_not_a_complete_200(live, scripted, client):
    up = scripted(lambda conn, n, method: (_cut(), "close") if conn == 0 else _ok())
    c = client()
    r = c.ask(c.messages())
    assert r.status == 502, r.body
    err = json.loads(r.body)["error"]
    assert err["code"] == "upstream_protocol_error" and err["request_id"]
    time.sleep(0.1)
    assert live.pool.status()["idle"] == 0  # the cut connection was not pooled
    c = client()
    r = c.ask(c.messages())
    assert r.status == 200 and up.accepts == 2


def test_a_stream_cut_before_its_content_length_ends_the_client_connection_without_a_clean_end(live, scripted, client):
    head = b"event: message_start\ndata: {}\n\n"
    up = scripted(lambda conn, n, method: (_cut(b"text/event-stream", 5000, head), "close") if conn == 0 else _ok())
    c = client()
    c.send(c.messages(STREAM))
    status = c.f.readline()
    assert status.startswith(b"HTTP/1.1 200")
    headers = {}
    while True:
        h = c.f.readline()
        if h in (b"\r\n", b""):
            break
        k, v = h.decode().split(":", 1)
        headers[k.strip().lower()] = v.strip()
    # Chunked: the terminating zero-size chunk never arrives (a clean end would end with it). Close-delimited: the
    # client cannot tell, so the proxy must not have promised a length it did not deliver.
    rest = c.f.read()
    if headers.get("transfer-encoding", "").lower() == "chunked":
        assert not rest.endswith(b"0\r\n\r\n")
    else:
        assert "content-length" not in headers or len(rest) < int(headers["content-length"])
    time.sleep(0.1)
    assert live.pool.status()["idle"] == 0


@pytest.mark.parametrize("interim", [b"HTTP/1.1 103 Early Hints\r\nLink: </x>; rel=preload\r\n\r\n",
                                     b"HTTP/1.1 102 Processing\r\n\r\n",
                                     b"HTTP/1.1 103 Early Hints\r\nLink: </a>\r\n\r\nHTTP/1.1 102 Processing\r\n\r\n"])
def test_an_interim_1xx_reply_is_skipped_and_the_final_reply_relayed(live, scripted, client, interim):
    up = scripted(lambda conn, n, method: interim + _ok())
    c = client()
    r = c.ask(c.messages())
    assert r.status == 200 and json.loads(r.body)["id"] == "msg_raw"
    assert "link" not in r.headers  # the interim reply's headers are not the final reply's
    time.sleep(0.1)
    assert live.pool.status()["idle"] == 1  # a clean final reply: the connection is reusable
