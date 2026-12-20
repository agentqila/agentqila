"""Fake LiteLLM, Portkey and provider servers for the gateway tests (C3 R3 Task 5; tests only).

What is here
- `FakeProvider`: Anthropic `POST /v1/messages`, OpenAI `POST /v1/chat/completions` and the OpenAI Responses API
  (`POST /v1/responses` JSON and SSE with the real event names, `sequence_number`, `obfuscation` and the usage on the
  terminal event; `GET /v1/responses/{id}`, `GET .../input_items`, `POST .../cancel`, `DELETE`, `POST
  /v1/responses/input_tokens`; C3 R4). The usage it
  reports comes from the corpus entry named by a `[corpus:<id>]` marker in the request body (the marker survives
  every gateway transform), else `default_usage`. It records every request (headers, body).
- `FakeLiteLLM`: virtual keys (+ master key), model aliases, one-level fallbacks, OpenAI and Anthropic routes,
  response headers, `GET /spend/logs/v2` (paged), `store_prompts`, response cache, client-header forwarding to its
  upstream, and its **own** per-token price table (USD floats). Upstream is a fake (in process) or a base URL string
  (a AQ proxy), with an optional `gateway_key` sent as the provider key.
- `FakePortkey`: `x-portkey-*` handling (api key, virtual key, provider slug, config id or inline config, metadata,
  trace id, cache status, `x-portkey-forward-headers`, custom host), and the Log Export API (create, start, poll,
  download -> signed URL -> JSONL, cost in **cents**).

Shapes follow the public docs as checked on 2026-10-22 (see the Task 5 report for sources). Where a public doc is
silent the choice is marked `# UNDOCUMENTED`.

Every endpoint is an in-process callable `fake(method, url, headers, body, timeout) -> (status, body_bytes)` (the
`http` hook style of `fake_databricks`), `fake.handle(method, target, headers, body) -> Resp` (with reply headers),
or a loopback server via `serve(fake)`. Each one records every inbound request in `requests` (all headers, in order
and case). `fail(kind, value, path=, times=)`: `status` (answer that HTTP status), `slow` (sleep that many seconds),
`redirect` (answer 307 to that URL), `malformed_page` (the log page / export file is cut in half).
`price_drift(model, factor)` multiplies a gateway's own price for a model.

No import of `cc_rules`, `context_compiler` or any AQ price table: money here is computed from `PRICES` below.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import math
import re
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional, Union
from urllib.parse import parse_qs, urlsplit

CORPUS_PATH = Path(__file__).parent / "data" / "gateway_corpus.json"

# --- money ---------------------------------------------------------------------------------------------------------
#: USD per million tokens. The fakes' own table (nothing imported from AQ). `write_*` are Anthropic cache writes
#: (5 minute and 1 hour TTL); OpenAI has no write price. A model is found by its longest key that is a prefix.
PRICES: dict = {
    "claude-sonnet-4-5": {"input": "3", "output": "15", "cache_read": "0.30", "write_5m": "3.75", "write_1h": "6"},
    "claude-haiku-4-5": {"input": "1", "output": "5", "cache_read": "0.10", "write_5m": "1.25", "write_1h": "2"},
    "gpt-4o": {"input": "2.5", "output": "10", "cache_read": "1.25", "write_5m": "0", "write_1h": "0"},
    "gpt-4o-mini": {"input": "0.15", "output": "0.6", "cache_read": "0.075", "write_5m": "0", "write_1h": "0"},
}
#: The model name a provider answers with (a dated snapshot of the requested name).
RESPONSE_MODEL = {
    "claude-sonnet-4-5": "claude-sonnet-4-5-20250929",
    "claude-haiku-4-5": "claude-haiku-4-5-20251001",
    "gpt-4o": "gpt-4o-2024-08-06",
    "gpt-4o-mini": "gpt-4o-mini-2024-07-18",
}
MTOK = Decimal(1_000_000)
USAGE_KEYS = ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output")
RATE_LIMITED_OR_DOWN = (429, 500, 502, 503, 504, 529)


def price_key(model: str, prices: Optional[dict] = None) -> Optional[str]:
    table = PRICES if prices is None else prices
    hits = [k for k in table if model.startswith(k)]
    return max(hits, key=len) if hits else None


def family_of(model: str) -> str:
    return "anthropic" if model.startswith("claude") else "openai"


def usage_cost_usd(model: str, usage: dict, prices: Optional[dict] = None, drift: Decimal = Decimal(1)) -> Decimal:
    """Cost in USD of normalised usage `{input (uncached), cache_read, cache_write_5m, cache_write_1h, output}`."""
    table = PRICES if prices is None else prices
    key = price_key(model, table)
    if key is None:
        return Decimal(0)
    p = {k: Decimal(v) for k, v in table[key].items()}
    total = (Decimal(usage.get("input", 0)) * p["input"] + Decimal(usage.get("cache_read", 0)) * p["cache_read"]
             + Decimal(usage.get("cache_write_5m", 0)) * p["write_5m"]
             + Decimal(usage.get("cache_write_1h", 0)) * p["write_1h"]
             + Decimal(usage.get("output", 0)) * p["output"]) / MTOK
    return total * drift


def input_side_total(u: dict) -> int:
    """What gateways log as the prompt token count: uncached + cache reads + cache writes."""
    return int(u.get("input", 0)) + int(u.get("cache_read", 0)) + int(u.get("cache_write_5m", 0)) + int(u.get("cache_write_1h", 0))


# --- corpus --------------------------------------------------------------------------------------------------------
def load_corpus() -> list:
    return json.loads(CORPUS_PATH.read_text(encoding="utf-8"))["entries"]


def corpus_request(entry: dict, gateway: Optional[str] = None) -> tuple:
    """(path, headers [(name, value)], body bytes) of a corpus entry as the client sends it. `gateway` adds the
    entry's gateway-specific client headers (`litellm` / `portkey`) on top of its common ones."""
    req = entry["request"]
    headers = [("content-type", "application/json")] + [(k, v) for k, v in req.get("headers", {}).items()]
    if gateway:
        headers += [(k, v) for k, v in req.get("headers_" + gateway, {}).items()]
    return entry["route"], headers, json.dumps(req["body"]).encode()


# --- http plumbing -------------------------------------------------------------------------------------------------
@dataclass
class Resp:
    status: int
    headers: list
    body: bytes = b""

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    def header(self, name: str) -> Optional[str]:
        return hget(self.headers, name)


def hget(headers: Any, name: str) -> Optional[str]:
    for k, v in _pairs(headers):
        if k.lower() == name.lower():
            return v
    return None


def hall(headers: Any, name: str) -> list:
    return [v for k, v in _pairs(headers) if k.lower() == name.lower()]


def _pairs(headers: Any) -> list:
    if headers is None:
        return []
    return list(headers.items()) if isinstance(headers, dict) else [(str(k), str(v)) for k, v in headers]


def jresp(status: int, obj: Any, headers: Any = ()) -> Resp:
    return Resp(status, [("content-type", "application/json")] + _pairs(headers), json.dumps(obj).encode())


def _iso(epoch: float, z: bool = False) -> str:
    s = datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds")
    return s.replace("+00:00", "Z") if z else s


def send_upstream(upstream: Any, method: str, path: str, headers: list, body: bytes, timeout: float = 30) -> Resp:
    """Send to a fake (has `.handle`) or to a base URL string (a real loopback server, e.g. a AQ proxy). Redirects
    are never followed; a connection error answers 502."""
    if hasattr(upstream, "handle"):
        return upstream.handle(method, path, headers, body)
    base = urlsplit(str(upstream))
    cls = http.client.HTTPSConnection if base.scheme == "https" else http.client.HTTPConnection
    conn = cls(base.hostname, base.port, timeout=timeout)
    try:
        conn.request(method, base.path.rstrip("/") + path, body=body, headers=dict(headers))
        r = conn.getresponse()
        return Resp(r.status, [(k, v) for k, v in r.getheaders()], r.read())
    except OSError as e:
        return jresp(502, {"error": {"message": "upstream unreachable: " + type(e).__name__}})
    finally:
        conn.close()


class Endpoint:
    """Recording, failure-injecting base of every fake."""

    def __init__(self) -> None:
        self.requests: list = []
        self._failures: list = []
        self._lock = threading.Lock()
        self.clock: Callable[[], float] = time.time
        #: called as on_request(method, path) before each request is answered
        self.on_request: Optional[Callable] = None

    # --- failures --------------------------------------------------------------------------------------------
    def fail(self, kind: str, value: Any = None, *, path: Optional[str] = None, times: Optional[int] = None) -> None:
        if kind not in ("status", "slow", "redirect", "malformed_page"):
            raise ValueError(kind)
        self._failures.append({"kind": kind, "value": value, "path": path, "times": times})

    def clear_failures(self) -> None:
        self._failures = []

    def _take_fail(self, kinds: tuple, path: str) -> Optional[dict]:
        with self._lock:
            for f in self._failures:
                if f["kind"] in kinds and (f["path"] is None or f["path"] in path):
                    if f["times"] is not None:
                        f["times"] -= 1
                        if f["times"] <= 0:
                            self._failures.remove(f)
                    return f
        return None

    # --- request entry ---------------------------------------------------------------------------------------
    def handle(self, method: str, target: str, headers: Any = None, body: Optional[bytes] = None) -> Resp:
        u = urlsplit(target)
        pairs = _pairs(headers)
        body = body or b""
        with self._lock:
            self.requests.append({"method": method, "path": u.path, "query": u.query, "headers": pairs, "body": body,
                                  "at": self.clock()})
        if self.on_request:
            self.on_request(method, u.path)
        f = self._take_fail(("slow",), u.path)
        if f:
            time.sleep(float(f["value"] or 1))
        f = self._take_fail(("redirect",), u.path)
        if f:
            return Resp(307, [("location", str(f["value"]))], b"")
        f = self._take_fail(("status",), u.path)
        if f:
            return jresp(int(f["value"] or 503), {"error": {"message": "injected failure"}})
        return self._route(method, u.path, parse_qs(u.query), pairs, body)

    def _route(self, method: str, path: str, query: dict, headers: list, body: bytes) -> Resp:  # pragma: no cover
        raise NotImplementedError

    def __call__(self, method: str, url: str, headers: Any = None, body: Optional[bytes] = None,
                 timeout: Optional[float] = None) -> tuple:
        r = self.handle(method, url, headers, body)
        return r.status, r.body

    def request(self, method: str, target: str, headers: Any = None, body: Union[bytes, dict, None] = None) -> Resp:
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        return self.handle(method, target, headers, body)

    # --- helpers for tests -----------------------------------------------------------------------------------
    def all_header_pairs(self) -> list:
        """Every (name, value) this endpoint ever received."""
        return [p for r in self.requests for p in r["headers"]]

    def header_values(self, name: str) -> list:
        return [v for r in self.requests for v in hall(r["headers"], name)]


class Served:
    def __init__(self, server: ThreadingHTTPServer) -> None:
        self._server = server
        self.url = "http://127.0.0.1:%d" % server.server_address[1]
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> "Served":
        return self

    def __exit__(self, *a: Any) -> None:
        self.close()


def serve(endpoint: Endpoint) -> Served:
    """Serve an endpoint on a loopback port (daemon thread). Redirects are plain 307 answers."""

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _do(self) -> None:
            n = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(n) if n else b""
            r = endpoint.handle(self.command, self.path, list(self.headers.items()), body)
            self.send_response(r.status)
            for k, v in r.headers:
                if k.lower() not in ("content-length", "transfer-encoding", "connection"):
                    self.send_header(k, v)
            self.send_header("content-length", str(len(r.body)))
            self.end_headers()
            self.wfile.write(r.body)

        do_GET = do_POST = do_PUT = do_DELETE = _do

        def log_message(self, *a: Any) -> None:
            return

    return Served(ThreadingHTTPServer(("127.0.0.1", 0), H))


# --- usage on the wire ---------------------------------------------------------------------------------------------
def anthropic_usage(u: dict) -> dict:
    w5, w1 = int(u.get("cache_write_5m", 0)), int(u.get("cache_write_1h", 0))
    return {"input_tokens": int(u.get("input", 0)), "cache_creation_input_tokens": w5 + w1,
            "cache_read_input_tokens": int(u.get("cache_read", 0)),
            "cache_creation": {"ephemeral_5m_input_tokens": w5, "ephemeral_1h_input_tokens": w1},
            "output_tokens": int(u.get("output", 0))}


def openai_usage(u: dict) -> dict:
    cached = int(u.get("cache_read", 0))
    prompt = int(u.get("input", 0)) + cached
    out = int(u.get("output", 0))
    return {"prompt_tokens": prompt, "completion_tokens": out, "total_tokens": prompt + out,
            "prompt_tokens_details": {"cached_tokens": cached}}


def responses_usage(u: dict) -> dict:
    """OpenAI Responses usage: `input_tokens` includes the cached part, `output_tokens` the reasoning tokens."""
    cached = int(u.get("cache_read", 0))
    inp = int(u.get("input", 0)) + cached
    out = int(u.get("output", 0))
    return {"input_tokens": inp, "input_tokens_details": {"cached_tokens": cached}, "output_tokens": out,
            "output_tokens_details": {"reasoning_tokens": min(int(u.get("reasoning", 0)), out)},
            "total_tokens": inp + out}


def parse_usage(family: str, body: bytes, stream: bool) -> tuple:
    """(normalised usage, response model, response id) read back from a provider reply (JSON or SSE)."""
    text = body.decode("utf-8", "replace")
    model = rid = ""
    raw: dict = {}
    if stream:
        events = []
        for line in text.splitlines():
            if line.startswith("data:") and line[5:].strip() not in ("", "[DONE]"):
                try:
                    events.append(json.loads(line[5:]))
                except ValueError:
                    pass
        if family == "anthropic":
            for e in events:
                if e.get("type") == "message_start":
                    m = e.get("message", {})
                    model, rid, raw = m.get("model", ""), m.get("id", ""), dict(m.get("usage") or {})
                elif e.get("type") == "message_delta" and e.get("usage"):
                    raw.update(e["usage"])
        elif family == "openai_responses":
            for e in events:  # the first terminal event's response carries the usage
                if e.get("type") in RESPONSES_TERMINAL and not raw:
                    r = e.get("response") or {}
                    model, rid, raw = r.get("model", ""), r.get("id", ""), dict(r.get("usage") or {})
        else:
            for e in events:
                model, rid = model or e.get("model", ""), rid or e.get("id", "")
                if e.get("usage"):
                    raw = e["usage"]
    else:
        try:
            obj = json.loads(text)
        except ValueError:
            return dict.fromkeys(USAGE_KEYS, 0), "", ""
        model, rid, raw = obj.get("model", ""), obj.get("id", ""), dict(obj.get("usage") or {})
    if family == "anthropic":
        cc = raw.get("cache_creation") or {}
        w5 = cc.get("ephemeral_5m_input_tokens", raw.get("cache_creation_input_tokens", 0) if not cc else 0)
        w1 = cc.get("ephemeral_1h_input_tokens", 0)
        u = {"input": raw.get("input_tokens", 0), "cache_read": raw.get("cache_read_input_tokens", 0),
             "cache_write_5m": w5, "cache_write_1h": w1, "output": raw.get("output_tokens", 0)}
    elif family == "openai_responses":
        cached = (raw.get("input_tokens_details") or {}).get("cached_tokens", 0)
        u = {"input": raw.get("input_tokens", 0) - cached, "cache_read": cached, "cache_write_5m": 0,
             "cache_write_1h": 0, "output": raw.get("output_tokens", 0)}
    else:
        cached = (raw.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
        u = {"input": raw.get("prompt_tokens", 0) - cached, "cache_read": cached, "cache_write_5m": 0,
             "cache_write_1h": 0, "output": raw.get("completion_tokens", 0)}
    return {k: int(u[k]) for k in USAGE_KEYS}, model, rid


#: The terminal events of a Responses stream (each carries the whole response, with its usage).
RESPONSES_TERMINAL = ("response.completed", "response.incomplete", "response.failed")
#: The Responses text the fake answers (one output_text part).
RESPONSES_TEXT = "ok, done"


# --- the provider --------------------------------------------------------------------------------------------------
MARKER = re.compile(rb"\[corpus:([A-Za-z0-9_-]+)\]")
DEFAULT_USAGE = {"input": 10, "cache_read": 0, "cache_write_5m": 0, "cache_write_1h": 0, "output": 5}


class FakeProvider(Endpoint):
    """Anthropic `/v1/messages` and OpenAI `/v1/chat/completions`. `keys`: accepted provider keys (empty accepts
    any non-empty one). `fail_model(model, status)` makes one model answer an error (to drive a gateway fallback)."""

    def __init__(self, corpus: Optional[list] = None, keys: Optional[list] = None, default_usage: Optional[dict] = None):
        super().__init__()
        self.corpus = {e["id"]: e for e in (load_corpus() if corpus is None else corpus)}
        self.keys = set(keys or [])
        self.default_usage = dict(default_usage or DEFAULT_USAGE)
        self._model_failures: dict = {}
        #: Responses streams: the terminal events sent, in order (each a RESPONSES_TERMINAL name; `[]`: none, the
        #: stream just ends), and whether they carry the usage (`False`: `usage: null`, as a failed response may).
        self.responses_terminal: list = ["response.completed"]
        self.responses_terminal_usage = True
        #: Responses streams: cut the body after this many bytes (a broken upstream); None sends it whole.
        self.responses_cut: Optional[int] = None
        self.stored: dict = {}  # response id -> the Response object (GET /v1/responses/{id})
        self.stored_streams: dict = {}  # response id -> the SSE bytes a streamed retrieve answers (C3 R4 Task 7)
        #: conversation id -> {"metadata": {...}, "items": [item, ...]} (the Conversations API, C3 R4 Task 12)
        self.conversations: dict = {}

    def fail_model(self, model: str, status: int = 529, times: Optional[int] = None) -> None:
        self._model_failures[model] = [status, times]

    def requests_for(self, corpus_id: str) -> list:
        return [r for r in self.requests if ("[corpus:%s]" % corpus_id).encode() in r["body"]]

    def _route(self, method: str, path: str, query: dict, headers: list, body: bytes) -> Resp:
        if path == "/v1/responses" or path.startswith("/v1/responses/"):
            return self._responses_route(method, path, headers, body)
        if path == "/v1/conversations" or path.startswith("/v1/conversations/"):
            return self._conversations_route(method, path, headers, body)
        if method != "POST" or path not in ("/v1/messages", "/v1/chat/completions"):
            return jresp(404, {"error": {"message": "not found"}})
        anth = path == "/v1/messages"
        if anth:
            key = hget(headers, "x-api-key")
        else:
            a = hget(headers, "authorization") or ""
            key = a[7:] if a.lower().startswith("bearer ") else None
        if not key or (self.keys and key not in self.keys):
            if anth:
                return jresp(401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}})
            return jresp(401, {"error": {"message": "Incorrect API key provided", "type": "invalid_request_error",
                                         "code": "invalid_api_key"}})
        try:
            req = json.loads(body.decode("utf-8"))
            model = req["model"]
        except (ValueError, KeyError, TypeError):
            return jresp(400, {"error": {"message": "invalid request body"}})
        mf = self._model_failures.get(model)
        if mf:
            if mf[1] is not None:
                mf[1] -= 1
                if mf[1] <= 0:
                    del self._model_failures[model]
            if anth:
                return jresp(mf[0], {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
            return jresp(mf[0], {"error": {"message": "The server is overloaded", "type": "server_error"}})
        m = MARKER.search(body)
        entry = self.corpus.get(m.group(1).decode()) if m else None
        usage = (entry or {}).get("usage") or self.default_usage
        tool = (entry or {}).get("provider_tool_call")
        shown = RESPONSE_MODEL.get(price_key(model) or "", model)
        stream = bool(req.get("stream"))
        rate = [("anthropic-ratelimit-requests-remaining", "99")] if anth else [("x-ratelimit-remaining-requests", "99"),
                                                                                 ("x-ratelimit-limit-requests", "100")]
        if anth:
            rid = "msg_" + secrets.token_hex(8)
            return self._anthropic(rid, shown, usage, tool, stream, rate)
        rid = "chatcmpl-" + secrets.token_hex(8)
        return self._openai(rid, shown, usage, tool, stream, rate)

    def _anthropic(self, rid: str, model: str, usage: dict, tool: Optional[str], stream: bool, rate: list) -> Resp:
        u = anthropic_usage(usage)
        block = ({"type": "tool_use", "id": "toolu_" + secrets.token_hex(6), "name": tool, "input": {"q": "x"}} if tool
                 else {"type": "text", "text": "ok"})
        stop = "tool_use" if tool else "end_turn"
        head = [("request-id", "req_" + secrets.token_hex(6))] + rate
        if not stream:
            return jresp(200, {"id": rid, "type": "message", "role": "assistant", "model": model, "content": [block],
                               "stop_reason": stop, "stop_sequence": None, "usage": u}, head)
        start_usage = dict(u, output_tokens=1)
        ev = [("message_start", {"type": "message_start", "message": {"id": rid, "type": "message", "role": "assistant",
                                                                       "model": model, "content": [], "stop_reason": None,
                                                                       "usage": start_usage}}),
              ("content_block_start", {"type": "content_block_start", "index": 0,
                                       "content_block": dict(block, **({"input": {}} if tool else {"text": ""}))}),
              ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                       "delta": ({"type": "input_json_delta", "partial_json": '{"q": "x"}'} if tool
                                                 else {"type": "text_delta", "text": "ok"})}),
              ("content_block_stop", {"type": "content_block_stop", "index": 0}),
              ("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                                 "usage": {"output_tokens": u["output_tokens"]}}),
              ("message_stop", {"type": "message_stop"})]
        body = "".join("event: %s\ndata: %s\n\n" % (n, json.dumps(d)) for n, d in ev).encode()
        return Resp(200, [("content-type", "text/event-stream")] + head, body)

    def _openai(self, rid: str, model: str, usage: dict, tool: Optional[str], stream: bool, rate: list) -> Resp:
        u = openai_usage(usage)
        call = ({"id": "call_" + secrets.token_hex(6), "type": "function",
                 "function": {"name": tool, "arguments": '{"q": "x"}'}} if tool else None)
        finish = "tool_calls" if tool else "stop"
        created = int(self.clock())
        head = [("x-request-id", "req_" + secrets.token_hex(6))] + rate
        if not stream:
            msg = {"role": "assistant", "content": None if tool else "ok"}
            if call:
                msg["tool_calls"] = [call]
            return jresp(200, {"id": rid, "object": "chat.completion", "created": created, "model": model,
                               "choices": [{"index": 0, "message": msg, "finish_reason": finish}], "usage": u}, head)
        base = {"id": rid, "object": "chat.completion.chunk", "created": created, "model": model}
        delta = {"role": "assistant", "content": None, "tool_calls": [dict(call, index=0)]} if call else {"role": "assistant", "content": "ok"}
        chunks = [dict(base, choices=[{"index": 0, "delta": delta, "finish_reason": None}]),
                  dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": finish}]),
                  dict(base, choices=[], usage=u)]
        body = ("".join("data: %s\n\n" % json.dumps(c) for c in chunks) + "data: [DONE]\n\n").encode()
        return Resp(200, [("content-type", "text/event-stream")] + head, body)


    # --- the Responses API (C3 R4) ------------------------------------------------------------------------------
    def _responses_route(self, method: str, path: str, headers: list, body: bytes) -> Resp:
        a = hget(headers, "authorization") or ""
        key = a[7:] if a.lower().startswith("bearer ") else None
        if not key or (self.keys and key not in self.keys):
            return jresp(401, {"error": {"message": "Incorrect API key provided", "type": "invalid_request_error",
                                         "code": "invalid_api_key"}})
        rest = path[len("/v1/responses"):].strip("/").split("/") if path != "/v1/responses" else []
        head = [("x-request-id", "req_" + secrets.token_hex(6))]
        missing = jresp(404, {"error": {"message": "No response found", "type": "invalid_request_error",
                                        "code": None, "param": None}})
        if method == "POST" and rest == ["input_tokens"]:
            return jresp(200, {"object": "response.input_tokens", "input_tokens": max(len(body) // 4, 1)}, head)
        if method == "POST" and rest == ["compact"]:  # the compacted window: the kept user turn and the opaque item
            m = MARKER.search(body)
            entry = self.corpus.get(m.group(1).decode()) if m else None
            usage = (entry or {}).get("usage") or self.default_usage
            return jresp(200, {"id": "resp_cmp_" + secrets.token_hex(6), "object": "response.compaction",
                               "created_at": int(self.clock()),
                               "output": [{"type": "message", "role": "user", "id": "msg_cmp_1",
                                           "content": [{"type": "input_text", "text": "Compacted history."}]},
                                          {"type": "compaction", "id": "cmp_1", "encrypted_content": "opaque-state"}],
                               "usage": responses_usage(usage)}, head)
        if method == "POST" and not rest:
            try:
                req = json.loads(body.decode("utf-8"))
                model = req["model"]
            except (ValueError, KeyError, TypeError):
                return jresp(400, {"error": {"message": "invalid request body", "type": "invalid_request_error"}})
            m = MARKER.search(body)
            entry = self.corpus.get(m.group(1).decode()) if m else None
            usage = (entry or {}).get("usage") or self.default_usage
            tool = (entry or {}).get("provider_tool_call")
            shown = RESPONSE_MODEL.get(price_key(model) or "", model)
            return self._responses(shown, usage, tool, bool(req.get("stream")), head)
        rid = rest[0] if rest else ""
        r = self.stored.get(rid)
        if r is None:
            return missing
        if method == "GET" and len(rest) == 1 and rid in self.stored_streams:  # C3 R4 Task 7: a streamed retrieve
            return Resp(200, [("content-type", "text/event-stream")] + head, self.stored_streams[rid])
        if method == "GET" and len(rest) == 1:
            return jresp(200, r, head)
        if method == "GET" and rest[1:] == ["input_items"]:
            return jresp(200, {"object": "list", "data": [], "first_id": None, "last_id": None, "has_more": False},
                         head)
        if method == "POST" and rest[1:] == ["cancel"]:
            return jresp(200, dict(r, status="cancelled"), head)
        if method == "DELETE" and len(rest) == 1:
            del self.stored[rid]
            return jresp(200, {"id": rid, "object": "response.deleted", "deleted": True}, head)
        return jresp(404, {"error": {"message": "not found"}})

    def _conversations_route(self, method: str, path: str, headers: list, body: bytes) -> Resp:
        """The Conversations API (C3 R4 Task 12): create (with `items`), add / list / retrieve / delete items,
        retrieve / update / delete the conversation. Items keep what was sent (plus an `id`)."""
        a = hget(headers, "authorization") or ""
        key = a[7:] if a.lower().startswith("bearer ") else None
        if not key or (self.keys and key not in self.keys):
            return jresp(401, {"error": {"message": "Incorrect API key provided", "type": "invalid_request_error",
                                         "code": "invalid_api_key"}})
        rest = path[len("/v1/conversations"):].strip("/").split("/") if path != "/v1/conversations" else []
        head = [("x-request-id", "req_" + secrets.token_hex(6))]

        def obj(cid):
            return {"id": cid, "object": "conversation", "created_at": int(self.clock()),
                    "metadata": self.conversations[cid]["metadata"]}

        def add(cid, items):
            added = []
            for it in items or []:
                it = dict(it)
                it.setdefault("id", "msg_" + secrets.token_hex(6))
                self.conversations[cid]["items"].append(it)
                added.append(it)
            return added

        def listing(items):
            return {"object": "list", "data": items, "first_id": items[0].get("id") if items else None,
                    "last_id": items[-1].get("id") if items else None, "has_more": False}
        try:
            req = json.loads(body.decode("utf-8")) if body.strip() else {}
        except ValueError:
            return jresp(400, {"error": {"message": "invalid request body", "type": "invalid_request_error"}})
        if method == "POST" and not rest:
            cid = "conv_" + secrets.token_hex(8)
            self.conversations[cid] = {"metadata": req.get("metadata") or {}, "items": []}
            add(cid, req.get("items"))
            return jresp(200, obj(cid), head)
        cid = rest[0]
        if cid not in self.conversations:
            return jresp(404, {"error": {"message": "No conversation found", "type": "invalid_request_error"}})
        conv = self.conversations[cid]
        if len(rest) == 1:
            if method == "GET":
                return jresp(200, obj(cid), head)
            if method == "POST":
                conv["metadata"] = req.get("metadata") or conv["metadata"]
                return jresp(200, obj(cid), head)
            if method == "DELETE":
                del self.conversations[cid]
                return jresp(200, {"id": cid, "object": "conversation.deleted", "deleted": True}, head)
        if rest[1] == "items" and len(rest) == 2:
            if method == "POST":
                return jresp(200, listing(add(cid, req.get("items"))), head)
            if method == "GET":
                return jresp(200, listing(conv["items"]), head)
        if rest[1] == "items" and len(rest) == 3:
            found = [i for i in conv["items"] if i.get("id") == rest[2]]
            if not found:
                return jresp(404, {"error": {"message": "No item found", "type": "invalid_request_error"}})
            if method == "GET":
                return jresp(200, found[0], head)
            if method == "DELETE":
                conv["items"].remove(found[0])
                return jresp(200, obj(cid), head)
        return jresp(404, {"error": {"message": "not found"}})

    def _responses(self, model: str, usage: dict, tool: Optional[str], stream: bool, head: list) -> Resp:
        rid = "resp_" + secrets.token_hex(12)
        u = responses_usage(usage)
        if tool:
            item = {"type": "function_call", "id": "fc_" + secrets.token_hex(8), "call_id": "call_" + secrets.token_hex(6),
                    "name": tool, "arguments": '{"q": "x"}', "status": "completed"}
        else:
            item = {"type": "message", "id": "msg_" + secrets.token_hex(8), "status": "completed", "role": "assistant",
                    "content": [{"type": "output_text", "text": RESPONSES_TEXT, "annotations": [], "logprobs": []}]}
        base = {"id": rid, "object": "response", "created_at": int(self.clock()), "model": model, "output": [],
                "parallel_tool_calls": True, "previous_response_id": None, "store": True, "temperature": 1.0,
                "tool_choice": "auto", "tools": [], "top_p": 1.0, "truncation": "disabled", "error": None,
                "incomplete_details": None, "metadata": {}}
        done = dict(base, status="completed", output=[item], usage=u)
        self.stored[rid] = done
        if not stream:
            return jresp(200, done, head)
        seq = iter(range(1_000_000))
        ev: list = []

        def add(name: str, **data: Any) -> None:
            ev.append((name, {"type": name, "sequence_number": next(seq), **data}))

        pending = dict(base, status="in_progress", usage=None)
        add("response.created", response=pending)
        add("response.in_progress", response=pending)
        if tool:
            add("response.output_item.added", output_index=0, item=dict(item, arguments="", status="in_progress"))
            for part in ('{"q": ', '"x"}'):
                add("response.function_call_arguments.delta", item_id=item["id"], output_index=0, delta=part,
                    obfuscation=secrets.token_hex(4))
            add("response.function_call_arguments.done", item_id=item["id"], output_index=0,
                arguments=item["arguments"])
        else:
            add("response.output_item.added", output_index=0, item=dict(item, status="in_progress", content=[]))
            add("response.content_part.added", item_id=item["id"], output_index=0, content_index=0,
                part={"type": "output_text", "text": "", "annotations": [], "logprobs": []})
            for part in ("ok", ", done"):
                add("response.output_text.delta", item_id=item["id"], output_index=0, content_index=0, delta=part,
                    logprobs=[], obfuscation=secrets.token_hex(4))
            add("response.output_text.done", item_id=item["id"], output_index=0, content_index=0,
                text=RESPONSES_TEXT, logprobs=[])
            add("response.content_part.done", item_id=item["id"], output_index=0, content_index=0,
                part=item["content"][0])
        add("response.output_item.done", output_index=0, item=item)
        for name in self.responses_terminal:
            status = name.split(".", 1)[1]
            r = dict(done, status=status, usage=u if self.responses_terminal_usage else None)
            if status == "incomplete":
                r["incomplete_details"] = {"reason": "max_output_tokens"}
            if status == "failed":
                r["error"] = {"code": "server_error", "message": "The model failed to generate a response."}
            add(name, response=r)
        data = "".join("event: %s\ndata: %s\n\n" % (n, json.dumps(d)) for n, d in ev).encode()
        if self.responses_cut is not None:
            data = data[:self.responses_cut]
        return Resp(200, [("content-type", "text/event-stream")] + head, data)


# --- shared gateway pieces -----------------------------------------------------------------------------------------
def provider_auth_headers(family: str, key: str, client_headers: list) -> list:
    """Auth + version headers a gateway sends to a provider (or to a AQ proxy standing in for one)."""
    h = [("content-type", "application/json")]
    if family == "anthropic":
        h += [("x-api-key", key), ("anthropic-version", hget(client_headers, "anthropic-version") or "2023-06-01")]
        beta = hget(client_headers, "anthropic-beta")
        if beta:
            h.append(("anthropic-beta", beta))
    else:
        h.append(("authorization", "Bearer " + key))
    return h


def canonical_body_key(model: str, body: dict) -> str:
    keep = {k: v for k, v in body.items() if k not in ("metadata", "tags", "litellm_metadata", "user", "stream", "cache")}
    return hashlib.sha256((model + json.dumps(keep, sort_keys=True)).encode()).hexdigest()


def _json_object(text: Optional[str]) -> Optional[dict]:
    if not text:
        return None
    try:
        v = json.loads(text)
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


class _Gateway(Endpoint):
    def __init__(self, upstream: Any) -> None:
        super().__init__()
        self.upstream = upstream
        self.prices = {k: dict(v) for k, v in PRICES.items()}
        self.drift: dict = {}

    def price_drift(self, model: str, factor: Any) -> None:
        """Multiply this gateway's price for `model` (a table key or any name starting with one) by `factor`."""
        self.drift[price_key(model, self.prices) or model] = Decimal(str(factor))

    def cost(self, model: str, usage: dict) -> Decimal:
        return usage_cost_usd(model, usage, self.prices, self.drift.get(price_key(model, self.prices) or "", Decimal(1)))

    def _truncate(self, path: str, data: bytes) -> bytes:
        return data[: max(1, len(data) // 2)] if self._take_fail(("malformed_page",), path) else data


# --- LiteLLM -------------------------------------------------------------------------------------------------------
class FakeLiteLLM(_Gateway):
    """A LiteLLM proxy. Client auth: `Authorization: Bearer`, `x-litellm-api-key` or `x-api-key` (the Anthropic
    route), a virtual key from `add_key` or the master key. `upstream`: a fake or a base URL; `gateway_key` is the
    provider key it sends there (a AQ `gateway_key` when upstream is a AQ proxy), else `provider_keys[family]`.

    Docs-based behaviour: cost headers only on non-streams; since 1.98 `x-litellm-response-cost` is left out when
    equal to `-original` (`dedupe_cost_header`); a cache hit logs spend 0 and a `_cache_hit<ts>` request id while
    the header still shows the would-be cost; `request_id` of a log row is the provider's response id and the call
    id is the separate `litellm_call_id`; `cache_hit` is the string "True"/"False"; `startTime` is an ISO UTC
    timestamp; `metadata` holds `spend_logs_metadata` and `usage_object`; messages/response are `{}` unless
    `store_prompts`. With `forward_client_headers`, `x-*` headers (not `x-stainless-*`, `x-litellm-*`, provider auth)
    and `anthropic-beta` go upstream, and `x-pass-<h>` always goes as `<h>`."""

    def __init__(self, upstream: Any, *, master_key: str = "sk-litellm-master", gateway_key: Optional[str] = None,
                 provider_keys: Optional[dict] = None, store_prompts: bool = False, forward_client_headers: bool = False,
                 cache: bool = False, dedupe_cost_header: bool = True, discount: Any = 0, metadata_as_string: bool = False,
                 version: str = "1.98.0", pre_call_hook: Any = None, count_cap: int = 10000) -> None:
        super().__init__(upstream)
        #: `/spend/logs/v2` counts at most this many rows (LiteLLM caps its count query at 10,000): above it `total`
        #: is the cap, `total_is_capped` is true and `total_pages` comes from the capped total, while later pages
        #: still return rows.
        self.count_cap = count_cap
        #: A LiteLLM `CustomLogger` whose `async_pre_call_hook(user_api_key_dict, cache, data, call_type)` runs before
        #: each provider call: `data["headers"]` holds the forwarded client headers (forward_client_headers), and
        #: `data["extra_headers"]` set by the hook go to the provider too (overriding a same-name header).
        self.pre_call_hook = pre_call_hook
        self.master_key, self.gateway_key = master_key, gateway_key
        self.provider_keys = {"anthropic": "sk-ant-litellm-held", "openai": "sk-openai-litellm-held", **(provider_keys or {})}
        self.store_prompts, self.forward_client_headers, self.cache_enabled = store_prompts, forward_client_headers, cache
        self.dedupe_cost_header, self.discount, self.metadata_as_string = dedupe_cost_header, Decimal(str(discount)), metadata_as_string
        self.version = version
        self.keys: dict = {}
        self.models: dict = {}
        self.fallbacks: dict = {}
        self.spend_logs: list = []  # (epoch, row)
        self._cache: dict = {}
        #: the latest x-litellm-timeout / -num-retries / -tags / -enable-message-redaction values the client sent
        self.last_options: dict = {}

    def add_key(self, key: str, alias: str = "", team_id: Optional[str] = None, rpm_limit: Optional[int] = None,
                max_budget: Optional[float] = None, user_id: Optional[str] = None,
                metadata: Optional[dict] = None) -> None:
        self.keys[key] = {"alias": alias, "team_id": team_id, "spend": Decimal(0), "rpm": rpm_limit, "max_budget": max_budget,
                          "user_id": user_id, "metadata": dict(metadata or {})}

    def add_model(self, alias: str, model: str) -> None:
        self.models[alias] = {"model": model, "id": "dep-" + hashlib.sha1(alias.encode()).hexdigest()[:10]}

    def set_fallback(self, alias: str, *fallbacks: str) -> None:
        self.fallbacks[alias] = list(fallbacks)

    def _resolve(self, name: str) -> Optional[dict]:
        if name in self.models:
            return dict(self.models[name], alias=name)
        if price_key(name):
            return {"model": name, "id": "dep-" + hashlib.sha1(name.encode()).hexdigest()[:10], "alias": name}
        return None

    @staticmethod
    def _err(status: int, message: str, typ: str = "None") -> Resp:
        return jresp(status, {"error": {"message": message, "type": typ, "param": "None", "code": str(status)}})

    def _client_key(self, headers: list) -> Optional[str]:
        a = hget(headers, "authorization") or ""
        if a.lower().startswith("bearer "):
            return a[7:]
        return hget(headers, "x-litellm-api-key") or hget(headers, "x-api-key")

    def _route(self, method: str, path: str, query: dict, headers: list, body: bytes) -> Resp:
        key = self._client_key(headers)
        if path == "/health/liveliness":
            return jresp(200, "I'm alive!")
        if key != self.master_key and key not in self.keys:
            return self._err(401, "Authentication Error, Invalid proxy server token passed. Received API Key = "
                                  "sk-...%s" % (key or "")[-4:], "auth_error")
        if method == "GET" and path == "/spend/logs/v2":
            return self._logs_v2(key, query)
        if method == "POST" and path in ("/v1/chat/completions", "/chat/completions", "/v1/messages"):
            return self._complete("anthropic" if path == "/v1/messages" else "openai", key, headers, body)
        return self._err(404, "Not Found")

    # --- completion ------------------------------------------------------------------------------------------
    def _hooked(self, family: str, client_headers: list, key: Optional[str], alias: str,
                call_id: Optional[str] = None) -> list:
        """The provider headers after the pre-call hook (when one is set); the hook's `data` carries
        `litellm_call_id` as LiteLLM's proxy sets it before its pre-call hooks."""
        h = self._upstream_headers(family, client_headers)
        if self.pre_call_hook is None:
            return h
        import asyncio
        import types as _types
        base = provider_auth_headers(family, self.gateway_key or self.provider_keys[family], client_headers)
        kinfo = self.keys.get(key or "") or {}
        data: dict = {"model": alias, "headers": dict(h[len(base):]), "litellm_call_id": call_id}
        auth = _types.SimpleNamespace(user_id=kinfo.get("user_id"), metadata=dict(kinfo.get("metadata") or {}),
                                      api_key=hashlib.sha256((key or "").encode()).hexdigest())
        data = asyncio.run(self.pre_call_hook.async_pre_call_hook(auth, None, data, "completion")) or data
        extra = data.get("extra_headers") if isinstance(data.get("extra_headers"), dict) else {}
        low = {k.lower() for k in extra}
        out = list(base) + [(k, v) for k, v in (data.get("headers") or {}).items() if k.lower() not in low]
        return out + list(extra.items())

    def _upstream_headers(self, family: str, client_headers: list) -> list:
        h = provider_auth_headers(family, self.gateway_key or self.provider_keys[family], client_headers)
        if self.forward_client_headers:
            for k, v in client_headers:
                lk = k.lower()
                if lk.startswith("x-") and not lk.startswith(("x-stainless-", "x-litellm-", "x-pass-")) \
                        and lk not in ("x-api-key", "x-goog-api-key"):
                    h.append((k, v))
        for k, v in client_headers:
            if k.lower().startswith("x-pass-"):
                h.append((k[7:], v))
        return h

    @staticmethod
    def _upstream_body(family: str, req: dict, model: str) -> bytes:
        out = {k: v for k, v in req.items() if k not in ("tags", "litellm_metadata", "spend_logs_metadata", "cache")}
        out["model"] = model
        md = out.get("metadata")
        if family == "openai":
            out.pop("metadata", None)
            if out.get("stream"):
                out["stream_options"] = {"include_usage": True}
        elif isinstance(md, dict):
            out["metadata"] = {k: v for k, v in md.items() if k == "user_id"}
            if not out["metadata"]:
                del out["metadata"]
        return json.dumps(out).encode()

    def _complete(self, family: str, key: str, headers: list, body: bytes) -> Resp:
        start = self.clock()
        try:
            req = json.loads(body.decode("utf-8"))
            alias = req["model"]
        except (ValueError, KeyError, TypeError):
            return self._err(400, "Invalid request body")
        first = self._resolve(alias)
        if first is None:
            return self._err(400, "Invalid model name passed in model=%s. Call `/v1/models` for a list of available models" % alias)
        if family_of(first["model"]) != family:
            return self._err(400, "model %s is not served on this route" % alias)
        stream = bool(req.get("stream"))
        meta_in = req.get("metadata") if isinstance(req.get("metadata"), dict) else {}
        slm = dict(meta_in.get("spend_logs_metadata") or {})
        slm.update(_json_object(hget(headers, "x-litellm-spend-logs-metadata")) or {})
        tags = [t.strip() for t in (hget(headers, "x-litellm-tags") or "").split(",") if t.strip()] + list(req.get("tags") or [])
        self.last_options = {n: hget(headers, "x-litellm-" + n) for n in ("timeout", "num-retries", "enable-message-redaction")}
        self.last_options["tags"] = tags
        call_id = str(uuid.uuid4())
        cache_key = canonical_body_key(first["model"], req)
        kinfo = self.keys.get(key)

        hit = self._cache.get(cache_key) if (self.cache_enabled and not stream) else None
        attempted = 0
        if hit:
            usage, shown_model, rid = hit["usage"], hit["model"], hit["id"] + "_cache_hit%s" % int(start * 1000)
            ctype, payload, dep = hit["ctype"], hit["body"], hit["dep"]
            upstream_headers: list = []
        else:
            candidates = [alias] + self.fallbacks.get(alias, [])
            r = None
            dep = first
            for i, cand in enumerate(candidates):
                dep = self._resolve(cand)
                if dep is None or family_of(dep["model"]) != family:
                    continue
                r = send_upstream(self.upstream, "POST", "/v1/messages" if family == "anthropic" else "/v1/chat/completions",
                                  self._hooked(family, headers, key, alias, call_id),
                                  self._upstream_body(family, req, dep["model"]))
                if r.status not in RATE_LIMITED_OR_DOWN:
                    attempted = i
                    break
            if r is None:
                return self._err(500, "no deployment available")
            if r.status != 200:
                return Resp(r.status, [("content-type", hget(r.headers, "content-type") or "application/json"),
                                       ("x-litellm-call-id", call_id)], r.body)
            usage, shown_model, rid = parse_usage(family, r.body, stream)
            ctype, payload, upstream_headers = hget(r.headers, "content-type") or "application/json", r.body, r.headers
            if self.cache_enabled and not stream:
                self._cache[cache_key] = {"usage": usage, "model": shown_model, "id": rid, "ctype": ctype, "body": payload, "dep": dep}

        would_cost = self.cost(shown_model or dep["model"], usage)
        original = would_cost / (1 - self.discount) if self.discount else would_cost
        spend = Decimal(0) if hit else would_cost
        if kinfo:
            kinfo["spend"] += spend
        end = self.clock()
        self._log(start, end, call_id, rid, family, key, kinfo, alias, dep, shown_model, usage, spend, hit is not None,
                  cache_key, slm, tags, req, payload, attempted, stream)

        h: list = [("content-type", ctype), ("x-litellm-call-id", call_id), ("x-litellm-model-id", dep["id"]),
                   ("x-litellm-model-group", dep["alias"]), ("x-litellm-model-api-base", "https://api.%s.com" % family),
                   ("x-litellm-version", self.version), ("x-litellm-response-duration-ms", "%.3f" % ((end - start) * 1000 + 1)),
                   ("x-litellm-overhead-duration-ms", "0.5")]
        if attempted:
            h.append(("x-litellm-attempted-fallbacks", str(attempted)))
        if hit:
            h.append(("x-litellm-cache-key", cache_key))
        if kinfo:
            h.append(("x-litellm-key-spend", repr(float(kinfo["spend"]))))
            if kinfo["max_budget"] is not None:
                h.append(("x-litellm-key-max-budget", repr(float(kinfo["max_budget"]))))
            if kinfo["rpm"]:
                h += [("x-ratelimit-api_key-limit-requests", str(kinfo["rpm"])),
                      ("x-ratelimit-api_key-remaining-requests", str(kinfo["rpm"] - 1))]
        if not stream:
            final = would_cost
            h.append(("x-litellm-response-cost-original", repr(float(original))))
            if not (self.dedupe_cost_header and final == original):
                h.append(("x-litellm-response-cost", repr(float(final))))
            h += [("x-litellm-response-cost-input", repr(float(final) * 0.5)), ("x-litellm-response-cost-output", repr(float(final) * 0.5))]
        for k, v in upstream_headers:
            if k.lower().startswith(("x-ratelimit-", "anthropic-ratelimit-", "request-id", "x-request-id")):
                h.append(("llm_provider-" + k, v))
        return Resp(200, h, payload)

    def _log(self, start: float, end: float, call_id: str, rid: str, family: str, key: str, kinfo: Optional[dict],
             alias: str, dep: dict, shown_model: str, usage: dict, spend: Decimal, hit: bool, cache_key: str,
             slm: dict, tags: list, req: dict, payload: bytes, attempted: int, stream: bool) -> None:
        hashed = hashlib.sha256(key.encode()).hexdigest()
        total_in = input_side_total(usage)
        if family == "anthropic":
            usage_object = {"prompt_tokens": total_in, "completion_tokens": usage["output"], "total_tokens": total_in + usage["output"],
                            "prompt_tokens_details": {"cached_tokens": usage["cache_read"]},
                            "cache_read_input_tokens": usage["cache_read"],
                            "cache_creation_input_tokens": usage["cache_write_5m"] + usage["cache_write_1h"]}
        else:
            usage_object = {"prompt_tokens": total_in, "completion_tokens": usage["output"], "total_tokens": total_in + usage["output"],
                            "prompt_tokens_details": {"cached_tokens": usage["cache_read"]}}
        meta: Any = {"user_api_key": hashed, "user_api_key_alias": (kinfo or {}).get("alias"),
                     "user_api_key_team_id": (kinfo or {}).get("team_id"), "spend_logs_metadata": slm or None,
                     "usage_object": usage_object, "attempted_fallbacks": attempted,
                     "model_map_information": {"model_map_key": dep["model"], "note": "x" * 60}, "litellm_call_id": call_id}
        if self.metadata_as_string:
            meta = json.dumps(meta)
        stored = self.store_prompts
        row = {"request_id": rid, "call_type": "anthropic_messages" if family == "anthropic" else "acompletion",
               "api_key": hashed, "spend": float(spend), "total_tokens": total_in + usage["output"], "prompt_tokens": total_in,
               "completion_tokens": usage["output"], "startTime": _iso(start).replace("Z", "+00:00"),
               "endTime": _iso(end), "request_duration_ms": int((end - start) * 1000), "completionStartTime": _iso(end),
               "model": shown_model or dep["model"], "model_id": dep["id"], "model_group": dep["alias"],
               "custom_llm_provider": family, "api_base": "https://api.%s.com" % family, "user": "",
               "metadata": meta, "cache_hit": "True" if hit else "False", "cache_key": cache_key if hit else "None",
               "request_tags": tags, "team_id": (kinfo or {}).get("team_id"), "organization_id": None, "end_user": "",
               "requester_ip_address": "", "messages": req.get("messages", {}) if stored else {},
               "response": (json.loads(payload.decode()) if (stored and not stream) else {}),
               "session_id": None, "status": "success", "proxy_server_request": req if stored else {},
               "litellm_call_id": call_id, "created_at": _iso(end), "updated_at": _iso(end)}
        row["endTime"] = row["endTime"].replace("Z", "+00:00")
        row["completionStartTime"] = row["completionStartTime"].replace("Z", "+00:00")
        row["created_at"] = row["created_at"].replace("Z", "+00:00")
        row["updated_at"] = row["updated_at"].replace("Z", "+00:00")
        with self._lock:
            self.spend_logs.append((start, row))

    def add_spend_rows(self, n: int, start: float, *, step: float = 0.001, model: str = "claude-sonnet-4-5",
                       prompt: int = 10, completion: int = 2, spend: float = 0.0001) -> None:
        """`n` minimal synthetic spend-log rows (ids `bulk-<i>`), the i-th at `start + i * step` (bulk volume for
        paging tests; no request behind them)."""
        rows = []
        for i in range(n):
            t = start + i * step
            rows.append((t, {"request_id": f"bulk-{i}", "litellm_call_id": f"bulk-call-{i}", "spend": spend,
                             "prompt_tokens": prompt, "completion_tokens": completion, "model": model,
                             "startTime": _iso(t).replace("Z", "+00:00"), "cache_hit": "False", "metadata": {}}))
        with self._lock:
            self.spend_logs.extend(rows)

    # --- spend logs v2 ---------------------------------------------------------------------------------------
    def _logs_v2(self, key: str, query: dict) -> Resp:
        if key != self.master_key:
            return self._err(401, "Authentication Error, only the master key can read spend logs", "auth_error")

        def q(name: str, default: Optional[str] = None) -> Optional[str]:
            return query.get(name, [default])[0]

        try:
            page, size = int(q("page", "1")), int(q("page_size", "50"))

            def ts(s: Optional[str]) -> Optional[float]:
                if s is None:
                    return None
                return datetime.strptime(s.replace("T", " "), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()

            lo, hi = ts(q("start_date")), ts(q("end_date"))
        except ValueError:
            return jresp(422, {"detail": [{"type": "value_error", "loc": ["query"], "msg": "invalid query value"}]})
        if page < 1 or not 1 <= size <= 1000:
            return jresp(422, {"detail": [{"type": "value_error", "loc": ["query", "page_size"], "msg": "must be 1..1000"}]})
        with self._lock:
            rows = [r for t, r in self.spend_logs if (lo is None or int(t) >= lo) and (hi is None or int(t) <= hi)]
        rows.sort(key=lambda r: r["startTime"], reverse=True)
        capped = len(rows) > self.count_cap
        total = min(len(rows), self.count_cap)
        out = {"data": rows[(page - 1) * size: page * size], "total": total, "page": page, "page_size": size,
               "total_pages": math.ceil(total / size), "total_is_capped": capped}
        return Resp(200, [("content-type", "application/json")], self._truncate("/spend/logs/v2", json.dumps(out).encode()))


# --- Portkey -------------------------------------------------------------------------------------------------------
EXPORT_FIELDS = ("id", "trace_id", "created_at", "request", "response", "is_success", "ai_org", "ai_model", "req_units",
                 "res_units", "total_units", "request_url", "cost", "cost_currency", "response_time",
                 "response_status_code", "mode", "config", "prompt_slug", "metadata")
_PRIVATE = re.compile(r"^(localhost|127\.|10\.|192\.168\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.|\[?::1\]?$|0\.0\.0\.0)")


class FakePortkey(_Gateway):
    """Portkey's gateway and Log Export API.

    Client auth: `x-portkey-api-key` from `add_api_key`. A target is a virtual key (`x-portkey-virtual-key`, or
    `x-portkey-provider: @slug`), or a plain provider slug (`x-portkey-provider: anthropic|openai`) with the client's
    own provider key in `Authorization` / `x-api-key` (this is how a AQ token reaches a AQ proxy given as
    `x-portkey-custom-host`). Configs (`add_config`, or inline JSON in `x-portkey-config`) give `targets` (fallback,
    with `override_params.model`), `cache` (`{"mode": "simple"|"semantic"}`) and `retry` (`{"attempts": n}`).
    `x-portkey-forward-headers` (JSON array or comma list) names the client headers sent on to the provider; no
    other client header is. Replies carry `x-portkey-trace-id`, `x-portkey-cache-status`,
    `x-portkey-retry-attempt-count`.

    Log export: `POST /v1/logs/exports` {filters{time_of_generation_min/max, page_size, current_page},
    requested_data[]} -> {id, total, object}; `POST .../{id}/start`; `GET .../{id}` -> status draft | in_progress |
    success | failed (success after `polls_until_done` polls); `GET .../{id}/download` -> {signed_url}; the signed
    URL answers JSONL without credentials. Only requested fields appear in a row; `cost` is in cents (USD)."""

    def __init__(self, upstream: Any, *, public_url: str = "https://exports.portkey.fake", block_private_hosts: bool = False,
                 polls_until_done: int = 1, export_cap: int = 50000, denied_fields: tuple = ()) -> None:
        super().__init__(upstream)
        self.public_url, self.block_private_hosts = public_url.rstrip("/"), block_private_hosts
        self.polls_until_done, self.export_cap, self.denied_fields = polls_until_done, export_cap, tuple(denied_fields)
        self.api_keys: dict = {}
        self.virtual_keys: dict = {}
        self.configs: dict = {}
        self.logs: list = []
        self.exports: dict = {}
        self._cache: dict = {}
        self._export_failures: set = set()

    def add_api_key(self, key: str, workspace_id: str = "ws-1") -> None:
        self.api_keys[key] = {"workspace_id": workspace_id}

    def add_virtual_key(self, slug: str, provider: str, key: str, upstream: Any = None) -> None:
        self.virtual_keys[slug] = {"provider": provider, "key": key, "upstream": upstream}

    def add_config(self, config_id: str, config: dict) -> None:
        self.configs[config_id] = config

    def fail_export(self, export_id: Optional[str] = None) -> None:
        """The next polled export (or the named one) ends `failed`."""
        self._export_failures.add(export_id or "*")

    @staticmethod
    def _err(status: int, message: str) -> Resp:
        return jresp(status, {"status": "failure", "message": message})

    def _route(self, method: str, path: str, query: dict, headers: list, body: bytes) -> Resp:
        if method == "GET" and path.startswith("/_signed/"):
            return self._signed(path[len("/_signed/"):], query)
        if self.api_keys and hget(headers, "x-portkey-api-key") not in self.api_keys:
            return self._err(401, "Invalid API Key")
        if method == "POST" and path in ("/v1/chat/completions", "/v1/messages"):
            return self._complete("anthropic" if path == "/v1/messages" else "openai", headers, body)
        if path.startswith("/v1/logs/exports"):
            return self._exports(method, path[len("/v1/logs/exports"):], body)
        return self._err(404, "Not Found")

    # --- completion ------------------------------------------------------------------------------------------
    def _targets(self, family: str, headers: list) -> Union[list, Resp]:
        cfg_raw = hget(headers, "x-portkey-config")
        cfg: dict = {}
        if cfg_raw:
            cfg = _json_object(cfg_raw) if cfg_raw.lstrip().startswith("{") else self.configs.get(cfg_raw)
            if cfg is None:
                return self._err(400, "Config not found")
        raw = list(cfg.get("targets") or [])
        if not raw:
            raw = [{"virtual_key": hget(headers, "x-portkey-virtual-key"), "provider": hget(headers, "x-portkey-provider")}]
        out = []
        client_token = None
        a = hget(headers, "authorization") or ""
        client_token = a[7:] if a.lower().startswith("bearer ") else hget(headers, "x-api-key")
        for t in raw:
            vk = t.get("virtual_key")
            prov = t.get("provider")
            if prov and prov.startswith("@"):
                vk, prov = prov[1:], None
            override = (t.get("override_params") or {}).get("model")
            if vk:
                v = self.virtual_keys.get(vk)
                if not v:
                    return self._err(400, "Virtual key not found")
                out.append({"family": v["provider"], "key": v["key"], "upstream": v["upstream"] or self.upstream, "model": override})
            elif prov in ("anthropic", "openai"):
                custom = hget(headers, "x-portkey-custom-host")
                host = urlsplit(custom).hostname or "" if custom else ""
                if custom and self.block_private_hosts and _PRIVATE.match(host):
                    return self._err(400, "Invalid custom host")
                if not client_token:
                    return self._err(401, "Missing provider credentials")
                out.append({"family": prov, "key": client_token, "upstream": custom or self.upstream, "model": override})
            else:
                return self._err(400, "x-portkey-provider or x-portkey-virtual-key is required")
        for t in out:
            if t["family"] != family:
                return self._err(400, "provider does not serve this route")
        return [out, cfg]  # type: ignore[return-value]

    def _complete(self, family: str, headers: list, body: bytes) -> Resp:
        start = self.clock()
        try:
            req = json.loads(body.decode("utf-8"))
            req["model"]
        except (ValueError, KeyError, TypeError):
            return self._err(400, "Invalid request body")
        resolved = self._targets(family, headers)
        if isinstance(resolved, Resp):
            return resolved
        targets, cfg = resolved  # type: ignore[misc]
        trace_id = hget(headers, "x-portkey-trace-id") or str(uuid.uuid4())
        forward = hget(headers, "x-portkey-forward-headers")
        names: set = set()
        if forward:
            try:
                parsed = json.loads(forward)
                names = {str(n).lower() for n in parsed} if isinstance(parsed, list) else set()
            except ValueError:
                names = {n.strip().lower() for n in forward.split(",") if n.strip()}
        metadata = _json_object(hget(headers, "x-portkey-metadata")) or {}
        if req.get("user"):
            metadata.setdefault("_user", req["user"])
        cache_mode = (cfg.get("cache") or {}).get("mode")
        force = (hget(headers, "x-portkey-cache-force-refresh") or "").lower() == "true"
        ns = hget(headers, "x-portkey-cache-namespace") or ""
        ckey = hashlib.sha256((ns + family + json.dumps(req if cache_mode == "simple" else self._semantic(req), sort_keys=True)).encode()).hexdigest()
        stream = bool(req.get("stream"))
        status_hdr = "DISABLED"
        hit = None
        if cache_mode in ("simple", "semantic") and not stream:
            sem = cache_mode == "semantic"
            if force:
                status_hdr = "REFRESH"
            elif ckey in self._cache:
                hit, status_hdr = self._cache[ckey], ("SEMANTIC HIT" if sem else "HIT")
            else:
                status_hdr = "SEMANTIC MISS" if sem else "MISS"
        retries = int((cfg.get("retry") or {}).get("attempts", 0))
        attempts_used = 0
        index = 0
        if hit:
            usage, model, payload, ctype, uh = hit["usage"], hit["model"], hit["body"], hit["ctype"], []
        else:
            r = None
            for index, t in enumerate(targets):
                m = t["model"] or req["model"]
                up = dict(req, model=m)
                up_headers = provider_auth_headers(family, t["key"], headers)
                have = {k.lower() for k, _ in up_headers}
                for k, v in headers:
                    if k.lower() in names and k.lower() not in have:
                        up_headers.append((k, v))
                path = "/v1/messages" if family == "anthropic" else "/v1/chat/completions"
                for attempt in range(1 + retries):
                    r = send_upstream(t["upstream"], "POST", path, up_headers, json.dumps(up).encode())
                    attempts_used = attempt
                    if r.status not in RATE_LIMITED_OR_DOWN:
                        break
                if r.status not in RATE_LIMITED_OR_DOWN:
                    break
            if r is None:
                return self._err(500, "no target")
            if r.status != 200:
                return Resp(r.status, [("content-type", hget(r.headers, "content-type") or "application/json"),
                                       ("x-portkey-trace-id", trace_id)], r.body)
            usage, model, _ = parse_usage(family, r.body, stream)
            payload, ctype, uh = r.body, hget(r.headers, "content-type") or "application/json", r.headers
            if cache_mode in ("simple", "semantic") and not stream:
                self._cache[ckey] = {"usage": usage, "model": model, "body": payload, "ctype": ctype}
        end = self.clock()
        cents = Decimal(0) if hit else self.cost(model, usage) * 100
        log_id = str(uuid.uuid4())
        with self._lock:
            self.logs.append({"epoch": start, "row": {
                "id": log_id, "trace_id": trace_id, "created_at": _iso(start, z=True), "request": req,
                "response": (json.loads(payload.decode()) if not stream else {"stream": True}),
                "is_success": True, "ai_org": family, "ai_model": model, "req_units": input_side_total(usage),
                "res_units": usage["output"], "total_units": input_side_total(usage) + usage["output"],
                "request_url": "/v1/messages" if family == "anthropic" else "/v1/chat/completions",
                "cost": float(cents), "cost_currency": "USD", "response_time": int((end - start) * 1000) + 1,
                "response_status_code": 200, "mode": "chat", "config": hget(headers, "x-portkey-config") or "",
                "prompt_slug": "", "metadata": metadata}})
        h = [("content-type", ctype), ("x-portkey-trace-id", trace_id), ("x-portkey-request-id", log_id),
             ("x-portkey-cache-status", status_hdr), ("x-portkey-retry-attempt-count", str(attempts_used)),
             ("x-portkey-provider", family), ("x-portkey-last-used-option-index", str(index)),
             ("x-portkey-response-time", str(int((end - start) * 1000) + 1))]
        for k, v in uh:
            if k.lower().startswith(("x-ratelimit-", "anthropic-ratelimit-", "request-id", "x-request-id")):
                h.append((k, v))
        return Resp(200, h, payload)

    @staticmethod
    def _semantic(req: dict) -> dict:
        def norm(c: Any) -> Any:
            return re.sub(r"\s+", " ", c).strip().lower() if isinstance(c, str) else c
        return {"model": req.get("model"), "messages": [{"role": m.get("role"), "content": norm(m.get("content"))}
                                                       for m in req.get("messages", []) if isinstance(m, dict)]}

    # --- log export ------------------------------------------------------------------------------------------
    def _window(self, filters: dict) -> list:
        def ts(s: Optional[str]) -> Optional[float]:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() if s else None

        lo, hi = ts(filters.get("time_of_generation_min")), ts(filters.get("time_of_generation_max"))
        with self._lock:
            rows = [e for e in self.logs if (lo is None or e["epoch"] >= lo) and (hi is None or e["epoch"] <= hi)]
        rows.sort(key=lambda e: e["epoch"])
        size = min(int(filters.get("page_size") or 50000), self.export_cap)
        page = int(filters.get("current_page") or 0)
        return rows[page * size: (page + 1) * size]

    def _exports(self, method: str, rest: str, body: bytes) -> Resp:
        if method == "POST" and rest == "":
            try:
                req = json.loads(body.decode("utf-8"))
                filters, wanted = req["filters"], req["requested_data"]
                assert isinstance(wanted, list) and wanted
                rows = self._window(filters)
            except (ValueError, KeyError, TypeError, AssertionError):
                return self._err(400, "Invalid request")
            bad = [f for f in wanted if f not in EXPORT_FIELDS or f in self.denied_fields]
            if bad:
                return self._err(400, "Invalid or denied requested_data: %s" % ", ".join(map(str, bad)))
            eid = str(uuid.uuid4())
            self.exports[eid] = {"id": eid, "filters": filters, "requested_data": wanted, "status": "draft", "polls": 0,
                                 "rows": None, "created_at": _iso(self.clock(), z=True), "error": None,
                                 "workspace_id": req.get("workspace_id", "")}
            return jresp(200, {"id": eid, "total": len(rows), "object": "export"})
        m = re.fullmatch(r"/([0-9a-f-]{36})(/start|/download|/cancel)?", rest)
        e = self.exports.get(m.group(1)) if m else None
        if not m or e is None:
            return self._err(404, "Export not found")
        sub = m.group(2)
        if method == "POST" and sub == "/start":
            if e["status"] != "draft":
                return self._err(400, "Export already started")
            e["status"], e["rows"] = "in_progress", self._window(e["filters"])  # the snapshot is taken at start
            return jresp(200, {"id": e["id"], "object": "export"})
        if method == "GET" and sub is None:
            if e["status"] == "in_progress":
                e["polls"] += 1
                if e["polls"] > self.polls_until_done:
                    if e["id"] in self._export_failures or "*" in self._export_failures:
                        self._export_failures.discard(e["id"] if e["id"] in self._export_failures else "*")
                        e["status"], e["error"] = "failed", "export failed"
                    else:
                        e["status"] = "success"
            out = {"id": e["id"], "organisation_id": str(uuid.UUID(int=1)), "filters": e["filters"],
                   "requested_data": e["requested_data"], "status": e["status"], "description": "",
                   "created_at": e["created_at"], "last_updated_at": e["created_at"], "created_by": str(uuid.UUID(int=2)),
                   "workspace_id": e["workspace_id"] or str(uuid.UUID(int=3)), "object": "export"}
            if e["error"]:
                out["error"] = e["error"]
            return jresp(200, out)
        if method == "GET" and sub == "/download":
            if e["status"] != "success":
                return self._err(400, "Export is not ready")
            return jresp(200, {"signed_url": "%s/_signed/%s?X-Sig=%s" % (self.public_url, e["id"], secrets.token_hex(8))})
        return self._err(404, "Not Found")

    def _signed(self, eid: str, query: dict) -> Resp:
        e = self.exports.get(eid)
        if e is None or e["status"] != "success" or not query.get("X-Sig"):
            return Resp(403, [("content-type", "application/xml")], b"<Error><Code>AccessDenied</Code></Error>")
        lines = [json.dumps({f: ent["row"][f] for f in e["requested_data"]}) for ent in e["rows"]]
        data = ("\n".join(lines) + ("\n" if lines else "")).encode()
        return Resp(200, [("content-type", "application/jsonl")], self._truncate("/_signed", data))
