"""The opt-in scheduled retention run: `purge_old_rows` (metrics/postgres.py) on a timer, off by default.

The manual route (POST /api/purge) and `--purge` still work. This is for installs that want retention without a
cron: `CC_RETENTION_JOB=1` starts one background thread in the dashboard process.

- `CC_RETENTION_JOB`: 1 / true / on / yes enables it (default off).
- `CC_RETENTION_DAYS`: the window, default 30, at least 1 (each table's own minimum or fixed window still applies;
  `cc_audit_log` is not retained by this job).
- `CC_RETENTION_INTERVAL_S`: seconds between runs, default 86400, at least 300.
- `CC_RETENTION_MAX_BATCHES`: batches of PURGE_BATCH rows one run may delete per table (default 200); the rest goes
  at the next run, so one run never holds the database for long.

A session advisory lock lets one replica run at a time; a replica that does not get it skips the run. Rows removed
per table are logged at INFO (`-1`: that table failed and is retried next run).
"""
from __future__ import annotations

import logging
import os
import random
import threading
from typing import Any, Callable, Optional

logger = logging.getLogger("context_compiler.retention_job")

LOCK_KEY = 0x43435254  # "CCRT"
DEFAULT_DAYS, DEFAULT_INTERVAL_S, MIN_INTERVAL_S, DEFAULT_MAX_BATCHES = 30, 86400.0, 300.0, 200


def _int(raw: Any, default: int, minimum: int) -> int:
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return v if v >= minimum else default


def config(env: Optional[dict] = None) -> dict:
    e = os.environ if env is None else env
    try:
        interval = float(str(e.get("CC_RETENTION_INTERVAL_S", "")).strip() or DEFAULT_INTERVAL_S)
    except ValueError:
        interval = DEFAULT_INTERVAL_S
    if not interval == interval:  # NaN
        interval = DEFAULT_INTERVAL_S
    return {"enabled": str(e.get("CC_RETENTION_JOB", "")).strip().lower() in ("1", "true", "on", "yes"),
            "days": _int(e.get("CC_RETENTION_DAYS"), DEFAULT_DAYS, 1),
            "interval_s": max(interval, MIN_INTERVAL_S),
            "max_batches": _int(e.get("CC_RETENTION_MAX_BATCHES"), DEFAULT_MAX_BATCHES, 1)}


def run_once(conn: Any, days: int, max_batches: int) -> dict:
    """One run under the advisory lock: `{"skipped": True}` when another replica holds it, else `{"purged": {...}}`."""
    from context_compiler.metrics import postgres as pgm
    got = conn.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,)).fetchone()[0]
    conn.rollback()
    if not got:
        return {"skipped": True}
    try:
        purged = pgm.purge_old_rows(conn, days, max_batches=max_batches)
    finally:
        conn.rollback()
        conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
        conn.commit()
    removed = ", ".join(f"{t}={n}" for t, n in purged.items() if n != 0)
    logger.info("retention run (window %d days): %s", days, removed or "nothing to remove")
    failed = [t for t, n in purged.items() if n < 0]
    if failed:
        logger.warning("retention run failed for: %s", ", ".join(failed))
    return {"purged": purged}


def start(conn_factory: Callable[[], Any], env: Optional[dict] = None) -> Optional[threading.Event]:
    """Start the thread when enabled (returns its stop event), else None. `conn_factory()` returns a new connection
    (the caller closes nothing: each run opens and closes its own)."""
    cfg = config(env)
    if not cfg["enabled"]:
        return None
    stop = threading.Event()

    def loop() -> None:
        stop.wait(60 + random.random() * 60)  # let the start-up settle; spread replicas
        while not stop.is_set():
            try:
                conn = conn_factory()
                try:
                    run_once(conn, cfg["days"], cfg["max_batches"])
                finally:
                    conn.close()
            except Exception as e:  # noqa: BLE001 - the next run retries; never log a DSN
                logger.warning("retention run failed: %s", type(e).__name__)
            stop.wait(cfg["interval_s"] * (0.9 + 0.2 * random.random()))

    threading.Thread(target=loop, daemon=True, name="retention-job").start()
    logger.info("scheduled retention on: window %d days, every %.0f s", cfg["days"], cfg["interval_s"])
    return stop
