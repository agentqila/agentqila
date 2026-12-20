"""Quality monitor wiring (plan 2026-11-05-quality-monitoring). Thin: every decision (arm, rework, statistics, trip) is
Rust (`_core.QualityMonitor`, cc-rules quality_signals); this reads settings, hands requests over, stores the rows and
the switch state in Postgres, raises the alert once and serves the dashboard view.

Fail-safe direction is off: with a database configured the feature does not run until the switch state was read.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Callable, Optional

logger = logging.getLogger("context_compiler.quality_monitor")

FEATURE = "stale_truncate"
COUNT_KEYS = ("requests", "retries", "calls", "rework", "refetch", "results", "errors", "cuts", "cost_units")


def _num(env: Any, key: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float(str(env.get(key, "")).strip())
    except ValueError:
        return default
    return min(max(v, lo), hi)


def settings(env: Any) -> dict:
    """The tunables (read once). Out-of-range values are clamped; unparsable ones fall back to the default."""
    return {
        "monitor": str(env.get("CC_QUALITY_MONITOR", "on")).strip().lower() != "off",
        "canary_pct": _num(env, "CC_CANARY_PCT", 5.0, 0.0, 50.0),
        "max_delta_pts": _num(env, "CC_QUALITY_MAX_REWORK_DELTA_PTS", 5.0, 0.0, 100.0),
        "min_calls": int(_num(env, "CC_QUALITY_MIN_CALLS", 200, 1, 10_000_000)),
        "window_turns": int(_num(env, "CC_QUALITY_WINDOW_TURNS", 8, 1, 1000)),
        "strikes": int(_num(env, "CC_QUALITY_TRIP_STRIKES", 2, 1, 100)),
        "eval_minutes": _num(env, "CC_QUALITY_EVAL_MINUTES", 10.0, 0.0, 1440.0),
        "lookback_hours": _num(env, "CC_QUALITY_LOOKBACK_HOURS", 72.0, 1.0, 720.0),
        "history": str(env.get("CC_QUALITY_HISTORY") or os.path.join(os.path.expanduser("~"), ".context-compiler",
                                                                      "quality-history.jsonl")),
    }


def cost_units(usage: dict) -> int:
    """Price-weighted input-token equivalents of one response (relative, model-agnostic; not USD)."""
    g = lambda k: int(usage.get(k) or 0)  # noqa: E731
    return int(g("input_tokens") + 1.25 * g("cache_write_tokens") + 0.1 * g("cache_read_tokens") + 5 * g("output_tokens"))


def read_history(path: str, last: int = 14) -> list:
    """The last `last` nightly result lines (counts-only JSON); [] when the file is absent or unreadable."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
    except OSError:
        return []
    out = []
    for ln in lines[-last:]:
        try:
            d = json.loads(ln)
            if isinstance(d, dict):
                out.append(d)
        except ValueError:
            continue
    return out


class QualityGate:
    """One feature's canary, signals and off-switch inside a proxy process."""

    def __init__(self, mode: str, env: Any = None, connect: Optional[Callable[[], Any]] = None,
                 emit_event: Optional[Callable[[dict], None]] = None, sink: Any = None, feature: str = FEATURE,
                 clock: Callable[[], float] = time.time) -> None:
        from context_compiler import _core
        self._core = _core
        self.mode = mode
        self.feature = feature
        self.cfg = settings(os.environ if env is None else env)
        self.connect = connect  # a callable returning a connection context manager, or None (no database)
        self.emit_event = emit_event
        self.sink = sink
        self.clock = clock
        self.mon = _core.QualityMonitor(2000, 2000, self.cfg["window_turns"], self.cfg["strikes"])
        self.known = connect is None  # with a database the state must be read first (fail safe)
        self.last_eval: Optional[dict] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

    # ---- request path (never raises) ----
    @property
    def enabled(self) -> bool:
        return self.mode in ("on", "shadow") and self.cfg["monitor"]

    def arm(self, workspace: str, conv: str) -> Optional[str]:
        return self._core.quality_arm(self.mode, workspace or "", conv or "", self.cfg["canary_pct"])

    def tripped(self) -> bool:
        return bool(self.mon.state()["tripped"])

    def effective(self, arm: Optional[str]) -> str:
        """The mode this request runs in (Rust): off when tripped, state unknown, or in the canary arm."""
        return self._core.quality_effective_mode(self.mode, self.tripped(), self.known, arm)

    def observe(self, data: dict, conv: str, workspace: str, run_id: str, arm: str, cut_ids: list) -> dict:
        try:
            return self.mon.observe(data, conv or "", workspace or "", run_id or "", arm, list(cut_ids or ()), self.clock())
        except BaseException as e:  # a pyo3 PanicException is a BaseException
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            logger.debug("quality signals not observed: %s", type(e).__name__)
            return {}

    def record_cost(self, workspace: str, run_id: str, arm: Optional[str], usage: dict) -> None:
        if not arm:
            return
        try:
            self.mon.add_cost(self.clock(), workspace or "", run_id or "", arm, cost_units(usage))
        except Exception as e:
            logger.debug("quality cost not recorded: %s", type(e).__name__)

    # ---- storage ----
    def flush(self) -> int:
        """Hands the accumulated rows to the sink queue (additive upserts). Returns the rows queued."""
        rows = self.mon.drain()
        if self.sink is None or not hasattr(self.sink, "emit_quality_signals"):
            return 0
        for r in rows:
            self.sink.emit_quality_signals({**r, "feature": self.feature})
        return len(rows)

    def refresh_state(self) -> bool:
        """Reads the persisted switch; True when it could be read. A reset or a trip by another replica is picked up."""
        if self.connect is None:
            self.known = True
            return True
        try:
            with self.connect() as conn:
                row = conn.execute(
                    "SELECT state, reason, EXTRACT(EPOCH FROM tripped_at), EXTRACT(EPOCH FROM reset_at) "
                    "FROM cc_feature_switches WHERE feature = %s AND workspace_id = ''", (self.feature,)).fetchone()
        except Exception as e:
            logger.warning("quality switch state not readable (feature stays off): %s", type(e).__name__)
            self.known = False
            return False
        cur = self.mon.state()
        if row is None:
            t, reason, ta, ra = False, "", 0.0, 0.0
        else:
            t, reason, ta, ra = row[0] == "tripped", row[1] or "", float(row[2] or 0), float(row[3] or 0)
        if t != cur["tripped"] or ra != cur["reset_at"]:
            self.mon.load_state(t, reason, ta, ra)
        self.known = True
        return True

    def _sums(self, conn: Any, since: float) -> dict:
        cols = ", ".join(f"COALESCE(SUM({k}), 0)" for k in COUNT_KEYS)
        rows = conn.execute(
            f"SELECT arm, {cols} FROM cc_quality_signals WHERE feature = %s AND scope = 'workspace' "
            "AND window_start >= to_timestamp(%s) GROUP BY arm", (self.feature, since)).fetchall()
        return {r[0]: {k: int(v) for k, v in zip(COUNT_KEYS, r[1:])} for r in rows}

    def _harness_loss(self, since: float) -> Optional[str]:
        h = read_history(self.cfg["history"], 1)
        if h and h[-1].get("status") == "loss" and float(h[-1].get("ts") or 0) > since:
            return "harness_loss"
        return None

    def evaluate_once(self) -> Optional[dict]:
        """One monitor tick: reads the sums, evaluates (Rust), trips and alerts once. Only runs while the feature is
        `on`; shadow and off change nothing, so there is nothing to protect. Returns the evaluation or None."""
        if self.mode != "on" or not self.cfg["monitor"] or self.connect is None:
            return None
        if not self.refresh_state() or self.tripped():
            return None
        now = self.clock()
        since = max(now - self.cfg["lookback_hours"] * 3600, float(self.mon.state()["reset_at"]))
        try:
            with self.connect() as conn:
                sums = self._sums(conn, since)
        except Exception as e:
            logger.warning("quality signals not readable: %s", type(e).__name__)
            return None
        empty = {k: 0 for k in COUNT_KEYS}
        main = sums.get("MAIN", empty)
        canary = sums.get("CANARY", empty)
        comparator, base = "canary", canary
        if canary["calls"] < self.cfg["min_calls"] and sums.get("SHADOW", empty)["calls"] >= self.cfg["min_calls"]:
            comparator, base = "baseline", sums["SHADOW"]  # the pre-enable shadow data, a weaker control
        ev = self.mon.evaluate(main, base, self.cfg["max_delta_pts"], self.cfg["min_calls"], now, True)
        ev["comparator"] = comparator
        reason = ev.get("trip")
        if reason is None:
            hl = self._harness_loss(float(self.mon.state()["reset_at"]))
            if hl and self.mon.trip_now(hl, now):
                reason = hl
                ev["trip"] = hl
        self.last_eval = ev
        self._persist(ev, now)
        return ev

    def _announce(self) -> None:
        """Records the mode and canary percent (so the dashboard, a different process, can show them)."""
        if self.connect is None:
            return
        info = json.dumps({"mode": self.mode, "canary_pct": self.cfg["canary_pct"]})
        try:
            with self.connect() as conn:
                conn.execute(
                    "INSERT INTO cc_feature_switches (feature, workspace_id, state, detail) VALUES (%s, '', 'active', %s::jsonb) "
                    "ON CONFLICT (feature, workspace_id) DO UPDATE SET detail = cc_feature_switches.detail || EXCLUDED.detail",
                    (self.feature, info))
        except Exception as e:
            logger.debug("quality mode not announced: %s", type(e).__name__)

    def _detail(self, ev: dict) -> str:
        keep = {"verdict": ev.get("verdict"), "reason": ev.get("reason"), "comparator": ev.get("comparator"),
                "canary_pct": self.cfg["canary_pct"], "mode": self.mode, "min_calls": self.cfg["min_calls"],
                "max_delta_pts": self.cfg["max_delta_pts"], "metrics": ev.get("metrics"),
                "cost_per_request_units": ev.get("cost_per_request_units")}
        return json.dumps(keep)

    def _persist(self, ev: dict, now: float) -> None:
        """Stores the evaluation; a trip is one conditional UPDATE, and only the replica that changed the row alerts."""
        try:
            with self.connect() as conn:
                conn.execute(
                    "INSERT INTO cc_feature_switches (feature, workspace_id, state, detail, evaluated_at) "
                    "VALUES (%s, '', 'active', %s::jsonb, NOW()) ON CONFLICT (feature, workspace_id) DO UPDATE SET "
                    "evaluated_at = NOW(), detail = CASE WHEN cc_feature_switches.state = 'tripped' "
                    "THEN cc_feature_switches.detail ELSE EXCLUDED.detail END", (self.feature, self._detail(ev)))
                if ev.get("trip"):
                    won = conn.execute(
                        "UPDATE cc_feature_switches SET state = 'tripped', reason = %s, detail = %s::jsonb, "
                        "tripped_at = NOW(), updated_at = NOW() WHERE feature = %s AND workspace_id = '' "
                        "AND state <> 'tripped' RETURNING 1", (ev["trip"], self._detail(ev), self.feature)).fetchone()
                    if won and self.emit_event is not None:
                        self.emit_event({"kind": "quality_trip", "action": "warn", "message": self.trip_message(ev)})
        except Exception as e:
            logger.warning("quality evaluation not stored: %s", type(e).__name__)

    @staticmethod
    def trip_message(ev: dict) -> str:
        worst = next((m for m in ev.get("metrics") or () if m.get("worse")), None)
        why = ev.get("trip") or ""
        if worst:
            c = worst["cmp"]
            why += (f": {worst['name']} {c['rate_a'] * 100:.1f}% vs {c['rate_b'] * 100:.1f}% "
                    f"({ev.get('comparator')}, n={worst['n_main']}/{worst['n_base']})")
        return f"stale truncation switched off automatically ({why}); an admin re-enables it after review"

    # ---- background ----
    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        self.refresh_state()
        self._announce()

        def loop() -> None:
            last_eval = 0.0
            while not self._stop.wait(30.0):
                try:
                    self.flush()
                    if self.clock() - last_eval >= self.cfg["eval_minutes"] * 60:
                        last_eval = self.clock()
                        self.evaluate_once()
                    elif not self.known:
                        self.refresh_state()
                except Exception as e:
                    logger.warning("quality monitor tick failed: %s", type(e).__name__)
        self._thread = threading.Thread(target=loop, name="cc-quality-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()


# ---- dashboard side: reads and the admin re-enable (SQL only; the maths is Rust) ----
def reenable(conn: Any, feature: str, by: str) -> bool:
    """Admin action: clears a trip. True when a tripped row was reset. Evaluations then only see newer data."""
    row = conn.execute(
        "UPDATE cc_feature_switches SET state = 'active', reason = '', reset_at = NOW(), reset_by = %s, "
        "updated_at = NOW() WHERE feature = %s AND workspace_id = '' AND state = 'tripped' RETURNING 1",
        (str(by)[:100], feature)).fetchone()
    return bool(row)


def view(conn: Any, feature: str, mode: str, workspace: Optional[str], hours: float = 168.0,
         history_path: str = "", switch_conn: Any = None, hierarchy: Optional[dict] = None) -> dict:
    """The quality monitor view of one feature: state, canary percent, MAIN vs CANARY rates (Rust statistics,
    not fed to a switch), last evaluation, trip reason and the last 14 nightly results. `workspace`: None = all."""
    from context_compiler import _core
    cfg = settings(os.environ)
    # the switch row is install-wide (workspace_id ''): read it on `switch_conn` (the system connection) when given, so a
    # workspace-scoped session sees the same state as everyone and never a missing row that would show 'on'
    sw = (switch_conn or conn).execute(
        "SELECT state, reason, detail, EXTRACT(EPOCH FROM tripped_at), EXTRACT(EPOCH FROM reset_at), reset_by, "
        "EXTRACT(EPOCH FROM evaluated_at) FROM cc_feature_switches WHERE feature = %s AND workspace_id = ''",
        (feature,)).fetchone()
    cols = ", ".join(f"COALESCE(SUM({k}), 0)" for k in COUNT_KEYS)
    since = max(time.time() - hours * 3600, float(sw[4] or 0) if sw else 0)
    where, params = "", [feature, since]
    if workspace is not None:
        where, params = " AND workspace_id = %s", params + [workspace]
    signal_scope = "workspace"
    if hierarchy is not None:
        from context_compiler.eval_scope import run_hierarchy_predicate
        predicate, args = run_hierarchy_predicate("hierarchy_run.run_id", hierarchy)
        where += " AND EXISTS (SELECT 1 FROM cc_runs hierarchy_run WHERE hierarchy_run.run_id::text = cc_quality_signals.run_id AND " + predicate + ")"
        params += args
        signal_scope = "run"
    rows = conn.execute(
        f"SELECT arm, {cols} FROM cc_quality_signals WHERE feature = %s AND scope = '{signal_scope}' "
        f"AND window_start >= to_timestamp(%s){where} GROUP BY arm", params).fetchall()
    sums = {r[0]: {k: int(v) for k, v in zip(COUNT_KEYS, r[1:])} for r in rows}
    empty = {k: 0 for k in COUNT_KEYS}
    ev = _core.QualityMonitor().evaluate(sums.get("MAIN", empty), sums.get("CANARY", empty), cfg["max_delta_pts"],
                                         cfg["min_calls"], time.time(), False)
    detail = (sw[2] if sw and isinstance(sw[2], dict) else {}) or {}
    mode = detail.get("mode") or mode
    state = "off" if mode == "off" else ("tripped" if sw and sw[0] == "tripped" else mode)
    return {
        "feature": feature, "state": state, "configured_mode": mode, "canary_pct": detail.get("canary_pct", cfg["canary_pct"]),
        "min_calls": cfg["min_calls"], "max_delta_pts": cfg["max_delta_pts"], "hours": hours,
        "arms": {a: sums.get(a, empty) for a in ("MAIN", "CANARY", "SHADOW")},
        "comparison": {"verdict": ev["verdict"], "reason": ev["reason"], "metrics": ev["metrics"],
                       "cost_per_request_units": ev["cost_per_request_units"]},
        "trip": ({"reason": sw[1], "at": sw[3], "detail": None if hierarchy is not None else detail.get("metrics")} if sw and sw[0] == "tripped" else None),
        "reset": {"at": sw[4], "by": sw[5]} if sw and sw[4] else None,
        "last_evaluated_at": sw[6] if sw else None,
        "last_evaluation": {k: detail.get(k) for k in ("verdict", "reason", "comparator")} if detail else None,
        "history": [] if hierarchy is not None else read_history(history_path or cfg["history"], 14),
        "scope": hierarchy, "switch_scope": "installation",
    }
