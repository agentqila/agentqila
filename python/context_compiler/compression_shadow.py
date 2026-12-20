"""The compression shadow recorder's Python side (decision D19, docs/superpowers/plans/2026-11-05-compression-shadow.md).

The analysis is Rust (`_core.shadow_analyze`, crates/cc-compiler/src/shadow.rs): what each technique WOULD have saved on
the tool-result and large-text blocks of a request, counts only. This module only hands the forwarded bytes and the
cache signal to a bounded worker thread and passes the returned counts to the sink queue. It never changes a request
or a response, never raises into the request path, and does nothing at all when `CC_COMPRESSION_SHADOW` is off.

Settings (environment, parsed by Rust): CC_COMPRESSION_SHADOW=off|sample|all (default off),
CC_COMPRESSION_SHADOW_SAMPLE_PCT (10), CC_COMPRESSION_SHADOW_BUDGET_MS (20), CC_COMPRESSION_SHADOW_MAX_BLOCKS (50),
CC_COMPRESSION_SHADOW_MIN_BYTES (1024).
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
from typing import Any, Dict, Optional

logger = logging.getLogger("cc_proxy")

#: Requests waiting for the worker; a full queue drops the new job (counted), the request never waits.
QUEUE_MAX = 8
#: A body above this many bytes is not analysed (counted as skipped_size).
MAX_BODY_BYTES = 8 * 1024 * 1024
#: Pseudo sub-kind of the per-request counters.
ALL = "_all"


class ShadowRecorder:
    def __init__(self, env: Dict[str, str], sink: Any = None, core: Any = None, now=time.time, start_worker: bool = True):
        self._sink = sink
        self._now = now
        self.warnings: list = []
        self.cfg: Dict[str, Any] = {"mode": "off"}
        self._core = core
        self.stats: Dict[str, int] = {"submitted": 0, "analysed": 0, "dropped_queue": 0, "skipped_size": 0, "errors": 0}
        self._logged: set = set()
        self._lock = threading.Lock()
        self._q: "queue.Queue" = queue.Queue(maxsize=QUEUE_MAX)
        self._thread: Optional[threading.Thread] = None
        try:
            if core is None:
                from context_compiler import _core as core  # noqa: PLC0415
                self._core = core
            self.cfg = json.loads(core.shadow_config(dict(env)))
            self.warnings = list(self.cfg.get("warnings") or [])
        except Exception as e:  # an older core without the recorder: the feature stays off
            self.cfg = {"mode": "off"}
            self._log_once("config", e)
        if self.mode != "off" and start_worker:
            self._thread = threading.Thread(target=self._run, name="cc-compression-shadow", daemon=True)
            self._thread.start()

    @property
    def mode(self) -> str:
        return str(self.cfg.get("mode") or "off")

    def _log_once(self, kind: str, e: BaseException) -> None:
        name = type(e).__name__
        with self._lock:
            self.stats["errors"] += 1
            first = (kind, name) not in self._logged
            self._logged.add((kind, name))
        if first:
            logger.warning("compression shadow %s failed (%s); counted, logged once per type", kind, name)

    def selected(self, conv: str) -> bool:
        """Whether this request is looked at. Off: False without any work."""
        if self.mode == "off":
            return False
        try:
            return bool(self._core.shadow_selected(json.dumps(self.cfg), conv or ""))
        except BaseException as e:  # noqa: BLE001 (a pyo3 panic is a BaseException)
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            self._log_once("select", e)
            return False

    def submit(self, body: bytes, workspace: str, signal: Optional[dict]) -> bool:
        """Hand the forwarded bytes to the worker. Never blocks, never raises. False when not queued."""
        try:
            if self.mode == "off":
                return False
            if len(body) > MAX_BODY_BYTES:
                with self._lock:
                    self.stats["skipped_size"] += 1
                self._emit_counter(workspace, "_skipped_size", 1, "unknown")
                return False
            self._q.put_nowait((bytes(body), str(workspace or ""), signal or {}, self._now()))
            with self._lock:
                self.stats["submitted"] += 1
            return True
        except queue.Full:
            with self._lock:
                self.stats["dropped_queue"] += 1
            return False
        except BaseException as e:  # noqa: BLE001
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            self._log_once("submit", e)
            return False

    def _run(self) -> None:
        while True:
            job = self._q.get()
            try:
                if job is None:
                    return
                self.process(*job)
            except BaseException as e:  # noqa: BLE001
                if isinstance(e, (KeyboardInterrupt, SystemExit)):
                    return
                self._log_once("worker", e)
            finally:
                self._q.task_done()

    def drain(self, timeout: float = 5.0) -> None:
        """Wait until the queue is empty and the current job is done (tests)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self._q.unfinished_tasks == 0:
                return
            time.sleep(0.01)

    def process(self, body: bytes, workspace: str, signal: dict, at: float) -> Optional[dict]:
        """Analyse one request and emit its rows. Runs on the worker thread."""
        rep = json.loads(self._core.shadow_analyze(body, json.dumps(signal or {}), json.dumps(self.cfg)))
        hour = int(at // 3600 * 3600)
        state = str(rep.get("cache_state") or "unknown")
        with self._lock:
            self.stats["analysed"] += 1
        for c in rep.get("cells") or ():
            self._emit(dict(c, workspace_id=workspace, hour=hour))
        self._emit_counter(workspace, "_requests", 1, state, hour=hour)
        for key in ("skipped_budget", "skipped_max_blocks", "skipped_large", "skipped_no_query"):
            n = int(rep.get(key) or 0)
            if n:
                self._emit_counter(workspace, "_" + key, n, state, hour=hour)
        for typ, n in (rep.get("errors") or {}).items():
            self._emit_counter(workspace, "_error_" + str(typ)[:16], int(n), state, hour=hour)
        return rep

    def _emit_counter(self, workspace: str, technique: str, n: int, state: str, hour: Optional[int] = None) -> None:
        self._emit({"workspace_id": workspace, "hour": hour if hour is not None else int(self._now() // 3600 * 3600),
                    "sub_kind": ALL, "technique": technique, "cache_state": state, "blocks": n})

    def _emit(self, row: dict) -> None:
        try:
            if self._sink is not None and hasattr(self._sink, "emit_compression_shadow"):
                self._sink.emit_compression_shadow(row)
        except Exception as e:  # noqa: BLE001
            self._log_once("emit", e)

    def status(self) -> dict:
        with self._lock:
            return {"mode": self.mode, "sample_pct": self.cfg.get("sample_pct"), "budget_ms": self.cfg.get("budget_ms"),
                    "warnings": list(self.warnings), **self.stats}
