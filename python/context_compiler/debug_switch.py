"""The console switch for debug mode: storage and the proxy-side applier. Every decision (who may not, the typed
confirmation, the expiry, the settings limits, whether the environment wins) is Rust's (`cc-safety` `debug_switch`,
through `_core.debug_switch_plan` / `_resolve` / `_limits`); this module only stores the record and calls it.

The record lives in `cc_instance_settings` under `CC_PROXY_DEBUG_SWITCH` (not an editable registry setting, so the
Settings page never lists it). The proxy polls it (`DebugSwitchWatcher`) and starts, reconfigures or disables its
`DebugMode` without a restart. Nothing is ever held without an audit trail: the caller builds the `DebugMode` from the
same audit writer a start-up with `CC_PROXY_DEBUG=1` uses, and refuses to build one when there is none."""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Callable, Mapping, Optional

from context_compiler import _core

logger = logging.getLogger("cc_proxy.debug.switch")


def available() -> bool:
    """Whether the compiled core has the switch logic."""
    return hasattr(_core, "debug_switch_plan") and hasattr(_core, "debug_switch_resolve")


def limits() -> dict:
    """The constants the page shows (typed word, minute choices, ranges): Rust's."""
    return json.loads(_core.debug_switch_limits())


def read_record(conn: Any) -> Optional[str]:
    """The stored record text, or None. The caller owns the connection."""
    row = conn.execute("SELECT value FROM cc_instance_settings WHERE name = %s", (limits()["key"],)).fetchone()
    return row[0] if row else None


def write_record(conn: Any, record: Mapping[str, Any], actor: str) -> None:
    """Upsert the record (the caller commits)."""
    conn.execute("INSERT INTO cc_instance_settings (name, value, updated_at, updated_by) VALUES (%s, %s, NOW(), %s) "
                 "ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW(), updated_by = EXCLUDED.updated_by",
                 (limits()["key"], json.dumps(record, sort_keys=True), (actor or "unknown")[:255]))


def plan(request: Mapping[str, Any], env: Optional[str], current: Optional[str], actor: str, now: Optional[float] = None) -> dict:
    """`{"ok": True, "record": {...}}` or `{"ok": False, "error", "message"}` (Rust)."""
    return json.loads(_core.debug_switch_plan(json.dumps(dict(request)), env, current, time.time() if now is None else now, actor))


def resolve(stored: Optional[str], env: Optional[str], now: Optional[float] = None) -> dict:
    """`{"state": on|off|expired|env_on|env_off, "locked", "settings"?, "until"?, "by"?, "at"?}` (Rust)."""
    return json.loads(_core.debug_switch_resolve(stored, env, time.time() if now is None else now))


def view(stored: Optional[str], env: Optional[str], now: Optional[float] = None) -> dict:
    """What GET /api/debug/setup adds as `switch`: the resolved state plus the limits the form needs. No secret."""
    r = resolve(stored, env, now)
    lim = limits()
    return {"state": r["state"], "locked": bool(r.get("locked")),
            "locked_reason": "CC_PROXY_DEBUG is set in the environment of the proxy and this dashboard, so it decides; remove it there to switch from here." if r.get("locked") else "",
            "until": r.get("until"), "by": r.get("by") or None, "at": r.get("at"), "settings": r.get("settings"),
            "limits": {"confirm": lim["confirm"], "minutes": lim["minutes"], "default_minutes": lim["default_minutes"],
                       "min_timeout_s": lim["min_timeout_s"], "max_timeout_s": lim["max_timeout_s"], "max_paused": lim["max_paused"],
                       "on_timeout": ["reject", "release"]}}


class DebugSwitchWatcher:
    """Applies the stored switch to the proxy's DebugMode, at most once per `interval_s`.

    `read()` returns the stored record text or None (a database error raises; the previous state then stands only until
    the record's own expiry, which the watcher also enforces on its own clock). `build(settings)` returns a new,
    configured `DebugMode` or None when it cannot be built safely (no audit trail): then nothing is held. `put(dbg)`
    hands the proxy the DebugMode the watcher created; it keeps it (disabled) after an off, so held requests still end by
    their own rules. When the environment decides (`CC_PROXY_DEBUG` set) the watcher does nothing: the start-up value
    stands."""

    def __init__(self, *, read: Callable[[], Optional[str]], build: Callable[[dict], Any],
                 put: Callable[[Any], None], env: Callable[[], Optional[str]], interval_s: float = 5.0,
                 clock: Callable[[], float] = time.time):
        self._read, self._build, self._put, self._env = read, build, put, env
        self._owned: Any = None
        self._stored: Optional[str] = None
        self._lock = threading.Lock()
        self._interval, self._clock = interval_s, clock
        self._last = float("-inf")
        self._applied: Optional[dict] = None   # the settings the owned DebugMode runs with while on
        self._until: Optional[float] = None
        self.wanted = False  # the stored switch says on (whether or not a DebugMode could be built)
        self.error: str = ""

    @property
    def until(self) -> Optional[float]:
        """When the console switch turns itself off (epoch seconds), or None when it is not on."""
        return self._until

    def poll(self, force: bool = False) -> None:
        """Read the stored record (at most every `interval_s`) and apply Rust's answer. Between reads the last record is
        resolved again on every call, so an expiry never waits for the next read. One caller at a time; a second skips."""
        if not self._lock.acquire(blocking=False):
            return
        try:
            now = self._clock()
            env = self._env()
            if env is not None and env.strip():
                return
            if force or now - self._last >= self._interval:
                self._last = now
                try:
                    self._stored = self._read()
                    self.error = ""
                except Exception as e:  # noqa: BLE001 - a database error never turns debug mode on; the last record stands to its expiry
                    self.error = type(e).__name__
                    logger.warning("debug switch not read: %s", self.error)
            self._apply(resolve(self._stored, env, now), now)
        finally:
            self._lock.release()

    def _apply(self, r: dict, now: float) -> None:
        if r["state"] == "on":
            settings = r["settings"]
            self._until = r.get("until")
            self.wanted = True
            if self._owned is None:
                dbg = self._build(settings)
                if dbg is None:  # no audit trail (or no core): nothing is held
                    self._until = None
                    return
                self._owned = dbg
                self._put(dbg)
            elif self._applied == settings and self._owned.enabled:
                return
            else:
                self._owned.settings = dict(settings)
                if self._owned.configure(True, actor="console", reason="console", **settings).get("ok") is not True:
                    logger.warning("debug mode not reconfigured: invalid settings")
                    self._until = None
                    return
            self._applied = dict(settings)
            logger.warning("Debug mode switched ON from the console until %s", r.get("until"))
            return
        self.wanted = False
        # off / expired: stop admitting; what is held ends by its own timer or a person's decision (existing rules)
        self._until = None
        if self._owned is not None and self._owned.enabled:
            try:
                self._owned.configure(False, actor="console", reason=r["state"], **(self._applied or {}))
            except Exception as e:  # noqa: BLE001
                logger.warning("debug mode not disabled cleanly: %s", type(e).__name__)
            self._applied = None
            logger.warning("Debug mode switched OFF (%s)", r["state"])
