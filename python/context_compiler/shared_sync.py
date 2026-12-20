"""The shared tick (C3 R3 scale-out SO5): one replica's single transaction per 0.9 s that moves every shared counter.

`SharedSync(pool, replica_id, participants)` runs on one daemon thread ("cc-shared-sync-<replica>") with one pooled
connection and one transaction per tick (`statement_timeout = 1s`). Participants run in order — budget
(`budget_sync.BudgetSync`, today's sync steps, unchanged semantics), counters (`CountersParticipant`: flush window
deltas, upsert gauge levels, read the totals of the keys this replica holds), replica state
(`ReplicaStateParticipant`: upsert this replica's state row, read the live replicas and their key fingerprints).
A participant is any object with:

- `prepare(now) -> bool`: take its deltas (False: skip it this tick; it counted its own failure);
- `execute(conn, ctx)`: its statements, inside the tick's transaction (`ctx` is shared by the tick's participants:
  the state participant puts `live` there for the counters);
- `rolled_back(error)`: the transaction did not commit — put the deltas back (never re-sent within this tick);
- `committed(ctx)`: the transaction committed — load the read (never restore from here on);
- optional `after()` (out of the transaction, after each tick), `closing()` (before the last tick on stop) and `final()` (after it).

Any error before the commit returns rolls back and calls every prepared participant's `rolled_back`; the tick counts
`sync_errors` and keeps `last_error` (exception type only). `last_sync_at` is the clock time of the latest committed
tick and `sync_lag_ms` its duration (connection wait included). Every `sweep_s` (10 s; 30 s before Task 13) the
tick, once committed, also tries `pg_try_advisory_xact_lock(SWEEP_LOCK)` in short transactions of its own and, when it
gets it (one replica at a time), sweeps expired shared rows (`scale.sweep_rows`, then single-use batches committed one
by one): the sweep never holds the tick's row locks, and a slow or failed sweep never fails the tick.

Staleness (the budget proof, spec 14 "Sync tick"): a replica's counts reach the others within one tick to flush, one
to read and both ticks' durations: <= 2 s while ticks take <= 0.1 s. With one replica live and nothing counted, a tick
is the budget's statements, the state upsert and the live read; no counter statement is sent."""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Callable, Iterable, Optional

from context_compiler import scale

logger = logging.getLogger(__name__)

SYNC_S = 0.9
POOL_TIMEOUT_S = 1.0
STATEMENT_TIMEOUT = "1s"
#: Task 13: 10 s (was 30 s), so the single-use sweep keeps up with a busy inbound gateway
#: (scale.SINGLE_USE_SWEEP_BATCHES).
SWEEP_S = 10.0
#: The last tick of a stop is tried this many times, this far apart (a blip at shutdown loses no delta).
FINAL_TRIES, FINAL_RETRY_S = 3, 0.5
#: The advisory lock key of the sweep (any fixed 64-bit number; one sweeping replica at a time).
SWEEP_LOCK = 0x63635F7363616C65  # "cc_scale"


class CountersParticipant:
    """The counter books of one replica (`_core.ScaleWindowBook`, `_core.ScaleGaugeBook`) and their store. Holds the
    window keys this replica counted (from its deltas) for the current and previous window, so the read covers only
    held keys. Sends nothing when it holds nothing."""

    name = "counters"

    def __init__(self, replica_id: str, windows: Any, gauges: Any, store: Any = None,
                 clock: Callable[[], float] = time.time, name: Optional[str] = None):
        self.replica_id, self.windows, self.gauges = replica_id, windows, gauges
        if name:
            self.name = name  # a second book on the same tick (the proxy's auth failures)
        self.store = store if store is not None else scale.PostgresCounterStore()
        self._clock = clock
        self._held: dict = {}  # (scope, key) -> newest window_start counted here
        self._pending: Optional[dict] = None
        self._closing = False

    def prepare(self, now: Optional[float] = None) -> bool:
        t = self._clock() if now is None else now
        deltas = json.loads(self.windows.take_deltas())
        since = int(t) // 60 * 60 - 60  # the current and the previous window
        for d in deltas:
            k = (d["scope"], d["key"])
            self._held[k] = max(self._held.get(k, 0), int(d["window_start"]))
        self._held = {k: w for k, w in self._held.items() if w >= since}
        levels = json.loads(self.gauges.current())
        if self._closing:  # drain: every level of this replica reaches the database as 0
            levels = [{**lv, "value": 0} for lv in levels]
        self._pending = {"now": t, "since": since, "deltas": deltas, "levels": levels, "totals": [], "rows": []}
        return True

    def execute(self, conn: Any, ctx: dict) -> None:
        p = self._pending
        self.store.flush_windows(conn, self.replica_id, p["deltas"])
        self.store.put_gauges(conn, self.replica_id, p["levels"])
        if self._closing and hasattr(self.store, "clear_gauges"):
            self.store.clear_gauges(conn, self.replica_id)
        p["totals"] = self.store.window_totals(conn, list(self._held), p["since"])
        p["rows"] = self.store.gauge_rows(conn, self.replica_id, [(lv["scope"], lv["key"]) for lv in p["levels"]])

    def rolled_back(self, error: str) -> None:
        p, self._pending = self._pending, None
        if p and p["deltas"]:
            self.windows.restore_deltas(json.dumps(p["deltas"]))

    def committed(self, ctx: dict) -> None:
        p, self._pending = self._pending, None
        live = [x["replica"] for x in ctx.get("live") or ()] or [self.replica_id]
        try:
            self.windows.set_shared(json.dumps({"live": len(live), "totals": p["totals"]}), p["now"])
            self.gauges.set_shared(json.dumps({"replica": self.replica_id, "live": live, "rows": p["rows"]}),
                                   p["now"])
        except ValueError as e:  # a read the book refuses: the previous one ages into the local share
            logger.warning("counter read refused: %s", str(e)[:32])


    def closing(self) -> None:
        """Before the last tick of a stop (drain, SO28): that tick sets this replica's gauges to 0 (its level rows
        are deleted), so the other replicas stop counting its streams and subagent slots at once rather than 5 s
        after its heartbeat stops. Window deltas are flushed as on every tick."""
        self._closing = True


class ReplicaStateParticipant:
    """This replica's `cc_dataplane_replica_state` row and the live replicas (oldest first) with their key
    fingerprints (`live`, also put in the tick's ctx). `versions`, `key_fps` and `ready` are callables the owner sets
    (snapshot versions, 8-hex fingerprints, readiness); they default to empty / not ready."""

    name = "replica_state"

    def __init__(self, replica_id: str, kind: str = "proxy"):
        self.replica_id, self.kind = replica_id, kind
        self.versions: Callable[[], dict] = dict
        self.key_fps: Callable[[], dict] = dict
        self.ready: Callable[[], bool] = lambda: False
        #: The proxy's console-stored-key state (words only); None = not published. Read in prepare(), outside
        #: the tick's transaction; a failure publishes None and never fails the tick.
        self.stored_keys: Callable[[], Optional[dict]] = lambda: None
        self._stored_keys: Optional[dict] = None
        self.live: list = []
        #: True once a committed tick has read the live replicas (their fingerprints): key agreement is known.
        self.confirmed = False
        self._read: Optional[list] = None

    def prepare(self, now: Optional[float] = None) -> bool:
        self._read = None
        try:
            sk = self.stored_keys()
            self._stored_keys = sk if isinstance(sk, dict) else None
        except Exception as e:  # noqa: BLE001 - never fails the tick; type name only
            logger.debug("stored key state not published: %s", type(e).__name__)
            self._stored_keys = None
        return True

    def execute(self, conn: Any, ctx: dict) -> None:
        stats = ctx.get("stats") or {}
        scale.upsert_replica_state(conn, self.replica_id, kind=self.kind, versions=self.versions(),
                                   last_sync_at=stats.get("last_sync_at"), sync_lag_ms=stats.get("sync_lag_ms", 0),
                                   sync_errors=stats.get("sync_errors", 0), key_fps=self.key_fps(),
                                   ready=self.ready(), stored_keys=self._stored_keys)
        self._read = scale.read_live(conn, self.replica_id)
        ctx["live"] = self._read

    def rolled_back(self, error: str) -> None:
        self._read = None

    def committed(self, ctx: dict) -> None:
        if self._read is not None:
            self.live = self._read
            self.confirmed = True
        self._read = None


class SharedSync:
    """One replica's shared tick over `participants` (in order). Nothing here raises into a caller: `tick()` returns
    whether it committed."""

    def __init__(self, pool: Any, replica_id: str, participants: Iterable[Any], *, sync_s: float = SYNC_S,
                 sweep_s: float = SWEEP_S, clock: Callable[[], float] = time.time,
                 pool_timeout_s: float = POOL_TIMEOUT_S):
        self._pool, self.replica_id = pool, replica_id
        self.participants = list(participants)
        self.sync_s, self.sweep_s, self._clock, self.pool_timeout_s = float(sync_s), float(sweep_s), clock, \
            float(pool_timeout_s)
        self.sync_errors = 0
        self.sweeps = 0
        self.last_error: Optional[str] = None
        self.last_sync_at: Optional[float] = None
        self.sync_lag_ms = 0
        self._sweep_at = 0.0  # monotonic time of the latest sweep attempt (0: due at the first tick)
        self._lock = threading.Lock()  # one tick at a time (the thread, a test, stop's last tick)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _sweep(self, conn: Any) -> None:
        """After the tick committed (fix round 1, I3): one short transaction for the counter / state rows, then each
        single-use batch in its own, each under the advisory lock and the statement timeout. The tick's row locks
        are already released; a failed or slow batch undoes only itself."""
        if time.monotonic() - self._sweep_at < self.sweep_s:
            return
        self._sweep_at = time.monotonic()

        def locked() -> bool:
            conn.execute(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
            got = conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (SWEEP_LOCK,)).fetchone()
            return bool(got and got[0])
        try:
            with conn.transaction():
                if not locked():
                    return
                scale.sweep_rows(conn)

            def batch() -> Optional[int]:
                with conn.transaction():
                    return scale.sweep_single_use_batch(conn) if locked() else None
            scale.single_use_batches(batch)
            self.sweeps += 1
        except Exception as e:  # noqa: BLE001 - type name only
            logger.warning("shared sweep failed (non-fatal): %s", type(e).__name__)

    def tick(self) -> bool:
        """One transaction over every participant. True when it committed."""
        with self._lock:
            started, t0 = self._clock(), time.monotonic()
            prepared = []
            ctx: dict = {"replica": self.replica_id,
                         "stats": {"last_sync_at": self.last_sync_at, "sync_lag_ms": self.sync_lag_ms,
                                   "sync_errors": self.sync_errors}}
            committed = finished = False
            try:
                for p in self.participants:
                    if p.prepare(started):
                        prepared.append(p)
                with self._pool.connection(timeout=self.pool_timeout_s) as conn:
                    with conn.transaction():  # one transaction, even on an autocommit connection
                        conn.execute(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
                        for p in prepared:
                            p.execute(conn, ctx)
                    committed = True
                    # the read reaches the books before any sweep runs (the sweep never delays it, fix round 1, I3)
                    finished = True  # set first: an interrupt inside _committed never re-applies a read
                    self._committed(prepared, ctx, started, t0)
                    self._sweep(conn)  # after the commit, in transactions of its own (never fails the tick)
            except Exception as e:  # noqa: BLE001 - type name only
                if not committed:
                    self._rolled_back(prepared, type(e).__name__)
                    return False
                logger.warning("shared tick: connection not returned cleanly (the read stands): %s",
                               type(e).__name__)
            except BaseException:  # interrupted: finish every participant as far as the tick got (locks), re-raise
                if committed:
                    if not finished:
                        self._committed(prepared, ctx, started, t0)
                else:
                    self._rolled_back(prepared, "interrupted")
                raise
            if not finished:
                self._committed(prepared, ctx, started, t0)
            return True

    def _rolled_back(self, prepared: list, error: str) -> None:
        for p in prepared:
            try:
                p.rolled_back(error)
            except Exception as e:  # noqa: BLE001
                logger.warning("shared tick: %s restore failed: %s", getattr(p, "name", "?"), type(e).__name__)
        self.sync_errors += 1
        if error != self.last_error:
            logger.warning("shared tick failed (non-fatal; counters go stale after 5 s): %s", error)
        self.last_error = error

    def _committed(self, prepared: list, ctx: dict, started: float, t0: float) -> None:
        for p in prepared:
            try:
                p.committed(ctx)
            except Exception as e:  # noqa: BLE001
                logger.warning("shared tick: %s apply failed: %s", getattr(p, "name", "?"), type(e).__name__)
        if self.last_error is not None:
            logger.warning("shared tick recovered")
        self.last_error = None
        self.last_sync_at = started
        self.sync_lag_ms = int(round((time.monotonic() - t0) * 1000))  # the tick, never the sweep after it

    def _after(self, hook: str) -> None:
        for p in self.participants:
            fn = getattr(p, hook, None)
            if fn is None:
                continue
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                logger.warning("shared tick: %s %s failed: %s", getattr(p, "name", "?"), hook, type(e).__name__)

    def _run_tick(self) -> None:
        try:
            self.tick()
            self._after("after")
        except Exception as e:  # noqa: BLE001 - the thread never dies
            logger.warning("shared tick failed: %s", type(e).__name__)

    def _loop(self) -> None:
        next_at = time.monotonic()
        while not self._stop.is_set():
            self._run_tick()
            next_at += self.sync_s
            delay = next_at - time.monotonic()
            if delay < 0:  # fell behind (a slow database): restart the schedule, do not burst
                next_at, delay = time.monotonic(), 0.0
            self._stop.wait(delay)
        # Last tick on a clean stop: a replica that stops loses nothing it could still write. Participants'
        # `closing()` first (the counters write their levels as 0); a failed last tick is retried (FINAL_TRIES).
        self._after("closing")
        for i in range(FINAL_TRIES):
            if self._final_tick():
                break
            if i + 1 < FINAL_TRIES:
                time.sleep(FINAL_RETRY_S)
        self._after("final")

    def _final_tick(self) -> bool:
        try:
            ok = self.tick()
            self._after("after")
            return ok
        except Exception as e:  # noqa: BLE001
            logger.warning("shared tick failed: %s", type(e).__name__)
            return False

    def start(self) -> "SharedSync":
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name=f"cc-shared-sync-{self.replica_id}"[:64],
                                            daemon=True)
            self._thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)

    def status(self) -> dict:
        """`{sync_errors, last_error, last_sync_age_s, sync_lag_ms, sweeps}` (numbers and type names only)."""
        now = self._clock()
        return {"sync_errors": self.sync_errors, "last_error": self.last_error,
                "last_sync_age_s": None if self.last_sync_at is None else round(max(0.0, now - self.last_sync_at), 3),
                "sync_lag_ms": self.sync_lag_ms, "sweeps": self.sweeps}
