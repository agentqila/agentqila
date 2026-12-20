"""Time use of runs: where wall-clock went (model working, tools acting, idle), per run and per day.

All arithmetic is Rust (`cc_analytics::time_use`, bound as `_core.time_use` / `_core.time_use_days`); this module
turns the rows the dashboard read into the JSON the core takes and shapes what it returns. Fails open: a core
without the symbols (an old build) or a bad result gives an `available: false` payload, never an exception.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Iterable

logger = logging.getLogger("context_compiler.time_use")

#: What the idle figure means. The proxy sees the gaps between requests and tool spans, not who was waiting.
IDLE_COPY = ("idle / waiting (the proxy cannot tell whether a person or the client was waiting)")
UNAVAILABLE = {"available": False,
               "reason": "time use needs a newer core build (context_compiler._core.time_use is missing)"}


def _ms(ts) -> int:
    """Unix milliseconds of a datetime."""
    return int(round(ts.timestamp() * 1000))


def call_input(created_at, latency_ms, recache_if_expired_usd: float, prior_1h: bool) -> dict:
    """A usage row as a core ModelCall: `[created_at - latency_ms, created_at]`, untimed without a latency
    (the row is written after the reply, so created_at is the end of the call). `recache_if_expired_usd` is the
    estimate of the call's cache write at write price minus read price; `prior_1h` is whether an earlier call of the
    same run wrote 1-hour cache (the expiry threshold is then 3600 s)."""
    end = _ms(created_at)
    iv = None if latency_ms is None else {"start_ms": end - max(0, int(latency_ms)), "end_ms": end}
    return {"iv": iv, "recache_if_expired_usd": float(recache_if_expired_usd or 0.0), "prior_1h": bool(prior_1h)}


def calls_from_rows(rows: Iterable) -> tuple:
    """`({run_id: [core ModelCall]}, unpriced_calls)` from usage rows `(run_id, created_at, latency_ms, model,
    cache_write_tokens, cache_write_1h_tokens)` in time order. `prior_1h` is a running OR of 1-hour writes over the
    EARLIER calls of the same run (llm_usage.cache_ttl semantics, per conversation). The recache estimate prices the
    1-hour part at the 1-hour tier and the rest at the 5-minute tier (llm_usage.recache_usd, write price minus read
    price); an unpriced model is $0 and counted in `unpriced_calls` when it had a cache write to price."""
    from context_compiler.cost_tracker import _lookup
    from context_compiler.llm_usage import recache_usd
    out: dict = {}
    held: set = set()
    unpriced = 0
    for run_id, created, latency, model, cw, cw1h in rows:
        cw, cw1h = max(int(cw or 0), 0), max(int(cw1h or 0), 0)
        cw1h = min(cw1h, cw)
        usd = 0.0
        if cw:
            if _lookup(model or "") is None:
                unpriced += 1
            else:
                usd = recache_usd(model, cw - cw1h, False) + recache_usd(model, cw1h, True)
        out.setdefault(run_id, []).append(call_input(created, latency, usd, run_id in held))
        if cw1h > 0:
            held.add(run_id)
    return out, unpriced


def tool_input(start, end, label: str) -> dict:
    """A tool span as a core ToolSpan."""
    return {"iv": {"start_ms": _ms(start), "end_ms": _ms(end)}, "label": label}


def run_input(started_at, ended_at) -> dict:
    return {"start_ms": _ms(started_at), "end_ms": _ms(ended_at)}


def _shape(t: dict) -> dict:
    """The core's tuples as objects: buckets and slowest."""
    out = dict(t)
    out["recache_basis"] = "estimated"  # recache_usd is a priced counterfactual, not a billed figure
    out["buckets"] = [{"bucket": b, "gaps": int(n), "ms": int(ms)} for b, n, ms in t.get("buckets", [])]
    out["slowest"] = [{"label": l, "ms": int(ms), "spans": int(n)} for l, ms, n in t.get("slowest", [])]
    return out


def available() -> bool:
    """Whether this core can compute time use (an old build lacks the symbols)."""
    return _fn("time_use") is not None and _fn("time_use_days") is not None


def _fn(name: str):
    try:
        from context_compiler import _core
    except Exception:  # pragma: no cover - the core is always importable where the dashboard runs
        return None
    return getattr(_core, name, None)


def run_time_use(inp: dict, running: bool, ttl_5m_s: int = 300, unpriced: int = 0, truncated: bool = False) -> dict:
    """The TimeUse of one run (shaped) plus `copy.idle`, `running`, `available`, `truncated` (a row cap cut the data)
    and `recache_unpriced` / `unpriced_calls` (calls on an unpriced model: $0 in recache_usd)."""
    fn = _fn("time_use")
    if fn is None:
        return dict(UNAVAILABLE)
    try:
        t = _shape(json.loads(fn(json.dumps({**inp, "ttl_5m_s": ttl_5m_s}))))
    except Exception as e:
        logger.warning("time_use skipped: %s", type(e).__name__)
        return {"available": False, "reason": "time use could not be computed"}
    return {"available": True, "running": bool(running), "truncated": bool(truncated),
            "recache_unpriced": unpriced > 0, "unpriced_calls": int(unpriced), **t, "copy": {"idle": IDLE_COPY}}


def daily_time_use(runs: Iterable[dict], ttl_5m_s: int = 300, truncated: bool = False, unpriced: int = 0) -> dict:
    """`{available, days}`: `days` is the per-day TimeUse (shaped, gaps left out: they are per run), days in order;
    `truncated` and `recache_unpriced` / `unpriced_calls` as for one run; `available` false with no days when the core lacks `time_use_days` or its result is bad."""
    unavailable = {**UNAVAILABLE, "days": []}
    fn = _fn("time_use_days")
    if fn is None:
        return unavailable
    try:
        days = json.loads(fn(json.dumps({"runs": list(runs), "ttl_5m_s": ttl_5m_s})))
        if not isinstance(days, list):
            raise ValueError("time_use_days did not return a list")
        out = []
        for d in days:
            d = _shape(d)
            d["gap_count"] = len(d.pop("gaps", []))
            out.append(d)
        return {"available": True, "truncated": bool(truncated), "recache_unpriced": unpriced > 0,
                "unpriced_calls": int(unpriced), "days": out}
    except Exception as e:
        logger.warning("time_use_days skipped: %s", type(e).__name__)
        return {**unavailable, "reason": "time use could not be computed"}
