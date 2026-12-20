"""Scripted LLM provider for the integration demo: no real model, no network, no spend.

Answers Anthropic /v1/messages and OpenAI /v1/chat/completions + /v1/responses (plain and SSE streaming) with a fixed
reply. Logs each request it receives (path, model, a header subset with credentials masked) as JSON lines to the file
named by argv[2], so the demo can prove that a refused call never reached the provider.

Usage: python scripted_provider.py PORT LOG
"""
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(sys.argv[1])
LOG = sys.argv[2]
TEXT = "pong from the scripted provider"


def log(rec):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _sse(self, events):
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("connection", "close")
        self.end_headers()
        for name, data in events:
            chunk = (f"event: {name}\n" if name else "") + f"data: {data if isinstance(data, str) else json.dumps(data)}\n\n"
            self.wfile.write(chunk.encode())
            self.wfile.flush()
        self.close_connection = True

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            return self._send(200, {"object": "list", "data": [{"id": "gpt-4o-mini", "object": "model"}, {"id": "claude-sonnet-4-5", "type": "model"}]})
        self._send(200, {"ok": True})

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        hdr = {k.lower(): ("<set>" if k.lower() in ("authorization", "x-api-key", "x-cc-token") else v) for k, v in self.headers.items()
               if k.lower() in ("authorization", "x-api-key", "user-agent", "anthropic-version", "x-cc-app", "x-stainless-lang", "x-cc-token")}
        log({"t": time.time(), "path": self.path, "model": body.get("model"), "stream": bool(body.get("stream")), "headers": hdr})
        model = body.get("model") or "fake"
        p = self.path.split("?")[0]
        if p.endswith("/messages"):
            if p.endswith("/count_tokens"):
                return self._send(200, {"input_tokens": 10})
            msg = {"id": "msg_scripted1", "type": "message", "role": "assistant", "model": model,
                   "content": [{"type": "text", "text": TEXT}], "stop_reason": "end_turn", "stop_sequence": None,
                   "usage": {"input_tokens": 10, "output_tokens": 5}}
            if not body.get("stream"):
                return self._send(200, msg)
            start = dict(msg, content=[], stop_reason=None, usage={"input_tokens": 10, "output_tokens": 1})
            return self._sse([
                ("message_start", {"type": "message_start", "message": start}),
                ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": TEXT}}),
                ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 5}}),
                ("message_stop", {"type": "message_stop"}),
            ])
        if p.endswith("/chat/completions"):
            created = int(time.time())
            if not body.get("stream"):
                return self._send(200, {"id": "chatcmpl-fake", "object": "chat.completion", "created": created, "model": model,
                                        "choices": [{"index": 0, "message": {"role": "assistant", "content": TEXT},
                                                     "finish_reason": "stop", "logprobs": None}],
                                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})
            base = {"id": "chatcmpl-fake", "object": "chat.completion.chunk", "created": created, "model": model}
            ev = [(None, dict(base, choices=[{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}])),
                  (None, dict(base, choices=[{"index": 0, "delta": {"content": TEXT}, "finish_reason": None}])),
                  (None, dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])),
                  (None, dict(base, choices=[], usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})),
                  (None, "[DONE]")]
            return self._sse(ev)
        if p.endswith("/responses"):
            item = {"id": "msg_fake", "type": "message", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": TEXT, "annotations": []}]}
            resp = {"id": "resp_fake", "object": "response", "created_at": int(time.time()), "model": model, "status": "completed",
                    "output": [item], "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
                    "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
                              "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}}
            if not body.get("stream"):
                return self._send(200, resp)
            inprog = dict(resp, status="in_progress", output=[])
            return self._sse([
                ("response.created", {"type": "response.created", "response": inprog, "sequence_number": 0}),
                ("response.output_item.added", {"type": "response.output_item.added", "output_index": 0, "item": dict(item, content=[], status="in_progress"), "sequence_number": 1}),
                ("response.content_part.added", {"type": "response.content_part.added", "item_id": "msg_fake", "output_index": 0, "content_index": 0, "part": {"type": "output_text", "text": "", "annotations": []}, "sequence_number": 2}),
                ("response.output_text.delta", {"type": "response.output_text.delta", "item_id": "msg_fake", "output_index": 0, "content_index": 0, "delta": TEXT, "logprobs": [], "sequence_number": 3}),
                ("response.output_text.done", {"type": "response.output_text.done", "item_id": "msg_fake", "output_index": 0, "content_index": 0, "text": TEXT, "logprobs": [], "sequence_number": 4}),
                ("response.content_part.done", {"type": "response.content_part.done", "item_id": "msg_fake", "output_index": 0, "content_index": 0, "part": item["content"][0], "sequence_number": 5}),
                ("response.output_item.done", {"type": "response.output_item.done", "output_index": 0, "item": item, "sequence_number": 6}),
                ("response.completed", {"type": "response.completed", "response": resp, "sequence_number": 7}),
            ])
        if p.endswith("/embeddings"):
            return self._send(200, {"object": "list", "data": [{"object": "embedding", "index": 0, "embedding": [0.1] * 8}],
                                    "model": model, "usage": {"prompt_tokens": 1, "total_tokens": 1}})
        self._send(404, {"error": {"message": "fake provider: unknown path " + self.path}})


class Server(ThreadingHTTPServer):
    allow_reuse_address = False  # Windows would otherwise let two servers share the port silently
    daemon_threads = True


Server(("127.0.0.1", PORT), H).serve_forever()
