"""Background, single-flight cache for whole-table counts over cc_content.

Why: `cc_content` holds every stored text (GBs, millions of rows). Counting it (rows by protection, rows under each
encryption form) is a full scan that takes minutes on a cold cache. Running that on every GET of the Settings pages
stacked up scans and held the dashboard pool's connections, so every other call queued behind them.

How: a request never scans. `get(key)` returns the last value at once, with a marker:

- `counts_state`: `computing` (no value yet; one scan is running), `fresh` (younger than the TTL), `stale` (older
  than the TTL; a refresh has been started) or `unavailable` (the last scan failed or timed out and there is no
  earlier value). `counts_at`: when the served value was counted (ISO-8601 UTC) or None.

At most ONE scan runs at a time, process-wide, in a background thread (concurrent requests get the last value and
never start a second scan). A failed scan does not replace a good value; it is retried on a later request after
`CC_CONTENT_COUNTS_RETRY_S` (default 60 s). The TTL is `CC_CONTENT_COUNTS_TTL_S` (default 600 s). The scan itself is
given by the caller (SQL lives with the database layer) and must open its own connection, not the request pool's.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Hashable, Optional

logger = logging.getLogger(__name__)


def _env_seconds(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, default)))
    except ValueError:
        return default


def ttl_seconds() -> float:
    return _env_seconds("CC_CONTENT_COUNTS_TTL_S", 600.0)


def scan_timeout_seconds() -> float:
    """statement_timeout for one background scan (CC_CONTENT_COUNTS_TIMEOUT_S, default 120 s)."""
    return _env_seconds("CC_CONTENT_COUNTS_TIMEOUT_S", 120.0)


class CountCache:
    """{key: (value, counted_at)} filled by one background scan at a time. `scan(key)` returns the value (a dict) or
    raises; it runs in a daemon thread."""

    def __init__(self, scan: Callable[[Hashable], Dict[str, Any]], *, ttl: Optional[float] = None,
                 retry: Optional[float] = None, clock: Callable[[], float] = time.time) -> None:
        self._scan = scan
        self._ttl = ttl
        self._retry = retry
        self._clock = clock
        self._lock = threading.Lock()
        self._values: Dict[Hashable, tuple] = {}     # key -> (value, at)
        self._failed: Dict[Hashable, float] = {}     # key -> when the last scan of it failed
        self._running: Optional[Hashable] = None     # the key being scanned (one at a time)
        self._thread: Optional[threading.Thread] = None
        self.scans = 0                               # scans started (tests, diagnostics)

    def _ttl_s(self) -> float:
        return ttl_seconds() if self._ttl is None else self._ttl

    def _retry_s(self) -> float:
        return _env_seconds("CC_CONTENT_COUNTS_RETRY_S", 60.0) if self._retry is None else self._retry

    def get(self, key: Hashable, empty: Dict[str, Any]) -> Dict[str, Any]:
        """The cached value for `key` (or `empty`) plus `counts_state` and `counts_at`; never blocks on a scan."""
        now = self._clock()
        with self._lock:
            have = self._values.get(key)
            failed_at = self._failed.get(key)
            if have is not None:
                value, at = have
                state = "fresh" if now - at < self._ttl_s() else "stale"
            else:
                value, at = empty, None
                state = "unavailable" if failed_at is not None else "computing"
            due = have is None or state == "stale"
            if due and failed_at is not None and now - failed_at < self._retry_s():
                due = False  # a scan just failed: do not hammer the database
            if due and self._running is None:
                self._start(key)
                if have is None:
                    state = "computing"
            elif have is None and self._running == key:
                state = "computing"
        out = dict(value)
        out["counts_state"] = state
        out["counts_at"] = datetime.fromtimestamp(at, timezone.utc).isoformat() if at is not None else None
        return out

    def _start(self, key: Hashable) -> None:  # under self._lock
        self._running = key
        self.scans += 1
        t = threading.Thread(target=self._run, args=(key,), name="cc-content-counts", daemon=True)
        self._thread = t
        t.start()

    def _run(self, key: Hashable) -> None:
        try:
            value = self._scan(key)
        except Exception as e:  # noqa: BLE001 - driver text can carry the DSN
            logger.warning("content count scan failed: %s", type(e).__name__)
            with self._lock:
                self._failed[key] = self._clock()
                self._running = None
            return
        with self._lock:
            self._values[key] = (dict(value), self._clock())
            self._failed.pop(key, None)
            self._running = None

    def wait(self, timeout: float = 5.0) -> None:
        """Tests: wait for the running scan, if any."""
        t = self._thread
        if t is not None:
            t.join(timeout)
