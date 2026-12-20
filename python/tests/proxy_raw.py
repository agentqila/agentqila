"""A raw-socket HTTP client for the proxy's connection tests: one connection, requests written as bytes, responses
parsed by hand (so what the proxy does to the connection is seen as it is, not as a client library smooths it)."""
import json
import socket

import proxy_session as ps

BODY = {"model": "claude-opus-5-5", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}


class Resp:
    def __init__(self, version, status, headers, body):
        self.version, self.status, self.headers, self.body = version, status, headers, body

    @property
    def closes(self):
        return self.headers.get("connection", "").lower() == "close" or self.version == "HTTP/1.0"


class Client:
    """One raw connection to the proxy."""

    def __init__(self, addr, timeout=15):
        self.addr = addr
        self.s = socket.create_connection(addr, timeout=timeout)
        self.f = self.s.makefile("rb")

    def req(self, method, path, body=None, headers=None, version="HTTP/1.1"):
        lines = [f"{method} {path} {version}", f"Host: {self.addr[0]}:{self.addr[1]}"]
        hdrs = dict(headers or {})
        if body is not None and "Content-Length" not in hdrs and "Transfer-Encoding" not in hdrs:
            hdrs["Content-Length"] = str(len(body))
        lines += [f"{k}: {v}" for k, v in hdrs.items()]
        return ("\r\n".join(lines) + "\r\n\r\n").encode() + (body or b"")

    def messages(self, payload=None, **headers):
        return self.req("POST", "/v1/messages", json.dumps(payload or BODY).encode(), {
            "Content-Type": "application/json", "anthropic-version": "2023-06-01", "User-Agent": ps.UA, **headers})

    def send(self, data):
        self.s.sendall(data)

    def response(self):
        """The next response, or None at end of stream. A body without a Content-Length is read to the close."""
        line = self.f.readline()
        if not line:
            return None
        parts = line.split()
        version, status = parts[0].decode(), int(parts[1])
        headers = {}
        while True:
            h = self.f.readline()
            if h in (b"\r\n", b"\n", b""):
                break
            k, v = h.decode("latin-1").split(":", 1)
            headers[k.strip().lower()] = v.strip()
        if "content-length" in headers:
            body = self.f.read(int(headers["content-length"]))
        elif status in (204, 304) or status < 200:
            body = b""
        else:
            body = self.f.read()
        return Resp(version, status, headers, body)

    def ask(self, data):
        self.send(data)
        return self.response()

    def at_eof(self, timeout=4.0):
        """True when the proxy closed the connection (within `timeout`); False when it is still open and silent."""
        self.s.settimeout(timeout)
        try:
            return self.f.read(1) == b""
        except (socket.timeout, TimeoutError):
            return False
        except OSError:
            return True

    def close(self):
        try:
            self.f.close()
        finally:
            self.s.close()
