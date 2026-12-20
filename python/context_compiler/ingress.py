"""Request ingress limits for the proxy (proxy-hardening plan Tasks 2-3, D1/D4/D9).

What lives here (Python, because it acts on the handler's socket and file objects, D3): the body reader with a size
cap and a total read deadline, the bounded admission of in-flight requests, the bounded drain of an unread body after
an early refusal, and the public error response. The decisions that have a Rust binding are taken there:
`_core.public_error(kind)` (the D9 code map) and `_core.deadline_next(...)` (the deadline arithmetic). An older
`_core` without them falls back to the same table / arithmetic below.

Environment (read once, by `Limits.from_env`; an invalid value logs a warning and keeps the default; 0 is invalid):
    CC_PROXY_MAX_BODY           bytes, default 32 MiB (never disabled)
    CC_PROXY_BODY_READ_TIMEOUT  seconds for the whole body, default 30 (`inf` or `off` disables)
    CC_PROXY_MAX_INFLIGHT       requests admitted at once per replica, default 256 (never disabled). Sizing rule:
                                peak concurrent sessions x (1 + subagent fan-out) x 2. A one-time warning is logged
                                when the in-flight count passes 80 % of the limit.

Request id (D9): the trace's request id when the request has one (it is the id the request's records carry), else a
fresh uuid4 hex (a request refused before its trace exists, e.g. `proxy_busy`).
"""
from __future__ import annotations

import json
import logging
import math
import os
import socket
import threading
import time
import uuid

try:
    from context_compiler import _core as _core_mod
except Exception:  # pragma: no cover - a package without its extension
    _core_mod = None

logger = logging.getLogger("cc_proxy.ingress")

DEFAULT_MAX_BODY = 32 * 1024 * 1024
DEFAULT_BODY_READ_TIMEOUT = 30.0
DEFAULT_MAX_INFLIGHT = 256
DRAIN_MAX = 64 * 1024  # bytes of an unread body read and discarded after an early answer
DRAIN_TIMEOUT = 0.5  # seconds the drain may take in total
_READ_CHUNK = 64 * 1024
MAX_LINE = 4096  # a chunk-size, chunk-end or trailer line longer than this is a malformed body (400)

# Same eight codes, statuses and messages as cc_proxy_core::errors::public (for an old _core without the binding).
_FALLBACK_ERRORS = {
    "upstream_unreachable": (502, "upstream_unreachable", "The upstream provider could not be reached."),
    "upstream_header_timeout": (504, "upstream_header_timeout", "The upstream provider did not respond in time."),
    "upstream_deadline": (504, "upstream_deadline", "The request exceeded its overall time limit."),
    "upstream_protocol_error": (502, "upstream_protocol_error", "The upstream provider sent an invalid response."),
    "upstream_redirect": (502, "upstream_redirect", "The upstream provider answered with a redirect, which is never followed."),
    "body_too_large": (413, "body_too_large", "The request body is too large."),
    "body_timeout": (408, "body_timeout", "The request body was not received in time."),
    "proxy_busy": (503, "proxy_busy", "The proxy is busy. Retry shortly."),
    "upstream_unavailable": (503, "upstream_unavailable", "The upstream provider is unavailable. Retry shortly."),
    "internal_error": (500, "internal_error", "Internal proxy error."),
}


def public_error(kind):
    """(status, code, message) for an internal failure kind (D9); unknown kinds are `internal_error`."""
    fn = getattr(_core_mod, "public_error", None)
    if fn is None:
        return _FALLBACK_ERRORS.get(kind, _FALLBACK_ERRORS["internal_error"])
    status, code, message = fn(kind)
    return int(status), str(code), str(message)


def new_request_id():
    return uuid.uuid4().hex


def error_response(kind, request_id=None, retry_after=None):
    """(status, headers, payload) of the D9 public error: `{"error":{type,code,message,request_id}}`, the header
    `x-cc-request-id`, `Connection: close`, and `Retry-After` when given."""
    status, code, message = public_error(kind)
    rid = request_id or new_request_id()
    payload = json.dumps({"error": {"type": "proxy_error", "code": code, "message": message,
                                    "request_id": rid}}).encode()
    headers = [("Content-Type", "application/json"), ("Content-Length", str(len(payload))),
               ("x-cc-request-id", rid), ("Connection", "close")]
    if retry_after is not None:
        headers.append(("Retry-After", str(retry_after)))
    return status, headers, payload


# ── configuration ──

def _parse_positive(raw, default, name, *, integer, allow_off):
    if raw is None or str(raw).strip() == "":
        return default
    s = str(raw).strip().lower()
    if allow_off and s in ("off", "inf", "+inf", "infinity"):
        return None  # disabled
    try:
        v = int(s) if integer else float(s)
    except ValueError:
        v = None
    if v is None or (not integer and not math.isfinite(v)) or v <= 0:
        logger.warning("%s=%r is not valid (a positive number%s); using the default %s", name, raw,
                       ", or inf/off" if allow_off else "", default)
        return default
    return v


class Limits:
    """The ingress limits, parsed once at start. `body_read_timeout` None = disabled."""

    def __init__(self, max_body=DEFAULT_MAX_BODY, body_read_timeout=DEFAULT_BODY_READ_TIMEOUT,
                 max_inflight=DEFAULT_MAX_INFLIGHT):
        self.max_body = max_body
        self.body_read_timeout = body_read_timeout
        self.max_inflight = max_inflight

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        return cls(
            max_body=_parse_positive(env.get("CC_PROXY_MAX_BODY"), DEFAULT_MAX_BODY, "CC_PROXY_MAX_BODY",
                                     integer=True, allow_off=False),
            body_read_timeout=_parse_positive(env.get("CC_PROXY_BODY_READ_TIMEOUT"), DEFAULT_BODY_READ_TIMEOUT,
                                              "CC_PROXY_BODY_READ_TIMEOUT", integer=False, allow_off=True),
            max_inflight=_parse_positive(env.get("CC_PROXY_MAX_INFLIGHT"), DEFAULT_MAX_INFLIGHT,
                                         "CC_PROXY_MAX_INFLIGHT", integer=True, allow_off=False),
        )


# ── admission ──

class Admission:
    """Bounded in-flight requests: a non-blocking acquire (`try_enter`), released by `leave` on every exit path."""

    def __init__(self, max_inflight):
        self.max_inflight = max_inflight
        self._sem = threading.BoundedSemaphore(max_inflight)
        self._lock = threading.Lock()
        self.inflight_now = 0
        self.rejected_busy = 0
        self._warned = False

    def try_enter(self):
        if not self._sem.acquire(blocking=False):
            with self._lock:
                self.rejected_busy += 1
            return False
        with self._lock:
            self.inflight_now += 1
            warn = not self._warned and self.inflight_now * 5 > self.max_inflight * 4
            if warn:
                self._warned = True
        if warn:
            logger.warning("in-flight requests passed 80%% of CC_PROXY_MAX_INFLIGHT=%d (size it as peak sessions x "
                           "(1 + fan-out) x 2)", self.max_inflight)
        return True

    def leave(self):
        with self._lock:
            self.inflight_now -= 1
        self._sem.release()


def status(limits, admission):
    """/__cc_status.timeouts (Task 3; Task 5 adds the upstream timeouts)."""
    return {"max_body": limits.max_body, "body_read_timeout_s": limits.body_read_timeout,
            "max_inflight": limits.max_inflight, "inflight_now": admission.inflight_now,
            "rejected_busy": admission.rejected_busy}


# ── the body reader ──

class BodyError(Exception):
    """A body the proxy will not use. `status` 400/411 (malformed; answered in the old shape) or 413/408 with the D9
    `code` `body_too_large` / `body_timeout` (answered with the public error)."""

    def __init__(self, status, message, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


def _too_large():
    return BodyError(413, "request body too large", "body_too_large")


def _remaining(start_ms, timeout):
    """Seconds left of a body-read budget of `timeout` s started at `start_ms` (monotonic ms); None once passed."""
    now_ms = time.monotonic() * 1000.0
    fn = getattr(_core_mod, "deadline_next", None)
    if fn is not None:
        inf = math.inf  # only the overall budget applies to a body read
        left = fn(start_ms, inf, inf, inf, float(timeout), "idle", now_ms)
    else:
        left = timeout - max(0.0, now_ms - start_ms) / 1000.0
        left = left if left > 0 else None
    return None if left is None or left < 0.001 else left


class _Reader:
    """Reads from `rfile` within one total deadline, setting the socket's timeout before each read."""

    def __init__(self, rfile, sock, timeout):
        self.rfile, self.sock, self.timeout = rfile, sock, timeout
        self.start_ms = time.monotonic() * 1000.0

    def _arm(self):
        if self.timeout is None or self.sock is None:
            return
        left = _remaining(self.start_ms, self.timeout)
        if left is None:
            raise BodyError(408, "request body not received in time", "body_timeout")
        self.sock.settimeout(left)

    def _call(self, fn, *a):
        self._arm()
        try:
            return fn(*a)
        except (socket.timeout, TimeoutError):
            raise BodyError(408, "request body not received in time", "body_timeout") from None

    def _read1(self):
        return getattr(self.rfile, "read1", None) or self.rfile.read

    def readline(self, n=MAX_LINE):
        """One line of at most `n` bytes, built from peek/read1 so every recv is preceded by a deadline check.
        Longer: 400. Returns what arrived when the stream ends first (the caller treats it as malformed)."""
        out = bytearray()
        peek = getattr(self.rfile, "peek", None)
        while True:
            if peek is not None:
                buf = self._call(peek, 1)
                if not buf:
                    return bytes(out)
                i = buf.find(b"\n")
                take = (i + 1) if i >= 0 else len(buf)
                take = min(take, n + 1 - len(out))
                piece = self.rfile.read(take)  # already buffered: no recv
            else:
                piece = self._call(self.rfile.read, 1)
                if not piece:
                    return bytes(out)
            out += piece
            if out.endswith(b"\n"):
                return bytes(out)
            if len(out) > n:
                raise BodyError(400, "malformed chunked body")

    def read_exact(self, n):
        out = bytearray()
        # read1: at most one recv per call, so the deadline is checked between recvs (read(n) loops inside)
        read = self._read1()
        while len(out) < n:
            chunk = self._call(read, min(_READ_CHUNK, n - len(out)))
            if not chunk:
                break
            out += chunk
        return bytes(out)



def effective_limit(limit, max_body):
    """The stricter of a route's own cap and the global cap (None = no cap from that side)."""
    caps = [c for c in (limit, max_body) if c is not None]
    return min(caps) if caps else None


def read_body(headers, rfile, limit=None, timeout=None, sock=None):
    """A request body: by Content-Length, or decoded from `Transfer-Encoding: chunked` (which wins over a length).
    Raises BodyError(411) for another transfer coding, (400) for a malformed chunked body or length, (413
    `body_too_large`) for a body longer than `limit` bytes (None: no limit), refused before any body byte is read
    when announced by Content-Length and cut as it arrives when chunked, and (408 `body_timeout`) when the whole body
    has not arrived within `timeout` seconds (None: no deadline; needs `sock`). The socket's previous timeout is
    restored afterwards."""
    prev = sock.gettimeout() if (sock is not None and timeout is not None) else None
    r = _Reader(rfile, sock, timeout)
    try:
        return _read(headers, r, limit)
    finally:
        if sock is not None and timeout is not None:
            try:
                sock.settimeout(prev)
            except OSError:
                pass


def _read(headers, r, limit):
    te = [t.strip().lower() for t in ",".join(headers.get_all("Transfer-Encoding") or []).split(",") if t.strip()]
    if te:
        if te != ["chunked"]:
            raise BodyError(411, "unsupported Transfer-Encoding; send a Content-Length")
        out = bytearray()
        while True:
            line = r.readline()
            if not line.endswith(b"\n"):
                raise BodyError(400, "malformed chunked body")
            head = line.split(b";", 1)[0] if b";" in line else line[:-2] if line.endswith(b"\r\n") else line[:-1]
            if not head or head.strip(b"0123456789abcdefABCDEF"):  # hex digits only: int() takes "+5", "1_0", " 5"
                raise BodyError(400, "malformed chunked body")
            size = int(head, 16)
            if size < 0:
                raise BodyError(400, "malformed chunked body")
            if limit is not None and len(out) + size > limit:
                raise _too_large()
            if size == 0:
                while True:  # trailers, up to the empty line
                    t = r.readline()
                    if not t.endswith(b"\n"):
                        raise BodyError(400, "malformed chunked body")
                    if t in (b"\r\n", b"\n"):
                        return bytes(out)
            chunk = r.read_exact(size)
            if len(chunk) != size or r.readline(3) not in (b"\r\n", b"\n"):
                raise BodyError(400, "malformed chunked body")
            out += chunk
    raw = headers.get("Content-Length")
    raw = "0" if raw is None or raw == "" else raw
    if not (raw.isascii() and raw.isdigit()):  # digits only: int() would take "+5", " 5", "1_0"
        raise BodyError(400, "malformed Content-Length")
    length = int(raw)
    if limit is not None and length > limit:
        raise _too_large()
    return r.read_exact(length) if length > 0 else b""


# ── after an early answer ──

def unread_length(headers):
    """Body bytes the client announced (Content-Length), None when unknown (chunked), 0 when there is none."""
    if headers.get("Transfer-Encoding") is not None:
        return None
    raw = headers.get("Content-Length") or "0"
    return int(raw) if raw.isascii() and raw.isdigit() else None


def drain(rfile, sock, remaining, cap=DRAIN_MAX, timeout=DRAIN_TIMEOUT):
    """After the answer to a request whose body was not (fully) read: read and discard up to `cap` bytes within
    `timeout` s, then half-close (SHUT_WR) so the client reads the answer and an end of stream instead of a TCP reset
    (Windows resets a connection closed with unread received data). `remaining` 0: nothing to do. Never raises.
    Returns the bytes discarded."""
    if remaining == 0:
        return 0
    want = cap if remaining is None else min(cap, remaining)
    got = 0
    deadline = time.monotonic() + timeout
    try:
        read = getattr(rfile, "read1", None) or rfile.read
        while got < want:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            if sock is not None:
                sock.settimeout(left)
            chunk = read(min(_READ_CHUNK, want - got))
            if not chunk:
                break
            got += len(chunk)
    except Exception:  # timeout, reset: the drain is best effort
        pass
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
    return got


def client_gone(sock):
    """True only when the client has definitely gone (hardening Task 6): a reset / abort, or a clean FIN (the peek
    reads b""). A FIN counts as gone, as nginx treats it: a client that half-closes its side while it still waits for
    the reply is not supported. Pipelined bytes mean the client is alive. Any other outcome (no socket, an fd select()
    cannot take, an unexpected error) is NOT gone: the relay goes on. Checked once per upstream read; never blocks."""
    if sock is None or not hasattr(sock, "fileno"):
        return False
    import select
    try:
        fd = sock.fileno()
        if fd < 0:
            return False
        if hasattr(select, "poll"):  # Linux / Docker: no FD_SETSIZE limit (an fd >= 1024 works)
            p = select.poll()
            p.register(fd, select.POLLIN | getattr(select, "POLLRDHUP", 0))
            ready = bool(p.poll(0))
        else:  # Windows: select() limits the socket count, not the fd value
            ready = bool(select.select([sock], [], [], 0)[0])
        if not ready:
            return False
        return sock.recv(1, socket.MSG_PEEK) == b""
    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
        return True
    except Exception:
        return False
