"""On-path cost of governed telemetry stays inside the proxy's p50 < 5 ms added-latency budget (Review Focus 3).
The request thread runs the tool_decisions step (Rust classifier over the request dicts, read in place) and one
queue put; records are built and exported on background threads."""
import socket
import statistics
import time
import uuid

import pytest

from proxy_session import Sink, load_proxy, start
from telemetry_samples import KEY
from context_compiler.otel_config import load_settings
from context_compiler.tool_decisions import DecisionTracker, tool_decisions_step
from context_compiler.trace import TraceRecorder, TraceWriter

pytestmark = pytest.mark.perf


def _retry_once(measure, limit):
    """p50 checks get one retry; the threshold itself never moves."""
    value = measure()
    return value if value < limit else measure()


def _big_body():
    messages = [{"role": "user" if i % 2 == 0 else "assistant",
                 "content": [{"type": "text", "text": f"{i:05} " + "x" * 2043}]} for i in range(1500)]
    messages.append({"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": "Bash",
                                                       "input": {"command": "git status"}} for i in range(20)]})
    messages.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "x" * 2000}
                                                 for i in range(20)]})
    return {"model": "claude-opus-5-5", "tools": [{"name": "Bash"}], "messages": messages}


def test_tool_decisions_step_p50_under_a_millisecond_on_a_3mb_body():
    body, hdrs = _big_body(), [("User-Agent", "claude-cli/2.1.291 (external, cli)")]

    def measure():
        ts = []
        for i in range(220):
            t = TraceRecorder(agent_id="claude-code")
            t.policy = {"client": "claude_code", "provider": "anthropic"}
            tracker = DecisionTracker()  # fresh: every call classifies all 20 results
            t0 = time.perf_counter()
            tool_decisions_step(t, body, None, hdrs, tracker)
            if i >= 20:  # warm-up
                ts.append((time.perf_counter() - t0) * 1000)
            assert len(t.tool_decisions) == 20
        return statistics.median(ts)

    m = _retry_once(measure, 1.0)
    print(f"tool_decisions_step p50 {m:.4f} ms")
    assert m < 1.0


class _Overhead:
    """Exporter wrapper: keeps each request's arrival -> sent-upstream time (AQ's own work on the request thread,
    the `send` mark), then delegates to the real exporter (None: export off)."""

    def __init__(self, inner=None):
        self.inner, self.send_ms = inner, []

    def record(self, trace, rows, usage_row, decisions):
        self.send_ms.append(trace.marks().get("send"))
        if self.inner is not None:
            self.inner.record(trace, rows, usage_row, decisions)


@pytest.fixture(scope="module")
def proxy():
    return load_proxy("cc_proxy_telemetry_perf_test")


def _overhead_p50(proxy, monkeypatch, inner, n=120):
    """p50 of AQ's own request-thread time over n proxied requests (the first 20 are warm-up). Round trips are not
    compared: the fake upstream's jitter on Windows is larger than the effect measured."""
    exp = _Overhead(inner)
    s = start(proxy, monkeypatch, TraceWriter(Sink(), exporter=exp))
    body = {"model": "claude-opus-5-5", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
    try:
        for _ in range(n):
            assert s.post(body, headers={"x-claude-code-session-id": str(uuid.uuid4())})[0] == 200
        assert s.settle(n)
    finally:
        s.close()
    return statistics.median([m for m in exp.send_ms[20:] if m is not None])


def test_proxy_latency_with_export_on(proxy, monkeypatch):  # Review Focus 3
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    from context_compiler.otel import OtelExporter
    hole = socket.socket()
    hole.bind(("localhost", 0))
    hole.listen(64)  # a backend that never answers
    host, port = hole.getsockname()[:2]
    exp = OtelExporter(load_settings({"enabled": True, "level": "debug", "endpoint": f"http://{host}:{port}"}, {}),
                       key=KEY)
    seen = {}
    try:
        def measure():
            off = _overhead_p50(proxy, monkeypatch, None)
            on = _overhead_p50(proxy, monkeypatch, exp)
            seen.update(off=off, on=on)
            assert on < 5.0, on  # the whole added-latency budget
            return on - off

        delta = _retry_once(measure, 1.0)
        print(f"send mark p50: off {seen['off']:.3f} ms, on {seen['on']:.3f} ms, delta {delta:.3f} ms")
        assert delta < 1.0
    finally:
        exp.shutdown(2.0)
        hole.close()
