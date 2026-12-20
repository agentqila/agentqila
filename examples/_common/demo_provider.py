"""The scripted provider of the demos: the ONE stand-in, and it says so everywhere.

It replaces the model provider only. Everything between your agent and the provider (the compiler, the secret guard,
budgets, tool checks, ingest, the dashboard rows) is the real code.

What it does, so a real agent loop runs end to end without a key:

- speaks OpenAI chat completions (`/v1/chat/completions`, also streamed), Anthropic messages (`/v1/messages`, also
  streamed), Bedrock Converse (`/model/<id>/converse`) and Gemini `generateContent`;
- when the request offers tools and the conversation has no tool result yet, it answers with ONE tool call (the first
  tool offered, arguments filled from the schema), so the framework runs its own tool, and the tool's real output (a large
  JSON list) comes back in the next request, which is what the compiler compresses;
- otherwise it answers with a short text that begins `[scripted provider]` and states how many input tokens it received;
- its token counts are its own estimate (len of the canonical request JSON / 4) of the bytes it was sent. They are
  not a real tokenizer; "before" and "after" are both measured by this same rule, so the difference is real bytes that
  did not reach the provider.

Every reply carries the header `x-cc-scripted-provider: 1`.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

LABEL = "[scripted provider]"
LOOPBACK = "127.0.0.1"


def _sample_args(schema: Any) -> dict:
    out: dict = {}
    props = (schema or {}).get("properties") or {}
    for name in (schema or {}).get("required") or list(props)[:1]:
        t = (props.get(name) or {}).get("type")
        out[name] = 1 if t == "integer" else 1.0 if t == "number" else True if t == "boolean" else [] if t == "array" else "customers"
    return out


def _first_tool(body: dict, route: str) -> tuple:
    """(name, args) of the first tool offered, or (None, None)."""
    tools = body.get("tools") or []
    if route == "gemini":
        decls = [d for t in tools for d in (t.get("functionDeclarations") or t.get("function_declarations") or [])]
        if decls:
            return decls[0].get("name"), _sample_args(decls[0].get("parameters"))
        return None, None
    if route == "bedrock":
        specs = [t.get("toolSpec") for t in ((body.get("toolConfig") or {}).get("tools") or []) if t.get("toolSpec")]
        if specs:
            return specs[0].get("name"), _sample_args((specs[0].get("inputSchema") or {}).get("json"))
        return None, None
    if not tools:
        return None, None
    t = tools[0]
    if route == "responses":
        return t.get("name"), _sample_args(t.get("parameters"))
    if route == "anthropic":
        return t.get("name"), _sample_args(t.get("input_schema"))
    fn = t.get("function") or t  # chat completions nests under "function"
    return fn.get("name"), _sample_args(fn.get("parameters"))


def _has_tool_result(body: dict, route: str) -> bool:
    if route == "gemini":
        return any("functionResponse" in p or "function_response" in p for c in body.get("contents") or [] for p in c.get("parts") or [])
    if route == "bedrock":
        return any("toolResult" in b for m in body.get("messages") or [] for b in m.get("content") or [] if isinstance(b, dict))
    if route == "responses":
        return any(isinstance(i, dict) and i.get("type") == "function_call_output" for i in (body.get("input") if isinstance(body.get("input"), list) else []))
    msgs = body.get("messages") or []
    if route == "anthropic":
        return any(isinstance(m.get("content"), list) and any(b.get("type") == "tool_result" for b in m["content"] if isinstance(b, dict))
                   for m in msgs)
    return any(m.get("role") == "tool" for m in msgs)


def _route(path: str) -> str:
    if path.split("?")[0].endswith("/responses"):
        return "responses"
    if "/messages" in path:
        return "anthropic"
    if ":generateContent" in path or ":streamGenerateContent" in path:
        return "gemini"
    if "/converse" in path:
        return "bedrock"
    return "openai"


class DemoProvider:
    """`DemoProvider().start()`; `.url`, `.calls`, `.received_tokens`, `.log`, `.bodies`, `.stop()`."""

    def __init__(self, port: int = 0):
        self.calls = 0
        self.received_tokens = 0
        self.tool_calls_scripted = 0
        self.log: list = []
        self.bodies: list = []
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a: Any) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802 - a liveness probe for humans
                self._send(200, {"scripted_provider": True, "calls": owner.calls})

            def _send(self, status: int, obj: Any) -> None:
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("x-cc-scripted-provider", "1")
                self.end_headers()
                self.wfile.write(data)

            def _sse(self, events: list) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("x-cc-scripted-provider", "1")
                self.send_header("Connection", "close")
                self.end_headers()
                for name, payload in events:
                    chunk = (f"event: {name}\n" if name else "") + "data: " + (payload if isinstance(payload, str) else json.dumps(payload)) + "\n\n"
                    self.wfile.write(chunk.encode())
                self.wfile.flush()
                self.close_connection = True

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    body = {}
                canon = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode() if body else raw
                tokens = max(1, len(canon) // 4)
                route = _route(self.path)
                name, args = (None, None) if _has_tool_result(body, route) else _first_tool(body, route)
                with owner._lock:
                    owner.calls += 1
                    owner.received_tokens += tokens
                    owner.tool_calls_scripted += 1 if name else 0
                    owner.log.append({"path": self.path, "input_tokens": tokens})
                    owner.bodies.append(raw)
                text = f"{LABEL} received about {tokens} input tokens."
                stream = bool(body.get("stream")) or ":streamGenerateContent" in self.path
                model = body.get("model") or "scripted-model"
                if route == "anthropic":
                    content = ([{"type": "tool_use", "id": f"toolu_{owner.calls}", "name": name, "input": args}] if name
                               else [{"type": "text", "text": text}])
                    usage = {"input_tokens": tokens, "output_tokens": 24}
                    stop = "tool_use" if name else "end_turn"
                    if stream:
                        blk = ({"type": "tool_use", "id": f"toolu_{owner.calls}", "name": name, "input": {}} if name
                               else {"type": "text", "text": ""})
                        delta = ({"type": "input_json_delta", "partial_json": json.dumps(args)} if name
                                 else {"type": "text_delta", "text": text})
                        self._sse([
                            ("message_start", {"type": "message_start", "message": {"id": "msg_scripted", "type": "message", "role": "assistant",
                                                                                   "model": model, "content": [], "stop_reason": None, "stop_sequence": None,
                                                                                   "usage": {"input_tokens": tokens, "output_tokens": 1}}}),
                            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": blk}),
                            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta}),
                            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 24}}),
                            ("message_stop", {"type": "message_stop"})])
                        return
                    self._send(200, {"id": "msg_scripted", "type": "message", "role": "assistant", "model": model, "content": content,
                                     "stop_reason": stop, "stop_sequence": None, "usage": usage})
                elif route == "responses":
                    out = ([{"type": "function_call", "id": f"fc_{owner.calls}", "call_id": f"call_{owner.calls}", "name": name,
                             "arguments": json.dumps(args), "status": "completed"}] if name else
                           [{"type": "message", "id": f"msg_{owner.calls}", "role": "assistant", "status": "completed",
                             "content": [{"type": "output_text", "text": text, "annotations": []}]}])
                    self._send(200, {"id": "resp_scripted", "object": "response", "created_at": 0, "status": "completed", "model": model,
                                     "output": out, "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
                                     "usage": {"input_tokens": tokens, "output_tokens": 24, "total_tokens": tokens + 24,
                                               "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}})
                elif route == "bedrock":
                    content = ([{"toolUse": {"toolUseId": f"tu_{owner.calls}", "name": name, "input": args}}] if name else [{"text": text}])
                    self._send(200, {"output": {"message": {"role": "assistant", "content": content}},
                                     "stopReason": "tool_use" if name else "end_turn",
                                     "usage": {"inputTokens": tokens, "outputTokens": 24, "totalTokens": tokens + 24},
                                     "metrics": {"latencyMs": 1}})
                elif route == "gemini":
                    part = {"functionCall": {"name": name, "args": args}} if name else {"text": text}
                    resp = {"candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP", "index": 0}],
                            "usageMetadata": {"promptTokenCount": tokens, "candidatesTokenCount": 24, "totalTokenCount": tokens + 24},
                            "modelVersion": model}
                    if ":streamGenerateContent" in self.path:
                        if "alt=sse" in self.path:
                            self._sse([(None, resp)])
                        else:
                            self._send(200, [resp])
                        return
                    self._send(200, resp)
                else:
                    msg: dict = {"role": "assistant", "content": None if name else text}
                    if name:
                        msg["tool_calls"] = [{"id": f"call_{owner.calls}", "type": "function",
                                              "function": {"name": name, "arguments": json.dumps(args)}}]
                    usage = {"prompt_tokens": tokens, "completion_tokens": 24, "total_tokens": tokens + 24}
                    finish = "tool_calls" if name else "stop"
                    if stream:
                        base = {"id": "chatcmpl-scripted", "object": "chat.completion.chunk", "created": 0, "model": model}
                        delta = ({"role": "assistant", "tool_calls": [{"index": 0, "id": f"call_{owner.calls}", "type": "function",
                                                                       "function": {"name": name, "arguments": json.dumps(args)}}]}
                                 if name else {"role": "assistant", "content": text})
                        self._sse([(None, {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}),
                                   (None, {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}),
                                   (None, {**base, "choices": [], "usage": usage}),
                                   (None, "[DONE]")])
                        return
                    self._send(200, {"id": "chatcmpl-scripted", "object": "chat.completion", "created": 0, "model": model,
                                     "choices": [{"index": 0, "message": msg, "finish_reason": finish}], "usage": usage})

        self._server = ThreadingHTTPServer((LOOPBACK, port), Handler)
        self._server.daemon_threads = True
        self._server.handle_error = lambda *a: None  # a client that hangs up mid-request is not worth a traceback
        self.port = self._server.server_address[1]
        self.url = f"http://{LOOPBACK}:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> "DemoProvider":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
