"""The directory sync schedule. Off unless `CC_IDENTITY_SYNC=on` AND the org turned the schedule on in the page (two
separate switches: the operator allows background identity changes, the admin asks for them). Every tick (one cheap
query a minute) runs one apply when the configured interval (`interval_s`, default 3600, at least 300) has passed since
the last run of any kind. A scheduled apply never confirms a plan over the safety cap: it is recorded as refused and
waits for an admin. Mirrors `connector_api.ConnectorRunner` (asyncio loop, blocking work in a thread, injectable clock)."""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool

from context_compiler import catalog
from context_compiler import identity_sync_store as st

logger = logging.getLogger("context_compiler.identity_sync_runner")
TICK_S = 60.0
STOP_WAIT_S = 5.0


def enabled(environ: Optional[dict] = None) -> bool:
    """`CC_IDENTITY_SYNC=on` (anything else, or unset, is off)."""
    return (environ if environ is not None else os.environ).get("CC_IDENTITY_SYNC", "off").strip().lower() == "on"


class SyncRunner:
    def __init__(self, get_db: Callable[[], Any], get_users: Callable[[], Any] = lambda: None, *,
                 sync: Optional[Callable] = None, clock: Callable[[], float] = time.time, tick_s: float = TICK_S):
        self.get_db, self.get_users, self._sync, self.clock, self.tick_s = get_db, get_users, sync, clock, tick_s
        self.last_tick: Optional[float] = None
        self._task: Optional[asyncio.Task] = None
        self._stopping = threading.Event()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def tick(self, now: Optional[float] = None) -> Optional[dict]:
        """One pass: apply when due. Returns the run's answer, or None when nothing was due. Never raises."""
        try:
            now = self.clock() if now is None else float(now)
            self.last_tick = now
            db = self.get_db()
            if db is None or getattr(db, "read_only", False) or not hasattr(db, "_pool"):
                return None
            with db._pool.connection() as conn:
                due = st.due(conn, now, catalog.ORG_DEFAULT)
                conn.rollback()
            if not due or self._stopping.is_set():
                return None
            fn = self._sync
            if fn is None:
                from context_compiler import identity_sync
                fn = identity_sync.run
            out = fn(db, apply=True, confirm=False, trigger="schedule", actor="scheduler", users=self.get_users())
            if isinstance(out, dict) and not out.get("ok"):
                logger.info("identity sync: scheduled run %s", out.get("error"))
            return out
        except Exception as e:  # noqa: BLE001 - the loop never dies; only the type is logged
            logger.warning("identity sync: a scheduled tick failed: %s", type(e).__name__)
            return None

    async def run(self) -> None:
        while not self._stopping.is_set():
            try:
                await run_in_threadpool(self.tick)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("identity sync: a tick failed: %s", type(e).__name__)
            await asyncio.sleep(self.tick_s)

    def start(self) -> None:
        if self.running:
            return
        self._stopping.clear()
        self._task = asyncio.get_running_loop().create_task(self.run())

    async def stop(self) -> None:
        self._stopping.set()
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait({task}, timeout=STOP_WAIT_S)
            except Exception:  # noqa: BLE001 - stopping never raises
                pass
