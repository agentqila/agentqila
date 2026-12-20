"""Tests for metrics sink protocol and in-memory sink."""
from __future__ import annotations
import threading
import pytest
from context_compiler.metrics.base import TelemetryPacket, InterceptionMeta, MetricsSink
from context_compiler.metrics.memory import InMemorySink


def test_telemetry_packet_defaults():
    """Packet has sensible defaults and a unique ID."""
    p1 = TelemetryPacket()
    p2 = TelemetryPacket()
    assert p1.packet_id != p2.packet_id
    assert p1.agent_id == "default"
    assert p1.environment == "development"
    assert p1.source_type == "llm_call"
    assert p1.compression_ratio == 1.0
    assert p1.blocked is False


def test_telemetry_packet_custom_fields():
    """Packet accepts all custom fields."""
    p = TelemetryPacket(
        agent_id="bot-1",
        environment="production",
        source_type="tool",
        source_name="web_search",
        input_tokens=5000,
        output_tokens=1200,
        compression_ratio=0.24,
        quality_score=0.97,
        pii_count=2,
        pii_redacted=True,
        blocked=False,
    )
    assert p.agent_id == "bot-1"
    assert p.source_name == "web_search"
    assert p.input_tokens == 5000
    assert p.compression_ratio == 0.24


def test_interception_meta_defaults():
    """InterceptionMeta has correct defaults."""
    m = InterceptionMeta()
    assert m.input_tokens == 0
    assert m.guardrail_passed is True
    assert m.source == ""


def test_in_memory_sink_stores_packets():
    """InMemorySink stores and retrieves packets."""
    sink = InMemorySink()
    assert len(sink.packets) == 0

    sink.emit(TelemetryPacket(source_name="tool_1"))
    sink.emit(TelemetryPacket(source_name="tool_2"))
    assert len(sink.packets) == 2
    assert sink.packets[0].source_name == "tool_1"
    assert sink.packets[1].source_name == "tool_2"


def test_in_memory_sink_clear():
    """InMemorySink.clear() removes all packets."""
    sink = InMemorySink()
    sink.emit(TelemetryPacket())
    sink.emit(TelemetryPacket())
    assert len(sink.packets) == 2
    sink.clear()
    assert len(sink.packets) == 0


def test_in_memory_sink_thread_safety():
    """InMemorySink handles concurrent writes."""
    sink = InMemorySink()
    errors = []

    def writer(n: int) -> None:
        try:
            for i in range(100):
                sink.emit(TelemetryPacket(source_name=f"thread_{n}_{i}"))
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len(sink.packets) == 500


def test_in_memory_sink_packets_returns_copy():
    """packets property returns a copy, not the internal list."""
    sink = InMemorySink()
    sink.emit(TelemetryPacket())
    packets = sink.packets
    packets.clear()
    assert len(sink.packets) == 1  # internal list unchanged


def test_metrics_sink_protocol():
    """Any object with emit/flush/close satisfies MetricsSink protocol."""
    class CustomSink:
        def __init__(self):
            self.count = 0
        def emit(self, packet: TelemetryPacket) -> None:
            self.count += 1
        def flush(self) -> None:
            pass
        def close(self) -> None:
            pass

    sink = CustomSink()
    assert isinstance(sink, MetricsSink)
    sink.emit(TelemetryPacket())
    assert sink.count == 1


def test_flush_and_close_are_noop_for_memory_sink():
    """flush() and close() don't raise on InMemorySink."""
    sink = InMemorySink()
    sink.emit(TelemetryPacket())
    sink.flush()
    sink.close()
    assert len(sink.packets) == 1
