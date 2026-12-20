"""The A2A gateway (C3 R4). Part 1 (AG12 AG14 AG28 AG31): the upstream client, the A2A SSE reader and the card prober.
Part 2 (AG17-AG23 AG25-AG27 AG29-AG31): `Gateway`, the core: forwarding, tasks, streams, budgets, runs and records
(see the part 2 banner below).

Reuses the MCP gateway's HTTP machinery by import (the bounded resolver thread, the address-pinned connections, the
SSE parser, the strict JSON reader); what differs is the address rule (cc-a2a's, through `a2a_store.address_allowed`:
a public address, or loopback with `CC_A2A_ALLOW_LOOPBACK_HTTP=1`), the endpoint rule (`a2a_store.check_url`), the
headers (AG28) and what a probe reads (the agent card, and the extended card for a card that declares one).

- `Upstream(row)`: one new connection per request; the URL and every resolved address are checked every time; a redirect
  is never followed (it raises); only `Content-Type`, `Accept`, `A2A-Version: 1.0`, `A2A-Extensions`, the credential and
  the caller-independent AQ headers a caller of this class passes in `extra` (a whitelist) are sent.
- `parse_card(body)`: the host's strict reading of an upstream card before anything else looks at it: the 1 MiB cap is
  enforced on the bytes before parsing, repeated JSON keys anywhere are refused, NaN / Infinity are refused. (Any later
  `card_verify` runs on this parse, never on a lenient one.)
- `Prober`: per agent, per replica; fetches the card (and the extended card) at most every `probe_ttl_s`, single-flight,
  asks cc-a2a for the snapshot and digest, and records an unseen digest through the store (`a2a_store.observe`), which
  quarantines an approved agent whose digest moved. A failed probe is `AgentUnavailable` (refused, not quarantined)."""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional
from urllib.parse import urlsplit

from context_compiler import a2a_core, a2a_push, a2a_store, catalog, governance, idp
from context_compiler.mcp_gateway import (CONNECT_TIMEOUT_S, MAX_UPSTREAM_MESSAGE, CredentialUnavailable, Response,
                                          UpstreamResponse, UpstreamUnavailable, _Conn, _connect, _getaddrinfo,
                                          _header, _http_error, _once, _shutdown, _sse_frame, _strict_json, _TlsConn,
                                          sse_events)
from context_compiler.tool_access import PolicyUnavailable, _ident_parts

logger = logging.getLogger(__name__)

A2A_VERSION = "1.0"
CARD_MAX_BYTES = a2a_store.CARD_MAX_BYTES  # AG13: a card (raw, before it is parsed) is at most 1 MiB
FIRST_BYTE_TIMEOUT_S = 120.0  # AG31: a blocking SendMessage may take a while to answer
SSE_IDLE_TIMEOUT_S = 300.0
STREAM_MAX_S = 3600.0
PROBE_TIMEOUT_S = 10.0
PROBE_RETRY_S = 3.0
_JSON = "application/json"
_SSE = "text/event-stream"
#: The extra upstream headers a caller of Upstream.request may pass (AG28); every other name is dropped.
_EXTRA_ALLOWED = frozenset(("x-cc-delegation-assertion",))
_HEADER_VALUE = re.compile(r"[\x20-\x7e]{1,4096}")
_EXT_RE = re.compile(r"[\x21-\x7e]{1,2048}")


class AgentUnavailable(UpstreamUnavailable):
    """A probe could not read an acceptable card (unreachable, timed out, redirected, refused address, not a card, no
    JSONRPC 1.0 interface). The agent is refused for this request, not quarantined. `code` is `agent_unavailable`;
    `reason` is the fixed detail (`upstream_timeout`, `upstream_redirect`, `invalid_card`, ...), for the gateway's own
    counts and never for a response body."""

    def __init__(self, reason: str = "upstream_unavailable"):
        super().__init__("agent_unavailable")
        self.reason = reason


# --- addresses and connections ---------------------------------------------------------------------------------------

def _resolve(host: str, port: int, timeout: float = CONNECT_TIMEOUT_S) -> list:
    """Every address `host` resolves to (within `timeout` seconds), each checked by the A2A address rule; any refused
    address refuses the connection (fail closed)."""
    infos = _getaddrinfo(host, port, timeout)
    out = []
    for fam, _, _, _, sa in infos:
        if fam not in (socket.AF_INET, socket.AF_INET6):
            continue
        if not a2a_store.address_allowed(sa[0]):
            raise UpstreamUnavailable("upstream_address_refused")
        out.append((fam, sa))
    if not out:
        raise UpstreamUnavailable()
    return out


class A2aResponse(UpstreamResponse):
    """One upstream answer. `application/a2a+json` and other `+json` types are read as JSON. `body(limit)` reads the
    whole body (at most `limit` bytes); `messages()` (inherited) yields `(event_id, json_text)` per JSON body or SSE
    event, each at most MAX_UPSTREAM_MESSAGE bytes."""

    def __init__(self, conn: http.client.HTTPConnection, resp: http.client.HTTPResponse, idle_timeout: float,
                 watchdog: Optional[threading.Timer] = None):
        super().__init__(conn, resp, idle_timeout, watchdog)
        if self.content_type.endswith("+json"):
            self.content_type = _JSON

    def body(self, limit: int) -> bytes:
        """The body, which must be at most `limit` bytes (UpstreamUnavailable `upstream_too_large` otherwise)."""
        declared = self._resp.getheader("Content-Length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            raise UpstreamUnavailable("upstream_too_large")
        try:
            data = self._resp.read(limit + 1)
        except (OSError, http.client.HTTPException):
            raise UpstreamUnavailable() from None
        if len(data) > limit:
            raise UpstreamUnavailable("upstream_too_large")
        return data

    def events(self, limit: int = MAX_UPSTREAM_MESSAGE) -> Iterator[str]:
        """The JSON text of each message / event (the A2A SSE reader: `data:` lines of `message` events)."""
        for _, text in self.messages(limit):
            yield text


class Upstream:
    """The A2A client of one agent row (`card_url`, `credential_ref`, `credential_header`, and the approved card's
    interface `endpoint` once known). One new connection per request: the URL and the resolved addresses are checked
    every time (AG12)."""

    def __init__(self, row: dict, *, connect_timeout: float = CONNECT_TIMEOUT_S,
                 first_byte_timeout: float = FIRST_BYTE_TIMEOUT_S, idle_timeout: float = SSE_IDLE_TIMEOUT_S):
        self.card_url = row.get("card_url")
        self.endpoint = row.get("endpoint")
        self._ref, self._header = row.get("credential_ref"), row.get("credential_header")
        self._connect_timeout, self._first_byte, self._idle = connect_timeout, first_byte_timeout, idle_timeout

    def _credential(self) -> Optional[tuple]:
        if self._ref is None:
            return None
        secret = a2a_store.resolve_secret(self._ref)
        if not secret or re.search(r"[\x00-\x1f\x7f]", secret):
            raise CredentialUnavailable()
        if self._header is None:
            return ("Authorization", "Bearer " + secret)
        return (self._header, secret)

    def get_card(self, *, deadline: Optional[float] = None) -> A2aResponse:
        """GET the card URL."""
        return self.request("GET", self.card_url, card=True, deadline=deadline)

    def rpc(self, body: bytes, *, url: Optional[str] = None, extensions: Optional[str] = None,
            extra: Optional[dict] = None, deadline: Optional[float] = None, stream: bool = False) -> A2aResponse:
        """POST a JSON-RPC request to the interface URL (`url`, default the row's `endpoint`)."""
        return self.request("POST", url or self.endpoint, body=body, extensions=extensions, extra=extra,
                            deadline=deadline, stream=stream)

    def request(self, verb: str, url: Any, *, body: Optional[bytes] = None, card: bool = False,
                extensions: Optional[str] = None, extra: Optional[dict] = None, deadline: Optional[float] = None,
                stream: bool = False) -> A2aResponse:
        """Send one request; raises CredentialUnavailable or UpstreamUnavailable. A 3xx is never followed (it raises,
        and its Location is never read). `deadline` (time.monotonic()) bounds the whole exchange, reading included (a
        watchdog shuts the socket); with `stream` an SSE answer is released from it once its headers arrive (the idle
        timeout then bounds each read, and STREAM_MAX_S the whole stream)."""
        credential = self._credential()
        cc_headers: dict = {}
        for name, value in (extra or {}).items():
            if str(name).lower() not in _EXTRA_ALLOWED:
                continue
            if not isinstance(value, str) or not _HEADER_VALUE.fullmatch(value):
                # a AQ header the caller of this class asked for is never silently left out (AG9: no forward
                # without the delegation assertion); refused before any connection
                raise UpstreamUnavailable("upstream_refused")
            cc_headers[name] = value
        try:
            checked = a2a_store.check_url(url, card=card)
        except a2a_store.A2aStoreError:
            raise UpstreamUnavailable("upstream_refused") from None
        parts = urlsplit(checked)
        host = parts.hostname or ""
        tls = parts.scheme == "https"
        port = parts.port or (443 if tls else 80)
        connect_timeout, first_byte = self._connect_timeout, self._first_byte
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise UpstreamUnavailable("upstream_timeout")
            connect_timeout, first_byte = min(connect_timeout, left), min(first_byte, left)
        started = time.monotonic()
        addrs = _resolve(host, port, connect_timeout)
        connect_timeout -= time.monotonic() - started
        if connect_timeout <= 0:
            raise UpstreamUnavailable("upstream_timeout")
        conn = (_TlsConn if tls else _Conn)(host, port, addrs, connect_timeout)
        headers = {"Accept": _JSON if verb == "GET" else f"{_JSON}, {_SSE}", "A2A-Version": A2A_VERSION}
        if body is not None:
            headers["Content-Type"] = _JSON
        if extensions:
            if not _EXT_RE.fullmatch(extensions):
                raise UpstreamUnavailable("upstream_refused")
            headers["A2A-Extensions"] = extensions
        headers.update(cc_headers)
        if credential is not None:
            headers[credential[0]] = credential[1]
        watchdog = None
        try:
            if deadline is not None:
                watchdog = threading.Timer(max(0.0, deadline - time.monotonic()), _shutdown, (conn,))
                watchdog.daemon = True
                watchdog.start()
            conn.request(verb, (parts.path or "/"), body=body, headers=headers)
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
            raise UpstreamUnavailable("upstream_timeout" if deadline is not None
                                      and time.monotonic() >= deadline else "upstream_unavailable") from None
        out = A2aResponse(conn, resp, self._idle, watchdog)
        if 300 <= out.status < 400:  # redirects are never followed, whatever they point at
            out.close()
            raise UpstreamUnavailable("upstream_redirect")
        if deadline is not None:
            if stream and out.content_type == _SSE:
                if watchdog is not None:
                    watchdog.cancel()
                out._watchdog = None  # noqa: SLF001 - released: the idle timeout bounds each read
            else:
                out._idle = max(0.001, min(self._idle, deadline - time.monotonic()))  # noqa: SLF001
        return out


# --- the card ---------------------------------------------------------------------------------------------------------

def parse_card(body: Any) -> tuple:
    """The host's strict parse of an upstream card, before anything else reads it: `(text, object)`. The 1 MiB cap is
    checked on the bytes first (UpstreamUnavailable `card_too_large`, nothing parsed), the bytes must be UTF-8, the JSON
    must repeat no object key anywhere and hold no NaN / Infinity, and the top level must be an object
    (`invalid_card`). The text is what cc-a2a is given, so the core reads the same document."""
    raw = body.encode("utf-8") if isinstance(body, str) else bytes(body)
    if len(raw) > CARD_MAX_BYTES:
        raise UpstreamUnavailable("card_too_large")
    try:
        text = raw.decode("utf-8")
        obj = _strict_json(text)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise UpstreamUnavailable("invalid_card") from None
    if not isinstance(obj, dict):
        raise UpstreamUnavailable("invalid_card")
    return text, obj


@dataclass(frozen=True)
class Probe:
    """One probe of an agent: the digest and the canonical snapshot, the interface the gateway forwards to, what the card
    declares (extension URIs, push, streaming, signed), when (`clock()`), against which URL and credential (`key`), and
    the staleness generation it was taken in. No card body beyond the canonical text the store keeps."""
    digest: str
    canonical: str
    endpoint: str
    tenant: Optional[str]
    extensions: tuple
    push: bool
    streaming: bool
    signed: bool
    skills: tuple
    at: float
    key: tuple
    gen: int


def _row_key(row: dict) -> tuple:
    return (row.get("card_url"), row.get("credential_ref"), row.get("credential_header"))


def _probe_key(row: dict) -> tuple:
    """The probe cache key: (org, agent) (C3 R3 SO24), so a probe taken for one org's agent never answers another org's
    request. `org_id` comes from the policy snapshot's row ("" when the row has none)."""
    return (str(row.get("org_id") or ""), row["agent_id"])


def agent_state(row: dict, probe: Optional[Probe]) -> str:
    """The state the gateway acts on (AG14): the row's status, except that an approved row whose probe saw another digest
    is `quarantined` at once, before the store (and the other replicas) have recorded it."""
    status = row.get("status")
    if status == "approved" and probe is not None and probe.digest != row.get("approved_digest"):
        return "quarantined"
    return status if status in a2a_store.STATUSES else "pending"


class Prober:
    """Per agent, per replica (AG14): fetches the card (and the extended card when the card declares one) with AQ's
    credential, keeps the result up to the row's `probe_ttl_s`, re-probes synchronously when stale or after `mark_stale`.
    Single flight per agent under a lock; a probe that failed while a caller waited fails that caller too. A digest this
    replica has not recorded since the last invalidation goes to `store.observe` with the card URL it probed. Probes,
    failures and single-flight locks are keyed (org, agent) (`_probe_key`); staleness marks by agent."""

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
        self.probes = 0
        self.failures = 0

    def mark_stale(self, agent_id: str) -> None:
        with self._lock:
            self._gens[agent_id] = self._gens.get(agent_id, 0) + 1

    def invalidate(self) -> None:
        """A `cc_auth` notification (an approval, a quarantine, an edit): observe the next probe again."""
        with self._lock:
            self._observed.clear()
            self._inv += 1

    def _fresh(self, row: dict, now: float) -> Optional[Probe]:
        aid, pk = row["agent_id"], _probe_key(row)
        with self._lock:
            p, gen = self._cache.get(pk), self._gens.get(aid, 0)
            # A probe whose digest is not the approved one and that predates the last invalidation may be the
            # pre-approval card (re-approval on another replica): re-probe once instead of waiting out the TTL.
            if p is not None and p.digest != row.get("approved_digest") and self._probe_inv.get(pk, 0) < self._inv:
                return None
        ttl = row.get("probe_ttl_s") if isinstance(row.get("probe_ttl_s"), int) else 60
        if p is not None and p.gen == gen and p.key == _row_key(row) and 0 <= now - p.at < ttl:
            return p
        return None

    def get(self, row: dict) -> Probe:
        """The current probe of `row`'s agent; raises AgentUnavailable or CredentialUnavailable."""
        aid, pk = row["agent_id"], _probe_key(row)
        started = time.monotonic()
        now = self._clock()
        p = self._fresh(row, now)
        if p is not None:
            return p
        with self._lock:
            failed = self._failed.get(pk)
            lock = self._locks.setdefault(pk, threading.Lock())
        # Negative cache: an agent that just failed is not probed again for retry_s (same URL / credential).
        if (failed is not None and isinstance(failed[2], AgentUnavailable) and failed[1] == _row_key(row)
                and 0 <= now - failed[3] < self._retry_s):
            raise failed[2]
        with lock:
            p = self._fresh(row, self._clock())
            if p is not None:
                return p
            with self._lock:
                failed = self._failed.get(pk)
            if failed is not None and failed[0] >= started and failed[1] == _row_key(row):
                raise failed[2]
            with self._lock:
                gen, inv = self._gens.get(aid, 0), self._inv
            try:
                p = self._probe(row, gen)
            except (AgentUnavailable, CredentialUnavailable) as e:
                self.failures += 1
                with self._lock:
                    self._failed[pk] = (time.monotonic(), _row_key(row), e, self._clock())
                    self._cache.pop(pk, None)
                raise
            with self._lock:
                self._cache[pk] = p
                self._probe_inv[pk] = inv
                self._failed.pop(pk, None)
            return p

    def cached(self, row: dict) -> Optional[Probe]:
        """The last probe this replica took of `row`'s agent with the row's current URL and credential (any age), or
        None; no network. A digest it saw that is not the approved one makes `agent_state` quarantined at once (the
        push path: a moved card seen here withholds a webhook before the store has recorded it)."""
        with self._lock:
            p = self._cache.get(_probe_key(row))
        return p if p is not None and p.key == _row_key(row) else None

    def ages(self) -> dict:
        now = self._clock()
        with self._lock:
            return {pk[1]: round(max(0.0, now - p.at), 3) for pk, p in self._cache.items()}

    # --- one probe --------------------------------------------------------------------------------------------------
    def _snapshot(self, card_text: str, card: dict, extended: Any) -> dict:
        req: dict = {"v": 1, "op": "card_snapshot", "card": card_text}
        if extended is not None:
            req["extended"] = extended
        out = a2a_core.handle(req)
        if out.get("ok") is not True:
            raise AgentUnavailable(str(out.get("error") or "invalid_card"))
        return out

    def _read(self, r: A2aResponse, limit: int) -> bytes:
        try:
            if r.status != 200:
                raise AgentUnavailable("upstream_status")
            return r.body(limit)
        finally:
            r.close()

    def _probe(self, row: dict, gen: int) -> Probe:
        self.probes += 1
        up = self._upstream(row)
        deadline = time.monotonic() + self._timeout
        try:
            body = self._read(up.get_card(deadline=deadline), CARD_MAX_BYTES)
            text, card = parse_card(body)
            # The card's own interface is needed to ask for the extended card; the core finds it. A placeholder
            # `extended` (the card itself) lets the first pass answer it; it is ignored unless the card declares an
            # extended card, and then the real one is fetched and the snapshot made again.
            snap = self._snapshot(text, card, card)
            if snap.get("extended") is True:
                snap = self._snapshot(text, card, self._extended_card(up, snap["interface"], deadline))
            self._interface_ok(snap["interface"]["url"])
        except AgentUnavailable:
            raise
        except UpstreamUnavailable as e:
            raise AgentUnavailable(e.code) from None
        probe = Probe(snap["digest"], snap["canonical"], snap["interface"]["url"], snap["interface"].get("tenant"),
                      tuple(snap.get("extensions") or ()), bool(snap.get("push_notifications")),
                      bool(snap.get("streaming")), bool(snap.get("signed")), tuple(snap.get("skills") or ()),
                      self._clock(), _row_key(row), gen)
        self._observe(row, probe)
        return probe

    @staticmethod
    def _interface_ok(url: str) -> None:
        """The card's interface URL meets the endpoint rule (AG12) before anything is sent to it."""
        try:
            a2a_store.check_url(url)
        except a2a_store.A2aStoreError:
            raise AgentUnavailable("upstream_refused") from None

    def _extended_card(self, up: Upstream, interface: dict, deadline: float) -> str:
        """`GetExtendedAgentCard` with AQ's credential at the card's interface; the result as strict JSON text."""
        self._interface_ok(interface["url"])
        params: dict = {}
        if interface.get("tenant"):
            params["tenant"] = interface["tenant"]
        req = json.dumps({"jsonrpc": "2.0", "id": "cc-extended-card", "method": "GetExtendedAgentCard",
                          "params": params}).encode()
        data = self._read(up.rpc(req, url=interface["url"], deadline=deadline), CARD_MAX_BYTES + 4096)
        try:
            msg = _strict_json(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise AgentUnavailable("invalid_card") from None
        result = msg.get("result") if isinstance(msg, dict) else None
        if not isinstance(result, dict) or msg.get("id") != "cc-extended-card":
            raise AgentUnavailable("extended_card_unavailable")
        text, _ = parse_card(json.dumps(result, ensure_ascii=False))
        return text

    def _observe(self, row: dict, probe: Probe) -> None:
        aid = row["agent_id"]
        mark = (probe.key, probe.digest)
        with self._lock:
            if self._observed.get(aid) == mark:
                return
        try:
            out = self._store.observe(aid, probe.digest, probe.canonical, self._replica, card_url=row["card_url"],
                                      signed=probe.signed)
        except a2a_store.EndpointChanged:
            raise AgentUnavailable("endpoint_changed") from None
        except Exception as e:  # noqa: BLE001 - not recorded: the next probe tries again; the gate still compares
            logger.warning("a2a observe failed: %s", type(e).__name__)
            return
        if out is None:  # the agent is gone
            raise AgentUnavailable("agent_gone")
        with self._lock:
            self._observed[aid] = mark


class PgStore:
    """The prober's store over a connection pool: each call runs in its own short transaction."""

    def __init__(self, pool: Any, timeout: float = 2.0):
        self._pool, self._timeout = pool, timeout

    def _run(self, fn: Callable, *args: Any, **kw: Any) -> Any:
        with self._pool.connection(timeout=self._timeout) as conn:
            with conn.transaction():
                return fn(conn, *args, **kw)

    def observe(self, agent_id: str, digest: str, canonical: str, replica: str, *, card_url: str,
                signed: bool = False) -> Any:
        return self._run(a2a_store.observe, agent_id, digest, canonical, replica, card_url=card_url, signed=signed)


# === part 2 (C3 R4 Task 6): the gateway core =========================================================================
# Forwarding, tasks, streams, budgets, runs and records (AG17-AG23, AG25-AG27, AG29-AG31). Every decision about a
# message is cc-a2a's (one `A2aGate` per request), every access decision cc-catalog's (contract 7), the single-use rule
# and the counters cc-scale's; this part carries out their answers and does the I/O. Fail closed everywhere: a gate
# error, an unscannable part, a missing mapping, an unreachable store or an upstream id already mapped elsewhere
# refuses, and nothing is forwarded or relayed after a refusal.

MAX_CLIENT_BODY = 4 * 1024 * 1024  # AG31
MAX_STREAMS = 256
FORWARD_TIMEOUT_S = FIRST_BYTE_TIMEOUT_S
CANCEL_TIMEOUT_S = 5.0
#: The cc-scale window scope of the per-caller rate (AG21); key = digest(agent, origin principal).
RATE_SCOPE = "a2a_rpm"
REFUSED = -32000
PUSH_METHODS = frozenset(("CreateTaskPushNotificationConfig", "GetTaskPushNotificationConfig",
                          "ListTaskPushNotificationConfigs", "DeleteTaskPushNotificationConfig"))
FORWARDED = frozenset(("SendMessage", "SendStreamingMessage", "GetTask", "CancelTask", "SubscribeToTask"))
STREAMED = frozenset(("SendStreamingMessage", "SubscribeToTask"))
SENDS = frozenset(("SendMessage", "SendStreamingMessage"))
#: The default of a Gateway argument read from the environment when it is not given.
_FROM_ENV = object()
PUBLIC_URL_ENV = "CC_A2A_PUBLIC_URL"
FILE_URL_HOSTS_ENV = "CC_A2A_FILE_URL_HOSTS"
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_REASON_RE = re.compile(r"[a-z0-9_]{1,64}")
_CANCEL_ID = "cc-a2a-cancel"
DEFAULT_ROLE = "viewer"  # a stored chain's origin is decided at the least role (fail closed: never more than it had)
#: The reply guard's findings that mean a secret was seen (cc-a2a content.rs): with on_secrets=block a webhook holding
#: one is dropped whole.
_SECRET_FINDINGS = frozenset(("secret_withheld", "secret_redacted", "secret_warned", "guardrail_withheld"))


class StoreUnavailable(Exception):
    """The gateway store could not answer (any database failure): 503 `a2a_store_unavailable`, never forwarded."""


def _rpc_refusal(rid: Any, reason: str) -> str:
    """A host refusal in the gate's AG30 shape (`-32000`, fixed message, the reason as `google.rpc.ErrorInfo`)."""
    return json.dumps({"jsonrpc": "2.0", "id": rid, "error": {
        "code": REFUSED, "message": "Refused by AgentQila policy",
        "data": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason,
                  "domain": "contextcompiler.dev"}]}})


def _push_refusal(rid: Any, reason: str) -> str:
    """-32003 (push notifications not supported) with the fixed reason, for a config the gateway cannot take."""
    return json.dumps({"jsonrpc": "2.0", "id": rid, "error": {
        "code": -32003, "message": "Push notifications not supported",
        "data": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason,
                  "domain": "contextcompiler.dev"}]}})


def _is_error(text: Any) -> bool:
    try:
        m = json.loads(text)
    except (TypeError, ValueError):
        return True
    return not isinstance(m, dict) or "error" in m


def _reason_of(answer: Any) -> Optional[str]:
    """The `google.rpc.ErrorInfo` reason of a JSON-RPC refusal (a fixed code), or None."""
    try:
        reason = json.loads(answer)["error"]["data"][0]["reason"]
    except (TypeError, ValueError, KeyError, IndexError):
        return None
    return reason if isinstance(reason, str) and _REASON_RE.fullmatch(reason) else None


def _env_list(name: str) -> list:
    return [h.strip().lower() for h in (os.environ.get(name) or "").split(",") if h.strip()][:256]


def _limits(row: dict) -> dict:
    try:
        return a2a_store.normalize_limits(row.get("task_limits") or {})
    except a2a_store.A2aStoreError:
        return dict(a2a_store.TASK_LIMIT_DEFAULTS)


class GatewayStore:
    """The gateway's store over a connection pool (shared rows, SO2): each call runs in its own short transaction.
    Any database failure raises StoreUnavailable (fixed); a store refusal (`a2a_store.A2aStoreError`) is passed on."""

    def __init__(self, pool: Any, timeout: float = 2.0):
        self._pool, self._timeout = pool, timeout

    def _run(self, fn: Callable, *args: Any, **kw: Any) -> Any:
        try:
            with self._pool.connection(timeout=self._timeout) as conn:
                with conn.transaction():
                    return fn(conn, *args, **kw)
        except a2a_store.A2aStoreError:
            raise
        except Exception as e:  # noqa: BLE001 - fail closed; the type name only
            logger.warning("a2a store failed: %s", type(e).__name__)
            raise StoreUnavailable() from None

    # the prober's
    def observe(self, agent_id: str, digest: str, canonical: str, replica: str, *, card_url: str,
                signed: bool = False) -> Any:
        return self._run(a2a_store.observe, agent_id, digest, canonical, replica, card_url=card_url, signed=signed)

    # lookups
    def find_tasks(self, workspace: str, ids: list) -> dict:
        return self._run(a2a_store.find_tasks, workspace, ids)

    def find_contexts(self, workspace: str, ids: list) -> dict:
        return self._run(a2a_store.find_contexts, workspace, ids)

    def list_tasks(self, workspace: str, agent_id: str, origin: str, digest: str) -> list:
        return self._run(a2a_store.list_tasks, workspace, agent_id, origin, digest)

    def run_owners(self, run_ids: list) -> dict:
        from context_compiler import workspace_store
        return self._run(workspace_store.run_workspaces, run_ids)

    # writes
    def touch(self, workspace: str, task_id: str, **kw: Any) -> Optional[dict]:
        return self._run(a2a_store.touch_task, workspace, task_id, **kw)

    def states(self, workspace: str, states: list) -> list:
        """Record each `{task, state}`; a task that has ended (a terminal state, now or before) ends its tickets in the
        same transaction (AG8, AG27). -> the tasks whose tickets were ended."""
        def run(conn: Any) -> list:
            ended = []
            for s in states:
                f = a2a_store.touch_task(conn, workspace, s["task"], state=s["state"])
                if f is not None and f.get("ended"):
                    a2a_store.end_tickets_for_task(conn, workspace, s["task"])
                    ended.append(s["task"])
            return ended
        return self._run(run)

    def end_task(self, workspace: str, task_id: str, state: str, refusal: Optional[str]) -> bool:
        """End the task (compare-and-set) and every open ticket of it, in one transaction (AG8, AG19)."""
        def run(conn: Any) -> bool:
            ended = a2a_store.end_task(conn, workspace, task_id, state, refusal)
            a2a_store.end_tickets_for_task(conn, workspace, task_id)
            return ended
        return self._run(run)

    def end_tickets(self, workspace: str, task_id: str) -> int:
        return self._run(a2a_store.end_tickets_for_task, workspace, task_id)

    # push configs (AG24)
    def create_push_config(self, **kw: Any) -> None:
        return self._run(lambda conn: a2a_store.create_push_config(conn, **kw))

    def find_push_configs(self, workspace: str, task_ids: list, origin: str, digest: str) -> list:
        def run(conn: Any) -> list:
            return [c for t in task_ids for c in a2a_store.find_push_configs(conn, workspace, t, origin, digest)]
        return self._run(run)

    def delete_push_config(self, workspace: str, config_id: str, origin: str, digest: str) -> bool:
        return self._run(a2a_store.delete_push_config, workspace, config_id, origin, digest)

    def push_delivery(self, config_id: str) -> Optional[dict]:
        return self._run(a2a_store.push_delivery, config_id)

    def epoch(self) -> int:
        """The auth epoch now (a ticket is stamped with the epoch read before its access decision)."""
        from context_compiler import workspace_store
        return self._run(workspace_store.current_epoch)

    def issue_ticket(self, **kw: Any) -> str:
        return self._run(lambda conn: a2a_store.issue_ticket(conn, **kw))

    def create_task(self, *, run_parent: Optional[str], credential: Optional[str], first_bytes: int,
                    ticket: Optional[dict] = None, **kw: Any) -> str:
        """The task row (open tasks counted in the same transaction, AG21), its run (AG20, AG22), the first
        message's counters and (AG8) the delegation ticket the message carries, in one transaction. -> the task run
        id. TooManyOpenTasks at the limit."""
        def run(conn: Any) -> str:
            run_id = a2a_store.task_run_id(kw["workspace_id"], kw["task_id"])
            a2a_store.create_task(conn, task_run_id=run_id, caller_run_id=run_parent, messages=1,
                                  byte_count=first_bytes, **kw)
            a2a_store.ensure_task_run(conn, workspace_id=kw["workspace_id"], task_id=kw["task_id"],
                                      parent_run_id=run_parent, principal=kw["origin_principal"],
                                      chain=kw["chain"], credential=credential)
            if ticket is not None:
                a2a_store.issue_ticket(conn, workspace_id=kw["workspace_id"], task_id=kw["task_id"], **ticket)
            return run_id
        return self._run(run)

    def bind(self, *, workspace: str, agent_id: str, origin: str, digest: str, created: list,
             new_task: Optional[str], task_context: Optional[str]) -> bool:
        """Store the gate's `created` mappings (AG18) in one transaction, before the answer is relayed: contexts
        first, then the new task's upstream id with its context id (the row's `context_id`). False (nothing stored)
        when a mapping is refused: an upstream id already mapped (to another caller, or to another gateway id), or a
        task mapping that is not this request's new task."""
        try:
            return self._run(_bind_in, workspace, agent_id, origin, digest, created, new_task, task_context)
        except a2a_store.A2aStoreError:
            return False

    def settle(self, *, workspace: str, agent_id: str, origin: str, digest: str, created: list,
               new_task: Optional[str], task_context: Optional[str], states: list, task: Any,
               byte_count: int) -> Optional[list]:
        """A blocking answer's writes in ONE transaction, before it is relayed: the mappings (`bind`), the task states
        it showed (a terminal state ends the task and its tickets, AG8/AG27) and its bytes on the task's counters
        (AG19). -> the tasks whose tickets were ended, or None when a mapping is refused (nothing stored; the answer is
        not relayed). StoreUnavailable when the database cannot answer (also not relayed)."""
        def run(conn: Any) -> list:
            _bind_in(conn, workspace, agent_id, origin, digest, created, new_task, task_context)
            ended, counted = [], not (isinstance(task, str) and byte_count > 0)
            for st in states:
                extra = {}
                if not counted and st["task"] == task:
                    extra, counted = {"byte_count": int(byte_count)}, True
                f = a2a_store.touch_task(conn, workspace, st["task"], state=st["state"], **extra)
                if f is not None and f.get("ended"):
                    a2a_store.end_tickets_for_task(conn, workspace, st["task"])
                    ended.append(st["task"])
            if not counted:
                a2a_store.touch_task(conn, workspace, task, byte_count=int(byte_count))
            return ended
        try:
            return self._run(run)
        except a2a_store.A2aStoreError:
            return None


def _bind_in(conn: Any, workspace: str, agent_id: str, origin: str, digest: str, created: list,
             new_task: Optional[str], task_context: Optional[str]) -> bool:
    """`GatewayStore.bind` in the caller's transaction; raises A2aStoreError when a mapping is refused."""
    ctx = task_context
    for c in created:
        if c.get("kind") == "context":
            a2a_store.bind_context(conn, workspace, c["gateway_id"], agent_id, origin, digest, c["upstream_id"])
            ctx = c["gateway_id"]
        elif c.get("kind") != "task":
            raise a2a_store.A2aStoreError("mapping refused")
    for c in created:
        if c.get("kind") == "task" and (c.get("gateway_id") != new_task or not a2a_store.bind_upstream_task(
                conn, workspace, new_task, c["upstream_id"], ctx)):
            raise a2a_store.A2aStoreError("mapping refused")
    if new_task is not None and ctx is not None and ctx != task_context:
        conn.execute("""UPDATE cc_a2a_tasks SET context_id = %s WHERE workspace_id = %s AND task_id = %s
                        AND context_id IS NULL""", (ctx, workspace, new_task))
    return True


@dataclass
class _Req:
    """One request's facts: the agent row, the caller and its binding, the probe, the policy version, the runs."""
    row: dict
    workspace: str
    principal_id: str
    chain: list
    role: str
    credential_id: Optional[str]
    digest: str
    policy_version: int
    trace: Any
    probe: Optional[Probe] = None
    caller_run: Optional[str] = None
    task_run: Optional[str] = None
    #: The caller's own delegation (it called under a ticket, AG8): `{"task", "task_run", ...}` ids; None otherwise.
    delegated: Optional[dict] = None
    #: Whether this agent is handed a ticket (its `delegation` is on and it is enabled as a caller, AG5/AG8).
    delegates: bool = False
    #: The auth epoch read before the access decision (a new ticket is stamped with it).
    epoch: Optional[int] = None
    #: Host-authenticated federation calls have a shorter whole-request deadline.
    federation_deadline: Optional[float] = None
    #: Verified install lineage survives local delegation hops.
    federation: Optional[dict] = None

    @property
    def binding(self) -> dict:
        return {"workspace": self.workspace, "origin": self.principal_id, "chain_digest": self.digest,
                "agent": self.row["agent_id"]}

    @property
    def key(self) -> str:
        return "a2a__" + self.row["agent_id"]


class Gateway:
    """The A2A gateway of one replica. `access` is the proxy's ToolAccess (the policy snapshot with the agent rows,
    principals, records, counts); `store` a GatewayStore. `handle` serves one JSON-RPC request to
    `/a2a/<workspace>/<agent>` for an authenticated identity (the proxy has checked the credential and the Origin,
    AG4). Call `invalidate` on every `cc_auth` notification.

    - `windows`: the replica's cc-scale window book (`scale.window_book()`, flushed by the shared tick) for the
      per-caller rate (AG21); None counts nothing.
    - `handoff(project)`: the HandoffGovernance of a governed package's project (its source namespace id), built
      with the shared single-use `replay` hook; None, or no governor for the project, blocks every package.
    - `settings(workspace)`: the workspace's content settings for the gate `{"on_secrets", "moderation"}`; absent
      values are the engine's own (a secret blocks).
    - `public_url`: the gateway's base URL (CC_A2A_PUBLIC_URL), for the republished extended card.
    - Delegation (AG8-AG10, Task 7): `signing` (a2a_store.SigningKey, default CC_A2A_SIGNING_KEY) and `pairwise_key`
      (default CC_A2A_PAIRWISE_KEY) make the `X-CC-Delegation-Assertion` of a `forward_identity: cc_jwt` agent; either
      missing refuses every forward to such an agent (`delegation_unavailable`), never forwards without it.
      `tickets_ended(workspace, task)` is told whenever a task's tickets end (the proxy drops its cached admissions).

    Delegation tickets (AG8): a `SendMessage` / `SendStreamingMessage` forwarded to an agent whose `delegation` is on
    and that is enabled as a caller (its principal, kind `agent`, is a member of the workspace) carries a fresh ticket
    in AQ's extension metadata (`{"ticket", "task", "depth"}`, added by the gate, which strips any AQ metadata the
    caller sent). The ticket is minted before the decision, handed to the gate, and stored (hash only) only once the
    message is allowed: with the new task in the task's own transaction, or for the caller's existing task right after
    the decision; a ticket that cannot be stored refuses the message (nothing is forwarded). Its chain is the caller's
    chain plus the target agent, its audience the agent's principal, its expiry the task's deadline, its epoch the auth
    epoch read before the decision, and `recheck.lineage` the exact lineage of the ticket the caller itself presented
    (that ticket's own lineage plus that ticket): the new ticket lives only while every one of them does. The
    task's tickets end with the task: a terminal state seen in any answer or event, a forwarded `CancelTask` (ended
    before it is sent), a budget stop, a first answer that names no task, and the deadline (the ticket's expiry)."""

    def __init__(self, access: Any, store: Any, *, replica: str, clock: Callable[[], float] = time.time,
                 windows: Any = None, handoff: Optional[Callable[[str], Any]] = None,
                 settings: Optional[Callable[[str], dict]] = None, public_url: Optional[str] = None,
                 probe_timeout: float = PROBE_TIMEOUT_S, probe_retry_s: float = PROBE_RETRY_S,
                 max_streams: int = MAX_STREAMS, forward_timeout: float = FORWARD_TIMEOUT_S,
                 upstream: Callable[[dict], Upstream] = Upstream, signing: Any = _FROM_ENV,
                 pairwise_key: Any = _FROM_ENV, tickets_ended: Optional[Callable[[str, str], None]] = None,
                 push: Optional[a2a_push.PushRelay] = None, rate_required: bool = False):
        self._access, self._store, self._clock, self._windows = access, store, clock, windows
        #: With `rate_required` (the shared-mode proxy), a gateway that has no window book refuses every counted
        #: request 503 `a2a_policy_unavailable` instead of counting nothing (AG21: fail closed).
        self._rate_required = bool(rate_required)
        self._push = push
        if push is not None:
            push.filter = self.push_filter
            push.recheck = self.push_recheck
        self.signing = a2a_store.load_signing_key() if signing is _FROM_ENV else signing
        if pairwise_key is _FROM_ENV:
            try:
                pairwise_key = a2a_store.pairwise_key(True)
            except a2a_store.A2aConfigError:
                logger.warning("%s is not set or not usable: forwards to cc_jwt agents are refused",
                               a2a_store.PAIRWISE_KEY_ENV)
                pairwise_key = None
        self._pairwise = pairwise_key
        self._tickets_ended = tickets_ended
        self._handoff, self._settings, self._upstream = handoff, settings, upstream
        self._forward_timeout = forward_timeout
        self.public_url = (public_url or os.environ.get(PUBLIC_URL_ENV) or "").rstrip("/") or None
        self.prober = Prober(store, replica, clock=clock, timeout=probe_timeout, upstream=upstream,
                             retry_s=probe_retry_s)
        self._slots = threading.BoundedSemaphore(max_streams) if max_streams > 0 else None
        self._lock = threading.Lock()
        self.refusals: dict = {}
        self.findings: dict = {}
        self.would_deny: dict = {}  # capability governance observe, kept apart from the gate's findings
        self.counts: dict = {"busy": 0, "run_link_unknown": 0, "cancels": 0, "streams_aborted": 0,
                             "tickets_issued": 0, "tickets_ended": 0, "assertions": 0}

    def invalidate(self) -> None:
        self.prober.invalidate()

    def set_windows(self, windows: Any) -> None:
        """The replica's cc-scale window book, once the shared tick has made it (the proxy starts the gateway at
        import, the book in main())."""
        self._windows = windows

    @property
    def push(self) -> Optional[a2a_push.PushRelay]:
        return self._push

    def close(self) -> None:
        """Stop the push relay's workers (the proxy's shutdown)."""
        if self._push is not None:
            self._push.stop()

    def _count(self, name: str) -> None:
        with self._lock:
            self.counts[name] = self.counts.get(name, 0) + 1

    def status(self) -> dict:
        """For `/__cc_status.a2a_gateway`: probe ages, refusals and content findings by reason, counters. Codes and
        numbers only."""
        with self._lock:
            refusals, findings, counts = dict(self.refusals), dict(self.findings), dict(self.counts)
        out = {"probe_age_s": self.prober.ages(), "probes": self.prober.probes,
               "probe_failures": self.prober.failures, "refusals": refusals, "findings": findings, **counts}
        out["push"] = self._push.status() if self._push is not None else {"enabled": False}
        # whether the keys are loaded, never a value, a kid or a fingerprint
        out["signing_key_loaded"] = bool(self.signing is not None and getattr(self.signing, "ready", False))
        out["pairwise_key_loaded"] = bool(self._pairwise)
        out["rate_counted"] = self._windows is not None
        out["public_url_set"] = self.public_url is not None
        return out

    # --- entry ---------------------------------------------------------------------------------------------------
    def handle(self, method: str, ws: str, agent: str, ident: Any, headers: Any, body: bytes = b"", *,
               trace: Any = None) -> Response:
        """Serve one request (`method` is the HTTP verb); never raises. HTTP refusals: 400 `parse_error` /
        `invalid_run`, 403 `workspace_mismatch` / `principal_required` / `invalid_chain` / `run_not_in_workspace`,
        404 `unknown_agent`, 405, 413 `body_too_large`, 429 `rate_limited` (Retry-After), 502
        `upstream_unavailable`, 503 (`gateway_busy`, `a2a_policy_unavailable`, `ambiguous_agent`,
        `upstream_credential_unavailable`, `a2a_store_unavailable`). Policy refusals are JSON-RPC `-32000` answers
        with HTTP 200 (AG30). A stream is a Response whose body yields one SSE event per chunk."""
        if self._slots is not None and not self._slots.acquire(blocking=False):
            self._count("busy")
            return _http_error(503, "gateway_busy")
        release: Optional[Callable[[], None]] = _once(self._slots.release) if self._slots is not None else None
        try:
            resp = self._handle(str(method).upper(), ws, agent, ident, headers, body, trace)
        except PolicyUnavailable:  # the snapshot (or the facts) cannot be had, or is unconfirmed for more than 5 s
            resp = _http_error(503, "a2a_policy_unavailable")
        except CredentialUnavailable:
            resp = _http_error(503, "upstream_credential_unavailable")
        except StoreUnavailable:
            resp = _http_error(503, "a2a_store_unavailable")
        except Exception as e:  # noqa: BLE001 - fail closed; the type name only
            logger.warning("a2a gateway request failed: %s", type(e).__name__)
            resp = _http_error(502, "upstream_unavailable")
        if release is not None:
            if resp.streaming:  # held until the proxy closes (or aborts) the stream
                resp._on_close.append(release)
                resp._on_abort.append(lambda _close_handle, release=release: release())
            else:
                release()
        return resp

    @staticmethod
    def _row(rows: Any, name: Any) -> Any:
        matches = [r for r in rows or () if isinstance(r, dict) and r.get("name") == name]
        if not matches:
            return _http_error(404, "unknown_agent")
        if len(matches) > 1:
            return _http_error(503, "ambiguous_agent")
        return matches[0]

    def _handle(self, verb: str, ws: Any, agent: Any, ident: Any, headers: Any, body: Any, trace: Any) -> Response:
        if verb != "POST":
            return Response(405, [("Allow", "POST")], [])
        try:
            workspace, principal_id, chain, role, _ = _ident_parts(ident)
        except ValueError:
            raise PolicyUnavailable() from None
        if workspace != ws:
            return _http_error(403, "workspace_mismatch")
        if principal_id is None:
            return _http_error(403, "principal_required")
        if not isinstance(body, (bytes, bytearray)):
            return _http_error(400, "parse_error")
        if len(body) > MAX_CLIENT_BODY:
            return _http_error(413, "body_too_large")
        try:
            text = bytes(body).decode("utf-8")
        except UnicodeDecodeError:
            return _http_error(400, "parse_error")
        version, extensions = _header(headers, "a2a-version"), _header(headers, "a2a-extensions")
        # The protocol check first (AG3, AG17): its refusals need no policy, no probe and no store.
        mc = a2a_core.handle({"v": 1, "op": "method_check", "message": text, "version": version})
        if mc.get("ok") is not True:
            return self._json(_rpc_refusal(None, "a2a_gate_unavailable"))
        if mc.get("action") == "refuse":
            return self._json(mc["answer"])
        rid = mc.get("id")
        policy = self._access.policy.get()
        row = self._row(getattr(policy, "a2a", ()), agent)
        if isinstance(row, Response):
            return row
        from context_compiler import client_profiles
        try:
            inbound = client_profiles.inbound_agent(row.get("asset_id"), chain[-1] if chain else None)
        except (ValueError, TypeError):
            raise PolicyUnavailable() from None
        if not inbound["allowed"]:
            return _http_error(403, "client_capability_denied")
        delegated = ident.get("delegation") if isinstance(ident,dict) else getattr(ident,"delegation",None)
        depth = int((delegated or {}).get("depth") or 0)
        restriction = client_profiles.capability("agent", row["name"], f"/a2a/{workspace}/{agent}", headers,
            depth=depth,catalog_max_depth=row.get("max_depth") or 3)
        if not restriction["allowed"]:
            return _http_error(403, "client_capability_denied")
        row = {**row,"max_depth":restriction["max_depth"]}
        digest = a2a_store.chain_digest(list(chain))
        if digest is None:
            return _http_error(403, "invalid_chain")
        cred = ident.get("credential_id") if isinstance(ident, dict) else getattr(ident, "credential_id", None)
        req = _Req(row, workspace, principal_id, list(chain), role, cred if isinstance(cred, str) and cred else None,
                   digest, policy.version, trace)
        req.federation_deadline = ident.get("federation_deadline") if isinstance(ident,dict) else None
        req.federation = ((ident.get("federation") if isinstance(ident,dict) else None)
                          or (delegated.get("federation") if isinstance(delegated,dict) else None))
        delegated = ident.get("delegation") if isinstance(ident, dict) else getattr(ident, "delegation", None)
        req.delegated = dict(delegated) if isinstance(delegated, dict) else None
        principals = self._access.principals(list(chain), role)
        req.delegates = self._delegates(req)
        if row.get("status") == "approved":
            try:
                req.probe = self.prober.get(row)
            except AgentUnavailable:
                self._record(req, [{"reason": "agent_unavailable", "outcome": "refused"}])
                return self._json(_rpc_refusal(rid, "agent_unavailable"))
        status = agent_state(row, req.probe)
        access = catalog.agent_decide(policy.snapshot, principals, workspace,
                                      {"asset": row.get("asset_id"), "status": status,
                                       "max_depth": row.get("max_depth") or 3})
        access = self._govern(req, policy.snapshot, access)
        gate = a2a_core.gate(self._state(req, access, status))
        hdrs = {"A2A-Version": version} if version is not None else {}
        if extensions is not None:
            hdrs["A2A-Extensions"] = extensions
        p = gate.prepare(text, hdrs)
        if p.get("ok") is not True:
            return self._json(_rpc_refusal(rid, "a2a_gate_unavailable"))
        self._record(req, p.get("records"))
        if p.get("action") == "answer":
            return self._json(p["answer"])
        method = p.get("method")
        limited = self._rate(req)  # AG21: the caller's rate at this agent, every replica's hits counted (cc-scale)
        if limited is not None:
            self._record(req, [{"reason": "rate_limited", "outcome": "refused"}])
            return Response(429, [("Content-Type", _JSON), ("Retry-After", str(limited))],
                            [json.dumps({"error": "rate_limited"}).encode()])
        linked = self._link_run(req, headers)  # AG22: the caller's run, when it names one
        if linked is not None:
            return linked
        if method == "ListTasks":
            return self._answer(req, gate.list_tasks(
                self._store.list_tasks(workspace, row["agent_id"], principal_id, digest)), rid)
        if method == "GetExtendedAgentCard":
            if req.probe is None:
                return self._json(_rpc_refusal(rid, "agent_unavailable"))
            return self._answer(req, gate.extended_card(req.probe.canonical,
                                                        self._gateway_url(workspace, row["name"])), rid)
        if method in PUSH_METHODS:
            return self._push_methods(req, gate, p, rid)
        if method not in FORWARDED:
            return self._json(_rpc_refusal(rid, "push_not_supported"))
        return self._forwarded(req, gate, p, text, int(access.get("depth") or 0))

    # --- the republished card (AG4, AG16) --------------------------------------------------------------------
    def card(self, ws: Any, agent: Any, ident: Any, base_url: Optional[str] = None, *, trace: Any = None) -> Response:
        """`GET /a2a/<ws>/<agent>/.well-known/agent-card.json` for an authenticated identity (the proxy has checked the
        credential and the Origin): the approved card republished by cc-a2a (`card_republish`: one JSONRPC interface
        at the gateway URL, AQ's bearer scheme, push = upstream's AND the relay's, AQ's delegation extension when the
        agent delegates) over the probe's canonical snapshot, which must still be the approved digest, then signed with
        the install's A2A key (cc-identity `card_sign`, AG16). The gateway URL is `public_url`, else `base_url` (the
        request's own). Never raises. 403 `workspace_mismatch` / `principal_required` / the access reason (the chain
        needs `browse` on the agent asset; recorded, phase `a2a_card`), 404 `unknown_agent`, 503 `agent_quarantined`
        (pending, quarantined, disabled, or a probe that saw another card), `agent_unavailable` (the probe failed),
        `a2a_not_configured` (no usable signing key: an unsigned card is never served), `a2a_policy_unavailable`,
        `upstream_credential_unavailable`, `a2a_store_unavailable`."""
        try:
            return self._card(ws, agent, ident, base_url, trace)
        except PolicyUnavailable:
            return _http_error(503, "a2a_policy_unavailable")
        except CredentialUnavailable:
            return _http_error(503, "upstream_credential_unavailable")
        except StoreUnavailable:
            return _http_error(503, "a2a_store_unavailable")
        except Exception as e:  # noqa: BLE001 - fail closed; the type name only
            logger.warning("a2a card failed: %s", type(e).__name__)
            return _http_error(503, "a2a_not_configured")

    def _card(self, ws: Any, agent: Any, ident: Any, base_url: Optional[str], trace: Any) -> Response:
        try:
            workspace, principal_id, chain, role, _ = _ident_parts(ident)
        except ValueError:
            raise PolicyUnavailable() from None
        if workspace != ws:
            return _http_error(403, "workspace_mismatch")
        if principal_id is None:
            return _http_error(403, "principal_required")
        policy = self._access.policy.get()
        row = self._row(getattr(policy, "a2a", ()), agent)
        if isinstance(row, Response):
            return row
        digest = a2a_store.chain_digest(list(chain))
        if digest is None:
            return _http_error(403, "invalid_chain")
        req = _Req(row, workspace, principal_id, list(chain), role, None, digest, policy.version, trace)
        asset = row.get("asset_id")
        if not isinstance(asset, str):
            return _http_error(404, "unknown_agent")
        principals = self._access.principals(list(chain), role)
        if len(principals) != len(chain):
            raise PolicyUnavailable()  # a link's facts cannot be had: never decided on fewer links
        browse = catalog.asset_decide(policy.snapshot, list(principals), workspace, asset, "browse")
        if browse.get("allowed") is not True:
            reason = browse.get("reason") if isinstance(browse.get("reason"), str) else "no_grant"
            reason = reason if _REASON_RE.fullmatch(reason) else "no_grant"
            self._record(req, [{"reason": reason, "outcome": "refused", "chain_failed": browse.get("chain_failed")}],
                         phase="a2a_card")
            return _http_error(403, reason)
        if row.get("status") != "approved" or not isinstance(row.get("approved_digest"), str):
            self._record(req, [{"reason": "agent_quarantined", "outcome": "refused"}], phase="a2a_card")
            return _http_error(503, "agent_quarantined")
        sk = self.signing
        if sk is None or not getattr(sk, "ready", False):
            return _http_error(503, "a2a_not_configured")
        try:
            req.probe = self.prober.get(row)
        except AgentUnavailable:
            self._record(req, [{"reason": "agent_unavailable", "outcome": "refused"}], phase="a2a_card")
            return _http_error(503, "agent_unavailable")
        if agent_state(row, req.probe) != "approved":
            self._record(req, [{"reason": "agent_quarantined", "outcome": "refused"}], phase="a2a_card")
            return _http_error(503, "agent_quarantined")
        base = self.public_url or (base_url.rstrip("/") if isinstance(base_url, str) and base_url else None)
        if base is None or not a2a_push.public_url_ok(base):
            return _http_error(503, "a2a_not_configured")
        push = self._push is not None and self._push.enabled
        out = a2a_core.handle({"v": 1, "op": "card_republish", "snapshot": req.probe.canonical,
                               "digest": row["approved_digest"], "gateway_url": f"{base}/a2a/{workspace}/{row['name']}",
                               "push_enabled": push, "delegation": self._delegates(req)})
        if out.get("ok") is not True or not isinstance(out.get("card"), dict):
            # digest_mismatch: the probe's snapshot is not the approved card (it moved): never republished
            reason = "agent_quarantined" if out.get("error") == "digest_mismatch" else "a2a_not_configured"
            return _http_error(503, reason)
        signed = idp.card_sign(sk.seed, sk.kid, out["card"])
        if signed is None:
            return _http_error(503, "a2a_not_configured")
        return Response(200, [("Content-Type", _JSON), ("Cache-Control", "no-store")],
                        [json.dumps(signed, separators=(",", ":")).encode("utf-8")])

    # --- state, rate, runs -------------------------------------------------------------------------------------
    def _state(self, req: _Req, access: dict, status: str) -> dict:
        row, probe = req.row, req.probe
        approved = None
        if status == "approved" and probe is not None:
            approved = {"digest": row.get("approved_digest"), "extensions": list(probe.extensions)}
        settings: dict = {}
        if self._settings is not None:
            try:
                settings = dict(self._settings(req.workspace) or {})
            except Exception as e:  # noqa: BLE001 - no settings: the engine's own (a secret blocks)
                logger.warning("a2a settings unavailable: %s", type(e).__name__)
        limits = _limits(row)
        limits.pop("spend_usd", None)  # AG20: the Guard caps the task run (ticket calls, set_root_cap), not the gate
        gate_settings = {"on_secrets": settings.get("on_secrets"), "moderation": settings.get("moderation"),
                         "allow_binary_parts": bool(row.get("allow_binary_parts")),
                         "file_url_hosts": _env_list(FILE_URL_HOSTS_ENV)}
        push = self._push is not None and self._push.enabled
        if push:  # AG24: only when the relay is fully configured (the gate refuses push_enabled without a relay URL)
            gate_settings["push_allowed_hosts"] = list(self._push.allowed_hosts)
            gate_settings["push_relay_url"] = self._push.public_url
        return {"agent": row.get("agent_id"), "workspace": req.workspace, "chain": req.chain, "access": access,
                "status": status, "approved": approved,
                "observed_digest": probe.digest if probe is not None else None, "limits": limits,
                "settings": gate_settings, "push_enabled": push, "delegation": req.delegates,
                "tenant": probe.tenant if probe is not None else None}

    def _delegates(self, req: _Req) -> bool:
        """AG5/AG8: whether the target agent is handed a ticket: its `delegation` is on and it is enabled as a caller
        (its principal is an active `agent` member of this workspace). Raises PolicyUnavailable (503) when the facts
        cannot be had."""
        asset = req.row.get("asset_id")
        if req.row.get("delegation") is not True or not isinstance(asset, str):
            return False
        target = self._access.principals([asset], "viewer")
        return (len(target) == 1 and isinstance(target[0], dict) and target[0].get("kind") == "agent"
                and any(isinstance(m, dict) and m.get("workspace") == req.workspace
                        for m in target[0].get("memberships") or ()))

    def _assertion(self, req: _Req, task: Any) -> Optional[str]:
        """AG9: the `X-CC-Delegation-Assertion` for a `cc_jwt` agent (EdDSA, `aud` the agent id, `task` the gateway
        task id, `sub` / `act` the caller's chain as pairwise ids unless the agent's `subject` is `principal_id`,
        60 s). None when it cannot be made (no signing key, no pairwise key, no task): the caller refuses."""
        sk, pk = self.signing, self._pairwise
        if sk is None or not getattr(sk, "ready", False) or not pk or not isinstance(task, str) or not task:
            return None
        subject = req.row.get("subject") if req.row.get("subject") in a2a_store.SUBJECTS else "pairwise"
        out = idp.assertion(seed=sk.seed, pairwise_key=pk, iss=sk.iss, agent=req.row["agent_id"], task=task,
                            chain=list(req.chain), subject=subject, iat=int(self._clock()), ttl_s=60)
        a = out.get("assertion")
        if out.get("ok") is not True or not isinstance(a, str):
            logger.warning("a2a delegation assertion not made: %s", out.get("error") or out.get("refuse"))
            return None
        self._count("assertions")
        return a

    def _ticket_spec(self, req: _Req, ticket: str) -> dict:
        """The stored form of the ticket handed to the target (AG8): chain = the caller's chain + the agent."""
        asset = req.row["asset_id"]
        recheck: dict = {"asset_id": asset, "max_depth": int(req.row.get("max_depth") or 3),
                         "callers": list(req.chain)}
        lineage = (req.delegated or {}).get("lineage")
        if isinstance(lineage, list) and lineage:
            recheck["lineage"] = [str(x) for x in lineage]  # the presented ticket's own lineage, then that ticket
        return {"chain": [*req.chain, asset], "audience": asset, "epoch": int(req.epoch or 0), "recheck": recheck,
                "ticket": ticket,"federation":req.federation}

    def _ended(self, workspace: str, tasks: Any) -> None:
        for t in tasks or ():
            if not isinstance(t, str):
                continue
            self._count("tickets_ended")
            if self._tickets_ended is not None:
                try:
                    self._tickets_ended(workspace, t)
                except Exception as e:  # noqa: BLE001 - the shared rows are ended; the cache still expires (5 s)
                    logger.warning("a2a ticket cache not dropped: %s", type(e).__name__)

    def _rate(self, req: _Req) -> Optional[int]:
        """Seconds to wait when the caller is over `caller_rpm` at this agent (AG21), else None."""
        if self._windows is None:
            if self._rate_required:
                raise PolicyUnavailable()  # shared mode without the counter book: refused, never uncounted
            return None
        key = hashlib.sha256(f"{req.row['agent_id']}\x00{req.principal_id}".encode()).hexdigest()[:32]
        limit = req.row.get("caller_rpm") if isinstance(req.row.get("caller_rpm"), int) else 60
        try:
            wait = self._windows.hit(RATE_SCOPE, key, int(limit), float(self._clock()))
        except Exception as e:  # noqa: BLE001 - a counter fault refuses (fail closed)
            logger.warning("a2a rate check failed: %s", type(e).__name__)
            return 1
        return None if wait is None else max(1, int(wait))

    def _link_run(self, req: _Req, headers: Any) -> Optional[Response]:
        run = _header(headers, "x-cc-run")
        under = (req.delegated or {}).get("task_run")
        if isinstance(under, str) and _UUID_RE.fullmatch(under):
            req.caller_run = under.lower()  # AG22: under a ticket the parent is the ticket's task run, never a header
            return None
        if run is None:
            return None
        run = run.strip()
        if not _UUID_RE.fullmatch(run):
            return _http_error(400, "invalid_run")
        run = run.lower()
        owner = self._store.run_owners([run]).get(run)
        if owner is None:
            self._count("run_link_unknown")
            return None
        if owner != req.workspace:
            self._record(req, [{"reason": "run_not_in_workspace", "outcome": "refused"}])
            return _http_error(403, "run_not_in_workspace")
        req.caller_run = run
        return None

    def _gateway_url(self, workspace: str, name: str) -> str:
        return f"{self.public_url or 'http://localhost'}/a2a/{workspace}/{name}"

    def _govern(self, req: _Req, snapshot: Any, access: Any) -> Any:
        """Capability governance G1 over an allowing agent decision (the Rust core decides): enforce refuses with
        the governance reason; observe keeps it and records a `would_deny` row. Off (no table): unchanged."""
        if not isinstance(access, dict) or access.get("allowed") is not True:
            return access
        asset = req.row.get("asset_id")
        g = governance.check(snapshot, [asset] if isinstance(asset, str) else [], req.chain, req.credential_id)
        if g.get("on") is not True:
            return access
        if g.get("allowed") is not True:
            return dict(access, allowed=False, reason=str(g.get("reason") or "engine_error"), chain_failed=None)
        if g.get("would_deny"):
            self._record(req, [{"reason": g["would_deny"], "outcome": "would_deny"}])
        return access

    # --- records -------------------------------------------------------------------------------------------------
    def _record(self, req: _Req, records: Any, *, phase: str = "a2a_call") -> None:
        """The gate's (content-free) records as tool-access decision rows (AG29): phase `a2a_call` (`a2a_card` for a
        withheld card), key `a2a__<agent>`, the reason, the chain ids, the caller's run; and the per-minute counts."""
        rows = []
        for r in records or ():
            if not isinstance(r, dict):
                continue
            outcome = r.get("outcome") if r.get("outcome") in ("refused", "would_deny") else "withheld"
            reason = str(r.get("reason") or "-")[:32]
            rows.append({"workspace_id": req.workspace, "principal_id": req.principal_id, "chain": list(req.chain),
                         "phase": phase, "tool": req.key, "asset_id": req.row.get("asset_id"),
                         "outcome": outcome, "reason": reason, "chain_failed": r.get("chain_failed"),
                         "policy_version": req.policy_version, "run_id": req.caller_run})
            with self._lock:
                book = (self.refusals if r.get("outcome") == "refused" else
                        self.would_deny if r.get("outcome") == "would_deny" else self.findings)
                book[reason] = book.get(reason, 0) + 1
        if not rows:
            return
        try:
            self._access.record(req.trace, rows)
            self._access.count(req.workspace, [(r["tool"], r["outcome"]) for r in rows if r["outcome"] != "would_deny"])
        except Exception as e:  # noqa: BLE001 - records never fail a request
            logger.warning("a2a gateway records failed: %s", type(e).__name__)

    def _count_allowed(self, req: _Req, keys: Any) -> None:
        try:
            self._access.count(req.workspace, [(k, "allowed") for k in keys or () if isinstance(k, str)])
        except Exception as e:  # noqa: BLE001
            logger.warning("a2a gateway count failed: %s", type(e).__name__)

    # --- answers -------------------------------------------------------------------------------------------------
    @staticmethod
    def _json(text: str, status: int = 200) -> Response:
        return Response(status, [("Content-Type", _JSON)], [text.encode("utf-8")])

    def _answer(self, req: _Req, a: dict, rid: Any) -> Response:
        if a.get("ok") is not True:
            return self._json(_rpc_refusal(rid, "a2a_gate_unavailable"))
        self._record(req, a.get("records"))
        return self._json(a["answer"])

    # --- forwarded methods ---------------------------------------------------------------------------------------
    def _lookups(self, req: _Req, need: dict) -> dict:
        ids = list(dict.fromkeys([*(need.get("tasks") or ()), *(need.get("refs") or ())]))
        tasks = self._store.find_tasks(req.workspace, ids) if ids else {}
        # A task whose first answer was never mapped has no upstream id to address: it reads as a missing one.
        tasks = {t: (r if isinstance(r, dict) and isinstance(r.get("upstream_id"), str) else None)
                 for t, r in tasks.items()}
        ctx_ids = list(need.get("contexts") or ())
        contexts = self._store.find_contexts(req.workspace, ctx_ids) if ctx_ids else {}
        return {"tasks": tasks, "contexts": contexts}

    def _counters(self, req: _Req, p: dict, lookups: dict, size: int) -> Optional[dict]:
        """The task's counters after this message (AG19), for a send on the caller's own task only: another caller's
        id (cc-a2a's binding check says) never touches that task, whose budget is not the caller's to spend."""
        tasks = (p.get("need") or {}).get("tasks") or []
        if p.get("method") not in SENDS or p.get("new_task") or len(tasks) != 1:
            return None
        row = lookups["tasks"].get(tasks[0])
        if row is None:
            return None
        own = a2a_core.handle({"v": 1, "op": "id_check", "caller": req.binding,
                               "items": [{"kind": "task", "id": tasks[0], "row": row["binding"]}]})
        if own.get("ok") is not True or own.get("found") is not True:
            return None
        f = self._store.touch(req.workspace, tasks[0], messages=1, byte_count=size)
        return None if f is None else {"messages": f["messages"], "bytes": f["bytes"], "age_s": f["age_s"]}

    def _forwarded(self, req: _Req, gate: Any, p: dict, text: str, depth: int) -> Response:
        rid, method = p.get("id"), p.get("method")
        need = p.get("need") or {}
        size = len(text.encode("utf-8"))
        minted = None
        if method in SENDS and req.delegates:
            minted = idp.ticket_new()
            if minted.get("ok") is not True or not isinstance(minted.get("ticket"), str):
                self._record(req, [{"reason": "delegation_unavailable", "outcome": "refused"}])
                return self._json(_rpc_refusal(rid, "delegation_unavailable"))
            req.epoch = self._store.epoch()  # read before the decision: a withdrawal after it re-checks the ticket
        lookups = self._lookups(req, need)
        lookups["ticket"] = minted["ticket"] if minted is not None else None
        d = gate.decide(lookups, self._counters(req, p, lookups, size))
        if d.get("ok") is not True:
            return self._json(_rpc_refusal(rid, "a2a_gate_unavailable"))
        new_task = p.get("new_task") if isinstance(p.get("new_task"), str) and method in SENDS else None
        if d.get("action") == "packages":
            d = self._packages(req, gate, d, new_task)
            if d.get("ok") is not True:
                return self._json(_rpc_refusal(rid, "handoff_blocked"))
        self._record(req, d.get("records"))
        if d.get("action") != "forward":
            if isinstance(d.get("cancel"), dict):
                self._budget_stop(req, d["cancel"])
            tasks, reason = need.get("tasks") or [], _reason_of(d.get("answer"))
            if method in SENDS and len(tasks) == 1 and reason and lookups["tasks"].get(tasks[0]) is not None:
                try:  # the last refusal on the caller's own task (AG29); another caller's is never touched
                    if a2a_core.handle({"v": 1, "op": "id_check", "caller": req.binding, "items": [
                            {"kind": "task", "id": tasks[0], "row": lookups["tasks"][tasks[0]]["binding"]}]}
                    ).get("found") is True:
                        self._store.touch(req.workspace, tasks[0], refusal=reason)
                except (StoreUnavailable, a2a_store.A2aStoreError):
                    pass
            return self._json(d["answer"])
        task_context = (need.get("contexts") or [None])[0]
        task = new_task or (d.get("task") if isinstance(d.get("task"), str) else None)
        push = d.get("push") if isinstance(d.get("push"), dict) else None
        sealed = None
        if push is not None:  # AG24: the caller's credential is encrypted before anything is stored or forwarded
            sealed = self._seal_push(push)
            if sealed is False:
                self._record(req, [{"reason": "push_unavailable", "outcome": "refused"}])
                return self._json(_push_refusal(rid, "push_unavailable"))
        assertion = None
        if req.row.get("forward_identity") == "cc_jwt":
            # AG9: never forwarded without the assertion; it is made before anything is stored
            assertion = self._assertion(req, task)
            if assertion is None:
                self._record(req, [{"reason": "delegation_unavailable", "outcome": "refused"}])
                return self._json(_rpc_refusal(rid, "delegation_unavailable"))
        ticket = self._ticket_spec(req, minted["ticket"]) if minted is not None else None
        self._count_allowed(req, d.get("allowed"))
        if new_task is not None:
            try:
                req.task_run = self._store.create_task(
                    workspace_id=req.workspace, task_id=new_task, agent_id=req.row["agent_id"],
                    origin_principal=req.principal_id, chain=req.chain, chain_digest=req.digest,
                    depth=max(0, min(8, depth)), limits=_limits(req.row),
                    open_limit=int(req.row.get("caller_open_tasks") or 8), context_id=task_context,
                    run_parent=req.caller_run, credential=req.credential_id, first_bytes=size, ticket=ticket)
            except a2a_store.TooManyOpenTasks:
                self._record(req, [{"reason": "too_many_open_tasks", "outcome": "refused"}])
                return self._json(_rpc_refusal(rid, "too_many_open_tasks"))
            except a2a_store.A2aStoreError:
                self._record(req, [{"reason": "a2a_store_refused", "outcome": "refused"}])
                return self._json(_rpc_refusal(rid, "a2a_store_refused"))
        elif ticket is not None:
            try:  # the caller's own task (the gate's binding check passed): its ticket for this message
                self._store.issue_ticket(workspace_id=req.workspace, task_id=task, **ticket)
            except a2a_store.A2aStoreError:
                self._record(req, [{"reason": "task_closed", "outcome": "refused"}])
                return self._json(_rpc_refusal(rid, "task_closed"))
        if ticket is not None:
            self._count("tickets_issued")
        if push is not None:
            stored = self._save_push(req, push, sealed, task)
            if stored is not None:
                self._unanswered(req, new_task, stored)
                self._record(req, [{"reason": stored, "outcome": "refused"}])
                return self._json(_push_refusal(rid, stored))
        if method == "CancelTask" and isinstance(task, str):
            # AG8: a cancel ends the task's tickets before it is sent (the agent loses the caller's authority now)
            self._store.end_tickets(req.workspace, task)
            self._ended(req.workspace, [task])
        return self._send(req, gate, d, rid, method, new_task, task_context, assertion)

    # --- push-notification configs (AG24) ----------------------------------------------------------------------
    def _seal_push(self, push: dict) -> Any:
        """The vault-encrypted credential blob of a config the gate produced (None: nothing to encrypt); False when
        push is not usable or the vault cannot encrypt (the config is refused)."""
        if self._push is None or not self._push.enabled:
            return False
        store = push.get("store") if isinstance(push.get("store"), dict) else {}
        try:
            return self._push.seal(store.get("authentication"), store.get("token"))
        except a2a_push.PushUnavailable:
            return False

    def _save_push(self, req: _Req, push: dict, sealed: Optional[bytes], task: Any) -> Optional[str]:
        """Store the config (the caller's credential only as `sealed`, the AQ token as a hash). None when stored, else
        the fixed refusal reason."""
        st = push.get("store") if isinstance(push.get("store"), dict) else {}
        auth = st.get("authentication") if isinstance(st.get("authentication"), dict) else None
        try:
            self._store.create_push_config(
                config_id=st.get("config_id"), workspace_id=req.workspace, task_id=task, agent_id=req.row["agent_id"],
                origin_principal=req.principal_id, digest=req.digest, url=st.get("url"),
                token_digest=st.get("cc_token_hash"), auth_scheme=auth.get("scheme") if auth else None,
                auth_credential=sealed, chain=list(req.chain))
        except a2a_store.A2aStoreError:
            return "push_config_refused"
        except StoreUnavailable:
            return "a2a_store_unavailable"
        return None

    def _push_methods(self, req: _Req, gate: Any, p: dict, rid: Any) -> Response:
        """The four push-config methods: Get and List are answered from the caller's own rows, Create and Delete are
        mirrored upstream with AQ's relay URL and token (the gate builds both messages). The caller's credential is
        encrypted before the row is written and is never echoed."""
        need = p.get("need") or {}
        lookups = self._lookups(req, need)
        task_ids = [t for t in need.get("tasks") or () if isinstance(t, str)]
        configs = (self._store.find_push_configs(req.workspace, task_ids, req.principal_id, req.digest)
                   if task_ids else [])
        a = gate.push_config({"tasks": lookups["tasks"], "configs": configs})
        if a.get("ok") is not True:
            return self._json(_rpc_refusal(rid, "a2a_gate_unavailable"))
        self._record(req, a.get("records"))
        if a.get("action") != "forward":
            return self._json(a["answer"])
        if req.probe is None:
            return self._json(_rpc_refusal(rid, "agent_unavailable"))
        method, st = p.get("method"), a.get("store")
        created = method == "CreateTaskPushNotificationConfig" and isinstance(st, dict)
        if created:
            sealed = self._seal_push({"store": st})
            if sealed is False:
                self._record(req, [{"reason": "push_unavailable", "outcome": "refused"}])
                return self._json(_push_refusal(rid, "push_unavailable"))
            task = (need.get("tasks") or [None])[0]
            stored = self._save_push(req, {"store": st}, sealed, task)
            if stored is not None:
                self._record(req, [{"reason": stored, "outcome": "refused"}])
                return self._json(_push_refusal(rid, stored))
        self._count_allowed(req, a.get("allowed"))
        text = self._unary(req, a)
        failed = text is None or _is_error(text)
        out = None
        if text is not None:
            g = gate.server(text)
            if g.get("ok") is True:
                self._record(req, g.get("records"))
                out = g.get("message")
                failed = failed or _is_error(out)
        if created and failed:  # nothing was created upstream: the row goes
            self._drop_push(req, st.get("config_id"))
        elif not failed and method == "DeleteTaskPushNotificationConfig" and isinstance(st, dict):
            self._drop_push(req, st.get("delete"))
        if out is None:
            return self._json(_rpc_refusal(rid, "upstream_unavailable"), 502)
        return self._json(out)

    def _drop_push(self, req: _Req, config_id: Any) -> None:
        if not isinstance(config_id, str):
            return
        try:
            self._store.delete_push_config(req.workspace, config_id, req.principal_id, req.digest)
        except (StoreUnavailable, a2a_store.A2aStoreError) as e:
            logger.warning("a2a push config not removed: %s", type(e).__name__)

    def _unary(self, req: _Req, d: dict) -> Optional[str]:
        """One unary JSON-RPC call to the agent for a gate-built message; the answer text, or None."""
        up = self._upstream({**req.row, "endpoint": req.probe.endpoint})
        try:
            r = up.rpc(d["message"].encode("utf-8"), extensions=(d.get("headers") or {}).get("A2A-Extensions"),
                       deadline=min(time.monotonic() + self._forward_timeout,req.federation_deadline or float("inf")))
        except (UpstreamUnavailable, CredentialUnavailable):
            return None
        try:
            if r.status != 200 or r.content_type != _JSON:
                return None
            return r.body(MAX_UPSTREAM_MESSAGE).decode("utf-8")
        except (UpstreamUnavailable, UnicodeDecodeError):
            return None
        finally:
            r.close()

    def handle_push(self, config_id: Any, headers: Any, body: Any) -> Response:
        """`POST /a2a-push/<config id>` (the remote agent's webhook): see `a2a_push.PushRelay.handle_webhook`."""
        if self._push is None:
            return _http_error(404, "a2a_push_disabled")
        return self._push.handle_webhook(config_id, headers, body)

    def push_access(self, d: dict) -> tuple:
        """Whether a stored push config may still be delivered (AG24, C3 R4 Task 9): the agent is still approved (and
        not quarantined on this replica), the stored chain is the one the config was bound to (its digest), and EVERY
        hop of that chain plus the agent is decided again on current facts (cc-catalog contract 7 `chain_decide`):
        a hop that lost access withholds the delivery. -> `(req, access, None)` when it may be delivered, else
        `(req | None, None, reason)`. Raises PolicyUnavailable (the facts or the snapshot cannot be had)."""
        workspace, origin = d.get("workspace_id"), d.get("origin_principal")
        policy = self._access.policy.get()
        row = next((r for r in getattr(policy, "a2a", ()) if isinstance(r, dict)
                    and r.get("agent_id") == d.get("agent_id")), None)
        if row is None or not isinstance(row.get("asset_id"), str):
            return None, None, "push_agent_gone"
        chain = d.get("chain")
        digest = a2a_store.chain_digest(list(chain)) if isinstance(chain, list) and chain else None
        if digest is None or chain[0] != origin or digest != d.get("chain_digest") or not isinstance(workspace, str):
            # a config without its chain (stored before Task 9) or one that does not match its binding: never sent
            return None, None, "push_chain_unknown"
        req = _Req(row, workspace, origin, list(chain), DEFAULT_ROLE, None, digest, policy.version, None)
        status = agent_state(row, self.prober.cached(row))
        if status != "approved" or not isinstance(row.get("approved_digest"), str):
            return req, None, "agent_quarantined" if status == "quarantined" else "agent_unavailable"
        asset = row["asset_id"]
        principals = list(self._access.principals(list(chain), DEFAULT_ROLE))
        if len(principals) != len(chain):
            return req, None, "push_access_withdrawn"
        agents_by_asset = {r.get("asset_id"): r for r in getattr(policy, "a2a", ()) if isinstance(r, dict)}
        states: list = []
        for i, p in enumerate(principals):
            a = agents_by_asset.get(chain[i]) if i > 0 and isinstance(p, dict) and p.get("kind") == "agent" else None
            states.append(None if a is None else {"status": agent_state(a, None), "max_depth": a.get("max_depth") or 3})
        # the audience: the target agent (its own grants are not a hop; it is only called)
        principals.append(catalog.principal2(asset, DEFAULT_ROLE, "agent"))
        states.append({"status": status, "max_depth": row.get("max_depth") or 3})
        access = catalog.chain_decide(policy.snapshot, principals, workspace, states)
        if access.get("allowed") is not True:
            return req, None, "push_access_withdrawn"
        # the gate takes the agent_decide answer shape (contract 7): the hop index is chain_decide's own
        return req, {k: v for k, v in access.items() if k != "hop"}, None

    def _push_refused(self, req: Optional[_Req], records: list) -> None:
        if req is not None:
            self._record(req, records)
            return
        with self._lock:
            for r in records:
                self.refusals[r["reason"]] = self.refusals.get(r["reason"], 0) + 1

    def push_recheck(self, config_id: Any) -> Optional[str]:
        """The relay asks before every delivery attempt (a retry can come 21 s after the webhook): the config's current
        row and `push_access` again. None: deliver; a fixed reason: the delivery is dropped (and recorded). Raises when
        the store or the policy cannot be had (the relay then retries; it never delivers unchecked)."""
        d = self._store.push_delivery(config_id) if isinstance(config_id, str) else None
        if not isinstance(d, dict):
            self._push_refused(None, [{"reason": "push_config_gone", "outcome": "refused"}])
            return "push_config_gone"
        req, _, reason = self.push_access(d)
        if reason is not None:
            self._push_refused(req, [{"reason": reason, "outcome": "refused"}])
        return reason

    def push_filter(self, d: dict, payload: dict) -> list:
        """A webhook payload of a stored config through the gate (AG24, AG26): ids mapped to the gateway's, AQ metadata
        stripped, secrets redacted or blocked, moderation applied. -> the JSON texts to deliver to the caller (empty:
        withheld). Every hop of the stored chain must still hold (`push_access`); the gate sees a synthetic
        `SubscribeToTask` of the config's task so that its id mapping and reply filter are the ones every answer goes
        through. With the workspace's `on_secrets` at `block`, a payload in which the reply guard found a secret is
        dropped whole (recorded `push_secret_blocked`), never delivered with a marker; `redact` still redacts. Raises
        PolicyUnavailable / StoreUnavailable (the webhook answers 503)."""
        workspace, task = d["workspace_id"], d["task_id"]
        req, access, reason = self.push_access(d)
        if reason is not None:
            self._push_refused(req, [{"reason": reason, "outcome": "refused"}])
            return []
        row = req.row
        real = self._store.find_tasks(workspace, [task]).get(task)
        if not isinstance(real, dict) or not isinstance(real.get("upstream_id"), str):
            return []
        b = real.get("binding") or {}
        if (b.get("origin") != req.principal_id or b.get("chain_digest") != req.digest
                or b.get("agent") != d["agent_id"] or b.get("workspace") != workspace):
            return []
        mine = {**real, "state": None, "expired": False}
        state = self._state(req, access, "approved")
        state["approved"] = {"digest": row["approved_digest"], "extensions": []}
        state["observed_digest"] = None
        state["delegation"] = False
        block = state["settings"].get("on_secrets") == "block"
        gate = a2a_core.gate(state)
        rpc = json.dumps({"jsonrpc": "2.0", "id": "push", "method": "SubscribeToTask", "params": {"id": task}})
        p = gate.prepare(rpc, {"A2A-Version": A2A_VERSION})
        if p.get("ok") is not True or p.get("action") != "lookup":
            return []
        dec = gate.decide({"tasks": {task: mine}, "contexts": {}}, None)
        if dec.get("ok") is not True or dec.get("action") != "forward":
            return []
        a = gate.event(json.dumps({"jsonrpc": "2.0", "id": "cc-a2a-1", "result": payload}))
        if a.get("ok") is not True:
            return []
        fin = gate.finish()
        records = [*(a.get("records") or ()), *((fin.get("records") or ()) if fin.get("ok") is True else ())]
        self._states(req, a.get("states"))
        if block and any(isinstance(r, dict) and r.get("reason") in _SECRET_FINDINGS for r in records):
            # on_secrets=block: a secret in a webhook is not delivered at all (the gate's marker is not enough)
            self._record(req, [*records, {"reason": "push_secret_blocked", "outcome": "refused"}])
            return []
        self._record(req, records)
        if fin.get("ok") is not True:
            return []
        out = []
        for text in [*(a.get("before") or ()), a.get("data")]:
            result = self._unwrap(text)
            if result is not None:
                out.append(result)
        out.extend(r for r in (self._unwrap(t) for t in fin.get("events") or ()) if r is not None)
        return out

    @staticmethod
    def _unwrap(text: Any) -> Optional[str]:
        """The `result` of a gate envelope as JSON text; None for a refusal, a drop or anything unreadable."""
        if not isinstance(text, str):
            return None
        try:
            m = json.loads(text)
        except ValueError:
            return None
        r = m.get("result") if isinstance(m, dict) else None
        return json.dumps(r, separators=(",", ":")) if isinstance(r, dict) else None

    def _budget_stop(self, req: _Req, cancel: dict) -> None:
        """AG19: an exhausted budget ends the task (once across replicas: a compare-and-set on the row) and sends
        CancelTask upstream once, best effort. The ticket ends with the task (Task 7)."""
        tid, up = cancel.get("task"), cancel.get("upstream_id")
        try:
            ended = self._store.end_task(req.workspace, tid, "TASK_STATE_CANCELED", "task_budget_exhausted")
        except (StoreUnavailable, a2a_store.A2aStoreError):
            return
        self._ended(req.workspace, [tid])  # the task's tickets ended with it (same transaction)
        if not ended or not isinstance(up, str) or req.probe is None:
            return
        extra = None
        if req.row.get("forward_identity") == "cc_jwt":
            a = self._assertion(req, tid)
            if a is None:
                return  # AG9: never sent without the assertion; the task is over at the gateway either way
            extra = {"X-CC-Delegation-Assertion": a}
        self._count("cancels")
        params: dict = {"id": up}
        if req.probe.tenant:
            params["tenant"] = req.probe.tenant
        body = json.dumps({"jsonrpc": "2.0", "id": _CANCEL_ID, "method": "CancelTask", "params": params}).encode()
        try:
            self._upstream({**req.row, "endpoint": req.probe.endpoint}).rpc(
                body, extra=extra, deadline=time.monotonic() + CANCEL_TIMEOUT_S).close()
        except (UpstreamUnavailable, CredentialUnavailable):
            pass  # best effort: the task is over at the gateway either way

    # --- packages (AG25) -----------------------------------------------------------------------------------------
    def _packages(self, req: _Req, gate: Any, d: dict, new_task: Optional[str]) -> dict:
        """The host's checklist for each governed package `decide` reported (see cc_a2a::gate): the target agent
        must read the package's source namespace (cc-catalog contract 7 `namespace_read_for`), then the governor
        imports it (MAC, expiry, recipients incl. the target agent's id, policy, redaction, blocked set) with the
        shared single-use replay check, recording the decision with the task id; one result per part."""
        task = new_task or (d.get("task") if isinstance(d.get("task"), str) else None)
        recipient = req.row.get("asset_id")
        try:
            target = self._access.principals([recipient], "viewer") if isinstance(recipient, str) else []
        except PolicyUnavailable:
            target = []
        results = [self._one_package(req, pkg.get("json"), pkg.get("part"), recipient, target, task)
                   for pkg in d.get("packages") or () if isinstance(pkg, dict)]
        return gate.apply_packages(results)

    def _one_package(self, req: _Req, text: Any, part: Any, recipient: Any, target: list,
                     task: Optional[str]) -> dict:
        def block(reason: str) -> dict:
            return {"part": part, "verdict": "block", "items": [], "reason": reason}
        try:
            obj = _strict_json(text)
        except (TypeError, ValueError, RecursionError):
            return block("malformed_package")
        project = obj.get("project") if isinstance(obj, dict) else None
        if not isinstance(project, str) or not project or not isinstance(recipient, str) or len(target) != 1:
            return block("malformed_package")
        snap = self._access.policy.get().snapshot
        if catalog.namespace_read_for(snap, target[0], req.workspace, project).get("allowed") is not True:
            return block("namespace_not_granted")
        gov = None
        if self._handoff is not None:
            try:
                gov = self._handoff(project)
            except Exception as e:  # noqa: BLE001 - no governor: blocked
                logger.warning("a2a handoff governor unavailable: %s", type(e).__name__)
        if gov is None:
            return block("handoff_unavailable")
        decision = gov.import_package(text, recipient, annotate={"a2a_task": task} if task else None)
        verdict = decision.get("verdict")
        if verdict not in ("allow", "redact"):
            return block("handoff_blocked")
        items = [{"content": it["content"]} for it in decision.get("items") or ()
                 if isinstance(it, dict) and isinstance(it.get("content"), str)]
        return {"part": part, "verdict": verdict, "items": items}

    # --- upstream call and relay -----------------------------------------------------------------------------
    def _send(self, req: _Req, gate: Any, d: dict, rid: Any, method: str, new_task: Optional[str],
              task_context: Optional[str], assertion: Optional[str] = None) -> Response:
        if req.probe is None:
            self._unanswered(req, new_task)
            return self._json(_rpc_refusal(rid, "agent_unavailable"))
        up = self._upstream({**req.row, "endpoint": req.probe.endpoint})
        stream = method in STREAMED
        extra = {"X-CC-Delegation-Assertion": assertion} if assertion is not None else None
        try:
            r = up.rpc(d["message"].encode("utf-8"), extensions=(d.get("headers") or {}).get("A2A-Extensions"),
                       extra=extra, deadline=min(time.monotonic() + self._forward_timeout,req.federation_deadline or float("inf")), stream=stream)
        except UpstreamUnavailable:
            self._unanswered(req, new_task)
            return self._json(_rpc_refusal(rid, "upstream_unavailable"), 502)
        except BaseException:
            self._unanswered(req, new_task)
            raise
        if r.status != 200 or r.content_type not in (_JSON, _SSE) or (r.content_type == _SSE and not stream):
            r.close()
            self._unanswered(req, new_task)
            return self._json(_rpc_refusal(rid, "upstream_unavailable"), 502)
        if r.content_type == _SSE:
            resp = Response(200, [("Content-Type", _SSE), ("Cache-Control", "no-cache")],
                            self._relay(req, gate, r, rid, new_task, task_context, new_task or d.get("task")))
            resp._on_close.append(r.close)
            resp._on_abort.append(r.abort)
            return resp
        try:
            text = r.body(MAX_UPSTREAM_MESSAGE).decode("utf-8")
        except (UpstreamUnavailable, UnicodeDecodeError):
            self._unanswered(req, new_task)
            return self._json(_rpc_refusal(rid, "upstream_unavailable"), 502)
        finally:
            r.close()
        a = gate.server(text)
        if a.get("ok") is not True:
            self._unanswered(req, new_task)
            return self._json(_rpc_refusal(rid, "a2a_gate_unavailable"))
        self._record(req, a.get("records"))
        created = a.get("created") or []
        settle = getattr(self._store, "settle", None)
        if settle is not None:
            # AG18 + AG27 + AG19 in one transaction: the mappings, the states, the bytes, before the answer is relayed
            states = [s for s in a.get("states") or () if isinstance(s, dict) and isinstance(s.get("task"), str)
                      and isinstance(s.get("state"), str)]
            try:
                ended = settle(workspace=req.workspace, agent_id=req.row["agent_id"], origin=req.principal_id,
                               digest=req.digest, created=list(created), new_task=new_task, task_context=task_context,
                               states=states, task=new_task or d.get("task"), byte_count=len(text))
            except StoreUnavailable:
                ended = None
            if ended is None:
                self._record(req, [{"reason": "upstream_id_conflict", "outcome": "refused"}])
                self._unanswered(req, new_task, "upstream_id_conflict")
                return self._json(_rpc_refusal(rid, "upstream_id_conflict"))
            self._ended(req.workspace, ended)
            if new_task is not None and not any(c.get("kind") == "task" for c in created if isinstance(c, dict)):
                if _is_error(a.get("message")):
                    self._unanswered(req, new_task, _reason_of(a["message"]))
                else:
                    self._unanswered(req, new_task, state="TASK_STATE_COMPLETED")
            return self._json(a["message"])
        # AG18: every mapping is stored before the answer is relayed; a refused mapping is never relayed.
        if not self._bind(req, created, new_task, task_context):
            self._record(req, [{"reason": "upstream_id_conflict", "outcome": "refused"}])
            self._unanswered(req, new_task, "upstream_id_conflict")
            return self._json(_rpc_refusal(rid, "upstream_id_conflict"))
        self._states(req, a.get("states"))
        if new_task is not None and not any(c.get("kind") == "task" for c in created if isinstance(c, dict)):
            # A send answered with a message (or an error): the row never became an upstream task.
            if _is_error(a.get("message")):
                self._unanswered(req, new_task, _reason_of(a["message"]))
            else:
                self._unanswered(req, new_task, state="TASK_STATE_COMPLETED")
        self._bytes(req, new_task or d.get("task"), len(text))
        return self._json(a["message"])

    def _bind(self, req: _Req, created: list, new_task: Optional[str], task_context: Optional[str]) -> bool:
        if not created:
            return True
        try:
            return self._store.bind(workspace=req.workspace, agent_id=req.row["agent_id"], origin=req.principal_id,
                                    digest=req.digest, created=list(created), new_task=new_task,
                                    task_context=task_context)
        except StoreUnavailable:
            return False

    def _states(self, req: _Req, states: Any) -> None:
        """The task states the answer showed (AG27): ids and states only; a terminal state ends the task."""
        rows = [s for s in states or () if isinstance(s, dict) and isinstance(s.get("task"), str)
                and isinstance(s.get("state"), str)]
        if not rows:
            return
        try:
            self._ended(req.workspace, self._store.states(req.workspace, rows))
        except (StoreUnavailable, a2a_store.A2aStoreError) as e:
            logger.warning("a2a task state not recorded: %s", type(e).__name__)

    def _bytes(self, req: _Req, task: Any, n: int) -> None:
        if not isinstance(task, str) or n <= 0:
            return
        try:
            self._store.touch(req.workspace, task, byte_count=int(n))
        except (StoreUnavailable, a2a_store.A2aStoreError) as e:
            logger.warning("a2a task bytes not recorded: %s", type(e).__name__)

    def _unanswered(self, req: _Req, new_task: Optional[str], refusal: Optional[str] = None, *,
                    state: str = "TASK_STATE_FAILED") -> None:
        """A new task whose first answer was refused, named no task or never came is over (it has no upstream id
        to address, and it no longer counts as open)."""
        if new_task is None or req.task_run is None:
            return
        try:
            self._store.end_task(req.workspace, new_task, state, refusal)
        except (StoreUnavailable, a2a_store.A2aStoreError):
            return
        self._ended(req.workspace, [new_task])

    def _stream_check(self, req: _Req) -> Optional[str]:
        """Whether an open stream may go on (AG14, Task 9): the agent's current row in the policy snapshot (no query
        while nothing was invalidated) and this replica's last probe must still say `approved` with the digest the
        stream started under. -> None, or the fixed reason that ends the stream (`agent_quarantined`,
        `agent_disabled`, `agent_pending`, `unknown_agent`, `a2a_policy_unavailable`: fail closed)."""
        try:
            policy = self._access.policy.get()
        except PolicyUnavailable:
            return "a2a_policy_unavailable"
        row = next((r for r in getattr(policy, "a2a", ()) if isinstance(r, dict)
                    and r.get("agent_id") == req.row.get("agent_id")), None)
        if row is None:
            return "unknown_agent"
        status = agent_state(row, self.prober.cached(row))
        if status == "approved" and row.get("approved_digest") == req.row.get("approved_digest"):
            return None
        return {"disabled": "agent_disabled", "pending": "agent_pending"}.get(status, "agent_quarantined")

    def _relay(self, req: _Req, gate: Any, r: A2aResponse, rid: Any, new_task: Optional[str],
               task_context: Optional[str], task: Any) -> Iterator[bytes]:
        """Relay an SSE stream event by event through the gate's stream scanner (AG26: carry windows per artifact).
        Each event's mappings are stored before it is relayed; a refused event, a refused mapping or a gate error
        is relayed as a JSON-RPC error and ends the stream (the gate drops that event's mappings, so nothing of it
        is stored)."""
        total, any_task, ok = 0, False, True
        started = time.monotonic()
        try:
            for data in r.events():
                total += len(data)
                if time.monotonic() - started > STREAM_MAX_S:
                    ok = False
                    yield _sse_frame(None, _rpc_refusal(rid, "stream_too_long"))
                    return
                a = gate.event(data)
                if a.get("ok") is not True:
                    ok = False
                    yield _sse_frame(None, _rpc_refusal(rid, "a2a_gate_unavailable"))
                    return
                self._record(req, a.get("records"))
                created = a.get("created") or []
                if not self._bind(req, created, new_task, task_context):
                    ok = False
                    self._record(req, [{"reason": "upstream_id_conflict", "outcome": "refused"}])
                    yield _sse_frame(None, _rpc_refusal(rid, "upstream_id_conflict"))
                    return
                any_task = any_task or any(isinstance(c, dict) and c.get("kind") == "task" for c in created)
                self._states(req, a.get("states"))
                for before in a.get("before") or ():
                    yield _sse_frame(None, before)
                out = a.get("data")
                if a.get("action") == "pass" and isinstance(out, str):
                    yield _sse_frame(None, out)
                    if _is_error(out):
                        ok = False
                        return
                gone = self._stream_check(req)  # AG14: a quarantine landing while the stream is open ends it here
                if gone is not None:
                    ok = False
                    self._record(req, [{"reason": gone, "outcome": "refused"}])
                    yield _sse_frame(None, _rpc_refusal(rid, gone))
                    return
            fin = gate.finish()
            if fin.get("ok") is True:
                self._record(req, fin.get("records"))
                for e in fin.get("events") or ():
                    yield _sse_frame(None, e)
        except UpstreamUnavailable:
            ok = False
        finally:
            r.close()
            if not ok:
                self._count("streams_aborted")
            if not any_task:
                self._unanswered(req, new_task, None if ok else "stream_aborted",
                                 state="TASK_STATE_COMPLETED" if ok else "TASK_STATE_FAILED")
            self._bytes(req, task, total)
