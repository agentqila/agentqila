"""The compile checkpoint (C3 R3 cache recovery): keeps the reuse cache's decisions across a process restart.

A restarted process behaves as if its reuse cache had never been emptied: per item the checkpoint stores which
level and which sentences the item was first compiled with (never content, see the plan's CR2); a resent item is
recompiled with them and used only if its output reproduces a keyed digest of the bytes sent before. The logic is
in Rust (`cc-checkpoint`, `cc_compiler::process`); this module opens the store, loads the key, runs the write-behind
flush thread and reports status.

Off unless a `Checkpoint` is given to `ContextInterceptor(checkpoint=...)`: library behaviour is then byte-identical.
A fault in any step is a cold start: no method here raises into the caller; the reason shows in `status()`.

    cp = Checkpoint.open(store="file")          # ~/.context-compiler/checkpoint/, key in ~/.context-compiler
    cc = ContextInterceptor(stable_history=True, checkpoint=cp)
    cc.begin_request(tokens, conversation=key, workspace="")
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("context_compiler.checkpoint")

DEFAULT_NAMESPACE = "proxy"
DEFAULT_TTL_S = 7200
#: The flush thread writes every second, or sooner at this many dirty pins.
FLUSH_INTERVAL_S = 1.0
FLUSH_DIRTY_PINS = 2000
_TICK_S = 0.25
STORES = ("file", "postgres", "memory")

KEY_ENV = "CC_CHECKPOINT_KEY"
KEY_FILE_ENV = "CC_CHECKPOINT_KEY_FILE"
DIR_ENV = "CC_CHECKPOINT_DIR"
#: Shared mode's store is the proxy's own database (CR9).
DSN_ENV = "CC_PROXY_DSN"
#: Postgres: dirty pins one write takes; a failed read is retried after this many seconds (CR11); sweeper period.
PG_FLUSH_BATCH = 5000
#: Record-once conversations one write takes.
PG_SEEN_BATCH = 64
PG_RETRY_S = 5.0
PG_SWEEP_INTERVAL_S = 300.0
#: Conversations whose read failed, remembered for the back-off (oldest dropped beyond this).
PG_RETRY_MAX = 20_000
#: How long `status()` waits for the runtime lock before it reports "busy" (a status call never hangs).
STATUS_LOCK_S = 0.25

#: After this many failed reads (timeout, busy, error) a conversation stays cold for the process; a row that fails
#: verification (`row_mismatch`, `bad_row`...) settles it at once.
PG_SETTLE_AFTER = 3
#: Across replicas (C3 R3 SO16): `CC_CHECKPOINT_SYNC` = `auto` (default: on while the last shared tick saw more than one
#: live proxy replica), `always` or `off`. With it on, a request reads the pins it lacks before compiling
#: (read-through) and writes its new pins right after compiling (write-through), so the next request of a sequential
#: client finds them on any replica.
SYNC_ENV = "CC_CHECKPOINT_SYNC"
SYNC_MODES = ("auto", "always", "off")
#: How long the response waits for its write-through before its status line (the write overlaps the upstream call).
WRITE_THROUGH_WAIT_S = 0.25
#: Scaling-test knob, never an operator setting: with CC_SCALE_TEST_HARNESS=1 (and only then) this lengthens the
#: read-through deadline and the write-through wait (never shortens them, at most 30 s). A CPU-starved CI runner can
#: miss 250 ms for reasons that have nothing to do with the property G1 checks (k = 3 equals k = 1 while the shared
#: store answers); the production bound stays 250 ms so a slow database never stalls a request for long.
SYNC_DEADLINE_ENV = "CC_CHECKPOINT_SYNC_DEADLINE_S"
SYNC_COUNTERS = ("readthrough_reads", "readthrough_skipped", "readthrough_errors", "writethrough_writes",
                 "writethrough_late", "writethrough_errors")


def sync_mode_from(env: Any = None) -> str:
    """`CC_CHECKPOINT_SYNC` as one of SYNC_MODES (unset or unknown: `auto`)."""
    v = str((env if env is not None else os.environ).get(SYNC_ENV, "") or "").strip().lower()
    return v if v in SYNC_MODES else "auto"


def sync_deadline_s(default: float, env: Optional[dict] = None) -> float:
    """`default` (250 ms) in production; under the scaling test harness SYNC_DEADLINE_ENV may raise it (<= 30 s)."""
    e = os.environ if env is None else env
    if str(e.get("CC_SCALE_TEST_HARNESS") or "").strip() != "1":
        return default
    try:
        v = float(str(e.get(SYNC_DEADLINE_ENV) or "").strip())
    except ValueError:
        return default
    return default if v != v else min(max(v, default), 30.0)


class WriteThrough:
    """One request's write-through (SO16): `wait(timeout)` blocks until the store took the request's new pins or the
    timeout passed (then the write goes on; a failure hands the rows to the 1 s flusher). `DONE` when there was
    nothing to write."""

    def __init__(self, event: Optional[threading.Event] = None, on_late: Any = None):
        self._event = event
        self._on_late = on_late
        self._waited = False

    @property
    def pending(self) -> bool:
        return self._event is not None and not self._event.is_set()

    def wait(self, timeout: Optional[float] = None) -> bool:
        """True when the write finished in time (or there was none). Counts `writethrough_late` once otherwise."""
        if self._event is None:
            return True
        timeout = sync_deadline_s(WRITE_THROUGH_WAIT_S) if timeout is None else timeout
        ok = self._event.wait(max(0.0, timeout))
        if not ok and not self._waited and self._on_late is not None:
            self._on_late()
        self._waited = True
        return ok


WriteThrough.DONE = WriteThrough()
_SETTLED = float("inf")
_TRANSIENT = ("timeout", "busy", "error", "panic", "off")
#: The namespace column's CHECK (catalog_store): a namespace it refuses would fail every flush.
_NAMESPACE_RE = re.compile(r"[a-z][a-z0-9_-]{0,63}")


def _home() -> Path:
    return Path.home() / ".context-compiler"


def default_dir() -> Path:
    env = os.environ.get(DIR_ENV, "").strip()
    return Path(env) if env else _home() / "checkpoint"


def default_key_path() -> Path:
    return _home() / "checkpoint.key"


def _core():
    from context_compiler import _core
    return _core


def _now() -> int:
    return int(time.time())


def _key_hex(value: Any) -> Optional[str]:
    """64 lowercase hex characters from `value` (hex text, or 32 bytes), else None."""
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).hex() if len(value) == 32 else None
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value if len(value) == 64 and all(c in "0123456789abcdef" for c in value) else None


def load_key(store: str, key: Any = None, key_file: Any = None) -> tuple[Optional[str], str]:
    """The checkpoint key (CR5) as (hex, "") or (None, reason). `key` wins, then `CC_CHECKPOINT_KEY`. Local mode
    (file, memory) then reads or creates `~/.context-compiler/checkpoint.key` owner-only. Shared mode (postgres)
    never creates a key (replicas would disagree): it needs `CC_CHECKPOINT_KEY` or `CC_CHECKPOINT_KEY_FILE`, else
    the reason is `no_key`. A malformed key is `bad_key`. The key is never logged."""
    explicit = key if key not in (None, "") else os.environ.get(KEY_ENV, "").strip()
    if explicit:
        hexkey = _key_hex(explicit)
        return (hexkey, "") if hexkey else (None, "bad_key")
    file_env = key_file or os.environ.get(KEY_FILE_ENV, "").strip()
    if file_env:
        try:
            hexkey = _key_hex(Path(file_env).read_text(encoding="ascii"))
        except (OSError, UnicodeDecodeError):
            return None, "no_key"
        return (hexkey, "") if hexkey else (None, "bad_key")
    if store == "postgres":
        return None, "no_key"
    if store == "memory":
        return secrets.token_hex(32), ""  # nothing is stored: a per-process key
    from context_compiler.telemetry_guard import load_or_create_key
    path = default_key_path()
    raw = load_or_create_key(path)
    if raw is None:
        return None, "no_key"
    try:
        # Owner-only on every platform (the helper only sets mode 0600 on POSIX; on Windows it inherits the profile).
        if not _core().checkpoint_restrict_path(str(path), False):
            return None, "permissions"
    except Exception:
        return None, "permissions"
    return raw.hex(), ""


class Checkpoint:
    """A configured checkpoint, or a disabled one carrying `off_reason`. Build with `Checkpoint.open`."""

    def __init__(self, store: str, namespace: str, enabled: bool, off_reason: str = "", dir: Any = None,
                 key_hex: Optional[str] = None, ttl_s: int = DEFAULT_TTL_S, pg: Any = None, dsn: str = ""):
        self.store = store
        self.namespace = namespace
        # Refuse a scope with no workspace (CR6). A host sets it by install mode (shared: True, whatever the store);
        # the default follows the store, so a library user of the shared store gets the same rule.
        self.require_workspace = store == "postgres"
        self._enabled = enabled
        self.off_reason = off_reason
        self._dir = str(dir) if dir else ""
        self._pg = pg  # checkpoint_pg.PgStore in shared mode
        self._dsn = dsn
        # scope -> (monotonic time of the next read, or _SETTLED; failed reads so far)
        self._pg_retry: "OrderedDict[str, tuple]" = OrderedDict()
        self._pg_retry_lock = threading.Lock()
        self._last_sweep = time.monotonic()
        self.last_sweep: Optional[dict] = None
        self._key_hex = key_hex
        self._ttl_s = ttl_s
        self._pid = os.getpid()
        self._lock = threading.RLock()  # every call into the Rust runtime except touch / scope
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        self._forked = False
        self._last_error = ""
        self._last_flush = 0.0
        # Across replicas (SO16): the mode, the host's "more than one live proxy" probe and the counters.
        self.sync_mode = sync_mode_from()
        self.sync_live: Any = None
        self._sync_counts = {k: 0 for k in SYNC_COUNTERS}
        self._sync_lock = threading.Lock()
        self._tl = threading.local()
        if enabled:
            _set_current(self)
            _fork_registry.add(self)
            atexit.register(self.close)
            self._start_thread()

    # ── construction ──────────────────────────────────────────────────────────────

    @classmethod
    def open(cls, store: str = "file", dir: Any = None, dsn: Optional[str] = None, key: Any = None,
             namespace: str = DEFAULT_NAMESPACE, ttl_s: int = DEFAULT_TTL_S) -> "Checkpoint":
        """Open the checkpoint. Always returns a `Checkpoint`: on any fault it is disabled with `off_reason`
        (`bad_store`, `no_key`, `bad_key`, `no_dsn`, `bad_namespace`, `no_driver`, `locked`, `permissions`, `io`, `no_core`, `panic`,
        `error`) and the request path is exactly today's."""
        try:
            return cls._open(store, dir, dsn, key, namespace, ttl_s)
        except Exception as e:  # never raise into the caller
            logger.warning("checkpoint off (%s)", type(e).__name__)
            return cls(store, namespace, False, "error")

    @classmethod
    def _open(cls, store, dir, dsn, key, namespace, ttl_s) -> "Checkpoint":
        if store not in STORES:
            return cls(str(store), namespace, False, "bad_store")
        try:
            core = _core()
            core.checkpoint_open_file  # noqa: B018 (an older core has no checkpoint)
        except (ImportError, AttributeError):
            return cls(store, namespace, False, "no_core")
        key_hex, reason = load_key(store, key)
        if key_hex is None:
            return cls(store, namespace, False, reason)
        ttl_s = max(1, int(ttl_s))
        if store == "postgres":
            dsn = dsn or os.environ.get(DSN_ENV, "").strip()
            if not dsn:
                return cls(store, namespace, False, "no_dsn")
            if not isinstance(namespace, str) or not _NAMESPACE_RE.fullmatch(namespace):
                return cls(store, str(namespace), False, "bad_namespace")
            try:
                import psycopg  # noqa: F401
                from context_compiler.checkpoint_pg import PgStore
            except ImportError:
                return cls(store, namespace, False, "no_driver")
            code = core.checkpoint_open_memory(key_hex, ttl_s, _now(), "postgres")
            if code != "ok":
                return cls(store, namespace, False, code)
            # No database round trip here: a database that is down means cold starts, never a failed open. The loader
            # connections open in the background (`prewarm`), so the first read after a restart is not cold for that.
            from context_compiler.checkpoint_pg import LOAD_DEADLINE_S
            pg = PgStore(dsn, namespace, load_deadline_s=sync_deadline_s(LOAD_DEADLINE_S))
            pg.prewarm()
            return cls(store, namespace, True, "", key_hex=key_hex, ttl_s=ttl_s, pg=pg, dsn=dsn)
        if store == "file":
            directory = Path(dir) if dir else default_dir()
            code = core.checkpoint_open_file(str(directory), key_hex, ttl_s, _now())
            if code != "ok":
                return cls(store, namespace, False, code, dir=directory)
            return cls(store, namespace, True, "", dir=directory, key_hex=key_hex, ttl_s=ttl_s)
        code = core.checkpoint_open_memory(key_hex, ttl_s, _now())
        if code != "ok":
            return cls(store, namespace, False, code)
        return cls(store, namespace, True, "", key_hex=key_hex, ttl_s=ttl_s)

    # ── state ─────────────────────────────────────────────────────────────────────

    @property
    def enabled(self) -> bool:
        """True while the checkpoint is open and usable in this process."""
        return self._enabled and not self._closed and not self._forked

    def _ensure(self) -> bool:
        """After a fork the child reopens lazily; True when the checkpoint is usable now."""
        if not self._enabled or self._closed:
            return False
        if self._pid == os.getpid() and not self._forked:
            return True
        with self._lock:
            if self._pid == os.getpid() and not self._forked:
                return True
            self._pid = os.getpid()
            self._forked = False
            self._thread = None
            self._stop = threading.Event()
            self._wake = threading.Event()
            try:
                core = _core()
                core.checkpoint_abandon()  # drop the parent's store handle without writing: the lock is the parent's
                if self.store == "file":
                    code = core.checkpoint_open_file(self._dir, self._key_hex, self._ttl_s, _now())
                elif self.store == "postgres":
                    # The parent's connections and loader threads are not the child's.
                    from context_compiler.checkpoint_pg import PgStore
                    code = core.checkpoint_open_memory(self._key_hex, self._ttl_s, _now(), "postgres")
                    self._pg = PgStore(self._dsn, self.namespace)
                    self._pg.prewarm()
                    with self._pg_retry_lock:
                        self._pg_retry.clear()
                else:
                    code = core.checkpoint_open_memory(self._key_hex, self._ttl_s, _now())
            except Exception:
                code = "error"
            if code != "ok":
                self._enabled = False
                self.off_reason = code
                return False
            _set_current(self)
            self._start_thread()
            return True

    def _start_thread(self) -> None:
        self._thread = threading.Thread(target=self._run, args=(self._stop, self._wake),
                                        name="cc-checkpoint-flush", daemon=True)
        self._thread.start()

    def _after_fork_child(self) -> None:
        # Runs in the child right after fork: the flush thread does not exist here, and the store belongs to the
        # parent. Mark it; the next use drops the inherited handle and reopens (a held lock means "locked": cold).
        self._forked = True
        self._lock = threading.RLock()
        self._thread = None

    # ── request path ──────────────────────────────────────────────────────────────

    def scope(self, workspace: str, conversation: str) -> str:
        """The reuse scope string of a conversation (`""` when refused: no conversation, a part too long...)."""
        try:
            if not self._ensure():
                return ""
            return _core().checkpoint_scope(self.namespace, workspace or "", conversation or "")
        except Exception:
            return ""

    def touch(self, workspace: str, conversation: str) -> None:
        """Note a request of this conversation (refreshes its TTL; marks it for the next flush). Never raises."""
        self.begin(workspace, conversation)

    def begin(self, workspace: str, conversation: str) -> str:
        """`scope()` and `touch()` in one: the conversation's reuse scope after noting the request (`""`: none)."""
        try:
            if self.require_workspace and not workspace:
                return ""  # shared mode: a request with no identity gets no checkpoint (CR6)
            scope = self.scope(workspace, conversation)
            if scope:
                touched = _core().checkpoint_touch(scope, workspace or "", _now())
                self._tl.lazy = None
                if self._pg is not None and touched in ("created", "ok"):
                    if self._pg_maybe_load(scope, workspace, touched == "created"):
                        self._tl.lazy = scope  # this request just read the whole conversation
            return scope
        except Exception:
            return ""

    def _pg_maybe_load(self, scope: str, workspace: str, created: bool) -> bool:
        """Shared mode, lazy (CR11): read a conversation the book does not have yet, once per process, within the
        deadline; a failed or late read means a cold start now and another try after `PG_RETRY_S`."""
        now = time.monotonic()
        with self._pg_retry_lock:
            due, failures = self._pg_retry.get(scope, (None, 0))
            if due == _SETTLED or (not created and (due is None or now < due)):
                return False  # settled cold for this process, read already, or within the back-off
        pg = self._pg
        scope_id = _core().checkpoint_scope_id(scope)
        if pg is None or scope_id is None:
            return False

        def late(code: str) -> None:
            if _loaded(code):
                with self._pg_retry_lock:
                    self._pg_retry.pop(scope, None)

        code = pg.load(scope, workspace, scope_id, _now(), on_late=late)
        if _loaded(code):
            with self._pg_retry_lock:
                self._pg_retry.pop(scope, None)
            return True
        try:
            _core().checkpoint_note("load_error")
        except Exception:
            pass
        failures += 1
        # Rows that fail verification never get better, and a read that keeps missing the deadline would cost every
        # request of the conversation a wait: either way the conversation stays cold in this process.
        settle = code not in _TRANSIENT or failures >= PG_SETTLE_AFTER
        with self._pg_retry_lock:
            self._pg_retry.pop(scope, None)
            self._pg_retry[scope] = (_SETTLED if settle else time.monotonic() + PG_RETRY_S, failures)
            while len(self._pg_retry) > PG_RETRY_MAX:
                self._pg_retry.popitem(last=False)
        return True

    # ── across replicas (C3 R3 SO16, SO18) ────────────────────────────────────────

    def _count(self, name: str, n: int = 1) -> None:
        with self._sync_lock:
            self._sync_counts[name] = self._sync_counts.get(name, 0) + n

    def sync_active(self) -> bool:
        """True when read-through and write-through run: shared store open, `CC_CHECKPOINT_SYNC` not `off`, and in
        `auto` the host's probe (`sync_live`) says more than one proxy replica is live. One replica (or no probe):
        False, and the request path issues no extra statement."""
        try:
            if self._pg is None or self.sync_mode == "off" or not self.enabled:
                return False
            if self.sync_mode == "always":
                return True
            probe = self.sync_live
            return bool(probe()) if probe is not None else False
        except Exception:
            return False

    def read_through(self, scope: str, workspace: str, items: list) -> str:
        """Before compiling a request (SO16): read the pins of its items this replica has neither in the result
        cache nor in the book, and the conversation's record-once rows another replica wrote since this replica's
        copy, in one read within 250 ms. `items` are `process_prefetch` tuples. Returns `off` (sync not active),
        `none` (nothing missing: no query), `skipped` (this request already read the conversation, or it is settled
        cold), the load code, or `timeout` / `busy` / `error` (a cold compile, counted `readthrough_errors`). Never
        raises."""
        try:
            if not scope or not self.sync_active():
                return "off"
            if getattr(self._tl, "lazy", None) == scope:
                self._count("readthrough_skipped")
                return "skipped"
            with self._pg_retry_lock:
                if self._pg_retry.get(scope, (None, 0))[0] == _SETTLED:
                    self._count("readthrough_skipped")
                    return "skipped"
            missing = _core().checkpoint_missing(items) if items else []
            if not missing:
                # Nothing to load, but the previous request of this conversation may have run on another replica and
                # added no compilable item (a short turn): its record-once rows are still read, or this replica would
                # record those pieces again (SO18: sequential requests are exact on any replica).
                sid = _core().checkpoint_scope_id(scope)
                if sid is None or self._pg is None:
                    return "none"
                code = self._pg.read_items(scope, workspace, bytes(sid), [], _now())
                self._count("readthrough_reads")
                if code in _TRANSIENT:
                    self._count("readthrough_errors")
                return code
            pg, code = self._pg, "none"
            for scope_id, digests in missing:
                if pg is None:
                    return "off"
                code = pg.read_items(scope, workspace, bytes(scope_id), list(digests), _now())
                self._count("readthrough_reads")
                if code in _TRANSIENT:
                    self._count("readthrough_errors")
                    try:
                        _core().checkpoint_note("load_error")
                    except Exception:
                        pass
            return code
        except Exception:
            self._count("readthrough_errors")
            return "error"

    def write_through(self, scope: str) -> WriteThrough:
        """Right after compiling a request (SO16): hand its conversation's new pins and record-once rows to the
        write-through thread. Returns a `WriteThrough` the host waits on (at most 250 ms) before the response's
        status line; `WriteThrough.DONE` when sync is off or nothing is new. A failed or refused write gives the rows
        back to the 1 s flusher (counted). Never raises."""
        try:
            if not scope or not self.sync_active():
                return WriteThrough.DONE
            core = _core()
            drained = core.checkpoint_drain_scope(scope)
            if drained is None:
                return WriteThrough.DONE
            token, conv, seen = drained
            pg = self._pg
            fut = pg.write_through(conv, seen) if pg is not None else None
            if fut is None:
                core.checkpoint_writethrough_done(token, False)
                self._count("writethrough_late")
                return WriteThrough.DONE
            self._count("writethrough_writes")
            done = threading.Event()

            def settle(f) -> None:
                ok = False
                try:
                    ok = f.exception() is None
                except Exception:
                    ok = False
                try:
                    core.checkpoint_writethrough_done(token, ok)
                except Exception:
                    pass
                if not ok:
                    self._count("writethrough_errors")
                done.set()

            fut.add_done_callback(settle)
            return WriteThrough(done, on_late=lambda: self._count("writethrough_late"))
        except Exception:
            self._count("writethrough_errors")
            return WriteThrough.DONE

    def sync_status(self) -> dict:
        """`{mode, active, ...counters}` for `/__cc_status.checkpoint.sync` (counts only)."""
        with self._sync_lock:
            counts = dict(self._sync_counts)
        return {"mode": self.sync_mode, "active": self.sync_active(), **counts}

    # ── flush / close ─────────────────────────────────────────────────────────────

    def _run(self, stop: threading.Event, wake: threading.Event) -> None:
        last = time.monotonic()
        while not stop.is_set():
            wake.wait(_TICK_S)
            wake.clear()
            if stop.is_set() or self._superseded():
                return  # a newer checkpoint owns the process-wide runtime: this flusher must not drain its book
            try:
                due = time.monotonic() - last >= FLUSH_INTERVAL_S
                if not due and self._dirty() >= FLUSH_DIRTY_PINS:
                    due = True
                if due:
                    last = time.monotonic()
                    self.flush(timeout=FLUSH_INTERVAL_S * 5)
            except Exception:
                pass

    def flush(self, timeout: float = 5.0) -> bool:
        """Write what is dirty now. True when the store took it (or there is nothing to write). Never raises;
        gives up (False) if another flush or close holds the store for longer than `timeout` seconds."""
        try:
            if not self.enabled and not self._ensure():
                return False
            if not self._lock.acquire(timeout=max(0.0, timeout)):
                return False
            try:
                if self._closed or self._superseded():
                    return False
                code = self._flush_pg() if self._pg is not None else _core().checkpoint_flush_file(_now())
            finally:
                self._lock.release()
            self._last_error = "" if code == "ok" else code
            if code == "ok":
                self._last_flush = time.time()
            return code == "ok"
        except Exception:
            return False

    def _flush_pg(self) -> str:
        """Shared mode (under `_lock`): write what is dirty, one transaction per batch; a failed write gives the
        batch back to the book (`checkpoint_requeue`). Then the in-memory expiry and, every `PG_SWEEP_INTERVAL_S`,
        the sweeper (one replica at a time)."""
        core = _core()
        code = "ok"
        while True:
            batch = core.checkpoint_drain(PG_FLUSH_BATCH)
            if not batch:
                break
            try:
                self._pg.write(batch)
            except Exception as e:
                core.checkpoint_requeue()
                logger.debug("checkpoint write failed (%s)", type(e).__name__)
                code = "io"
                break
            if sum(len(b[5]) for b in batch) < PG_FLUSH_BATCH:
                break
        while code == "ok":  # record-once (Task 8), after the pins: its rows need the conversation row
            seen = core.checkpoint_drain_seen(PG_SEEN_BATCH)
            if not seen:
                break
            try:
                self._pg.write_seen(seen)
            except Exception as e:
                core.checkpoint_requeue_seen([bytes(c[0]) for c in seen])
                logger.debug("checkpoint seen write failed (%s)", type(e).__name__)
                code = "io"
                break
            if len(seen) < PG_SEEN_BATCH:
                break
        if code == "ok":
            core.checkpoint_note("flushed")
        core.checkpoint_flush_file(_now())  # postgres runtime: expires conversations in memory only
        if time.monotonic() - self._last_sweep >= PG_SWEEP_INTERVAL_S:
            self._last_sweep = time.monotonic()
            self.sweep()
        return code

    def sweep(self) -> Optional[dict]:
        """Run the shared store's sweeper now (counts), or None (not shared mode, another replica sweeping, or a
        database error). Never raises."""
        try:
            if self._pg is None:
                return None
            compat = bytes.fromhex(json.loads(_core().checkpoint_status() or "{}").get("compat", ""))
            if len(compat) != 16:
                return None
            self.last_sweep = self._pg.sweep(_now(), compat)
            return self.last_sweep
        except Exception as e:
            logger.debug("checkpoint sweep failed (%s)", type(e).__name__)
            return None

    def close(self, timeout: float = 5.0) -> bool:
        """Final flush (bounded by `timeout`), compact and release the store. Idempotent; registered with `atexit`."""
        try:
            if self._closed:
                return True
            self._closed = True
            self._stop.set()
            self._wake.set()
            thread = self._thread
            if thread is not None and thread is not threading.current_thread() and self._pid == os.getpid():
                thread.join(timeout=max(0.0, timeout))
            try:
                atexit.unregister(self.close)
            except Exception:
                pass
            _fork_registry.discard(self)
            if not self._enabled or self._pid != os.getpid() or self._forked:
                return True  # nothing open here (never opened, or the store is the parent's)
            if self._superseded():
                # Another checkpoint was opened after this one and replaced the process-wide runtime (which flushed
                # and released this one's store): closing "this" would close that newer checkpoint.
                if self._pg is not None:
                    self._pg.close()
                return True
            if not self._lock.acquire(timeout=max(0.0, timeout)):
                return False
            try:
                pg_code = "ok"
                if self._pg is not None:
                    pg_code = self._flush_pg()  # the final write (bounded by the writer's statement timeout)
                    self._pg.close()
                code = _core().checkpoint_close(_now())
                if pg_code != "ok":
                    code = pg_code
            finally:
                self._lock.release()
            return code in ("ok", "off", "closed")
        except Exception:
            return False

    def _superseded(self) -> bool:
        """True when a newer `Checkpoint` owns the process-wide Rust runtime. Its book and store are not this
        instance's: draining or closing them from here would steal or end the newer checkpoint's work."""
        return _current is not self

    def _dirty(self) -> int:
        if not self._lock.acquire(timeout=0.05):
            return 0
        if self._superseded():
            self._lock.release()
            return 0
        try:
            return int(json.loads(_core().checkpoint_status() or "{}").get("dirty", 0))
        except Exception:
            return 0
        finally:
            self._lock.release()

    # ── status ────────────────────────────────────────────────────────────────────

    def status(self) -> dict:
        """`/__cc_status.checkpoint` (CR21), counts and codes only: `enabled`, `store`, `off_reason`, `key_fp`,
        `compat`, `conversations`, `pins`, `dirty`, `last_flush_age_s`, `load_errors`, `flush_errors`,
        `pins_mismatched`, `pins_dropped`, `records_corrupt`, plus the process counters."""
        base = {"enabled": False, "store": self.store, "off_reason": self.off_reason, "key_fp": "", "compat": "",
                "conversations": 0, "pins": 0, "dirty": 0, "last_flush_age_s": None, "load_errors": 0,
                "flush_errors": 0, "pins_mismatched": 0, "pins_dropped": 0, "records_corrupt": 0}
        try:
            if self._closed:
                base["off_reason"] = base["off_reason"] or "closed"
                return base
            if not self._enabled or not self._ensure():
                base["off_reason"] = self.off_reason
                return base
            # Bounded like _dirty(): a long flush or load holding the lock makes the status "busy", never a hang.
            if not self._lock.acquire(timeout=STATUS_LOCK_S):
                base.update(enabled=True, off_reason="busy", busy=True)
                return base
            try:
                raw = _core().checkpoint_status()
            finally:
                self._lock.release()
            data = json.loads(raw) if raw else {}
            if not data.get("enabled"):
                base["off_reason"] = self.off_reason or ("panic" if not raw else "closed")
                return base
            base.update(data)
            base["off_reason"] = ""
            if self._last_error:
                base["last_flush_error"] = self._last_error
            if self._pg is not None:
                base["sync"] = self.sync_status()
            return base
        except Exception:
            base["off_reason"] = "error"
            return base

    def __enter__(self) -> "Checkpoint":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class _ForkRegistry:
    """Open checkpoints, so a forked child can drop their flush threads and store handles."""

    def __init__(self) -> None:
        self._items: set = set()
        self._hooked = False

    def add(self, cp: Checkpoint) -> None:
        self._items.add(cp)
        if not self._hooked and hasattr(os, "register_at_fork"):
            os.register_at_fork(before=self._before, after_in_parent=self._parent, after_in_child=self._child)
            self._hooked = True

    def discard(self, cp: Checkpoint) -> None:
        self._items.discard(cp)

    def _before(self) -> None:
        # No flush may be inside the Rust runtime when the child's copy of its mutex is taken.
        self._held = []
        for cp in list(self._items):
            if cp._lock.acquire(timeout=10):
                self._held.append(cp)

    def _parent(self) -> None:
        for cp in getattr(self, "_held", []):
            cp._lock.release()
        self._held = []

    def _child(self) -> None:
        self._held = []
        for cp in list(self._items):
            cp._after_fork_child()


_fork_registry = _ForkRegistry()

#: The enabled `Checkpoint` that opened the process-wide Rust runtime last (one runtime per process: opening another
#: replaces it).
_current: Optional["Checkpoint"] = None


def _set_current(cp: "Checkpoint") -> None:
    global _current
    _current = cp


def _loaded(code: str) -> bool:
    """A shared-store read that settled the conversation (loaded, nothing stored, or rows the book refused as expired
    or of another compat). Rows of another workspace are a load error (counted), never a load."""
    return code in ("ok", "empty") or (code.startswith("ignored:") and code != "ignored:workspace")
