"""Client connection reuse (docs/proxy-connections.md): HTTP/1.1 keep-alive on the request-path proxy.

Every test drives a live in-process proxy on an ephemeral port over raw sockets. The rule under test: after ANY
response the connection is in a defined state, either reusable (the response carried a Content-Length, the request
body was read to its end) or announced closed (`Connection: close`, then end of stream); never a desync."""
import json
import socket
import threading
import time

import pytest

import proxy_session as ps
from context_compiler import ingress
from context_compiler.trace import TraceWriter
from proxy_raw import BODY, Client


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_keepalive_test")


@pytest.fixture
def live(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "KEEPALIVE", True)
    monkeypatch.setattr(proxy, "KEEPALIVE_IDLE_S", 5.0)
    monkeypatch.setattr(proxy, "KEEPALIVE_MAX_REQUESTS", 1000)
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    yield s
    s.close()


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


def defined(c, r):
    """The state the connection is in after `r`: "kept" (and a next request on it is answered) or "closed" (announced,
    then end of stream). Anything else fails."""
    assert r is not None, "no response"
    if r.closes:
        assert c.at_eof(), "Connection: close was announced but the connection stayed open"
        return "closed"
    assert "content-length" in r.headers or r.status in (204, 304), "kept alive without a length"
    nxt = c.ask(c.req("GET", "/__cc_live"))
    assert nxt is not None and nxt.status == 200 and json.loads(nxt.body) == {"live": True}
    return "kept"


# ── reuse after normal responses ──

def test_a_second_request_on_the_same_connection_is_answered(live, client):
    c = client()
    for _ in range(3):
        r = c.ask(c.messages())
        assert r.status == 200 and r.version == "HTTP/1.1" and "connection" not in r.headers
        assert json.loads(r.body)["content"][0]["text"] == "Done."
    assert len(ps.Upstream.bodies) == 3
    assert defined(c, r) == "kept"


@pytest.mark.parametrize("path", ["/__cc_live", "/__cc_ready", "/__cc_status", "/__cc_metrics", "/__cc_whoami"])
def test_own_endpoints_are_framed_and_kept(live, client, path):
    c = client()
    r = c.ask(c.req("GET", path))
    assert "content-length" in r.headers and not r.closes
    assert defined(c, r) == "kept"


def test_forwarded_get_and_delete_are_kept(live, client):
    c = client()
    for method, path in (("GET", "/v1/models"), ("DELETE", "/v1/files/file_1"), ("GET", "/v1/models")):
        r = c.ask(c.req(method, path))
        assert r.status == 200 and r.body == b'{"data": []}' and not r.closes
    assert defined(c, r) == "kept"


def test_pipelined_requests_are_answered_in_order(live, client):
    c = client()
    c.send(c.req("GET", "/__cc_live") + c.messages() + c.req("GET", "/__cc_ready") + c.req("GET", "/__cc_live"))
    a, b, d, e = c.response(), c.response(), c.response(), c.response()
    assert json.loads(a.body) == {"live": True}
    assert b.status == 200 and json.loads(b.body)["id"] == "msg_1"
    assert d.status == 200 and "live" not in json.loads(d.body)
    assert json.loads(e.body) == {"live": True}
    assert defined(c, e) == "kept"


def test_a_slow_client_is_not_desynced(live, client):
    c = client()
    data = c.messages()
    for i in range(0, len(data), 37):  # headers and body in small pieces
        c.send(data[i:i + 37])
        time.sleep(0.005)
    r = c.response()
    assert r.status == 200 and json.loads(r.body)["id"] == "msg_1"
    data = c.req("GET", "/__cc_live")
    c.send(data[:9])
    time.sleep(0.3)
    c.send(data[9:])
    assert json.loads(c.response().body) == {"live": True}


def test_a_chunked_request_body_read_to_its_end_keeps_the_connection(live, client):
    c = client()
    raw = json.dumps(BODY).encode()
    chunked = b"%x\r\n%s\r\n%x\r\n%s\r\n0\r\n\r\n" % (10, raw[:10], len(raw) - 10, raw[10:])
    head = c.req("POST", "/v1/messages", None, {"Content-Type": "application/json", "anthropic-version": "2023-06-01",
                                                "User-Agent": ps.UA, "Transfer-Encoding": "chunked"})
    r = c.ask(head + chunked)
    assert r.status == 200 and ps.Upstream.parsed[-1] == BODY
    assert defined(c, r) == "kept"


def test_a_body_with_both_a_length_and_a_transfer_encoding_closes(live, client):
    c = client()
    raw = json.dumps(BODY).encode()
    head = c.req("POST", "/v1/messages", None, {"Content-Type": "application/json", "anthropic-version": "2023-06-01",
                                                "User-Agent": ps.UA, "Transfer-Encoding": "chunked",
                                                "Content-Length": "5"})
    r = c.ask(head + b"%x\r\n%s\r\n0\r\n\r\n" % (len(raw), raw))
    assert defined(c, r) == "closed"


def test_expect_100_continue(live, client):
    c = client()
    data = c.messages(Expect="100-continue")
    head, body = data.split(b"\r\n\r\n", 1)
    c.send(head + b"\r\n\r\n")
    first = c.response()
    assert first.status == 100
    c.send(body)
    r = c.response()
    assert r.status == 200 and json.loads(r.body)["id"] == "msg_1"
    assert defined(c, r) == "kept"


def test_http_10_closes_unless_it_asks_to_keep(live, client):
    c = client()
    r = c.ask(c.req("GET", "/__cc_live", version="HTTP/1.0"))
    assert r.status == 200 and r.headers.get("connection") == "close" and c.at_eof()
    c = client()
    r = c.ask(c.req("GET", "/__cc_live", headers={"Connection": "keep-alive"}, version="HTTP/1.0"))
    assert r.headers.get("connection") == "keep-alive"
    r = c.ask(c.req("GET", "/__cc_live", headers={"Connection": "keep-alive"}, version="HTTP/1.0"))
    assert r.status == 200


def test_a_client_asking_to_close_is_closed(live, client):
    c = client()
    r = c.ask(c.messages(Connection="close"))
    assert r.status == 200 and defined(c, r) == "closed"


# ── streams ──

def test_an_sse_stream_ends_cleanly_with_connection_close(live, client):
    c = client()
    r = c.ask(c.messages({**BODY, "stream": True}))
    assert r.status == 200 and r.headers["content-type"] == "text/event-stream"
    assert r.headers.get("connection") == "close" and "content-length" not in r.headers
    assert r.body.rstrip().endswith(b'data: {"type": "message_stop"}') and r.body.count(b"event: message_stop") == 1
    assert c.at_eof()
    # a request sent after the stream on that connection is never answered as if it had been reused
    c2 = client()
    c2.send(c2.messages({**BODY, "stream": True}) + c2.req("GET", "/__cc_live"))
    r = c2.response()
    assert r.body.count(b"HTTP/1.") == 0 and c2.at_eof()


# ── errors: each leaves the connection defined, and a kept one answers the next request ──

class RawUpstream:
    """A provider that answers every request with fixed bytes (or nothing) and closes."""

    def __init__(self, reply):
        self.reply, self.requests = reply, 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.host = "127.0.0.1:%d" % self.sock.getsockname()[1]
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                conn.settimeout(5)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    part = conn.recv(65536)
                    if not part:
                        break
                    buf += part
                head, _, rest = buf.partition(b"\r\n\r\n")
                n = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        n = int(line.split(b":")[1])
                while len(rest) < n:
                    part = conn.recv(65536)
                    if not part:
                        break
                    rest += part
                self.requests += 1
                if self.reply:
                    conn.sendall(self.reply)
            except OSError:
                pass
            finally:
                conn.close()

    def close(self):
        self.sock.close()


def _raw(status, body=b"", extra=b""):
    return b"HTTP/1.1 %s\r\nContent-Type: application/json\r\n%sContent-Length: %d\r\n\r\n%s" % (
        status, extra, len(body), body)


@pytest.mark.parametrize("reply, want, state", [
    (_raw(b"500 Internal Server Error", b'{"error": "boom"}'), 500, "kept"),
    (_raw(b"429 Too Many Requests", b'{"error": "slow"}', b"Retry-After: 1\r\n"), 429, "kept"),
    (_raw(b"401 Unauthorized", b'{"error": "key"}', b"Connection: keep-alive\r\nKeep-Alive: timeout=600\r\n"), 401, "kept"),
    (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n" + json.dumps(ps.REPLY).encode(), 200, "kept"),
    (b"", 502, "closed"),  # the provider hung up without a reply
    (b"garbage\r\n\r\n", 502, "closed"),
    # a reply cut short by the provider is never relayed as a complete answer: 502, and the connection is closed
    (b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\nshort", 502, "closed"),
])
def test_upstream_answers_and_failures(live, proxy, monkeypatch, client, reply, want, state):
    up = RawUpstream(reply)
    monkeypatch.setattr(proxy, "ANTHROPIC_API", up.host)
    try:
        c = client()
        r = c.ask(c.messages())
        assert r.status == want and "keep-alive" not in r.headers
        assert defined(c, r) == state
    finally:
        up.close()


def test_upstream_unreachable_is_a_closed_public_error(live, proxy, monkeypatch, client):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    dead = "127.0.0.1:%d" % s.getsockname()[1]
    s.close()
    monkeypatch.setattr(proxy, "ANTHROPIC_API", dead)
    c = client()
    r = c.ask(c.messages())
    assert r.status == 502 and json.loads(r.body)["error"]["code"] == "upstream_unreachable"
    assert defined(c, r) == "closed"


def test_a_refusal_before_the_body_closes_and_the_body_is_never_a_request(live, proxy, monkeypatch, client):
    adm = ingress.Admission(1)
    assert adm.try_enter()
    monkeypatch.setattr(proxy, "ADMISSION", adm)
    c = client()
    smuggled = c.req("GET", "/__cc_live")
    data = c.req("POST", "/v1/messages", smuggled, {"Content-Type": "application/json"})
    r = c.ask(data)
    assert r.status == 503 and json.loads(r.body)["error"]["code"] == "proxy_busy"
    assert r.headers.get("connection") == "close"
    assert c.f.read() == b""  # the unread body was not answered as a request


def test_a_half_sent_body_closes(live, proxy, monkeypatch, client):
    monkeypatch.setattr(proxy, "INGRESS_LIMITS", ingress.Limits(1 << 20, 0.6, 16))
    c = client()
    data = c.messages()
    head, body = data.split(b"\r\n\r\n", 1)
    c.send(head + b"\r\n\r\n" + body[:10])  # the rest never comes
    r = c.response()
    assert r.status == 408 and json.loads(r.body)["error"]["code"] == "body_timeout"
    assert defined(c, r) == "closed"


def test_a_body_over_the_cap_closes(live, proxy, monkeypatch, client):
    monkeypatch.setattr(proxy, "INGRESS_LIMITS", ingress.Limits(10, 2.0, 16))
    c = client()
    r = c.ask(c.messages())
    assert r.status == 413 and defined(c, r) == "closed"


@pytest.mark.parametrize("data, want", [
    (b"PUT /v1/messages HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n", 501),
    (b"HEAD /__cc_live HTTP/1.1\r\nHost: x\r\n\r\n", 501),
])
def test_requests_the_server_refuses_itself_close(live, client, data, want):
    c = client()
    c.send(data + c.req("GET", "/__cc_live"))
    line = c.f.readline()
    assert int(line.split()[1]) == want
    rest = c.f.read()  # to the close
    assert b"connection: close" in rest.lower() and b'{"live": true}' not in rest


@pytest.mark.parametrize("data", [b"this is not http\r\n\r\n", b"GET /__cc_live HTTP/9.9\r\n\r\n", b"GET\r\n\r\n",
                                  b"70 KB request line"])
def test_a_malformed_request_line_closes(live, client, data):
    if data == b"70 KB request line":
        data = b"GET /" + b"a" * 70000 + b" HTTP/1.1\r\n\r\n"
    c = client()
    try:
        c.send(data + c.req("GET", "/__cc_live"))
    except OSError:
        pass  # closed while the oversized line was still being sent
    try:
        rest = c.f.read()  # an error page, then the close
    except OSError:
        rest = b""
    assert b'{"live": true}' not in rest


def test_origin_refusals(live, client):
    c = client()
    data = c.req("GET", "/__cc_live").replace(b"Host: %s:%d" % (live.addr[0].encode(), live.addr[1]), b"Host: evil.example")
    r = c.ask(data)
    assert r.status == 403 and b"host_not_allowed" in r.body
    defined(c, r)
    c = client()
    data = c.messages().replace(b"Host: %s:%d" % (live.addr[0].encode(), live.addr[1]), b"Host: evil.example")
    r = c.ask(data)
    assert r.status == 403 and defined(c, r) == "closed"  # answered before the body was read


@pytest.mark.parametrize("method, path, body", [
    ("POST", "/mcp/ws_1/server_1", b'{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}'),
    ("GET", "/mcp/ws_1/server_1", None),
    ("DELETE", "/mcp/ws_1/server_1", None),
    ("POST", "/a2a/ws_1/agent_1", b'{"jsonrpc": "2.0", "id": 1, "method": "message/send"}'),
    ("GET", "/a2a/ws_1/agent_1/.well-known/agent-card.json", None),
    ("POST", "/a2a-push/cfg_1", b"{}"),
    ("POST", "/federation/ws_1/peer_1", b"{}"),
    ("GET", "/.well-known/cc-a2a-jwks.json", None),
    ("GET", "/v1/debug/state", None),
    ("POST", "/v1/debug/continue", b"{}"),
    ("GET", "/v1/responses/resp_1", None),
    ("GET", "/v1/responses/resp_1/unknown_part", None),
    ("DELETE", "/v1/responses/resp_1", None),
    ("GET", "/v1/responses/resp_1?stream=true&starting_after=3", None),
    ("POST", "/v1/messages", b"{not json"),
    ("POST", "/v1/messages/count_tokens", json.dumps(BODY).encode()),
    ("POST", "/v1/chat/completions", json.dumps({"model": "gpt-5", "messages": BODY["messages"]}).encode()),
    ("POST", "/v1/responses", json.dumps({"model": "gpt-5", "input": "hi"}).encode()),
    ("POST", "/v1/nothing/here", b"{}"),
    ("GET", "/favicon.ico", None),
])
def test_every_route_leaves_the_connection_defined(live, client, method, path, body):
    """Gateways (local mode: refused), the debug endpoints, stored responses, the provider routes and unknown paths:
    whatever each answers, the connection is reusable or announced closed, and a kept one serves the next request."""
    c = client()
    hdrs = {"Content-Type": "application/json", "anthropic-version": "2023-06-01", "User-Agent": ps.UA} if body else {}
    r = c.ask(c.req(method, path, body, hdrs))
    assert r.version == "HTTP/1.1"
    defined(c, r)


# ── the central rule: an answer path cannot forget ──

def _route(proxy, monkeypatch, fn):
    monkeypatch.setattr(proxy.CCProxyHandler, "_handle_live", fn)


def test_an_answer_without_a_length_is_announced_closed(live, proxy, monkeypatch, client):
    def answer(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"no length")

    _route(proxy, monkeypatch, answer)
    c = client()
    r = c.ask(c.req("GET", "/__cc_live"))
    assert r.headers.get("connection") == "close" and r.body == b"no length"


def test_an_answer_claiming_keep_alive_without_a_length_is_closed(live, proxy, monkeypatch, client):
    def answer(self):
        self.send_response(200)
        self.send_header("Connection", "keep-alive")
        self.send_header("Keep-Alive", "timeout=600")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.write(b"5\r\nhello\r\n0\r\n\r\n")

    _route(proxy, monkeypatch, answer)
    c = client()
    c.send(c.req("GET", "/__cc_live"))
    raw = c.f.read()  # to the close
    head = raw.split(b"\r\n\r\n")[0].lower()
    assert b"connection: close" in head and b"keep-alive" not in head


@pytest.mark.parametrize("wrote", [b"12345", b"1234567890extra"])
def test_a_body_that_is_not_the_announced_length_closes(live, proxy, monkeypatch, client, wrote):
    def answer(self):
        self.send_response(200)
        self.send_header("Content-Length", "10")
        self.end_headers()
        self.wfile.write(wrote)

    _route(proxy, monkeypatch, answer)
    c = client()
    c.send(c.req("GET", "/__cc_live") + c.req("GET", "/__cc_ready"))
    raw = c.f.read()  # the proxy closes: the second request is never answered on a desynced connection
    assert raw.count(b"HTTP/1.1 200") == 1


def test_a_handler_that_answers_nothing_or_raises_closes(live, proxy, monkeypatch, client):
    _route(proxy, monkeypatch, lambda self: None)
    c = client()
    c.send(c.req("GET", "/__cc_live") + c.req("GET", "/__cc_ready"))
    assert c.f.read() == b""

    def boom(self):
        raise RuntimeError("handler failed")

    _route(proxy, monkeypatch, boom)
    c = client()
    c.send(c.req("GET", "/__cc_live") + c.req("GET", "/__cc_ready"))
    assert c.at_eof()


def test_a_get_with_an_unread_body_closes(live, client):
    c = client()
    smuggled = c.req("GET", "/__cc_status")
    r = c.ask(c.req("GET", "/__cc_live", smuggled))
    assert r.status == 200 and r.headers.get("connection") == "close"
    assert c.f.read() == b""  # the body was never answered as a request


def test_each_request_on_a_connection_starts_with_clean_thread_state(live, proxy, monkeypatch, client):
    seen, local = [], threading.local()

    def answer(self):
        seen.append((threading.get_ident(), getattr(local, "caller", None),
                     getattr(proxy._REQUEST_IDENTITY, "value", None)))
        local.caller = "previous request"
        proxy._REQUEST_IDENTITY.value = {"workspace": "previous"}
        self._send_json(200, {"live": True})

    _route(proxy, monkeypatch, answer)
    c = client()
    for _ in range(3):
        assert c.ask(c.req("GET", "/__cc_live")).status == 200
    assert [s[1:] for s in seen] == [(None, None)] * 3


def test_kept_connections_send_without_nagle_delay(live, proxy, monkeypatch, client):
    """Headers and body are two writes; on a kept connection the second must not wait for the client's delayed ACK."""
    seen = []

    def answer(self):
        seen.append(self.connection.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))
        self._send_json(200, {"live": True})

    _route(proxy, monkeypatch, answer)
    c = client()
    assert c.ask(c.req("GET", "/__cc_live")).status == 200 and seen and seen[0] != 0


# ── limits ──

def test_an_idle_connection_is_dropped_after_the_timeout(live, proxy, monkeypatch, client):
    monkeypatch.setattr(proxy, "KEEPALIVE_IDLE_S", 0.4)
    c = client()
    assert c.ask(c.req("GET", "/__cc_live")).status == 200
    t0 = time.monotonic()
    assert c.at_eof(timeout=4.0)
    assert 0.3 <= time.monotonic() - t0 < 3.0
    quiet = client()  # connected, never sends a request
    t0 = time.monotonic()
    assert quiet.at_eof(timeout=4.0) and time.monotonic() - t0 < 3.0
    slow = client()  # a request whose headers never finish
    slow.send(b"GET /__cc_live HTTP/1.1\r\nHost: x\r\n")
    assert slow.at_eof(timeout=4.0)


def test_an_active_connection_outlives_the_idle_timeout(live, proxy, monkeypatch, client):
    monkeypatch.setattr(proxy, "KEEPALIVE_IDLE_S", 0.6)
    c = client()
    for _ in range(4):
        assert c.ask(c.req("GET", "/__cc_live")).status == 200
        time.sleep(0.3)
    gate = threading.Event()
    ps.Upstream.hold.append(gate)  # a request that takes longer than the idle time is not cut by it
    threading.Timer(1.2, gate.set).start()
    r = c.ask(c.messages({**BODY, "stream": True}))
    assert r.status == 200 and b"message_stop" in r.body


def test_the_request_cap_closes_the_connection(live, proxy, monkeypatch, client):
    monkeypatch.setattr(proxy, "KEEPALIVE_MAX_REQUESTS", 3)
    c = client()
    a, b, d = (c.ask(c.req("GET", "/__cc_live")) for _ in range(3))
    assert not a.closes and not b.closes and d.headers.get("connection") == "close"
    assert c.at_eof()


def test_settings_from_the_environment(proxy):
    assert proxy.keepalive_settings({}) == (True, 30.0, 1000)
    assert proxy.keepalive_settings({"CC_PROXY_KEEPALIVE": "0"})[0] is False
    assert proxy.keepalive_settings({"CC_PROXY_KEEPALIVE": "off"})[0] is False
    assert proxy.keepalive_settings({"CC_PROXY_KEEPALIVE_IDLE_S": "5", "CC_PROXY_KEEPALIVE_MAX_REQUESTS": "50"}) == (
        True, 5.0, 50)
    assert proxy.keepalive_settings({"CC_PROXY_KEEPALIVE_IDLE_S": "soon", "CC_PROXY_KEEPALIVE_MAX_REQUESTS": "0"}) == (
        True, 30.0, 1)
    assert proxy.keepalive_settings({"CC_PROXY_KEEPALIVE_IDLE_S": "99999"})[1] == 3600.0


# ── the switch, and stopping ──

def test_the_switch_restores_close_per_request(live, proxy, monkeypatch, client):
    monkeypatch.setattr(proxy, "KEEPALIVE", False)
    c = client()
    c.send(c.messages() + c.req("GET", "/__cc_live"))
    r = c.response()
    assert r.version == "HTTP/1.0" and r.status == 200 and "connection" not in r.headers
    assert json.loads(r.body)["id"] == "msg_1"
    assert c.f.read() == b""  # closed after one response, the second request unanswered
    idle = client()  # as before: no idle timeout either
    monkeypatch.setattr(proxy, "KEEPALIVE_IDLE_S", 0.2)
    assert not idle.at_eof(timeout=1.0)


def test_a_stopping_server_closes_idle_connections_and_announces_close(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "KEEPALIVE", True)
    monkeypatch.setattr(proxy, "KEEPALIVE_IDLE_S", 30.0)
    srv = proxy.ProxyServer(("127.0.0.1", 0), proxy.CCProxyHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    made = []
    try:
        idle, busy = Client(srv.server_address[:2]), Client(srv.server_address[:2])
        made += [idle, busy]
        assert idle.ask(idle.req("GET", "/__cc_live")).status == 200
        deadline = time.monotonic() + 3
        while not srv._cc_idle and time.monotonic() < deadline:
            time.sleep(0.01)
        t0 = time.monotonic()
        srv.stop_keepalive()
        assert idle.at_eof(timeout=3.0) and time.monotonic() - t0 < 2.0
        r = busy.ask(busy.req("GET", "/__cc_live"))  # a request arriving while stopping is answered, then closed
        assert r.status == 200 and r.headers.get("connection") == "close" and busy.at_eof()
    finally:
        for c in made:
            c.close()
        srv.shutdown()
        srv.server_close()
