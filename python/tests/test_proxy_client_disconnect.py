"""Proxy hardening Task 6 (plan H6): a client that disconnects mid-stream closes the upstream call at once."""
import http.client
import importlib.util
import io
import os
import sys
from pathlib import Path

import pytest

_DEMO = Path(__file__).resolve().parents[2] / "proxy"


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_disconnect_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


EVENTS = [b'event: message_start\ndata: {"type":"message_start","message":{"id":"m","usage":{"input_tokens":5}}}\n\n',
          b'event: ping\ndata: {"type":"ping"}\n\n'] + [b'event: ping\ndata: {"type":"ping"}\n\n'] * 50


class _Conn:
    def __init__(self):
        self.closed, self.sock = False, None

    def close(self):
        self.closed = True


class _Response:
    status = 200

    def __init__(self):
        self.reads, self.closed, self._cc_conn = 0, False, _Conn()

    def getheaders(self):
        return [("Content-Type", "text/event-stream")]

    def getheader(self, name, default=None):
        return dict(self.getheaders()).get(name, default)

    def read1(self, n):
        if self.closed:
            raise ValueError("read of closed file")
        self.reads += 1
        return EVENTS[self.reads - 1] if self.reads <= len(EVENTS) else b""

    def close(self):
        self.closed = True


class _GoneClient(io.BytesIO):
    """Accepts the status line and headers, then the client is gone."""

    def __init__(self, exc):
        super().__init__()
        self.exc, self.n = exc, 0

    def write(self, b):
        self.n += 1
        if self.n > 1:
            raise self.exc
        return super().write(b)


@pytest.mark.parametrize("exc", [BrokenPipeError(), ConnectionResetError(), ConnectionAbortedError()])
def test_client_disconnect_closes_the_upstream(proxy, exc):
    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    h.wfile, h.rfile = _GoneClient(exc), io.BytesIO()
    h.headers, h.path = http.client.HTTPMessage(), "/v1/messages"
    h.client_address, h.connection = ("127.0.0.1", 50000), None
    h.request_version, h.requestline, h.command = "HTTP/1.1", "POST /v1/messages HTTP/1.1", "POST"
    h.close_connection = False
    h._ckpt_wt, h._seen_status, h._seen_model = None, 0, ""
    trace = proxy.TraceRecorder(enabled=False)
    resp = _Response()
    h._relay_stream(resp, 0.0, trace=trace)
    assert resp.closed and resp._cc_conn.closed  # the upstream call is closed ...
    assert resp.reads < 10  # ... and no longer read
    assert trace.timing_flags.get("client_gone") is True
    assert h.close_connection is True


def test_client_gone_detects_a_closed_or_reset_peer():
    import socket
    import struct
    from context_compiler import ingress
    a, b = socket.socketpair()
    try:
        assert ingress.client_gone(a) is False  # open and quiet
        b.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        b.close()  # reset
        import time
        time.sleep(0.05)
        assert ingress.client_gone(a) is True
    finally:
        a.close()
    assert ingress.client_gone(None) is False


def test_relay_stops_when_the_client_is_gone_without_a_write(proxy, monkeypatch):
    """The reply guard may hold text (no write happens): the disconnect is still seen within one read."""
    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    h.wfile, h.rfile = io.BytesIO(), io.BytesIO()
    h.headers, h.path = http.client.HTTPMessage(), "/v1/messages"
    h.client_address, h.connection = ("127.0.0.1", 50000), object()
    h.request_version, h.requestline, h.command = "HTTP/1.1", "POST /v1/messages HTTP/1.1", "POST"
    h.close_connection = False
    h._ckpt_wt, h._seen_status, h._seen_model = None, 0, ""
    from context_compiler import ingress
    calls = []
    monkeypatch.setattr(ingress, "client_gone", lambda sock: calls.append(1) or len(calls) >= 3)
    trace = proxy.TraceRecorder(enabled=False)
    resp = _Response()
    h._relay_stream(resp, 0.0, trace=trace)
    assert resp.closed and resp._cc_conn.closed and resp.reads == 3
    assert trace.timing_flags.get("client_gone") is True
