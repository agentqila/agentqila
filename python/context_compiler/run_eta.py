"""Run ETA, thin Python side: read compact per-run aggregates and hand them to the Rust model.

The decisions and the arithmetic live in crates/cc-analytics `eta` (active-time fold, shrunk conditional quantiles,
states, time-split calibration). This module only (1) reads, per run, its labels and the times of its requests
(never content), (2) builds the Rust `EtaModel` from the finished runs, and (3) asks it for estimates. Every failure
becomes `{"state": "unavailable"}`: the ETA is report-only and never blocks a page.

Settings (environment; defaults in `settings()`):

- `CC_ETA=off`            kill switch: every answer is `unavailable` with reason `disabled`.
- `CC_ETA_LIVE_WINDOW_S`  the recent-activity window (default 300): a run silent longer than this is `waiting`.
- `CC_ETA_WAITING_WINDOW_S` (default 3600): a run silent longer than this is not shown (`inactive`).
- `CC_ETA_MAX_GAP_S`      gaps up to this many seconds count as work (default 300).
- `CC_ETA_HISTORY_DAYS`   how far back the history reads (default 90); at most `MAX_HISTORY_RUNS` runs.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Optional

from context_compiler import _core

logger = logging.getLogger("context_compiler.run_eta")

CONTRACT = 1
MAX_HISTORY_RUNS = 20000
MAX_LIVE_RUNS = 200


def _strict() -> bool:
    return os.environ.get("CC_CORE_STRICT", "").strip() == "1"


def _handshake() -> bool:
    """Whether the loaded core answers the ETA contract. Under CC_CORE_STRICT=1 a core that does not raises
    ImportError; otherwise it is logged and every answer is `unavailable` (reason `unsupported_core`)."""
    try:
        ok = int(_core.eta_contract()) == CONTRACT
    except Exception:  # noqa: BLE001 - a core without the symbol does not speak the contract
        ok = False
    if not ok:
        msg = (f"context_compiler._core does not answer the run-ETA contract {CONTRACT}: ETAs are unavailable; "
               f"rebuild it: cd python && python dev_build_core.py")
        if _strict():
            raise ImportError(msg + " [CC_CORE_STRICT=1]")
        logger.error(msg)
    return ok


_SUPPORTED = _handshake()


def supported() -> bool:
    """Whether the loaded core can compute ETAs (checked once at import)."""
    return _SUPPORTED


def _num(name: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default
    return min(hi, max(lo, v))


def settings() -> dict:
    """The effective settings (read from the environment on every call)."""
    return {
        "enabled": os.environ.get("CC_ETA", "").strip().lower() not in ("off", "0", "false", "no"),
        "live_window_s": _num("CC_ETA_LIVE_WINDOW_S", 300.0, 30.0, 3600.0),
        "waiting_window_s": _num("CC_ETA_WAITING_WINDOW_S", 3600.0, 60.0, 86400.0),
        "max_gap_s": _num("CC_ETA_MAX_GAP_S", 300.0, 10.0, 3600.0),
        "history_days": _num("CC_ETA_HISTORY_DAYS", 90.0, 1.0, 3650.0),
    }


def core_config(s: Optional[dict] = None) -> dict:
    """The Rust `EtaConfig` fields this install overrides."""
    s = s or settings()
    live = s["live_window_s"]
    return {"max_gap_s": s["max_gap_s"], "live_window_s": live, "maybe_waiting_s": min(180.0, live * 0.6),
            "waiting_window_s": max(s["waiting_window_s"], live), "history_exclude_recent_s": live}


# One row per run: labels, start, the times of its requests (epoch seconds, 0.1 s) and the last request's latency.
# `{scope}` is empty in local mode; in shared mode it keeps the runs whose root run is in the caller's run set.
_RUN_COLS = """r.run_id::text, COALESCE(r.parent_run_id::text, ''), r.origin, r.client, r.agent_type, r.agent_name,
       EXTRACT(EPOCH FROM r.started_at)::float8, r.requests, r.cost_usd,
       a.ts, COALESCE(a.lat, 0) / 1000.0"""
_USAGE_LATERAL = """JOIN LATERAL (
        SELECT array_agg(ROUND(EXTRACT(EPOCH FROM u.created_at)::numeric, 1)::float8 ORDER BY u.created_at) AS ts,
               (array_agg(u.latency_ms ORDER BY u.created_at DESC))[1] AS lat
        FROM cc_llm_usage u WHERE u.run_id = r.run_id) a ON a.ts IS NOT NULL"""
HISTORY_SQL = f"""SELECT {_RUN_COLS}
FROM cc_runs r {_USAGE_LATERAL}
WHERE r.started_at >= NOW() - (%(days)s * INTERVAL '1 day'){{scope}}
ORDER BY r.started_at DESC LIMIT %(limit)s"""
LIVE_SQL = f"""SELECT {_RUN_COLS}
FROM cc_runs r {_USAGE_LATERAL}
WHERE r.ended_at >= NOW() - (%(window)s * INTERVAL '1 second'){{scope}}
ORDER BY r.ended_at DESC LIMIT %(limit)s"""
ONE_SQL = f"""SELECT {_RUN_COLS}
FROM cc_runs r {_USAGE_LATERAL}
WHERE (r.run_id = %(id)s::uuid OR r.parent_run_id = %(id)s::uuid){{scope}}
LIMIT %(limit)s"""


def _scope(runs_filter: Optional[dict]) -> tuple[str, dict]:
    """The SQL fragment and parameters keeping the runs of the caller's workspace (shared mode); none in local mode.
    A run counts when its root run (its parent, else itself) is in the run set, so a deeper descendant is left out
    rather than risk showing another workspace's timing."""
    if runs_filter is None:
        return "", {}
    from context_compiler.catalog_store import RUN_SET_SQL, run_set_params
    return "\n  AND COALESCE(r.parent_run_id, r.run_id) IN (" + RUN_SET_SQL + ")", run_set_params(runs_filter)


def _row(r: tuple) -> dict:
    rid, parent, origin, client, atype, name, started, requests, cost, ts, lat = r
    return {"run_id": rid, "parent_run_id": parent, "origin": origin or "", "client": client or "",
            "agent_type": atype or "", "name": name or "", "started_at": float(started or 0),
            "ts": [float(x) for x in (ts or [])], "last_latency_s": float(lat or 0),
            "requests": int(requests or 0), "cost_usd": float(cost or 0)}


def history_rows(conn: Any, runs_filter: Optional[dict] = None, days: Optional[float] = None) -> list[dict]:
    """The finished-run history: compact per-run aggregates, newest `MAX_HISTORY_RUNS` runs in the window."""
    frag, params = _scope(runs_filter)
    params.update(days=days if days is not None else settings()["history_days"], limit=MAX_HISTORY_RUNS)
    return [_row(r) for r in conn.execute(HISTORY_SQL.format(scope=frag), params).fetchall()]


def live_rows(conn: Any, runs_filter: Optional[dict] = None, window_s: Optional[float] = None) -> list[dict]:
    """Runs with activity inside the waiting window (their request times are read in full)."""
    frag, params = _scope(runs_filter)
    params.update(window=window_s if window_s is not None else core_config()["waiting_window_s"], limit=MAX_LIVE_RUNS)
    return [_row(r) for r in conn.execute(LIVE_SQL.format(scope=frag), params).fetchall()]


def one_rows(conn: Any, run_id: str, runs_filter: Optional[dict] = None) -> list[dict]:
    """The run and its direct children (so a parent can be `waiting_on_subagent`)."""
    frag, params = _scope(runs_filter)
    params.update(id=run_id, limit=MAX_LIVE_RUNS)
    return [_row(r) for r in conn.execute(ONE_SQL.format(scope=frag), params).fetchall()]


def unavailable(reason: str, run_id: str = "") -> dict:
    """The fail-closed answer: the page shows the elapsed time only."""
    return {"run_id": run_id, "state": "unavailable", "reason": reason}


_HIST_KEYS = ("origin", "client", "agent_type", "name", "started_at", "ts", "last_latency_s")
_LIVE_KEYS = ("run_id", "parent_run_id") + _HIST_KEYS


def build_model(rows: list[dict], now: Optional[float] = None) -> Any:
    """Fit the Rust model on history rows. Raises on a core that cannot (callers turn that into `unavailable`)."""
    now = time.time() if now is None else now
    hist = [{k: r[k] for k in _HIST_KEYS} for r in rows]
    return _core.EtaModel(json.dumps(hist, separators=(",", ":")), now, json.dumps(core_config()))


def estimate(model: Any, rows: list[dict], now: Optional[float] = None) -> list[dict]:
    """Estimates (same order as `rows`) from a fitted model; each carries the run's labels for the caller."""
    now = time.time() if now is None else now
    live = [{k: r[k] for k in _LIVE_KEYS} for r in rows]
    out = json.loads(model.estimate_batch(json.dumps(live, separators=(",", ":")), now))
    for e, r in zip(out, rows):
        e.update(origin=r["origin"], client=r["client"], agent_type=r["agent_type"], name=r["name"],
                 requests=r["requests"], cost_usd=r["cost_usd"], parent_run_id=r["parent_run_id"],
                 started_at=r["started_at"])
        e["spread"] = spread_of(e)
    return out


WIDE_SPREAD = 5.0


def spread_of(e: dict) -> dict:
    """How far an estimate's figure can be trusted (running-now-v3; the same rule as dashboard ds/eta.js `spreadOf`):
    `wide` when the answering group's p90/p10 > WIDE_SPREAD (or p10 is 0 while p90 is not), `mixed` when the group is
    coarser than the run's own kind (the run has an agent type, the group level is under 3), `verdict` 'suppress' (wide
    or mixed: show no figure), 'rough' (no calibrated range, so the spread is unknown) or 'ok'. Display only."""
    def num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf")
    p10, p90 = e.get("p10_s"), e.get("p90_s")
    known = num(p10) and num(p90) and p90 >= 0
    ratio = (p90 / p10) if known and p10 > 0 else None
    wide = bool(known and (p90 > 0 if ratio is None else ratio > WIDE_SPREAD))
    lvl = e.get("group_level")
    mixed = bool(e.get("agent_type")) and num(lvl) and lvl < 3
    return {"ratio": ratio, "wide": wide, "mixed": bool(mixed),
            "verdict": "suppress" if wide or mixed else ("ok" if known else "rough")}


def counts(estimates: list[dict]) -> dict:
    """How many live runs are in each state (the Overview's 'running now' line)."""
    c = {"computing": 0, "maybe_waiting": 0, "waiting": 0, "waiting_on_subagent": 0, "not_enough_history": 0}
    for e in estimates:
        s = e.get("state")
        if s == "estimate":
            c["computing"] += 1
        elif s in c:
            c[s] += 1
    return c
