"""A local fake of Bedrock Runtime for the Converse adapter tests (no network): `POST /model/{id}/converse` answers a JSON
reply, `POST /model/{id}/converse-stream` answers an AWS event stream (the binary framing botocore parses), any other
route answers 404. It records every request that arrives, so a test can prove a refused call never did."""
from __future__ import annotations

import json
import struct
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import unquote


def _header(name: str, value: str) -> bytes:
    n, v = name.encode(), value.encode()
    return bytes([len(n)]) + n + b"\x07" + struct.pack(">H", len(v)) + v


def event_frame(name: str, payload: Any) -> bytes:
    """One `application/vnd.amazon.eventstream` message: prelude (lengths, CRC), headers, JSON payload, CRC."""
    headers = _header(":message-type", "event") + _header(":event-type", name) + _header(":content-type", "application/json")
    body = json.dumps(payload).encode("utf-8")
    total = 12 + len(headers) + len(body) + 4
    prelude = struct.pack(">II", total, len(headers))
    prelude += struct.pack(">I", zlib.crc32(prelude) & 0xFFFFFFFF)
    msg = prelude + headers + body
    return msg + struct.pack(">I", zlib.crc32(msg) & 0xFFFFFFFF)


class FakeBedrock:
    """`reply`: the JSON a `converse` call gets; `events`: a list of `(name, payload)` a `converse-stream` call gets."""

    def __init__(self) -> None:
        self.reply: dict = {}
        self.events: list = []
        self.requests: list = []  # (path, body bytes)
        self.fail_after: Optional[int] = None  # a stream is cut after this many events
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(n)
                path = unquote(self.path)
                outer.requests.append((path, body))
                if path.endswith("/converse-stream"):
                    events = outer.events if outer.fail_after is None else outer.events[:outer.fail_after]
                    data = b"".join(event_frame(name, payload) for name, payload in events)
                    ctype = "application/vnd.amazon.eventstream"
                elif path.endswith("/converse"):
                    data, ctype = json.dumps(outer.reply).encode("utf-8"), "application/json"
                else:
                    data, ctype = b"{}", "application/json"
                    self.send_response(404)
                    self.send_header("content-type", ctype)
                    self.send_header("content-length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.send_response(200)
                self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def arrived(self) -> int:
        return len(self.requests)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
