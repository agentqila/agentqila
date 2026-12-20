"""Durable outbox for mandatory records (proxy-hardening plan Task 11, D7/D8).

A mandatory record (today: an LLM usage row) that cannot be written because the database is unreachable is appended
here and replayed when the database is back. The format, the live set, what is due, the order, the backoff and the
keys are Rust's (`cc_proxy_core::outbox`, bound as `_core.outbox_*` / `OutboxLiveSet`); this module only does the
file I/O (D3): append + fsync, never rewrite in place, compaction by atomic tmp + fsync + rename on open.

File rules (from the Rust module docs): split on b"\\n" only; on open, a file whose last byte is not a newline gets
one first (a torn or unterminated last line never glues onto the next append); a complete last line without a
newline still replays. A stale `.tmp` from a compaction that crashed before its rename is removed (the original file
is intact).

One process per directory: an exclusive lock file (`outbox.lock`) is taken on open; a second process gets
`OutboxLocked` (the proxy then runs without an outbox and says so in /__cc_status.recording).

Caller contract: `ack` is appended only AFTER the database committed the row; the insert is
`ON CONFLICT (idem_key) DO NOTHING`, so a crash between the commit and the `ack` replays once more, harmlessly. Each
record's key is unique per call (`new_key`): never a shared or empty discriminator.

Memory: the lines since the last compaction are kept in memory (the backlog plus its tombstones; a compaction on open
drops the dead ones). Above `max_bytes` (default 1 GiB) a record is not appended: it is counted in `dropped_full`,
`ever_full` is set and `full` reports the current state (the request still succeeds; the drop is never silent).
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
import uuid

from context_compiler import _core

logger = logging.getLogger("cc_proxy.outbox")

FILE_NAME = "outbox.cc1"
LOCK_NAME = "outbox.lock"
DEFAULT_MAX_BYTES = 1 << 30
_CHUNK_LINES = 50_000
RECOVERY_MS = 61_000  # just past the backoff cap including jitter (60 s): every scheduled retry is due
_POSIX = os.name != "nt"


def _now_ms():
    return int(time.time() * 1000)


class ConnError(Exception):
    """Raised by a replay sink when the row could not be written for a reason that is not the row's (the database
    is away, a schema problem): retried with backoff, never quarantined."""


class DataError(Exception):
    """Raised by a replay sink when the row itself is refused (a data or constraint error): retried, quarantined
    after the 5th."""


class OutboxLocked(Exception):
    """Another process holds this outbox directory."""


def _lock(path):
    """An exclusive, non-blocking lock on `path`; returns the open file (kept for the process's life)."""
    f = open(path, "a+b")
    try:
        if _POSIX:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        f.close()
        raise OutboxLocked(path) from None
    return f


class Outbox:
    def __init__(self, directory, max_bytes=DEFAULT_MAX_BYTES):
        self.dir = str(directory)
        self.path = os.path.join(self.dir, FILE_NAME)
        self.max_bytes = max_bytes
        self._lock = threading.Lock()
        self.appended = self.replayed = self.quarantined = self.dropped_full = self.corrupt = 0
        self.ever_full = False
        self._full_now = False  # the latest append was refused for size (cleared by the next one that fits)
        self._need_newline = False  # a failed append could not be truncated back: start the next on a new line
        self.append_errors = 0  # appends that failed on disk (disk full, permission denied): counted, never raised
        self._acked_unrecorded = set()  # committed keys whose ack line could not be written: not replayed again
        self.last_error = None  # a type name only
        self._conn_down = False  # the last pass stopped on a connection failure
        os.makedirs(self.dir, exist_ok=True)
        if _POSIX:
            os.chmod(self.dir, 0o700)
        self._lockfile = _lock(os.path.join(self.dir, LOCK_NAME))
        self._open()

    def close(self):
        """Release the directory lock (tests; the proxy keeps it for its life)."""
        try:
            self._lockfile.close()
        except Exception:
            pass

    # ── file ──

    def _read_lines(self):
        if not os.path.exists(self.path):
            return []
        with open(self.path, "rb") as f:
            data = f.read()
        if not data:
            return []
        parts = data.split(b"\n")
        if parts and parts[-1] == b"":
            parts.pop()
        return [p.decode("utf-8", "replace") for p in parts]

    def _open(self):
        stale = self.path + ".tmp"
        if os.path.exists(stale):  # a compaction that crashed before its rename: the original is intact
            os.remove(stale)
        if os.path.exists(self.path) and os.path.getsize(self.path):
            with open(self.path, "rb") as f:
                f.seek(-1, os.SEEK_END)
                last = f.read(1)
            if last != b"\n":  # always: a torn or unterminated last line never glues onto the next append
                with open(self.path, "ab") as g:
                    g.write(b"\n")
                    g.flush()
                    os.fsync(g.fileno())
        lines = self._read_lines()
        if lines:
            live = _core.OutboxLiveSet()
            for i in range(0, len(lines), _CHUNK_LINES):
                self.corrupt += live.feed(lines[i:i + _CHUNK_LINES], i)
            keep = {idx for idx, _ in live.live_records()}
            kept = [ln for i, ln in enumerate(lines) if i in keep]
            if len(kept) != len(lines):  # compaction: atomic rewrite of the live lines
                with open(stale, "wb") as f:
                    f.write("".join(ln + "\n" for ln in kept).encode("utf-8"))
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(stale, self.path)
                lines = kept
        self._lines = list(lines)
        self._live = _core.OutboxLiveSet()
        self._keys = {}  # live key -> kind (the running backlog, by kind)
        if self._lines:
            self._live.feed(self._lines, 0)
            self._keys = {rec[1]: rec[0] for _, rec in self._live.live_records()}
        if not os.path.exists(self.path):
            open(self.path, "ab").close()
        if _POSIX:
            os.chmod(self.path, 0o600)
        self._size = os.path.getsize(self.path)

    def _append(self, lines):
        """Append lines (one fsync for the batch) and fold them into the live set. Caller holds the lock. A disk
        error (full, permission denied) truncates the file back to its last good size, so a partial write never
        glues onto the next line, and raises OSError."""
        if not lines:
            return
        data = ("\n" if self._need_newline else "").encode() + "".join(ln + "\n" for ln in lines).encode("utf-8")
        try:
            with open(self.path, "ab") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        except OSError:
            try:
                os.truncate(self.path, self._size)
            except OSError:
                self._need_newline = True  # a partial line may be left: never glue the next record onto it
            raise
        self._need_newline = False
        first = len(self._lines)
        self._lines.extend(lines)
        self._live.feed(lines, first)
        self._size += len(data)

    # ── records ──

    @staticmethod
    def key(kind, request_id, discriminator):
        return _core.outbox_derive_key(kind, request_id or None, str(discriminator))

    @staticmethod
    def new_key(kind, request_id=None):
        """A key unique to one call (a fresh uuid4 discriminator): two rows of one request, or two rows without a
        request id, never share a key."""
        return _core.outbox_derive_key(kind, request_id or None, uuid.uuid4().hex[:16])

    def append(self, kind, idem_key, payload):
        """Store one mandatory record (payload: a JSON-serialisable dict). False when the outbox is full."""
        line = _core.outbox_encode(kind, idem_key, json.dumps(payload, separators=(",", ":"), default=str),
                                   _now_ms())
        with self._lock:
            if self._size + len(line) + 1 > self.max_bytes:
                self.dropped_full += 1
                self.ever_full = self._full_now = True
                logger.error("outbox full (%d bytes): a mandatory %s record was dropped", self._size, kind)
                return False
            if not self._try_append([line]):
                return False
            self._keys[idem_key] = kind
            self.appended += 1
            self._full_now = False
        return True

    def _try_append(self, lines):
        """_append that never raises: a disk error is counted (append_errors, last_error). Caller holds the lock."""
        try:
            self._append(lines)
            return True
        except OSError as e:
            self.append_errors += 1
            self.last_error = type(e).__name__
            logger.error("outbox append failed (%s): the record is not kept", type(e).__name__)
            return False

    def replay(self, sink=None, now_ms=None, limit=500, probe=None, open_sink=None):
        """Replay the due records in Rust's order; returns how many committed. `sink(kind, payload)` writes one
        record, or `open_sink()` is a context manager yielding such a callable for the whole pass (one connection).
        A ConnError (or opening the session failing) stops the pass; a DataError counts against the record.
        `probe()`: after a connection failure, once it answers True every record is due at once (each one's backoff
        grew during the outage; at most RECOVERY_MS ahead)."""
        now_ms = _now_ms() if now_ms is None else now_ms
        plan_at = now_ms
        if self._conn_down and probe is not None:
            try:
                if not probe():
                    return 0
            except Exception:
                return 0
            self._conn_down = False
            plan_at = now_ms + RECOVERY_MS
        with self._lock:
            recs = {idx: rec for idx, rec in self._live.live_records()}
            plan = [i for i in self._live.replay_plan(plan_at)
                    if i in recs and recs[i][1] not in self._acked_unrecorded][:limit]
            if not plan:
                return 0
        try:
            session = open_sink() if open_sink is not None else contextlib.nullcontext(sink)
            write = session.__enter__()
        except Exception as e:
            self.last_error = type(e).__name__
            self._conn_down = True
            return 0
        done = 0
        try:
            for idx in plan:
                rec = recs.get(idx)
                if rec is None:
                    continue
                kind, key, _created, _ca, _da, _due, payload = rec
                try:
                    try:
                        doc = json.loads(payload)
                    except Exception as e:  # not JSON: the record itself is bad
                        raise DataError("payload_not_json") from e
                    write(kind, doc)
                except DataError as e:  # the record itself: counts toward quarantine
                    self.last_error = type(e.__cause__ or e).__name__
                    with self._lock:
                        nxt = _core.outbox_on_failure(self._lines[idx], "data", now_ms)
                        if nxt is None:
                            self._try_append([_core.outbox_tombstone("quarantined", key, now_ms)])
                            self._keys.pop(key, None)
                            self._acked_unrecorded.add(key)  # never retried this run, whether or not it was written
                            self.quarantined += 1
                            logger.error("outbox: a %s record was quarantined after repeated data errors", kind)
                        else:
                            self._try_append([nxt])
                    continue
                except Exception as e:  # ConnError or anything else: never the row's fault, never quarantined
                    self.last_error = type(e.__cause__ or e).__name__
                    self._conn_down = True
                    with self._lock:
                        self._try_append([_core.outbox_on_failure(self._lines[idx], "conn", now_ms)])
                    break
                with self._lock:  # only after the commit (caller contract)
                    if not self._try_append([_core.outbox_tombstone("ack", key, now_ms)]):
                        # committed but not acknowledged on disk: never replayed again in this process (the next
                        # open replays it once: harmless for usage rows, at-least-once for decision rows, D7)
                        self._acked_unrecorded.add(key)
                    self._keys.pop(key, None)
                self.replayed += 1
                done += 1
        finally:
            try:
                session.__exit__(None, None, None)
            except Exception:
                pass
        return done

    def status(self, now_ms=None):
        now_ms = _now_ms() if now_ms is None else now_ms
        with self._lock:
            backlog = len(self._keys)
            by_kind = {}
            for k in self._keys.values():
                by_kind[k] = by_kind.get(k, 0) + 1
            age = self._live.backlog_age(now_ms) if backlog else 0
        return {"outbox_backlog": backlog, "backlog_by_kind": by_kind, "backlog_age_s": int(age // 1000),
                "mandatory_quarantined": self.quarantined,
                "outbox_appended": self.appended, "outbox_replayed": self.replayed,
                "outbox_dropped_full": self.dropped_full, "ever_full": self.ever_full,
                "append_errors": self.append_errors,
                "full": self._full_now, "outbox_corrupt": self.corrupt,
                "outbox_bytes": self._size, "last_error": self.last_error}

    def start_replay(self, sink=None, interval=1.0, probe=None, open_sink=None):
        """A daemon thread replaying due records every `interval` seconds (see replay)."""
        def run():
            while True:
                time.sleep(interval)
                try:
                    self.replay(sink, probe=probe, open_sink=open_sink)
                except Exception as e:  # never dies
                    self.last_error = type(e).__name__
        t = threading.Thread(target=run, name="cc-outbox-replay", daemon=True)
        t.start()
        return t
