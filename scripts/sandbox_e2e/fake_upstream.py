"""Fake upstream LLM: Anthropic Messages (SSE + JSON) and OpenAI Responses (SSE + JSON), scripted replies.

Scenarios enqueue replies (``FakeUpstream.enqueue``); each request pops the next one for its API kind
("messages" or "responses"), or gets a plain text default. Every received request is recorded
(``FakeUpstream.received``) with path, headers (secrets masked) and the parsed JSON body.

Reply shape (a dict; every key optional):
    blocks:  Messages: [{"type": "text", "text"}, {"type": "thinking", "thinking", "signature"},
                        {"type": "tool_use", "name", "input", "id"}]
             Responses: [{"type": "message", "text"}, {"type": "reasoning", "text"},
                         {"type": "function_call", "name", "arguments"}, {"type": "shell_call", "command": [...]}]
             Each block may carry "delay" (s before the block starts) and "chunk_delay" (s between its deltas).
    usage:   Messages {"input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
             "cache_creation": {"ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"}};
             Responses {"input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens"}
    stop_reason: Messages stop reason (default tool_use when a tool_use block is present, else end_turn)

Hardening hooks (per reply):
    status, retry_after   HTTP error (429/500/502/529...) with an API error body
    body, content_type    raw error body instead (e.g. an HTML or text 502 with an exception trace)
    hold_headers: s       sleep before the status line (a slow upstream header)
    stall: "headers" | "stream" (or True = "stream")
                          block before the status line, or after the first stream event, until
                          FakeUpstream.release() (or POST /__release) is called
    truncate_after: n     abrupt close (TCP reset) after n stream events: never message_stop / response.completed
    abort: True           abrupt close before any byte of the response
    stream_error: True    a mid-stream `event: error` (overloaded_error) after the first block, then end
    chunked: True         Transfer-Encoding: chunked framing for the stream (default: close-delimited)

Chat Completions ("chat" kind, /v1/chat/completions): blocks [{"type": "text", "text"}] stream as content deltas,
then a chunk with finish_reason (reply key "finish_reason", default "stop"), the include_usage chunk when the
request asks for it (usage {"prompt_tokens", "completion_tokens"}), then `data: [DONE]`.
Any block may carry "chunks": how many deltas its text is split into (default 3).

Every received request's record also carries "peer_closed" (time.time() when a write to the proxy failed because
the proxy had closed the connection: it stopped reading the upstream) and "ended" (when the handler finished).
FakeUpstream.refuse_connections() closes the listening socket (connections are refused) until
resume_connections().
"""
from __future__ import annotations

import collections
import hashlib
import json
import socket
import struct
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_MASK = {"x-api-key", "authorization", "cookie", "x-cc-token", "chatgpt-account-id", "proxy-authorization"}
#: Dual-upstream mode (scenarios dual_upstream, confused_deputy): the proxy's allow-list names two upstreams on this one
#: fake (the sandbox may bind only its own ports), told apart by the base path that replaces `/v1`.
PREFIXES = {"/fake-anthropic": "anthropic", "/fake-openai": "openai", "/fake-chatgpt": "chatgpt"}


def fingerprint(value: str) -> str:
    """A credential's fingerprint (sha256, 16 hex): what the fake keeps instead of the value."""
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:16]


def upstream_of(path: str) -> str:
    """Which upstream identity a request reached: `anthropic`, `openai` (dual mode) or `default` (legacy mode)."""
    for prefix, name in PREFIXES.items():
        if path == prefix or path.startswith(prefix + "/"):
            return name
    return "default"


def _sse(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


def _chunks(text: str, n: int = 3):
    if not text:
        return [""]
    size = max(1, -(-len(text) // n))
    return [text[i:i + size] for i in range(0, len(text), size)]


#: Fake outbound receivers on the same port (base path -> receiver name): an OTLP/HTTP collector and a webhook sink.
RECEIVERS = {"/fake-otlp": "otlp", "/fake-webhook": "webhook"}


class _Abort(Exception):
    """Stop the response here and reset the connection."""


class _PeerGone(Exception):
    """The proxy closed the connection while the fake was still writing."""


class FakeUpstream:
    def __init__(self, host: str, port: int):
        self.host, self.port = host, port
        self.queues = {"messages": collections.deque(), "responses": collections.deque(),
                       "chat": collections.deque()}
        self.received = []
        #: Outbound payloads posted to the fake receivers (/fake-otlp/..., /fake-webhook/...): the leakage harness
        #: scans them. Raw bytes, never parsed; kept across scenarios (clear() leaves them; clear_captured() drops).
        self.captured = []
        self._lock = threading.Lock()
        self._release = threading.Event()
        self.stalled = threading.Event()  # set while a reply is stalled (tests wait on it)
        self._server = None
        self._thread = None

    # ── scripting ──
    def enqueue(self, kind: str, *replies: dict):
        with self._lock:
            self.queues[kind].extend(replies)

    def clear(self):
        with self._lock:
            for q in self.queues.values():
                q.clear()
            self.received.clear()
        self._release.set()  # never leave a handler stalled across scenarios
        self._release = threading.Event()
        self.stalled.clear()

    def release(self):
        """Let every stalled reply continue."""
        self._release.set()

    def rearm(self):
        """After release(): let the next `stall` reply block again (a fresh release event)."""
        self._release.set()
        self._release = threading.Event()
        self.stalled.clear()

    def _next(self, kind: str):
        with self._lock:
            return self.queues[kind].popleft() if self.queues[kind] else None

    def captures(self, receiver: str = None):
        """[{receiver: otlp|webhook, path, headers, raw, t}] posted to the fake receivers."""
        with self._lock:
            return [dict(c) for c in self.captured if receiver is None or c["receiver"] == receiver]

    def clear_captured(self):
        with self._lock:
            self.captured.clear()

    def requests_for(self, kind: str, upstream: str | None = None):
        with self._lock:
            return [r for r in self.received if r["kind"] == kind and (upstream is None or r.get("upstream") == upstream)]

    def seen_by(self, upstream: str):
        """Every request (any kind) that reached this upstream identity."""
        with self._lock:
            return [r for r in self.received if r.get("upstream") == upstream]

    # ── server ──
    def start(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                path = self.path.split("?")[0]
                if path != "/__health":  # recorded like a POST (the dual scenarios check GETs never cross over)
                    rec = {"kind": "get", "path": path, "t": time.time(), "peer_closed": None, "ended": time.time(),
                           "upstream": upstream_of(path), "body": None,
                           "headers": {k.lower(): ("***" if k.lower() in _MASK else v) for k, v in self.headers.items()},
                           "cred_fp": [(k.lower(), fingerprint(v)) for k, v in self.headers.items() if k.lower() in _MASK]}
                    with outer._lock:
                        outer.received.append(rec)
                self._json(200, {"ok": True, "fake": "cc-sandbox-e2e"})

            def do_POST(self):
                n = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(n) if n else b""
                path = self.path.split("?")[0]
                if path == "/__release":
                    outer.release()
                    return self._json(200, {"released": True})
                for prefix, receiver in RECEIVERS.items():
                    if path == prefix or path.startswith(prefix + "/"):
                        hdrs = {k.lower(): ("***" if k.lower() in _MASK else v) for k, v in self.headers.items()}
                        with outer._lock:
                            outer.captured.append({"receiver": receiver, "path": path, "headers": hdrs, "raw": raw,
                                                   "t": time.time()})
                        ctype = "application/x-protobuf" if receiver == "otlp" else "application/json"
                        return self._raw(200, b"" if receiver == "otlp" else b"{}", ctype)
                try:
                    body = json.loads(raw or b"{}")
                except Exception:
                    body = {"_raw": raw[:200].decode("utf-8", "replace")}
                kind = "responses" if path.endswith(("/responses", "/responses/compact")) else (
                    "messages" if path.endswith("/messages") else (
                        "chat" if path.endswith("/chat/completions") else "other"))
                hdrs = {k.lower(): ("***" if k.lower() in _MASK else v) for k, v in self.headers.items()}
                creds = [(k.lower(), fingerprint(v)) for k, v in self.headers.items() if k.lower() in _MASK]
                rec = {"kind": kind, "path": path, "headers": hdrs, "body": body, "t": time.time(),
                       "peer_closed": None, "ended": None, "upstream": upstream_of(path), "cred_fp": creds}
                self._rec = rec
                with outer._lock:
                    outer.received.append(rec)
                try:
                    self._serve(kind, path, body)
                finally:
                    rec["ended"] = time.time()

            def _serve(self, kind, path, body):
                if path.endswith("/count_tokens"):
                    return self._json(200, {"input_tokens": 42})
                if kind == "other":
                    return self._json(404, {"type": "error", "error": {"type": "not_found_error",
                                                                      "message": path}})
                reply = outer._next(kind) or {"blocks": [{"type": "message" if kind == "responses" else "text",
                                                          "text": "ok from fake upstream"}]}
                self.reply = reply
                self._events = 0
                try:
                    if reply.get("abort"):
                        raise _Abort()
                    if reply.get("hold_headers"):
                        time.sleep(float(reply["hold_headers"]))
                    if reply.get("stall") == "headers":
                        self._stall()
                    status = int(reply.get("status", 200))
                    if status >= 400:
                        return self._error(kind, status, reply)
                    stream = bool(body.get("stream")) if isinstance(body, dict) else False
                    model = (body.get("model") if isinstance(body, dict) else None) or "claude-sonnet-4-5"
                    if kind == "messages":
                        self._messages(reply, model, stream)
                    elif kind == "chat":
                        self._chat(reply, model, stream, body if isinstance(body, dict) else {})
                    else:
                        self._responses(reply, model, stream)
                except _Abort:
                    self._reset()
                except _PeerGone:
                    self.close_connection = True

            # ── helpers ──
            def _stall(self):
                outer.stalled.set()
                outer._release.wait(timeout=120)

            def _reset(self):
                """Abrupt close: SO_LINGER 0 sends a TCP reset instead of an orderly FIN."""
                self.close_connection = True
                try:
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    self.connection.close()
                except Exception:
                    pass

            def finish(self):
                try:
                    super().finish()
                except Exception:
                    pass

            def _json(self, status, obj, extra=None):
                self._raw(status, json.dumps(obj).encode(), "application/json", extra)

            def _raw(self, status, data, ctype, extra=None):
                self.send_response(status)
                self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(data)))
                self.send_header("request-id", "req_fake_" + uuid.uuid4().hex[:12])
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _error(self, kind, status, reply):
                extra = {"retry-after": str(reply["retry_after"])} if reply.get("retry_after") else None
                if "body" in reply:
                    b = reply["body"]
                    return self._raw(status, b if isinstance(b, bytes) else str(b).encode(),
                                     reply.get("content_type", "text/plain"), extra)
                etype = {429: "rate_limit_error", 500: "api_error", 529: "overloaded_error"}.get(status, "api_error")
                if kind == "messages":
                    body = {"type": "error", "error": {"type": etype, "message": f"fake {status}"}}
                else:
                    body = {"error": {"type": etype, "code": etype, "message": f"fake {status}"}}
                self._json(status, body, extra)

            def _start_stream(self):
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("cache-control", "no-cache")
                self._chunked = bool(self.reply.get("chunked"))
                if self._chunked:
                    self.send_header("transfer-encoding", "chunked")
                else:
                    self.send_header("connection", "close")
                self.end_headers()
                self.close_connection = True

            def _emit(self, event, data):
                """One SSE event, with the truncate / stall hooks applied."""
                self._emit_bytes(_sse(event, data))

            def _emit_bytes(self, b):
                limit = self.reply.get("truncate_after")
                if limit is not None and self._events >= int(limit):
                    # a short pause first: on Windows a reset right after the write can discard bytes the proxy
                    # has not read yet (the scenario would test the race, not the proxy)
                    time.sleep(float(self.reply.get("reset_delay", 0.05)))
                    raise _Abort()
                if self._chunked:
                    b = f"{len(b):x}\r\n".encode() + b + b"\r\n"
                try:
                    self.wfile.write(b)
                    self.wfile.flush()
                except OSError:  # the proxy closed the upstream connection: it stopped reading
                    if self._rec["peer_closed"] is None:
                        self._rec["peer_closed"] = time.time()
                    raise _PeerGone()
                self._events += 1
                if self._events == 1 and self.reply.get("stall") in (True, "stream"):
                    self._stall()

            def _end_stream(self):
                if self._chunked:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()

            # Anthropic Messages
            def _messages(self, reply, model, stream):
                blocks = reply.get("blocks") or []
                u = dict(reply.get("usage") or {})
                usage = {"input_tokens": u.get("input_tokens", 120), "output_tokens": u.get("output_tokens", 30),
                         "cache_read_input_tokens": u.get("cache_read_input_tokens", 0),
                         "cache_creation_input_tokens": u.get("cache_creation_input_tokens", 0)}
                if "cache_creation" in u:
                    usage["cache_creation"] = u["cache_creation"]
                content = []
                for b in blocks:
                    if b["type"] == "text":
                        content.append({"type": "text", "text": b.get("text", "")})
                    elif b["type"] == "thinking":
                        content.append({"type": "thinking", "thinking": b.get("thinking", ""),
                                        "signature": b.get("signature", "sig_fake")})
                    elif b["type"] == "tool_use":
                        b.setdefault("id", "toolu_" + uuid.uuid4().hex[:20])
                        content.append({"type": "tool_use", "id": b["id"], "name": b["name"],
                                        "input": b.get("input", {})})
                stop = reply.get("stop_reason") or ("tool_use" if any(c["type"] == "tool_use" for c in content)
                                                    else "end_turn")
                mid = "msg_fake_" + uuid.uuid4().hex[:16]
                if not stream:
                    for b in blocks:
                        time.sleep(float(b.get("delay", 0)))
                    return self._json(200, {"id": mid, "type": "message", "role": "assistant", "model": model,
                                            "content": content, "stop_reason": stop, "stop_sequence": None,
                                            "usage": usage})
                self._start_stream()
                e = self._emit
                e("message_start", {"type": "message_start", "message": {
                    "id": mid, "type": "message", "role": "assistant", "model": model, "content": [],
                    "stop_reason": None, "stop_sequence": None, "usage": dict(usage, output_tokens=1)}})
                e("ping", {"type": "ping"})
                for i, (b, c) in enumerate(zip(blocks, content)):
                    time.sleep(float(b.get("delay", 0)))
                    cd = float(b.get("chunk_delay", 0))
                    if c["type"] == "text":
                        e("content_block_start", {"type": "content_block_start", "index": i,
                                                  "content_block": {"type": "text", "text": ""}})
                        for part in _chunks(c["text"], int(b.get("chunks", 3))):
                            e("content_block_delta", {"type": "content_block_delta", "index": i,
                                                      "delta": {"type": "text_delta", "text": part}})
                            time.sleep(cd)
                    elif c["type"] == "thinking":
                        e("content_block_start", {"type": "content_block_start", "index": i, "content_block": {
                            "type": "thinking", "thinking": "", "signature": ""}})
                        for part in _chunks(c["thinking"]):
                            e("content_block_delta", {"type": "content_block_delta", "index": i,
                                                      "delta": {"type": "thinking_delta", "thinking": part}})
                            time.sleep(cd)
                        e("content_block_delta", {"type": "content_block_delta", "index": i,
                                                  "delta": {"type": "signature_delta", "signature": c["signature"]}})
                    else:
                        e("content_block_start", {"type": "content_block_start", "index": i, "content_block": {
                            "type": "tool_use", "id": c["id"], "name": c["name"], "input": {}}})
                        for part in _chunks(json.dumps(c["input"])):
                            e("content_block_delta", {"type": "content_block_delta", "index": i,
                                                      "delta": {"type": "input_json_delta", "partial_json": part}})
                            time.sleep(cd)
                    e("content_block_stop", {"type": "content_block_stop", "index": i})
                    if reply.get("stream_error"):
                        e("error", {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
                        return self._end_stream()
                # Like the live API, the final usage repeats the input and cache counts (cumulative, not deltas).
                final = {k: v for k, v in usage.items() if k != "cache_creation"}
                e("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                                    "usage": final})
                e("message_stop", {"type": "message_stop"})
                self._end_stream()

            # OpenAI Responses (Codex)
            def _responses(self, reply, model, stream):
                u = reply.get("usage") or {}
                usage = {"input_tokens": u.get("input_tokens", 200), "output_tokens": u.get("output_tokens", 40),
                         "input_tokens_details": {"cached_tokens": u.get("cached_tokens", 0)},
                         "output_tokens_details": {"reasoning_tokens": u.get("reasoning_tokens", 0)}}
                usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
                items = []
                for b in reply.get("blocks") or []:
                    iid = b.get("id") or ("item_" + uuid.uuid4().hex[:12])
                    t = b["type"]
                    if t == "message":
                        items.append({"type": "message", "id": iid, "role": "assistant", "status": "completed",
                                      "content": [{"type": "output_text", "text": b.get("text", ""),
                                                   "annotations": []}]})
                    elif t == "reasoning":
                        items.append({"type": "reasoning", "id": iid, "summary": [
                            {"type": "summary_text", "text": b.get("text", "")}]})
                    elif t == "function_call":
                        args = b.get("arguments", {})
                        items.append({"type": "function_call", "id": iid, "status": "completed",
                                      "call_id": b.get("call_id") or ("call_" + uuid.uuid4().hex[:12]),
                                      "name": b["name"],
                                      "arguments": args if isinstance(args, str) else json.dumps(args)})
                    elif t in ("shell_call", "local_shell_call"):
                        items.append({"type": t, "id": iid, "status": "completed",
                                      "call_id": b.get("call_id") or ("call_" + uuid.uuid4().hex[:12]),
                                      "action": {"type": "exec", "command": b.get("command", ["ls"])}})
                rid = "resp_fake_" + uuid.uuid4().hex[:16]
                resp = {"id": rid, "object": "response", "created_at": int(time.time()), "model": model,
                        "status": "completed", "output": items, "usage": usage}
                if not stream:
                    return self._json(200, resp)
                self._start_stream()
                seq = 0

                def ev(name, data):
                    nonlocal seq
                    self._emit(name, dict(data, type=name, sequence_number=seq))
                    seq += 1

                ev("response.created", {"response": dict(resp, status="in_progress", output=[], usage=None)})
                ev("response.in_progress", {"response": dict(resp, status="in_progress", output=[], usage=None)})
                for i, (b, item) in enumerate(zip(reply.get("blocks") or [], items)):
                    time.sleep(float(b.get("delay", 0)))
                    cd = float(b.get("chunk_delay", 0))
                    ev("response.output_item.added", {"output_index": i, "item": dict(item, status="in_progress")})
                    if item["type"] == "message":
                        text = item["content"][0]["text"]
                        part0 = {"type": "output_text", "text": "", "annotations": []}
                        ev("response.content_part.added", {"output_index": i, "item_id": item["id"],
                                                           "content_index": 0, "part": part0})
                        for part in _chunks(text, int(b.get("chunks", 3))):
                            ev("response.output_text.delta", {"output_index": i, "item_id": item["id"],
                                                              "content_index": 0, "delta": part})
                            time.sleep(cd)
                        ev("response.output_text.done", {"output_index": i, "item_id": item["id"],
                                                         "content_index": 0, "text": text})
                        ev("response.content_part.done", {"output_index": i, "item_id": item["id"],
                                                          "content_index": 0, "part": item["content"][0]})
                    elif item["type"] == "function_call":
                        for part in _chunks(item["arguments"]):
                            ev("response.function_call_arguments.delta", {"output_index": i, "item_id": item["id"],
                                                                          "delta": part})
                            time.sleep(cd)
                        ev("response.function_call_arguments.done", {"output_index": i, "item_id": item["id"],
                                                                     "arguments": item["arguments"]})
                    elif item["type"] == "reasoning":
                        text = item["summary"][0]["text"]
                        ev("response.reasoning_summary_part.added", {"output_index": i, "item_id": item["id"],
                                                                     "summary_index": 0,
                                                                     "part": {"type": "summary_text", "text": ""}})
                        for part in _chunks(text, int(b.get("chunks", 3))):
                            ev("response.reasoning_summary_text.delta", {"output_index": i, "item_id": item["id"],
                                                                         "summary_index": 0, "delta": part})
                            time.sleep(cd)
                        ev("response.reasoning_summary_text.done", {"output_index": i, "item_id": item["id"],
                                                                    "summary_index": 0, "text": text})
                        ev("response.reasoning_summary_part.done", {"output_index": i, "item_id": item["id"],
                                                                    "summary_index": 0, "part": item["summary"][0]})
                    ev("response.output_item.done", {"output_index": i, "item": item})
                    if reply.get("stream_error"):
                        ev("error", {"code": "server_is_overloaded", "message": "Overloaded", "param": None})
                        return self._end_stream()
                ev("response.completed", {"response": resp})
                self._end_stream()

            # OpenAI Chat Completions
            def _chat(self, reply, model, stream, body):
                u = reply.get("usage") or {}
                usage = {"prompt_tokens": u.get("prompt_tokens", 150),
                         "completion_tokens": u.get("completion_tokens", 20)}
                usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
                blocks = reply.get("blocks") or []
                text = "".join(b.get("text", "") for b in blocks)
                cid = "chatcmpl-fake" + uuid.uuid4().hex[:12]
                created = int(time.time())
                finish = reply.get("finish_reason", "stop")
                if not stream:
                    for b in blocks:
                        time.sleep(float(b.get("delay", 0)))
                    return self._json(200, {"id": cid, "object": "chat.completion", "created": created,
                                            "model": model, "usage": usage, "choices": [{
                                                "index": 0, "finish_reason": finish,
                                                "message": {"role": "assistant", "content": text}}]})
                self._start_stream()

                def chunk(choices, **extra):
                    d = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                         "choices": choices, **extra}
                    self._emit_bytes(f"data: {json.dumps(d)}\n\n".encode())

                chunk([{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}])
                for b in blocks:
                    time.sleep(float(b.get("delay", 0)))
                    for part in _chunks(b.get("text", ""), int(b.get("chunks", 3))):
                        chunk([{"index": 0, "delta": {"content": part}, "finish_reason": None}])
                        time.sleep(float(b.get("chunk_delay", 0)))
                chunk([{"index": 0, "delta": {}, "finish_reason": finish}])
                if (body.get("stream_options") or {}).get("include_usage"):
                    chunk([], usage=usage)
                self._emit_bytes(b"data: [DONE]\n\n")
                self._end_stream()

        class Server(ThreadingHTTPServer):
            def handle_error(self, request, client_address):  # aborted / reset sockets are expected here
                pass

        self._server = Server((self.host, self.port), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, name="fake-upstream", daemon=True)
        self._thread.start()
        return self

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def refuse_connections(self):
        """Close the listening socket: a connection to the fake's port is refused (an unreachable upstream)."""
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def resume_connections(self):
        """Listen again on the same port, with the same queues and records."""
        if self._server is None:
            self.start()

    def stop(self):
        self._release.set()
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
