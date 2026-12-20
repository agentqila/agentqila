"""A local fake model provider for the proxy load test. No real provider is ever called; cost is zero.

Speaks the Anthropic Messages (`POST /v1/messages`) and OpenAI chat-completions (`POST /v1/chat/completions`) wire
formats, non-streaming JSON or SSE (`"stream": true`). Knobs (flags, or per request via headers, which win):

  --latency-ms      time before the first byte of the reply (header `x-stub-latency-ms`)           default 50
  --reply-bytes     size of the reply text (header `x-stub-reply-bytes`)                            default 200
  --stream-chunks   number of SSE text deltas, spread over --stream-ms (header `x-stub-chunks`)     default 8
  --stream-ms       total time the stream takes after the first byte                                default 100

HTTP/1.1 with keep-alive, one thread per connection. `GET /__stub_stats` returns request counts, the number of
connections accepted (requests / connections shows whether the proxy reuses its upstream connections) and the request
body size statistics (what the proxy forwarded: used to check that compression ran). Run: `python stub_upstream.py --port 0`
prints `STUB_LISTENING <port>` once bound (port 0 = a free port).
"""
from __future__ import annotations

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.n = 0
        self.connections = 0  # TCP connections accepted
        self.by_path = {}
        self.body_bytes = []  # last 2000 request body sizes

    def note(self, path, size):
        with self.lock:
            self.n += 1
            self.by_path[path] = self.by_path.get(path, 0) + 1
            self.body_bytes.append(size)
            if len(self.body_bytes) > 2000:
                del self.body_bytes[:1000]

    def connected(self):
        with self.lock:
            self.connections += 1

    def snapshot(self):
        with self.lock:
            b = sorted(self.body_bytes)
            return {"requests": self.n, "connections": self.connections, "by_path": dict(self.by_path),
                    "body_bytes_min": b[0] if b else 0, "body_bytes_median": b[len(b) // 2] if b else 0,
                    "body_bytes_max": b[-1] if b else 0}


def reply_text(n: int) -> str:
    base = "The stub provider says hello. "
    return (base * (n // len(base) + 1))[:max(1, n)]


def sse(event, data) -> bytes:
    head = f"event: {event}\n" if event else ""
    return (head + "data: " + json.dumps(data) + "\n\n").encode()


def make_handler(cfg, stats):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "stub-upstream"

        def log_message(self, *a):
            pass

        def setup(self):
            super().setup()
            stats.connected()

        def _num(self, header, default, cast=float):
            v = self.headers.get(header)
            try:
                return cast(v) if v is not None else default
            except ValueError:
                return default

        def do_GET(self):
            if self.path.startswith("/__stub_stats"):
                body = json.dumps(stats.snapshot()).encode()
            else:
                body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            path = self.path.split("?")[0]
            stats.note(path, len(raw))
            try:
                req = json.loads(raw or b"{}")
            except ValueError:
                req = {}
            model = req.get("model", "stub-model") if isinstance(req, dict) else "stub-model"
            stream = bool(isinstance(req, dict) and req.get("stream"))
            lat = self._num("x-stub-latency-ms", cfg["latency_ms"]) / 1000.0
            size = self._num("x-stub-reply-bytes", cfg["reply_bytes"], int)
            chunks = max(1, self._num("x-stub-chunks", cfg["stream_chunks"], int))
            text = reply_text(size)
            anthropic = path.endswith("/v1/messages")
            openai = path.endswith("/chat/completions")
            if not (anthropic or openai):
                self.send_error(404)
                return
            in_tok = max(1, len(raw) // 4)
            out_tok = max(1, size // 4)
            time.sleep(lat)
            if not stream:
                if anthropic:
                    obj = {"id": "msg_stub", "type": "message", "role": "assistant", "model": model,
                           "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                           "stop_sequence": None, "usage": {"input_tokens": in_tok, "output_tokens": out_tok}}
                else:
                    obj = {"id": "chatcmpl-stub", "object": "chat.completion", "created": int(time.time()),
                           "model": model, "choices": [{"index": 0, "finish_reason": "stop",
                                                        "message": {"role": "assistant", "content": text}}],
                           "usage": {"prompt_tokens": in_tok, "completion_tokens": out_tok,
                                     "total_tokens": in_tok + out_tok}}
                body = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            # streaming: chunked transfer, SSE
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            def put(b: bytes):
                self.wfile.write(f"{len(b):x}\r\n".encode() + b + b"\r\n")
                self.wfile.flush()

            step = max(1, len(text) // chunks)
            pieces = [text[i:i + step] for i in range(0, len(text), step)]
            gap = cfg["stream_ms"] / 1000.0 / max(1, len(pieces))
            if anthropic:
                put(sse("message_start", {"type": "message_start", "message": {
                    "id": "msg_stub", "type": "message", "role": "assistant", "model": model, "content": [],
                    "stop_reason": None, "usage": {"input_tokens": in_tok, "output_tokens": 1}}}))
                put(sse("content_block_start", {"type": "content_block_start", "index": 0,
                                                "content_block": {"type": "text", "text": ""}}))
                for p in pieces:
                    time.sleep(gap)
                    put(sse("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                    "delta": {"type": "text_delta", "text": p}}))
                put(sse("content_block_stop", {"type": "content_block_stop", "index": 0}))
                put(sse("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn",
                                                                             "stop_sequence": None},
                                          "usage": {"output_tokens": out_tok}}))
                put(sse("message_stop", {"type": "message_stop"}))
            else:
                base = {"id": "chatcmpl-stub", "object": "chat.completion.chunk", "created": int(time.time()),
                        "model": model}
                put(sse(None, {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""},
                                                    "finish_reason": None}]}))
                for p in pieces:
                    time.sleep(gap)
                    put(sse(None, {**base, "choices": [{"index": 0, "delta": {"content": p},
                                                        "finish_reason": None}]}))
                put(sse(None, {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                               "usage": {"prompt_tokens": in_tok, "completion_tokens": out_tok,
                                         "total_tokens": in_tok + out_tok}}))
                put(b"data: [DONE]\n\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    return H


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 512


def build(host="127.0.0.1", port=0, latency_ms=50.0, reply_bytes=200, stream_chunks=8, stream_ms=100.0):
    cfg = {"latency_ms": latency_ms, "reply_bytes": reply_bytes, "stream_chunks": stream_chunks,
           "stream_ms": stream_ms}
    stats = Stats()
    return Server((host, port), make_handler(cfg, stats)), stats


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--latency-ms", type=float, default=50.0)
    ap.add_argument("--reply-bytes", type=int, default=200)
    ap.add_argument("--stream-chunks", type=int, default=8)
    ap.add_argument("--stream-ms", type=float, default=100.0)
    a = ap.parse_args(argv)
    srv, _ = build(a.host, a.port, a.latency_ms, a.reply_bytes, a.stream_chunks, a.stream_ms)
    print(f"STUB_LISTENING {srv.server_address[1]}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
