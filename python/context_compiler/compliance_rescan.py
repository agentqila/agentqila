"""The scheduled compliance rescan. Off unless `CC_COMPLIANCE_RESCAN=on` AND the compliance frameworks feature is on. Every tick
(one cheap query a minute) finds each enabled (framework, scope), asks Rust (`cc_compliance` op `rescan_due`) whether the interval
(`CC_COMPLIANCE_RESCAN_INTERVAL_S`, default one day, at least one hour) has passed since that scope's newest scan, and if so scans it
exactly as the Scan button does: audit row first (`compliance.scan`, actor `scheduler`, trigger `scheduled`), then the scan row. A failing
scope never stops the others; nothing here can block start-up (the loop is a background task). Mirrors `identity_sync_runner`."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool

logger = logging.getLogger("context_compiler.compliance_rescan")
TICK_S = 60.0
STOP_WAIT_S = 5.0
ACTOR = "scheduler"


def _env(environ: Optional[dict]) -> Any:
    return os.environ if environ is None else environ


def setting(environ: Optional[dict] = None) -> str:
    return str(_env(environ).get("CC_COMPLIANCE_RESCAN", "off")).strip().lower() or "off"


def enabled(environ: Optional[dict] = None) -> bool:
    return setting(environ) == "on"


def feature_on(environ: Optional[dict] = None) -> bool:
    from context_compiler import instance_settings as iset
    return str(iset.effective("CC_COMPLIANCE_FRAMEWORKS", _env(environ))).strip().lower() in ("1", "true", "yes", "on")


class RescanRunner:
    def __init__(self, get_db: Callable[[], Any], *, shared: Callable[[], bool] = lambda: False,
                 proxy_status: Optional[Callable[[], Optional[dict]]] = None, clock: Callable[[], float] = time.time,
                 tick_s: float = TICK_S, environ: Optional[dict] = None):
        self.get_db, self.shared, self.proxy_status, self.clock, self.tick_s, self.environ = get_db, shared, proxy_status, clock, tick_s, environ
        self.last_tick: Optional[float] = None
        self._task: Optional[asyncio.Task] = None
        self._stopping = threading.Event()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _due(self, now: int, last: Optional[int]) -> dict:
        from context_compiler import compliance_core as cc
        payload: dict = {"setting": setting(self.environ), "interval_s": _env(self.environ).get("CC_COMPLIANCE_RESCAN_INTERVAL_S"), "now": now}
        if last is not None:
            payload["last_scan_at"] = last
        return cc.op("rescan_due", payload)

    def tick(self, now: Optional[float] = None) -> list:
        """One pass. Returns the scan ids written (empty when nothing was due). Never raises."""
        done: list = []
        try:
            if not enabled(self.environ) or not feature_on(self.environ):
                return done
            now_s = int(self.clock() if now is None else now)
            self.last_tick = now_s
            db = self.get_db()
            if db is None or getattr(db, "read_only", False) or not hasattr(db, "_pool") or not hasattr(db, "compliance_connection"):
                return done
            from context_compiler import compliance_core as cc, compliance_evidence as evidence, compliance_store as store
            with db.compliance_connection() as conn:
                rows = conn.execute("SELECT framework_id, scope_kind, scope_id, org_id, workspace_id FROM cc_compliance_frameworks "
                                    "WHERE enabled ORDER BY framework_id, scope_kind, scope_id").fetchall()
                conn.rollback()
            available = {f["id"] for f in cc.frameworks()["frameworks"] if f["status"] == "available"}
            for fw, kind, sid, org, ws in rows:
                if self._stopping.is_set():
                    break
                if fw not in available:
                    continue
                try:
                    scan_id = self._one(db, store, evidence, cc, fw, (kind, sid, org or "", ws), now_s)
                except Exception as e:  # noqa: BLE001 - one scope never stops the others; only the type is logged
                    logger.warning("compliance rescan of %s failed: %s", fw, type(e).__name__)
                    continue
                if scan_id:
                    done.append(scan_id)
        except Exception as e:  # noqa: BLE001 - the loop never dies
            logger.warning("compliance rescan: a tick failed: %s", type(e).__name__)
        return done

    def _one(self, db: Any, store: Any, evidence: Any, cc: Any, fw: str, scope: tuple, now: int) -> Optional[str]:
        with db.compliance_connection() as conn:
            r = conn.execute("SELECT MAX(scanned_at) FROM cc_compliance_scans WHERE framework_id = %s AND scope_kind = %s AND scope_id = %s",
                             (fw, scope[0], scope[1])).fetchone()
            conn.rollback()
        last = store.epoch(r[0]) if r and r[0] is not None else None
        if not self._due(now, last)["due"]:
            return None
        scan_id = store.new_scan_id()
        # audit first: when the row cannot be written nothing is scanned (same rule as the Scan button)
        db.log_audit(action="compliance.scan", resource_id=fw, ip_address="", user_agent="scheduler", actor=ACTOR,
                     detail=json.dumps({"framework": fw, "scope": scope[0], "scope_id": scope[1], "scan_id": scan_id, "actor": ACTOR,
                                        "trigger": "scheduled"}, sort_keys=True))
        extra = None
        if self.proxy_status is not None:
            try:
                extra = self.proxy_status()
            except Exception:  # noqa: BLE001
                extra = None
        with db.compliance_connection() as conn:
            try:
                ev = evidence.collect(conn, org_id=scope[2], workspace_id=scope[3] or "", shared=self.shared(), proxy_status=extra)
                result = cc.scan(fw, ev, store.attestations(conn, fw, scope), now)
                store.save_scan(conn, scan_id, scope, result, ACTOR, trigger="scheduled")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return scan_id

    async def run(self) -> None:
        while not self._stopping.is_set():
            try:
                await run_in_threadpool(self.tick)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("compliance rescan: a tick failed: %s", type(e).__name__)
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
            except Exception:  # noqa: BLE001
                pass
