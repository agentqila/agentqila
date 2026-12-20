"""The span SDK (Confident AI parity, Task 16): nested parents, exception status, arguments off by default, async,
batching and the OTLP JSON it emits through the core's own mapper."""
from __future__ import annotations

import asyncio
import json

import pytest

from context_compiler import span_ingest, tracing


@pytest.fixture(autouse=True)
def sink(monkeypatch):
    sent: list = []
    monkeypatch.setattr(tracing, "_send", lambda body, timeout: sent.append(json.loads(body)) or True)
    with tracing._lock:
        tracing._buffer.clear()
    yield sent
    with tracing._lock:
        tracing._buffer.clear()


def _spans(sent):
    return [s for doc in sent for rs in doc["resourceSpans"] for ss in rs["scopeSpans"] for s in ss["spans"]]


def test_trace_step_nested_parents(sink):
    @tracing.trace_step("inner")
    def inner():
        return 1

    @tracing.trace_step("outer")
    def outer():
        return inner()

    assert outer() == 1
    assert tracing.flush() == 2
    by = {s["name"]: s for s in _spans(sink)}
    assert by["inner"]["parentSpanId"] == by["outer"]["spanId"]
    assert "parentSpanId" not in by["outer"] and by["inner"]["traceId"] == by["outer"]["traceId"]


def test_trace_step_records_exception_status(sink):
    @tracing.trace_step()
    def boom():
        raise ValueError("SECRET_MARKER_7f3a")

    with pytest.raises(ValueError):
        boom()
    tracing.flush()
    (span,) = _spans(sink)
    assert span["status"] == {"code": 2} and span["name"].endswith("boom")
    assert "SECRET_MARKER_7f3a" not in json.dumps(sink)  # the type name only
    assert span["events"][0]["attributes"][0]["value"]["stringValue"] == "ValueError"


def test_capture_args_off_by_default(sink):
    @tracing.trace_step("f")
    def f(user, n=3):
        return n

    @tracing.trace_step("g", capture_args=True)
    def g(user):
        return user

    f("SECRET_MARKER_7f3a")
    g("alice")
    tracing.flush()
    by = {s["name"]: s for s in _spans(sink)}
    assert by["f"]["attributes"] == []
    assert {"key": "app.arg.user", "value": {"stringValue": "alice"}} in by["g"]["attributes"]


def test_async_function_supported(sink):
    @tracing.trace_step("child")
    async def child():
        await asyncio.sleep(0)
        return 2

    @tracing.trace_step("parent")
    async def parent():
        return await child()

    assert asyncio.run(parent()) == 2
    tracing.flush()
    by = {s["name"]: s for s in _spans(sink)}
    assert by["child"]["parentSpanId"] == by["parent"]["spanId"]


def test_kind_is_a_fixed_set():
    with pytest.raises(ValueError):
        tracing.trace_step(kind="other")


def test_flush_batches_and_requeues_on_failure(monkeypatch, sink):
    @tracing.trace_step("s")
    def s():
        pass

    for _ in range(3):
        s()
    monkeypatch.setattr(tracing, "_send", lambda body, timeout: False)
    assert tracing.flush() == 0 and len(tracing._buffer) == 3  # kept for the next flush
    monkeypatch.setattr(tracing, "_send", lambda body, timeout: sink.append(json.loads(body)) or True)
    assert tracing.flush() == 3 and not tracing._buffer


def test_emitted_json_maps_through_the_core(sink):
    @tracing.trace_step("ext", kind="llm_ext")
    def ext():
        pass

    @tracing.trace_step("plain")
    def plain():
        ext()

    plain()
    tracing.flush()
    out = span_ingest.map_body("w1", json.dumps(sink[0]).encode(), False)
    assert {r["decision"]: r["component"] for r in out["rows"]} == {"plain": "app", "ext": "llm_ext"}
    assert out["rejected"] == 0
