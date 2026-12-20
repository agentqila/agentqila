"""Telling in-flight streams that the proxy is going away (operations audit finding 11).

A rolling restart waits for in-flight requests (`CC_DRAIN_INFLIGHT_S`, see `scale.inflight_s`), but a model stream may
run far longer than any sensible wait. A stream still open when the wait ends used to be cut by the process exit: the
client saw the bytes stop, with nothing to tell a cut from a slow model. Now each relayed SSE stream is entered in a
`StreamBook`; when the proxy stops, `end_all()` writes one error event in the client's own stream format and marks
the stream ended, so the client's SDK raises an error it can retry on.

Why this is safe on the wire: the relay only ever writes whole SSE events (the stream observer releases complete
events), and every write and `end_all` take the stream's lock, so the error event always starts at an event boundary
and nothing follows it. Text the reply guard was still holding back is dropped, never sent after the error.

The event, by route family (fixed texts, no content):
    anthropic   event: error / {"type":"error","error":{"type":"api_error","message":...}}
    openai      data: {"error":{"message":...,"type":"server_error","code":"proxy_shutting_down"}}
    responses   event: error / {"type":"error","code":"proxy_shutting_down","message":...,"param":null}
    gemini      data: {"error":{"code":503,"message":...,"status":"UNAVAILABLE"}}
"""
from __future__ import annotations

import json
import threading
from typing import Optional

CODE = "proxy_shutting_down"
MESSAGE = "AgentQila: the proxy is shutting down (proxy_shutting_down); retry the request."


class ProxyGoingAway(Exception):
    """Raised to the relay when it writes to a stream `end_all` has already ended."""


def shutdown_event(family: str) -> bytes:
    """The SSE error event for a stream of `family` (anthropic, openai, responses, gemini; anything else: openai)."""
    if family == "anthropic":
        data = {"type": "error", "error": {"type": "api_error", "message": MESSAGE}}
        return b"event: error\ndata: " + json.dumps(data).encode() + b"\n\n"
    if family == "responses":
        data = {"type": "error", "code": CODE, "message": MESSAGE, "param": None}
        return b"event: error\ndata: " + json.dumps(data).encode() + b"\n\n"
    if family == "gemini":
        data = {"error": {"code": 503, "message": MESSAGE, "status": "UNAVAILABLE"}}
        return b"data: " + json.dumps(data).encode() + b"\n\n"
    data = {"error": {"message": MESSAGE, "type": "server_error", "code": CODE}}
    return b"data: " + json.dumps(data).encode() + b"\n\n"


class Stream:
    """One relayed SSE stream: the client's write side, guarded so `end_all` and the relay never interleave."""

    def __init__(self, wfile, family: str):
        self.wfile, self.family = wfile, family
        self.lock = threading.Lock()
        self.ended = False

    def write(self, data: bytes) -> None:
        """Write and flush. ProxyGoingAway once the stream was ended by `end_all` (nothing is written)."""
        with self.lock:
            if self.ended:
                raise ProxyGoingAway(CODE)
            self.wfile.write(data)
            self.wfile.flush()


class StreamBook:
    """The SSE streams this process is relaying right now."""

    def __init__(self):
        self._lock = threading.Lock()
        self._streams: set = set()
        self.closing = False
        self.told = 0

    def open(self, wfile, family: str) -> Stream:
        s = Stream(wfile, family)
        with self._lock:
            self._streams.add(s)
        return s

    def close(self, stream: Optional[Stream]) -> None:
        if stream is not None:
            with self._lock:
                self._streams.discard(stream)

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._streams)

    def end_all(self, lock_timeout: float = 0.5) -> int:
        """End every open stream with its family's error event. A stream whose client is not reading (its relay is
        blocked in a write, holding the lock) is skipped after `lock_timeout` seconds; a client that has gone is
        skipped too. Returns how many streams were told. Never raises."""
        with self._lock:
            self.closing = True
            streams = list(self._streams)
        told = 0
        for s in streams:
            if not s.lock.acquire(timeout=max(0.0, lock_timeout)):
                continue
            try:
                if s.ended:
                    continue
                s.ended = True
                try:
                    s.wfile.write(shutdown_event(s.family))
                    s.wfile.flush()
                    told += 1
                except Exception:  # noqa: BLE001 - the client went away first
                    pass
            finally:
                s.lock.release()
        with self._lock:
            self.told += told
        return told
