"""Broadcast sink — wraps other sinks and emits events to listeners."""
from __future__ import annotations
import json
import logging
import os
import threading
import time
import urllib.request
from urllib.parse import urlsplit, urlunsplit
from typing import Any, Callable, List

from context_compiler.metrics.base import TelemetryPacket
from context_compiler.metrics.workspace_queue import WorkspaceQueue, current_workspace

logger = logging.getLogger("context_compiler.metrics.broadcast")


class BroadcastSink:
    """Wraps one or more sinks and broadcasts packets to listeners.

    Used by the dashboard to receive real-time events via SSE.

    Usage::

        sink = BroadcastSink(
            sinks=[postgres_sink, memory_sink],
            on_event=lambda packet: sse_manager.broadcast(packet),
        )
    """

    def __init__(
        self,
        sinks: list[Any] | None = None,
        on_event: Callable[[TelemetryPacket], None] | None = None,
    ):
        self._sinks: list[Any] = sinks or []
        self._listeners: list[Callable[[TelemetryPacket], None]] = []
        self._span_listeners: list[Callable[[dict], None]] = []
        self._lock = threading.Lock()
        if on_event:
            self._listeners.append(on_event)

    def add_listener(self, callback: Callable[[TelemetryPacket], None]) -> None:
        """Add a real-time event listener, notified on every telemetry packet."""
        with self._lock:
            self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[TelemetryPacket], None]) -> None:
        """Remove a listener."""
        with self._lock:
            self._listeners = [l for l in self._listeners if l is not callback]

    def add_span_listener(self, callback: Callable[[dict], None]) -> None:
        """Add a real-time event listener, notified on every span start/end
        (conversation/run/tool). Separate from `add_listener`: a span event
        is a plain dict, not a `TelemetryPacket`, so it needs its own
        listener list rather than forcing callers to branch on shape."""
        with self._lock:
            self._span_listeners.append(callback)

    def remove_span_listener(self, callback: Callable[[dict], None]) -> None:
        with self._lock:
            self._span_listeners = [l for l in self._span_listeners if l is not callback]

    def emit(self, packet: TelemetryPacket) -> None:
        """Write to all sinks and notify all listeners."""
        # Write to underlying sinks
        for sink in self._sinks:
            try:
                sink.emit(packet)
            except Exception:
                logger.warning("Sink emit failed", exc_info=True)

        # Notify listeners
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(packet)
            except Exception:
                logger.warning("Listener notification failed", exc_info=True)

    def emit_span(self, span_data: dict) -> None:
        """Write a span start/end to all sinks and notify span listeners.

        Without this override, `ContextInterceptor._emit_span_start`/
        `_emit_span_summary` fall back to calling each underlying sink's
        `emit_span` directly (see their `hasattr(self._sink, '_sinks')`
        branch) — which writes to Postgres correctly but never reaches a
        listener, so a brand-new conversation/run never triggers a live SSE
        push. Only the individual content packets emitted moments later
        (via `emit`) did, which is the real-time gap this closes: a new
        conversation now shows up in the dashboard the instant it starts,
        not only after its first packet.
        """
        for sink in self._sinks:
            try:
                if hasattr(sink, "emit_span"):
                    sink.emit_span(span_data)
            except Exception:
                logger.warning("Sink emit_span failed", exc_info=True)

        with self._lock:
            listeners = list(self._span_listeners)
        for listener in listeners:
            try:
                listener(span_data)
            except Exception:
                logger.warning("Span listener notification failed", exc_info=True)

    def flush(self) -> None:
        for sink in self._sinks:
            try:
                sink.flush()
            except Exception:
                pass

    def close(self) -> None:
        for sink in self._sinks:
            try:
                sink.close()
            except Exception:
                pass


# IPv4 loopback, spelled out on purpose: on Windows "localhost" resolves to
# ::1 first, the dashboard listens on IPv4 only, and every urllib connection
# then stalls ~2 s before falling back.
_LOOPBACK_V4 = ".".join(["127", "0", "0", "1"])
DEFAULT_DASHBOARD_URL = f"http://{_LOOPBACK_V4}:8741"


def _resolve_dashboard_url(dashboard_url: str | None) -> str:
    """Explicit arg, else CC_DASHBOARD_URL, else the IPv4 loopback default.
    A literal "localhost" host is rewritten to the IPv4 loopback (see above)."""
    url = (dashboard_url or os.environ.get("CC_DASHBOARD_URL", "") or DEFAULT_DASHBOARD_URL).strip()
    try:
        parts = urlsplit(url)
        if parts.hostname == "localhost":
            netloc = _LOOPBACK_V4 + (f":{parts.port}" if parts.port else "")
            url = urlunsplit(parts._replace(netloc=netloc))
    except Exception:
        pass
    return url.rstrip("/")


_clear_token_warned = False


def _warn_if_token_in_clear(url: str) -> None:
    """Once per process: the push token is about to travel unencrypted (plain http to another machine)."""
    global _clear_token_warned
    if _clear_token_warned:
        return
    parts = urlsplit(url)
    from context_compiler.dashboard.security import is_loopback_host
    if parts.scheme == "http" and not is_loopback_host(parts.hostname):
        _clear_token_warned = True
        logger.warning("CC_DASHBOARD_PUSH_TOKEN is sent in clear text to %s (plain http to another machine); "
                       "use an https:// CC_DASHBOARD_URL (docs/security.md)", parts.hostname)


class DashboardPusher:
    """Pushes telemetry events to the dashboard via HTTP POST.

    Non-blocking and bounded: `push()`/`push_span()` only append to a
    bounded in-memory queue (oldest events are dropped when it is full) and
    return immediately. A single daemon worker thread drains the queue and
    sends whatever accumulated as ONE POST containing a JSON list, at most
    once every `flush_interval` seconds. Previously every packet and span
    started its own thread and its own POST — hundreds per proxied request,
    each a separate SSE message — which flooded the dashboard UI.

    The queue is split per workspace (C3 R3 SO24, `workspace_queue.WorkspaceQueue`): each workspace holds at most
    max_queue ÷ 8 events (at least 256), drops its own oldest when full and is drained round-robin, so one
    workspace's burst never drops another's live events (`dropped_by_workspace`). An event of a workspace carries
    `workspace_id` (the request's workspace, or the event's own `workspace`); local mode and unattributed requests
    (workspace "") push exactly what they pushed before, through today's single queue.

    URL precedence: explicit `dashboard_url` argument, then the
    `CC_DASHBOARD_URL` env var, then the IPv4 loopback on port 8741.
    Never raises.
    """

    def __init__(
        self,
        dashboard_url: str | None = None,
        *,
        flush_interval: float = 0.5,
        max_queue: int = 5000,
        max_batch: int = 500,
        timeout: float = 1.0,
    ):
        self._url = _resolve_dashboard_url(dashboard_url) + "/api/push"
        self._enabled = True
        self._flush_interval = flush_interval
        self._max_batch = max(1, max_batch)
        self._timeout = timeout
        self._queue = WorkspaceQueue(max(1, max_queue), local_drop="oldest")
        self._cond = threading.Condition()
        self._dropped = 0
        self._posts = 0
        self._worker: threading.Thread | None = None
        self._closed = False
        self._inflight = False

    # ── public API (signatures unchanged) ─────────────────────────
    def push(self, packet) -> None:
        """Queue a telemetry packet for the dashboard. Non-blocking."""
        if not self._enabled:
            return
        try:
            data = {
                "packet_id": packet.packet_id,
                "agent_id": packet.agent_id,
                "source_type": packet.source_type,
                "source_name": packet.source_name,
                "input_tokens": packet.input_tokens,
                "output_tokens": packet.output_tokens,
                "compression_ratio": packet.compression_ratio,
                "quality_score": packet.quality_score,
                "latency_ms": packet.latency_ms,
                "pii_count": packet.pii_count,
                "blocked": packet.blocked,
                "timestamp": packet.timestamp,
                "span_id": getattr(packet, "span_id", ""),
                "completeness": getattr(packet, "completeness", 1.0),
                "redundancy_removed": getattr(packet, "redundancy_removed", 0.0),
                "structure_preserved": getattr(packet, "structure_preserved", 1.0),
            }
            self._enqueue(data)
        except Exception:
            pass

    def push_span(self, span_data: dict) -> None:
        """Queue a span start/end event for the dashboard. Non-blocking.

        Unlike `push()`, `span_data` is already a plain dict (see
        `BroadcastSink.emit_span`) — no TelemetryPacket field extraction
        needed, just forward it so the frontend's SSE listener has
        something to react to and re-fetch on.
        """
        if not self._enabled:
            return
        try:
            self._enqueue(span_data)
        except Exception:
            pass

    def push_event(self, event: dict) -> None:
        """Queue any small dict event (e.g. a runaway-guard warning) for the dashboard. Non-blocking."""
        if not self._enabled:
            return
        try:
            self._enqueue(dict(event), workspace=str(event.get("workspace") or "") or None)
        except Exception:
            pass

    @property
    def dropped(self) -> int:
        """Events discarded because the queue was full."""
        return self._dropped

    def dropped_by_workspace(self) -> dict:
        """Events discarded per workspace ("" = local mode / unattributed), since start (SO24)."""
        return self._queue.dropped_by_workspace()

    @property
    def posts(self) -> int:
        """POST attempts made so far (one per flushed batch)."""
        return self._posts

    def flush(self, timeout: float = 2.0) -> None:
        """Best effort: wait until the queue has been drained (tests/shutdown)."""
        deadline = time.monotonic() + timeout
        with self._cond:
            self._cond.notify_all()
        while time.monotonic() < deadline:
            with self._cond:
                if not self._queue and not self._inflight:
                    return
            time.sleep(0.01)

    def close(self) -> None:
        self._closed = True
        with self._cond:
            self._cond.notify_all()

    # ── internals ─────────────────────────────────────────────────
    def _enqueue(self, data: dict, workspace: str | None = None) -> None:
        ws = current_workspace() if workspace is None else workspace
        if ws and "workspace_id" not in data:
            data = {**data, "workspace_id": ws}  # a copy: a span dict is shared with the other sinks
        with self._cond:
            accepted, evicted = self._queue.put(ws, data)
            self._dropped += evicted + int(not accepted)
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._run, name="cc-dashboard-pusher", daemon=True
                )
                self._worker.start()
            self._cond.notify()

    def _run(self) -> None:
        last_send = 0.0
        while not self._closed:
            try:
                with self._cond:
                    while not self._queue and not self._closed:
                        self._cond.wait(timeout=1.0)
                    if self._closed:
                        return
                # Rate limit: at most one POST per flush_interval; events
                # arriving meanwhile accumulate into the same batch.
                wait = self._flush_interval - (time.monotonic() - last_send)
                if wait > 0:
                    time.sleep(wait)
                with self._cond:
                    batch = self._queue.pop_many(self._max_batch)  # round-robin across workspaces
                    self._queue.task_done(len(batch))
                    self._inflight = True
                if batch:
                    last_send = time.monotonic()
                    self._posts += 1
                    self._send(batch)
            except Exception:
                pass
            finally:
                self._inflight = False

    def _send(self, data) -> None:
        """POST `data` (a list of event dicts) to /api/push. Never raises."""
        try:
            headers = {"Content-Type": "application/json"}
            push_token = os.environ.get("CC_DASHBOARD_PUSH_TOKEN", "")
            if push_token:  # a dashboard off loopback accepts pushes only with this token (docs/security.md)
                headers["Authorization"] = "Bearer " + push_token
                _warn_if_token_in_clear(self._url)
            req = urllib.request.Request(
                self._url,
                data=json.dumps(data, default=str).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                resp.read()
        except Exception:
            pass  # dashboard might not be running — that's OK
