"""Deep review of proxy-hardening (2026-11-08)."""
import http.client
import importlib.util
import io
import json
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
        spec = importlib.util.spec_from_file_location("cc_proxy_deep_review_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


def _handler(proxy, raw):
    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    h.rfile, h.wfile = io.BytesIO(raw), io.BytesIO()
    h.client_address, h.connection, h.server = ("127.0.0.1", 1), None, None
    h.close_connection = False
    h._ckpt_wt, h._seen_status, h._seen_model = None, 0, ""
    return h


# ── MUST-FIX: a keep-alive request never inherits the previous request's status ──

@pytest.mark.parametrize("verb", ["GET", "DELETE"])
def test_a_failed_get_or_delete_after_a_200_still_gets_a_502(proxy, monkeypatch, verb):
    monkeypatch.setattr(proxy, "_connect", lambda: (_ for _ in ()).throw(ConnectionRefusedError(10061, "refused")))
    monkeypatch.setattr(proxy.CCProxyHandler, "_refuse_unsupported_upstream", lambda self: False)
    monkeypatch.setattr(proxy.CCProxyHandler, "_refuse_misconfigured", lambda self: False)
    monkeypatch.setattr(proxy.CCProxyHandler, "_identify", lambda self, trace, path: (None, None))
    h = _handler(proxy, f"{verb} /v1/files/file_1 HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
    h._seen_status = 200  # the POST before it on this connection was answered 200
    h._cc_request_id = "previous"
    h.handle_one_request()
    head, _, body = h.wfile.getvalue().partition(b"\r\n\r\n")
    assert head.split(b" ", 2)[1] == b"502"
    err = json.loads(body)["error"]
    assert err["code"] == "upstream_unreachable" and err["request_id"] != "previous"


# ── (3)/(4) completion only for a real event stream; an old core is status-based ──

START = (b'event: message_start\ndata: {"type":"message_start","message":{"id":"m","model":"claude-x",'
         b'"usage":{"input_tokens":5,"output_tokens":1}}}\n\n')
STOP = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'


class _R:
    status = 200
    length = None  # http.client.HTTPResponse.length: no Content-Length left to read

    def __init__(self, chunks, ctype):
        self.chunks, self.ctype = list(chunks), ctype

    def getheaders(self):
        return [("Content-Type", self.ctype)]

    def read1(self, n):
        return self.chunks.pop(0) if self.chunks else b""

    def close(self):
        pass


def _relay(proxy, response):
    h = _handler(proxy, b"")
    h.headers, h.path = http.client.HTTPMessage(), "/v1/responses"
    h.request_version, h.requestline, h.command = "HTTP/1.1", "POST /v1/responses HTTP/1.1", "POST"
    trace = proxy.TraceRecorder(enabled=False)
    meta = {"model": "m"}
    h._relay_stream(response, 0.0, trace=trace, usage_meta=meta, responses=True)
    return trace, meta


def test_a_json_reply_to_a_stream_request_is_not_an_incomplete_stream(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "_record_llm_usage", lambda *a, **k: None)
    trace, meta = _relay(proxy, _R([b'{"id":"resp_1","status":"completed","output":[]}'], "application/json"))
    assert meta.get("completion") is None  # unknown, never incomplete/eof
    assert trace.response_ok is True  # status-based for a non-SSE body


def test_an_old_core_is_status_based(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "_record_llm_usage", lambda *a, **k: None)
    monkeypatch.setattr(proxy._core, "CompletionTracker", None, raising=False)
    h = _handler(proxy, b"")
    h.headers, h.path = http.client.HTTPMessage(), "/v1/messages"
    h.request_version, h.requestline, h.command = "HTTP/1.1", "POST /v1/messages HTTP/1.1", "POST"
    trace = proxy.TraceRecorder(enabled=False)
    h._relay_stream(_R([START, STOP], "text/event-stream"), 0.0, trace=trace, usage_meta={"model": "m"})
    assert trace.response_ok is True  # the live success view must not read 100 % failed on an old core


# ── (7) the final tail write classifies a client reset ──

def test_a_reset_on_the_final_tail_is_a_client_disconnect(proxy, monkeypatch):
    seen = []
    monkeypatch.setattr(proxy, "_record_llm_usage", lambda meta, usage, trace=None, estimated=False: seen.append(meta))
    monkeypatch.setattr(proxy.StreamObserver, "finish", lambda self: (_ for _ in ()).throw(AssertionError()) if False
                        else b"tail")

    class W(io.BytesIO):
        def write(self, b):
            if b == b"tail":
                raise ConnectionResetError()
            return super().write(b)

    h = _handler(proxy, b"")
    h.wfile = W()
    h.headers, h.path = http.client.HTTPMessage(), "/v1/messages"
    h.request_version, h.requestline, h.command = "HTTP/1.1", "POST /v1/messages HTTP/1.1", "POST"
    trace = proxy.TraceRecorder(enabled=False)
    h._relay_stream(_R([START], "text/event-stream"), 0.0, trace=trace, usage_meta={"model": "m"})
    assert trace.timing_flags.get("client_gone") is True


# ── (5) reliability: stream failures bucketed with the requests, never more failures than requests ──

def test_stream_failures_are_bucketed_by_the_forward_step_and_clamped():
    from context_compiler.dashboard import series
    sql = series._STREAM_FAIL_SQL
    assert "cc_trace_steps f" in sql.split("FROM", 1)[1].split("WHERE", 1)[0]  # the forward step is the outer row
    rows = [(1000, 2, 1, 0)]  # bucket, requests, failed, rate_limited

    class Src:
        def errors(self, since, unit):
            return rows

    class Conn:
        def execute(self, *a, **k):
            class R:
                def fetchall(self_inner):
                    return [(1000, 5)]  # more stream failures than the bucket has requests
            return R()

        def rollback(self):
            pass

    class Pool:
        def connection(self):
            class CM:
                def __enter__(self_inner):
                    return Conn()

                def __exit__(self_inner, *a):
                    return False
            return CM()

    out = series.series(Pool(), "errors", "24h", src=Src())
    pt = out["points"][0]
    assert pt["failed"] <= pt["requests"] and pt["value"] <= 100.0
