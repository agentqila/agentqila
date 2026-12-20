"""Run health: tool latency and failures, agent outcomes and per-turn health of a run and its subagent runs.

Pure: the dashboard reads the rows (dashboard/server.py: _DashboardDB.query_run_health) and this module
builds the payload of GET /api/runs/{run_id}/health.

Failure data: a tool span's error status is known only when the proxy recorded its tool_result's is_error
flag (task_completed set; newer spans also carry `metadata.error_tracked`, metrics/postgres.py SPAN_END_SQL).
Older spans have no error information: they are neither errors nor successes (tracked_tool_calls counts the
known ones), and the payload says whether failures were recorded ('tracked'), for some calls only
('partial') or not at all ('not_recorded') instead of reporting zero errors.

Agent status: failed = a blocked request, its last tool call errored, or its Task (agent) span errored;
ok when some error status is known and nothing failed; else unknown. Proxy-internal errors (a AQ step
failed and the request continued unchanged) are reported as cc_errors, never as failures or wrong turns.

Turns: rows carry their turn_seq; rows without one (older data) are placed by time like the timeline
(run_timeline: the latest turn that started at or before them, else turn 0). Tool and agent spans count
as a turn's tool calls (an agent span is the Task call that ran the subagent).
"""
from __future__ import annotations

import bisect
from datetime import datetime, timezone
from typing import Any, Optional

from context_compiler.run_timeline import _link_agents, _span_event, _ts, _turn

#: Reasons a turn went wrong, in display order.
WRONG_REASONS = ("tool_error", "retry", "blocked", "warned", "cache_miss")
_EARLY = datetime.min.replace(tzinfo=timezone.utc)


def _f(v: Any) -> Optional[float]:
    return round(float(v), 1) if v is not None else None


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


class _Placer:
    """Turn of a row: its own turn_seq, else by time between turn starts, else 0."""

    def __init__(self, items: list):
        starts: dict = {}
        for t, ts in items:
            if t and ts is not None and (t not in starts or ts < starts[t]):
                starts[t] = ts
        self._bounds = sorted((ts, t) for t, ts in starts.items())
        self._times = [b[0] for b in self._bounds]

    def turn(self, t: Optional[int], ts: Optional[datetime]) -> int:
        if t is not None:
            return t
        i = bisect.bisect_right(self._times, ts) - 1 if ts is not None else -1
        return self._bounds[i][1] if i >= 0 else 0


def build_health(run: dict, children: list, requests: list, spans: list, tool_stats: list, slowest: list,
                 truncated: bool = False) -> dict:
    """Health payload. run/children: run dicts (server._run_dict); requests: query_run_requests rows (with
    `retry`); spans: run_timeline span rows plus error_tracked at index 14; tool_stats: (name, calls, open,
    p50 ms, p95 ms, max ms, errors, tracked calls) per tool (all of the family's tool spans, SQL
    percentile_cont); slowest: (name, span_id, turn_seq, duration ms, start, run_id), at most 10 per tool."""
    root = run["run_id"]
    events = span_events(spans)  # (event, tracked)
    reqs = [r for r in requests or () if isinstance(r, dict)]
    placer = _Placer([(_turn(r.get("turn_seq")), _ts(r.get("created_at"))) for r in reqs]
                     + [(e["_turn"], e["_t"]) for e, _ in events])

    # ── tools ──
    slow_by: dict = {}
    for name, sid, turn, ms, start, rid in slowest or ():
        st = _ts(start)
        slow_by.setdefault(str(name), []).append({
            "span_id": str(sid), "turn_seq": placer.turn(_turn(turn), st), "duration_ms": _f(ms),
            "started_at": _iso(st), "run_id": str(rid) if rid else None})
    tools = []
    for name, calls, open_, p50, p95, mx, errors, tracked in tool_stats or ():
        tracked, errors = int(tracked or 0), int(errors or 0)
        tools.append({"name": str(name), "calls": int(calls or 0), "open": int(open_ or 0), "p50_ms": _f(p50),
                      "p95_ms": _f(p95), "max_ms": _f(mx), "errors": errors, "tracked_calls": tracked,
                      "error_tracked": tracked > 0,
                      "error_rate": round(errors / tracked, 4) if tracked else None,
                      "slowest": sorted(slow_by.get(str(name), []), key=lambda s: -(s["duration_ms"] or 0))[:10]})
    tools.sort(key=lambda t: (-(t["p95_ms"] or 0), t["name"]))

    # From the full per-tool stats (every tool span of the family, not the capped span list): tracked calls
    # vs finished calls.
    n_tracked = sum(t["tracked_calls"] for t in tools)
    n_done = sum(max(t["calls"] - t["open"], 0) for t in tools)
    failure_data = ("not_recorded" if not n_tracked else "tracked" if n_tracked >= n_done else "partial")

    agents = agent_outcomes(run, children, events)

    # ── turns ──
    turns: dict = {}

    def g(t: int) -> dict:
        return turns.setdefault(t, {"turn_seq": t, "_s": None, "_e": None, "requests": 0, "tool_calls": 0,
                                    "tracked_tool_calls": 0, "tool_errors": 0, "cc_errors": 0, "retries": 0, "warned": 0, "blocked": 0, "cache_misses": 0})

    def span_time(x: dict, s: Optional[datetime], e: Optional[datetime]) -> None:
        if s is not None and (x["_s"] is None or s < x["_s"]):
            x["_s"] = s
        end = e or s
        if end is not None and (x["_e"] is None or end > x["_e"]):
            x["_e"] = end

    for r in reqs:
        ts = _ts(r.get("created_at"))
        x = g(placer.turn(_turn(r.get("turn_seq")), ts))
        x["requests"] += 1
        x["retries"] += int(bool(r.get("retry")))
        x["warned"] += int(bool(r.get("warned")))
        x["blocked"] += int(bool(r.get("blocked")))
        x["cache_misses"] += int(bool(r.get("miss")))
        x["cc_errors"] += int(bool(r.get("error")))  # proxy-internal: shown, never a wrong-turn reason
        span_time(x, ts, None)
    for e, tr in events:
        x = g(placer.turn(e["_turn"], e["_t"]))
        x["tool_calls"] += 1
        x["tracked_tool_calls"] += int(tr)
        x["tool_errors"] += int(e["status"] == "error")
        span_time(x, e["_t"], _ts(e["end_time"]))
    out_turns = []
    for t in sorted(turns, reverse=True):  # latest turn first
        x = turns[t]
        s, e = x.pop("_s"), x.pop("_e")
        flags = {"tool_error": x["tool_errors"], "retry": x["retries"], "blocked": x["blocked"],
                 "warned": x["warned"], "cache_miss": x["cache_misses"]}
        reasons = [k for k in WRONG_REASONS if flags[k]]
        out_turns.append({**x, "started_at": _iso(s),
                          "duration_s": round((e - s).total_seconds(), 3) if s and e else 0.0,
                          "wrong": bool(reasons), "reasons": reasons})

    # the main agent first, then its subagents newest first
    agents = [a for a in agents if a["main"]] + sorted((a for a in agents if not a["main"]),
                                                       key=lambda a: str(a.get("started_at") or ""), reverse=True)
    return {"run_id": root, "tools": tools, "agents": agents, "turns": out_turns, "failure_data": failure_data,
            "truncated": bool(truncated)}


def span_events(spans: list) -> list:
    """(event, tracked) of the tool and agent span rows (run_timeline._span_event)."""
    events = []
    for row in spans or ():
        if len(row) > 4 and row[3] in ("tool", "agent"):
            ev = _span_event(row)
            events.append((ev, ev["tracked"]))
    return events


def tool_summary(events: list) -> dict:
    """run_id -> {calls, tracked, errors, last_status, last_at, open_start} over the tool events: tool calls,
    those with a known error status, errored calls, the status of the latest-started call, the latest
    activity (end, else start) and the start of the latest still-open call. The dashboard computes the same
    per run in SQL (server.AGENT_TOOL_STATS_SQL) so no span cap applies."""
    out: dict = {}
    for e, tr in events:
        if e["kind"] != "tool":
            continue
        x = out.setdefault(e["run_id"], {"calls": 0, "tracked": 0, "errors": 0, "last_status": None, "_last": None,
                                         "last_at": None, "open_start": None})
        x["calls"] += 1
        x["tracked"] += int(bool(tr))
        x["errors"] += int(e["status"] == "error")
        t = e["_t"] or _EARLY
        if x["_last"] is None or t >= x["_last"]:
            x["_last"], x["last_status"] = t, e["status"]
        at = _ts(e["end_time"]) or e["_t"]
        if at is not None and (x["last_at"] is None or at > x["last_at"]):
            x["last_at"] = at
        if e["status"] == "open" and e["_t"] is not None and (x["open_start"] is None or e["_t"] > x["open_start"]):
            x["open_start"] = e["_t"]
    for x in out.values():
        x.pop("_last")
    return out


def agent_outcomes(run: dict, children: list, events: list, tools: Optional[dict] = None) -> list:
    """Per agent (the run first, then its children): stats and status. events: span_events(spans) (only the
    agent spans are used when `tools`, a tool_summary-shaped dict per run id, is given).

    failed = a blocked request, its last tool call errored, or its Task (agent) span errored; ok when some
    error status is known and nothing failed; else unknown. `agent_span_id` is the Task span that ran it."""
    root = run["run_id"]
    linked = _link_agents([e for e, _ in events if e["kind"] == "agent"], children)
    agent_span = {c["run_id"]: (e, tr) for e, tr in events if e["kind"] == "agent"
                  for c in [linked.get(e["span_id"])] if c}
    if tools is None:
        tools = tool_summary(events)
    agents = []
    for r in [run] + list(children):
        rid = r["run_id"]
        own = tools.get(rid) or {}
        span = agent_span.get(rid)
        last_failed = own.get("last_status") == "error"
        # Proxy-internal errors (the request continued unchanged) are not the agent's failure: cc_errors.
        failed = (int(r.get("blocked") or 0) > 0 or last_failed
                  or (span is not None and span[0]["status"] == "error"))
        known = int(own.get("tracked") or 0) > 0 or (span is not None and span[1])
        agents.append({"run_id": rid, "main": rid == root, "title": r.get("title") or "",
                       "agent_name": r.get("agent_name") or "", "started_at": r.get("started_at"), "duration_s": float(r.get("duration_s") or 0.0),
                       "requests": int(r.get("requests") or 0), "cost_usd": round(float(r.get("cost_usd") or 0.0), 6),
                       "tool_calls": int(own.get("calls") or 0), "tracked_tool_calls": int(own.get("tracked") or 0),
                       "tool_errors": int(own.get("errors") or 0), "cache_misses": int(r.get("cache_misses") or 0),
                       "warned": int(r.get("warned") or 0), "blocked": int(r.get("blocked") or 0),
                       "cc_errors": int(r.get("errors") or 0), "retries": int(r.get("retries") or 0),
                       "agent_span_id": span[0]["span_id"] if span else None,
                       "status": "failed" if failed else ("ok" if known else "unknown")})
    return agents
