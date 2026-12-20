"""A live AgentQila proxy over a fake upstream, for telemetry tests.

Same wiring as test_proxy_trace.py's `live` fixture: an in-memory interceptor, a fake Postgres for usage rows and
guard events, a caller-supplied TraceWriter and a fresh rule-action runner wired like the proxy's, so nothing touches a real database, dashboard or provider.
"""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from _isolate import ensure_throwaway
from context_compiler import ContextInterceptor
from context_compiler.metrics.memory import InMemorySink

ensure_throwaway()  # dashboard and key state never in the real ~/.context-compiler, with or without conftest.py

DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"
UA = "claude-cli/2.1.291 (external, cli)"
REPLY = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
         "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn",
         "usage": {"input_tokens": 12, "cache_read_input_tokens": 3000, "cache_creation_input_tokens": 0,
                   "output_tokens": 5}}
_EVENTS = [
    ("message_start", {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant",
                       "content": [], "model": "claude-opus-5-5",
                       "usage": {"input_tokens": 12, "cache_read_input_tokens": 3000, "output_tokens": 1}}}),
    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Done."}}),
    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}}),
    ("message_stop", {"type": "message_stop"}),
]
SSE = "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in _EVENTS).encode()


def reply_with(usage):
    """REPLY with `usage` (Anthropic shape) in place of its own."""
    return {**REPLY, "usage": dict(usage)}


def sse_with(usage):
    """SSE with `usage`: input and cache counts in message_start, output_tokens in message_delta."""
    start = {k: v for k, v in usage.items() if k != "output_tokens"}
    events = []
    for e, d in _EVENTS:
        if e == "message_start":
            d = {**d, "message": {**d["message"], "usage": {**start, "output_tokens": 1}}}
        elif e == "message_delta":
            d = {**d, "usage": {"output_tokens": usage.get("output_tokens", 0)}}
        events.append(f"event: {e}\ndata: {json.dumps(d)}\n\n")
    return "".join(events).encode()


def load_proxy(name: str):
    """proxy/cc_proxy.py as a fresh module (prompt scoring off)."""
    if str(DEMO) not in sys.path:
        sys.path.insert(0, str(DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location(name, DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


class Upstream(BaseHTTPRequestHandler):
    bodies: list = []
    #: (method, path, [(name, value), ...] in the order received) of every request that reached the upstream.
    requests: list = []
    #: Replies for the next non-streamed requests (popped in order; REPLY when empty).
    next_json: list = []
    #: Raw SSE bodies for the next streamed requests (popped in order; SSE when empty).
    next_sse: list = []
    #: Every request body as parsed JSON (None when it was not JSON), in order.
    parsed: list = []
    #: Content-Encoding for the next replies (popped in order; none when empty): the body is gzipped.
    next_encoding: list = []
    #: When set, a request whose Accept-Encoding (any of them) allows gzip gets a gzipped reply.
    honour_accept_encoding = False
    #: When set, the default replies (REPLY and SSE) carry this usage (Anthropic shape) instead: a fixed cost per
    #: request.
    usage = None
    #: Events for the next streamed requests (popped in order): the reply's first half is sent, then the upstream
    #: holds the stream open until the event is set (30 s at most), then sends the rest.
    hold: list = []
    #: Set once a held stream has sent its first half (one per held stream).
    held: list = []

    def _write_held(self, out, gate):
        cut = out.index(b"event: content_block_delta") if b"event: content_block_delta" in out else len(out) // 2
        self.wfile.write(out[:cut])
        self.wfile.flush()
        Upstream.held.append(1)
        gate.wait(30)
        self.wfile.write(out[cut:])

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        Upstream.bodies.append(raw)
        Upstream.requests.append(("POST", self.path, list(self.headers.items())))
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = None
        Upstream.parsed.append(obj)
        stream = isinstance(obj, dict) and bool(obj.get("stream"))
        usage = Upstream.usage
        if stream:
            out = Upstream.next_sse.pop(0) if Upstream.next_sse else (SSE if usage is None else sse_with(usage))
        else:
            out = json.dumps(Upstream.next_json.pop(0) if Upstream.next_json else
                             (REPLY if usage is None else reply_with(usage))).encode()
        gate = Upstream.hold.pop(0) if stream and Upstream.hold else None
        encoding = Upstream.next_encoding.pop(0) if Upstream.next_encoding else None
        if encoding is None and Upstream.honour_accept_encoding and any(
                "gzip" in v.lower() for v in self.headers.get_all("Accept-Encoding") or []):
            encoding = "gzip"  # as a provider does when any Accept-Encoding it received allows gzip
        if encoding:
            import gzip
            out = gzip.compress(out)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        if gate is not None:
            self._write_held(out, gate)
        else:
            self.wfile.write(out)

    def _plain(self, method):
        Upstream.requests.append((method, self.path, list(self.headers.items())))
        out = b'{"data": []}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):
        self._plain("GET")

    def do_DELETE(self):
        self._plain("DELETE")

    def log_message(self, *a):
        pass


class Sink:
    """TraceWriter sink: trace rows and cc_tool_decisions rows, in memory."""

    def __init__(self):
        self.rows, self.decisions, self.run_workspaces, self.run_projects = [], [], [], []

    def emit_run_workspace(self, row):
        self.run_workspaces.append(row)

    def emit_run_project(self, row):
        self.run_projects.append(row)

    def emit_trace_steps(self, rows):
        self.rows.extend(rows)

    def emit_tool_decisions(self, rows):
        self.decisions.extend(rows)


class FakePg:
    def __init__(self):
        self.usage, self.guard_events = [], []

    def emit_llm_usage(self, row):
        self.usage.append(row)

    def emit_guard_event(self, row):
        self.guard_events.append(row)


class Session:
    def __init__(self, proxy, addr, handled, servers, runner=None):
        self.proxy, self.addr, self.handled, self._servers, self.runner = proxy, addr, handled, servers, runner

    def post(self, payload, headers=None, path="/v1/messages", full=False, raw=None):
        """POST `payload` as default `json.dumps`, or, with `raw` (bytes), exactly those bytes."""
        c = http.client.HTTPConnection(*self.addr, timeout=30)
        try:
            c.request("POST", path, body=json.dumps(payload).encode() if raw is None else raw, headers={
                "Content-Type": "application/json", "anthropic-version": "2023-06-01", "User-Agent": UA,
                **(headers or {})})
            r = c.getresponse()
            out = (r.status, r.read())
            return (*out, dict(r.getheaders())) if full else out
        finally:
            c.close()

    def get(self, path, headers=None, method="GET"):
        c = http.client.HTTPConnection(*self.addr, timeout=10)
        try:
            c.request(method, path, headers=headers or {})
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()

    def settle(self, n: int, timeout: float = 5.0) -> bool:
        """n requests fully handled (trace submitted), the writer drained and queued guard firings exported."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if len(self.handled) >= n and self.proxy.trace_writer.drain(0):
                break
            time.sleep(0.01)
        else:
            return False
        return self.runner is None or self.runner.flush(max(end - time.monotonic(), 0.5))

    def close(self):
        for s in self._servers:
            s.shutdown()
        if self.runner is not None:
            self.runner.stop()


def start(proxy, monkeypatch, writer, pg=None, identity=None, dsn=None, tool_access=None, budgets=None,
          clear=True, cc=None) -> Session:
    """`identity`: the proxy's Identifier (default: none, as with CC_PROXY_NO_DB=1). `dsn`: a scratch database; the
    usage rows go to a PostgresSink on it unless `pg` is given. `tool_access`: the proxy's ToolAccess (default:
    none, as in local mode). `budgets`: the proxy's BudgetSync (default: none, as in local mode). `clear=False`
    keeps the upstream's recorded requests and queued replies (a second proxy module on the same upstream class).
    `cc`: the interceptor to run (default: a fixed-O2 one without stable history; pass `proxy.cc` for the proxy's
    own, as configured at import)."""
    if dsn is not None and pg is None:
        from context_compiler.metrics.postgres import PostgresSink
        pg = PostgresSink(dsn)
    up = ThreadingHTTPServer(("localhost", 0), Upstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    cc = cc if cc is not None else ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=True, guardrails=True,
                            redact_pii=True, on_secrets="block", agent_id="claude-code", metrics_sink=InMemorySink(),
                            context_window=0)
    monkeypatch.setattr(proxy, "cc", cc)
    # as the proxy builds it: spans carry the stored conversation id (keyed by workspace in shared mode, SO24)
    keyed = {"stored_conversation": proxy._stored_conversation} if hasattr(proxy, "_stored_conversation") else {}
    monkeypatch.setattr(proxy, "tracker", proxy.RunTracker(cc, **keyed))
    # Connect to the bound numeric address: "localhost" tries IPv6 first on Windows (2 s stall).
    monkeypatch.setattr(proxy, "ANTHROPIC_API", "%s:%d" % up.server_address[:2])
    monkeypatch.setattr(proxy, "UPSTREAM_SCHEME", "http")
    monkeypatch.setattr(proxy, "trace_writer", writer)
    if pg is None:
        pg = FakePg()
        # the token path resolves the application through pg_sink._pool, as the real sink exposes it
        pool = getattr(identity, "pool", None)
        if pool is not None:
            pg._pool = pool
    monkeypatch.setattr(proxy, "pg_sink", pg)
    monkeypatch.setattr(proxy, "cbe", None)
    monkeypatch.setattr(proxy, "_config_rules_error", None)
    monkeypatch.setattr(proxy, "VAULT_ENABLED", False)
    monkeypatch.setattr(proxy, "TRACE_ENABLED", True)
    if hasattr(proxy, "IDENTITY"):  # a proxy from before the identify step has none
        monkeypatch.setattr(proxy, "IDENTITY", identity)
    if hasattr(proxy, "TOOL_ACCESS"):  # a proxy from before slice 2 has none
        monkeypatch.setattr(proxy, "TOOL_ACCESS", tool_access)
    if hasattr(proxy, "BUDGETS"):  # a proxy from before slice 4 has none
        monkeypatch.setattr(proxy, "BUDGETS", budgets)
    if hasattr(proxy, "decision_tracker"):  # Phase B: fresh gap and dedupe state for every session
        monkeypatch.setattr(proxy, "decision_tracker", type(proxy.decision_tracker)())
    # A fresh rule-action runner per session, wired like the proxy's (firings -> the writer's exporter).
    from context_compiler.rule_actions import RuleActionRunner
    runner = RuleActionRunner(None, lambda: {}, rule_lookup=proxy._rule_lookup, telemetry=proxy._export_firings,
                              start=True)
    monkeypatch.setattr(proxy, "_rule_runner", runner)
    handled = []
    real = proxy.CCProxyHandler.do_POST

    def counted(self):
        try:
            real(self)
        finally:
            handled.append(1)

    monkeypatch.setattr(proxy.CCProxyHandler, "do_POST", counted)
    srv = ThreadingHTTPServer(("localhost", 0), proxy.CCProxyHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    if clear:
        Upstream.bodies.clear()
        Upstream.requests.clear()
        Upstream.next_json.clear()
        Upstream.next_sse.clear()
        Upstream.parsed.clear()
        Upstream.next_encoding.clear()
        Upstream.hold.clear()
        Upstream.held.clear()
        Upstream.usage = None
    return Session(proxy, srv.server_address[:2], handled, [srv, up], runner)


_USAGE_ASK = b',"stream_options":{"include_usage":true}}'


def modulo_stream_usage(body: bytes) -> bytes:
    """A chat-completions stream body with the one member local mode adds taken off again. A stream that does not ask
    for usage is asked for it (cc_rules::stream_usage::add_usage_bytes, commit 2a09f376, so the stream is recorded and
    charged); the edit appends `"stream_options":{"include_usage":true}` before the closing brace and changes no other
    byte the client sent. Any other body is returned as it came."""
    return body[:-len(_USAGE_ASK)] + b"}" if body.endswith(_USAGE_ASK) else body


def modulo_json_whitespace(body: bytes) -> bytes:
    """A JSON body in compact form. The baseline proxies re-serialised an Anthropic request compactly even when no step
    changed it; the current proxy forwards the client's own bytes (the test client writes default `json.dumps`, with
    spaces). The two are the same JSON, so a baseline comparison is made on this form (docs/compatibility.md,
    "Request bytes"). A body that is not JSON is returned as it came."""
    try:
        return json.dumps(json.loads(body), separators=(",", ":"), ensure_ascii=False).encode()
    except ValueError:
        return body


def is_client_serialisation(body: bytes) -> bool:
    """True when `body` is in the form this test client writes (default `json.dumps`, `", "` and `": "` separators).
    It proves only that the body was not re-written in the compact form the baseline proxies used; that the proxy
    forwards the client's exact bytes is proved by a body in an unusual form
    (`test_proxy_workspace_tokens.py::test_local_mode_forwards_an_oddly_formatted_body_unchanged`)."""
    try:
        return body == json.dumps(json.loads(body)).encode()
    except ValueError:
        return False


def modulo_compiler_newline(body: bytes) -> bytes:
    """An OpenAI chat request body with the compiler's one trailing newline taken off each user string (ledger concern 1:
    accepted, as on the Anthropic path). Anything that is not an OpenAI chat body with string contents is returned as it
    came. A chat body is re-serialised (default `json.dumps`), so the comparison is as parsed JSON, not byte for byte
    (commit 64f43d1c's "byte for byte" overstated it); the one accepted delta is the stripped newline."""
    try:
        obj = json.loads(body)
    except ValueError:
        return body
    msgs = obj.get("messages") if isinstance(obj, dict) else None
    if not isinstance(msgs, list):
        return body
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), str) \
                and m["content"].endswith("\n"):
            m["content"] = m["content"][:-1]
    return json.dumps(obj).encode()
