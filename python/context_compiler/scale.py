"""C3 R3 scale-out (SO3-SO7): replica identity, the shared counter store and the replica state rows. Postgres I/O
only; every decision (window admit, gauge admit, local share) is `cc_scale`'s, behind `_core.ScaleWindowBook` /
`_core.ScaleGaugeBook`. The shared tick (`shared_sync.SharedSync`) calls these functions inside its one transaction
per 0.9 s; nothing here commits.

- `replica_id()`: `CC_REPLICA_ID` (`[a-z0-9_-]{1,48}`, e.g. the pod name) else `px_<16 hex>`, random per start. The
  proxy takes it once and gives it to the auth listener (heartbeat row), the budget ledger, the counter rows and the
  replica state row.
- `CounterStore` (protocol) / `PostgresCounterStore`: each replica writes only its own rows (no cross-replica row
  contention, the budget ledger's pattern): window deltas are added (`value + EXCLUDED.value`), gauge levels are
  upserted (a zero level deletes the row). Reads cover the keys this replica holds only: window totals are the sums
  over every replica; gauge rows are those of live replicas (heartbeat within `LIVE_S`) plus this replica's own.
- `upsert_replica_state` / `read_live`: this replica's `cc_dataplane_replica_state` row each tick, and the live
  replicas (oldest first) with their key fingerprints.

- Readiness, drain and key agreement (SO27-SO29): `key_fingerprint(s)` (8 hex, keyed: never the key),
  `key_mismatch` (against the oldest live replica that published), `Readiness` (the `/__cc_ready` checks, codes
  only), `InFlight` (what a drain waits for), `drain_s`, `pool_budget`.
- `PostgresSingleUse` (SO15): the shared insert-if-absent of a nonce's or hop marker's keyed digest, 250 ms, never
  admitting on an error or a timeout; `single_use_key` (CC_SINGLE_USE_KEY, else derived from the checkpoint key).
Rows hold scopes, keys (workspace ids or digests), replica ids and numbers only."""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
import time
from typing import Any, Callable, Iterable, Optional, Protocol

logger = logging.getLogger(__name__)

REPLICA_ENV = "CC_REPLICA_ID"
REPLICA_RE = re.compile(r"[a-z0-9_-]{1,48}")
#: A replica is live while its heartbeat (the auth listener's keepalive, every 2 s) is at most this old (SO4).
LIVE_S = 5
#: Window rows older than this are swept (cc_scale::window::RETAIN_S).
WINDOW_RETAIN_S = 600
#: Gauge rows of replicas whose heartbeat is older than this (or that have no heartbeat row) are swept.
GAUGE_RETAIN_S = 3600
#: Replica state rows not updated for this long are swept (the auth listener drops heartbeat rows after a day).
STATE_RETAIN_S = 86400
#: At most this many rows per table per sweep (a sweep stays well inside the tick's statement timeout).
SWEEP_LIMIT = 5000
#: The window scopes whose key is a workspace id (the row carries it for RLS, SO6).
WORKSPACE_SCOPES = ("ws_rpm", "ws_streams")


def replica_id(env: Optional[dict] = None) -> str:
    """This replica's id: `CC_REPLICA_ID` when set (surrounding blanks ignored), else `px_<16 hex>` (random: call it
    once per process). A value outside `[a-z0-9_-]{1,48}` raises ValueError (the message never echoes it)."""
    raw = ((os.environ if env is None else env).get(REPLICA_ENV) or "").strip()
    if not raw:
        return "px_" + secrets.token_hex(8)
    if not REPLICA_RE.fullmatch(raw):
        raise ValueError(f"{REPLICA_ENV} must be 1-48 characters of a-z, 0-9, '_' or '-'")
    return raw


#: The honesty switch of the scaling test (G10). Not an operator setting: `CC_SCALE_SHARED=0` turns the C3 R3 shared
#: state off (counters local, single-use local, no checkpoint write-through / read-through) ONLY when
#: `CC_SCALE_TEST_HARNESS=1` is also set (python/tests/scale/replicas.py sets both). On its own it changes nothing and
#: the proxy logs that it was ignored. While it is active the replica says so: `/__cc_status.scale.mode` "unshared",
#: a startup warning, and `/__cc_ready` 503 `scale_unshared` whenever the harness flag is not (or no longer) set.
SHARED_STATE_ENV = "CC_SCALE_SHARED"
TEST_HARNESS_ENV = "CC_SCALE_TEST_HARNESS"
_OFF = ("0", "false", "no", "off")


def _harness(env: Optional[dict] = None) -> bool:
    return ((os.environ if env is None else env).get(TEST_HARNESS_ENV) or "").strip() == "1"


def shared_state_mode(env: Optional[dict] = None) -> tuple:
    """(shared state on, note): (True, None) normally; (False, "unshared") when CC_SCALE_SHARED is off and
    CC_SCALE_TEST_HARNESS=1; (True, "ignored") when CC_SCALE_SHARED is off without the harness flag."""
    e = os.environ if env is None else env
    if (e.get(SHARED_STATE_ENV) or "").strip().lower() not in _OFF:
        return True, None
    return (False, "unshared") if _harness(e) else (True, "ignored")


def shared_state_on(env: Optional[dict] = None) -> bool:
    """Whether the shared state is on (see shared_state_mode)."""
    return shared_state_mode(env)[0]


def unshared_unguarded(shared_on: bool, env: Optional[dict] = None) -> bool:
    """True when the shared state is off while the harness flag is not set (read now): not ready, `scale_unshared`."""
    return not shared_on and not _harness(env)


#: The TCP settings the proxy's Postgres connections get (carried from Task 3, set in Task 13): keepalives so an idle
#: pooled or listener connection whose peer vanished is noticed in about idle + interval x count = 2 + 1 x 3 = 5 s
#: (the 5 s freshness bound), and `tcp_user_timeout` so a connection with unacknowledged data (a query sent into a
#: half-open link) errors after 5 s instead of waiting for TCP's own minutes-long retransmission give-up. libpq
#: ignores `tcp_user_timeout` where the OS has no TCP_USER_TIMEOUT (Windows, macOS) and `keepalives_count` on Windows;
#: the keepalive idle / interval apply on every platform.
# connect_timeout (hardening, 2026-11-07): without it a connect to an unreachable database can hang (seen on a stopped
# container's forwarded port) and the pool's reconnect worker hangs with it: the pool came back only ~70 s after the
# database did. With 5 s a reconnect attempt fails, backs off and retries, and the pool is back within seconds.
LINK_OPTIONS = {"keepalives": "1", "keepalives_idle": "2", "keepalives_interval": "1", "keepalives_count": "3",
                "tcp_user_timeout": "5000", "connect_timeout": "5"}
LINK_ENV = "CC_PG_LINK_OPTIONS"


def link_dsn(dsn: str, env: Optional[dict] = None) -> str:
    """`dsn` with LINK_OPTIONS added (a setting the DSN already names is kept as given). Empty stays empty;
    `CC_PG_LINK_OPTIONS=0` or a DSN libpq cannot parse returns `dsn` unchanged (the connect then reports it). The
    result is a libpq key=value string; it is never logged (it carries the password)."""
    if not dsn:
        return dsn
    raw = ((os.environ if env is None else env).get(LINK_ENV) or "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return dsn
    try:
        from psycopg.conninfo import conninfo_to_dict, make_conninfo
        have = conninfo_to_dict(dsn)
    except Exception:  # noqa: BLE001 - psycopg missing or an unparsable DSN: unchanged
        return dsn
    extra = {k: v for k, v in LINK_OPTIONS.items() if k not in have}
    if not extra:
        return dsn
    return make_conninfo(dsn, **extra)


def window_book() -> Any:
    """A new `cc_scale` window book (`_core.ScaleWindowBook`)."""
    from context_compiler import _core
    return _core.ScaleWindowBook()


def gauge_book() -> Any:
    """A new `cc_scale` gauge book (`_core.ScaleGaugeBook`)."""
    from context_compiler import _core
    return _core.ScaleGaugeBook()


def workspace_of(scope: str, key: str) -> str:
    """The workspace a counter row belongs to (its key for the workspace scopes, else '')."""
    return key if scope in WORKSPACE_SCOPES else ""


class CounterStore(Protocol):
    """Where the counter books' deltas and levels go and where the totals come from (SO3: one implementation; a Redis
    adapter is revisited only past the stated load). Every method runs in the caller's transaction."""

    def flush_windows(self, conn: Any, replica: str, deltas: list) -> int: ...

    def put_gauges(self, conn: Any, replica: str, levels: list) -> None: ...

    def window_totals(self, conn: Any, held: Iterable[tuple], since: int) -> list: ...

    def gauge_rows(self, conn: Any, replica: str, held: Iterable[tuple]) -> list: ...


class PostgresCounterStore:
    """`cc_counter_windows` / `cc_counter_gauges` (one statement per call; nothing is sent for an empty input)."""

    def flush_windows(self, conn: Any, replica: str, deltas: list) -> int:
        """Add `[{scope, key, window_start, delta}]` (a window book's take_deltas) to this replica's rows."""
        rows = [d for d in deltas if int(d.get("delta", 0)) > 0]
        if not rows:
            return 0
        conn.execute("""INSERT INTO cc_counter_windows (scope, key, window_start, replica_id, workspace_id, value)
                        SELECT s, k, w, %s, ws, v FROM unnest(%s::text[], %s::text[], %s::bigint[], %s::text[],
                                                             %s::bigint[]) AS t(s, k, w, ws, v)
                        ON CONFLICT (scope, key, window_start, replica_id) DO UPDATE SET
                            value = cc_counter_windows.value + EXCLUDED.value, updated_at = NOW()""",
                     (replica, [d["scope"] for d in rows], [d["key"] for d in rows],
                      [int(d["window_start"]) for d in rows], [workspace_of(d["scope"], d["key"]) for d in rows],
                      [int(d["delta"]) for d in rows]))
        return len(rows)

    def put_gauges(self, conn: Any, replica: str, levels: list) -> None:
        """Upsert this replica's non-zero levels `[{scope, key, value}]` and delete its rows of the zero ones."""
        up = [lv for lv in levels if int(lv.get("value", 0)) > 0]
        zero = [lv for lv in levels if int(lv.get("value", 0)) <= 0]
        if up:
            conn.execute("""INSERT INTO cc_counter_gauges (scope, key, replica_id, workspace_id, value)
                            SELECT s, k, %s, ws, v FROM unnest(%s::text[], %s::text[], %s::text[], %s::bigint[])
                                AS t(s, k, ws, v)
                            ON CONFLICT (scope, key, replica_id) DO UPDATE SET value = EXCLUDED.value,
                                updated_at = NOW()""",
                         (replica, [lv["scope"] for lv in up], [lv["key"] for lv in up],
                          [workspace_of(lv["scope"], lv["key"]) for lv in up], [int(lv["value"]) for lv in up]))
        if zero:
            conn.execute("""DELETE FROM cc_counter_gauges g USING unnest(%s::text[], %s::text[]) AS t(s, k)
                            WHERE g.replica_id = %s AND g.scope = t.s AND g.key = t.k""",
                         ([lv["scope"] for lv in zero], [lv["key"] for lv in zero], replica))

    def clear_gauges(self, conn: Any, replica: str) -> None:
        """Delete every gauge row of this replica (its last tick on a drain: its levels are 0)."""
        conn.execute("DELETE FROM cc_counter_gauges WHERE replica_id = %s", (replica,))

    def window_totals(self, conn: Any, held: Iterable[tuple], since: int) -> list:
        """`[{scope, key, window_start, total}]`: the sums over every replica of the held `(scope, key)` windows that
        start at or after `since`."""
        held = list(held)
        if not held:
            return []
        rows = conn.execute("""SELECT w.scope, w.key, w.window_start, SUM(w.value)::bigint
                               FROM cc_counter_windows w JOIN unnest(%s::text[], %s::text[]) AS t(s, k)
                                 ON w.scope = t.s AND w.key = t.k
                               WHERE w.window_start >= %s GROUP BY 1, 2, 3""",
                            ([s for s, _ in held], [k for _, k in held], int(since))).fetchall()
        return [{"scope": s, "key": k, "window_start": int(w), "total": int(v)} for s, k, w, v in rows]

    def gauge_rows(self, conn: Any, replica: str, held: Iterable[tuple]) -> list:
        """`[{scope, key, replica, value}]` of the held `(scope, key)` gauges: rows of live replicas (heartbeat
        within LIVE_S) and this replica's own."""
        held = list(held)
        if not held:
            return []
        rows = conn.execute(f"""SELECT g.scope, g.key, g.replica_id, g.value
                                FROM cc_counter_gauges g JOIN unnest(%s::text[], %s::text[]) AS t(s, k)
                                  ON g.scope = t.s AND g.key = t.k
                                LEFT JOIN cc_dataplane_replicas r ON r.replica_id = g.replica_id
                                WHERE g.replica_id = %s
                                   OR r.heartbeat_at > NOW() - interval '{LIVE_S} seconds'""",
                            ([s for s, _ in held], [k for _, k in held], replica)).fetchall()
        return [{"scope": s, "key": k, "replica": r, "value": int(v)} for s, k, r, v in rows]


def upsert_replica_state(conn: Any, replica: str, *, kind: str = "proxy", versions: Optional[dict] = None,
                         last_sync_at: Optional[float] = None, sync_lag_ms: int = 0, sync_errors: int = 0,
                         key_fps: Optional[dict] = None, ready: bool = False,
                         stored_keys: Optional[dict] = None) -> None:
    """This replica's `cc_dataplane_replica_state` row (ids, versions, 8-hex fingerprints and numbers only).
    `stored_keys`: the proxy's console-stored-key state `{mode, readable, reason, families}` (words only, never a key),
    written by `put_stored_keys` after the core row; None writes nothing extra. The core row never names the
    `stored_keys` column: a proxy upgraded before the dashboard migrated the table keeps its heartbeat."""
    conn.execute("""INSERT INTO cc_dataplane_replica_state (replica_id, kind, snapshot_versions, last_sync_at,
                        sync_lag_ms, sync_errors, key_fps, ready, updated_at)
                    VALUES (%s, %s, %s::jsonb, to_timestamp(%s), %s, %s, %s::jsonb, %s, NOW())
                    ON CONFLICT (replica_id) DO UPDATE SET kind = EXCLUDED.kind,
                        snapshot_versions = EXCLUDED.snapshot_versions, last_sync_at = EXCLUDED.last_sync_at,
                        sync_lag_ms = EXCLUDED.sync_lag_ms, sync_errors = EXCLUDED.sync_errors,
                        key_fps = EXCLUDED.key_fps, ready = EXCLUDED.ready, updated_at = NOW()""",
                 (replica, kind, json.dumps(versions or {}, sort_keys=True), last_sync_at,
                  max(0, min(int(sync_lag_ms), 2_147_483_647)), max(0, int(sync_errors)),
                  json.dumps(key_fps or {}, sort_keys=True), bool(ready)))
    if stored_keys is not None:
        put_stored_keys(conn, replica, stored_keys)


#: After the stored_keys write fails (e.g. the column does not exist yet: the dashboard has not migrated the table),
#: it is skipped for this long, then tried again (so it starts working without a proxy restart once migrated).
STORED_KEYS_RETRY_S = 600.0
_STORED_KEYS_SKIP_UNTIL = [0.0]  # monotonic time before which the write is skipped
_STORED_KEYS_LOGGED: set = set()  # exception type names already logged (once per process each)


def put_stored_keys(conn: Any, replica: str, stored_keys: dict) -> bool:
    """Set this replica's `stored_keys` in a savepoint of the caller's transaction. Any failure is undone alone (the
    core row and the rest of the tick commit), logged once per exception type (no values), and the write is skipped
    for STORED_KEYS_RETRY_S. Returns whether it was written."""
    if time.monotonic() < _STORED_KEYS_SKIP_UNTIL[0]:
        return False
    try:
        with conn.transaction():
            conn.execute("UPDATE cc_dataplane_replica_state SET stored_keys = %s::jsonb WHERE replica_id = %s",
                         (json.dumps(stored_keys, sort_keys=True), replica))
        return True
    except Exception as e:  # noqa: BLE001 - never fails the tick; the type name only
        name = type(e).__name__
        if name not in _STORED_KEYS_LOGGED:
            _STORED_KEYS_LOGGED.add(name)
            logger.warning("stored key state not written to the replica row (%s); retried in %d s", name,
                           int(STORED_KEYS_RETRY_S))
        _STORED_KEYS_SKIP_UNTIL[0] = time.monotonic() + STORED_KEYS_RETRY_S
        return False


def read_live(conn: Any, replica: str) -> list:
    """The live replicas (heartbeat within LIVE_S), oldest start first, as `[{replica, kind, started_at, key_fps,
    ready}]`; this replica is always included (its own heartbeat may lag its first tick)."""
    rows = conn.execute(f"""SELECT r.replica_id, r.kind, EXTRACT(EPOCH FROM r.started_at)::float8,
                                   COALESCE(s.key_fps, '{{}}'::jsonb), COALESCE(s.ready, FALSE)
                            FROM cc_dataplane_replicas r
                            LEFT JOIN cc_dataplane_replica_state s ON s.replica_id = r.replica_id
                            WHERE r.heartbeat_at > NOW() - interval '{LIVE_S} seconds' OR r.replica_id = %s
                            ORDER BY r.started_at, r.replica_id""", (replica,)).fetchall()
    out = [{"replica": r, "kind": k, "started_at": t, "key_fps": fps if isinstance(fps, dict) else {},
            "ready": bool(ready)} for r, k, t, fps, ready in rows]
    if not any(x["replica"] == replica for x in out):
        out.append({"replica": replica, "kind": "proxy", "started_at": None, "key_fps": {}, "ready": False})
    return out


def read_stored_keys(conn: Any) -> Optional[list]:
    """The dashboard's view of every proxy's published stored-key state: `[{replica, age_s, stored_keys}]` for replicas
    whose heartbeat is within LIVE_S and whose row carries a `stored_keys` object (the state may be ~10 s old). None when
    it cannot be read at all (e.g. the column does not exist on an un-migrated table): "unknown", never raises. The
    caller rolls back its connection after a failure."""
    try:
        rows = conn.execute(f"""SELECT r.replica_id, EXTRACT(EPOCH FROM (NOW() - r.heartbeat_at))::float8, s.stored_keys
                                FROM cc_dataplane_replicas r
                                JOIN cc_dataplane_replica_state s ON s.replica_id = r.replica_id
                                WHERE r.heartbeat_at > NOW() - interval '{LIVE_S} seconds'
                                  AND s.stored_keys IS NOT NULL
                                ORDER BY r.started_at, r.replica_id""").fetchall()
    except Exception as e:  # noqa: BLE001 - the type name only
        logger.warning("stored key state of the proxies not read (%s)", type(e).__name__)
        return None
    out = []
    for rid, age, sk in rows or []:
        if isinstance(sk, str):
            try:
                sk = json.loads(sk)
            except ValueError:
                continue
        if isinstance(sk, dict):
            out.append({"replica": str(rid), "age_s": float(age) if age is not None else None, "stored_keys": sk})
    return out


#: Single-use rows are swept in batches of SWEEP_LIMIT, repeated while a batch comes back full, at most this many
#: batches per sweep, and no new batch once this much time has passed (Task 13: one batch per 30 s held ~166
#: deletions/s, below the inbound rate a busy gateway reaches). With the sweep every 10 s (shared_sync.SWEEP_S) the
#: ceiling is 4 x 5,000 / 10 s = 2,000 rows/s, above SO3's one insert per inbound request at the scaling test's 300
#: requests/s. The time check runs between batches, so one sweep lasts at most SINGLE_USE_SWEEP_S plus one batch
#: (each batch is bounded by the 1 s statement timeout; on idx_single_use_expires a 5,000-row batch takes tens of ms).
#: SharedSync runs every batch in its own short transaction AFTER the tick has committed (fix round 1, I3): a sweep
#: never holds the tick's budget / counter row locks, and a failed batch undoes only itself.
SINGLE_USE_SWEEP_BATCHES = 4
SINGLE_USE_SWEEP_S = 0.15


def sweep_single_use_batch(conn: Any) -> int:
    """Delete at most SWEEP_LIMIT expired cc_single_use rows; returns how many."""
    cur = conn.execute(f"""DELETE FROM cc_single_use WHERE ctid = ANY(ARRAY(
                               SELECT ctid FROM cc_single_use WHERE expires_at < NOW() LIMIT {SWEEP_LIMIT}))""")
    n = getattr(cur, "rowcount", 0)
    return n if isinstance(n, int) and n > 0 else 0


def single_use_batches(run_batch: Callable[[], Optional[int]], clock: Callable[[], float] = time.monotonic) -> int:
    """Run `run_batch` (one batch; None = stop, e.g. the lock was not got) while batches come back full, at most
    SINGLE_USE_SWEEP_BATCHES times and not after SINGLE_USE_SWEEP_S; returns the rows deleted."""
    start, total = clock(), 0
    for _ in range(SINGLE_USE_SWEEP_BATCHES):
        n = run_batch()
        if n is None:
            break
        total += n
        if n < SWEEP_LIMIT or clock() - start >= SINGLE_USE_SWEEP_S:
            break
    return total


def _sweep_single_use(conn: Any, clock: Callable[[], float] = time.monotonic) -> int:
    """Every single-use batch on `conn` in the caller's transaction (tools and tests; SharedSync commits per batch)."""
    return single_use_batches(lambda: sweep_single_use_batch(conn), clock)


def sweep_rows(conn: Any) -> None:
    """Delete expired counter and state rows, at most SWEEP_LIMIT per table: windows older than WINDOW_RETAIN_S, gauges
    of replicas silent for GAUGE_RETAIN_S (or with no heartbeat row) and replica state rows not updated for
    STATE_RETAIN_S."""
    conn.execute(f"""DELETE FROM cc_counter_windows WHERE ctid = ANY(ARRAY(
                         SELECT ctid FROM cc_counter_windows
                         WHERE window_start < EXTRACT(EPOCH FROM NOW())::bigint - {WINDOW_RETAIN_S}
                         LIMIT {SWEEP_LIMIT}))""")
    conn.execute(f"""DELETE FROM cc_counter_gauges WHERE ctid = ANY(ARRAY(
                         SELECT g.ctid FROM cc_counter_gauges g
                         LEFT JOIN cc_dataplane_replicas r ON r.replica_id = g.replica_id
                         WHERE r.replica_id IS NULL OR r.heartbeat_at < NOW() - interval '{GAUGE_RETAIN_S} seconds'
                         LIMIT {SWEEP_LIMIT}))""")
    conn.execute(f"""DELETE FROM cc_dataplane_replica_state WHERE ctid = ANY(ARRAY(
                         SELECT ctid FROM cc_dataplane_replica_state
                         WHERE updated_at < NOW() - interval '{STATE_RETAIN_S} seconds' LIMIT {SWEEP_LIMIT}))""")


def sweep(conn: Any) -> None:
    """Every expired shared row in the caller's transaction: `sweep_rows` and the single-use batches. Run by one
    replica at a time. SharedSync does the same in short transactions of its own after the tick."""
    sweep_rows(conn)
    _sweep_single_use(conn)


# --- single-use values across replicas (SO15): gateway nonces and hop markers ----------------------------------------

SINGLE_USE_KEY_ENV = "CC_SINGLE_USE_KEY"
#: A value is held this long (as the per-replica set: an assertion or marker is valid for |now - iat| <= 60 s).
SINGLE_USE_TTL_S = 120
#: Added to the stored expiry (not to the TTL the caller checks): a replica whose clock runs up to 30 s behind still
#: finds the row for as long as its own TTL window admits the value.
SINGLE_USE_SKEW_S = 30
#: The insert's server-side statement timeout, and the client's deadline for the whole insert (pool wait, round
#: trips, a stalled link the server never hears from): past it the answer is "timeout" (refuse, never admit).
SINGLE_USE_STATEMENT_MS = 250
SINGLE_USE_DEADLINE_S = 0.275
#: At most this many inserts wait on the database at once; more are answered "error" at once (a stalled link never
#: piles up threads or requests).
SINGLE_USE_MAX_PENDING = 16
SINGLE_USE_OUTCOMES = ("inserted", "conflict", "error", "timeout")
#: The single-use kinds (cc_scale::single_use::Kind): gateway nonces, hop markers, governed handoff package ids (C3 R4
#: AG25).
SINGLE_USE_KINDS = ("nonce", "hop", "handoff")
_SINGLE_USE_SQL = ("INSERT INTO cc_single_use (kind, value_digest, expires_at) "
                   "VALUES (%s, %s, NOW() + make_interval(secs => %s + %s)) "
                   "ON CONFLICT (kind, value_digest) DO UPDATE SET expires_at = EXCLUDED.expires_at "
                   "WHERE cc_single_use.expires_at < NOW() RETURNING 1")


def single_use_key(env: Optional[dict] = None, checkpoint_key: Optional[str] = None) -> Optional[str]:
    """The install single-use key (64 lower-case hex), the same on every replica (SO15, SO27): `CC_SINGLE_USE_KEY`
    when set (a malformed value is no key: the store then refuses every value), else derived from the checkpoint key
    (`cc_scale::single_use::derive_key`), else None. Never logged."""
    from context_compiler import _core
    raw = ((os.environ if env is None else env).get(SINGLE_USE_KEY_ENV) or "").strip()
    if raw:
        return raw.lower() if _HEX64.fullmatch(raw) else None
    if checkpoint_key:
        try:
            return _core.scale_single_use_derive_key(str(checkpoint_key).strip())
        except Exception:  # noqa: BLE001 - a bad checkpoint key: no single-use key
            return None
    return None


def stored_conversation(workspace: str, conversation: str, key: Optional[str], shared: bool = True,
                        force: bool = False) -> str:
    """The conversation id a shared-mode row stores (C3 R3 SO24: trace rows, spans, prompt usage, ask-first events,
    run projects): `cc_scale` keyed digest of (workspace, conversation) under the single-use key (16 hex, the same on
    every replica), so two workspaces with the same first message never share an id and no row holds the unkeyed
    first-message key. Local mode (`shared` false) and an empty conversation: unchanged. No key or a fault: ""
    (left out, never the unkeyed key). `force` digests in local mode too (the pseudonymous works-council modes)."""
    if not (shared or force) or not conversation:
        return conversation or ""
    if not key:
        return ""
    from context_compiler import _core
    try:
        return _core.scale_conversation_digest(key, str(workspace), str(conversation))
    except Exception:  # noqa: BLE001 - a malformed key: left out
        return ""


_CONVERSATION_KEY: list = []  # [key or None], read once per process


def conversation_key(env: Optional[dict] = None) -> Optional[str]:
    """The single-use key `stored_conversation` digests with (`single_use_key` over CC_SINGLE_USE_KEY, else the
    checkpoint key), read once per process. None when there is none."""
    if not _CONVERSATION_KEY:
        try:
            from context_compiler.checkpoint import load_key
            ck = load_key("postgres")[0]
        except Exception:  # noqa: BLE001 - no checkpoint key
            ck = None
        _CONVERSATION_KEY.append(single_use_key(env, ck))
    return _CONVERSATION_KEY[0]


class PostgresSingleUse:
    """The shared single-use store (`cc_single_use`): `insert(kind, value)` writes the value's keyed digest
    (`cc_scale::single_use::digest`, 16 bytes: no raw value at rest) with `INSERT ... ON CONFLICT DO NOTHING`
    semantics (an expired, not yet swept row counts as absent, as in the local set) and answers what happened:
    "inserted", "conflict", "error" (no key, no connection, any failure) or "timeout" (the 250 ms statement timeout,
    or the client deadline). It never raises; the caller maps the answer with `cc_scale::single_use::decide`.

    Each insert runs on a worker thread so the deadline holds even when the link drops packets (the server's
    statement timeout cannot fire for a statement it never received); an insert that finishes after the deadline
    only burns its value. One statement per value (plus the transaction's `SET LOCAL statement_timeout`)."""

    def __init__(self, pool: Any, key_hex: Optional[str], *, ttl_s: float = SINGLE_USE_TTL_S,
                 statement_ms: int = SINGLE_USE_STATEMENT_MS, deadline_s: float = SINGLE_USE_DEADLINE_S,
                 max_pending: int = SINGLE_USE_MAX_PENDING):
        self._pool, self._key = pool, key_hex
        self.ttl_s, self.statement_ms, self.deadline_s = float(ttl_s), int(statement_ms), float(deadline_s)
        # Stalled inserts each hold a connection of `pool` (the identity pool, shared with the request path): keep
        # them two below its size, so a stalled link never takes every connection.
        size = getattr(pool, "max_size", None)
        cap = max(1, size - 2) if isinstance(size, int) and size > 0 else int(max_pending)
        self.max_pending = min(int(max_pending), cap)
        self._lock = threading.Lock()
        self.pending = 0
        self.counts = {o: 0 for o in SINGLE_USE_OUTCOMES}

    @property
    def keyed(self) -> bool:
        return bool(self._key)

    def _count(self, outcome: str) -> str:
        with self._lock:
            self.counts[outcome] = self.counts.get(outcome, 0) + 1
        return outcome

    def _write(self, kind: str, digest: bytes, deadline: float) -> str:
        try:
            wait = max(0.001, deadline - time.monotonic())
            with self._pool.connection(timeout=wait) as conn:
                with conn.transaction():
                    conn.execute(f"SET LOCAL statement_timeout = '{self.statement_ms}ms'")
                    row = conn.execute(_SINGLE_USE_SQL, (kind, digest, self.ttl_s, float(SINGLE_USE_SKEW_S))).fetchone()
            return "inserted" if row else "conflict"
        except Exception as e:  # noqa: BLE001 - type name only; never a value
            name = type(e).__name__
            return "timeout" if name in ("QueryCanceled", "PoolTimeout", "LockNotAvailable") else "error"
        finally:
            with self._lock:
                self.pending -= 1

    def insert(self, kind: str, value: str) -> str:
        if not self._key or kind not in SINGLE_USE_KINDS:
            return self._count("error")
        try:
            from context_compiler import _core
            digest = bytes.fromhex(_core.scale_single_use_digest(self._key, kind, str(value)))
        except Exception:  # noqa: BLE001
            return self._count("error")
        with self._lock:
            if self.pending >= self.max_pending:
                self.counts["error"] += 1
                return "error"
            self.pending += 1
        deadline = time.monotonic() + self.deadline_s
        box: dict = {}
        done = threading.Event()

        def run() -> None:
            box["out"] = self._write(kind, digest, deadline)
            done.set()
        try:
            threading.Thread(target=run, name="cc-single-use", daemon=True).start()
        except Exception:  # noqa: BLE001 - no thread: nothing was sent
            with self._lock:
                self.pending -= 1
            return self._count("error")
        if not done.wait(max(0.0, deadline - time.monotonic())):
            return self._count("timeout")  # it may still land: the value is then burned, never admitted
        return self._count(box.get("out", "error"))

    def status(self) -> dict:
        with self._lock:
            return {"keyed": self.keyed, "pending": self.pending, **self.counts}


# --- snapshot distribution (SO11, SO13) ------------------------------------------------------------------------------

#: The notification channel of the snapshot triggers (catalog_store.SNAPSHOT_TABLES); payload `<kind>:<version>`.
SNAPSHOT_CHANNEL = "cc_snapshot"
#: The snapshot kinds: `catalog` (cc_catalog_meta.version), the others cc_rule_meta('snapshot:<kind>').
SNAPSHOT_KINDS = ("catalog", "rules", "runtime", "gateway", "mcp", "quota", "a2a")
#: The version pull: every this many seconds, all kinds in one query (a missed notification costs at most this).
PULL_S = 1.0
#: How long the pull may wait for a pooled connection, and run (seconds).
PULL_TIMEOUT_S = 1.0

_VERSIONS_SQL = """SELECT 'catalog', COALESCE((SELECT version FROM cc_catalog_meta WHERE id = 1), 0)::bigint
                   UNION ALL
                   SELECT substr(key, 10), (value ->> 'version')::bigint FROM cc_rule_meta
                   WHERE key LIKE 'snapshot:%'"""


def read_versions(conn: Any) -> dict:
    """`{kind: version}` of every SNAPSHOT_KINDS kind in one query (0 for a kind never written)."""
    out = {k: 0 for k in SNAPSHOT_KINDS}
    for kind, version in conn.execute(_VERSIONS_SQL).fetchall():
        if kind in out and version is not None:
            out[kind] = int(version)
    return out


def freshness(*, built: bool, listener_healthy: bool, invalidated: bool, confirm_age_s: Optional[float],
              check: str = "none", fail_open: bool = False) -> tuple:
    """`cc_scale`'s freshness gate (SO13) as `(action, stale)`; action "use" | "check" | "rebuild" | "deny". An input
    the core refuses answers ("deny", False), or ("use", True) for the fail-open (guard) variant."""
    from context_compiler import _core
    try:
        out = json.loads(_core.scale_freshness(json.dumps(
            {"built": bool(built), "listener_healthy": bool(listener_healthy), "invalidated": bool(invalidated),
             "confirm_age_s": confirm_age_s, "check": check, "fail_open": bool(fail_open)})))
        return str(out["action"]), bool(out["stale"])
    except Exception:  # noqa: BLE001 - an engine error is a denial (fail closed), or a stale use for the guard
        return ("use", True) if fail_open else ("deny", False)


class SnapshotHub:
    """The replica's snapshot distribution (SO11): every snapshot cache registers `(kind, invalidate)`.

    - push: the replica's `identity.AuthListener` also LISTENs `cc_snapshot` and hands each payload to `notify`
      (that kind's callbacks), and calls `reset` (every callback) on each (re)connection and recovery, as it does
      for `cc_auth`;
    - pull: every `pull_s` (1 s) one query (`read_versions`) on a pooled connection; the callbacks of every kind whose
      version moved since the last pull run (every kind on the first pull), then the pull counts as a confirmation
      (`confirm_age`: monotonic seconds since the last successful pull began).

    `healthy()` is the listener's health. `push_paused` (tests) drops pushes. Stats per kind: `version`, `age_s`
    (since its version was last confirmed by a pull or a push), `pushes`, `pulls_moved`. Ids and numbers only."""

    def __init__(self, pool: Any = None, *, listener: Any = None, pull_s: float = PULL_S,
                 clock: Callable[[], float] = time.monotonic, start: bool = True):
        self._pool, self.pull_s, self._clock = pool, float(pull_s), clock
        self._lock = threading.Lock()
        self._callbacks: dict = {k: () for k in SNAPSHOT_KINDS}
        self._kinds: dict = {k: {"version": None, "at": None, "pushes": 0, "pulls_moved": 0} for k in SNAPSHOT_KINDS}
        self._pulled: Optional[dict] = None  # the versions of the last successful pull
        self._pull_ok_at: Optional[float] = None
        self.pulls = 0
        self.pull_errors = 0
        self.resets = 0
        self.push_paused = False
        self.listener: Any = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        if listener is not None:
            self.attach(listener)
        if pool is not None and start:
            self._thread = threading.Thread(target=self._loop, name="cc-snapshot-hub", daemon=True)
            self._thread.start()

    def attach(self, listener: Any) -> None:
        """Take pushes and resets from `listener` (an AuthListener: `add_snapshot_sink`)."""
        self.listener = listener
        add = getattr(listener, "add_snapshot_sink", None)
        if add is not None:
            add(self)

    def register(self, kind: str, invalidate: Callable[[], None]) -> None:
        """Call `invalidate` when `kind`'s snapshot moves (push or pull) and on every reset."""
        if kind not in SNAPSHOT_KINDS:
            raise ValueError("unknown snapshot kind")
        with self._lock:
            self._callbacks[kind] = self._callbacks[kind] + (invalidate,)

    def healthy(self) -> bool:
        lst = self.listener
        try:
            return lst is not None and bool(lst.healthy())
        except Exception:  # noqa: BLE001 - a listener that cannot say is not healthy
            return False

    def confirm_age(self) -> Optional[float]:
        """Seconds since the last successful pull began (None: never)."""
        at = self._pull_ok_at
        return None if at is None else max(0.0, self._clock() - at)

    def _run(self, kinds: Iterable[str]) -> None:
        with self._lock:
            fns = [fn for k in kinds for fn in self._callbacks.get(k, ())]
        for fn in fns:
            try:
                fn()
            except Exception as e:  # noqa: BLE001 - a cache clear never raises into the listener or the pull
                logger.warning("snapshot invalidation failed: %s", type(e).__name__)

    def notify(self, payload: Any) -> None:
        """A `cc_snapshot` notification (`<kind>:<version>`): that kind's callbacks. A payload naming no known kind
        runs every callback (never a missed invalidation)."""
        if self.push_paused:
            return
        kind, _, raw = str(payload or "").partition(":")
        if kind not in self._callbacks:
            self._run(SNAPSHOT_KINDS)
            return
        try:
            version: Optional[int] = int(raw)
        except ValueError:
            version = None
        with self._lock:
            k = self._kinds[kind]
            k["pushes"] += 1
            k["at"] = self._clock()
            # A push of a version this replica already acted on (a pull, or an earlier push, invalidated for it) is
            # late or repeated: it carries no change, so it invalidates nothing again.
            seen = version is not None and k["version"] is not None and version <= k["version"]
            if version is not None and not seen:
                k["version"] = version
                if self._pulled is not None:
                    # The pull compares against the pushed version: a change the push delivered is not invalidated
                    # a second time by the next pull (it costs every cache a version check otherwise).
                    self._pulled[kind] = version
        if not seen:
            self._run((kind,))

    def reset(self) -> None:
        """Every callback: the listener (re)connected or recovered (a notification may have been missed)."""
        with self._lock:
            self.resets += 1
        self._run(SNAPSHOT_KINDS)

    def pull_once(self) -> list:
        """One version pull; returns the kinds that moved (every kind on the first pull). Raises when the database
        cannot answer (nothing is confirmed then)."""
        started = self._clock()
        try:
            with self._pool.connection(timeout=PULL_TIMEOUT_S) as conn:
                with conn.transaction():
                    conn.execute(f"SET LOCAL statement_timeout = {int(PULL_TIMEOUT_S * 1000)}")
                    versions = read_versions(conn)
        except Exception:
            with self._lock:
                self.pull_errors += 1
            raise
        with self._lock:
            prev = self._pulled
            moved = [k for k in SNAPSHOT_KINDS if prev is None or prev.get(k) != versions[k]]
            self._pulled = versions
            self.pulls += 1
            for k in SNAPSHOT_KINDS:
                self._kinds[k]["version"] = versions[k]
                self._kinds[k]["at"] = started
                if prev is not None and k in moved:
                    self._kinds[k]["pulls_moved"] += 1
        # Invalidate before confirming: a reader that sees the new confirmation also sees the invalidation.
        self._run(moved)
        self._pull_ok_at = started
        return moved

    def _loop(self) -> None:
        while not self._stop.is_set():
            t0 = self._clock()
            try:
                self.pull_once()
            except Exception as e:  # noqa: BLE001 - retried next second; the type name only
                logger.debug("snapshot version pull failed: %s", type(e).__name__)
            self._stop.wait(max(0.0, self.pull_s - (self._clock() - t0)))

    def versions(self) -> dict:
        """`{kind: version}` as last seen (for the replica state row)."""
        with self._lock:
            return {k: v["version"] for k, v in self._kinds.items() if v["version"] is not None}

    def status(self) -> dict:
        now = self._clock()
        with self._lock:
            kinds = {k: {"version": v["version"],
                         "age_s": None if v["at"] is None else round(max(0.0, now - v["at"]), 3),
                         "pushes": v["pushes"], "pulls_moved": v["pulls_moved"]} for k, v in self._kinds.items()}
            pulls, errors, resets = self.pulls, self.pull_errors, self.resets
        age = self.confirm_age()
        return {"listener_ok": self.healthy(), "pull_age_s": None if age is None else round(age, 3), "pulls": pulls,
                "pull_errors": errors, "resets": resets, "kinds": kinds}

    def close(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)


# ── the request path's counters (SO6-SO9, SO14): glue over the books, no decision here ──────────────────────────────
RPM_SCOPE, STREAMS_SCOPE, SUBAGENTS_SCOPE = "ws_rpm", "ws_streams", "guard_subagents"
#: The limit a count or a level is taken with when no quota bounds it (the books only count).
UNLIMITED = 2 ** 62


def quota_input(windows: Any, gauges: Any, quota: Optional[dict], workspace: Optional[str], streaming: bool,
                now: float) -> Optional[dict]:
    """The `builtin.workspace_quota` input (`GuardRequest.quota`) for a request of `workspace`, or None when the
    workspace has no quota. The facts are the books' views (counts before this request, all replicas); the limits
    are the views' limits, so while the counters are degraded the rule compares against this replica's local share
    (SO8), not the configured quota. Raises ValueError on an invalid key (the caller applies `cost_rules_fail`)."""
    if not workspace or not quota:
        return None
    rpm, streams = quota.get("rpm"), quota.get("streams")
    if rpm is None and streams is None:
        return None
    w = json.loads(windows.view(RPM_SCOPE, workspace, UNLIMITED if rpm is None else int(rpm), now))
    g = json.loads(gauges.view(STREAMS_SCOPE, workspace, UNLIMITED if streams is None else int(streams), now))
    return {"workspace": workspace,
            "facts": {"workspace_requests_per_min": int(w["count"]), "workspace_active_streams": int(g["count"])},
            "limits": {"rpm": None if rpm is None else int(w["limit"]),
                       "streams": None if streams is None else int(g["limit"])},
            "streaming": bool(streaming)}


def count_request(windows: Any, gauges: Any, workspace: Optional[str], streaming: bool, root: Optional[str],
                  now: float) -> list:
    """Count a forwarded request: `ws_rpm` for its workspace, a `ws_streams` level while its reply streams, a
    `guard_subagents` level for a subagent request (its root). Returns the `(scope, key)` levels taken, for
    `release`."""
    held = []
    if workspace:
        windows.hit(RPM_SCOPE, workspace, UNLIMITED, now)
        if streaming and gauges.enter(STREAMS_SCOPE, workspace, None, now) is None:
            held.append((STREAMS_SCOPE, workspace))
    if root and gauges.enter(SUBAGENTS_SCOPE, root, None, now) is None:
        held.append((SUBAGENTS_SCOPE, root))
    return held


def release(gauges: Any, held: Iterable[tuple]) -> None:
    """Leave the levels `count_request` took (every completion path)."""
    for scope, key in held or ():
        gauges.leave(scope, key)


def remote_subagents(gauges: Any, root: str, own: int, now: float) -> tuple:
    """`(others, live)` for `RunawayGuard.set_remote_slots`: in shared mode the other live replicas' in-flight
    subagent requests of `root` (the gauge's view less this replica's `own` level) and live 1; while degraded no
    count and the live replica count of the last read (the local share); before any read (0, 1)."""
    st = json.loads(gauges.status(now))
    if st.get("mode") == "shared":
        v = json.loads(gauges.view(SUBAGENTS_SCOPE, root, UNLIMITED, now))
        return max(0, int(v["count"]) - int(own)), 1
    if st.get("mode") == "degraded":
        return 0, max(1, int(st.get("live") or 1))
    return 0, 1


# ── readiness, drain and key agreement (SO27-SO29): glue over the checks, codes only ────────────────────────────────
#: The keys whose fingerprints replicas compare (SO27): a replica with another key mints what no other can read.
KEY_NAMES = ("checkpoint", "vault", "single_use", "token_secret")
ALLOW_KEY_MISMATCH_ENV = "CC_ALLOW_KEY_MISMATCH"
#: `/__cc_ready`'s failing check codes, in the order they are listed.
READY_CODES = ("draining", "listener_unhealthy", "policy_not_loaded", "first_tick_pending", "replica_misconfigured",
               "scale_unshared")
#: The 503 codes a replica answers proxied requests with: before its first shared tick confirmed key agreement, and
#: while its keys differ from the reference replica's.
REFUSE_NOT_READY, REFUSE_MISCONFIGURED = "replica_not_ready", "replica_misconfigured"
#: How long a draining replica keeps serving (the balancer moves traffic meanwhile), and the in-flight bound.
DRAIN_ENV, DRAIN_S, DRAIN_MAX_S, INFLIGHT_S = "CC_DRAIN_S", 10.0, 300.0, 30.0
#: How long a stopping replica waits for its in-flight requests (default INFLIGHT_S; at most the longest a stream may
#: run, the upstream overall deadline's default of one hour).
INFLIGHT_ENV, INFLIGHT_MAX_S = "CC_DRAIN_INFLIGHT_S", 3600.0
#: SO29: connections one replica may open (pool max + listener 1 + checkpoint loaders 4 + the checkpoint flusher's
#: writer 1 + the write-through writer 1), and the headroom Postgres keeps for everything else.
POOL_MAX_ENV, POOL_MAX_DEFAULT, POOL_EXTRA, POOL_HEADROOM = "CC_PROXY_POOL_MAX", 10, 9, 20
_HEX64 = re.compile(r"[0-9a-fA-F]{64}")
_FP_PERSON = b"cc-key-fp"


def key_fingerprint(material: Optional[str]) -> Optional[str]:
    """The 8-hex fingerprint of a key (None for none): `cc_scale::single_use::fingerprint` = the first 4 bytes of
    `keyed(key, "fp")` for a 64-hex key; any other secret is first reduced to 32 bytes by a personalised BLAKE2b
    (`cc-key-fp`). It tells whether two replicas hold the same key and reveals nothing of it."""
    s = str(material or "").strip()
    if not s:
        return None
    if not _HEX64.fullmatch(s):
        import hashlib
        s = hashlib.blake2b(s.encode("utf-8"), digest_size=32, person=_FP_PERSON).hexdigest()
    from context_compiler import _core
    return _core.scale_single_use_fingerprint(s.lower())


def key_fingerprints(keys: dict) -> dict:
    """`{name: fingerprint}` for the KEY_NAMES keys that are set (a key that is off is left out)."""
    out = {}
    for name in KEY_NAMES:
        fp = key_fingerprint((keys or {}).get(name))
        if fp:
            out[name] = fp
    return out


def key_mismatch(own: dict, live: Iterable[dict], replica: str, kind: str = "proxy") -> list:
    """The key names whose fingerprint differs from the reference replica's (SO27): the oldest live replica of
    `kind` that published fingerprints. A key set on one side only differs. [] when this replica is older than every
    replica that published (it is the reference), or none other did."""
    own = {k: v for k, v in (own or {}).items() if k in KEY_NAMES}
    for x in live or ():
        if x.get("replica") == replica:
            return []
        ref = x.get("key_fps") if isinstance(x.get("key_fps"), dict) else {}
        if x.get("kind", kind) != kind or not ref:
            continue
        ref = {k: v for k, v in ref.items() if k in KEY_NAMES}
        return sorted(n for n in set(own) | set(ref) if own.get(n) != ref.get(n))
    return []


def _env_flag(env: Optional[dict], name: str) -> bool:
    return ((os.environ if env is None else env).get(name) or "").strip() == "1"


def drain_s(env: Optional[dict] = None) -> float:
    """`CC_DRAIN_S` (0-300 s; the 10 s default when unset or not a number)."""
    raw = ((os.environ if env is None else env).get(DRAIN_ENV) or "").strip()
    try:
        v = float(raw) if raw else DRAIN_S
    except ValueError:
        return DRAIN_S
    return min(max(v, 0.0), DRAIN_MAX_S) if v == v else DRAIN_S


def inflight_s(env: Optional[dict] = None) -> float:
    """`CC_DRAIN_INFLIGHT_S` (0-3600 s; the 30 s default when unset or not a number): how long a stopping replica
    waits for its in-flight requests after the listener closed. A stream still open after it is ended with an error
    event (`proxy_drain`), not cut silently. The orchestrator's termination grace period must be at least
    `CC_DRAIN_S` + this + about 15 s for the final flushes, or the process is killed first."""
    raw = ((os.environ if env is None else env).get(INFLIGHT_ENV) or "").strip()
    try:
        v = float(raw) if raw else INFLIGHT_S
    except ValueError:
        return INFLIGHT_S
    return min(max(v, 0.0), INFLIGHT_MAX_S) if v == v else INFLIGHT_S


class Readiness:
    """`/__cc_ready` (SO28): ready = not draining, listener healthy, a policy snapshot loaded, the first shared tick
    committed and keys agreeing with the oldest live replica (or `CC_ALLOW_KEY_MISMATCH=1`). Each check is a callable
    the owner gives (a check that raises fails); `checks()` lists the failing codes (READY_CODES order).
    `misconfigured()` (keys differ, not allowed) is what refuses proxied requests 503 `replica_misconfigured`."""

    def __init__(self, *, listener: Callable[[], bool], policy: Callable[[], bool], tick: Callable[[], bool],
                 mismatch: Callable[[], list], env: Optional[dict] = None,
                 unshared: Optional[Callable[[], bool]] = None):
        self._listener, self._policy, self._tick, self._mismatch = listener, policy, tick, mismatch
        self._unshared = unshared  # True: the shared state is off outside the scaling test harness (not ready)
        self.allow_mismatch = _env_flag(env, ALLOW_KEY_MISMATCH_ENV)
        self._draining = threading.Event()
        self.drain_started_at: Optional[float] = None

    def drain(self) -> None:
        """Not ready from now on (SIGTERM)."""
        if not self._draining.is_set():
            self.drain_started_at = time.time()
        self._draining.set()

    @property
    def draining(self) -> bool:
        return self._draining.is_set()

    @staticmethod
    def _ok(fn: Callable[[], Any]) -> bool:
        try:
            return bool(fn())
        except Exception:  # noqa: BLE001 - a check that cannot say fails
            return False

    def mismatch(self) -> list:
        """The key names that differ from the reference replica's (whether or not allowed)."""
        try:
            return [str(n) for n in (self._mismatch() or ()) if n in KEY_NAMES]
        except Exception:  # noqa: BLE001
            return []

    def misconfigured(self) -> bool:
        return bool(self.mismatch()) and not self.allow_mismatch

    def refusal(self) -> Optional[str]:
        """The code proxied requests are refused with (503), or None to serve: `replica_not_ready` until the first
        shared tick has read the live replicas' fingerprints (key agreement is unknown before it: fail closed, even
        with CC_ALLOW_KEY_MISMATCH), then `replica_misconfigured` while the keys differ (unless allowed)."""
        if not self._ok(self._tick):
            return REFUSE_NOT_READY
        return REFUSE_MISCONFIGURED if self.misconfigured() else None

    def checks(self) -> list:
        out = []
        if self.draining:
            out.append("draining")
        if not self._ok(self._listener):
            out.append("listener_unhealthy")
        if not self._ok(self._policy):
            out.append("policy_not_loaded")
        if not self._ok(self._tick):
            out.append("first_tick_pending")
        if self.misconfigured():
            out.append("replica_misconfigured")
        if self._unshared is not None:
            try:
                unshared = bool(self._unshared())
            except Exception:  # noqa: BLE001 - a check that cannot say fails (closed)
                unshared = True
            if unshared:
                out.append("scale_unshared")
        return out

    def ready(self) -> bool:
        return not self.checks()

    def status(self) -> dict:
        """`{ready, checks, key_mismatch, allow_key_mismatch, draining}` (codes and key names only)."""
        checks = self.checks()
        return {"ready": not checks, "checks": checks, "key_mismatch": self.mismatch(),
                "allow_key_mismatch": self.allow_mismatch, "draining": self.draining}


class InFlight:
    """The requests this replica is serving (a drain waits for them, at most `inflight_s()`)."""

    def __init__(self):
        self._n = 0
        self._cv = threading.Condition()

    def enter(self) -> None:
        with self._cv:
            self._n += 1

    def leave(self) -> None:
        with self._cv:
            self._n = max(0, self._n - 1)
            if self._n == 0:
                self._cv.notify_all()

    @property
    def count(self) -> int:
        return self._n

    def wait_idle(self, timeout: float = INFLIGHT_S) -> bool:
        """True when none is left within `timeout` seconds."""
        end = time.monotonic() + max(0.0, timeout)
        with self._cv:
            while self._n > 0:
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._cv.wait(left)
        return True


def connections_per_replica(env: Optional[dict] = None) -> int:
    """SO29: `CC_PROXY_POOL_MAX` (default 10) + listener 1 + checkpoint loaders 4 + flusher writer 1 + write-through
    writers 3 (WRITE_THROUGH_WORKERS lanes)."""
    raw = ((os.environ if env is None else env).get(POOL_MAX_ENV) or "").strip()
    try:
        pool = int(raw) if raw else POOL_MAX_DEFAULT
    except ValueError:
        pool = POOL_MAX_DEFAULT
    return max(1, pool) + POOL_EXTRA


def pool_budget(conn: Any, live: int, per_replica: int) -> dict:
    """SO29 at start: `{state: ok | tight, max_connections, live, per_replica}`; tight when live x per_replica >
    max_connections - 20 (an operator must see it before Postgres refuses connections)."""
    row = conn.execute("SELECT current_setting('max_connections')::int").fetchone()
    mx, live = int(row[0]), max(1, int(live))
    tight = live * int(per_replica) > mx - POOL_HEADROOM
    return {"state": "tight" if tight else "ok", "max_connections": mx, "live": live,
            "per_replica": int(per_replica)}
