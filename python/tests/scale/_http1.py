"""HTTP/1.1 message framing over asyncio streams, shared by the balancer and the load generator's client.

Only what the harness needs: a head (start line + headers, kept as raw bytes so a relay can pass it on unchanged), a
body framed by Content-Length, by chunked transfer coding, or (responses only) by the connection closing. Nothing
here inspects content."""
from __future__ import annotations

import asyncio
from typing import AsyncIterator, Optional

MAX_HEAD = 256 * 1024
_NO_BODY_STATUS = (204, 304)


class FramingError(Exception):
    """A message the harness cannot frame (a bad head, a bad chunk size)."""


class Head:
    """A parsed start line and headers; `raw` is the head exactly as read, without the final blank line."""

    __slots__ = ("start", "headers", "raw")

    def __init__(self, start: str, headers: list, raw: bytes):
        self.start, self.headers, self.raw = start, headers, raw

    def get(self, name: str) -> Optional[str]:
        low = name.lower()
        for k, v in self.headers:
            if k.lower() == low:
                return v
        return None

    def tokens(self, name: str) -> set:
        """The comma-separated values of every `name` header, lower case (Connection, Transfer-Encoding)."""
        low = name.lower()
        return {t.strip().lower() for k, v in self.headers if k.lower() == low for t in v.split(",") if t.strip()}

    @property
    def version(self) -> str:
        """The HTTP version of a response (first token) or a request (last token)."""
        parts = self.start.split()
        if not parts:
            return ""
        return parts[0] if parts[0].startswith("HTTP/") else parts[-1]

    @property
    def status(self) -> int:
        parts = self.start.split()
        try:
            return int(parts[1])
        except (IndexError, ValueError):
            raise FramingError("bad status line") from None

    @property
    def method(self) -> str:
        return self.start.split(" ", 1)[0]

    @property
    def target(self) -> str:
        parts = self.start.split(" ")
        return parts[1] if len(parts) > 1 else ""


async def read_head(reader: asyncio.StreamReader) -> Optional[Head]:
    """The next head on `reader`, or None at a clean end of stream before any byte of it."""
    try:
        raw = await reader.readuntil(b"\r\n\r\n")
    except asyncio.IncompleteReadError as e:
        if not e.partial.strip():
            return None
        raise FramingError("connection closed inside a head") from None
    except asyncio.LimitOverrunError:
        raise FramingError("head too large") from None
    raw = raw[:-4]
    lines = raw.split(b"\r\n")
    start = lines[0].decode("latin-1")
    headers = []
    for ln in lines[1:]:
        if b":" not in ln:
            raise FramingError("bad header line")
        k, v = ln.split(b":", 1)
        headers.append((k.decode("latin-1").strip(), v.decode("latin-1").strip()))
    return Head(start, headers, raw)


def body_kind(head: Head, *, response: bool, request_method: str = "GET") -> str:
    """`none`, `length`, `chunked` or `close` (responses only: the body ends when the connection closes)."""
    if response:
        st = head.status
        if 100 <= st < 200 or st in _NO_BODY_STATUS or request_method.upper() == "HEAD":
            return "none"
    if "chunked" in head.tokens("transfer-encoding"):
        return "chunked"
    if head.get("content-length") is not None:
        return "length"
    return "close" if response else "none"


async def raw_body(reader: asyncio.StreamReader, head: Head, kind: str, size: int = 65536) -> AsyncIterator[bytes]:
    """The body's bytes as framed on the wire (chunk sizes and trailers included), piece by piece, so a relay can
    write each piece as it arrives (streamed replies stay streamed)."""
    if kind == "none":
        return
    if kind == "length":
        try:
            left = int(head.get("content-length") or "0")
        except ValueError:
            raise FramingError("bad content-length") from None
        while left > 0:
            piece = await reader.read(min(size, left))
            if not piece:
                raise FramingError("connection closed inside a body")
            left -= len(piece)
            yield piece
        return
    if kind == "chunked":
        while True:
            line = await reader.readuntil(b"\r\n")
            try:
                n = int(line.split(b";", 1)[0].strip(), 16)
            except ValueError:
                raise FramingError("bad chunk size") from None
            yield line
            if n == 0:
                while True:  # trailers, then the blank line
                    t = await reader.readuntil(b"\r\n")
                    yield t
                    if t == b"\r\n":
                        return
            left = n + 2  # the chunk and its CRLF
            while left > 0:
                piece = await reader.read(min(size, left))
                if not piece:
                    raise FramingError("connection closed inside a chunk")
                left -= len(piece)
                yield piece
    # close-delimited
    while True:
        piece = await reader.read(size)
        if not piece:
            return
        yield piece


def dechunk(raw: bytes) -> bytes:
    """The payload of a complete chunked body (`raw` as framed on the wire)."""
    out, i = bytearray(), 0
    while True:
        j = raw.index(b"\r\n", i)
        n = int(raw[i:j].split(b";", 1)[0].strip(), 16)
        i = j + 2
        if n == 0:
            return bytes(out)
        out += raw[i:i + n]
        i += n + 2


def keep_alive(req: Head, resp: Head, kind: str) -> bool:
    """Whether the client connection may carry another request after this exchange."""
    if kind == "close" or "close" in req.tokens("connection") or "close" in resp.tokens("connection"):
        return False
    if resp.version == "HTTP/1.0":
        return "keep-alive" in resp.tokens("connection")
    return True
