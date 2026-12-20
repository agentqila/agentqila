"""Workspace budgets on one proxy replica (C3 R2 slice 4, spec 6.2 and 6.4): the budget book, the shared-counter
sync, the per-minute outcome counts and the status the proxy reports. I/O only: every decision is the book's
(`budgets.Book` over cc-rules' `budget.rs`); this module moves its deltas to `cc_budget_ledger`, reads the budgets,
the org's fail mode and the period's totals back (`cost_store`), and keeps counts.

The sync (`sync_once`, every `sync_s` = 0.9 s on the daemon thread "cc-budget-sync"), one pooled connection, one
transaction, `statement_timeout = 1s`:

1. `take_deltas()`; add them to this replica's ledger rows (`cost_store.flush`);
2. read the budgets, `cost_rules_fail`, the budgeted workspaces' names and the ledger totals of the current period
   (and the previous one during the first hour of a period, so late deltas are seen) (`cost_store.read_book`);
3. commit (an explicit transaction block, so this holds on an autocommit pool too); then `load()` and
   `set_shared()` the read, stamped with the time the sync started (before the connection wait).

On any error before the commit returns: `restore_deltas()`, roll back, `sync_errors += 1`; the book goes stale after
5 s (budget.rs), so the org's fail mode answers. The flush is additive, not idempotent, so the same deltas are never
re-sent in a second transaction within one sync: they go back to the book and the next sync flushes them with any
new ones. (A commit that fails after the server committed it therefore counts up to one tick twice: an over-count,
never a fail-open; the cost page's reconciliation shows it.) An error once the commit returned (giving the connection
back, `load`, `set_shared`) never restores: the deltas are in the ledger.

A book the binding reports broken is replaced by a new one holding the last budget set it loaded and the last read
(with that read's time, so it goes stale on schedule) plus the old book's unflushed deltas; known exhaustion thus
survives a rebuild even with the database down. A book that never loaded a budget set answers every check with the
fail mode (`budget_unknown` while the mode is unknown: open), never `no_budget`.

Propagation (spec 14, "Sync tick"): a replica's spend reaches the others within 1.8 s + d_A + d_B and a budget change
within 0.9 s + d_B, d being one tick's duration; <= 2 s while ticks take <= 0.1 s. Records hold workspace ids,
outcomes and numbers only; errors are logged by exception type only."""
from __future__ import annotations

import logging
import math
import threading
import time
from typing import Any, Callable, Optional

from context_compiler import budgets
from context_compiler import cost_store

logger = logging.getLogger(__name__)

#: The tick. Spec 6.2 says 1 s; spend must reach every replica within 2 s = one tick to flush + one tick to read
#: + both syncs' durations, so the tick leaves 0.1 s each for the syncs (spec 14 "Sync tick" states the bound).
SYNC_S = 0.9
EVENTS_S = 10.0
#: How long the sync waits for a pooled connection (it must not fall behind its 1 s tick for long).
POOL_TIMEOUT_S = 1.0
STATEMENT_TIMEOUT = "1s"
#: In the first hour of a period the previous period's totals are read too (late deltas of other replicas).
PREVIOUS_PERIOD_S = 3600.0
MAX_COUNT_KEYS = 10000
#: Status fields copied per budget into `status()["budgets"]` (ids and numbers only).
_STATUS_FIELDS = ("workspace", "period", "action", "reason", "spent_micros", "limit_micros", "pct", "enforce",
                  "warn_pct", "forecast_micros", "unflushed_micros", "unpriced_requests", "stale_s")


def periods_for(now: float) -> list:
    """The ledger periods a sync reads at `now`: the current one, and the previous one in the period's first hour."""
    p = budgets.period_of(now)
    out = [p["key"]]
    if now - p["start_s"] < PREVIOUS_PERIOD_S:
        prev = budgets.period_of(p["start_s"] - 1)["key"]
        if prev != p["key"]:
            out.append(prev)
    return out


def new_book() -> budgets.Book:
    """A book with the current price table (the dashboard's, `spend.prices_json()`)."""
    book = budgets.Book()
    book.set_prices(budgets.prices_json())
    return book


class BudgetSync:
    """One replica's budget book and its shared-counter sync. `pool` is a psycopg_pool.ConnectionPool (the proxy's);
    `replica_id` is the id this replica writes its ledger rows under. Nothing here raises into the request path."""

    def __init__(self, pool: Any, replica_id: str, *, book: Optional[budgets.Book] = None, sync_s: float = SYNC_S,
                 events_s: float = EVENTS_S, clock: Callable[[], float] = time.time,
                 pool_timeout_s: float = POOL_TIMEOUT_S):
        self._pool, self.replica_id = pool, replica_id
        self.sync_s, self.events_s, self._clock, self.pool_timeout_s = float(sync_s), float(events_s), clock, \
            float(pool_timeout_s)
        self.book: budgets.Book = book if book is not None else new_book()
        self._sync_lock = threading.Lock()  # one sync at a time (the thread, a test, stop's last sync)
        self._lock = threading.Lock()  # counts and money counters (request path)
        self._counts: dict = {}  # (minute_s, workspace, outcome) -> n, not yet upserted
        self._outcomes: dict = {}  # outcome -> n since start (status)
        self._charged = 0  # micro-dollars charged since start
        self._flushed = 0  # micro-dollars committed to the ledger (or lost with a broken book) since start
        self._workspaces: list = []  # the budgeted workspaces of the last read
        self._names: dict = {}  # budgeted workspace id -> display name, from the last read (see workspace_name)
        self._good_set: Optional[dict] = None  # the last budget set a book loaded (seeds a replacement book)
        self._shared_read: Optional[tuple] = None  # (shared totals, read time) of the last set_shared
        self._pending: Optional[dict] = None  # the sync in progress (prepare .. rolled_back / committed)
        self.sync_errors = 0
        self.event_errors = 0
        self.rebuilds = 0  # books replaced because the binding reported them broken
        self.last_error: Optional[str] = None  # exception type of the latest failed sync; None after a clean one
        self.load_error: Optional[str] = None  # the book refused the latest budget set (the previous one stays)
        self.synced_at: Optional[float] = None  # clock time of the latest complete sync
        self._events_at = self._clock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # --- the request path ----------------------------------------------------------------------------------------

    def _now(self, now: Any) -> float:
        """The clock, or the caller's time; anything that is not a number becomes NaN, which the book refuses (the
        request path never raises)."""
        if now is None:
            return self._clock()
        try:
            return float(now) if isinstance(now, (int, float)) and not isinstance(now, bool) else math.nan
        except OverflowError:
            return math.nan

    def check(self, workspace: str, now: Optional[float] = None) -> dict:
        """The book's verdict for one request of `workspace` (always well-formed; see budgets.Book.check)."""
        return self.book.check(workspace, self._now(now))

    def charge(self, workspace: str, model: str, usage: Any, now: Optional[float] = None, family: str = "") -> dict:
        """Price one reply's usage into this replica's unflushed delta: `{"ok": True, "micros": n}` or
        `{"ok": False, "error": code}`. `family`: the usage's family when known (RA32); "" detects the shape."""
        t = self._now(now)
        with self._lock:  # never into a book a rebuild already emptied (see _replace_book)
            r = self.book.charge(workspace, model, usage, t, family=family) if family else \
                self.book.charge(workspace, model, usage, t)
            if r.get("ok"):
                self._charged += int(r["micros"])
        return r

    def workspace_name(self, workspace: str) -> Optional[str]:
        """The display name of a budgeted workspace as of the last successful sync (the name a refusal or warning
        quotes); None for a workspace without a budget or before the first sync. Memory only: it never touches the
        database, so it answers on the request path and while the database is down."""
        return self._names.get(workspace)

    def count(self, workspace: str, outcome: str, now: Optional[float] = None) -> None:
        """Count one budget outcome (`cost_store.EVENT_OUTCOMES`) for the minute; upserted every `events_s`."""
        if outcome not in cost_store.EVENT_OUTCOMES or not isinstance(workspace, str) or not workspace:
            return
        t = self._now(now)
        if not math.isfinite(t):
            return
        key = (int(t) // 60 * 60, workspace[:48], outcome)
        with self._lock:
            self._outcomes[outcome] = self._outcomes.get(outcome, 0) + 1
            if key in self._counts or len(self._counts) < MAX_COUNT_KEYS:
                self._counts[key] = self._counts.get(key, 0) + 1

    # --- the sync --------------------------------------------------------------------------------------------------

    def _apply(self, book: budgets.Book, budget_set: dict, shared: dict, read_at: float) -> bool:
        """Load a read into `book`: the budget set (a refused set keeps the previous one) and the shared totals."""
        loaded = book.load(budget_set)
        if loaded.get("ok"):
            if self.load_error is not None:
                logger.warning("budget set loaded again")
            self.load_error = None
            self._good_set = budget_set
            self._workspaces = sorted({b["workspace"] for b in budget_set["budgets"]})
        elif loaded.get("error") != self.load_error:
            self.load_error = loaded.get("error")
            logger.warning("budget set refused, the previous one stays: %s", self.load_error)
        if not book.set_shared(shared, read_at).get("ok"):
            return False
        self._shared_read = (shared, read_at)
        return True

    def _replace_book(self, read: Optional[tuple] = None) -> bool:
        """A broken book (the binding answered engine_error) is replaced by a new one with the same prices, the last
        budget set and read (or `read`, a fresh one), and the old book's unflushed deltas when it can still give them
        (else they are lost, counted as flushed). The swap holds the request lock, so no charge lands in the old book
        after its deltas were taken. Returns whether `read` was applied."""
        book = new_book()
        if self._good_set is not None:
            book.load(self._good_set)
        if self._shared_read is not None:
            book.set_shared(*self._shared_read)
        applied = self._apply(book, *read) if read is not None else False
        with self._lock:
            old = self.book
            book.carry_reported(old)  # `first` stays once per replica and period across the rebuild
            deltas = old.take_deltas()
            if deltas and not book.restore_deltas(deltas).get("ok"):
                deltas = []
            carried = sum(int(d.get("micros", 0)) for d in deltas if isinstance(d, dict))
            self._flushed = max(self._flushed, self._charged - carried)
            self.book = book
        self.rebuilds += 1
        logger.warning("budget book replaced after an engine error (replica keeps syncing)")
        return applied

    def _failed(self, error: str) -> bool:
        self.sync_errors += 1
        if error != self.last_error:
            logger.warning("budget sync failed (non-fatal; counters go stale after 5 s): %s", error)
        self.last_error = error
        return False

    # The sync in four steps, so the shared tick (shared_sync.SharedSync, C3 R3 SO5) can run them inside its one
    # transaction with the other participants: prepare (take the deltas; holds the sync lock until rolled_back or
    # committed), execute (flush and read on the caller's connection, inside its transaction), then exactly one of
    # rolled_back (the transaction did not commit: the deltas go back) or committed (load the read). sync_once runs
    # them in a transaction of its own; the semantics are the same either way.

    name = "budget"

    def prepare(self, now: Optional[float] = None) -> bool:
        """Take this replica's deltas for one sync. False (the failure already counted, the lock released) when the
        book is broken with nothing to take; True means execute, then rolled_back or committed, must follow."""
        self._sync_lock.acquire()
        try:
            if self.book.broken:
                self._replace_book()
            book = self.book
            t = self._clock()
            periods = periods_for(t)
            deltas = book.take_deltas()
            if book.broken and not deltas:  # nothing was taken (or nothing to take): nothing to restore
                self._replace_book()
                self._failed("engine_error")
                self._sync_lock.release()
                return False
            self._pending = {"book": book, "now": t, "periods": periods, "deltas": deltas, "snap": None}
            return True
        except BaseException:
            self._sync_lock.release()
            raise

    def execute(self, conn: Any, ctx: Optional[dict] = None) -> None:
        """Flush the taken deltas to this replica's ledger rows and read the budget set and totals back (the caller's
        transaction)."""
        p = self._pending
        cost_store.flush(conn, self.replica_id, p["deltas"])
        p["snap"] = cost_store.read_book(conn, p["periods"])

    def rolled_back(self, error: str) -> bool:
        """The transaction did not commit: the deltas go back to the book, never re-sent in this sync. False."""
        p, self._pending = self._pending, None
        try:
            if p["deltas"]:
                p["book"].restore_deltas(p["deltas"])
            return self._failed(error)
        finally:
            self._sync_lock.release()

    def committed(self, ctx: Optional[dict] = None) -> bool:
        """The transaction committed: the deltas are in the ledger (never restored from here on); load the read.
        True when the book is fresh."""
        p, self._pending = self._pending, None
        try:
            book, now, periods, deltas, snap = p["book"], p["now"], p["periods"], p["deltas"], p["snap"]
            with self._lock:
                self._flushed += sum(int(d.get("micros", 0)) for d in deltas if isinstance(d, dict))
            read = ({"fail": snap["fail"], "budgets": snap["budgets"],
                     "department_budgets": snap.get("department_budgets") or []}, {"periods": periods, "totals": snap["totals"]},
                    now)
            names = snap.get("names")
            if isinstance(names, dict):  # replaced as a whole: a renamed or deleted budget reads as such
                self._names = {k: v for k, v in names.items() if isinstance(k, str) and isinstance(v, str) and v}
            if book.broken:  # broken meanwhile (a request saw an engine error): a new book with this read
                ok = self._replace_book(read)
            else:
                ok = self._apply(book, *read)
            if not ok:
                return self._failed("engine_error")
            if self.last_error is not None:
                logger.warning("budget sync recovered")
            self.last_error = None
            self.synced_at = now
            return True
        finally:
            self._sync_lock.release()

    def after(self) -> None:
        """Out of the transaction, after each tick: the per-minute outcome counts every `events_s`."""
        if self._clock() - self._events_at >= self.events_s:
            self.flush_events()

    def final(self) -> None:
        """After the last tick on a clean stop: the outcome counts."""
        self.flush_events()

    def sync_once(self) -> bool:
        """Flush this replica's deltas, read the budgets, fail mode and period totals back, in one transaction, then
        load them into the book. True when the book is fresh."""
        if not self.prepare():
            return False
        committed = False
        try:
            with self._pool.connection(timeout=self.pool_timeout_s) as conn:
                with conn.transaction():  # one transaction, even on an autocommit connection
                    conn.execute(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
                    self.execute(conn)
                committed = True
        except Exception as e:  # noqa: BLE001 - type name only
            if not committed:  # rolled back: the deltas go back to the book, never re-sent in this sync
                return self.rolled_back(type(e).__name__)
            logger.warning("budget sync: connection not returned cleanly (the read stands): %s", type(e).__name__)
        except BaseException:  # the lock must not stay taken: finish the sync as far as it got, then re-raise
            if committed:
                self.committed()
            else:
                self.rolled_back("interrupted")
            raise
        return self.committed()

    def flush_events(self) -> bool:
        """Upsert the per-minute outcome counts into `cc_budget_events` (own transaction). On a failure before the
        commit the counts go back to memory."""
        with self._lock:
            counts, self._counts = self._counts, {}
        self._events_at = self._clock()
        if not counts:
            return True
        committed = False
        try:
            with self._pool.connection(timeout=self.pool_timeout_s) as conn:
                with conn.transaction():
                    conn.execute(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
                    cost_store.upsert_events(conn, counts)
                committed = True
        except Exception as e:  # noqa: BLE001
            if committed:
                return True
            with self._lock:
                for k, n in counts.items():
                    if k in self._counts or len(self._counts) < MAX_COUNT_KEYS:
                        self._counts[k] = self._counts.get(k, 0) + n
            self.event_errors += 1
            logger.warning("budget event counts not written (non-fatal): %s", type(e).__name__)
            return False
        return True

    def _tick(self) -> None:
        try:
            self.sync_once()
            if self._clock() - self._events_at >= self.events_s:
                self.flush_events()
        except Exception as e:  # noqa: BLE001 - the thread never dies
            logger.warning("budget sync tick failed: %s", type(e).__name__)

    def _loop(self) -> None:
        next_at = time.monotonic()
        while not self._stop.is_set():
            self._tick()
            next_at += self.sync_s
            delay = next_at - time.monotonic()
            if delay < 0:  # fell behind (a slow database): restart the schedule, do not burst
                next_at, delay = time.monotonic(), 0.0
            self._stop.wait(delay)
        # Last flush on a clean stop: a replica that stops loses nothing it could still write.
        self._tick()
        self.flush_events()

    def start(self) -> "BudgetSync":
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="cc-budget-sync", daemon=True)
            self._thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)

    # --- status ------------------------------------------------------------------------------------------------------

    def status(self) -> dict:
        """`/__cc_status.budgets`: `{enabled, fail, synced_age_s, sync_errors, budgets, unflushed_usd, outcomes}`
        (plus `load_error`, `last_error`, `rebuilds`, `event_errors`); ids and numbers only."""
        now = self._clock()
        book = self.book
        rows = []
        for ws in list(self._workspaces):
            s = book.status(ws, now)
            rows.append({k: s.get(k) for k in _STATUS_FIELDS})
        with self._lock:
            unflushed = max(0, self._charged - self._flushed)
            outcomes = dict(sorted(self._outcomes.items()))
        return {"enabled": True, "fail": book.fail,
                "synced_age_s": None if self.synced_at is None else round(max(0.0, now - self.synced_at), 3),
                "sync_errors": self.sync_errors, "budgets": rows, "unflushed_usd": round(unflushed / 1e6, 6),
                "outcomes": outcomes, "load_error": self.load_error, "last_error": self.last_error,
                "rebuilds": self.rebuilds, "event_errors": self.event_errors}
