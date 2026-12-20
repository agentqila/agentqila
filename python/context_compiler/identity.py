"""Who is calling: credential resolvers for the proxy's identify step (spec 6.1-6.4).

I/O only; every decision is cc-catalog's (context_compiler.catalog): `token_parse` reads the token id,
`token_check` decides allowed / refused from the facts read here, `FailureLimiter` counts failures per key (the
client address, or per credential behind a trusted proxy that names none; shared across replicas through the cc_scale
window book in shared mode: `SharedFailureLimiter`, `limit_key`, CC_TRUSTED_PROXIES).

`WorkspaceTokenResolver` resolves a `ccwt_` workspace access token to an `Identity` or a `Refusal`. It caches each
known token id's facts for at most 60 s, and only while its `AuthListener` (one `LISTEN cc_auth` connection with a
2 s keepalive) is healthy: every write that can withdraw access bumps `cc_auth_meta.epoch` and notifies `cc_auth`
in the same transaction, the listener clears the cache, then writes the epoch to this replica's
`cc_dataplane_replicas` row, which `wait_for_ack` reads. A replica whose listener has not completed a keepalive in
the last 5 s looks up every request. A token is never logged, stored or echoed: only its id (or prefix) is kept.

C3 R4 (AG8, Task 7): `DelegationResolver` admits a delegation ticket (`X-CC-Delegation: cca2a_...`) presented with the
audience agent's own credential and answers the ticket's chain (see its docs). A ticket value is never logged, stored
or echoed either (only its SHA-256 is stored, by the A2A gateway)."""
from __future__ import annotations

import hashlib
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol, Union

from context_compiler import catalog, workspace_store
from context_compiler.scale import SNAPSHOT_CHANNEL

logger = logging.getLogger(__name__)

CC_HEADERS = ("x-api-key", "authorization", "x-cc-token")
SCOPE_HEADERS = ("x-cc-project", "x-cc-conversation")  # C3 v3: read by the proxy, never forwarded
#: C3 R3 gateways (G10, G13, G15): the forwarded identity headers an inbound gateway may carry (the person's own AQ
#: token, the LiteLLM hook's signed assertion) and the relay hop marker. Read only by the inbound gateway path, never
#: forwarded, and never counted by `presented_tokens` (a user token there is not a second credential of the caller).
FORWARDED_IDENTITY_HEADERS = ("x-cc-user-token", "x-cc-assertion", "x-cc-hop")
#: C3 R3 gateways (I2c): LiteLLM's call id, sent by the LiteLLM hook so an inbound request matches its spend-log row by
#: call id. Recorded (validated: GATEWAY_CALL_ID) only on the inbound gateway path; never forwarded.
GATEWAY_CALL_ID_HEADER = "x-cc-gateway-call-id"
#: C3 R4 (AG8, AG9): the delegation ticket an agent presents with its own credential, and the delegation assertion AQ
#: sends only to an upstream agent. Read only by the identify step (the ticket) and never forwarded: both are stripped
#: from every forwarded request, and so is any header whose value carries a ticket.
DELEGATION_HEADER = "x-cc-delegation"
DELEGATION_ASSERTION_HEADER = "x-cc-delegation-assertion"
TICKET_PREFIX = "cca2a_"
GATEWAY_CALL_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
TOKEN_PREFIX = "ccwt_"
AUTH_CHANNEL = "cc_auth"
CREDENTIAL_KIND = "workspace_token"
#: The dashboard role a token principal acts with when the host gives no `role_of` (least privilege).
DEFAULT_ROLE = "viewer"
#: Seconds a request waits for a pooled connection before answering 503 attribution_unavailable.
LOOKUP_POOL_TIMEOUT_S = 2.0
#: Credential failures (fed to the failure limiter); every other refusal is not the caller's fault.
CREDENTIAL_FAILURES = frozenset({"invalid_credential", "token_revoked", "token_expired", "principal_disabled",
                                 "workspace_archived", "not_a_member", "ambiguous_credential"})
_REASONS = {"not_member": "not_a_member"}
#: C3 R3 gateways (G13, G26): the inbound gateway refusal codes, counted per minute in cc_auth_events like every other
#: outcome (each fits `[a-z_]{1,32}`). A `gateway_key` is accepted only through its gateway's inbound policy (contract 3
#: `gateway_inbound`, `gateway_inbound.GatewayInbound`, set with `WorkspaceTokenResolver.set_inbound`), never as an
#: ordinary workspace token: a resolver without that path (local mode) refuses it `gateway_not_inbound` (fail closed).
GATEWAY_OUTCOMES = ("gateway_not_inbound", "gateway_source_not_allowed", "forwarded_identity_not_permitted",
                    "ambiguous_forwarded_identity", "invalid_assertion", "forwarded_identity_required",
                    "workspace_not_permitted")
#: C3 R3 embedded SDK (EM3, EM9, EM15, EM18, EM28): the runtime control-plane refusal codes, counted in cc_auth_events
#: like every other outcome (each fits `[a-z_]{1,32}`).
RUNTIME_OUTCOMES = ("embedded_not_permitted", "runtime_not_configured", "record_scope_mismatch",
                    "lease_settlement_late", "lease_not_found", "host_conflict", "bundle_too_large")
GATEWAY_KEY_KIND = "gateway_key"
_TOKEN_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_BEARER_RE = re.compile(r"^\s*bearer\s+", re.IGNORECASE)


@dataclass(frozen=True)
class Identity:
    """A resolved caller: the organization, the workspace, the principal (catalog.principal2 JSON), the delegation
    chain (principal ids, origin first), the credential's id and kind, and the principal's dashboard role."""
    org: str
    workspace: str
    principal: dict
    chain: tuple
    credential_id: Optional[str]
    kind: str
    role: str
    #: An inbound gateway call (C3 R3, G12/G15/G26): `{"gateway_id", "mode", "attributed", "relay_of", "call_id"}`;
    #: None otherwise.
    gateway: Optional[dict] = field(default=None, compare=False, hash=False)
    #: A call under a delegation ticket (C3 R4, AG8): `{"task", "task_run", "depth", "agent", "audience"}` (ids only:
    #: the gateway task the ticket belongs to, its run, the chain depth, the audience's agent id and principal); None
    #: otherwise.
    delegation: Optional[dict] = field(default=None, compare=False, hash=False)

    @property
    def principal_id(self) -> str:
        return self.principal["sub"]


@dataclass(frozen=True)
class Refusal:
    """A refused request: `status` 401, 403 (a gateway key outside its gateway's inbound path), 429 or 503 and a fixed
    `reason` code (spec 6.3)."""
    status: int
    reason: str


class CredentialResolver(Protocol):
    def claims(self, headers: Any) -> bool: ...

    def resolve(self, headers: Any, client_addr: str) -> Union[Identity, Refusal]: ...


# --- headers ---------------------------------------------------------------------------------------------------------

def _items(headers: Any) -> list:
    if headers is None:
        return []
    items = headers.items() if hasattr(headers, "items") else headers
    return [(k, v) for k, v in items if isinstance(k, str) and isinstance(v, str)]


def _credential_value(value: str) -> str:
    return _BEARER_RE.sub("", value, count=1).strip()


def presented_tokens(headers: Any) -> list:
    """The distinct `ccwt_` values in `x-api-key`, `Authorization` (Bearer stripped) and `X-CC-Token`, in order."""
    out: list = []
    for name, value in _items(headers):
        if name.lower() in CC_HEADERS:
            v = _credential_value(value)
            if v.startswith(TOKEN_PREFIX) and v not in out:
                out.append(v)
    return out


def strip_cc_credentials(headers: Any) -> dict:
    """The headers without any `X-CC-*` or `X-AQ-*` header (the AgentQila request options, e.g. `X-AQ-Prompt`) (AQ's own: the token, scope, forwarded identity, delegation ticket and
    assertion, and any a caller made up, C3 R4 AG8: AQ headers go no further than AQ, as in the embedded clients) and
    without any header holding a `ccwt_` or `cca2a_` value (any case). A subscription `Authorization` bearer that is not
    a AQ token is kept."""
    return {name: value for name, value in _items(headers)
            if not name.lower().startswith(("x-cc-", "x-aq-"))
            and TOKEN_PREFIX not in value.lower() and TICKET_PREFIX not in value.lower()}


def delegation_count(headers: Any) -> int:
    """How many `X-CC-Delegation` headers the request carries (names in any case, repeats counted)."""
    return sum(1 for name, _ in _items(headers) if name.lower() == DELEGATION_HEADER)


def forwarded_counts(headers: Any) -> dict:
    """`{"user_token": n, "assertion": n, "hop": n}`: how many `X-CC-User-Token`, `X-CC-Assertion` and `X-CC-Hop`
    headers the request carries, names matched in any case, repeats counted (G13: repeated is ambiguous)."""
    out = {"user_token": 0, "assertion": 0, "hop": 0}
    for name, _ in _items(headers):
        low = name.lower()
        if low == "x-cc-user-token":
            out["user_token"] += 1
        elif low == "x-cc-assertion":
            out["assertion"] += 1
        elif low == "x-cc-hop":
            out["hop"] += 1
    return out


def forwarded_value(headers: Any, name: str) -> Optional[str]:
    """The first value of header `name` (any case), None when absent."""
    low = name.lower()
    return next((v for k, v in _items(headers) if k.lower() == low), None)


def strip_scope_headers(headers: Any) -> dict:
    """The headers without X-CC-Project and X-CC-Conversation (any case)."""
    return {name: value for name, value in _items(headers) if name.lower() not in SCOPE_HEADERS}


# --- the invalidation listener ---------------------------------------------------------------------------------------

_UPSERT_REPLICA = """INSERT INTO cc_dataplane_replicas (replica_id, kind, started_at, heartbeat_at, auth_epoch)
VALUES (%(r)s, %(k)s, NOW(), NOW(), %(e)s)
ON CONFLICT (replica_id) DO UPDATE SET heartbeat_at = NOW(),
  auth_epoch = GREATEST(cc_dataplane_replicas.auth_epoch, EXCLUDED.auth_epoch)"""


class AuthListener:
    """One `LISTEN cc_auth` connection on its own thread. A keepalive round trip every `keepalive_s` (2 s) upserts
    this replica's `cc_dataplane_replicas` row (`heartbeat_at`). On a notification it calls `on_invalidate` (clears
    the cache), then writes the notified epoch as `auth_epoch`. `healthy()` is False when no keepalive succeeded in
    the last `health_s` (5 s), counted from when the round trip began. On (re)connection, and when a keepalive
    succeeds after an unhealthy spell, it calls `on_invalidate` once before reporting healthy again. Rows of replicas silent for more than a day are deleted on start.

    C3 R3 (SO11): the same connection also LISTENs `cc_snapshot`; each such notification goes to the snapshot sinks
    (`add_snapshot_sink`, the replica's `scale.SnapshotHub`: `notify(payload)`), never to the cc_auth callbacks, and
    every (re)connection or recovery also calls each sink's `reset()`."""

    def __init__(self, dsn: str, replica_id: str, on_invalidate: Callable[[], None], *, kind: str = "proxy",
                 keepalive_s: float = 2.0, health_s: float = 5.0, reconnect_s: float = 1.0):
        self.dsn, self.replica_id, self.kind = dsn, replica_id, kind
        self._on_invalidate = on_invalidate
        self._callbacks: tuple = ()  # extra caches cleared with the token cache (add_callback)
        self._sinks: tuple = ()  # snapshot hubs fed by cc_snapshot (add_snapshot_sink)
        self.snapshot_notifications = 0
        self.keepalive_s, self.health_s, self.reconnect_s = keepalive_s, health_s, reconnect_s
        self._ok_at: Optional[float] = None
        self._epoch = 0
        self._conn: Any = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.connects = 0
        self.notifications = 0
        self._fails = 0  # consecutive spells without a successful keepalive (backoff and quiet logging)
        self._warned_at: Optional[float] = None
        self._notified_at: Optional[float] = None  # monotonic time of the last cc_auth notification
        self.unhealthy_episodes = 0  # healthy -> unhealthy transitions: a lost connection, a stale keepalive spell
        self._started_at = time.monotonic()
        self._healthy_at: Optional[float] = None  # start of the last successful keepalive; never cleared
        self._thread = threading.Thread(target=self._run, name=f"cc-auth-listener-{replica_id}", daemon=True)
        self._thread.start()

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def application_name(self) -> str:
        return f"cc_auth_listener:{self.replica_id}"[:63]

    def healthy(self) -> bool:
        ok = self._ok_at
        return ok is not None and not self._stop.is_set() and time.monotonic() - ok < self.health_s

    def health(self) -> dict:
        """Operator view (no DSN, no payload): healthy now, seconds since the last successful keepalive (None: none on
        the current connection), seconds since the last healthy keepalive (kept across reconnects; since the start when there was none),
        seconds since the last cc_auth notification (None: none yet), unhealthy episodes,
        connections made and notifications heard."""
        now, ok, notified = time.monotonic(), self._ok_at, self._notified_at
        last = self._healthy_at if self._healthy_at is not None else self._started_at
        return {"healthy": self.healthy(), "seconds_since_ok": None if ok is None else round(now - ok, 3),
                "seconds_since_healthy": round(now - last, 3),
                "seconds_since_notify": None if notified is None else round(now - notified, 3),
                "unhealthy_episodes": self.unhealthy_episodes, "connects": self.connects,
                "notifications": self.notifications}

    def _lost(self) -> None:
        """The connection is gone: unhealthy until reconnected (one episode when it was in use)."""
        if self._ok_at is not None:
            self.unhealthy_episodes = getattr(self, "unhealthy_episodes", 0) + 1  # a bare (test) listener has none yet
        self._ok_at = None

    def _notified(self) -> None:
        self.notifications += 1
        self._notified_at = time.monotonic()

    def wait_healthy(self, timeout: float = 10.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.healthy():
                return True
            time.sleep(0.01)
        return self.healthy()

    def _connect(self) -> Any:
        import psycopg
        conn = psycopg.connect(self.dsn, autocommit=True, connect_timeout=3, application_name=self.application_name,
                               options="-c statement_timeout=2000")
        try:
            conn.execute(f"LISTEN {AUTH_CHANNEL}")
            conn.execute(f"LISTEN {SNAPSHOT_CHANNEL}")
            if self.connects == 0:
                conn.execute("DELETE FROM cc_dataplane_replicas WHERE heartbeat_at < NOW() - INTERVAL '1 day'")
            row = conn.execute("SELECT epoch FROM cc_auth_meta WHERE id = 1").fetchone()
            # Listening before reading the epoch: nothing committed after this read can be missed.
            self._reset()
            if row is not None:
                self._epoch = max(self._epoch, int(row[0]))
            if self.connects == 0:
                conn.execute("""INSERT INTO cc_dataplane_replicas (replica_id, kind, auth_epoch) VALUES (%s, %s, %s)
                                ON CONFLICT (replica_id) DO UPDATE SET started_at = NOW(), heartbeat_at = NOW(),
                                auth_epoch = EXCLUDED.auth_epoch""", (self.replica_id, self.kind, self._epoch))
            else:
                self._keepalive(conn)
        except BaseException:
            conn.close()
            raise
        self.connects += 1
        return conn

    def _keepalive(self, conn: Any) -> None:
        # Health counts from when the round trip began, not when its answer arrived: `heartbeat_at` (the server's
        # NOW()) is never earlier than this, so a replica using its cache always has a heartbeat younger than
        # health_s, well inside wait_for_ack's 10 s window, even when an answer is delayed.
        started = time.monotonic()
        conn.execute(_UPSERT_REPLICA, {"r": self.replica_id, "k": self.kind, "e": self._epoch})
        if not self.healthy():
            # Back from an unhealthy spell on the same connection: clear once before the cache is used again.
            if self._ok_at is not None:
                self.unhealthy_episodes = getattr(self, "unhealthy_episodes", 0) + 1  # a stale spell (no keepalive for health_s), not the first keepalive
            self._reset()
        self._ok_at = self._healthy_at = started
        self._fails = 0

    #: While the listener keeps failing (database down, R2 tables not created yet): a warning at most this often,
    #: and reconnects backing off up to MAX_BACKOFF_S. The cache is unusable meanwhile (every request looks up).
    WARN_EVERY_S = 60.0
    MAX_BACKOFF_S = 4.0  # a replica is ready again within ~5 s of the database returning (scale-out recovery bound)

    def _failed(self, what: str, e: BaseException) -> None:
        self._fails += 1
        now = time.monotonic()
        if self._warned_at is None or self._fails == 1 or now - self._warned_at >= self.WARN_EVERY_S:
            self._warned_at = now
            logger.warning("auth listener %s: %s", what, type(e).__name__)
        else:
            logger.debug("auth listener %s: %s", what, type(e).__name__)

    def _backoff(self) -> float:
        return min(self.MAX_BACKOFF_S, self.reconnect_s * (2 ** max(0, min(self._fails - 1, 16))))

    def add_callback(self, fn: Callable[[], None]) -> None:
        """Also call `fn` wherever `on_invalidate` is called (a notification, a (re)connection, a recovery), after
        it. For caches that must be dropped with the token cache (slice 2: the tool policy snapshot and facts)."""
        with self._lock:
            self._callbacks = self._callbacks + (fn,)

    def add_snapshot_sink(self, sink: Any) -> None:
        """Hand every `cc_snapshot` payload to `sink.notify(payload)` and call `sink.reset()` on each (re)connection
        and recovery (C3 R3: the replica's `scale.SnapshotHub`)."""
        with self._lock:
            self._sinks = self._sinks + (sink,)

    def _invalidate(self) -> None:
        for fn in (self._on_invalidate, *getattr(self, "_callbacks", ())):
            try:
                fn()
            except Exception as e:  # noqa: BLE001 - a cache clear never raises into the listener
                logger.warning("auth cache clear failed: %s", type(e).__name__)

    def _reset(self) -> None:
        """A (re)connection or a recovery: the cc_auth caches and every snapshot sink (a notification of either
        channel may have been missed)."""
        self._invalidate()
        for sink in getattr(self, "_sinks", ()):
            try:
                sink.reset()
            except Exception as e:  # noqa: BLE001
                logger.warning("snapshot reset failed: %s", type(e).__name__)

    def _snapshot(self, payload: Any) -> None:
        self.snapshot_notifications += 1
        for sink in getattr(self, "_sinks", ()):
            try:
                sink.notify(payload)
            except Exception as e:  # noqa: BLE001
                logger.warning("snapshot notification failed: %s", type(e).__name__)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                conn = self._connect()
            except Exception as e:  # noqa: BLE001 - retried; the type name only
                self._ok_at = None
                self._failed("cannot connect", e)
                self._stop.wait(self._backoff())
                continue
            with self._lock:
                self._conn = conn
            try:
                self._keepalive(conn)
                self._serve(conn)
            except Exception as e:  # noqa: BLE001 - the connection is lost: unhealthy until reconnected
                if not self._stop.is_set():
                    self._failed("lost its connection", e)
            finally:
                self._lost()
                with self._lock:
                    self._conn = None
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
            self._stop.wait(self._backoff() if self._fails else self.reconnect_s)

    def _serve(self, conn: Any) -> None:
        next_keepalive = time.monotonic() + self.keepalive_s
        while not self._stop.is_set():
            wait = max(0.0, min(0.25, next_keepalive - time.monotonic()))
            # Drained before any query: the connection is busy while the generator runs.
            for n in list(conn.notifies(timeout=wait, stop_after=1)):
                if n.channel == SNAPSHOT_CHANNEL:
                    self._snapshot(n.payload)
                    continue
                self._notified()
                try:
                    epoch = int(n.payload)
                except (TypeError, ValueError):
                    epoch = self._epoch
                self._invalidate()
                self._epoch = max(self._epoch, epoch)
                self._keepalive(conn)
            if time.monotonic() >= next_keepalive:
                self._keepalive(conn)
                next_keepalive = time.monotonic() + self.keepalive_s

    def backend_pid(self) -> Optional[int]:
        with self._lock:
            conn = self._conn
        try:
            return None if conn is None else int(conn.info.backend_pid)
        except Exception:  # noqa: BLE001
            return None

    def close(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._thread.join(timeout)


# --- background writers ----------------------------------------------------------------------------------------------

class _Flusher:
    """A daemon thread that calls `_flush()` every `flush_s` seconds and once more on close."""

    def __init__(self, name: str, flush_s: float):
        self.flush_s = flush_s
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._loop, name=name, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self.flush_s):
            self._safe_flush()
        self._safe_flush()

    def _safe_flush(self) -> None:
        try:
            self._flush()
        except Exception as e:  # noqa: BLE001 - background writes never fail a request; the type name only
            logger.warning("%s failed: %s", self._thread.name, type(e).__name__)

    def _flush(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def flush(self) -> None:
        self._safe_flush()

    def close(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._thread.join(timeout)


class LastUsedWriter(_Flusher):
    """Writes `cc_workspace_tokens.last_used_at` from a background thread, at most once per `interval` (60 s) per
    token; `touch()` (the request path) only updates memory."""

    MAX_PENDING = 10000

    def __init__(self, pool: Any, *, interval: float = 60.0, flush_s: float = 1.0,
                 clock: Callable[[], float] = time.monotonic):
        self._pool, self.interval, self._clock = pool, interval, clock
        self._last: dict = {}
        self._pending: set = set()
        self.writes = 0
        super().__init__("cc-last-used-writer", flush_s)

    def touch(self, token_id: str) -> None:
        now = self._clock()
        with self._lock:
            last = self._last.get(token_id)
            if last is not None and now - last < self.interval:
                return
            if len(self._pending) >= self.MAX_PENDING:
                return
            self._last[token_id] = now
            self._pending.add(token_id)

    def _flush(self) -> None:
        with self._lock:
            ids, self._pending = sorted(self._pending), set()
            if len(self._last) > self.MAX_PENDING:
                now = self._clock()
                self._last = {k: t for k, t in self._last.items() if now - t < self.interval}
        if not ids:
            return
        with self._pool.connection(timeout=LOOKUP_POOL_TIMEOUT_S) as conn:
            conn.execute("UPDATE cc_workspace_tokens SET last_used_at = NOW() WHERE token_id = ANY(%s)", (ids,))
        self.writes += 1


class AuthEventRecorder(_Flusher):
    """Counts refusals and unattributed forwards per minute in memory and upserts them into `cc_auth_events` from a
    background thread. Only outcome codes, workspace ids and token ids: no addresses, no secrets."""

    def __init__(self, pool: Any, *, flush_s: float = 1.0, clock: Callable[[], float] = time.time):
        self._pool, self._clock = pool, clock
        self._counts: dict = {}
        super().__init__("cc-auth-events", flush_s)

    def record(self, outcome: str, workspace: Optional[str], token_id: Optional[str]) -> None:
        if not isinstance(outcome, str) or not re.fullmatch(r"[a-z_]{1,32}", outcome):
            return
        ws = workspace if isinstance(workspace, str) and re.fullmatch(r"[A-Za-z0-9_]{1,48}", workspace) else ""
        tid = token_id if isinstance(token_id, str) and _TOKEN_ID_RE.match(token_id) else ""
        minute = int(self._clock()) // 60 * 60
        key = (minute, outcome, ws, tid)
        with self._lock:
            if key in self._counts or len(self._counts) < 10000:
                self._counts[key] = self._counts.get(key, 0) + 1

    def _flush(self) -> None:
        with self._lock:
            rows, self._counts = self._counts, {}
        if not rows:
            return
        with self._pool.connection(timeout=LOOKUP_POOL_TIMEOUT_S) as conn:
            with conn.cursor() as cur:
                cur.executemany("""INSERT INTO cc_auth_events (minute, outcome, workspace_id, token_id, count)
                                   VALUES (to_timestamp(%s), %s, %s, %s, %s)
                                   ON CONFLICT (minute, outcome, workspace_id, token_id)
                                   DO UPDATE SET count = cc_auth_events.count + EXCLUDED.count""",
                                [(*k, n) for k, n in rows.items()])


_RECORDERS: dict = {}
_RECORDERS_LOCK = threading.Lock()


def record_auth_event(pool: Any, outcome: str, workspace: Optional[str] = None, token_id: Optional[str] = None) -> None:
    """Count one auth event for `cc_auth_events` (per-minute upsert by a background thread per pool; never on the
    request path). `token_id` must be a token id, never a token."""
    with _RECORDERS_LOCK:
        rec = _RECORDERS.get(id(pool))
        if rec is None or rec._pool is not pool:
            rec = _RECORDERS[id(pool)] = AuthEventRecorder(pool)
    rec.record(outcome, workspace, token_id)


def close_auth_events(pool: Any = None) -> None:
    """Flush and stop the auth event recorder of `pool` (every recorder when None)."""
    with _RECORDERS_LOCK:
        keys = [k for k, r in _RECORDERS.items() if pool is None or r._pool is pool]
        recs = [_RECORDERS.pop(k) for k in keys]
    for r in recs:
        r.close()


def wait_for_ack(conn_factory: Callable[[], Any], epoch: int, timeout: float = 3.0) -> dict:
    """After a withdrawing write committed `epoch`: wait up to `timeout` seconds for every replica with a heartbeat
    in the last 10 s to report `auth_epoch >= epoch`. `{"acked": n, "pending": m}` (spec 6.4). `conn_factory()`
    returns a connection context manager (`pool.connection` or `lambda: psycopg.connect(dsn)`). A system read across
    replicas (platform table): never under the tenant role (rls.BYPASS_SITES)."""
    from context_compiler import rls
    end = time.monotonic() + max(0.0, timeout)
    acked = pending = 0
    with rls.bypass(), conn_factory() as conn:
        while True:
            row = conn.execute("""SELECT COUNT(*) FILTER (WHERE auth_epoch >= %(e)s),
                                         COUNT(*) FILTER (WHERE auth_epoch < %(e)s)
                                  FROM cc_dataplane_replicas
                                  WHERE heartbeat_at > clock_timestamp() - INTERVAL '10 seconds'""",
                               {"e": int(epoch)}).fetchone()
            if not getattr(conn, "autocommit", True):
                conn.commit()
            acked, pending = int(row[0]), int(row[1])
            if pending == 0 or time.monotonic() >= end:
                return {"acked": acked, "pending": pending}
            time.sleep(0.01)


# --- the auth failure limiter across replicas (C3 R3 Task 13, fix round 1) -----------------------------------------
#: Comma-separated addresses or CIDRs of the balancers / reverse proxies in front of the proxy. Only when the socket
#: peer is one of them is the client address read from X-Forwarded-For (the rightmost entry that is not itself a
#: trusted proxy); a trusted peer without that header is limited per credential, never as one address for everyone.
TRUSTED_PROXIES_ENV = "CC_TRUSTED_PROXIES"
FORWARDED_FOR = "x-forwarded-for"
#: The cc_scale window scope of shared auth failures (one 60 s window per key, summed over replicas by the tick).
AUTH_FAIL_SCOPE = "auth_fail"
_FAIL_PERSON = b"cc-auth-fail"


def trusted_proxies(value: Any = None) -> tuple:
    """The networks of CC_TRUSTED_PROXIES (or `value`): invalid entries are skipped with a warning (never echoed)."""
    import ipaddress
    import os
    raw = os.environ.get(TRUSTED_PROXIES_ENV, "") if value is None else value
    out = []
    for part in str(raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            logger.warning("%s: an entry is not an address or CIDR (skipped)", TRUSTED_PROXIES_ENV)
    return tuple(out)


def _in(addr: str, nets: tuple) -> bool:
    import ipaddress
    try:
        ip = ipaddress.ip_address(addr.strip().strip("[]"))
    except ValueError:
        return False
    return any(ip.version == n.version and ip in n for n in nets)


def _bare(h: str) -> str:
    """A forwarded address without a port: `1.2.3.4:5678` -> `1.2.3.4`, `[2001:db8::1]:443` -> `2001:db8::1`."""
    if h.startswith("[") and "]" in h:
        return h[1:h.index("]")]
    if h.count(":") == 1:
        return h.split(":", 1)[0]
    return h


def limit_key(headers: Any, peer: str, trusted: tuple, tokens: Optional[list] = None) -> str:
    """The key auth failures are counted under: `addr:<client>` from X-Forwarded-For when the socket peer is a
    trusted proxy (the rightmost entry not itself trusted), `cred:<digest>` when the peer is trusted but sent no
    forwarded address (a balancer must not block everyone behind it), else `addr:<socket peer>`."""
    import hashlib
    peer = peer if isinstance(peer, str) else ""
    if not trusted or not _in(peer, trusted):
        return "addr:" + peer
    hops = [h.strip() for name, value in _items(headers) if name.lower() == FORWARDED_FOR
            for h in str(value).split(",") if h.strip()]
    hops = [_bare(h) for h in hops]  # some balancers write ip:port / [v6]:port
    for h in reversed(hops):
        if not _in(h, trusted):
            import ipaddress
            try:
                return "addr:" + str(ipaddress.ip_address(h.strip("[]")))
            except ValueError:
                break  # an unreadable forwarded address: per credential
    toks = presented_tokens(headers) if tokens is None else tokens
    cred = "\x1f".join(sorted(toks)) if toks else "none"
    return "cred:" + hashlib.blake2b(cred.encode(), digest_size=16, person=_FAIL_PERSON[:16]).hexdigest()


class SharedFailureLimiter:
    """Auth failures counted across replicas (fix round 1): the replica's own `catalog.FailureLimiter` (cc-catalog:
    more than `per_minute` failures in a minute block the key for its block time) plus, with a `book`, the cc_scale
    window book the shared tick flushes and reads (`AUTH_FAIL_SCOPE`, keyed by a digest of the key: no address in a
    row). A key is blocked when the replica's limiter blocks it, or when the book would refuse one more failure in
    this minute: `per_minute + 1` failures over every replica (cc_scale's admit rule; while the counters are
    degraded, the local share). So k replicas apply one limit, within the counters' 2 s staleness, once a replica has
    counted a failure of that key itself (the tick reads the keys it holds). Without a book: the replica alone, as
    before."""

    def __init__(self, local: Optional[Any] = None, book: Any = None, per_minute: int = 20,
                 clock: Callable[[], float] = time.time):
        self.local = local if local is not None else catalog.FailureLimiter(per_minute)
        self.book, self.per_minute, self._clock = book, int(per_minute), clock

    @staticmethod
    def _shared_key(key: str) -> str:
        import hashlib
        return hashlib.blake2b(key.encode(), digest_size=16, person=_FAIL_PERSON[:16]).hexdigest()

    def blocked(self, key: str, now: int) -> bool:
        if self.local.blocked(key, now):
            return True
        if self.book is None:
            return False
        try:
            import json
            v = json.loads(self.book.view(AUTH_FAIL_SCOPE, self._shared_key(key), self.per_minute + 1, float(now)))
            return int(v["count"]) >= int(v["limit"])  # the book would refuse one more failure
        except Exception as e:  # noqa: BLE001 - fail closed, as the local limiter does
            logger.warning("shared failure limiter failed: %s", type(e).__name__)
            return True

    def fail(self, key: str, now: int) -> None:
        self.local.fail(key, now)
        if self.book is None:
            return
        try:
            self.book.hit(AUTH_FAIL_SCOPE, self._shared_key(key), self.per_minute + 1, float(now))
        except Exception as e:  # noqa: BLE001 - the local count stands
            logger.warning("shared failure limiter failed: %s", type(e).__name__)


# --- the workspace token resolver ------------------------------------------------------------------------------------

@dataclass
class _Entry:
    principal: str
    kind: str
    facts: dict
    stored_at: float
    token_kind: str = CREDENTIAL_KIND
    gateway_id: Optional[str] = None


@dataclass
class _Counters:
    outcomes: dict = field(default_factory=dict)
    cache_hits: int = 0
    lookups: int = 0


class WorkspaceTokenResolver:
    """Resolves `ccwt_` workspace access tokens (spec 6.2-6.4): failure limiter -> ambiguous_credential ->
    token_parse -> cache (only while the listener is healthy) or token_facts -> token_check (Rust) -> Identity or
    Refusal. Unknown ids are not cached; only credential failures feed the limiter."""

    #: At most this many cached token ids; when full, expired entries are dropped, else nothing new is cached.
    MAX_CACHE = 10000

    def __init__(self, pool: Any, *, mode: str, replica_id: Optional[str] = None, ttl: float = 60.0,
                 limiter: Optional[catalog.FailureLimiter] = None, clock: Callable[[], float] = time.time,
                 listen: bool = True, dsn: Optional[str] = None, role_of: Optional[Callable[[str], Any]] = None,
                 keepalive_s: float = 2.0, health_s: float = 5.0, reconnect_s: float = 1.0,
                 last_used: bool = True, trusted: Any = None):
        self._pool, self.mode, self.ttl, self._clock = pool, mode, ttl, clock
        self.replica_id = replica_id or ("px_" + secrets.token_hex(8))
        self._limiter = limiter if limiter is not None else SharedFailureLimiter()
        self.trusted = trusted_proxies(trusted)  # CC_TRUSTED_PROXIES unless given
        self._role_of = role_of
        self._cache: dict = {}
        self._personal: dict = {}  # (workspace, principal) -> (project id, expires_at)
        self._settings: Optional[tuple] = None  # (org settings, stored_at), cached like token facts
        self._gen = 0
        self._lock = threading.Lock()
        self._counters = _Counters()
        self._last_used = LastUsedWriter(pool) if last_used else None
        self.inbound: Any = None  # the inbound gateway path (gateway_inbound.GatewayInbound), shared mode only
        #: Shared mode whose inbound path failed to start: a forwarded identity header is refused, never ignored.
        self.inbound_unavailable = False
        self.listener: Optional[AuthListener] = None
        if listen:
            conninfo = dsn or getattr(pool, "conninfo", None)
            if not conninfo:
                raise ValueError("a listening resolver needs a DSN")
            self.listener = AuthListener(conninfo, self.replica_id, self.clear_cache, keepalive_s=keepalive_s,
                                         health_s=health_s, reconnect_s=reconnect_s)

    # -- personal projects (C3 v3) --
    def personal_project(self, workspace: str, principal: str) -> str:
        """The principal's personal project in `workspace` (created on first use), cached per (workspace, principal)
        for the credential-cache TTL. Raises when the database cannot answer."""
        key, now = (workspace, principal), self._clock()
        with self._lock:
            hit = self._personal.get(key)
            if hit is not None and 0 <= now < hit[1]:
                return hit[0]
        from context_compiler import project_store
        with self._pool.connection(timeout=LOOKUP_POOL_TIMEOUT_S) as conn:
            pid = project_store.personal_project(conn, workspace, principal)
            conn.commit()
        with self._lock:
            if len(self._personal) >= self.MAX_CACHE:
                self._personal.clear()
            self._personal[key] = (pid, now + self.ttl)
        return pid

    # -- cache --
    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()
            self._personal.clear()
            self._settings = None
            self._gen += 1

    def _cache_usable(self) -> bool:
        return self.listener is not None and self.listener.healthy()

    def _cached(self, token_id: str, now: float) -> Optional[_Entry]:
        if not self._cache_usable():
            return None
        with self._lock:
            e = self._cache.get(token_id)
            if e is not None and not 0 <= now - e.stored_at < self.ttl:
                del self._cache[token_id]
                e = None
        return e

    def _store(self, token_id: str, entry: _Entry, gen: int) -> None:
        # Stored only if no invalidation happened since the lookup began and the listener is healthy.
        with self._lock:
            if gen != self._gen or not self._cache_usable():
                return
            if token_id not in self._cache and len(self._cache) >= self.MAX_CACHE:
                self._cache = {k: e for k, e in self._cache.items() if 0 <= entry.stored_at - e.stored_at < self.ttl}
                if len(self._cache) >= self.MAX_CACHE:
                    return
            self._cache[token_id] = entry

    # -- outcomes --
    def _count(self, outcome: str) -> None:
        with self._lock:
            self._counters.outcomes[outcome] = self._counters.outcomes.get(outcome, 0) + 1

    def _refuse(self, status: int, reason: str, key: str, now: float) -> Refusal:
        """`key`: the failure limiter's key (limit_key), not necessarily an address."""
        if reason in CREDENTIAL_FAILURES:
            self._limiter.fail(key, int(now))
            if self._limiter.blocked(key, int(now)):
                status, reason = 429, "too_many_auth_failures"
        self._count(reason)
        return Refusal(status, reason)

    def set_inbound(self, inbound: Any) -> None:
        """Accept `gateway_key`s through `inbound` (a `gateway_inbound.GatewayInbound`; C3 R3, G9-G13). Without one a
        gateway key is refused `gateway_not_inbound`."""
        self.inbound = inbound

    def set_inbound_unavailable(self, unavailable: bool = True) -> None:
        """Shared mode whose inbound gateway path failed to start: a request carrying `X-CC-User-Token` or
        `X-CC-Assertion` is refused 503 `attribution_unavailable` (it was meant for that path; serving it as the bare
        credential would drop the person it names). A gateway key is still refused `gateway_not_inbound`."""
        self.inbound_unavailable = bool(unavailable)

    # -- CredentialResolver --
    def claims(self, headers: Any) -> bool:
        return bool(presented_tokens(headers))

    def _lookup(self, token_id: Optional[str], now: float) -> Union[Optional[_Entry], Refusal]:
        """The cached or looked-up entry of a token id (None when unknown or malformed), or Refusal 503 when the
        database cannot answer and the cache is not usable."""
        if token_id is None:
            return None
        entry = self._cached(token_id, now)
        if entry is not None:
            with self._lock:
                self._counters.cache_hits += 1
            return entry
        with self._lock:
            gen = self._gen
            self._counters.lookups += 1
        for attempt in (0, 1):
            try:
                with self._pool.connection(timeout=LOOKUP_POOL_TIMEOUT_S) as conn:
                    with conn.transaction():
                        found = workspace_store.token_facts(conn, token_id)
                break
            except Exception as e:  # noqa: BLE001 - fail closed: no usable cache and no database
                if attempt == 0 and type(e).__name__ in ("OperationalError", "InterfaceError"):
                    # An idle pooled connection the database side dropped (a restart, a link cut that has since
                    # returned): the pool discards it, so one retry on a fresh connection serves the first request
                    # after the database returns. A database that is still down fails the retry (pool wait) alike.
                    continue
                logger.warning("token lookup failed: %s", type(e).__name__)
                return Refusal(503, "attribution_unavailable")
        if found is None:
            return None
        entry = _Entry(found["principal"], str(found.get("kind") or "user"), found["facts"], now,
                       str(found.get("token_kind") or CREDENTIAL_KIND), found.get("gateway_id"))
        self._store(token_id, entry, gen)
        return entry

    def resolve_person(self, token: Any) -> Union[tuple, Refusal]:
        """An inbound gateway's forwarded `X-CC-User-Token` (G10): `(entry, token_id)` of a person's own workspace
        token, or the token's own Refusal. Only a `workspace_token` of a `user` principal is a person: a gateway key,
        a service principal's token or any other kind is 403 `forwarded_identity_not_permitted`. The address limiter
        is not fed (the caller's address is the gateway's, shared by everyone behind it)."""
        now = self._clock()
        value = _credential_value(token) if isinstance(token, str) else ""
        token_id = catalog.token_parse(value) if value.startswith(TOKEN_PREFIX) else None
        entry = self._lookup(token_id, now)
        if isinstance(entry, Refusal):
            return entry
        out = catalog.token_check(value, None if entry is None else entry.facts, int(now))
        if out["allowed"] and entry is not None and out.get("token_id") == token_id:
            if entry.token_kind != CREDENTIAL_KIND or entry.kind != "user":
                return Refusal(403, "forwarded_identity_not_permitted")
            if self._last_used is not None:
                self._last_used.touch(token_id)
            return entry, token_id
        reason = _REASONS.get(str(out.get("reason")), str(out.get("reason")))
        if reason in CREDENTIAL_FAILURES:
            return Refusal(401, reason)
        logger.warning("forwarded token check denied: %s", reason)
        return Refusal(503, "attribution_unavailable")

    def role(self, principal: str) -> str:
        """The principal's dashboard role (`role_of`), DEFAULT_ROLE when none or on any error (least privilege)."""
        if self._role_of is None:
            return DEFAULT_ROLE
        try:
            return self._role_of(principal) or DEFAULT_ROLE
        except Exception as e:  # noqa: BLE001 - least privilege on any error
            logger.warning("role lookup failed: %s", type(e).__name__)
            return DEFAULT_ROLE

    def set_failure_book(self, book: Any) -> None:
        """Share the auth failure counts across replicas through this cc_scale window book (shared mode, the replica's
        SharedSync flushes and reads it)."""
        if isinstance(self._limiter, SharedFailureLimiter):
            self._limiter.book = book

    def resolve(self, headers: Any, client_addr: str) -> Union[Identity, Refusal]:
        now = self._clock()
        addr = client_addr if isinstance(client_addr, str) else ""
        tokens = presented_tokens(headers)
        key = limit_key(headers, addr, self.trusted, tokens)  # the limiter's key; `addr` stays the socket peer
        if self._limiter.blocked(key, int(now)):
            self._count("too_many_auth_failures")
            return Refusal(429, "too_many_auth_failures")
        if not tokens:
            self._count("credential_required")
            return Refusal(401, "credential_required")
        if len(tokens) > 1:
            return self._refuse(401, "ambiguous_credential", key, now)
        token = tokens[0]
        token_id = catalog.token_parse(token)
        entry = self._lookup(token_id, now)
        if isinstance(entry, Refusal):
            self._count(entry.reason)
            return entry
        # Malformed and unknown ids go through the same check (Rust's dummy hash): one code, the same work.
        out = catalog.token_check(token, None if entry is None else entry.facts, int(now))
        if out["allowed"] and entry is not None and out.get("token_id") == token_id:
            forwarded = forwarded_counts(headers)
            if (self.inbound is None and self.inbound_unavailable and entry.token_kind != GATEWAY_KEY_KIND
                    and (forwarded["user_token"] or forwarded["assertion"])):
                self._count("attribution_unavailable")
                return Refusal(503, "attribution_unavailable")
            if entry.token_kind == GATEWAY_KEY_KIND or (self.inbound is not None and (forwarded["user_token"]
                                                                                       or forwarded["assertion"])):
                # A gateway key, or a forwarded identity header with any other credential (G13): the inbound path
                # decides (the core refuses the latter forwarded_identity_not_permitted). Never skipped.
                if self.inbound is None:
                    self._count("gateway_not_inbound")
                    return Refusal(403, "gateway_not_inbound")
                res = self.inbound.decide(self, entry, token_id, headers, addr)
                self._count(res.reason if isinstance(res, Refusal) else "allowed")
                if not isinstance(res, Refusal) and self._last_used is not None:
                    self._last_used.touch(token_id)
                return res
            if self._last_used is not None:
                self._last_used.touch(token_id)
            self._count("allowed")
            return self._identity(entry, token_id)
        reason = _REASONS.get(str(out.get("reason")), str(out.get("reason")))
        if reason in CREDENTIAL_FAILURES:
            return self._refuse(401, reason, key, now)
        logger.warning("token check denied: %s", reason)
        self._count("attribution_unavailable")
        return Refusal(503, "attribution_unavailable")

    def org_settings(self) -> Optional[dict]:
        """`{"unattributed_requests", "allow_client_provider_keys"}` of the organization, cached like token facts
        (at most `ttl`, only while the listener is healthy; a settings change withdraws access, which clears it).
        None when the database is unreachable and the cache is not usable (the caller fails closed)."""
        now = self._clock()
        if self._cache_usable():
            with self._lock:
                s = self._settings
                if s is not None and 0 <= now - s[1] < self.ttl:
                    self._counters.cache_hits += 1
                    return dict(s[0])
        with self._lock:
            gen = self._gen
        try:
            with self._pool.connection(timeout=LOOKUP_POOL_TIMEOUT_S) as conn:
                with conn.transaction():
                    raw = workspace_store.get_settings(conn)
        except Exception as e:  # noqa: BLE001 - fail closed: the caller refuses
            logger.warning("org settings lookup failed: %s", type(e).__name__)
            return None
        out = {"unattributed_requests": raw.get("unattributed_requests") if raw.get("unattributed_requests") in
               ("refuse", "flag") else "refuse",
               "allow_client_provider_keys": raw.get("allow_client_provider_keys") is True}
        with self._lock:
            if gen == self._gen and self._cache_usable():
                self._settings = (out, now)
        return dict(out)

    def _identity(self, entry: _Entry, token_id: str) -> Identity:
        role = self.role(entry.principal)
        memberships = entry.facts.get("memberships") or []
        groups = sorted({m["via"] for m in memberships if m.get("via")})
        principal = catalog.principal2(entry.principal, role, entry.kind, groups, (), memberships)
        return Identity(org=catalog.ORG_DEFAULT, workspace=entry.facts["workspace"], principal=principal,
                        chain=(entry.principal,), credential_id=token_id, kind=CREDENTIAL_KIND, role=role)

    def status(self) -> dict:
        with self._lock:
            c = self._counters
            out = {"mode": self.mode, "replica_id": self.replica_id, "outcomes": dict(c.outcomes),
                   "cache_hits": c.cache_hits, "lookups": c.lookups, "cache_size": len(self._cache)}
        out["listener_ok"] = self._cache_usable()
        out["auth_epoch"] = self.listener.epoch if self.listener is not None else None
        return out

    def close(self) -> None:
        if self.listener is not None:
            self.listener.close()
        if self._last_used is not None:
            self._last_used.close()
        self.clear_cache()


# --- the delegation ticket resolver (C3 R4, AG8) ---------------------------------------------------------------------

@dataclass
class _Admitted:
    identity: Identity
    stored_at: float
    expires_at: float
    workspace: str
    tasks: frozenset  # the ticket's own task and every task of its lineage


class DelegationResolver:
    """Admits a delegation ticket (AG8): `X-CC-Delegation: cca2a_...` presented **with the audience agent's own
    credential** (an `sp_access` token of the agent principal, AG5) on a call to AQ (LLM proxy, MCP gateway, A2A
    gateway, the runtime bundle endpoint). Claims every request that carries the header (so a ticket is never
    ignored), in any mode; local mode refuses it (there is no A2A gateway, so no ticket exists).

    Order, fail closed at every step:
    1. exactly one `X-CC-Delegation` (else 401 `ambiguous_delegation`);
    2. no forwarded identity header (`X-CC-User-Token`, `X-CC-Assertion`: 403 `forwarded_identity_not_permitted`;
       the ticket is the whole chain, nothing is ever added to it); the credential, resolved by the workspace token
       resolver exactly as without a ticket (its own refusals stand); a gateway key or a principal that is not an
       agent is 401 `ticket_audience_mismatch`;
    3. the ticket row, looked up by hash **within the credential's workspace** (`a2a_store.find_ticket`), the current
       auth epoch and the origin's facts, in one transaction (a database failure is 503 `delegation_unavailable`);
    4. cc-identity contract 5 `ticket_admit` decides: shape, unknown, the row's invariants, audience = the
       credential's principal, workspace, ended (the row, or any ticket of its own lineage: the tickets it was issued
       under, read as `ancestors`), expired, epoch (its refusal codes and statuses are answered as they are);
    5. `ticket_revoked` (the epoch moved since the ticket was issued or last confirmed) is not final: an epoch move is
       any withdrawal anywhere, so the ticket's whole chain is decided again on current facts (cc-catalog contract 7
       `chain_decide`: every hop, on the principals' facts, the agent rows and the catalog snapshot all read in one
       transaction, so they agree with the epoch read there, the ticket and its lineage read again there too).
       Allowed -> `a2a_store.reaffirm_ticket` moves the row to that epoch and the call is admitted on that fresh read;
       refused, a reaffirm that fails or finds the ticket ended, or anything unreadable -> the `ticket_revoked`
       refusal stands.
    The answer is the ticket's chain (origin first, the audience last) as the Identity's chain, the origin as its
    principal (with the origin's role), the agent's credential id, and `delegation`: ids, the ticket's expiry, and
    the lineage a ticket issued under this one gets (this one's lineage, then this ticket's hash).

    Admitted tickets are cached per (ticket hash, credential id) for at most `ttl` (5 s) and never past the ticket's
    expiry, only while the auth listener is healthy; every `cc_auth` notification drops the cache, and the A2A gateway
    calls `forget_task` when it ends a task's tickets, which drops every cached ticket of that task or issued under
    it, so an ended task is refused at once on this replica and within `ttl` on the others."""

    MAX_CACHE = 10000

    def __init__(self, tokens: "WorkspaceTokenResolver", *, ttl: float = 5.0, clock: Callable[[], float] = time.time):
        from context_compiler import catalog_store
        self.tokens, self._clock = tokens, clock
        self._snapshots = catalog_store.SnapshotCache("shared")
        self.ttl = min(float(ttl), 5.0)
        self._cache: dict = {}
        self._gen = 0
        self._lock = threading.Lock()
        self._outcomes: dict = {}
        self.cache_hits = 0
        self.rechecks = 0
        if tokens.listener is not None:
            tokens.listener.add_callback(self.clear_cache)

    @property
    def mode(self) -> str:
        return self.tokens.mode

    @property
    def listener(self) -> Any:
        return self.tokens.listener

    # -- cache --
    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()
            self._gen += 1

    def forget_task(self, workspace: str, task: str) -> None:
        """Drop the cached admissions of a task's tickets and of every ticket issued under them (the task is in
        their lineage): its tickets were just ended."""
        with self._lock:
            for k in [k for k, e in self._cache.items() if e.workspace == workspace and task in e.tasks]:
                del self._cache[k]
            self._gen += 1

    def _usable(self) -> bool:
        lst = self.tokens.listener
        return lst is not None and lst.healthy()

    def _count(self, outcome: str) -> None:
        with self._lock:
            self._outcomes[outcome] = self._outcomes.get(outcome, 0) + 1

    def _refuse(self, status: int, reason: str) -> Refusal:
        self._count(reason)
        return Refusal(status, reason)

    # -- CredentialResolver --
    def claims(self, headers: Any) -> bool:
        return delegation_count(headers) > 0

    def resolve(self, headers: Any, client_addr: str) -> Union[Identity, Refusal]:
        from context_compiler import a2a_store, idp
        if delegation_count(headers) != 1:
            return self._refuse(401, "ambiguous_delegation")
        if self.mode != "shared":
            return self._refuse(403, "delegation_shared_only")
        presented = forwarded_value(headers, DELEGATION_HEADER) or ""
        presented = presented.strip()
        fwd = forwarded_counts(headers)
        if fwd["user_token"] or fwd["assertion"]:
            # the ticket is the whole chain: a forwarded identity never rides along (refused, never ignored)
            return self._refuse(403, "forwarded_identity_not_permitted")
        rest = [(k, v) for k, v in _items(headers) if k.lower() != DELEGATION_HEADER]
        res = self.tokens.resolve(rest, client_addr)
        if isinstance(res, Refusal):
            return res
        if res.gateway is not None or res.principal.get("kind") != "agent" or not res.credential_id:
            return self._refuse(401, "ticket_audience_mismatch")
        digest = hashlib.sha256(presented.encode("utf-8", "surrogatepass")).hexdigest()
        key, now = (digest, res.credential_id), self._clock()
        if self._usable():
            with self._lock:
                hit = self._cache.get(key)
                if hit is not None and 0 <= now - hit.stored_at < self.ttl and now < hit.expires_at:
                    self.cache_hits += 1
                    return hit.identity
                gen = self._gen
        else:
            with self._lock:
                gen = self._gen
        try:
            with self.tokens._pool.connection(timeout=LOOKUP_POOL_TIMEOUT_S) as conn:
                with conn.transaction():
                    found = a2a_store.find_ticket(conn, presented, workspace_id=res.workspace)
                    epoch = workspace_store.current_epoch(conn)
                    origin = None
                    if found is not None and isinstance(found["row"].get("chain"), list) and found["row"]["chain"]:
                        origin = workspace_store.principal_facts(conn, str(found["row"]["chain"][0]))
        except Exception as e:  # noqa: BLE001 - fail closed: no ticket is admitted without its row
            logger.warning("delegation lookup failed: %s", type(e).__name__)
            return self._refuse(503, "delegation_unavailable")
        credential = {"principal": res.principal_id, "workspace": res.workspace}
        row = found["row"] if found is not None else None
        out = idp.ticket_admit(presented=presented, credential=credential, row=row, epoch=epoch, now=int(now),
                               ancestors=(found or {}).get("ancestors") or [])
        if out.get("ok") is not True and out.get("reason") == "ticket_revoked" and found is not None:
            fresh = self._recheck(presented, found, res.workspace)
            if fresh is not None:  # admitted only on the row (and lineage) read with the facts it was decided on
                found, row = fresh, fresh["row"]
                out = idp.ticket_admit(presented=presented, credential=credential, row=row, epoch=row["epoch"],
                                       now=int(now), ancestors=fresh.get("ancestors") or [])
        if out.get("ok") is not True:
            reason, status = out.get("reason") or out.get("refuse"), out.get("status")
            if not isinstance(reason, str) or not reason.startswith("ticket_"):
                logger.warning("delegation check failed: %s", out.get("error"))
                return self._refuse(503, "delegation_unavailable")
            return self._refuse(status if isinstance(status, int) and 400 <= status < 500 else 401, reason)
        chain = [str(c) for c in out.get("chain") or ()]
        if (len(chain) < 2 or chain[-1] != res.principal_id or out.get("workspace") != res.workspace
                or origin is None or origin.get("status") != "active"):
            return self._refuse(401, "ticket_revoked")  # an inactive origin acts for no one
        role = self.tokens.role(chain[0])
        memberships = [m for m in origin.get("memberships") or () if m.get("workspace") == res.workspace]
        principal = catalog.principal2(chain[0], role, origin.get("kind") or "user", list(origin.get("groups") or ()),
                                       (), memberships)
        ident = Identity(org=res.org, workspace=res.workspace, principal=principal, chain=tuple(chain),
                         credential_id=res.credential_id, kind=CREDENTIAL_KIND, role=role,
                         delegation={"task": out.get("task"), "task_run": found.get("task_run_id"),
                                     "federation":found.get("federation"),
                                     "spend_usd": found.get("spend_usd"),  # AG20: the task run's Guard cap
                                     "depth": out.get("depth"), "agent": found.get("agent_id"),
                                     "audience": res.principal_id, "expires_at": row.get("expires_at"),
                                     # the lineage a ticket issued under this one gets: its own, then itself
                                     "lineage": [*(row.get("lineage") or ()), row["ticket_hash"]]})
        expires = row.get("expires_at") if isinstance(row.get("expires_at"), int) else now
        with self._lock:
            if gen == self._gen and self._usable():
                if len(self._cache) >= self.MAX_CACHE:
                    self._cache = {k: e for k, e in self._cache.items()
                                   if 0 <= now - e.stored_at < self.ttl and now < e.expires_at}
                if len(self._cache) < self.MAX_CACHE:
                    self._cache[key] = _Admitted(ident, now, float(expires), res.workspace,
                                                 frozenset([str(out.get("task")), *found.get("ancestor_tasks", ())]))
        self._count("allowed")
        return ident

    def _recheck(self, presented: str, found: dict, workspace: str) -> Optional[dict]:
        """Step 5: the ticket's chain decided again on current facts. When access still holds and the ticket was moved
        to the epoch of that decision (by this call, or already by another replica): the ticket as read in the
        decision's transaction (`find_ticket`'s answer, its row at that epoch), else None (the refusal stands). A
        reaffirm that fails or finds the ticket ended admits nothing."""
        from context_compiler import a2a_store
        self.rechecks += 1
        row, recheck = found["row"], found.get("recheck") or {}
        chain = [str(c) for c in row.get("chain") or ()]
        if len(chain) < 2:
            return None
        if recheck.get("asset_id") != chain[-1] or list(recheck.get("callers") or ()) != chain[:-1]:
            return None
        try:
            with self.tokens._pool.connection(timeout=LOOKUP_POOL_TIMEOUT_S) as conn:
                # a pool that sets the tenant scope on checkout (the dashboard's RLS wrapper) has a transaction open
                # already, and SET TRANSACTION must be a transaction's first statement: end that one first
                conn.commit()
                with conn.transaction():
                    # one view of the database for the epoch, the snapshot, the agent rows and every link's facts
                    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                    epoch = workspace_store.current_epoch(conn)
                    snap = self._snapshots.get(conn)  # the hierarchy, bindings and assets at this version
                    agents = {r["asset_id"]: r for r in a2a_store.read_agents(conn)}
                    facts = [workspace_store.principal_facts(conn, sub) for sub in chain]
                    fresh = a2a_store.find_ticket(conn, presented, workspace_id=workspace)
        except Exception as e:  # noqa: BLE001 - no policy, no facts: the refusal stands
            logger.warning("delegation re-check unavailable: %s", type(e).__name__)
            return None
        audience = agents.get(chain[-1])
        if (audience is None or audience.get("agent_id") != found.get("agent_id") or fresh is None
                or fresh["row"].get("ended_at") is not None or fresh["row"].get("chain") != row.get("chain")):
            return None
        role = self.tokens.role(chain[0])
        principals, states = [], []
        for i, (sub, f) in enumerate(zip(chain, facts)):
            active = f is not None and f.get("status") == "active"
            kind = (f or {}).get("kind") or "user"
            principals.append(catalog.principal2(sub, role if i == 0 else DEFAULT_ROLE, kind,
                                                 list(f.get("groups") or ()) if active else [],
                                                 list(f.get("grants") or ()) if active else [],
                                                 list(f.get("memberships") or ()) if active else []))
            a = agents.get(sub) if i > 0 and kind == "agent" else None
            states.append(None if a is None else {"status": a.get("status"), "max_depth": a.get("max_depth") or 3})
        d = catalog.chain_decide(snap, principals, workspace, states)
        if d.get("allowed") is not True:
            self._count("recheck_refused")
            return None
        try:
            with self.tokens._pool.connection(timeout=LOOKUP_POOL_TIMEOUT_S) as conn:
                with conn.transaction():
                    moved = a2a_store.reaffirm_ticket(conn, row["ticket_hash"], int(fresh["row"]["epoch"]), epoch)
                    if not moved:  # another replica moved it, or it ended since: read it again
                        now_row = conn.execute("""SELECT epoch, ended_at IS NULL FROM cc_a2a_tickets
                                                  WHERE ticket_hash = %s AND workspace_id = %s""",
                                               (row["ticket_hash"], workspace)).fetchone()
                        if now_row is None or not now_row[1] or int(now_row[0]) != epoch:
                            return None
        except Exception as e:  # noqa: BLE001 - not moved: admit nothing, the next request re-checks again
            logger.warning("delegation ticket not reaffirmed: %s", type(e).__name__)
            return None
        self._count("reaffirmed")
        return {**fresh, "row": {**fresh["row"], "epoch": epoch}}

    def status(self) -> dict:
        with self._lock:
            return {"outcomes": {"delegation_" + k if not k.startswith(("ticket_", "delegation_")) else k: n
                                 for k, n in self._outcomes.items()},
                    "cache_hits": self.cache_hits, "listener_ok": self._usable(), "auth_epoch": None,
                    "tickets_cached": len(self._cache), "rechecks": self.rechecks}

    def close(self) -> None:
        self.clear_cache()


# --- the proxy's identify step ---------------------------------------------------------------------------------------

class Identifier:
    """The proxy's ordered list of credential resolvers (spec 6.2): the first that `claims` a request resolves it.
    Also reads the org settings (through the first resolver that caches them), tells which workspace already owns a
    run id (`cc_run_workspaces`; positive answers are kept, since an attribution never changes) and counts auth
    events. Slice 1 holds one `WorkspaceTokenResolver`."""

    MAX_RUN_OWNERS = 50000

    def __init__(self, resolvers: list, pool: Any):
        self.resolvers = list(resolvers)
        self.pool = pool
        self._owners: dict = {}
        self._lock = threading.Lock()

    @property
    def mode(self) -> Optional[str]:
        return getattr(self.resolvers[0], "mode", None) if self.resolvers else None

    def claims(self, headers: Any) -> bool:
        return any(r.claims(headers) for r in self.resolvers)

    def resolve(self, headers: Any, client_addr: str) -> Union[Identity, Refusal]:
        for r in self.resolvers:
            if r.claims(headers):
                return r.resolve(headers, client_addr)
        return Refusal(401, "credential_required")

    def org_settings(self) -> Optional[dict]:
        for r in self.resolvers:
            if hasattr(r, "org_settings"):
                return r.org_settings()
        return None

    def personal_project(self, workspace: str, principal: str) -> str:
        """The principal's personal project (C3 v3), from the first resolver that keeps them."""
        for r in self.resolvers:
            if hasattr(r, "personal_project"):
                return r.personal_project(workspace, principal)
        raise LookupError("no personal projects")

    def delegation(self) -> Optional[DelegationResolver]:
        """The delegation ticket resolver, when this identifier has one (C3 R4)."""
        return next((r for r in self.resolvers if isinstance(r, DelegationResolver)), None)

    def forget_task(self, workspace: str, task: str) -> None:
        """The A2A gateway ended a task's tickets: drop their cached admissions on this replica."""
        d = self.delegation()
        if d is not None:
            d.forget_task(workspace, task)

    def attach_hub(self, hub: Any) -> None:
        """Register the project snapshot cache with the replica's `scale.SnapshotHub` (kind `catalog`; C3 R3)."""
        from context_compiler import catalog_store
        with self._lock:
            cache = getattr(self, "_project_cache", None)
            if cache is None:
                cache = self._project_cache = catalog_store.SnapshotCache(self.mode or "shared")
        cache.register(hub)

    def project_snapshot(self) -> Any:
        """The catalog snapshot with projects, rebuilt when cc_catalog_meta.version moves (one primary-key read per
        call, so a project created or archived a moment ago is seen at once). Raises when it cannot be had."""
        with self._lock:
            cache = getattr(self, "_project_cache", None)
            if cache is None:
                from context_compiler import catalog_store
                cache = self._project_cache = catalog_store.SnapshotCache(self.mode or "shared")
        with self.pool.connection(timeout=LOOKUP_POOL_TIMEOUT_S) as conn:
            with conn.transaction():
                return cache.get(conn)

    def run_owners(self, run_ids: list) -> dict:
        """`{run_id: workspace_id}` for the runs already attributed. Raises when the database cannot answer."""
        ids = [str(r) for r in run_ids if r]
        with self._lock:
            out = {r: self._owners[r] for r in ids if r in self._owners}
        missing = [r for r in ids if r not in out]
        if missing:
            with self.pool.connection(timeout=LOOKUP_POOL_TIMEOUT_S) as conn:
                with conn.transaction():
                    found = workspace_store.run_workspaces(conn, missing)
            with self._lock:
                if len(self._owners) + len(found) > self.MAX_RUN_OWNERS:
                    self._owners.clear()
                self._owners.update(found)
            out.update(found)
        return out

    def record(self, outcome: str, workspace: Optional[str] = None, token_id: Optional[str] = None) -> None:
        """Count one auth event for cc_auth_events (off the request path). Never raises."""
        try:
            record_auth_event(self.pool, outcome, workspace, token_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("auth event not counted: %s", type(e).__name__)

    def status(self) -> dict:
        outcomes: dict = {}
        cache_hits, listener_ok, epoch = 0, bool(self.resolvers), None
        for r in self.resolvers:
            st = r.status()
            for k, n in (st.get("outcomes") or {}).items():
                outcomes[k] = outcomes.get(k, 0) + int(n)
            cache_hits += int(st.get("cache_hits") or 0)
            listener_ok = listener_ok and bool(st.get("listener_ok"))
            if st.get("auth_epoch") is not None:
                epoch = st["auth_epoch"] if epoch is None else max(epoch, st["auth_epoch"])
        return {"outcomes": outcomes, "cache_hits": cache_hits, "listener_ok": listener_ok, "auth_epoch": epoch}

    def listener_health(self) -> Optional[dict]:
        """The least healthy view over the resolvers' auth listeners (AuthListener.health): healthy only when all are,
        the oldest keepalive (None when one has none), the latest notification, episodes / connects / notifications
        summed. None when no resolver listens."""
        hs = [lst.health() for lst in (getattr(r, "listener", None) for r in self.resolvers) if lst is not None]
        if not hs:
            return None
        oks = [h["seconds_since_ok"] for h in hs]
        notes = [h["seconds_since_notify"] for h in hs if h["seconds_since_notify"] is not None]
        return {"healthy": all(h["healthy"] for h in hs),
                "seconds_since_ok": None if any(o is None for o in oks) else max(oks),
                "seconds_since_notify": min(notes) if notes else None,
                "seconds_since_healthy": max(float(h.get("seconds_since_healthy") or 0.0) for h in hs),
                "unhealthy_episodes": sum(int(h["unhealthy_episodes"]) for h in hs),
                "connects": sum(int(h["connects"]) for h in hs),
                "notifications": sum(int(h["notifications"]) for h in hs)}

    def close(self) -> None:
        for r in self.resolvers:
            r.close()
        close_auth_events(self.pool)
