"""Operations audit finding 11 and the connection-handling findings: a stopping proxy tells the SSE streams it is
cutting (instead of dropping them silently), the in-flight wait is CC_DRAIN_INFLIGHT_S, the listen backlog is raised."""
import http.client
import io
import json
import threading
import time

import pytest

import proxy_session as ps
from context_compiler import proxy_drain as pd
from context_compiler.trace import TraceWriter

BODY = {"model": "claude-opus-5-5", "max_tokens": 16, "stream": True,
        "messages": [{"role": "user", "content": "hi"}]}


class _W(io.BytesIO):
    def flush(self):
        pass


def test_the_event_matches_each_route_familys_error_shape():
    a = pd.shutdown_event("anthropic")
    assert a.startswith(b"event: error\ndata: ") and a.endswith(b"\n\n")
    assert json.loads(a.split(b"data: ")[1])["error"]["type"] == "api_error"
    assert json.loads(pd.shutdown_event("openai")[len(b"data: "):])["error"]["code"] == pd.CODE
    assert json.loads(pd.shutdown_event("responses").split(b"data: ")[1])["code"] == pd.CODE
    assert json.loads(pd.shutdown_event("gemini")[len(b"data: "):])["error"]["status"] == "UNAVAILABLE"
    for fam in ("anthropic", "openai", "responses", "gemini", "x"):
        assert b"AgentQila" in pd.shutdown_event(fam)


def test_end_all_tells_once_and_the_relay_then_stops_writing():
    book, w = pd.StreamBook(), _W()
    s = book.open(w, "anthropic")
    s.write(b"event: ping\ndata: {}\n\n")
    assert book.count == 1 and book.end_all() == 1 and book.end_all() == 0
    out = w.getvalue()
    assert out.startswith(b"event: ping") and out.count(b"event: error") == 1
    with pytest.raises(pd.ProxyGoingAway):
        s.write(b"more")
    assert w.getvalue() == out  # nothing after the error event
    book.close(s)
    assert book.count == 0


def test_a_stream_whose_client_is_not_reading_is_skipped_not_waited_for():
    book, w = pd.StreamBook(), _W()
    s = book.open(w, "openai")
    s.lock.acquire()  # the relay is blocked in a write
    try:
        t0 = time.monotonic()
        assert book.end_all(lock_timeout=0.1) == 0
        assert time.monotonic() - t0 < 2
    finally:
        s.lock.release()


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_drain_test")


@pytest.fixture
def live(proxy, monkeypatch):
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    yield s
    s.close()


def test_an_open_stream_gets_the_error_event_when_the_proxy_stops(live, proxy):
    gate = threading.Event()
    ps.Upstream.hold.append(gate)
    c = http.client.HTTPConnection(*live.addr, timeout=20)
    try:
        c.request("POST", "/v1/messages", body=json.dumps(BODY).encode(), headers={
            "Content-Type": "application/json", "anthropic-version": "2023-06-01", "User-Agent": ps.UA})
        r = c.getresponse()
        assert r.status == 200
        deadline = time.monotonic() + 10
        while proxy.STREAMS.count < 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert proxy.STREAMS.count == 1
        assert proxy._tell_streams() == 1
        gate.set()
        rest = r.read()
        assert rest.count(b"event: error") == 1 and b"shutting down" in rest
        assert rest.rstrip().endswith(b"}")
        assert b"message_stop" not in rest.split(b"event: error")[1]
    finally:
        gate.set()
        c.close()
    deadline = time.monotonic() + 5
    while proxy.STREAMS.count and time.monotonic() < deadline:
        time.sleep(0.02)
    assert proxy.STREAMS.count == 0


def test_the_inflight_wait_follows_cc_drain_inflight_s(proxy, monkeypatch):
    monkeypatch.setenv("CC_DRAIN_INFLIGHT_S", "0.3")
    proxy.INFLIGHT.enter()
    try:
        t0 = time.monotonic()
        assert proxy._finish_inflight() is False  # a request is still in flight after the wait
        assert 0.25 <= time.monotonic() - t0 < 3
    finally:
        proxy.INFLIGHT.leave()
    assert proxy._finish_inflight() is True


def test_listen_backlog_default_env_and_clamp(proxy):
    assert proxy.listen_backlog({}) == 128
    assert proxy.listen_backlog({"CC_PROXY_LISTEN_BACKLOG": "512"}) == 512
    assert proxy.listen_backlog({"CC_PROXY_LISTEN_BACKLOG": "0"}) == 1
    assert proxy.listen_backlog({"CC_PROXY_LISTEN_BACKLOG": "999999"}) == 4096
    assert proxy.listen_backlog({"CC_PROXY_LISTEN_BACKLOG": "lots"}) == 128
    assert proxy.ProxyServer.request_queue_size >= 128
