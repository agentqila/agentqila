"""Breakpoint system for AgentQila — pause/inspect (dev) or auto-act (prod)."""
from __future__ import annotations
import enum
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from context_compiler.metrics.base import TelemetryPacket, InterceptionMeta

logger = logging.getLogger("context_compiler.breakpoints")


class BreakpointResolution(enum.Enum):
    RESUME = "resume"
    SKIP = "skip"
    EDIT = "edit"


@dataclass
class BreakpointCondition:
    name: str
    trigger: str  # "pii_detected", "guardrail_triggered", "quality_below", "budget_above", "always"
    threshold: float = 0.0
    source_filter: str | None = None
    mode: str = "dev"  # "dev" or "prod"
    action: str = "pause"  # Dev: "pause". Prod: "redact", "block", "alert", "log"
    alert_url: str | None = None
    enabled: bool = True


@dataclass
class BreakpointHit:
    breakpoint_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    condition: BreakpointCondition = field(default_factory=BreakpointCondition)
    packet: TelemetryPacket | None = None
    meta: InterceptionMeta | None = None
    timestamp: float = field(default_factory=time.time)
    context: dict = field(default_factory=dict)


class BreakpointManager:
    """Manages breakpoint conditions, pause/resume, and prod auto-actions."""

    def __init__(self, timeout: float = 300.0, on_hit: Callable | None = None):
        self._conditions: list[BreakpointCondition] = []
        self._pause_events: dict[str, threading.Event] = {}
        self._resolutions: dict[str, BreakpointResolution] = {}
        self._edited_texts: dict[str, str] = {}
        self._timeout = timeout
        self._on_hit = on_hit  # Callback for dashboard notification
        self._event_log: list[dict] = []

    def add_condition(self, condition: BreakpointCondition) -> None:
        self._conditions.append(condition)

    def set_conditions(self, conditions: list[BreakpointCondition]) -> None:
        """Replace the whole list in one step (a request mid-check sees the old or the new list, never half)."""
        self._conditions = list(conditions)

    def remove_condition(self, name: str) -> None:
        self._conditions = [c for c in self._conditions if c.name != name]

    def list_conditions(self) -> list[BreakpointCondition]:
        return list(self._conditions)

    def check(self, packet: TelemetryPacket, meta: InterceptionMeta) -> BreakpointHit | None:
        """Evaluate all conditions. Returns first hit, or None."""
        for cond in self._conditions:
            if not cond.enabled:
                continue
            if cond.source_filter and packet.source_type != cond.source_filter:
                continue
            if self._evaluate(cond, packet, meta):
                return BreakpointHit(condition=cond, packet=packet, meta=meta)
        return None

    def _evaluate(self, cond: BreakpointCondition, packet: TelemetryPacket, meta: InterceptionMeta) -> bool:
        trigger = cond.trigger
        if trigger == "always":
            return True
        if trigger == "pii_detected":
            return packet.pii_count > 0
        if trigger == "guardrail_triggered":
            return packet.guardrail_triggered
        if trigger == "quality_below":
            return packet.quality_score < cond.threshold
        if trigger == "budget_above":
            # budget_above: threshold is fraction of 128k model limit
            limit = 128_000
            return packet.input_tokens > (limit * cond.threshold)
        return False

    def pause(self, hit: BreakpointHit) -> BreakpointResolution:
        """Block current thread until resumed or timeout."""
        event = threading.Event()
        self._pause_events[hit.breakpoint_id] = event

        self._log_event(hit, "paused")

        # Notify dashboard (non-blocking)
        if self._on_hit:
            try:
                self._on_hit(hit)
            except Exception:
                logger.warning("Failed to notify dashboard of breakpoint hit", exc_info=True)

        logger.info("Breakpoint '%s' hit — pausing (timeout=%ss)", hit.condition.name, self._timeout)
        event.wait(timeout=self._timeout)

        resolution = self._resolutions.pop(hit.breakpoint_id, BreakpointResolution.RESUME)
        self._pause_events.pop(hit.breakpoint_id, None)

        self._log_event(hit, f"resolved:{resolution.value}")
        return resolution

    def resume(self, breakpoint_id: str, resolution: BreakpointResolution, edited_text: str = "") -> None:
        """Signal a paused breakpoint to continue."""
        self._resolutions[breakpoint_id] = resolution
        if edited_text:
            self._edited_texts[breakpoint_id] = edited_text
        event = self._pause_events.get(breakpoint_id)
        if event:
            event.set()

    def get_edited_text(self, breakpoint_id: str) -> str | None:
        return self._edited_texts.pop(breakpoint_id, None)

    def auto_act(self, hit: BreakpointHit) -> str:
        """Prod mode: take action without pausing. Returns action taken."""
        action = hit.condition.action
        if action == "alert" and hit.condition.alert_url:
            self._send_webhook(hit)
        self._log_event(hit, f"auto-acted:{action}")
        logger.info("Breakpoint '%s' auto-acted: %s", hit.condition.name, action)
        return action

    def _send_webhook(self, hit: BreakpointHit) -> None:
        """Send alert webhook (best-effort)."""
        import urllib.request
        import json
        url = hit.condition.alert_url
        if not url:
            logger.warning("Breakpoint '%s' has alert action but no alert_url", hit.condition.name)
            return
        from context_compiler.outbound_url import outbound_allowed, pinned_opener
        if not outbound_allowed(url):  # F-01: http(s) only, never link-local / metadata
            logger.warning("Breakpoint '%s' webhook refused: alert_url is not an allowed URL", hit.condition.name)
            return
        try:
            payload = json.dumps({
                "breakpoint": hit.condition.name,
                "trigger": hit.condition.trigger,
                "agent_id": hit.packet.agent_id if hit.packet else "",
                "timestamp": hit.timestamp,
            }).encode()
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
            pinned_opener().open(req, timeout=5)  # F-08: connects to the address validated just now
        except Exception:
            logger.warning("Failed to send breakpoint webhook to %s", url, exc_info=True)

    def _log_event(self, hit: BreakpointHit, status: str) -> None:
        self._event_log.append({
            "breakpoint_id": hit.breakpoint_id,
            "condition": hit.condition.name,
            "trigger": hit.condition.trigger,
            "mode": hit.condition.mode,
            "status": status,
            "timestamp": time.time(),
            "agent_id": hit.packet.agent_id if hit.packet else "",
            "span_id": hit.packet.span_id if hit.packet else "",
        })
        if len(self._event_log) > 1000:  # a long-lived proxy keeps the newest 1000
            del self._event_log[:len(self._event_log) - 1000]

    @property
    def events(self) -> list[dict]:
        return list(self._event_log)
