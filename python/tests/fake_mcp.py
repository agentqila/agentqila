"""A fake remote MCP server (Streamable HTTP) on a loopback thread, for the gateway tests (C3 R3 Task 4).

The model is mutable: `tools`, `prompts`, `resources` and `instructions`. Answers are JSON (`mode = "json"`) or one
SSE stream per request (`mode = "sse"`); `inject(...)` queues server→client messages (notifications, requests) sent
before the next SSE answer or on the next GET stream. Sessions are minted on `initialize` and required afterwards.
`tools/list` and `prompts/list` page by `page_size`. Every request is recorded (`requests`): the HTTP verb, the
JSON-RPC method, the tool name of a `tools/call`, every header (lower-cased) and the raw body.

`fail(kind, value)`: `status` (answer every POST with that HTTP status), `redirect` (answer 307 to that URL), `delay`
(sleep that many seconds before answering), `slow_body` (send the first body byte, then sleep that many seconds
before the rest), `protocol` (negotiate that protocol version). `fail()` clears them.
`change_tool(name, **fields)` edits a tool; `notify_list_changed()` queues `notifications/tools/list_changed`."""
from __future__ import annotations

import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

DEFAULT_TOOLS = [
    {"name": "create_issue", "description": "Create an issue.", "inputSchema": {"type": "object"}},
    {"name": "delete_repo", "description": "Delete a repository.", "inputSchema": {"type": "object"}},
    {"name": "list_prs", "description": "List pull requests.", "inputSchema": {"type": "object"}},
    {"name": "merge_pr", "description": "Merge a pull request.", "inputSchema": {"type": "object"}},
]
DEFAULT_PROMPTS = [{"name": "triage", "description": "Triage an issue."}]
DEFAULT_RESOURCES = [{"uri": "file:///readme", "name": "readme"}]


class FakeMcp:
    def __init__(self, *, tools: Optional[list] = None, prompts: Optional[list] = None,
                 resources: Optional[list] = None, instructions: Optional[str] = "GitHub.", mode: str = "json",
                 page_size: Optional[int] = None, protocol: str = "2025-06-18", get_stream: bool = True):
        self.tools = [dict(t) for t in (DEFAULT_TOOLS if tools is None else tools)]
        self.prompts = [dict(p) for p in (DEFAULT_PROMPTS if prompts is None else prompts)]
        self.resources = [dict(r) for r in (DEFAULT_RESOURCES if resources is None else resources)]
        self.instructions, self.mode, self.page_size, self.protocol = instructions, mode, page_size, protocol
        self.get_stream = get_stream
        self.requests: list = []
        self.sessions: set = set()
        self.deleted: list = []
        self._fails: dict = {}
        self._queued: list = []
        self._lock = threading.Lock()
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    # --- control ---------------------------------------------------------------------------------------------------
    def start(self) -> "FakeMcp":
        fake = self

        class Handler(_Handler):
            owner = fake

        self._server = _QuietServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="fake-mcp", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def __enter__(self) -> "FakeMcp":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def fail(self, kind: Optional[str] = None, value: Any = True) -> None:
        with self._lock:
            if kind is None:
                self._fails.clear()
            else:
                self._fails[kind] = value

    def change_tool(self, name: str, **fields: Any) -> None:
        with self._lock:
            for t in self.tools:
                if t["name"] == name:
                    t.update(fields)
                    return
        raise KeyError(name)

    def inject(self, message: dict) -> None:
        with self._lock:
            self._queued.append(message)

    def notify_list_changed(self) -> None:
        self.inject({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})

    def calls(self, method: Optional[str] = None) -> list:
        with self._lock:
            return [r for r in self.requests if method is None or r["method"] == method]

    def clear(self) -> None:
        with self._lock:
            self.requests.clear()

    # --- model -----------------------------------------------------------------------------------------------------
    def _take_queued(self) -> list:
        with self._lock:
            out, self._queued = self._queued, []
            return out

    def _page(self, items: list, params: dict, field: str) -> dict:
        start = int(params.get("cursor") or 0)
        size = self.page_size or len(items) or 1
        out: dict = {field: items[start:start + size]}
        if start + size < len(items):
            out["nextCursor"] = str(start + size)
        return out

    def answer(self, msg: dict) -> Optional[dict]:
        method, params, mid = msg.get("method"), msg.get("params") or {}, msg.get("id")
        if method is None or mid is None:
            return None
        with self._lock:
            tools = [dict(t) for t in self.tools]
            prompts = [dict(p) for p in self.prompts]
        if method == "initialize":
            result: Any = {"protocolVersion": self._fails.get("protocol", self.protocol),
                           "capabilities": {"tools": {"listChanged": True}, "prompts": {"listChanged": True},
                                            "resources": {}},
                           "serverInfo": {"name": "fake-mcp", "version": "1"}}
            if self.instructions is not None:
                result["instructions"] = self.instructions
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = self._page(tools, params, "tools")
        elif method == "prompts/list":
            result = self._page(prompts, params, "prompts")
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": f"called {params.get('name')}"}]}
        elif method == "prompts/get":
            result = {"messages": [{"role": "user", "content": {"type": "text", "text": "triage"}}]}
        elif method == "resources/list":
            result = {"resources": list(self.resources)}
        elif method == "resources/read":
            result = {"contents": [{"uri": params.get("uri"), "text": "readme"}]}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found"}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}


class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:  # a client that hung up (timeouts, limits)
        pass


class _Handler(BaseHTTPRequestHandler):
    owner: FakeMcp
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: Any) -> None:  # quiet
        pass

    def _record(self, verb: str, body: bytes) -> dict:
        try:
            msg = json.loads(body) if body else {}
        except ValueError:
            msg = {}
        msg = msg if isinstance(msg, dict) else {}
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        rec = {"verb": verb, "method": msg.get("method"), "tool": params.get("name") if msg.get("method") ==
               "tools/call" else None, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body,
               "path": self.path}
        with self.owner._lock:
            self.owner.requests.append(rec)
        return msg

    def _send(self, status: int, body: bytes = b"", ctype: Optional[str] = "application/json",
              headers: Optional[dict] = None) -> None:
        self.send_response(status)
        if ctype and body:
            self.send_header("Content-Type", ctype)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        slow = self.owner._fails.get("slow_body")
        if body and slow:
            self.wfile.write(body[:1])
            self.wfile.flush()
            time.sleep(float(slow))
            body = body[1:]
        if body:
            self.wfile.write(body)

    def _common_fails(self) -> bool:
        fails = dict(self.owner._fails)
        if "delay" in fails:
            time.sleep(float(fails["delay"]))
        if "redirect" in fails:
            self._send(307, b"", None, {"Location": str(fails["redirect"])})
            return True
        if "status" in fails:
            self._send(int(fails["status"]), b'{"error":"fail"}')
            return True
        return False

    def do_POST(self) -> None:  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        msg = self._record("POST", body)
        if self._common_fails():
            return
        sid = self.headers.get("Mcp-Session-Id")
        headers: dict = {}
        if msg.get("method") == "initialize":
            sid = "up-" + secrets.token_hex(8)
            with self.owner._lock:
                self.owner.sessions.add(sid)
            headers["Mcp-Session-Id"] = sid
        elif sid is None:
            self._send(400, b'{"error":"session required"}')
            return
        elif sid not in self.owner.sessions:
            self._send(404, b'{"error":"unknown session"}')
            return
        answer = self.owner.answer(msg)
        if answer is None:
            self._send(202, b"", None)
            return
        if self.owner.mode == "sse":
            events = self.owner._take_queued() + [answer]
            out = b"".join(f"id: e{i}\ndata: {json.dumps(e)}\n\n".encode() for i, e in enumerate(events))
            self._send(200, b": fake\n\n" + out, "text/event-stream", headers)
        else:
            self._send(200, json.dumps(answer).encode(), "application/json", headers)

    def do_GET(self) -> None:  # noqa: N802
        self._record("GET", b"")
        if self._common_fails():
            return
        if not self.owner.get_stream:
            self._send(405, b"", None)
            return
        sid = self.headers.get("Mcp-Session-Id")
        if sid not in self.owner.sessions:
            self._send(404, b'{"error":"unknown session"}')
            return
        events = self.owner._take_queued()
        out = b"".join(f"id: g{i}\ndata: {json.dumps(e)}\n\n".encode() for i, e in enumerate(events))
        self._send(200, out or b": empty\n\n", "text/event-stream")

    def do_DELETE(self) -> None:  # noqa: N802
        self._record("DELETE", b"")
        sid = self.headers.get("Mcp-Session-Id")
        with self.owner._lock:
            known = sid in self.owner.sessions
            self.owner.sessions.discard(sid)
            if known:
                self.owner.deleted.append(sid)
        self._send(200 if known else 404, b"", None)
