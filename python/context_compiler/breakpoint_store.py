"""Breakpoint conditions in the database (cc_rule_meta, key 'breakpoints'): the dashboard writes them, the proxy's
BreakpointLoader reads them every few seconds on its own thread. The request path never touches the database; an
unreachable store keeps the last snapshot (fail open: no store, no breakpoints) and is logged once by exception type."""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import fields
from typing import Any, Callable, Optional

from context_compiler.breakpoints import BreakpointCondition, BreakpointManager

logger = logging.getLogger("context_compiler.breakpoint_store")

META_KEY = "breakpoints"
GET_SQL = "SELECT value FROM cc_rule_meta WHERE key = 'breakpoints'"
SET_SQL = """INSERT INTO cc_rule_meta (key, value, updated_at) VALUES ('breakpoints', %s::jsonb, NOW())
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()"""
_FIELDS = {f.name for f in fields(BreakpointCondition)}
TRIGGERS = ("pii_detected", "guardrail_triggered", "quality_below", "budget_above", "always")
ACTIONS = ("pause", "redact", "block", "alert", "log")
#: A paused dev breakpoint in the proxy never holds a request longer than this (seconds), whatever the caller asks.
MAX_PAUSE_S = 60.0
DEFAULT_PAUSE_S = 15.0


def parse_conditions(raw: Any) -> tuple[list[BreakpointCondition], Optional[str]]:
    """(conditions, error). Unknown keys, bad types or an unknown trigger/mode/action are a fixed error message and
    nothing is stored."""
    if not isinstance(raw, list) or len(raw) > 100:
        return [], "conditions must be a list of at most 100"
    out, seen = [], set()
    for c in raw:
        if not isinstance(c, dict) or set(c) - _FIELDS:
            return [], "unknown breakpoint field"
        try:
            cond = BreakpointCondition(**c)
            cond.threshold = float(cond.threshold)
        except (TypeError, ValueError):
            return [], "invalid breakpoint condition"
        if not isinstance(cond.name, str) or not cond.name.strip() or len(cond.name) > 100 or cond.name in seen:
            return [], "each breakpoint needs a unique name of at most 100 characters"
        seen.add(cond.name)
        if cond.trigger not in TRIGGERS or cond.mode not in ("dev", "prod") or cond.action not in ACTIONS:
            return [], "unknown trigger, mode or action"
        if cond.source_filter is not None and not isinstance(cond.source_filter, str):
            return [], "invalid source filter"
        if cond.alert_url is not None and not isinstance(cond.alert_url, str):
            return [], "invalid alert url"
        out.append(cond)
    return out, None


def to_json(conditions: list[BreakpointCondition]) -> str:
    return json.dumps({"conditions": [{k: getattr(c, k) for k in _FIELDS} for c in conditions]})


def save_conditions(connect: Callable, conditions: list[BreakpointCondition]) -> None:
    """Replace the stored list (raises on a database failure: the dashboard tells the user it was not saved)."""
    with connect() as conn:
        conn.execute(SET_SQL, (to_json(conditions),))
        conn.commit()


def load_conditions(connect: Callable) -> list[BreakpointCondition]:
    with connect() as conn:
        row = conn.execute(GET_SQL).fetchone()
        conn.rollback()
    if not row:
        return []
    value = row[0] if isinstance(row[0], dict) else json.loads(row[0])
    conds, err = parse_conditions(value.get("conditions", []))
    if err:
        raise ValueError("stored breakpoints invalid")
    return conds


def make_manager(timeout: float = DEFAULT_PAUSE_S) -> BreakpointManager:
    """The proxy's manager: no conditions until the store says so; a dev pause is capped at MAX_PAUSE_S."""
    return BreakpointManager(timeout=max(0.1, min(float(timeout), MAX_PAUSE_S)))


class BreakpointLoader:
    """Refreshes `manager`'s conditions from the store every `interval` seconds (daemon thread). A failure keeps the
    last snapshot and logs a warning once per distinct exception type."""

    def __init__(self, manager: BreakpointManager, connect: Callable, interval: float = 5.0):
        self.manager, self._connect, self.interval = manager, connect, float(interval)
        self.failures = 0
        self.last_error: Optional[str] = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="cc-breakpoint-loader", daemon=True)

    def start(self) -> "BreakpointLoader":
        self.refresh_once()
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def refresh_once(self) -> bool:
        try:
            conds = load_conditions(self._connect)
        except Exception as e:
            name = type(e).__name__
            self.failures += 1
            if name != self.last_error:
                logger.warning("breakpoints not refreshed, keeping the last set (fail open): %s", name)
            self.last_error = name
            return False
        self.last_error = None
        self.manager.set_conditions(conds)
        return True

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self.refresh_once()
