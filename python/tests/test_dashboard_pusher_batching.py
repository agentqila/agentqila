"""DashboardPusher batching + /api/push batch handling.

Regression for the dashboard UI flood: the pusher used to start one thread
and one POST per packet/span (hundreds per proxied request), each becoming
its own SSE message. It must now batch through one worker thread into at
most one POST per flush interval, never block the caller, and stay bounded.
"""
from __future__ import annotations

import json
import math
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from context_compiler.metrics.broadcast import DashboardPusher, _resolve_dashboard_url

LOOPBACK = ".".join(["127", "0", "0", "1"])


def _packet(i: int):
    return SimpleNamespace(
        packet_id=str(i), agent_id="a", source_type="tool", source_name="Bash",
        input_tokens=10, output_tokens=5, compression_ratio=0.5, quality_score=1.0,
        latency_ms=0.1, pii_count=0, blocked=False, timestamp=time.time(),
    )


class _FakeDashboard:
    """Minimal /api/push receiver on the IPv4 loopback (daemon thread)."""

    def __init__(self):
        self.posts: list = []
        lock = threading.Lock()
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with lock:
                    outer.posts.append(body)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer((LOOPBACK, 0), H)
        self.server.timeout = 2
        self.url = f"http://{LOOPBACK}:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def events(self):
        out = []
        for p in list(self.posts):
            out.extend(p if isinstance(p, list) else [p])
        return out

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake():
    f = _FakeDashboard()
    yield f
    f.close()


def _wait(pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def test_batches_many_packets_into_few_posts(fake):
    pusher = DashboardPusher(fake.url, flush_interval=0.5, timeout=2)
    t0 = time.monotonic()
    n = 1000
    for i in range(n):
        pusher.push(_packet(i))
        if i % 100 == 0:
            time.sleep(0.03)  # spread over ~0.3 s like a real burst
    assert _wait(lambda: len(fake.events()) == n, timeout=10)
    elapsed = time.monotonic() - t0
    assert [e["packet_id"] for e in fake.events()] == [str(i) for i in range(n)]
    assert all(isinstance(p, list) for p in fake.posts)
    assert len(fake.posts) <= math.ceil(elapsed / 0.5) + 1
    pusher.close()


def test_spans_and_packets_share_batches(fake):
    pusher = DashboardPusher(fake.url, flush_interval=0.5, timeout=2)
    pusher.push_span({"span_id": "s1", "is_start": True})
    for i in range(5):
        pusher.push(_packet(i))
    assert _wait(lambda: len(fake.events()) == 6)
    assert fake.events()[0] == {"span_id": "s1", "is_start": True}
    assert len(fake.posts) <= 2
    pusher.close()


def _dead_port() -> int:
    s = socket.socket()
    s.bind((LOOPBACK, 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_never_blocks_or_raises_when_dashboard_down():
    pusher = DashboardPusher(f"http://{LOOPBACK}:{_dead_port()}", flush_interval=0.05, timeout=0.2)
    t0 = time.monotonic()
    for i in range(2000):
        pusher.push(_packet(i))
        pusher.push_span({"span_id": str(i)})
    assert time.monotonic() - t0 < 1.0
    pusher.push(object())  # malformed packet: swallowed, never raises
    pusher.close()


def test_never_blocks_when_send_hangs(monkeypatch):
    pusher = DashboardPusher(f"http://{LOOPBACK}:1", flush_interval=0.0, max_queue=50)
    release = threading.Event()
    monkeypatch.setattr(pusher, "_send", lambda batch: release.wait(5))
    t0 = time.monotonic()
    for i in range(5000):
        pusher.push_span({"i": i})
    assert time.monotonic() - t0 < 1.0
    assert len(pusher._queue) <= 50
    release.set()
    pusher.close()


def test_queue_bound_drops_oldest(monkeypatch):
    pusher = DashboardPusher(f"http://{LOOPBACK}:1", max_queue=10, flush_interval=0.0)
    gate = threading.Event()
    sent = []

    def slow_send(batch):
        gate.wait(5)
        sent.extend(batch)

    monkeypatch.setattr(pusher, "_send", slow_send)
    pusher.push_span({"i": -1})  # taken by the worker, which then blocks
    assert _wait(lambda: pusher._inflight)
    for i in range(100):
        pusher.push_span({"i": i})
    assert len(pusher._queue) == 10
    assert pusher.dropped == 90
    gate.set()
    assert _wait(lambda: len(sent) == 11)
    assert [e["i"] for e in sent] == [-1] + list(range(90, 100))  # newest kept
    pusher.close()


def test_single_worker_thread(monkeypatch):
    pusher = DashboardPusher(f"http://{LOOPBACK}:1", flush_interval=0.05)
    monkeypatch.setattr(pusher, "_send", lambda batch: None)
    before = threading.active_count()
    for i in range(500):
        pusher.push_span({"i": i})
    assert threading.active_count() - before <= 1
    pusher.close()


def test_default_url_is_ipv4_loopback_and_env_override(monkeypatch):
    monkeypatch.delenv("CC_DASHBOARD_URL", raising=False)
    assert _resolve_dashboard_url(None) == f"http://{LOOPBACK}:8741"
    assert DashboardPusher()._url == f"http://{LOOPBACK}:8741/api/push"
    # "localhost" is rewritten (Windows resolves it to ::1 first -> ~2 s stall)
    assert _resolve_dashboard_url("http://localhost:8741/") == f"http://{LOOPBACK}:8741"
    monkeypatch.setenv("CC_DASHBOARD_URL", "http://dash.example:9000")
    assert DashboardPusher()._url == "http://dash.example:9000/api/push"
    assert DashboardPusher("http://other.example:1")._url == "http://other.example:1/api/push"


# ── /api/push ─────────────────────────────────────────────────────

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def app(monkeypatch):
    from context_compiler.dashboard import server
    monkeypatch.setattr(server, "_get_db", lambda dsn: None)
    return server.create_app("")


def _drain(app):
    q = app.state.sse_manager.subscribe()
    return q


def test_push_single_object_broadcast_unchanged(app):
    q = _drain(app)
    with TestClient(app, base_url="http://127.0.0.1:8741", client=("127.0.0.1", 50000)) as c:  # local: no token
        r = c.post("/api/push", json={"packet_id": "p1", "type": "ab_event"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert q.get_nowait() == {"packet_id": "p1", "type": "ab_event"}
    assert q.empty()


def test_push_list_broadcast_as_one_batch_message(app):
    q = _drain(app)
    events = [{"packet_id": str(i)} for i in range(250)]
    with TestClient(app, base_url="http://127.0.0.1:8741", client=("127.0.0.1", 50000)) as c:  # local: no token
        r = c.post("/api/push", json=events)
    assert r.status_code == 200 and r.json()["events"] == 250
    msg = q.get_nowait()
    assert msg == {"type": "batch", "events": events}
    assert q.empty()


def test_push_empty_list_and_bad_body(app):
    q = _drain(app)
    with TestClient(app, base_url="http://127.0.0.1:8741", client=("127.0.0.1", 50000)) as c:  # local: no token
        assert c.post("/api/push", json=[]).json()["events"] == 0
        assert c.post("/api/push", json=[1, "x"]).json()["events"] == 0
        assert c.post("/api/push", json=42).status_code == 400
    assert q.empty()
