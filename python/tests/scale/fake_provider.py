"""The fake provider of the scaling test (C3 R3 Task 13): an Anthropic Messages-shaped upstream with a fixed usage and a
fixed latency (50 ms), streamed (SSE) or not as the request asks, that records every body it receives.

Records are keyed by the harness's request id: the `x-scale-req` header (the proxy forwards client headers it does
not own), else a `[scale-req:<id>]` marker in the last user message's text, else `unkeyed-<n>` (counted in
`unkeyed`, so a run can tell that neither reached the provider). Each record holds the path, the body's SHA-256 and
length (the bytes the proxy forwarded: G1), the stream flag, and the provider's own receive / send times on
`time.perf_counter` (the harness runs the provider in its own process, so these share a clock with the client:
proxy-added time = client response start - provider time, G9). A request carrying `x-scale-probe` is answered without
the latency (G5 probes measure propagation, not the provider). `keep_bodies` keeps the raw bodies (debugging only).

Every reply is the same short text with `usage` = USAGE, in the requested model, so a budget run can price each
request exactly."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

REQ_HEADER = "x-scale-req"
PROBE_HEADER = "x-scale-probe"
MARKER = re.compile(r"\[scale-req:([A-Za-z0-9_.:-]{1,64})\]")
USAGE = {"input_tokens": 20000, "output_tokens": 1000}
LATENCY_S = 0.05
TEXT = "Done."


@dataclass
class Record:
    req_id: str
    path: str
    digest: str
    length: int
    stream: bool
    model: str
    t_recv: float
    t_sent: float
    keyed_by: str  # header | marker | none

    @property
    def provider_s(self) -> float:
        return self.t_sent - self.t_recv


def _last_user_text(body: dict) -> str:
    for m in reversed(body.get("messages") or []):
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            return "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
        return ""
    return ""


def reply_json(model: str, usage: dict) -> bytes:
    return json.dumps({"id": "msg_scale", "type": "message", "role": "assistant", "model": model,
                       "content": [{"type": "text", "text": TEXT}], "stop_reason": "end_turn",
                       "stop_sequence": None, "usage": dict(usage)}).encode()


def reply_sse(model: str, usage: dict) -> bytes:
    events = [
        ("message_start", {"type": "message_start", "message": {
            "id": "msg_scale", "type": "message", "role": "assistant", "content": [], "model": model,
            "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": usage.get("input_tokens", 0), "output_tokens": 1}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": TEXT}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                           "usage": {"output_tokens": usage.get("output_tokens", 0)}}),
        ("message_stop", {"type": "message_stop"})]
    return "".join(f"event: {n}\ndata: {json.dumps(d)}\n\n" for n, d in events).encode()


class FakeProvider:
    def __init__(self, latency_s: float = LATENCY_S, usage: Optional[dict] = None, keep_bodies: bool = False):
        self.latency_s = float(latency_s)
        self.usage = dict(usage or USAGE)
        self.keep_bodies = keep_bodies
        self.records: dict = {}
        self.bodies: dict = {}
        self.unkeyed = 0
        self.duplicates = 0
        self.received = 0
        self._lock = threading.Lock()
        self._srv: Optional[ThreadingHTTPServer] = None

    # ── lifecycle ──
    def start(self) -> "FakeProvider":
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                provider._handle(self)

            def do_GET(self):
                out = b"{}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._srv.daemon_threads = True
        threading.Thread(target=self._srv.serve_forever, name="cc-scale-provider", daemon=True).start()
        return self

    @property
    def port(self) -> int:
        return self._srv.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()

    def reset(self) -> None:
        with self._lock:
            self.records.clear()
            self.bodies.clear()
            self.unkeyed = 0
            self.duplicates = 0
            self.received = 0

    # ── reading what was received ──
    def get(self, req_id: str) -> Optional[Record]:
        with self._lock:
            return self.records.get(req_id)

    def count(self, prefix: str = "") -> int:
        with self._lock:
            return sum(1 for k in self.records if k.startswith(prefix))

    # ── one request ──
    def _handle(self, h: BaseHTTPRequestHandler) -> None:
        n = int(h.headers.get("Content-Length") or 0)
        raw = h.rfile.read(n) if n > 0 else b""
        t_recv = time.perf_counter()
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        req_id, keyed_by = h.headers.get(REQ_HEADER), "header"
        if not req_id:
            m = MARKER.search(_last_user_text(body))
            req_id, keyed_by = (m.group(1), "marker") if m else (None, "none")
        stream = body.get("stream") is True
        model = str(body.get("model") or "claude-opus-5-5")
        if not h.headers.get(PROBE_HEADER) and self.latency_s > 0:
            time.sleep(self.latency_s)
        out = reply_sse(model, self.usage) if stream else reply_json(model, self.usage)
        t_sent = time.perf_counter()  # the reply is one small write: recorded before it, so a client that has the
        with self._lock:              # reply always finds the record
            self.received += 1
            if req_id is None:
                self.unkeyed += 1
                req_id = f"unkeyed-{self.unkeyed}"
            elif req_id in self.records:
                self.duplicates += 1
            self.records[req_id] = Record(req_id, h.path, hashlib.sha256(raw).hexdigest(), len(raw), stream, model,
                                          t_recv, t_sent, keyed_by)
            if self.keep_bodies:
                self.bodies[req_id] = raw
        try:
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream" if stream else "application/json")
            h.send_header("Content-Length", str(len(out)))
            h.send_header("request-id", "req_scale")
            h.end_headers()
            h.wfile.write(out)
            h.wfile.flush()
        except OSError:
            pass
