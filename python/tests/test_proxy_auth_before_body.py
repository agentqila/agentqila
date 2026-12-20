"""Proxy hardening Task 2 (plan D1, H1): the caller is identified from the headers before the request body is read.

A refused request never has its body read before the answer is written (afterwards only the bounded drain may
discard part of it, so a Windows client reads the answer instead of a reset); an identified request reads it."""
import http.client
import importlib.util
import io
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from context_compiler import ingress

_DEMO = Path(__file__).resolve().parents[2] / "proxy"
BAD = "ccwt_0123456789abcdef_sandboxwrongkey"  # token-shaped, in a header that is not a credential header


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_auth_body_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    assert Path(mod.__file__).resolve().parent == _DEMO
    return mod


class _GuardedRfile:
    """An rfile that fails the test if it is read before the answer was written to `wfile`."""

    def __init__(self, wfile, data=b""):
        self.wfile, self.buf, self.early = wfile, io.BytesIO(data), []

    def _check(self):
        if not self.wfile.getvalue():
            self.early.append(True)
            raise AssertionError("request body read before the answer")

    def read(self, n=-1):
        self._check()
        return self.buf.read(n)

    def read1(self, n=-1):
        self._check()
        return self.buf.read(n)

    def readline(self, n=-1):
        self._check()
        return self.buf.readline(n)


def _handler(proxy, headers, body=b"", path="/v1/messages"):
    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    msg = http.client.HTTPMessage()
    for k, v in headers.items():
        msg[k] = v
    h.path, h.headers, h.wfile = path, msg, io.BytesIO()
    h.rfile = _GuardedRfile(h.wfile, body)
    h.client_address, h.connection = ("127.0.0.1", 50000), None
    h.request_version, h.requestline, h.command = "HTTP/1.1", f"POST {path} HTTP/1.1", "POST"
    h.close_connection = False
    h._ckpt_wt, h._seen_status, h._seen_model = None, 0, ""
    return h


def _status_and_body(raw):
    head, _, body = raw.partition(b"\r\n\r\n")
    return int(head.split(b" ", 2)[1]), head.decode("latin-1"), body


def test_refused_request_never_reads_the_body_before_answering(proxy, monkeypatch):
    monkeypatch.setattr(proxy.CCProxyHandler, "_refuse_unsupported_upstream", lambda self: False)
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "x" * 5000}]}).encode()
    h = _handler(proxy, {"Content-Type": "application/json", "Content-Length": str(len(body)), "x-note": BAD}, body)
    h.do_POST()
    assert h.rfile.early == []
    status, head, payload = _status_and_body(h.wfile.getvalue())
    assert status == 401
    body = json.loads(payload)
    assert body["error"].pop("request_id") and "x-request-id" in head.lower()  # a new id in each answer
    expect = proxy._refusal_payload("anthropic", "invalid_credential", 401, None, None)
    expect["error"].pop("request_id")
    assert body == expect  # the 401 shape: type, code, a plain sentence
    assert h.close_connection is True  # the unread rest of the body is never parsed as a next request


def test_identified_request_reads_the_body(proxy, monkeypatch):
    monkeypatch.setattr(proxy.CCProxyHandler, "_refuse_unsupported_upstream", lambda self: False)
    seen = {}

    def stop_after_identify(self, trace, path):
        seen["read_before_identify"] = self.rfile.buf.tell()
        self.send_response(204)
        self.end_headers()
        return (None, None)

    monkeypatch.setattr(proxy.CCProxyHandler, "_identify", stop_after_identify)
    monkeypatch.setattr(proxy, "_policy_step", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stop")))
    body = b'{"model":"m","messages":[]}'
    h = _handler(proxy, {"Content-Type": "application/json", "Content-Length": str(len(body))}, body)
    with pytest.raises(RuntimeError, match="stop"):
        h._do_post(proxy.TraceRecorder(enabled=False))
    assert seen["read_before_identify"] == 0  # identified first ...
    assert h.rfile.buf.tell() == len(body)  # ... then the body was read


def test_drain_lets_the_client_read_the_answer(proxy):
    """Bounded drain + half-close (socketpair): the server answers early with most of the body unread; the client,
    still sending, reads the whole answer and an end of stream (no reset)."""
    srv, cli = socket.socketpair()
    try:
        cli.sendall(b"y" * 20000)  # the part of the body already sent
        answer = b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
        srv.sendall(answer)
        rfile = srv.makefile("rb")
        t0 = time.monotonic()
        got = ingress.drain(rfile, srv, remaining=10 * 1024 * 1024, cap=64 * 1024, timeout=0.3)
        assert got == 20000 and time.monotonic() - t0 < 1.0  # what had arrived, then stopped at the timeout
        cli.settimeout(2)
        data = b""
        while True:
            chunk = cli.recv(4096)
            if not chunk:
                break  # FIN: the half-close, not a reset
            data += chunk
        assert data == answer
    finally:
        srv.close()
        cli.close()


def test_drain_is_bounded_and_skips_requests_without_a_body():
    srv, cli = socket.socketpair()
    try:
        stop = threading.Event()

        def flood():
            try:
                while not stop.is_set():
                    cli.sendall(b"z" * 8192)
            except OSError:
                pass

        th = threading.Thread(target=flood, daemon=True)
        th.start()
        rfile = srv.makefile("rb")
        got = ingress.drain(rfile, srv, remaining=None, cap=32 * 1024, timeout=2.0)
        assert got == 32 * 1024  # never more than the cap
        stop.set()
    finally:
        srv.close()
        cli.close()
    assert ingress.drain(io.BytesIO(b"never"), None, remaining=0) == 0
