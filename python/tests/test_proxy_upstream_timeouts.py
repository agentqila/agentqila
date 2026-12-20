"""Proxy hardening Task 5 (plan H4, H5, D4): connect, header, stream-idle and overall upstream deadlines."""
import importlib.util
import logging
import math
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from context_compiler import upstream_deadline as ud

_DEMO = Path(__file__).resolve().parents[2] / "proxy"


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_upstream_timeouts_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


class _Silent:
    """A local server: accepts, reads the request, then sends `reply` (possibly nothing) and holds the socket."""

    def __init__(self, reply=b""):
        self.reply = reply
        self.lsock = socket.socket()
        self.lsock.bind(("127.0.0.1", 0))
        self.lsock.listen(4)
        self.port = self.lsock.getsockname()[1]
        self.conns = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        try:
            while True:
                c, _ = self.lsock.accept()
                self.conns.append(c)
                c.recv(65536)
                if self.reply:
                    c.sendall(self.reply)
        except OSError:
            pass

    def close(self):
        for c in self.conns:
            c.close()
        self.lsock.close()


@pytest.fixture
def upstream(proxy, monkeypatch):
    servers = []

    def make(reply=b"", **timeouts):
        s = _Silent(reply)
        servers.append(s)
        monkeypatch.setattr(proxy, "UPSTREAM_SCHEME", "http")
        monkeypatch.setattr(proxy, "ANTHROPIC_API", f"127.0.0.1:{s.port}")
        monkeypatch.setattr(proxy, "UPSTREAM_TIMEOUTS", ud.Timeouts(**timeouts))
        return s

    yield make
    for s in servers:
        s.close()


def _call(proxy):
    conn = proxy._connect()
    conn.request("POST", "/v1/messages", body=b"{}", headers={"Content-Type": "application/json"})
    return conn


def test_env_parsing(caplog):
    t = ud.Timeouts.from_env({})
    assert (t.connect, t.header, t.idle, t.overall) == (10.0, 600.0, 300.0, 3600.0)
    t = ud.Timeouts.from_env({"CC_UPSTREAM_HEADER_TIMEOUT": "2", "CC_UPSTREAM_IDLE_TIMEOUT": "off",
                              "CC_UPSTREAM_DEADLINE": "inf"})
    assert t.header == 2.0 and math.isinf(t.idle) and math.isinf(t.overall)
    assert t.status()["deadline_disabled_warning"] is True and t.status()["upstream_idle_s"] is None
    with caplog.at_level(logging.WARNING, logger="cc_proxy.upstream_deadline"):
        t = ud.Timeouts.from_env({"CC_UPSTREAM_CONNECT_TIMEOUT": "0", "CC_UPSTREAM_HEADER_TIMEOUT": "x"})
    assert (t.connect, t.header) == (10.0, 600.0) and len(caplog.records) == 2


def test_unknown_phase_is_a_bug():
    with pytest.raises(ValueError):
        ud.Deadline(ud.Timeouts()).next_wait("nope")


def test_header_timeout(proxy, upstream):
    upstream(header=0.5)
    conn = _call(proxy)
    t0 = time.monotonic()
    with pytest.raises((socket.timeout, TimeoutError)) as e:
        conn.getresponse()
    assert 0.4 <= time.monotonic() - t0 < 2.0
    assert ud.failure_kind(e.value, conn._cc_deadline) == "upstream_header_timeout"


def test_overall_deadline_bounds_the_header_wait(proxy, upstream):
    upstream(header=5, overall=0.5)
    conn = _call(proxy)
    t0 = time.monotonic()
    with pytest.raises((socket.timeout, TimeoutError)) as e:
        conn.getresponse()
    assert time.monotonic() - t0 < 1.5
    assert ud.failure_kind(e.value, conn._cc_deadline) == "upstream_deadline"


def test_stream_idle_timeout(proxy, upstream):
    head = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
    upstream(head + b"6\r\nevent:\r\n", idle=0.5)
    conn = _call(proxy)
    resp = conn.getresponse()
    assert resp.status == 200
    got = b""
    t0 = time.monotonic()
    with pytest.raises((socket.timeout, TimeoutError)):
        while True:
            proxy._arm_upstream(resp, "idle")
            chunk = resp.read1(8192)
            if not chunk:
                break
            got += chunk
    assert got == b"event:" and 0.4 <= time.monotonic() - t0 < 2.0


def test_connect_timeout_maps_to_unreachable():
    d = ud.Deadline(ud.Timeouts())
    assert ud.failure_kind(socket.timeout(), d) == "upstream_unreachable"  # still in the connect phase
    d.phase = "header"
    assert ud.failure_kind(socket.timeout(), d) == "upstream_header_timeout"
    assert ud.failure_kind(ConnectionRefusedError(), d) is None


def test_status_section_has_the_upstream_timeouts(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "UPSTREAM_TIMEOUTS", ud.Timeouts(header=2.0))
    st = proxy._timeouts_status()
    assert st["upstream_header_s"] == 2.0 and st["upstream_connect_s"] == 10.0 and "max_body" in st


def test_status_default_header_timeout_is_600(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "UPSTREAM_TIMEOUTS", ud.Timeouts())
    assert proxy._timeouts_status()["upstream_header_s"] == 600.0


def test_non_streamed_read_honours_the_overall_deadline(proxy, upstream):
    s = upstream(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{",
                 idle=5, overall=1.0)
    conn = _call(proxy)
    resp = conn.getresponse()

    def trickle():
        for _ in range(40):
            time.sleep(0.2)
            try:
                s.conns[0].sendall(b" ")
            except OSError:
                return

    threading.Thread(target=trickle, daemon=True).start()
    t0 = time.monotonic()
    with pytest.raises((socket.timeout, TimeoutError)) as e:
        proxy._read_upstream(resp)
    assert time.monotonic() - t0 < 2.0
    assert ud.failure_kind(e.value, conn._cc_deadline) == "upstream_deadline"


class _TimeoutConn:
    def __init__(self):
        self._cc_deadline = ud.Deadline(ud.Timeouts())
        self._cc_deadline.phase = "header"

    def request(self, *a, **k):
        pass

    def getresponse(self):
        raise socket.timeout("timed out")

    def close(self):
        pass


def _bare(proxy, path, verb):
    import http.client as hc
    import io
    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    h.path, h.headers, h.wfile, h.rfile = path, hc.HTTPMessage(), io.BytesIO(), io.BytesIO()
    h.client_address, h.connection = ("127.0.0.1", 50000), None
    h.request_version, h.requestline, h.command = "HTTP/1.1", f"{verb} {path} HTTP/1.1", verb
    h.close_connection = False
    h._ckpt_wt, h._seen_status, h._seen_model = None, 0, ""
    return h


def _status_and_json(h):
    import json
    head, _, body = h.wfile.getvalue().partition(b"\r\n\r\n")
    return int(head.split(b" ", 2)[1]), json.loads(body), head


@pytest.mark.parametrize("verb", ["GET", "DELETE"])
def test_get_and_delete_header_timeouts_use_the_public_shape(proxy, monkeypatch, verb):
    monkeypatch.setattr(proxy, "_connect", lambda: _TimeoutConn())
    monkeypatch.setattr(proxy.CCProxyHandler, "_refuse_unsupported_upstream", lambda self: False)
    monkeypatch.setattr(proxy.CCProxyHandler, "_refuse_misconfigured", lambda self: False)
    monkeypatch.setattr(proxy.CCProxyHandler, "_identify", lambda self, trace, path: (None, None))
    h = _bare(proxy, "/v1/files/file_1", verb)
    if verb == "GET":
        h._do_get_forward() if hasattr(h, "_do_get_forward") else h.do_GET()
    else:
        h._do_delete()
    status, body, head = _status_and_json(h)
    assert status == 504 and body["error"]["code"] == "upstream_header_timeout"
    assert b"timed out" not in h.wfile.getvalue()


def test_a_fully_read_reply_on_a_closed_socket_is_not_re_armed(proxy, upstream):
    body = b'{"ok":true}'
    upstream(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: "
             + str(len(body)).encode() + b"\r\n\r\n" + body)
    conn = _call(proxy)
    resp = conn.getresponse()
    assert proxy._read_upstream(resp) == body  # the socket is really closed after the last byte: never armed again
    proxy._arm_upstream(resp, "idle")  # no error on a closed reply


def test_connect_is_bounded_without_a_timed_socket_on_windows(proxy, monkeypatch):
    """Windows: a socket with a timeout connects through a select() that waits up to a ~15 ms timer tick (+10 ms p50
    per proxied call, measured). The connect is blocking instead, bounded by TCP_MAXRT."""
    calls = []
    real = socket.socket.setsockopt

    class S(socket.socket):
        def setsockopt(self, *a):
            calls.append(a)
            return real(self, *a)

    monkeypatch.setattr(proxy, "_UPSTREAM_SOCKET", S)
    lsock = socket.socket()
    lsock.bind(("127.0.0.1", 0))
    lsock.listen(1)
    s = proxy._upstream_create_connection(("127.0.0.1", lsock.getsockname()[1]), 4.2)
    try:
        if os.name == "nt":
            assert (socket.IPPROTO_TCP, 5, 5) in calls  # TCP_MAXRT, whole seconds rounded up
        assert s.gettimeout() == 4.2  # the phase timeouts apply from here on
    finally:
        s.close()
        lsock.close()


@pytest.mark.skipif(os.name != "nt", reason="the TCP_MAXRT path is Windows only")
def test_a_connect_that_never_answers_still_gives_up(proxy):
    import time as _t
    t0 = _t.monotonic()
    with pytest.raises(OSError):
        proxy._upstream_create_connection(("10.255.255.1", 9), 1.0)
    assert _t.monotonic() - t0 < 4.0
