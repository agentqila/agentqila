"""Proxy hardening Task 8 (plan D5, D10, D14, H5, H7): stream completion recorded apart from the HTTP status;
incomplete streams keep a partial usage row."""
import importlib.util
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
        spec = importlib.util.spec_from_file_location("cc_proxy_completion_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


def ev(name, obj):
    return f"event: {name}\ndata: {json.dumps(obj)}\n\n".encode()


START = ev("message_start", {"type": "message_start", "message": {"id": "m", "model": "claude-x", "usage": {
    "input_tokens": 40301, "output_tokens": 1}}})
DELTA = ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                   "delta": {"type": "text_delta", "text": "hi"}})
BLOCK = ev("content_block_start", {"type": "content_block_start", "index": 0,
                                   "content_block": {"type": "text", "text": ""}})
MDELTA = ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                              "usage": {"output_tokens": 9}})
STOP = ev("message_stop", {"type": "message_stop"})


@pytest.fixture
def recorded(proxy, monkeypatch):
    rows = []
    monkeypatch.setattr(proxy, "_record_llm_usage",
                        lambda meta, usage, trace=None, estimated=False: rows.append((dict(meta), dict(usage))))
    return rows


def _obs(proxy, **kw):
    return proxy.StreamObserver(t0=0.0, usage_meta={"model": "claude-x", "request_id": "r"}, **kw)


def test_complete_anthropic_stream(proxy, recorded):
    o = _obs(proxy)
    for e in (START, BLOCK, DELTA, MDELTA, STOP):
        o.feed(e)
    o.finish()
    meta, _ = recorded[0]
    assert (meta["completion"], meta["termination"], meta["usage_basis"]) == ("complete", "terminal_event", "measured")
    assert o.completion == "complete"


def test_eof_before_message_stop_is_incomplete(proxy, recorded):
    o = _obs(proxy)
    for e in (START, BLOCK, DELTA):
        o.feed(e)
    o.finish()
    meta, usage = recorded[0]
    assert (meta["completion"], meta["termination"], meta["usage_basis"]) == ("incomplete", "eof", "partial")
    assert usage["input_tokens"] == 40301


@pytest.mark.parametrize("reason,completion", [("idle_timeout", "incomplete"), ("deadline", "incomplete"),
                                                ("client_disconnect", "client_gone")])
def test_interrupted_stream_writes_a_partial_row(proxy, recorded, reason, completion):
    o = _obs(proxy)
    o.feed(START)
    o.interrupted(reason)
    assert len(recorded) == 1  # D10: an incomplete Anthropic stream keeps a row
    meta, usage = recorded[0]
    assert (meta["completion"], meta["termination"], meta["usage_basis"]) == (completion, reason, "partial")
    assert usage["input_tokens"] == 40301


def test_terminal_event_before_a_disconnect_stays_complete(proxy, recorded):
    o = _obs(proxy)
    for e in (START, MDELTA, STOP):
        o.feed(e)
    o.interrupted("client_disconnect")
    assert recorded[0][0]["completion"] == "complete"


def test_old_core_records_null_and_never_success(proxy, recorded, monkeypatch):
    monkeypatch.setattr(proxy._core, "CompletionTracker", None, raising=False)
    o = _obs(proxy)
    for e in (START, MDELTA, STOP):
        o.feed(e)
    o.finish()
    meta, _ = recorded[0]
    assert meta.get("completion") is None and o.completion is None


def test_chat_done_after_finish_reason(proxy, recorded):
    o = proxy.StreamObserver(t0=0.0, usage_meta={"model": "gpt", "family": "openai"}, openai_chat=True)
    o.feed(b'data: {"choices":[{"index":0,"delta":{"content":"x"},"finish_reason":null}]}\n\n')
    o.feed(b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],'
           b'"usage":{"prompt_tokens":3,"completion_tokens":1}}\n\n')
    o.feed(b"data: [DONE]\n\n")
    o.finish()
    assert o.completion == "complete"


def test_stream_response_ok_comes_from_completion(proxy, monkeypatch):
    import http.client
    import io
    monkeypatch.setattr(proxy, "_record_llm_usage", lambda *a, **k: None)

    class R:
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

    for events, ok in (((START, MDELTA, STOP), True), ((START, DELTA), False)):
        h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
        h.wfile, h.rfile, h.headers, h.path = io.BytesIO(), io.BytesIO(), http.client.HTTPMessage(), "/v1/messages"
        h.client_address, h.connection = ("127.0.0.1", 1), None
        h.request_version, h.requestline, h.command = "HTTP/1.1", "POST /v1/messages HTTP/1.1", "POST"
        h.close_connection, h._ckpt_wt, h._seen_status, h._seen_model = False, None, 0, ""
        trace = proxy.TraceRecorder(enabled=False)
        h._relay_stream(R(events), 0.0, trace=trace, usage_meta={"model": "claude-x"})
        assert trace.response_ok is ok


def test_status_has_a_completion_section(proxy):
    assert proxy._completion_status()["tracker"] is True


def test_upstream_reset_is_eof_not_failed(proxy, recorded):
    """H7: an upstream that resets before the terminal event: completion incomplete, termination eof."""
    import http.client
    import io

    class R:
        status = 200
        length = None  # http.client.HTTPResponse.length: no Content-Length left to read

        def __init__(self):
            self.n = 0

        def getheaders(self):
            return [("Content-Type", "text/event-stream")]

        def read1(self, n):
            self.n += 1
            if self.n == 1:
                return START
            raise ConnectionResetError(10054, "reset")

        def close(self):
            pass

    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    h.wfile, h.rfile, h.headers, h.path = io.BytesIO(), io.BytesIO(), http.client.HTTPMessage(), "/v1/messages"
    h.client_address, h.connection = ("127.0.0.1", 1), None
    h.request_version, h.requestline, h.command = "HTTP/1.1", "POST /v1/messages HTTP/1.1", "POST"
    h.close_connection, h._ckpt_wt, h._seen_status, h._seen_model = False, None, 0, ""
    h._relay_stream(R(), 0.0, trace=proxy.TraceRecorder(enabled=False), usage_meta={"model": "claude-x"})
    meta, usage = recorded[0]
    assert (meta["completion"], meta["termination"], meta["usage_basis"]) == ("incomplete", "eof", "partial")


@pytest.mark.parametrize("chat", [False, True])
def test_incomplete_stream_without_usage_keeps_an_estimated_row(proxy, monkeypatch, chat):
    rows = []
    monkeypatch.setattr(proxy, "_record_llm_usage",
                        lambda meta, usage, trace=None, estimated=False: rows.append((dict(meta), dict(usage),
                                                                                       estimated)))
    o = proxy.StreamObserver(t0=0.0, usage_meta={"model": "m", "request_bytes_sent": 400,
                                                 "family": "openai" if chat else "anthropic"}, openai_chat=chat)
    o.interrupted("eof")
    assert len(rows) == 1
    meta, usage, estimated = rows[0]
    assert estimated is True and meta["usage_basis"] == "estimated" and meta["completion"] == "incomplete"
    assert (usage.get("prompt_tokens") if chat else usage.get("input_tokens")) == 100


def test_responses_estimate_says_estimated(proxy, monkeypatch):
    rows = []
    monkeypatch.setattr(proxy, "_record_llm_usage",
                        lambda meta, usage, trace=None, estimated=False: rows.append(dict(meta)))
    o = proxy.StreamObserver(t0=0.0, usage_meta={"model": "m", "family": "openai_responses"}, responses=True)
    o.interrupted("eof")
    assert rows[0]["usage_basis"] == "estimated"
