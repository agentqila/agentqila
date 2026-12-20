"""Tests for BreakpointManager — dev mode pause/resume and prod mode auto-act."""
from __future__ import annotations
import threading
import time
import pytest
from context_compiler.breakpoints import (
    BreakpointCondition,
    BreakpointHit,
    BreakpointManager,
    BreakpointResolution,
)
from context_compiler.metrics.base import TelemetryPacket, InterceptionMeta


def _make_packet(**kwargs) -> TelemetryPacket:
    defaults = dict(agent_id="test", source_type="tool", source_name="t")
    defaults.update(kwargs)
    return TelemetryPacket(**defaults)


def _make_meta(**kwargs) -> InterceptionMeta:
    defaults = dict(source="tool", name="t")
    defaults.update(kwargs)
    return InterceptionMeta(**defaults)


def test_check_pii_condition_triggers():
    mgr = BreakpointManager()
    mgr.add_condition(BreakpointCondition(name="pii-break", trigger="pii_detected"))
    packet = _make_packet(pii_count=2)
    meta = _make_meta(pii_detected=2)
    hit = mgr.check(packet, meta)
    assert hit is not None
    assert hit.condition.name == "pii-break"


def test_check_pii_condition_no_trigger():
    mgr = BreakpointManager()
    mgr.add_condition(BreakpointCondition(name="pii-break", trigger="pii_detected"))
    packet = _make_packet(pii_count=0)
    meta = _make_meta(pii_detected=0)
    hit = mgr.check(packet, meta)
    assert hit is None


def test_check_quality_below_threshold():
    mgr = BreakpointManager()
    mgr.add_condition(BreakpointCondition(name="low-q", trigger="quality_below", threshold=0.85))
    packet = _make_packet(quality_score=0.7)
    meta = _make_meta()
    hit = mgr.check(packet, meta)
    assert hit is not None


def test_check_quality_above_threshold_no_trigger():
    mgr = BreakpointManager()
    mgr.add_condition(BreakpointCondition(name="low-q", trigger="quality_below", threshold=0.85))
    packet = _make_packet(quality_score=0.9)
    meta = _make_meta()
    assert mgr.check(packet, meta) is None


def test_check_guardrail_triggered():
    mgr = BreakpointManager()
    mgr.add_condition(BreakpointCondition(name="gr-break", trigger="guardrail_triggered"))
    packet = _make_packet(guardrail_triggered=True)
    meta = _make_meta(guardrail_passed=False)
    hit = mgr.check(packet, meta)
    assert hit is not None


def test_check_source_filter():
    mgr = BreakpointManager()
    mgr.add_condition(BreakpointCondition(name="tool-pii", trigger="pii_detected", source_filter="tool"))
    # Matches source
    packet = _make_packet(pii_count=1, source_type="tool")
    assert mgr.check(packet, _make_meta()) is not None
    # Doesn't match source
    packet2 = _make_packet(pii_count=1, source_type="rag")
    assert mgr.check(packet2, _make_meta()) is None


def test_check_always_trigger():
    mgr = BreakpointManager()
    mgr.add_condition(BreakpointCondition(name="always", trigger="always"))
    packet = _make_packet()
    assert mgr.check(packet, _make_meta()) is not None


def test_pause_blocks_and_resume_unblocks():
    mgr = BreakpointManager(timeout=2.0)
    mgr.add_condition(BreakpointCondition(name="always", trigger="always"))
    packet = _make_packet()
    hit = mgr.check(packet, _make_meta())

    result = [None]

    def pauser():
        result[0] = mgr.pause(hit)

    t = threading.Thread(target=pauser)
    t.start()
    time.sleep(0.1)  # Let thread block
    mgr.resume(hit.breakpoint_id, BreakpointResolution.RESUME)
    t.join(timeout=2)
    assert result[0] == BreakpointResolution.RESUME


def test_pause_timeout_returns_resume():
    mgr = BreakpointManager(timeout=0.2)
    mgr.add_condition(BreakpointCondition(name="always", trigger="always"))
    hit = mgr.check(_make_packet(), _make_meta())
    # No resume signal — should timeout
    resolution = mgr.pause(hit)
    assert resolution == BreakpointResolution.RESUME


def test_budget_above_condition():
    mgr = BreakpointManager()
    mgr.add_condition(BreakpointCondition(name="budget", trigger="budget_above", threshold=0.8))
    # Simulate budget usage via input_tokens (80%+ of 128k)
    packet = _make_packet(input_tokens=110000)
    meta = _make_meta(input_tokens=110000)
    hit = mgr.check(packet, meta)
    assert hit is not None


# ── Integration tests: interceptor + breakpoints ──────────────────

def test_interceptor_with_breakpoint_pauses():
    """Interceptor pauses when breakpoint condition is met."""
    from context_compiler.metrics.memory import InMemorySink
    from context_compiler.interceptor import ContextInterceptor

    sink = InMemorySink()
    mgr = BreakpointManager(timeout=1.0)
    mgr.add_condition(BreakpointCondition(name="always", trigger="always", mode="dev"))

    cc = ContextInterceptor(level="O2", metrics_sink=sink, breakpoint_manager=mgr)

    result = [None]
    def run_intercept():
        result[0] = cc.intercept_value("hello world " * 20, source="tool", name="test")

    t = threading.Thread(target=run_intercept)
    t.start()
    time.sleep(0.2)

    # Should be paused — resume it
    assert len(mgr._pause_events) >= 1
    bp_id = list(mgr._pause_events.keys())[0]
    mgr.resume(bp_id, BreakpointResolution.RESUME)
    t.join(timeout=3)
    assert result[0] is not None


def test_interceptor_prod_mode_auto_acts():
    """Prod mode breakpoint auto-acts without pausing."""
    from context_compiler.metrics.memory import InMemorySink
    from context_compiler.interceptor import ContextInterceptor

    sink = InMemorySink()
    mgr = BreakpointManager()
    mgr.add_condition(BreakpointCondition(name="prod-alert", trigger="always", mode="prod", action="log"))

    cc = ContextInterceptor(level="O2", metrics_sink=sink, breakpoint_manager=mgr)
    result = cc.intercept_value("hello world " * 20, source="tool", name="test")

    # Should not have paused — result returned immediately
    assert result is not None
    assert len(mgr.events) >= 1
    assert "auto-acted" in mgr.events[-1]["status"]


def test_breakpoint_event_log():
    """BreakpointManager logs events on pause/resume."""
    mgr = BreakpointManager(timeout=0.5)
    mgr.add_condition(BreakpointCondition(name="test", trigger="always"))
    hit = mgr.check(_make_packet(), _make_meta())
    # Pause will timeout
    mgr.pause(hit)
    events = mgr.events
    assert len(events) >= 2  # paused + resolved
    assert events[0]["status"] == "paused"
    assert "resolved" in events[1]["status"]
