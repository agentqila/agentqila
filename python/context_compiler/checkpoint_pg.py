"""The shared-mode compile checkpoint store (C3 R3 cache recovery, plan CR9-CR15, CR22): Postgres I/O only.

The rows are `cc_checkpoint_conversations` / `cc_checkpoint_pins` (catalog_store's `-- C3 R3 cache recovery` block):
keyed digests, levels, sentence positions and times, never content (CR2). What a row means, and whether it may be
used, is Rust's business (`cc_checkpoint::rows`, through `_core.checkpoint_load_rows` / `checkpoint_drain`); this
module only runs the SQL.

- **Reads** (`load`): lazily, once per conversation per process, on its first request. The read runs on a small pool
  of loader threads, each with its own connection (`statement_timeout` = the deadline), and the request waits at most
  `load_deadline_s` (250 ms). A slow, locked or unreachable database, or every loader being busy, gives that request
  a cold start; the caller retries after a back-off. A read that completes after the deadline is still applied (the
  book never lets a loaded pin override what this process already compiled).
- **Writes** (`write`): one transaction per flush. Conversations are written in (workspace, scope id) order and each
  conversation row is locked before its pins (one global lock order: concurrent replicas never deadlock). A new pin is
  `INSERT … ON CONFLICT DO NOTHING` (first writer wins); a pin replaced after a verified mismatch overwrites exactly the
  value it replaced (`ON CONFLICT DO UPDATE … WHERE out = <old>`), never a different one another writer stored. The
  conversation row's `last_used_at` / `expires_at` only move forward; a new compat fingerprint (a compiler upgrade)
  takes the row over and drops the old epoch's pins. Rows are written only for a workspace that exists; the org comes
  from `cc_workspaces`, never from the caller.
- **Sweeper** (`sweep`): one replica at a time (`pg_try_advisory_xact_lock`): drops expired conversations, other-compat
  conversations of this namespace unused for `COMPAT_GRACE_S` (a rolling upgrade keeps both epochs meanwhile), then
  enforces the per-workspace caps by dropping the least recently used conversations. Rows a writer holds are skipped
  (`SKIP LOCKED`), so the sweeper never waits on or deadlocks with a flush.

Every query names its workspace (and the store's namespace); RLS policies for these tables come with isolation part 2.
"""
from __future__ import annotations

import concurrent.futures
import json
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Optional

#: The read deadline of a request (CR11).
LOAD_DEADLINE_S = 0.25
#: Per workspace (CR12): pins and conversations kept by the sweeper.
MAX_WORKSPACE_PINS = 2_000_000
MAX_WORKSPACE_CONVERSATIONS = 20_000
#: Other-compat conversations are kept this long after their last use (a rolling upgrade runs both compilers).
COMPAT_GRACE_S = 600
#: The sweeper's advisory lock key ("cc_ckpt").
SWEEP_LOCK_KEY = 0x63635F636B7074
#: Rows one sweeper statement deletes (it loops up to SWEEP_MAX_ROUNDS times per step).
SWEEP_BATCH = 5_000
SWEEP_MAX_ROUNDS = 40
LOADERS = 4
CONNECT_TIMEOUT_S = 2
WRITE_TIMEOUT_MS = 5_000
SWEEP_TIMEOUT_MS = 30_000

_CONV = "cc_checkpoint_conversations"
_PINS = "cc_checkpoint_pins"
_KEY = "workspace_id = %(ws)s AND namespace = %(ns)s AND scope_id = %(sid)s"

_LOAD_CONV = f"""SELECT workspace_id, scope_id, compat, EXTRACT(EPOCH FROM last_used_at)::bigint,
    EXTRACT(EPOCH FROM expires_at)::bigint FROM {_CONV} WHERE {_KEY}"""
_LOAD_PINS = f"""SELECT item, level, mask, out, EXTRACT(EPOCH FROM created_at)::bigint FROM {_PINS} WHERE {_KEY}"""

_LOCK_CONV = f"SELECT compat FROM {_CONV} WHERE {_KEY} FOR UPDATE"
_SEEN = "cc_checkpoint_seen"
#: Record-once rows (Task 8): one per instance, opaque keyed digests (`cc_checkpoint::seen::payload_to_rows`).
_LOAD_SEEN = f"SELECT instance, last_order, seen, updated_at FROM {_SEEN} WHERE {_KEY} ORDER BY instance"
#: The guard's view of the conversation's last call (CR17): ids and a flag, never content.
_LOAD_META = f"SELECT model, uses_1h FROM {_CONV} WHERE {_KEY}"
_SET_META = f"UPDATE {_CONV} SET model = %(model)s, uses_1h = %(u1h)s WHERE {_KEY}"
_UPSERT_SEEN = f"""INSERT INTO {_SEEN} (workspace_id, namespace, scope_id, instance, last_order, seen, updated_at)
    VALUES (%(ws)s, %(ns)s, %(sid)s, %(i)s, %(lo)s, %(seen)s, %(ts)s)
    ON CONFLICT (workspace_id, namespace, scope_id, instance) DO UPDATE SET
        last_order = EXCLUDED.last_order, seen = EXCLUDED.seen, updated_at = %(ts)s"""
_UPSERT_CONV = f"""INSERT INTO {_CONV} (org_id, workspace_id, namespace, scope_id, compat, last_used_at, expires_at)
    SELECT w.org_id, w.workspace_id, %(ns)s, %(sid)s, %(compat)s, to_timestamp(%(lu)s), to_timestamp(%(ex)s)
    FROM cc_workspaces w WHERE w.workspace_id = %(ws)s
    ON CONFLICT (workspace_id, namespace, scope_id) DO UPDATE SET
        pin_count = CASE WHEN {_CONV}.compat = EXCLUDED.compat THEN {_CONV}.pin_count ELSE 0 END,
        compat = EXCLUDED.compat,
        last_used_at = GREATEST({_CONV}.last_used_at, EXCLUDED.last_used_at),
        expires_at = GREATEST({_CONV}.expires_at, EXCLUDED.expires_at)"""
#: A conversation row for record-once rows that arrive before any pin does (a first request that added no pin).
_ENSURE_CONV = _UPSERT_CONV.split("    ON CONFLICT")[0] + "    ON CONFLICT (workspace_id, namespace, scope_id) DO NOTHING"
_INSERT_PINS = f"""INSERT INTO {_PINS} (workspace_id, namespace, scope_id, item, level, mask, out, created_at)
    SELECT %(ws)s, %(ns)s, %(sid)s, t.item, t.level, t.mask, t.out, to_timestamp(t.at)
    FROM unnest(%(items)s::bytea[], %(levels)s::smallint[], %(masks)s::bytea[], %(outs)s::bytea[], %(ats)s::bigint[])
        AS t(item, level, mask, out, at)
    ORDER BY t.item
    ON CONFLICT (workspace_id, namespace, scope_id, item) DO NOTHING"""
_REPLACE_PIN = f"""INSERT INTO {_PINS} (workspace_id, namespace, scope_id, item, level, mask, out, created_at)
    VALUES (%(ws)s, %(ns)s, %(sid)s, %(item)s, %(level)s, %(mask)s, %(out)s, to_timestamp(%(at)s))
    ON CONFLICT (workspace_id, namespace, scope_id, item) DO UPDATE SET
        level = EXCLUDED.level, mask = EXCLUDED.mask, out = EXCLUDED.out, created_at = EXCLUDED.created_at
    WHERE {_PINS}.out = %(old)s
    RETURNING (xmax = 0)"""

# ── Across replicas (C3 R3 SO16, SO18) ──
#: Read-through: the conversation row (with the guard's view) and only the pins this replica lacks, in one statement.
_READ_ITEMS = f"""SELECT c.workspace_id, c.scope_id, c.compat, EXTRACT(EPOCH FROM c.last_used_at)::bigint,
    EXTRACT(EPOCH FROM c.expires_at)::bigint, c.model, c.uses_1h,
    p.item, p.level, p.mask, p.out, EXTRACT(EPOCH FROM p.created_at)::bigint
    FROM {_CONV} c LEFT JOIN {_PINS} p ON p.workspace_id = c.workspace_id AND p.namespace = c.namespace
        AND p.scope_id = c.scope_id AND p.item = ANY(%(items)s::bytea[])
    WHERE c.workspace_id = %(ws)s AND c.namespace = %(ns)s AND c.scope_id = %(sid)s"""
#: Read-through: the conversation's record-once rows when another replica wrote them after `since` (all instances,
#: latest wins: one write replaces them together), else nothing.
_READ_SEEN_NEWER = f"""SELECT instance, last_order, seen, updated_at FROM {_SEEN} WHERE {_KEY}
    AND EXISTS (SELECT 1 FROM {_SEEN} n WHERE n.workspace_id = %(ws)s AND n.namespace = %(ns)s
                AND n.scope_id = %(sid)s AND (%(since)s::timestamptz IS NULL OR n.updated_at > %(since)s::timestamptz))
    ORDER BY instance"""
#: Write-through statement timeout: a write that is not done by then is retried by the 1 s flusher.
WRITE_THROUGH_TIMEOUT_MS = 2_000
#: Write-throughs queued at once; more fall back to the flusher at once (counted late).
WRITE_THROUGH_MAX_QUEUED = 64
#: Write-through lanes (threads, each with its own connection) per replica; a conversation always uses one lane.
WRITE_THROUGH_WORKERS = 3
#: Seen marks (the database time of this replica's copy of a conversation's record-once rows) kept, oldest dropped.
SEEN_MARKS_MAX = 20_000

#: Delete up to SWEEP_BATCH conversations matching `{where}`, locking them in key order and skipping locked ones.
_SWEEP_DELETE = f"""DELETE FROM {_CONV} c USING (
    SELECT workspace_id, namespace, scope_id FROM {_CONV} WHERE {{where}}
    ORDER BY workspace_id, namespace, scope_id LIMIT {SWEEP_BATCH} FOR UPDATE SKIP LOCKED) v
    WHERE c.workspace_id = v.workspace_id AND c.namespace = v.namespace AND c.scope_id = v.scope_id"""
_OVER_CAP = f"""(workspace_id, namespace, scope_id) IN (
    SELECT workspace_id, namespace, scope_id FROM (
        SELECT workspace_id, namespace, scope_id,
               row_number() OVER w AS rn, sum(pin_count) OVER w AS cum
        FROM {_CONV}
        WINDOW w AS (PARTITION BY workspace_id ORDER BY last_used_at DESC, namespace, scope_id
                     ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)) r
    WHERE rn > %(max_convs)s OR cum > %(max_pins)s)"""


def _core():
    from context_compiler import _core
    return _core


class PgStore:
    """Rows of one namespace in the proxy's own database (`dsn`, CR9). Thread-safe: reads use the loader pool's
    connections, `write` / `sweep` one writer connection (callers serialise them, as `Checkpoint` does)."""

    def __init__(self, dsn: str, namespace: str, load_deadline_s: float = LOAD_DEADLINE_S, loaders: int = LOADERS,
                 connect_timeout_s: int = CONNECT_TIMEOUT_S):
        self.dsn = dsn
        self.namespace = namespace
        self.load_deadline_s = load_deadline_s
        self._timeout_ms = max(1, int(load_deadline_s * 1000))
        self._connect_timeout_s = max(1, int(connect_timeout_s))
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, loaders),
                                                           thread_name_prefix="cc-checkpoint-load")
        self._slots = threading.BoundedSemaphore(max(1, loaders))
        self._loaders = max(1, loaders)
        self._local = threading.local()
        self._loader_conns: set = set()  # live loader sessions (for close); a dropped one leaves it
        self._conns_lock = threading.Lock()
        self._writer: Any = None
        self._closed = False
        #: Set once `prewarm` has tried to open every loader connection (opened or not).
        self.prewarmed = threading.Event()
        # Write-through (SO16): one thread with its own connection, apart from the flusher's writer.
        # WRITE_THROUGH_WORKERS single-thread lanes, each with its own connection; a conversation always takes the same
        # lane (its writes stay in order), so a busy replica's commits overlap instead of queueing behind one another.
        self._wt_pools = [concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"cc-checkpoint-wt{i}")
                          for i in range(WRITE_THROUGH_WORKERS)]
        self._wt_conns: list = [None] * WRITE_THROUGH_WORKERS
        self._wt_queued = 0
        self._wt_lock = threading.Lock()
        # scope id -> the database time of this replica's copy of the conversation's record-once rows (SO18)
        self._seen_marks: "OrderedDict[bytes, Any]" = OrderedDict()
        self._marks_lock = threading.Lock()

    # ── connections ──────────────────────────────────────────────────────────────

    def _connect(self, timeout_ms: int) -> Any:
        import psycopg
        return psycopg.connect(self.dsn, autocommit=True, connect_timeout=self._connect_timeout_s,
                               options=f"-c statement_timeout={timeout_ms} -c lock_timeout={timeout_ms}"
                                       " -c idle_in_transaction_session_timeout=60000",
                               application_name="cc-checkpoint")

    def _loader_conn(self) -> Any:
        conn = getattr(self._local, "conn", None)
        if conn is None or conn.closed:
            conn = self._connect(self._timeout_ms)
            self._local.conn = conn
            with self._conns_lock:
                self._loader_conns.add(conn)
        return conn

    def _drop_loader_conn(self) -> None:
        conn = getattr(self._local, "conn", None)
        self._local.conn = None
        if conn is not None:
            with self._conns_lock:
                self._loader_conns.discard(conn)
            try:
                conn.close()
            except Exception:
                pass

    def _writer_conn(self) -> Any:
        if self._writer is None or self._writer.closed:
            self._writer = self._connect(WRITE_TIMEOUT_MS)
        return self._writer

    def _drop_writer(self) -> None:
        conn, self._writer = self._writer, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def prewarm(self) -> None:
        """Open every loader's connection in the background, right after open, so the first read after a restart
        does not spend its 250 ms deadline on connection setup (and start cold). Never blocks the caller and never
        raises: a database that is down only means the loaders connect on their first read, as before."""
        n = self._loaders
        barrier = threading.Barrier(n)

        def one() -> None:
            try:
                self._loader_conn()
            except Exception:
                self._drop_loader_conn()
            finally:
                try:  # hold this loader until every one has started: each connection lands on its own thread
                    barrier.wait(timeout=self._connect_timeout_s + 3)
                except threading.BrokenBarrierError:
                    pass

        def run() -> None:
            try:
                futures = [self._pool.submit(one) for _ in range(n)]
                concurrent.futures.wait(futures, timeout=self._connect_timeout_s + 5)
            except Exception:
                pass
            finally:
                self.prewarmed.set()

        threading.Thread(target=run, name="cc-checkpoint-prewarm", daemon=True).start()

    # ── reads ────────────────────────────────────────────────────────────────────

    def _read(self, scope: str, workspace: str, scope_id: bytes, now: int) -> str:
        params = {"ws": workspace, "ns": self.namespace, "sid": scope_id}
        try:
            conn = self._loader_conn()
            conv = conn.execute(_LOAD_CONV, params).fetchone()
            pins = conn.execute(_LOAD_PINS, params).fetchall() if conv is not None else []
            seen = conn.execute(_LOAD_SEEN, params).fetchall() if conv is not None else []
            meta = conn.execute(_LOAD_META, params).fetchone() if seen else None
        except Exception:
            self._drop_loader_conn()  # a timed-out or broken session is not reused
            raise
        code = _core().checkpoint_load_rows(scope, workspace, conv, pins, now)
        if seen and (code == "ok" or code == "ignored:compat"):  # what was recorded does not depend on the compiler
            # A malformed or foreign row loads nothing: the conversation is recorded again, never skipped.
            got = _core().checkpoint_load_seen(scope, workspace, int(conv[3]),
                                               [(int(i), bytes(lo or b""), bytes(sn)) for i, lo, sn, _ in seen],
                                               (meta[0] if meta else None) or None, bool(meta[1]) if meta else False)
            if got == "ok":
                self.note_seen_mark(scope_id, max(r[3] for r in seen))
        return code

    def load(self, scope: str, workspace: str, scope_id: bytes, now: int,
             on_late: Optional[Callable[[str], None]] = None) -> str:
        """Read and load one conversation within the deadline. Returns the Rust load code (`ok`, `empty`,
        `ignored:<why>`, `row_mismatch`, `bad_row`, ...) or `timeout` / `busy` (every loader in use) / `error`.
        `on_late(code)` is called with the final code of a read that missed the deadline. Never raises."""
        t0 = time.monotonic()
        if self._closed or not self._take_slot():
            return "busy"
        try:
            fut = self._pool.submit(self._read, scope, workspace, scope_id, now)
        except Exception:
            self._slots.release()
            return "error"

        def _done(f: concurrent.futures.Future) -> None:
            self._slots.release()

        fut.add_done_callback(_done)
        try:
            return fut.result(timeout=self._left(t0))
        except concurrent.futures.TimeoutError:
            if on_late is not None:
                fut.add_done_callback(lambda f: on_late("error" if f.exception() else f.result()))
            return "timeout"
        except Exception:
            return "error"

    # ── across replicas (SO16, SO18) ─────────────────────────────────────────────

    def note_seen_mark(self, scope_id: bytes, mark: Any) -> None:
        """Remember the database time of this replica's copy of a conversation's record-once rows (only forward)."""
        if mark is None:
            return
        with self._marks_lock:
            cur = self._seen_marks.pop(bytes(scope_id), None)
            self._seen_marks[bytes(scope_id)] = mark if cur is None or mark > cur else cur
            while len(self._seen_marks) > SEEN_MARKS_MAX:
                self._seen_marks.popitem(last=False)

    def _compat(self) -> Optional[bytes]:
        """This process's compiler epoch (16 bytes), the `compat` of a conversation row it creates; None when unknown."""
        try:
            c = bytes.fromhex(json.loads(_core().checkpoint_status() or "{}").get("compat", ""))
            return c if len(c) == 16 else None
        except Exception:
            return None

    def _take_slot(self) -> bool:
        """A loader slot, waiting for one to free up within the read deadline. A request that finds every loader in use
        used to go cold at once, and a conversation that goes cold on a replica keeps compiling without the shared
        pins (G1: 23 turns of one conversation differed from k = 1 on a loaded runner); the wait is part of the same
        deadline (`_left`), so a request still waits at most `load_deadline_s` in all."""
        if self._slots.acquire(blocking=False):
            return True
        return self._slots.acquire(timeout=self.load_deadline_s)

    def _left(self, t0: float) -> float:
        return max(0.0, self.load_deadline_s - (time.monotonic() - t0))

    def seen_mark(self, scope_id: bytes) -> Any:
        with self._marks_lock:
            return self._seen_marks.get(bytes(scope_id))

    def _read_items(self, scope: str, workspace: str, scope_id: bytes, items: list, now: int) -> str:
        params = {"ws": workspace, "ns": self.namespace, "sid": scope_id, "items": [bytes(i) for i in items],
                  "since": self.seen_mark(scope_id)}
        try:
            conn = self._loader_conn()
            rows = conn.execute(_READ_ITEMS, params).fetchall()
            seen = conn.execute(_READ_SEEN_NEWER, params).fetchall() if rows else []
        except Exception:
            self._drop_loader_conn()
            raise
        if not rows:
            return "empty"
        first = rows[0]
        conv = tuple(first[:5])
        pins = [tuple(r[7:12]) for r in rows if r[7] is not None]
        code = _core().checkpoint_load_rows(scope, workspace, conv, pins, now)
        if seen and code in ("ok", "ignored:compat"):
            got = _core().checkpoint_load_seen(scope, workspace, int(first[3]),
                                               [(int(i), bytes(lo or b""), bytes(sn)) for i, lo, sn, _ in seen],
                                               first[5] or None, bool(first[6]), newer=True)
            if got == "ok":
                self.note_seen_mark(scope_id, max(r[3] for r in seen))
        return code

    def read_items(self, scope: str, workspace: str, scope_id: bytes, items: list, now: int) -> str:
        """Read-through (SO16): load the pins of `items` (item digests this replica lacks) and the conversation's
        record-once rows another replica wrote since this replica's copy, within the read deadline, on a loader.
        Returns the load code (`ok`, `empty`, `ignored:<why>`, ...) or `timeout` / `busy` / `error`. Never raises;
        a late read is still applied (it never overrides what this process compiled itself)."""
        t0 = time.monotonic()
        if self._closed or not self._take_slot():
            return "busy"
        try:
            fut = self._pool.submit(self._read_items, scope, workspace, scope_id, items, now)
        except Exception:
            self._slots.release()
            return "error"
        fut.add_done_callback(lambda f: self._slots.release())
        try:
            return fut.result(timeout=self._left(t0))
        except concurrent.futures.TimeoutError:
            return "timeout"
        except Exception:
            return "error"

    def _wt_connection(self, lane: int) -> Any:
        c = self._wt_conns[lane]
        if c is None or c.closed:
            c = self._wt_conns[lane] = self._connect(WRITE_THROUGH_TIMEOUT_MS)
        return c

    def _write_through(self, conv: Any, seen: Any, lane: int = 0) -> dict:
        counts = {"conversations": 0, "pins": 0, "replaced": 0, "skipped": 0, "rows": 0}
        mark = None
        conn = self._wt_connection(lane)
        try:
            with conn.transaction():
                if conv is not None:
                    sid, ws, compat, last_used, expires, pins = conv
                    if ws:
                        self._write_conv(conn, bytes(sid), ws, bytes(compat), last_used, expires, pins, counts)
                if seen is not None:
                    mark = self._write_seen_conv(conn, seen, counts)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            self._wt_conns[lane] = None
            raise
        if mark is not None:
            self.note_seen_mark(bytes(seen[0]), mark)
        return counts

    def write_through(self, conv: Any, seen: Any) -> Optional[concurrent.futures.Future]:
        """Write-through (SO16): one conversation's drained pins (`conv`, a `checkpoint_drain` entry or None) and
        record-once rows (`seen`, a `checkpoint_drain_seen` entry or None) in one transaction on the write-through
        thread (its own connection; the same SQL and lock order as the flusher). Returns the future of the counts,
        or None when the queue is full or the store closed (the caller gives the batch back to the flusher)."""
        with self._wt_lock:
            if self._closed or self._wt_queued >= WRITE_THROUGH_MAX_QUEUED:
                return None
            self._wt_queued += 1

        sid = bytes(seen[0]) if seen is not None else bytes(conv[0]) if conv is not None else b""
        lane = (sid[0] if sid else 0) % WRITE_THROUGH_WORKERS

        def run():
            try:
                return self._write_through(conv, seen, lane)
            finally:
                with self._wt_lock:
                    self._wt_queued -= 1
        try:
            return self._wt_pools[lane].submit(run)
        except Exception:
            with self._wt_lock:
                self._wt_queued -= 1
            return None

    # ── writes ───────────────────────────────────────────────────────────────────

    def write(self, batch: list) -> dict:
        """Write one drained batch (`_core.checkpoint_drain`) in one transaction. Returns counts
        `{conversations, pins, replaced, skipped}`; raises on any database error (the caller requeues the batch)."""
        counts = {"conversations": 0, "pins": 0, "replaced": 0, "skipped": 0}
        rows = sorted(batch, key=lambda r: (r[1], bytes(r[0])))
        conn = self._writer_conn()
        try:
            with conn.transaction():
                for sid, ws, compat, last_used, expires, pins in rows:
                    if not ws:  # shared mode never checkpoints a request without a workspace (CR6)
                        counts["skipped"] += 1
                        continue
                    self._write_conv(conn, bytes(sid), ws, bytes(compat), last_used, expires, pins, counts)
        except Exception:
            self._drop_writer()
            raise
        return counts

    def _write_conv(self, conn, sid, ws, compat, last_used, expires, pins, counts) -> None:
        key = {"ws": ws, "ns": self.namespace, "sid": sid}
        # Lock order: this conversation row, then its pins (conversations in (workspace, scope id) order).
        row = conn.execute(_LOCK_CONV, key).fetchone()
        if row is not None and bytes(row[0]) != compat:
            conn.execute(f"DELETE FROM {_PINS} WHERE {_KEY}", key)  # the old compat epoch's pins
        cur = conn.execute(_UPSERT_CONV, {**key, "compat": compat, "lu": last_used, "ex": expires})
        if cur.rowcount == 0:  # no such workspace (deleted, or not this database's): nothing to keep
            counts["skipped"] += 1
            return
        counts["conversations"] += 1
        new = sorted((p for p in pins if p[5] is None), key=lambda p: bytes(p[0]))
        added = 0
        if new:
            cur = conn.execute(_INSERT_PINS, {**key, "items": [bytes(p[0]) for p in new],
                                              "levels": [p[1] for p in new],
                                              "masks": [None if p[2] is None else bytes(p[2]) for p in new],
                                              "outs": [bytes(p[3]) for p in new], "ats": [p[4] for p in new]})
            added += max(0, cur.rowcount)
        for item, level, mask, out, at, old in sorted((p for p in pins if p[5] is not None),
                                                      key=lambda p: bytes(p[0])):
            got = conn.execute(_REPLACE_PIN, {**key, "item": bytes(item), "level": level,
                                              "mask": None if mask is None else bytes(mask), "out": bytes(out),
                                              "at": at, "old": bytes(old)}).fetchone()
            if got is not None:
                counts["replaced"] += 1
                added += 1 if got[0] else 0
        counts["pins"] += added
        if added:
            conn.execute(f"UPDATE {_CONV} SET pin_count = pin_count + %(n)s WHERE {_KEY}", {**key, "n": added})

    def write_seen(self, batch: list) -> dict:
        """Write drained record-once conversations (`_core.checkpoint_drain_seen`) in one transaction, latest wins: a
        conversation's instance rows are replaced. A conversation without its conversation row (not written yet, or
        its workspace is gone) is skipped. Returns `{conversations, rows, skipped}`; raises on a database error (the
        caller requeues)."""
        counts = {"conversations": 0, "rows": 0, "skipped": 0}
        conn = self._writer_conn()
        try:
            with conn.transaction():
                marked = []
                for entry in sorted(batch, key=lambda r: (r[1], bytes(r[0]))):
                    ts = self._write_seen_conv(conn, entry, counts)
                    if ts is not None:
                        marked.append((bytes(entry[0]), ts))
        except Exception:
            self._drop_writer()
            raise
        for sid, ts in marked:
            self.note_seen_mark(sid, ts)
        return counts

    def _write_seen_conv(self, conn, entry, counts) -> Any:
        """One conversation's record-once rows (inside the caller's transaction); False when skipped or when only the
        guard's meta was written (`rows` None: this replica's instances did not change since its last write, and
        another replica may have stored newer ones since. Writing them back would undo that write, and moving this
        replica's seen mark past it would hide it from the next read-through: either way the next request records
        those pieces again, C3 G7). Returns the rows' timestamp, None when nothing was written: `clock_timestamp()` taken
        AFTER the conversation row lock, not `NOW()` (the transaction's start). Writers of one conversation are
        serialised by that lock, so these timestamps follow the commit order; with `NOW()` a write that waited for the
        lock behind another replica's long flush batch carried a time before that replica's mark, the next
        read-through (`updated_at > mark`) skipped it and the pieces were recorded twice (G7: consecutive turns on two
        replicas 0.1-0.3 s apart, no late write-through)."""
        sid, ws, last_used, expires, rows, model, uses_1h = entry
        key = {"ws": ws, "ns": self.namespace, "sid": bytes(sid)}
        if not ws:
            counts["skipped"] += 1
            return None
        if conn.execute(_LOCK_CONV, key).fetchone() is None:  # same lock order as `write`
            # The conversation's first request often adds no pin, so no `write` made its row yet: without one these
            # rows were dropped while the batch was reported written, and the next turn on another replica recorded
            # every piece of the first message again (G7: r07-00001 on one replica, r07-00002 on the next).
            compat = self._compat()
            if compat is not None and rows is not None:
                conn.execute(_ENSURE_CONV, {**key, "compat": compat, "lu": last_used, "ex": expires})
            if compat is None or rows is None or conn.execute(_LOCK_CONV, key).fetchone() is None:
                counts["skipped"] += 1  # no such workspace (deleted, or not this database's)
                return None
        if rows is None:
            if model:
                conn.execute(_SET_META, {**key, "model": model, "u1h": bool(uses_1h)})
            counts["meta"] = counts.get("meta", 0) + 1
            return None
        ts = conn.execute("SELECT clock_timestamp()").fetchone()[0]
        conn.execute(f"DELETE FROM {_SEEN} WHERE {_KEY} AND instance >= %(n)s", {**key, "n": len(rows)})
        for i, last_order, seen in rows:
            conn.execute(_UPSERT_SEEN, {**key, "i": int(i), "lo": bytes(last_order), "seen": bytes(seen),
                                           "ts": ts})
            counts["rows"] += 1
        if model:
            conn.execute(_SET_META, {**key, "model": model, "u1h": bool(uses_1h)})
        counts["conversations"] += 1
        return ts

    # ── sweeper ──────────────────────────────────────────────────────────────────

    def sweep(self, now: int, compat: bytes, max_pins: int = MAX_WORKSPACE_PINS,
              max_conversations: int = MAX_WORKSPACE_CONVERSATIONS, compat_grace_s: int = COMPAT_GRACE_S
              ) -> Optional[dict]:
        """One sweep: expired, then other-compat (this namespace, unused for `compat_grace_s`), then over-cap
        conversations (least recently used first, per workspace) are deleted with their pins. Returns the counts, or
        None when another replica holds the sweep lock. Raises on a database error."""
        conn = self._writer_conn()
        counts = {"expired": 0, "compat": 0, "capped": 0}
        try:
            with conn.transaction():
                conn.execute(f"SET LOCAL statement_timeout = {SWEEP_TIMEOUT_MS}")
                if not conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (SWEEP_LOCK_KEY,)).fetchone()[0]:
                    return None
                p = {"now": now, "ns": self.namespace, "compat": bytes(compat), "grace": compat_grace_s,
                     "max_pins": max_pins, "max_convs": max_conversations}
                steps = (("expired", "expires_at <= to_timestamp(%(now)s)"),
                         ("compat", "namespace = %(ns)s AND compat <> %(compat)s"
                                    " AND last_used_at <= to_timestamp(%(now)s - %(grace)s)"),
                         ("capped", _OVER_CAP))
                for name, where in steps:
                    for _ in range(SWEEP_MAX_ROUNDS):
                        n = conn.execute(_SWEEP_DELETE.format(where=where), p).rowcount
                        counts[name] += max(0, n)
                        if n < SWEEP_BATCH:
                            break
        except Exception:
            self._drop_writer()
            raise
        return counts

    def close(self) -> None:
        """Stop the loaders and close every connection. Idempotent."""
        if self._closed:
            return
        self._closed = True
        self._pool.shutdown(wait=False, cancel_futures=True)
        for p in self._wt_pools:
            p.shutdown(wait=False, cancel_futures=True)
        self._drop_writer()
        for i, conn in enumerate(self._wt_conns):
            self._wt_conns[i] = None
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        with self._conns_lock:
            conns, self._loader_conns = self._loader_conns, set()
        for c in conns:
            try:
                c.close()
            except Exception:
                pass


# ── operator commands (`agentqila checkpoint status | clear --store postgres`) ────────────────────────────


def stored_counts(dsn: str, namespace: str, now: int, timeout_s: float = 10.0) -> dict:
    """Counts of the shared store for `namespace` (no key needed): conversations live and expired, pins, workspaces.
    Numbers only: never a workspace id, a scope id or a digest."""
    import psycopg
    ms = int(timeout_s * 1000)
    with psycopg.connect(dsn, autocommit=True, connect_timeout=max(1, int(timeout_s)),
                         options=f"-c statement_timeout={ms}", application_name="cc-checkpoint-cli") as c:
        live, expired, workspaces = c.execute(
            "SELECT COUNT(*) FILTER (WHERE expires_at > to_timestamp(%s)),"
            " COUNT(*) FILTER (WHERE expires_at <= to_timestamp(%s)), COUNT(DISTINCT workspace_id)"
            " FROM cc_checkpoint_conversations WHERE namespace = %s", (now, now, namespace)).fetchone()
        pins = c.execute("SELECT COUNT(*) FROM cc_checkpoint_pins WHERE namespace = %s", (namespace,)).fetchone()[0]
    return {"store": "postgres", "namespace": namespace, "conversations": int(live),
            "conversations_expired": int(expired), "pins": int(pins), "workspaces": int(workspaces)}


def clear_store(dsn: str, namespace: str, workspace: Optional[str] = None, timeout_s: float = 30.0) -> int:
    """Delete the shared store's rows of `namespace` (of one workspace when given) in one transaction: pins, seen
    rows, then conversations. Returns the conversations deleted. Replicas then compile those conversations cold."""
    import psycopg
    ms = int(timeout_s * 1000)
    where, params = "namespace = %s", [namespace]
    if workspace:
        where, params = where + " AND workspace_id = %s", params + [workspace]
    with psycopg.connect(dsn, connect_timeout=10, options=f"-c statement_timeout={ms} -c lock_timeout={ms}",
                         application_name="cc-checkpoint-cli") as c:
        with c.transaction():
            c.execute(f"DELETE FROM cc_checkpoint_pins WHERE {where}", params)
            c.execute(f"DELETE FROM cc_checkpoint_seen WHERE {where}", params)
            n = c.execute(f"DELETE FROM cc_checkpoint_conversations WHERE {where}", params).rowcount
    return int(n or 0)
