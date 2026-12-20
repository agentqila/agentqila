"""Tests for BroadcastSink.emit_span — the real-time dashboard gap fix.

Before this, ContextInterceptor._emit_span_start/_emit_span_summary wrote
span data straight to each underlying sink (bypassing BroadcastSink.emit's
listener notification entirely, since BroadcastSink had no emit_span of its
own), so a brand-new conversation/run never triggered a live SSE push — only
its first content packet did, moments later. BroadcastSink.emit_span closes
that gap with its own listener list, separate from emit's (TelemetryPacket)
listeners, since a span event is a plain dict, not a TelemetryPacket.
"""
from context_compiler.metrics.broadcast import BroadcastSink, DashboardPusher


class _FakeSink:
    def __init__(self):
        self.packets = []
        self.spans = []

    def emit(self, packet):
        self.packets.append(packet)

    def emit_span(self, span_data):
        self.spans.append(span_data)


def test_emit_span_writes_to_underlying_sinks():
    sink = _FakeSink()
    broadcast = BroadcastSink(sinks=[sink])
    span = {"span_id": "s1", "kind": "conversation", "is_start": True}

    broadcast.emit_span(span)

    assert sink.spans == [span]


def test_emit_span_notifies_span_listeners_not_packet_listeners():
    sink = _FakeSink()
    broadcast = BroadcastSink(sinks=[sink])
    packet_calls = []
    span_calls = []
    broadcast.add_listener(lambda p: packet_calls.append(p))
    broadcast.add_span_listener(lambda s: span_calls.append(s))

    span = {"span_id": "s1", "kind": "run", "is_start": True}
    broadcast.emit_span(span)

    assert span_calls == [span]
    assert packet_calls == []  # span events must not leak into packet listeners


def test_emit_still_notifies_only_packet_listeners():
    sink = _FakeSink()
    broadcast = BroadcastSink(sinks=[sink])
    packet_calls = []
    span_calls = []
    broadcast.add_listener(lambda p: packet_calls.append(p))
    broadcast.add_span_listener(lambda s: span_calls.append(s))

    broadcast.emit("fake-packet")

    assert packet_calls == ["fake-packet"]
    assert span_calls == []


def test_span_listener_exception_does_not_break_sink_write():
    sink = _FakeSink()
    broadcast = BroadcastSink(sinks=[sink])
    broadcast.add_span_listener(lambda s: (_ for _ in ()).throw(RuntimeError("boom")))

    broadcast.emit_span({"span_id": "s1"})  # must not raise

    assert sink.spans == [{"span_id": "s1"}]


def test_remove_span_listener():
    broadcast = BroadcastSink()
    calls = []
    cb = lambda s: calls.append(s)
    broadcast.add_span_listener(cb)
    broadcast.remove_span_listener(cb)

    broadcast.emit_span({"span_id": "s1"})

    assert calls == []


def test_dashboard_pusher_push_span_does_not_require_telemetry_packet_shape(monkeypatch):
    # push() needs packet.packet_id etc (TelemetryPacket); push_span() must
    # accept a raw dict without raising, since spans are plain dicts.
    pusher = DashboardPusher("http://dash.example:8741")
    sent = []
    monkeypatch.setattr(pusher, "_send", lambda batch: sent.extend(batch))

    pusher.push_span({"span_id": "s1", "kind": "conversation"})

    import time
    deadline = time.time() + 3
    while not sent and time.time() < deadline:  # _send runs on the worker thread
        time.sleep(0.01)
    assert sent == [{"span_id": "s1", "kind": "conversation"}]
