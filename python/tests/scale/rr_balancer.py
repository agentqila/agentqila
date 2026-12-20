"""A round-robin HTTP/1.1 reverse proxy for the scaling test (C3 R3 Task 13, SO1: correct under plain round-robin).

Each request goes to the next upstream in turn, on a fresh upstream connection; the request head and body are passed
on byte for byte (nothing stripped, nothing added), and the response comes back byte for byte with one header added
after the status line: `x-scale-replica: <upstream name>`. A streamed (chunked or close-delimited) reply is relayed
piece by piece as it arrives. The client connection is kept for the next request when the exchange allows it
(HTTP/1.1 framing, no `Connection: close`); a close-delimited reply closes it, as the upstream did.

`x-scale-pin: <index or name>` (test only) sends that one request to the named upstream instead of the next in turn
(probes, per-replica revocation checks). It is forwarded like every other header. An unknown pin answers 502.

Optional `ready_path` (e.g. `/__cc_ready`): probe each upstream every 100 ms and skip those not answering 200, as a
real balancer would; the scaling test runs without it (plain round-robin, per the plan). The balancer runs its own
event loop on a daemon thread, so synchronous test code can start and stop it."""
from __future__ import annotations

import asyncio
import itertools
import threading
import time
from typing import Optional, Sequence

from . import _http1

PIN_HEADER = "x-scale-pin"
REPLICA_HEADER = "x-scale-replica"


class Upstream:
    __slots__ = ("name", "host", "port", "ready", "requests", "errors")

    def __init__(self, name: str, host: str, port: int):
        self.name, self.host, self.port = name, host, int(port)
        self.ready = True
        self.requests = 0
        self.errors = 0


class RRBalancer:
    def __init__(self, upstreams: Sequence[tuple], host: str = "127.0.0.1", port: int = 0,
                 ready_path: Optional[str] = None, connect_timeout: float = 5.0):
        if not upstreams:
            raise ValueError("at least one upstream")
        self.upstreams = [Upstream(*u) for u in upstreams]
        self.host, self.port = host, port
        self.ready_path = ready_path
        self.connect_timeout = connect_timeout
        self._rr = itertools.count()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._server = None
        self._thread: Optional[threading.Thread] = None
        self._started = threading.Event()
        self._error: Optional[BaseException] = None
        self.pinned = 0
        self.unknown_pins = 0

    # ── lifecycle ──
    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> "RRBalancer":
        self._thread = threading.Thread(target=self._run, name="cc-scale-balancer", daemon=True)
        self._thread.start()
        if not self._started.wait(10):
            raise RuntimeError("balancer did not start")
        if self._error is not None:
            raise RuntimeError(f"balancer did not start: {type(self._error).__name__}")
        return self

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            self._server = loop.run_until_complete(asyncio.start_server(self._client, self.host, self.port,
                                                                        limit=_http1.MAX_HEAD))
            self.port = self._server.sockets[0].getsockname()[1]
            if self.ready_path:
                loop.create_task(self._probe())
        except BaseException as e:  # noqa: BLE001 - reported by start()
            self._error = e
            self._started.set()
            return
        self._started.set()
        try:
            loop.run_forever()
        finally:
            loop.close()

    def stop(self) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        async def close():
            self._server.close()
            for t in [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]:
                t.cancel()
        try:
            asyncio.run_coroutine_threadsafe(close(), loop).result(5)
        except Exception:  # noqa: BLE001
            pass
        loop.call_soon_threadsafe(loop.stop)
        if self._thread is not None:
            self._thread.join(5)

    def counts(self) -> dict:
        """{upstream name: requests sent to it}."""
        return {u.name: u.requests for u in self.upstreams}

    # ── routing ──
    def pick(self, pin: Optional[str]) -> Optional[Upstream]:
        if pin is not None:
            pin = pin.strip()
            for i, u in enumerate(self.upstreams):
                if pin == u.name or pin == str(i):
                    return u
            return None
        live = [u for u in self.upstreams if u.ready] or self.upstreams
        return live[next(self._rr) % len(live)]

    async def _probe(self) -> None:
        while True:
            for u in self.upstreams:
                u.ready = await self._ready(u)
            await asyncio.sleep(0.1)

    async def _ready(self, u: Upstream) -> bool:
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection(u.host, u.port), 1.0)
        except (OSError, asyncio.TimeoutError):
            return False
        try:
            w.write(f"GET {self.ready_path} HTTP/1.1\r\nHost: {u.host}:{u.port}\r\nConnection: close\r\n\r\n"
                    .encode("latin-1"))
            await w.drain()
            head = await asyncio.wait_for(_http1.read_head(r), 1.0)
            return head is not None and head.status == 200
        except Exception:  # noqa: BLE001
            return False
        finally:
            w.close()

    # ── one client connection ──
    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                head = await _http1.read_head(reader)
                if head is None:
                    return
                if not await self._exchange(head, reader, writer):
                    return
        except (_http1.FramingError, asyncio.IncompleteReadError, ConnectionError, OSError):
            return
        finally:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def _exchange(self, head: _http1.Head, reader, writer) -> bool:
        """Relay one request and its response; True when the client connection may carry another request."""
        pin = head.get(PIN_HEADER)
        up = self.pick(pin)
        req_kind = _http1.body_kind(head, response=False)
        if up is None:
            self.unknown_pins += 1
            await _drain_body(reader, head, req_kind)
            await _plain(writer, 502, "unknown pin", None)
            return req_kind != "close"
        if pin is not None:
            self.pinned += 1
        up.requests += 1
        try:
            ur, uw = await asyncio.wait_for(asyncio.open_connection(up.host, up.port, limit=_http1.MAX_HEAD),
                                            self.connect_timeout)
        except (OSError, asyncio.TimeoutError):
            up.errors += 1
            await _drain_body(reader, head, req_kind)
            await _plain(writer, 502, "upstream unreachable", up.name)
            return True
        try:
            uw.write(head.raw + b"\r\n\r\n")
            async for piece in _http1.raw_body(reader, head, req_kind):
                uw.write(piece)
            await uw.drain()
            resp = await _http1.read_head(ur)
            if resp is None:
                up.errors += 1
                await _plain(writer, 502, "upstream closed", up.name)
                return False
            kind = _http1.body_kind(resp, response=True, request_method=head.method)
            first, _, rest = resp.raw.partition(b"\r\n")
            out = first + b"\r\n" + f"{REPLICA_HEADER}: {up.name}".encode("latin-1")
            out += (b"\r\n" + rest if rest else b"") + b"\r\n\r\n"
            writer.write(out)
            await writer.drain()
            async for piece in _http1.raw_body(ur, resp, kind):
                writer.write(piece)
                await writer.drain()
            return _http1.keep_alive(head, resp, kind)
        except (_http1.FramingError, asyncio.IncompleteReadError, ConnectionError, OSError):
            up.errors += 1
            return False
        finally:
            try:
                uw.close()
            except Exception:  # noqa: BLE001
                pass


async def _drain_body(reader, head, kind) -> None:
    async for _ in _http1.raw_body(reader, head, kind):
        pass


async def _plain(writer, status: int, text: str, name: Optional[str]) -> None:
    body = text.encode()
    extra = f"{REPLICA_HEADER}: {name}\r\n" if name else ""
    writer.write((f"HTTP/1.1 {status} Bad Gateway\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
                  f"{extra}\r\n").encode("latin-1") + body)
    await writer.drain()


def wait_until(pred, timeout: float, step: float = 0.05) -> bool:
    """Poll `pred` until true or `timeout` seconds pass; the last answer."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())
