"""Tests for the stub provider (run: python -m pytest benchmarks/proxy_load/test_stub_upstream.py)."""
import json
import threading
import http.client

import stub_upstream as su


def _serve(**kw):
    srv, stats = su.build(**kw)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, stats


def _post(port, path, body, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("POST", path, json.dumps(body), {"Content-Type": "application/json", **(headers or {})})
    r = c.getresponse()
    return r.status, r.read()


def test_anthropic_non_streaming():
    srv, st = _serve(latency_ms=1)
    try:
        s, b = _post(srv.server_address[1], "/v1/messages", {"model": "m", "messages": []})
        o = json.loads(b)
        assert s == 200 and o["type"] == "message" and o["content"][0]["text"] and o["usage"]["output_tokens"] > 0
    finally:
        srv.shutdown(); srv.server_close()


def test_openai_non_streaming_reply_size():
    srv, st = _serve(latency_ms=1)
    try:
        s, b = _post(srv.server_address[1], "/v1/chat/completions", {"model": "m"}, {"x-stub-reply-bytes": "5000"})
        o = json.loads(b)
        assert len(o["choices"][0]["message"]["content"]) == 5000
    finally:
        srv.shutdown(); srv.server_close()


def test_anthropic_stream_events():
    srv, st = _serve(latency_ms=1, stream_ms=10)
    try:
        s, b = _post(srv.server_address[1], "/v1/messages", {"stream": True})
        assert s == 200 and b"event: message_start" in b and b"event: message_stop" in b and b"text_delta" in b
    finally:
        srv.shutdown(); srv.server_close()


def test_openai_stream_done_and_stats():
    srv, st = _serve(latency_ms=1, stream_ms=10)
    try:
        s, b = _post(srv.server_address[1], "/v1/chat/completions", {"stream": True, "pad": "x" * 1000})
        assert b.rstrip().endswith(b"data: [DONE]")
        snap = st.snapshot()
        assert snap["requests"] == 1 and snap["body_bytes_max"] > 1000
    finally:
        srv.shutdown(); srv.server_close()


def test_latency_is_applied():
    import time
    srv, st = _serve(latency_ms=150)
    try:
        t = time.perf_counter()
        _post(srv.server_address[1], "/v1/messages", {})
        assert time.perf_counter() - t >= 0.14
    finally:
        srv.shutdown(); srv.server_close()
