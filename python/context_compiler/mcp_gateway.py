"""C3 R3 MCP gateway data plane (spec decisions M3, M6-M10, M14-M18): I/O only. Every decision about a message is
cc-catalog's (contract 6, `catalog.mcp_gate`): the gateway builds one McpGate per HTTP request and carries out its
answers. This module holds the upstream Streamable HTTP client, the SSE reader, the per-replica probe of the upstream's
tool and prompt lists, the session cache and the decision records.

Fail closed everywhere: no policy, no gateway row (or more than one), no probe, no session, no credential, an address
that is not allowed, a redirect, an oversized or malformed answer -> refused with a fixed code, never forwarded.

- Upstream requests carry only `Content-Type`, `Accept`, `MCP-Protocol-Version`, `Last-Event-ID`, the upstream session
  id (translated from the gateway's) and the server's credential (M7). Nothing else a caller sends is forwarded.
- Every connection resolves the endpoint host, checks every resolved address (M6: loopback only with
  CC_MCP_ALLOW_LOOPBACK_HTTP=1; private, shared, link-local, unspecified, multicast, IPv4-mapped/-compatible, NAT64 and
  6to4 never) and connects to the checked address (no second resolution, so DNS rebinding cannot swap it).
- Redirects are never followed. Timeouts and sizes are M18's.
- Nothing here logs or records a tool's arguments, results or definitions, a secret, a URL or a session id: logs carry
  exception type names, records carry ids, the tool key and codes."""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import socket
import ssl
import _socket
import threading
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Iterator, Optional
from urllib.parse import urlsplit

from context_compiler import catalog, mcp_store, obo_exchange
from context_compiler.obo_exchange import ExchangeRefused
from context_compiler.tool_access import TOOL_MAX, PolicyUnavailable, _ident_parts

logger = logging.getLogger(__name__)

#: The MCP protocol versions spoken on both sides (M3).
PROTOCOL_VERSIONS = ("2025-03-26", "2025-06-18", "2025-11-25")
#: The version the probe asks the upstream for.
PROBE_PROTOCOL = "2025-06-18"
MAX_CLIENT_BODY = 4 * 1024 * 1024
MAX_UPSTREAM_MESSAGE = 16 * 1024 * 1024
CONNECT_TIMEOUT_S = 5.0
FIRST_BYTE_TIMEOUT_S = 30.0
SSE_IDLE_TIMEOUT_S = 300.0
PROBE_TIMEOUT_S = 10.0
#: The whole exchange of a forwarded request answered with JSON (connect, send, first byte, body). An SSE answer is
#: bound by the deadline until its headers, then by SSE_IDLE_TIMEOUT_S between reads.
FORWARD_TIMEOUT_S = 60.0
#: After a failed probe, requests to that server answer `upstream_unavailable` at once for this long (per replica):
#: a burst to a dead upstream neither waits for probes nor holds stream slots.
PROBE_RETRY_S = 3.0
#: The most bytes of upstream messages one probe reads (the canonical snapshot is at most 1 MiB; the margin covers
#: `_meta`, whitespace and the JSON-RPC envelopes). Past it the probe fails closed (`upstream_too_large`).
PROBE_MAX_BYTES = 2 * 1024 * 1024
MAX_STREAMS = 256
#: The most list pages a probe reads per list.
MAX_PROBE_PAGES = 100
SESSION_CACHE_S = 30.0
#: The most per-principal probe entries (exchange servers) a replica keeps across its probe maps; least recently
#: used first out. `Prober.invalidate` drops them all.
MAX_PRINCIPAL_PROBES = 1024
REFUSED = -32003
_JSON = "application/json"
_SSE = "text/event-stream"
_VISIBLE = re.compile(r"[\x21-\x7e]{1,256}")
#: Methods whose decision needs the probe: the approved tool / prompt names, a list answered from it, or the
#: quarantine check before anything of the server's is read (M10). initialize, ping, logging/setLevel, notifications
#: and anything off the allow-list do not.
_PROBED = frozenset({"tools/list", "tools/call", "prompts/list", "prompts/get", "resources/list",
                     "resources/templates/list", "resources/read", "resources/subscribe", "resources/unsubscribe",
                     "completion/complete"})


class UpstreamUnavailable(Exception):
    """The upstream cannot be used for this request (refused address or endpoint, connect / read failure, timeout,
    redirect, HTTP error, oversized or malformed answer, unsupported protocol). The message is a fixed code."""

    def __init__(self, code: str = "upstream_unavailable"):
        super().__init__(code)
        self.code = code


class CredentialUnavailable(Exception):
    """The server's credential reference is set but cannot be read (503 `upstream_credential_unavailable`)."""


class SessionStoreUnavailable(Exception):
    """The session store cannot answer (503 `session_store_unavailable`)."""


# --- addresses and connections -------------------------------------------------------------------------------------

def loopback_allowed() -> bool:
    return os.environ.get(mcp_store.LOOPBACK_ENV, "") == "1"


#: The connect-time address rule is the registration rule (mcp_store.address_allowed).
address_allowed = mcp_store.address_allowed


#: The most lookups that may be in flight at once (a lookup that outlives its timeout keeps its slot until the
#: resolver returns, so a hung resolver cannot pile up threads).
MAX_LOOKUPS = 32
_LOOKUPS = threading.BoundedSemaphore(MAX_LOOKUPS)


def _getaddrinfo(host: str, port: int, timeout: float) -> list:
    """socket.getaddrinfo bounded by `timeout` seconds: the lookup runs on a daemon thread; a lookup that does not
    answer in time (or no free lookup slot) raises UpstreamUnavailable."""
    if timeout <= 0 or not _LOOKUPS.acquire(blocking=False):
        raise UpstreamUnavailable("upstream_timeout")
    box: dict = {}
    done = threading.Event()

    def run() -> None:
        try:
            box["infos"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        except (OSError, UnicodeError):
            box["error"] = True
        finally:
            _LOOKUPS.release()
            done.set()
    threading.Thread(target=run, name="cc-mcp-dns", daemon=True).start()
    if not done.wait(timeout):
        raise UpstreamUnavailable("upstream_timeout")
    if "infos" not in box:
        raise UpstreamUnavailable()
    return box["infos"]


def _resolve(host: str, port: int, timeout: float = CONNECT_TIMEOUT_S) -> list:
    """Every address `host` resolves to (within `timeout` seconds), each checked; any refused address refuses the
    connection (fail closed)."""
    infos = _getaddrinfo(host, port, timeout)
    loopback = loopback_allowed()
    out = []
    for fam, _, _, _, sa in infos:
        if fam not in (socket.AF_INET, socket.AF_INET6):
            continue
        if not address_allowed(sa[0], loopback):
            raise UpstreamUnavailable("upstream_address_refused")
        out.append((fam, sa))
    if not out:
        raise UpstreamUnavailable()
    return out


def _connect(addrs: list, timeout: float) -> socket.socket:
    for fam, sa in addrs:
        s = socket.socket(fam, socket.SOCK_STREAM)
        try:
            s.settimeout(timeout)
            s.connect(sa)
            return s
        except OSError:
            s.close()
    raise UpstreamUnavailable()


class _Conn(http.client.HTTPConnection):
    """An HTTP connection to an address checked before the connect (never a second resolution)."""

    def __init__(self, host: str, port: int, addrs: list, connect_timeout: float):
        super().__init__(host, port, timeout=connect_timeout)
        self._addrs, self._connect_timeout = addrs, connect_timeout

    def connect(self) -> None:
        self.sock = _connect(self._addrs, self._connect_timeout)


class _TlsConn(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, addrs: list, connect_timeout: float):
        super().__init__(host, port, timeout=connect_timeout, context=ssl.create_default_context())
        self._addrs, self._connect_timeout = addrs, connect_timeout

    def connect(self) -> None:
        sock = _connect(self._addrs, self._connect_timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except (OSError, ValueError):
            sock.close()
            raise UpstreamUnavailable() from None


# --- SSE -----------------------------------------------------------------------------------------------------------

def sse_events(readline: Callable[[int], bytes], max_event: int = MAX_UPSTREAM_MESSAGE) -> Iterator[tuple]:
    """Parse a `text/event-stream` read by `readline(limit)`: yields `(last_event_id, data)` per complete `message`
    event (other event types are skipped; an event cut off by the end of the stream is discarded). An event or line
    larger than `max_event` bytes, or one that is not UTF-8, raises UpstreamUnavailable."""
    data: list = []
    size, etype, last_id = 0, None, None
    while True:
        line = readline(max_event + 3)
        if not line:
            return
        if not line.endswith(b"\n"):
            if len(line) > max_event + 2:
                raise UpstreamUnavailable("upstream_too_large")
            return  # the stream ended inside a line: the event is incomplete
        line = line.rstrip(b"\n").rstrip(b"\r")
        if not line:
            if data and etype in (None, "message"):
                yield last_id, "\n".join(data)
            data, size, etype = [], 0, None
            continue
        if line.startswith(b":"):
            continue
        name, _, value = line.partition(b":")
        if value.startswith(b" "):
            value = value[1:]
        try:
            text = value.decode("utf-8")
        except UnicodeDecodeError:
            raise UpstreamUnavailable("upstream_invalid") from None
        if name == b"data":
            size += len(value) + 1
            if size > max_event:
                raise UpstreamUnavailable("upstream_too_large")
            data.append(text)
        elif name == b"id":
            if "\x00" not in text:
                last_id = text
        elif name == b"event":
            etype = text


def _sse_frame(event_id: Optional[str], message: str) -> bytes:
    lines = [f"id: {event_id}"] if event_id is not None and _VISIBLE.fullmatch(event_id) else []
    lines += ["data: " + part for part in message.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def _strict_json(text: Any) -> Any:
    """JSON with no repeated object key and no NaN / Infinity; raises ValueError."""
    def pairs(items: list) -> dict:
        out: dict = {}
        for k, v in items:
            if k in out:
                raise ValueError("duplicate key")
            out[k] = v
        return out

    def const(_: str) -> Any:
        raise ValueError("not JSON")
    return json.loads(text, object_pairs_hook=pairs, parse_constant=const)


# --- upstream ------------------------------------------------------------------------------------------------------

class UpstreamResponse:
    """One upstream answer: `status`, `content_type`, `session` (the upstream's Mcp-Session-Id, checked, or None).
    `messages()` yields `(event_id, json_text)` from a JSON or SSE body; `close()` ends the connection."""

    def __init__(self, conn: http.client.HTTPConnection, resp: http.client.HTTPResponse, idle_timeout: float,
                 watchdog: Optional[threading.Timer] = None):
        self._conn, self._resp, self._idle, self._watchdog = conn, resp, idle_timeout, watchdog
        self.status = resp.status
        self.content_type = (resp.getheader("Content-Type") or "").split(";", 1)[0].strip().lower()
        sid = resp.getheader("Mcp-Session-Id")
        self.session = sid if isinstance(sid, str) and _VISIBLE.fullmatch(sid) else None
        self.session_malformed = sid is not None and self.session is None

    def _timeout(self, seconds: float) -> None:
        try:
            if self._conn.sock is not None:
                self._conn.sock.settimeout(seconds)
        except OSError:
            pass

    def messages(self, limit: int = MAX_UPSTREAM_MESSAGE) -> Iterator[tuple]:
        """`(event_id, json_text)` per message; a message larger than `limit` bytes raises UpstreamUnavailable."""
        limit = max(0, min(int(limit), MAX_UPSTREAM_MESSAGE))
        try:
            if self.content_type == _JSON:
                body = self._resp.read(limit + 1)
                if len(body) > limit:
                    raise UpstreamUnavailable("upstream_too_large")
                try:
                    yield None, body.decode("utf-8")
                except UnicodeDecodeError:
                    raise UpstreamUnavailable("upstream_invalid") from None
            elif self.content_type == _SSE:
                self._timeout(self._idle)
                yield from sse_events(self._resp.readline, limit)
            else:
                raise UpstreamUnavailable("upstream_invalid")
        except (OSError, http.client.HTTPException):
            raise UpstreamUnavailable() from None

    def abort(self, close_handle: bool = True) -> None:
        """From any thread: end the connection so a read blocked in another thread returns at once; `close()` still
        follows. A shutdown wakes a blocked read on Linux; on Windows it does not, so with `close_handle` the socket
        handle is also closed there. Residual: the Python object's descriptor is invalidated before the close, but a
        reader that already loaded the handle and is about to wait on it could, in that instant, wait on a handle
        the OS has just reused. Only the hang-up path takes that (rare) window; the routine stream lifetime passes
        `close_handle=False` (a shutdown only: on Windows its blocked read then ends with the next upstream event or
        the idle timeout, the slot already freed)."""
        sock = self._conn.sock
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        if close_handle and os.name == "nt":
            try:
                _socket.socket.close(sock)  # the handle itself (socket.close waits for makefile references)
            except OSError:
                pass

    def close(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
        try:
            self._resp.close()
        finally:
            self._conn.close()


class Upstream:
    """The Streamable HTTP client of one gateway row (`endpoint`, `credential_mode`, `credential_ref`,
    `credential_header`). One new connection per request: the endpoint and the resolved addresses are checked every
    time (M6). A `static` row sends the server's credential; an `exchange` row sends only `bearer` (the caller's
    exchanged token, supplied by the gateway per request) and never the static credential: without a bearer, or with
    an unknown mode, every request raises CredentialUnavailable."""

    def __init__(self, row: dict, *, bearer: Optional[str] = None, connect_timeout: float = CONNECT_TIMEOUT_S,
                 first_byte_timeout: float = FIRST_BYTE_TIMEOUT_S, idle_timeout: float = SSE_IDLE_TIMEOUT_S):
        self.endpoint = row.get("endpoint")
        self._mode = row.get("credential_mode") or "static"
        self._ref, self._header = row.get("credential_ref"), row.get("credential_header")
        self._bearer = bearer
        self._connect_timeout, self._first_byte, self._idle = connect_timeout, first_byte_timeout, idle_timeout

    def _credential(self) -> Optional[tuple]:
        if self._mode == "exchange":
            b = self._bearer
            if not isinstance(b, str) or not b or re.search(r"[\x00-\x20\x7f]", b):
                raise CredentialUnavailable()
            return ("Authorization", "Bearer " + b)
        if self._mode != "static":
            raise CredentialUnavailable()
        if self._ref is None:
            return None
        secret = mcp_store.resolve_secret(self._ref)
        if not secret or re.search(r"[\x00-\x1f\x7f]", secret):
            raise CredentialUnavailable()
        if self._header is None:
            return ("Authorization", "Bearer " + secret)
        return (self._header, secret)

    def request(self, verb: str, body: Optional[bytes] = None, *, session: Optional[str] = None,
                protocol: Optional[str] = None, last_event_id: Optional[str] = None,
                deadline: Optional[float] = None, sse_after_headers: bool = False) -> UpstreamResponse:
        """Send one request; raises CredentialUnavailable or UpstreamUnavailable. A 3xx is never followed (it raises).
        `deadline` (time.monotonic()) bounds the whole exchange, reading included (a watchdog shuts the socket); with
        `sse_after_headers` an SSE answer is released from it once its headers arrive (the idle timeout then bounds
        each read)."""
        credential = self._credential()
        try:
            endpoint = mcp_store.check_endpoint(self.endpoint)
        except mcp_store.McpStoreError:
            raise UpstreamUnavailable("upstream_refused") from None
        parts = urlsplit(endpoint)
        host = parts.hostname or ""
        tls = parts.scheme == "https"
        port = parts.port or (443 if tls else 80)
        connect_timeout, first_byte = self._connect_timeout, self._first_byte
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise UpstreamUnavailable("upstream_timeout")
            connect_timeout, first_byte = min(connect_timeout, left), min(first_byte, left)
        # The lookup and the connect share the connect bound (and the deadline): slow DNS cannot extend either.
        started = time.monotonic()
        addrs = _resolve(host, port, connect_timeout)
        connect_timeout -= time.monotonic() - started
        if connect_timeout <= 0:
            raise UpstreamUnavailable("upstream_timeout")
        conn = (_TlsConn if tls else _Conn)(host, port, addrs, connect_timeout)
        headers = {"Accept": _SSE if verb == "GET" else f"{_JSON}, {_SSE}"}
        if body is not None:
            headers["Content-Type"] = _JSON
        if protocol is not None:
            headers["MCP-Protocol-Version"] = protocol
        if session is not None:
            headers["Mcp-Session-Id"] = session
        if last_event_id is not None:
            headers["Last-Event-ID"] = last_event_id
        if credential is not None:
            headers[credential[0]] = credential[1]
        watchdog = None
        try:
            if deadline is not None:
                watchdog = threading.Timer(max(0.0, deadline - time.monotonic()), _shutdown, (conn,))
                watchdog.daemon = True
                watchdog.start()
            conn.request(verb, parts.path or "/", body=body, headers=headers)
            if conn.sock is not None:
                conn.sock.settimeout(first_byte)
            resp = conn.getresponse()
        except UpstreamUnavailable:
            if watchdog is not None:
                watchdog.cancel()
            conn.close()
            raise
        except (OSError, http.client.HTTPException, ValueError):
            if watchdog is not None:
                watchdog.cancel()
            conn.close()
            raise UpstreamUnavailable() from None
        out = UpstreamResponse(conn, resp, self._idle, watchdog)
        if deadline is not None:
            if sse_after_headers and out.content_type == _SSE:
                if watchdog is not None:
                    watchdog.cancel()
                out._watchdog = None
            else:
                out._idle = max(0.001, min(self._idle, deadline - time.monotonic()))
        if 300 <= out.status < 400:  # redirects are never followed
            out.close()
            raise UpstreamUnavailable("upstream_redirect")
        return out


def _shutdown(conn: http.client.HTTPConnection) -> None:
    try:
        if conn.sock is not None:
            conn.sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


# --- probe ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Probe:
    """One probe of an upstream: the digest, the parsed snapshot for McpGate.list, the tool and prompt names, when
    (`clock()`), against which endpoint and credential (`key`), and the staleness generation it was taken in."""
    digest: str
    parsed: Any
    tools: tuple
    prompts: tuple
    at: float
    key: tuple
    gen: int


def _row_key(row: dict) -> tuple:
    """What a probe was taken against: the endpoint, the static credential and every exchange setting (a settings
    change never reuses a probe or a negative-cache entry)."""
    return (row.get("endpoint"), row.get("credential_ref"), row.get("credential_header"),
            row.get("credential_mode") or "static", row.get("exchange_style"), row.get("token_endpoint"),
            row.get("exchange_audience"), row.get("exchange_client_id"), row.get("exchange_secret_ref"),
            bool(row.get("allow_opaque_token")))


def _probe_key(row: dict, principal: Optional[str] = None) -> tuple:
    """The probe cache key: (org, server) (C3 R3 SO24), so a probe taken for one org's server never answers
    another org's request. `org_id` comes from the policy snapshot's row ("" when the row has none). An `exchange`
    server has two probe families: the gateway's own (no principal: the 2-tuple, the one that is observed, approved
    and quarantined) and, per caller, a view check taken with that caller's exchanged token (a 3-tuple, one per
    principal, never observed). A mode flip does not reuse either (`_row_key` is compared on every hit)."""
    key = (str(row.get("org_id") or ""), row["server_id"])
    if (row.get("credential_mode") or "static") != "static" and principal:
        key += (str(principal),)
    return key


class Prober:
    """Per server, per replica (M9): probes the upstream on its own session (initialize, notifications/initialized,
    every tools/list page, every prompts/list page when advertised, DELETE), keeps the result up to the row's
    `probe_ttl_s`, re-probes synchronously when stale or after `mark_stale` (a list_changed notification). Single
    flight per server under a lock; a probe that failed while a caller waited fails that caller too. A digest this
    replica has not recorded since the last invalidation goes to `store.observe` with the endpoint it probed.
    Probes, failures and single-flight locks are keyed (org, server) (`_probe_key`); staleness marks by server."""

    def __init__(self, store: Any, replica: str, *, clock: Callable[[], float] = time.time,
                 timeout: float = PROBE_TIMEOUT_S, upstream: Callable[[dict], Upstream] = Upstream,
                 retry_s: float = PROBE_RETRY_S):
        self._retry_s = retry_s
        self._store, self._replica, self._clock, self._timeout, self._upstream = store, replica, clock, timeout, \
            upstream
        self._lock = threading.Lock()
        self._locks: dict = {}
        self._cache: dict = {}
        self._gens: dict = {}
        self._failed: dict = {}
        self._observed: dict = {}
        self._inv = 0
        self._probe_inv: dict = {}
        self._pp: dict = {}  # per-principal probe keys, least recently used first
        self._outcomes: dict = {}  # server id -> last code of the gateway's own probe of an exchange server
        self.probes = 0
        self.failures = 0

    @staticmethod
    def _gen_key(sid: str, pk: tuple) -> Any:
        """Staleness is per server for a server's own probe, per (server, principal) for a caller's (exchange)."""
        return pk if len(pk) == 3 else sid

    def _touch(self, pk: tuple) -> None:
        """Under self._lock: mark a per-principal key used; past MAX_PRINCIPAL_PROBES evict the least recent."""
        if len(pk) != 3:
            return
        self._pp.pop(pk, None)
        self._pp[pk] = None
        while len(self._pp) > MAX_PRINCIPAL_PROBES:
            old = next(iter(self._pp))
            del self._pp[old]
            for m in (self._cache, self._locks, self._failed, self._probe_inv, self._gens):
                m.pop(old, None)

    def mark_stale(self, server_id: str, pk: Optional[tuple] = None) -> None:
        """A list_changed notification. With a per-principal `pk` (an exchange server), only that caller's probe."""
        with self._lock:
            k = self._gen_key(server_id, pk) if pk is not None else server_id
            self._gens[k] = self._gens.get(k, 0) + 1
            if pk is not None:
                self._touch(pk)

    def invalidate(self) -> None:
        """A `cc_auth` notification (an approval, a quarantine, an edit): observe the next probe again; every
        per-principal probe entry is dropped."""
        with self._lock:
            self._observed.clear()
            self._outcomes.clear()
            self._inv += 1
            for pk in self._pp:
                for m in (self._cache, self._locks, self._failed, self._probe_inv, self._gens):
                    m.pop(pk, None)
            self._pp.clear()

    def _fresh(self, row: dict, now: float, pk: tuple) -> Optional[Probe]:
        sid = row["server_id"]
        with self._lock:
            p, gen = self._cache.get(pk), self._gens.get(self._gen_key(sid, pk), 0)
            # A probe whose digest is not the approved one and that predates the last invalidation may be the
            # pre-approval snapshot (re-approval on another replica): re-probe once instead of waiting out the TTL.
            if p is not None and p.digest != row.get("approved_digest") and self._probe_inv.get(pk, 0) < self._inv:
                return None
        ttl = row.get("probe_ttl_s") if isinstance(row.get("probe_ttl_s"), int) else 60
        if p is not None and p.gen == gen and p.key == _row_key(row) and 0 <= now - p.at < ttl:
            return p
        return None

    def outcomes(self) -> dict:
        """server id -> the last outcome of the gateway's own probe of an `exchange` server: `ok` or a fixed code."""
        with self._lock:
            return dict(self._outcomes)

    def _note_failure(self, sid: str, own: bool, e: Exception) -> None:
        """Keep the last outcome code of the gateway's own probe (a fixed code, never provider text)."""
        if own:
            code = e.code if isinstance(e, UpstreamUnavailable) else "upstream_credential_unavailable"
            with self._lock:
                self._outcomes[sid] = code or "upstream_unavailable"

    def _own_bearer(self, row: dict, own_token: Optional[Callable[[dict], Optional[str]]]) -> str:
        """The gateway's own probe token of an `exchange` row, or UpstreamUnavailable with the refusal code."""
        if own_token is None:
            raise CredentialUnavailable()
        try:
            token = own_token(row)
        except ExchangeRefused as e:
            raise UpstreamUnavailable(e.code) from None
        except Exception as e:  # noqa: BLE001 - fail closed; the type name only
            logger.warning("mcp probe identity failed: %s", type(e).__name__)
            raise UpstreamUnavailable(obo_exchange.UNAVAILABLE) from None
        if not isinstance(token, str) or not token:
            raise UpstreamUnavailable("probe_skipped")
        return token

    def get(self, row: dict, *, bearer: Optional[str] = None, principal: Optional[str] = None,
            own_token: Optional[Callable[[dict], Optional[str]]] = None) -> Probe:
        """The current probe of `row`'s upstream; raises UpstreamUnavailable or CredentialUnavailable. An `exchange`
        row is probed either with `bearer` (a caller's exchanged token, cached per `principal`, a view check only) or,
        with no principal, with the gateway's own token from `own_token(row)` (the probe that is observed)."""
        sid, pk = row["server_id"], _probe_key(row, principal)
        exchange = (row.get("credential_mode") or "static") != "static"
        if exchange and bearer is not None and not principal:
            raise CredentialUnavailable()  # a caller's token never takes the observing (own) path
        own = exchange and not principal and bearer is None
        if not exchange and self._outcomes:
            with self._lock:  # a server flipped to the shared credential keeps no exchange outcome
                self._outcomes.pop(sid, None)
        started = time.monotonic()
        now = self._clock()
        p = self._fresh(row, now, pk)
        if p is not None:
            return p
        with self._lock:
            failed = self._failed.get(pk)
            lock = self._locks.setdefault(pk, threading.Lock())
            self._touch(pk)
        # Negative cache: an upstream that just failed is not probed again for retry_s (same endpoint/credential).
        if (failed is not None and isinstance(failed[2], UpstreamUnavailable) and failed[1] == _row_key(row)
                and 0 <= now - failed[3] < self._retry_s):
            self._note_failure(sid, own, failed[2])
            raise failed[2]
        with lock:
            p = self._fresh(row, self._clock(), pk)
            if p is not None:
                return p
            with self._lock:
                failed = self._failed.get(pk)
            if failed is not None and failed[0] >= started and failed[1] == _row_key(row):
                self._note_failure(sid, own, failed[2])
                raise failed[2]
            with self._lock:
                gen, inv = self._gens.get(self._gen_key(sid, pk), 0), self._inv
            try:
                if own:
                    bearer = self._own_bearer(row, own_token)
                p = self._probe(row, gen, bearer, observe=not principal)
            except (UpstreamUnavailable, CredentialUnavailable) as e:
                self.failures += 1
                with self._lock:
                    self._failed[pk] = (time.monotonic(), _row_key(row), e, self._clock())
                    self._cache.pop(pk, None)
                    self._touch(pk)
                self._note_failure(sid, own, e)
                raise
            with self._lock:
                if own:
                    self._outcomes[sid] = "ok"

                self._cache[pk] = p
                self._probe_inv[pk] = inv
                self._failed.pop(pk, None)
                self._touch(pk)
            return p

    def ages(self) -> dict:
        now = self._clock()
        with self._lock:
            return {pk[1]: round(max(0.0, now - p.at), 3) for pk, p in self._cache.items() if len(pk) == 2}

    def _probe(self, row: dict, gen: int, bearer: Optional[str] = None, *, observe: bool = True) -> Probe:
        self.probes += 1
        up = self._upstream(row) if bearer is None else self._upstream(row, bearer=bearer)
        deadline = time.monotonic() + self._timeout
        init = {"jsonrpc": "2.0", "id": 0, "method": "initialize",
                "params": {"protocolVersion": PROBE_PROTOCOL, "capabilities": {},
                           "clientInfo": {"name": "context-compiler-mcp-gateway", "version": "1"}}}
        budget = _Budget()
        r = up.request("POST", json.dumps(init).encode(), deadline=deadline)
        try:
            if r.status != 200 or r.session_malformed:
                raise UpstreamUnavailable()
            result = _result_of(r, 0, budget)
            session = r.session
        finally:
            r.close()
        version = result.get("protocolVersion")
        if version not in PROTOCOL_VERSIONS:
            raise UpstreamUnavailable("unsupported_protocol")
        instructions = result.get("instructions")
        if instructions is not None and not isinstance(instructions, str):
            raise UpstreamUnavailable("upstream_invalid")
        caps = result.get("capabilities") if isinstance(result.get("capabilities"), dict) else {}
        try:
            note = up.request("POST", b'{"jsonrpc":"2.0","method":"notifications/initialized"}', session=session,
                              protocol=version, deadline=deadline)
            note.close()
            if note.status not in (200, 202, 204):
                raise UpstreamUnavailable()
            tools = _pages(up, "tools/list", "tools", session, version, deadline, budget)
            prompts = (_pages(up, "prompts/list", "prompts", session, version, deadline, budget)
                       if isinstance(caps.get("prompts"), dict) else [])
        finally:
            if session is not None:
                try:
                    up.request("DELETE", session=session, protocol=version,
                               deadline=max(deadline, time.monotonic() + 1.0)).close()
                except (UpstreamUnavailable, CredentialUnavailable):
                    pass
        snap = catalog.mcp_snapshot(instructions, tools, prompts)
        if snap.get("ok") is not True:
            raise UpstreamUnavailable("upstream_invalid")
        parsed = catalog.mcp_probe(snap["snapshot"])
        if parsed.error is not None or parsed.digest != snap["digest"]:
            raise UpstreamUnavailable("upstream_invalid")
        probe = Probe(snap["digest"], parsed, tuple(snap["tools"]), tuple(snap["prompts"]), self._clock(),
                      _row_key(row), gen)
        if observe:
            # Only the server's own probe is observed (and may quarantine): the shared credential's, or an exchange
            # server's with the gateway's own token. A caller's view (an exchange server probed with that caller's
            # token) never changes the server's state: a mismatch refuses that caller only.
            self._observe(row, probe, snap["snapshot"])
        return probe

    def _observe(self, row: dict, probe: Probe, snapshot: dict) -> None:
        sid = row["server_id"]
        mark = (probe.key, probe.digest)
        with self._lock:
            if self._observed.get(sid) == mark:
                return
        try:
            out = self._store.observe(sid, probe.digest, snapshot, self._replica, endpoint=row["endpoint"])
        except mcp_store.EndpointChanged:
            raise UpstreamUnavailable() from None
        except Exception as e:  # noqa: BLE001 - not recorded: the next probe tries again; the gate still compares
            logger.warning("mcp observe failed: %s", type(e).__name__)
            return
        if out is None:  # the server is gone
            raise UpstreamUnavailable()
        with self._lock:
            self._observed[sid] = mark


class _Budget:
    """The bytes a probe may still read (PROBE_MAX_BYTES in all)."""

    def __init__(self, left: int = PROBE_MAX_BYTES):
        self.left = left

    def take(self, text: str) -> None:
        self.left -= len(text.encode("utf-8"))
        if self.left < 0:
            raise UpstreamUnavailable("upstream_too_large")


def _result_of(r: UpstreamResponse, want_id: Any, budget: _Budget) -> dict:
    """The `result` object of the response to request `want_id` in an upstream answer (other messages skipped, every
    message charged to `budget`)."""
    for _, text in r.messages(budget.left):
        budget.take(text)
        try:
            msg = _strict_json(text)
        except ValueError:
            raise UpstreamUnavailable("upstream_invalid") from None
        if isinstance(msg, dict) and msg.get("id") == want_id and "method" not in msg:
            if isinstance(msg.get("result"), dict):
                return msg["result"]
            raise UpstreamUnavailable()
    raise UpstreamUnavailable()


def _pages(up: Upstream, method: str, field_name: str, session: Optional[str], version: str,
           deadline: float, budget: _Budget) -> list:
    out: list = []
    cursor: Optional[str] = None
    for page in range(MAX_PROBE_PAGES):
        params = {} if cursor is None else {"cursor": cursor}
        req = {"jsonrpc": "2.0", "id": page + 1, "method": method, "params": params}
        r = up.request("POST", json.dumps(req).encode(), session=session, protocol=version, deadline=deadline)
        try:
            if r.status != 200:
                raise UpstreamUnavailable()
            result = _result_of(r, page + 1, budget)
        finally:
            r.close()
        items = result.get(field_name)
        if not isinstance(items, list):
            raise UpstreamUnavailable("upstream_invalid")
        out.extend(items)
        if len(out) > 4096:
            raise UpstreamUnavailable("upstream_invalid")
        cursor = result.get("nextCursor")
        if cursor is None:
            return out
        if not isinstance(cursor, str):
            raise UpstreamUnavailable("upstream_invalid")
    raise UpstreamUnavailable("upstream_invalid")


# --- sessions ------------------------------------------------------------------------------------------------------

class Sessions:
    """M16 over the store: a found session is cached SESSION_CACHE_S seconds (per replica), dropped on `invalidate`
    (a `cc_auth` notification) and on close. A miss reads the store (find + touch). Store failures raise
    SessionStoreUnavailable. A cached entry remembers the workspace it was found for and answers only a request of
    that workspace (C3 R3 SO24); any other request reads the store, which refuses a session bound elsewhere."""

    MAX_ENTRIES = 10000

    def __init__(self, store: Any, clock: Callable[[], float] = time.time, ttl: float = SESSION_CACHE_S):
        self._store, self._clock, self.ttl = store, clock, ttl
        self._lock = threading.Lock()
        self._cache: dict = {}
        self._gen = 0

    @staticmethod
    def _key(session_id: str, binding: tuple) -> tuple:
        return (hashlib.sha256(session_id.encode("utf-8", "replace")).hexdigest(),) + binding

    def invalidate(self) -> None:
        with self._lock:
            self._cache.clear()
            self._gen += 1

    def size(self) -> int:
        with self._lock:
            return len(self._cache)

    def open(self, binding: tuple, upstream_session: Optional[str]) -> str:
        try:
            return self._store.open_session(*binding, upstream_session)
        except Exception as e:  # noqa: BLE001 - fail closed
            logger.warning("mcp session open failed: %s", type(e).__name__)
            raise SessionStoreUnavailable() from None

    def find(self, session_id: str, binding: tuple) -> tuple:
        """`(True, upstream_session)` for a live session bound to `binding` (server_id, workspace, principal,
        credential), else `(False, None)`."""
        key = self._key(session_id, binding)
        now = self._clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and 0 <= now - hit[1] < self.ttl and hit[2] == binding[1]:
                return True, hit[0]
            gen = self._gen
        try:
            found = self._store.find_session(session_id, *binding)
        except Exception as e:  # noqa: BLE001 - fail closed
            logger.warning("mcp session lookup failed: %s", type(e).__name__)
            raise SessionStoreUnavailable() from None
        if found is None:
            with self._lock:
                self._cache.pop(key, None)
            return False, None
        with self._lock:
            if gen == self._gen:
                if len(self._cache) >= self.MAX_ENTRIES:
                    self._cache = {k: v for k, v in self._cache.items() if 0 <= now - v[1] < self.ttl}
                if len(self._cache) < self.MAX_ENTRIES:
                    self._cache[key] = (found.get("upstream_session"), now, binding[1])
        return True, found.get("upstream_session")

    def close(self, session_id: str, binding: tuple) -> Optional[dict]:
        with self._lock:
            self._cache.pop(self._key(session_id, binding), None)
        try:
            return self._store.close_session(session_id, *binding)
        except Exception as e:  # noqa: BLE001 - fail closed
            logger.warning("mcp session close failed: %s", type(e).__name__)
            raise SessionStoreUnavailable() from None


class PgStore:
    """The gateway's store over a psycopg pool: mcp_store calls, each in its own transaction."""

    def __init__(self, pool: Any, timeout: float = 2.0):
        self._pool, self._timeout = pool, timeout

    def _run(self, fn: Callable, *args: Any, **kw: Any) -> Any:
        with self._pool.connection(timeout=self._timeout) as conn:
            with conn.transaction():
                conn.execute(f"SET LOCAL statement_timeout = {int(self._timeout * 1000)}")
                return fn(conn, *args, **kw)

    def observe(self, server_id: str, digest: str, snapshot: dict, replica: str, *, endpoint: str) -> Any:
        return self._run(mcp_store.observe, server_id, digest, snapshot, replica, endpoint=endpoint)

    def open_session(self, server_id: str, workspace_id: str, principal_id: str, credential_id: str,
                     upstream_session: Optional[str]) -> str:
        return self._run(mcp_store.open_session, server_id, workspace_id, principal_id, credential_id,
                         upstream_session)

    def find_session(self, session_id: str, server_id: str, workspace_id: str, principal_id: str,
                     credential_id: str) -> Optional[dict]:
        def find_touch(conn: Any) -> Optional[dict]:
            found = mcp_store.find_session(conn, session_id, server_id, workspace_id, principal_id, credential_id)
            if found is not None:
                mcp_store.touch_session(conn, session_id, server_id, workspace_id, principal_id, credential_id)
            return found
        return self._run(find_touch)

    def close_session(self, session_id: str, server_id: str, workspace_id: str, principal_id: str,
                      credential_id: str) -> Optional[dict]:
        return self._run(mcp_store.close_session, session_id, server_id, workspace_id, principal_id, credential_id)


# --- the gateway ---------------------------------------------------------------------------------------------------

@dataclass
class Response:
    """What the proxy sends: `status`, `headers` [(name, value)], `body` (an iterable of byte chunks: one per SSE
    event for a stream). Always `close()` it (a stream holds an upstream connection and a gateway stream slot)."""
    status: int
    headers: list
    body: Iterable[bytes]
    _on_close: list = field(default_factory=list, repr=False)
    _on_abort: list = field(default_factory=list, repr=False)

    @property
    def streaming(self) -> bool:
        return not isinstance(self.body, (list, tuple))

    def abort(self, close_handle: bool = True) -> None:
        """Thread-safe, from any thread (the proxy's disconnect watcher, the stream lifetime): frees the stream slot
        and shuts the upstream socket down so a read blocked in the iterating thread returns; that thread then ends
        the body and calls `close()`. `close_handle=False`: a shutdown only (see UpstreamResponse.abort). Never
        raises; a no-op for a plain answer."""
        for cb in list(self._on_abort):
            try:
                cb(close_handle)
            except Exception as e:  # noqa: BLE001 - aborting never raises
                logger.warning("mcp gateway abort failed: %s", type(e).__name__)

    def close(self) -> None:
        """Idempotent: ends the body (a generator never started runs no `finally`, so the upstream response is also
        closed here) and frees the stream slot."""
        close = getattr(self.body, "close", None)
        if callable(close):
            close()
        callbacks, self._on_close = self._on_close, []
        for cb in callbacks:
            try:
                cb()
            except Exception as e:  # noqa: BLE001 - closing never raises
                logger.warning("mcp gateway close failed: %s", type(e).__name__)


def _once(fn: Callable[[], None]) -> Callable[[], None]:
    """`fn` callable any number of times from any thread, run once."""
    lock, done = threading.Lock(), [False]

    def run() -> None:
        with lock:
            if done[0]:
                return
            done[0] = True
        fn()
    return run


def _http_error(status: int, code: str) -> Response:
    return Response(status, [("Content-Type", _JSON)], [json.dumps({"error": code}).encode()])


def _rpc_error(rid: Any, code: str) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": REFUSED, "message": code}})


def _header(headers: Any, name: str) -> Optional[str]:
    """A request header by case-insensitive name (a mapping or (name, value) pairs); None when absent or repeated."""
    items = headers.items() if hasattr(headers, "items") else (headers or ())
    found = [v for k, v in items if isinstance(k, str) and k.lower() == name]
    return found[0] if len(found) == 1 and isinstance(found[0], str) else None


def _valid_id(v: Any) -> bool:
    return (isinstance(v, int) and not isinstance(v, bool)) or (isinstance(v, str) and len(v.encode()) <= 256)


def _peek(body: Any) -> tuple:
    """`(method, id)` of a client message read as strictly as the gate reads it (a repeated key, NaN / Infinity or
    anything that is not one JSON object gives `(None, None)`): only to know whether a session and a probe are
    needed; the gate decides the message."""
    try:
        msg = _strict_json(body)
    except (ValueError, RecursionError):
        return None, None
    if not isinstance(msg, dict):
        return None, None
    method = msg.get("method") if isinstance(msg.get("method"), str) else None
    return method, msg.get("id") if _valid_id(msg.get("id")) else None


@dataclass
class _Ctx:
    row: dict
    workspace: str
    principal_id: str
    chain: list
    credential_id: str
    policy_version: int
    trace: Any
    #: The caller's exchanged upstream token (`exchange` rows only; never logged, recorded or kept past the request).
    bearer: Optional[str] = field(default=None, repr=False)

    @property
    def credential_mode(self) -> str:
        return self.row.get("credential_mode") or "static"

    @property
    def binding(self) -> tuple:
        """(server, workspace, principal, credential). For an `exchange` row the credential element is a derived id in
        its own namespace (`x:` + 40 hex of SHA-256), so a session opened in one credential mode is never found in
        the other (an admin's mode flip does not reuse open sessions); the store's 48-character limit holds."""
        cred = self.credential_id
        if self.credential_mode != "static":
            cred = "x:" + hashlib.sha256(f"{self.credential_mode}\0{cred}".encode()).hexdigest()[:40]
        return (self.row["server_id"], self.workspace, self.principal_id, cred)


class Gateway:
    """The MCP gateway of one replica. `access` is the proxy's ToolAccess (policy snapshot with the gateway rows,
    principals, records, counts); `store` the gateway store (PgStore). `handle` serves one HTTP request to
    `/mcp/<workspace>/<server>` for an authenticated identity (the proxy has checked the token, the workspace and the
    Origin, M4). Call `invalidate` on every `cc_auth` notification."""

    def __init__(self, access: Any, store: Any, *, replica: str, clock: Callable[[], float] = time.time,
                 probe_timeout: float = PROBE_TIMEOUT_S, max_streams: int = MAX_STREAMS,
                 forward_timeout: float = FORWARD_TIMEOUT_S, probe_retry_s: float = PROBE_RETRY_S,
                 upstream: Callable[..., Upstream] = Upstream, exchanger: Optional[obo_exchange.Exchanger] = None,
                 subject_verifier: Optional[Callable[[dict, str, str], None]] = None):
        """`exchanger` swaps a caller's subject token for an upstream token on `exchange` rows (a new in-memory
        Exchanger by default); `subject_verifier(row, principal_id, subject_token)` checks the subject token belongs
        to the principal (raises ExchangeRefused). Without a verifier every `exchange` row refuses
        `exchange_subject_invalid` (nothing to check the subject against: fail closed)."""
        self._access, self._upstream, self._forward_timeout = access, upstream, forward_timeout
        self.exchanger = exchanger if exchanger is not None else obo_exchange.Exchanger()
        self._verify_subject = subject_verifier
        self.prober = Prober(store, replica, clock=clock, timeout=probe_timeout, upstream=upstream,
                             retry_s=probe_retry_s)
        self.sessions = Sessions(store, clock)
        self._slots = threading.BoundedSemaphore(max_streams) if max_streams > 0 else None
        self._lock = threading.Lock()
        self.dropped_server_requests = 0
        self.refusals: dict = {}
        self.busy = 0

    def invalidate(self) -> None:
        """A `cc_auth` notification (an approval, an edit, a disable, a revocation): drops the session cache, the
        observation marks and every cached exchanged token."""
        self.sessions.invalidate()
        self.prober.invalidate()
        self.exchanger.purge_all()

    def status(self) -> dict:
        with self._lock:
            refusals = dict(self.refusals)
            dropped, busy = self.dropped_server_requests, self.busy
        return {"probe_age_s": self.prober.ages(), "probes": self.prober.probes,
                "probe_failures": self.prober.failures, "probe_outcomes": self.prober.outcomes(),
                "sessions_cached": self.sessions.size(), "dropped_server_requests": dropped, "refusals": refusals, "busy": busy}

    # --- entry ---------------------------------------------------------------------------------------------------
    def handle(self, verb: str, server: str, ident: Any, headers: Any, body: bytes = b"", *,
               trace: Any = None, subject_token: Any = None) -> Response:
        """Serve one request; never raises. Fixed-code refusals: 400 (`session_required`, `parse_error`,
        `unsupported_protocol_version`, `invalid_last_event_id`), 403 `unregistered` / `principal_required`, 404
        (`unknown_server`, `session_not_found`), 405, 413 `body_too_large`, 502 `upstream_unavailable`, 503
        (`gateway_busy`, `tool_policy_unavailable`, `ambiguous_server`, `upstream_credential_unavailable`,
        `session_store_unavailable`). JSON-RPC refusals answer HTTP 200. An `exchange` server also refuses 400
        `exchange_subject_missing`, 403 `exchange_subject_invalid` / `exchange_denied`, 502 `exchange_unavailable`.

        `subject_token` is the caller's `X-CC-Subject-Token` value(s) as the proxy read them before stripping the
        X-CC-* headers (a string, or a list of every value: more than one is refused); None reads `headers`. It is
        used only for the exchange and never forwarded, logged or recorded."""
        if self._slots is not None and not self._slots.acquire(blocking=False):
            with self._lock:
                self.busy += 1
            return _http_error(503, "gateway_busy")
        release: Optional[Callable[[], None]] = _once(self._slots.release) if self._slots is not None else None
        try:
            resp = self._handle(str(verb).upper(), server, ident, headers, body, trace, subject_token)
        except ExchangeRefused as e:  # a backstop: _handle answers its own refusals
            resp = _http_error(e.status, e.code)
        except PolicyUnavailable:
            resp = _http_error(503, "tool_policy_unavailable")
        except CredentialUnavailable:
            resp = _http_error(503, "upstream_credential_unavailable")
        except SessionStoreUnavailable:
            resp = _http_error(503, "session_store_unavailable")
        except Exception as e:  # noqa: BLE001 - fail closed; the type name only
            logger.warning("mcp gateway request failed: %s", type(e).__name__)
            resp = _http_error(502, "upstream_unavailable")
        if release is not None:
            if resp.streaming:  # held until the proxy closes (or aborts: a client gone) the stream
                resp._on_close.append(release)
                resp._on_abort.append(lambda _close_handle, release=release: release())
            else:
                release()
        return resp

    def _resolve_row(self, rows: Any, server: Any) -> Any:
        matches = [r for r in rows or () if isinstance(r, dict) and r.get("name") == server]
        if not matches:
            return _http_error(404, "unknown_server")
        if len(matches) > 1:
            return _http_error(503, "ambiguous_server")
        return matches[0]

    def _handle(self, verb: str, server: Any, ident: Any, headers: Any, body: Any, trace: Any,
                subject_token: Any = None) -> Response:
        if verb not in ("POST", "GET", "DELETE"):
            return _http_error(405, "method_not_allowed")
        policy = self._access.policy.get()
        row = self._resolve_row(policy.mcp, server)
        if isinstance(row, Response):
            return row
        try:
            workspace, principal_id, chain, role, _ = _ident_parts(ident)
        except ValueError:
            raise PolicyUnavailable() from None
        if principal_id is None:
            return _http_error(403, "principal_required")
        from context_compiler import client_profiles
        restriction = client_profiles.capability("mcp", row["name"], f"/mcp/{workspace}/{server}", headers)
        if not restriction["allowed"]:
            return _http_error(403, "client_capability_denied")
        cred = ident.get("credential_id") if isinstance(ident, dict) else getattr(ident, "credential_id", None)
        ctx = _Ctx(row, workspace, principal_id, chain, cred if isinstance(cred, str) and cred else "-",
                   policy.version, trace)
        principals = self._access.principals(chain, role)
        # Defence in depth: every tool through the gateway is governed by the server's registration (M5).
        sf = catalog.server_filter(policy.snapshot, principals, workspace, [row["name"]])
        if row["name"] in (sf.get("unregistered") or ()):
            method = _peek(body)[0] if verb == "POST" and isinstance(body, (bytes, bytearray))                 and len(body) <= MAX_CLIENT_BODY else None
            listing = isinstance(method, str) and method.endswith("/list")
            self._record(ctx, [{"key": f"mcp__{row['name']}__", "reason": "unregistered",
                                "phase": "mcp_list" if listing else "mcp_call",
                                "outcome": "withheld" if listing else "refused"}])
            return _http_error(403, "unregistered")
        if ctx.credential_mode != "static":
            refused = self._exchange(ctx, headers, subject_token)
            if refused is not None:
                return refused
        protocol = _header(headers, "mcp-protocol-version")
        if protocol is not None and protocol not in PROTOCOL_VERSIONS:
            return _http_error(400, "unsupported_protocol_version")
        client_sid = _header(headers, "mcp-session-id")
        if verb == "POST":
            return self._post(ctx, policy, principals, protocol, client_sid, body)
        if client_sid is None:
            return _http_error(400, "session_required")
        found, upstream_sid = self.sessions.find(client_sid, ctx.binding)
        if not found:
            return _http_error(404, "session_not_found")
        if verb == "DELETE":
            return self._delete(ctx, client_sid, protocol)
        return self._get(ctx, policy, principals, protocol, client_sid, upstream_sid, headers)

    # --- act as the caller ----------------------------------------------------------------------------------------
    def _exchange(self, ctx: _Ctx, headers: Any, subject_token: Any) -> Optional[Response]:
        """Check the caller's subject token, exchange it and put the upstream token on `ctx` (None), or the fixed
        refusal (recorded with its code, audited). Never falls back to the static credential."""
        if subject_token is None:
            items = headers.items() if hasattr(headers, "items") else (headers or ())
            subject_token = [v for k, v in items if isinstance(k, str) and k.lower() == "x-cc-subject-token"]
        repeated = isinstance(subject_token, (list, tuple)) and len(subject_token) > 1
        if isinstance(subject_token, (list, tuple)):
            subject_token = subject_token[0] if len(subject_token) == 1 else None
        token: Optional[str] = None
        try:
            if ctx.credential_mode != "exchange":
                raise ExchangeRefused(obo_exchange.UNAVAILABLE)
            if repeated:  # more than one X-CC-Subject-Token is ambiguous: never pick one
                raise ExchangeRefused(obo_exchange.SUBJECT_INVALID)
            if not isinstance(subject_token, str) or not subject_token:
                raise ExchangeRefused(obo_exchange.SUBJECT_MISSING)
            if self._verify_subject is None:
                raise ExchangeRefused(obo_exchange.SUBJECT_INVALID)
            self._verify_subject(ctx.row, ctx.principal_id, subject_token)
            token = self.exchanger.token_for(ctx.row, ctx.principal_id, subject_token)
        except ExchangeRefused as e:
            code, status = e.code, e.status
        except Exception as e:  # noqa: BLE001 - fail closed; the type name only
            logger.warning("mcp credential exchange failed: %s", type(e).__name__)
            code, status = obo_exchange.UNAVAILABLE, 502
        else:
            ctx.bearer = token
            self._audit(ctx, "ok", token)
            return None
        self._audit(ctx, code, None)
        self._record(ctx, [{"key": f"mcp__{ctx.row['name']}__", "reason": code, "phase": "mcp_call",
                            "outcome": "refused"}])
        return _http_error(status, code)

    def _audit(self, ctx: _Ctx, outcome: str, token: Optional[str]) -> None:
        """The exchange's audit step on the request trace: mode, outcome code (or `ok`), audience, the principal and
        a 12-hex fingerprint of the exchanged token. Never a token or a subject token."""
        step = getattr(ctx.trace, "step", None)
        if not callable(step):
            return
        audit = {"credential_mode": ctx.credential_mode, "outcome": outcome,
                 "audience": ctx.row.get("exchange_audience"), "principal_id": ctx.principal_id,
                 "server_id": ctx.row.get("server_id"),
                 "token_fp": obo_exchange.fingerprint(token) if token else None}
        try:
            step("tool_filter", "passed" if outcome == "ok" else "blocked",
                 f"mcp credential exchange {ctx.row.get('name')}: {outcome}", detail={"mcp_credential": audit})
        except Exception as e:  # noqa: BLE001 - auditing never fails a request
            logger.warning("mcp exchange audit failed: %s", type(e).__name__)

    def _stale(self, ctx: _Ctx) -> None:
        """A list_changed: the server's probe; an exchange server's own probe and this caller's view."""
        if ctx.credential_mode == "static":
            self.prober.mark_stale(ctx.row["server_id"])
        else:
            self.prober.mark_stale(ctx.row["server_id"])  # the gateway's own view is observed again too
            self.prober.mark_stale(ctx.row["server_id"], _probe_key(ctx.row, ctx.principal_id))

    def _up(self, ctx: _Ctx) -> Upstream:
        """The upstream client for this request: an `exchange` row carries the caller's exchanged token."""
        if ctx.credential_mode == "static":
            return self._upstream(ctx.row)
        return self._upstream(ctx.row, bearer=ctx.bearer)

    # --- records -------------------------------------------------------------------------------------------------
    def _record(self, ctx: _Ctx, records: Any) -> None:
        rows = []
        for r in records or ():
            if not isinstance(r, dict):
                continue
            tool = r.get("key")
            phase = r.get("phase") if r.get("phase") in ("mcp_list", "mcp_call") else "mcp_call"
            outcome = r.get("outcome") if r.get("outcome") in ("withheld", "refused", "would_deny") else "refused"
            reason = str(r.get("reason") or "-")[:64]
            rows.append({"workspace_id": ctx.workspace, "principal_id": ctx.principal_id, "chain": list(ctx.chain),
                         "phase": phase, "tool": tool[:TOOL_MAX] if isinstance(tool, str) and tool else "-",
                         "asset_id": r.get("asset_id"), "outcome": outcome, "reason": reason,
                         "chain_failed": r.get("chain_failed"), "policy_version": ctx.policy_version})
            if outcome != "would_deny":
                with self._lock:
                    self.refusals[reason] = self.refusals.get(reason, 0) + 1
        if not rows:
            return
        try:
            self._access.record(ctx.trace, rows)
            # a would-deny (governance observe) is a decision row only, never a per-minute count
            self._access.count(ctx.workspace, [(r["tool"], r["outcome"]) for r in rows if r["outcome"] != "would_deny"])
            self._count_use(ctx, records=[{**r, "key": r["tool"]} for r in rows])
        except Exception as e:  # noqa: BLE001 - records never fail a request
            logger.warning("mcp gateway records failed: %s", type(e).__name__)

    def _count_allowed(self, ctx: _Ctx, keys: Any) -> None:
        try:
            self._access.count(ctx.workspace, [(k, "allowed") for k in keys or () if isinstance(k, str)])
            self._count_use(ctx, allowed=[k for k in keys or () if isinstance(k, str)])
        except Exception as e:  # noqa: BLE001
            logger.warning("mcp gateway count failed: %s", type(e).__name__)

    # --- state ---------------------------------------------------------------------------------------------------
    @staticmethod
    def _state(row: dict, probe: Optional[Probe]) -> dict:
        """The gate's state from the gateway row (status, approved digest and approved instructions, read together)
        and this replica's probe (the approved names are the probe's when its digest is the approved one; any other
        digest makes the gate quarantine). Anything unexpected is `pending` (refuses lists and calls)."""
        digest = row.get("approved_digest")
        status = row.get("status")
        if status == "approved" and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
            same = probe is not None and probe.digest == digest
            instructions = row.get("approved_instructions")
            return {"status": "approved",
                    "approved": {"digest": digest, "tools": list(probe.tools) if same else [],
                                 "prompts": list(probe.prompts) if same else [],
                                 "instructions": instructions if isinstance(instructions, str) else None},
                    "observed_digest": probe.digest if probe is not None else None}
        if status == "quarantined":
            return {"status": "quarantined", "approved": None, "observed_digest": None}
        return {"status": "pending", "approved": None, "observed_digest": None}

    def _use_list(self, ctx: _Ctx) -> Optional[dict]:
        """The origin's application use list (ToolAccess), None without application identity."""
        get = getattr(self._access, "use_list", None)
        return get(ctx.principal_id) if callable(get) else None

    def _count_use(self, ctx: _Ctx, allowed: Any = (), records: Any = ()) -> None:
        use = self._use_list(ctx) if hasattr(self._access, "count_use") else None
        if not isinstance(use, dict):
            return
        recs = [r for r in records or () if isinstance(r, dict)]
        handle = SimpleNamespace(workspace=ctx.workspace, application_id=use["application"])
        self._access.count_use(handle, allowed=list(allowed or ()),
                               withheld=[r for r in recs if r.get("outcome") in ("withheld", "refused")],
                               observed=[r for r in recs if r.get("outcome") == "would_deny"])

    def _gate(self, ctx: _Ctx, policy: Any, principals: list, probe: Optional[Probe]) -> catalog.McpGate:
        use = self._use_list(ctx)
        extra = {"use_list": use} if isinstance(use, dict) else {}
        return catalog.mcp_gate(policy.snapshot, principals, ctx.workspace, ctx.row["name"],
                                self._state(ctx.row, probe), credential=ctx.credential_id, **extra)

    # --- POST ----------------------------------------------------------------------------------------------------
    def _post(self, ctx: _Ctx, policy: Any, principals: list, protocol: Optional[str], client_sid: Optional[str],
              body: Any) -> Response:
        if not isinstance(body, (bytes, bytearray)):
            return _http_error(400, "parse_error")
        if len(body) > MAX_CLIENT_BODY:
            return _http_error(413, "body_too_large")
        try:
            text = bytes(body).decode("utf-8")
        except UnicodeDecodeError:
            return _http_error(400, "parse_error")
        # Which method this is, to know whether a session and a probe are needed (the gate decides the message).
        method, rid = _peek(text)
        is_init = method == "initialize"
        upstream_sid: Optional[str] = None
        if not is_init:
            if client_sid is None:
                return _http_error(400, "session_required")
            found, upstream_sid = self.sessions.find(client_sid, ctx.binding)
            if not found:
                return _http_error(404, "session_not_found")
        probe: Optional[Probe] = None
        probe_failed = False
        own_moved = False
        if method in _PROBED and rid is not None:
            try:
                if ctx.credential_mode == "static":
                    probe = self.prober.get(ctx.row)
                else:
                    # the gateway's own view first (observed, approved, quarantined); a failure there is a failed
                    # probe for everybody. Then this caller's view, which only decides for this caller.
                    own = self.prober.get(ctx.row, own_token=self.exchanger.probe_token_for)
                    probe = self.prober.get(ctx.row, bearer=ctx.bearer, principal=ctx.principal_id)
                    if ctx.row.get("status") == "approved" and own.digest != ctx.row.get("approved_digest"):
                        # the server itself moved: the gate answers quarantined for everybody, as for a shared
                        # credential (not a per-caller view mismatch)
                        own_moved, probe = True, own
            except UpstreamUnavailable:
                probe_failed = True
        if (probe is not None and not own_moved and ctx.credential_mode != "static"
                and ctx.row.get("status") == "approved" and probe.digest != ctx.row.get("approved_digest")):
            # This caller's view of the upstream is not the approved one: refused for this caller only (the server's
            # status is untouched; see Prober._probe).
            phase = "mcp_list" if method.endswith("/list") else "mcp_call"
            self._record(ctx, [{"key": f"mcp__{ctx.row['name']}__", "reason": "exchange_view_mismatch",
                                "phase": phase, "outcome": "withheld" if phase == "mcp_list" else "refused"}])
            return self._json(200, _rpc_error(rid, "exchange_view_mismatch"), client_sid)
        if probe_failed and ctx.row.get("status") == "approved":
            phase = "mcp_list" if method.endswith("/list") else "mcp_call"
            self._record(ctx, [{"key": f"mcp__{ctx.row['name']}__", "reason": "upstream_unavailable",
                                "phase": phase, "outcome": "withheld" if phase == "mcp_list" else "refused"}])
            return self._json(200, _rpc_error(rid, "upstream_unavailable"), client_sid)
        gate = self._gate(ctx, policy, principals, probe)
        out = gate.client(text)
        self._record(ctx, out.get("records"))
        if out.get("ok") is not True:
            return self._json(200, out["answer"], client_sid)
        action = out["action"]
        if action == "drop":
            return Response(202, [], [])
        if action == "answer":
            return self._json(200, out["answer"], client_sid)
        if action == "list":
            if probe is None:
                return self._json(200, _rpc_error(out.get("id"), "upstream_unavailable"), client_sid)
            la = gate.list(out.get("id"), out.get("method"), probe.parsed)
            self._record(ctx, la.get("records"))
            # A `quarantine` here is this replica's probe, which the prober has already sent to store.observe (or
            # retries with its next probe when the store could not take it); the answer above refuses.
            return self._json(200, la["answer"], client_sid)
        # forward
        allowed = [k for k in out.get("allowed") or () if isinstance(k, str)]
        if allowed:
            tf = catalog.tool_filter(policy.snapshot, principals, ctx.workspace, allowed)
            unreg = set(tf.get("unregistered") or ())
            bad = [k for k in allowed if k in unreg or k not in (tf.get("allowed") or ())]
            if bad:
                reason = "unregistered" if unreg & set(bad) else "policy_mismatch"
                self._record(ctx, [{"key": k, "reason": reason, "phase": "mcp_call", "outcome": "refused"}
                                   for k in bad])
                return self._json(200, _rpc_error(out.get("id"), reason), client_sid)
            self._count_allowed(ctx, allowed)
        return self._forward(ctx, gate, out, protocol, client_sid, upstream_sid, is_init and out.get("method") ==
                             "initialize")

    def _json(self, status: int, text: str, client_sid: Optional[str]) -> Response:
        headers = [("Content-Type", _JSON)]
        if client_sid is not None:
            headers.append(("Mcp-Session-Id", client_sid))
        return Response(status, headers, [text.encode("utf-8")])

    def _forward(self, ctx: _Ctx, gate: catalog.McpGate, out: dict, protocol: Optional[str],
                 client_sid: Optional[str], upstream_sid: Optional[str], is_init: bool) -> Response:
        rid = out.get("id")
        up = self._up(ctx)
        try:
            r = up.request("POST", out["message"].encode("utf-8"), session=upstream_sid, protocol=protocol,
                           deadline=time.monotonic() + self._forward_timeout, sse_after_headers=True)
        except UpstreamUnavailable:
            return self._json(502, _rpc_error(rid, "upstream_unavailable"), client_sid)
        try:
            if r.status == 404 and not is_init and client_sid is not None:
                r.close()
                self.sessions.close(client_sid, ctx.binding)
                return _http_error(404, "session_not_found")
            if r.status in (202, 204) and rid is None:  # a notification: accepted, no answer
                r.close()
                return Response(202, [], [])
            if r.status != 200 or r.session_malformed:
                r.close()
                return self._json(502, _rpc_error(rid, "upstream_unavailable"), client_sid)
            if is_init:
                client_sid = self.sessions.open(ctx.binding, r.session)
        except BaseException:
            r.close()
            raise
        if r.content_type == _SSE:
            headers = [("Content-Type", _SSE), ("Cache-Control", "no-cache")]
            if client_sid is not None:
                headers.append(("Mcp-Session-Id", client_sid))
            out_resp = Response(200, headers, self._relay(ctx, gate, r, rid, stop_at_response=True))
            out_resp._on_close.append(r.close)
            out_resp._on_abort.append(r.abort)
            return out_resp
        try:
            for _, text in r.messages():
                a = gate.server(text)
                if a.get("ok") is True and a.get("action") == "pass":
                    if a.get("reprobe"):
                        self._stale(ctx)
                    return self._json(200, a["message"], client_sid)
                self._dropped(a)
            return self._json(502, _rpc_error(rid, "upstream_unavailable"), client_sid)
        except UpstreamUnavailable:
            return self._json(502, _rpc_error(rid, "upstream_unavailable"), client_sid)
        finally:
            r.close()

    def _dropped(self, a: dict) -> None:
        if a.get("reason") == "server_request":
            with self._lock:
                self.dropped_server_requests += 1

    def _relay(self, ctx: _Ctx, gate: catalog.McpGate, r: UpstreamResponse, rid: Any,
               stop_at_response: bool) -> Iterator[bytes]:
        """Relay an upstream SSE stream event by event through the gate (one chunk per passed event)."""
        try:
            for event_id, text in r.messages():
                a = gate.server(text)
                if a.get("ok") is not True or a.get("action") != "pass":
                    self._dropped(a)
                    continue
                if a.get("reprobe"):
                    self._stale(ctx)
                yield _sse_frame(event_id, a["message"])
                if stop_at_response and _is_response_to(a["message"], rid):
                    return
        except UpstreamUnavailable:
            return
        finally:
            r.close()

    # --- GET / DELETE ----------------------------------------------------------------------------------------
    def _get(self, ctx: _Ctx, policy: Any, principals: list, protocol: Optional[str], client_sid: str,
             upstream_sid: Optional[str], headers: Any) -> Response:
        last = _header(headers, "last-event-id")
        if last is not None and not _VISIBLE.fullmatch(last):
            return _http_error(400, "invalid_last_event_id")
        up = self._up(ctx)
        try:
            r = up.request("GET", session=upstream_sid, protocol=protocol, last_event_id=last)
        except UpstreamUnavailable:
            return _http_error(502, "upstream_unavailable")
        if r.status == 405:
            r.close()
            return Response(405, [("Allow", "POST, DELETE")], [])
        if r.status == 404:
            r.close()
            self.sessions.close(client_sid, ctx.binding)
            return _http_error(404, "session_not_found")
        if r.status != 200 or r.content_type != _SSE:
            r.close()
            return _http_error(502, "upstream_unavailable")
        gate = self._gate(ctx, policy, principals, None)
        resp = Response(200, [("Content-Type", _SSE), ("Cache-Control", "no-cache"), ("Mcp-Session-Id", client_sid)],
                        self._relay(ctx, gate, r, None, stop_at_response=False))
        resp._on_close.append(r.close)
        resp._on_abort.append(r.abort)
        return resp

    def _delete(self, ctx: _Ctx, client_sid: str, protocol: Optional[str]) -> Response:
        closed = self.sessions.close(client_sid, ctx.binding)
        if closed is None:
            return _http_error(404, "session_not_found")
        upstream_sid = closed.get("upstream_session")
        if upstream_sid is not None:
            try:
                self._up(ctx).request("DELETE", session=upstream_sid, protocol=protocol,
                                                deadline=time.monotonic() + CONNECT_TIMEOUT_S).close()
            except (UpstreamUnavailable, CredentialUnavailable):
                pass  # the gateway session is over either way; the upstream's expires on its own
        return Response(204, [], [])


def _is_response_to(message: str, rid: Any) -> bool:
    try:
        m = json.loads(message)
    except ValueError:
        return False
    return isinstance(m, dict) and "method" not in m and m.get("id") == rid and ("result" in m or "error" in m)
