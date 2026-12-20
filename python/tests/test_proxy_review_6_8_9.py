"""Review fixes for proxy hardening Tasks 6, 8 and 9 (2026-11-07)."""
import http.client
import importlib.util
import io
import json
import os
import socket
import sys
import threading
from pathlib import Path

import pytest

from context_compiler import ingress
from context_compiler import upstream_deadline as ud

_DEMO = Path(__file__).resolve().parents[2] / "proxy"


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_review_689_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


# ── (1) client_gone ──

class _HighFd:
    """A socket-like object whose fd is above select()'s FD_SETSIZE (Linux/Docker under load)."""

    def fileno(self):
        return 5000

    def recv(self, *a):
        raise AssertionError("never read")


def test_high_fd_or_any_other_error_is_not_gone():
    assert ingress.client_gone(_HighFd()) is False


def test_pipelined_bytes_mean_alive_fin_means_gone():
    a, b = socket.socketpair()
    try:
        b.sendall(b"GET / HTTP/1.1\r\n")  # a pipelined next request: the client is alive
        import time
        time.sleep(0.05)
        assert ingress.client_gone(a) is False
        a.recv(100)
        b.shutdown(socket.SHUT_WR)  # FIN: treated as gone (as nginx does); a half-closing client is not supported
        time.sleep(0.05)
        assert ingress.client_gone(a) is True
    finally:
        a.close()
        b.close()


def test_open_quiet_socket_is_not_gone():
    a, b = socket.socketpair()
    try:
        assert ingress.client_gone(a) is False
    finally:
        a.close()
        b.close()


# ── shared handler / response helpers ──

def _handler(proxy, path="/v1/messages", command="POST"):
    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    h.wfile, h.rfile, h.headers, h.path = io.BytesIO(), io.BytesIO(), http.client.HTTPMessage(), path
    h.client_address, h.connection = ("127.0.0.1", 1), None
    h.request_version, h.requestline, h.command = "HTTP/1.1", f"{command} {path} HTTP/1.1", command
    h.close_connection, h._ckpt_wt, h._seen_status, h._seen_model = False, None, 0, ""
    return h


class _R:
    status = 200
    length = None  # http.client.HTTPResponse.length: no Content-Length left to read

    def __init__(self, events):
        self.events = list(events)

    def getheaders(self):
        return [("Content-Type", "text/event-stream")]

    def read1(self, n):
        return self.events.pop(0) if self.events else b""

    def close(self):
        pass


def ev(name, obj):
    return f"event: {name}\ndata: {json.dumps(obj)}\n\n".encode()


START = ev("message_start", {"type": "message_start", "message": {"id": "m", "model": "claude-x", "usage": {
    "input_tokens": 7, "output_tokens": 1}}})
MDELTA = ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                              "usage": {"output_tokens": 2}})
STOP = ev("message_stop", {"type": "message_stop"})


@pytest.fixture
def recorded(proxy, monkeypatch):
    rows = []
    monkeypatch.setattr(proxy, "_record_llm_usage",
                        lambda meta, usage, trace=None, estimated=False: rows.append(dict(meta)))
    return rows


# ── (2) a fresh request id per POST ──

def test_proxy_busy_on_keep_alive_gets_a_fresh_request_id(proxy, monkeypatch):
    adm = ingress.Admission(1)
    monkeypatch.setattr(proxy, "ADMISSION", adm)
    assert adm.try_enter()
    h = _handler(proxy)
    h._cc_request_id = "old-id"  # from an earlier request on this connection
    h.do_POST()
    body = h.wfile.getvalue().partition(b"\r\n\r\n")[2]
    assert json.loads(body)["error"]["request_id"] != "old-id"
    adm.leave()


# ── (3) a policy abort is blocked/policy_block ──

def test_policy_abort_records_blocked(proxy, recorded, monkeypatch):
    h = _handler(proxy)
    real_feed = proxy.StreamObserver.feed

    def feed(self, chunk):
        out = real_feed(self, chunk)
        self.aborted = True  # the guard ended the stream with its marker (CT13)
        return out

    monkeypatch.setattr(proxy.StreamObserver, "feed", feed)
    h._relay_stream(_R([START, MDELTA]), 0.0, trace=proxy.TraceRecorder(enabled=False),
                    usage_meta={"model": "claude-x"})
    assert (recorded[0]["completion"], recorded[0]["termination"]) == ("blocked", "policy_block")


# ── (4) an unterminated last event still counts ──

def test_unterminated_last_event_reaches_the_tracker(proxy, recorded):
    o = proxy.StreamObserver(t0=0.0, usage_meta={"model": "claude-x"})
    for e in (START, MDELTA):
        o.feed(e)
    o.feed(b'event: message_stop\ndata: {"type":"message_stop"}\n')  # no blank line before EOF
    o.finish()
    assert o.completion == "complete"


# ── (5) the catch-all never writes a second status line ──

def test_send_error_after_headers_only_closes(proxy):
    h = _handler(proxy)
    h.send_response(200)
    h.end_headers()
    before = h.wfile.getvalue()
    h._send_error("internal_error", RuntimeError("late"))
    assert h.wfile.getvalue() == before and h.close_connection is True


# ── (6) more cases ──

def test_chat_with_several_choices_finish_reason_on_a_later_choice(proxy, recorded):
    o = proxy.StreamObserver(t0=0.0, usage_meta={"model": "gpt", "family": "openai"}, openai_chat=True)
    o.feed(b'data: {"choices":[{"index":0,"delta":{"content":"x"},"finish_reason":null},'
           b'{"index":1,"delta":{"content":"y"},"finish_reason":null}]}\n\n')
    # one chunk, both choices: only the second carries the finish_reason (choices[:1] alone would miss it)
    o.feed(b'data: {"choices":[{"index":0,"delta":{},"finish_reason":null},'
           b'{"index":1,"delta":{},"finish_reason":"stop"}]}\n\n')
    o.feed(b"data: [DONE]\n\n")
    o.finish()
    assert o.completion == "complete"


class _OneShot:
    def __init__(self, reply):
        self.reply, self.lsock = reply, socket.socket()
        self.lsock.bind(("127.0.0.1", 0))
        self.lsock.listen(4)
        self.port = self.lsock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        try:
            while True:
                c, _ = self.lsock.accept()
                c.recv(65536)
                c.sendall(self.reply)
                c.close()
        except OSError:
            pass


def test_empty_close_reply_and_a_reused_connection_never_hit_a_closed_socket(proxy, monkeypatch):
    srv = _OneShot(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
    monkeypatch.setattr(proxy, "UPSTREAM_SCHEME", "http")
    monkeypatch.setattr(proxy, "ANTHROPIC_API", f"127.0.0.1:{srv.port}")
    monkeypatch.setattr(proxy, "UPSTREAM_TIMEOUTS", ud.Timeouts(header=2))
    conn = proxy._connect()
    for _ in range(2):  # the second request reconnects on the same HTTPConnection
        conn.request("GET", "/v1/models")
        resp = conn.getresponse()
        proxy._arm_upstream(resp, "idle")
        assert resp.status == 204 and proxy._read_upstream(resp) == b""
        proxy._arm_upstream(resp, "idle")
    srv.lsock.close()


def test_old_core_relays_unchanged_with_null_completion_and_status_based_success(proxy, monkeypatch, recorded):
    monkeypatch.setattr(proxy._core, "CompletionTracker", None, raising=False)
    h = _handler(proxy)
    trace = proxy.TraceRecorder(enabled=False)
    h._relay_stream(_R([START, MDELTA, STOP]), 0.0, trace=trace, usage_meta={"model": "claude-x"})
    sent = h.wfile.getvalue().partition(b"\r\n\r\n")[2]
    assert b"message_stop" in sent and b"message_start" in sent  # bytes relayed as before
    # deep review (2026-11-08) revises D14: with no tracker the completion is unknown and success is the status
    assert recorded[0].get("completion") is None and trace.response_ok is True


@pytest.mark.parametrize("partial", [True, False])
def test_an_interrupted_stream_is_charged_exactly_once(proxy, monkeypatch, partial):
    charges = []
    monkeypatch.setattr(proxy, "_budget_charge", lambda meta, usage: charges.append(dict(usage)))
    monkeypatch.setattr(proxy, "pg_sink", None)
    o = proxy.StreamObserver(t0=0.0, usage_meta={"model": "claude-sonnet-4-5", "request_bytes_sent": 400})
    if partial:
        o.feed(START)
    o.interrupted("eof")
    o.interrupted("eof")
    o.finish()
    assert len(charges) == 1


def test_old_schema_without_completion_columns_still_writes_the_row():
    from context_compiler.metrics.postgres import PostgresSink
    seen = []

    class C:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params):
            seen.append(sql)

        def commit(self):
            pass

    s = PostgresSink.__new__(PostgresSink)
    s._pool = type("P", (), {"connection": lambda self: C()})()
    s._usage_timing = s._usage_completion = False
    s.emit_llm_usage({"model": "m", "input_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0,
                      "output_tokens": 1, "completion": "incomplete", "termination": "eof",
                      "usage_basis": "partial"})
    assert seen and "completion" not in seen[0]


@pytest.mark.skipif(not hasattr(__import__("select"), "poll"), reason="poll() only (Linux/macOS): fd >= 1024")
def test_client_gone_works_above_fd_1024():
    import time
    a, b = socket.socketpair()
    dups = []
    try:
        while True:  # push the fd numbers past select()'s FD_SETSIZE
            d = os.dup(a.fileno())
            dups.append(d)
            if d >= 1100:
                break
        high = socket.socket(fileno=os.dup(a.fileno()))
        assert high.fileno() >= 1024
        assert ingress.client_gone(high) is False  # quiet
        b.shutdown(socket.SHUT_WR)
        time.sleep(0.05)
        assert ingress.client_gone(high) is True  # FIN
        high.close()
    finally:
        for d in dups:
            os.close(d)
        a.close()
        b.close()
