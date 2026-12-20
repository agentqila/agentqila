"""PrefixCacheProvider: a fake Anthropic upstream that reports prompt-cache reads from prefix identity (C3 R3 cache
recovery, CR20). No real provider is involved: the measure needs to know whether the bytes a restarted proxy sends
would hit the provider's cache, and this answers it the way Anthropic's prompt cache does.

Model of the cache:
- A request is serialised into blocks: each tool, each system block, then each content block of each message (a
  string content is one text block). A block's bytes are its canonical JSON with its section and role, without
  `cache_control` (the marker is not part of the cached content). Its tokens are ceil(UTF-8 bytes / 4).
- A block with `cache_control` is a breakpoint. The request writes the prefix ending at each breakpoint, kept for
  its `ttl` (`"1h"` = 3,600 s, else 300 s), per model.
- The request reads the longest stored, unexpired prefix (same model) that ends at a block boundary at most
  LOOKBACK (20) blocks before one of its breakpoints. A read refreshes that entry's expiry.
- usage: `cache_read_input_tokens` = the read prefix's tokens; `cache_creation_input_tokens` = the tokens from the
  read prefix up to the last breakpoint; `input_tokens` = the rest.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOOKBACK = 20
TTL_5M = 300.0
TTL_1H = 3600.0


def _ttl(cache_control) -> float:
    return TTL_1H if isinstance(cache_control, dict) and cache_control.get("ttl") == "1h" else TTL_5M


def _canon(section: str, block) -> bytes:
    if isinstance(block, dict):
        block = {k: v for k, v in block.items() if k != "cache_control"}
    return json.dumps([section, block], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def blocks(body: dict) -> list:
    """[(bytes, ttl or None)] in prefix order: tools, system, messages (None: not a breakpoint)."""
    out = []
    for t in body.get("tools") or []:
        out.append((_canon("tool", t), _ttl(t.get("cache_control")) if isinstance(t, dict) and
                    t.get("cache_control") else None))
    system = body.get("system")
    if isinstance(system, str):
        system = [{"type": "text", "text": system}] if system else []
    for b in system or []:
        out.append((_canon("system", b), _ttl(b.get("cache_control")) if isinstance(b, dict) and
                    b.get("cache_control") else None))
    for m in body.get("messages") or []:
        content = m.get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        for j, b in enumerate(content or []):
            section = f"msg:{m.get('role')}:{'start' if j == 0 else 'cont'}"
            out.append((_canon(section, b), _ttl(b.get("cache_control")) if isinstance(b, dict) and
                        b.get("cache_control") else None))
    return out


def block_tokens(body: dict) -> list:
    return [-(-len(raw) // 4) for raw, _ in blocks(body)]


class PrefixCache:
    """The cache's logic, with an injectable clock (seconds)."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._store: dict = {}  # (model, prefix hash) -> (expires_at, ttl)
        self._lock = threading.Lock()

    def request(self, body: dict) -> dict:
        model = str(body.get("model", ""))
        blks = blocks(body)
        hashes, cum = [b""], [0]
        h = hashlib.sha256()
        for raw, _ in blks:
            h.update(len(raw).to_bytes(8, "little"))
            h.update(raw)
            hashes.append(h.copy().digest())
            cum.append(cum[-1] + -(-len(raw) // 4))
        bps = [(i + 1, ttl) for i, (_, ttl) in enumerate(blks) if ttl is not None]
        with self._lock:
            now = self._clock()
            read = 0
            for end, _ in bps:
                for length in range(end, max(0, end - LOOKBACK) - 1, -1):
                    if length <= read:
                        break
                    e = self._store.get((model, hashes[length]))
                    if e is not None and e[0] > now:
                        read = length
                        break
            if read:
                _, ttl = self._store[(model, hashes[read])]
                self._store[(model, hashes[read])] = (now + ttl, ttl)
            last = max((end for end, _ in bps), default=0)
            for end, ttl in bps:
                if end > read:
                    old = self._store.get((model, hashes[end]))
                    keep = max(ttl, old[1]) if old is not None and old[0] > now else ttl
                    self._store[(model, hashes[end])] = (now + keep, keep)
        creation = cum[last] - cum[read] if last > read else 0
        return {"input_tokens": cum[-1] - cum[read] - creation, "cache_read_input_tokens": cum[read],
                "cache_creation_input_tokens": creation}


def _sse(reply: dict) -> bytes:
    usage = reply["usage"]
    start = {k: v for k, v in usage.items() if k != "output_tokens"}
    events = [
        ("message_start", {"type": "message_start", "message": {
            **{k: v for k, v in reply.items() if k not in ("content", "usage")}, "content": [],
            "usage": {**start, "output_tokens": 1}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": reply["content"][0]["text"]}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                           "usage": {"output_tokens": usage["output_tokens"]}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in events).encode()


class PrefixCacheProvider:
    """The cache behind an HTTP server on 127.0.0.1 (ephemeral port). Every POST is recorded as
    `(raw body, usage)` in `records`, in arrival order."""

    def __init__(self, clock=time.monotonic):
        self.cache = PrefixCache(clock=clock)
        self.records: list = []
        self._lock = threading.Lock()
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = None
                usage = provider.cache.request(body) if isinstance(body, dict) else {
                    "input_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
                usage = {**usage, "output_tokens": 5}
                with provider._lock:
                    provider.records.append((raw, usage))
                reply = {"id": f"msg_{len(provider.records):06d}", "type": "message", "role": "assistant",
                         "model": (body or {}).get("model", ""), "content": [{"type": "text", "text": "Done."}],
                         "stop_reason": "end_turn", "usage": usage}
                stream = isinstance(body, dict) and bool(body.get("stream"))
                out = _sse(reply) if stream else json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_GET(self):
                out = b'{"data": []}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self._server.serve_forever, name="prefix-cache-provider", daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
