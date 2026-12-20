"""Run timeline: what happened in a run and its subagent runs, in order, grouped by turn.

Pure: the dashboard reads the rows (dashboard/server.py: _DashboardDB.query_run_timeline) and this module
builds the payload of GET /api/runs/{run_id}/timeline.

Events:
- tool / agent: cc_spans rows of kind 'tool' / 'agent' (start, end, duration, status, token aggregates).
  status: open | error | ok | unknown (finished, but no error status was recorded: older spans).
  An agent span links its subagent run by tool_use_id (span metadata <-> cc_runs.tool_use_id); older
  spans without one link by time (the first unlinked child run of the same parent that starts inside
  the span, within 2 s before its start).
- request: one per proxied Messages request (cc_llm_usage / cc_trace_steps, see query_run_requests).
- subagent: a child run that no agent span links to (start, end, cost, title).

Turns: a row's own turn_seq places it. Rows without one (older data) are placed by time: the latest
turn that started at or before them (a turn starts at its first event that carries the turn). With no
such turn they go to turn 0 ("before the first turn / unknown"), as do rows recorded with turn 0.
Legacy 'run' spans are not events: they give each turn its classic-view span (run_span_id).
"""
from __future__ import annotations

import bisect
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from context_compiler.runs import title_of
from context_compiler.secret_redact import redact_secrets

#: Most events one timeline returns (all turns together); beyond it `truncated` is set.
TIMELINE_EVENTS = 5000
TURN_TITLE_LEN = 200
_LINK_SLACK = timedelta(seconds=2)
_KIND_ORDER = {"request": 0, "subagent": 1, "agent": 2, "tool": 3}


def _ts(v: Any) -> Optional[datetime]:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, str) and v:
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _ms(a: Optional[datetime], b: Optional[datetime]) -> Optional[float]:
    return round((b - a).total_seconds() * 1000, 1) if a and b else None


def _turn(v: Any) -> Optional[int]:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def turn_title(text: Any) -> str:
    """A turn's prompt preview: reminders stripped, whitespace collapsed, secrets redacted, <= 200 chars."""
    if not isinstance(text, str):
        return ""
    return title_of({"role": "user", "content": text})[:TURN_TITLE_LEN]


def _span_event(row: tuple) -> dict:
    sid, run_id, turn, kind, name, start, end, calls, tin, tout, done, errors, tool_use_id = row[:13]
    start, end = _ts(start), _ts(end)
    errs = [str(e) for e in (errors or []) if e]
    # Error status is known when the span recorded its tool_result flag: task_completed set, or the
    # error_tracked marker (row[14]). Without it a finished call is 'unknown', never a success.
    tracked = done is not None or bool(errs) or (len(row) > 14 and str(row[14]).lower() == "true")
    status = "open" if end is None else ("error" if errs or done is False else ("ok" if tracked else "unknown"))
    return {"kind": "agent" if kind == "agent" else "tool", "span_id": str(sid), "run_id": str(run_id) if run_id else None,
            "name": str(name or kind or "tool")[:255], "_t": start, "_turn": _turn(turn),
            "time": _iso(start), "end_time": _iso(end), "duration_ms": _ms(start, end) if end else None,
            "status": status, "tracked": bool(tracked) and end is not None, "error": redact_secrets("; ".join(errs))[:300] if errs else "",
            "calls": int(calls or 0), "input_tokens": int(tin or 0), "output_tokens": int(tout or 0),
            "_tool_use_id": str(tool_use_id or "")}


def _request_event(r: dict) -> dict:
    t = _ts(r.get("created_at"))
    keep = ("request_id", "run_id", "model", "traced", "has_usage", "input_tokens", "cache_read_tokens",
            "cache_write_tokens", "cache_write_1h_tokens", "output_tokens", "cost_usd", "miss", "warned",
            "blocked", "error", "compression_tokens_saved", "compression_tokens_added", "compression_usd_saved",
            "latency_ms", "latency_source")
    e = {k: r.get(k) for k in keep}
    e.update(kind="request", name=str(r.get("model") or "request"), _t=t, _turn=_turn(r.get("turn_seq")),
             time=_iso(t), end_time=None, duration_ms=None)
    return e


def _link_agents(agents: list, children: list) -> dict:
    """span_id -> child run dict. By tool_use_id first, then by time for spans that carry none."""
    by_tid = {c.get("tool_use_id"): c for c in children if c.get("tool_use_id")}
    linked, used = {}, set()
    for a in agents:
        c = by_tid.get(a["_tool_use_id"]) if a["_tool_use_id"] else None
        if c is not None and c["run_id"] not in used:
            linked[a["span_id"]] = c
            used.add(c["run_id"])
    for a in sorted((a for a in agents if a["span_id"] not in linked and not a["_tool_use_id"]),
                    key=lambda a: a["_t"] or datetime.min.replace(tzinfo=timezone.utc)):
        start, end = a["_t"], _ts(a["end_time"])
        if start is None:
            continue
        cands = [c for c in children if c["run_id"] not in used and c.get("parent_run_id") == a["run_id"]
                 and (cs := _ts(c.get("started_at"))) is not None and start - _LINK_SLACK <= cs
                 and (end is None or cs <= end)]
        if cands:
            c = min(cands, key=lambda c: abs(_ts(c["started_at"]) - start))
            linked[a["span_id"]] = c
            used.add(c["run_id"])
    return linked


def build_timeline(run: dict, children: list, requests: list, spans: list, prompts: dict,
                   cap: int = TIMELINE_EVENTS, truncated: bool = False, first_turns: dict | None = None,
                   order: str = "desc", turn_totals: dict | None = None) -> dict:
    """Timeline payload. run/children: run dicts (server._run_dict); requests: query_run_requests rows;
    spans: (span_id, run_id, turn_seq, kind, name, start, end, call_count, input tokens, output tokens,
    task_completed, error_patterns, tool_use_id[, prompt preview]) rows; prompts: {turn_seq: user prompt
    text} (prompt scoring). A turn's title is its scored prompt, else its legacy run span's prompt preview,
    else (turn 1) the run title.
    `truncated`: a source query hit its limit. `first_turns`: {child run id: turn of its first request}, uncapped
    (preferred over the first request seen in `requests`, which may be a capped window). `turn_totals`:
    {turn_seq: {"requests", "cost_usd", "cache_misses", "approximate", "started_at", "ended_at"}} over every usage
    row of the family (server, context_compiler.spend): a turn's requests and cost are these, never the sum of the
    capped events, and a turn with no event kept is still listed, so the turns add up to the run's total."""
    root = run["run_id"]
    labels = {root: "main", **{c["run_id"]: (c.get("title") or c.get("tool_use_id") or c["run_id"][:8])
                               for c in children}}
    events = [_request_event(r) for r in requests or () if isinstance(r, dict)]
    run_spans: dict = {}
    classic = None  # (start, span id) of the run's first legacy run span
    agents = []
    for row in spans or ():
        if row[3] == "run":
            t, start = _turn(row[2]), _ts(row[5])
            if start is not None and str(row[1]) == root:
                if classic is None or start < classic[0]:
                    classic = (start, str(row[0]))
                if t and (t not in run_spans or start < run_spans[t][0]):
                    # the turn's earliest legacy run span, with its prompt preview
                    run_spans[t] = (start, str(row[0]), row[13] if len(row) > 13 else None,
                                    row[15] if len(row) > 15 else None)
            continue
        if row[3] not in ("tool", "agent"):
            continue
        e = _span_event(row)
        events.append(e)
        if e["kind"] == "agent":
            agents.append(e)
    linked = _link_agents(agents, children)
    linked_ids = set()
    for a in agents:
        c = linked.get(a["span_id"])
        a["child_run_id"] = c["run_id"] if c else None
        a["child_title"] = (c.get("title") or "") if c else ""
        a["child_cost_usd"] = round(float(c.get("cost_usd") or 0.0), 6) if c else None
        if c:
            linked_ids.add(c["run_id"])
    first_turn = {}
    for r in requests or ():
        if isinstance(r, dict) and r.get("run_id") and r.get("run_id") != root:
            first_turn.setdefault(r["run_id"], _turn(r.get("turn_seq")))
    for rid, t in (first_turns or {}).items():
        first_turn[rid] = _turn(t)
    for c in children:
        if c["run_id"] in linked_ids:
            continue
        s, e = _ts(c.get("started_at")), _ts(c.get("ended_at"))
        events.append({"kind": "subagent", "child_run_id": c["run_id"], "run_id": root, "name": labels[c["run_id"]],
                       "title": c.get("title") or "", "_t": s, "_turn": first_turn.get(c["run_id"]),
                       "time": _iso(s), "end_time": _iso(e), "duration_ms": _ms(s, e),
                       "cost_usd": round(float(c.get("cost_usd") or 0.0), 6), "requests": int(c.get("requests") or 0)})

    # Turn boundaries: the first event that carries each turn.
    starts: dict = {}
    for e in events:
        t = e["_turn"]
        if t and e["_t"] is not None and (t not in starts or e["_t"] < starts[t]):
            starts[t] = e["_t"]
    bounds = sorted((ts, t) for t, ts in starts.items())
    times = [b[0] for b in bounds]
    for e in events:
        if e["_turn"] is not None:
            e["placed"] = "turn"
            continue
        e["placed"] = "time"
        i = bisect.bisect_right(times, e["_t"]) - 1 if e["_t"] is not None else -1
        e["_turn"] = bounds[i][1] if i >= 0 else 0

    far = datetime.max.replace(tzinfo=timezone.utc)
    events.sort(key=lambda e: (e["_t"] or far, _KIND_ORDER.get(e["kind"], 9)))
    total = len(events)
    n_keep = max(0, int(cap))
    kept = events[len(events) - n_keep:] if n_keep < len(events) else events  # truncating keeps the NEWEST events
    turns: dict = {}
    for e in kept:
        t = e.pop("_turn") or 0
        ts = e.pop("_t")
        e.pop("_tool_use_id", None)
        if e.get("run_id"):
            e["agent"] = labels.get(e["run_id"], e["run_id"][:8])
        g = turns.setdefault(t, {"turn_seq": t, "events": [], "requests": 0, "cost_usd": 0.0, "_s": None, "_e": None})
        g["events"].append(e)
        if e["kind"] == "request":
            g["requests"] += 1
            g["cost_usd"] += float(e.get("cost_usd") or 0.0)
        end = _ts(e.get("end_time")) or ts
        if ts is not None and (g["_s"] is None or ts < g["_s"]):
            g["_s"] = ts
        if end is not None and (g["_e"] is None or end > g["_e"]):
            g["_e"] = end
    for t, tot in (turn_totals or {}).items():
        g = turns.setdefault(int(t), {"turn_seq": int(t), "events": [], "requests": 0, "cost_usd": 0.0,
                                      "_s": _ts(tot.get("started_at")), "_e": _ts(tot.get("ended_at"))})
        g["requests"] = int(tot.get("requests") or 0)
        g["cost_usd"] = float(tot.get("cost_usd") or 0.0)
        g["cache_misses"] = int(tot.get("cache_misses") or 0)
        g["cost_approximate"] = bool(tot.get("approximate"))
    out = []
    newest = order != "asc"  # "desc" (the default): latest turn first, events newest first; "asc": the reverse
    for t in sorted(turns, reverse=newest):
        g = turns[t]
        rs = run_spans.get(t, (None, None, None, None))
        title = turn_title(prompts.get(t)) if prompts else ""
        if not title:
            title = turn_title(rs[2])
        if not title and t == 1:
            title = turn_title(run.get("title") or "")
        out.append({"turn_seq": t, "title": title, "run_span_id": rs[1], "prompt_kind": rs[3] or "",
                    "started_at": _iso(g.pop("_s")), "ended_at": _iso(g.pop("_e")),
                    "requests": g["requests"], "cost_usd": round(g["cost_usd"], 6),
                    **({"cache_misses": g["cache_misses"], "cost_approximate": g["cost_approximate"]}
                       if "cache_misses" in g else {}),
                    "events": g["events"][::-1] if newest else g["events"]})
    return {"run_id": root, "turns": out, "events_total": total, "classic_span_id": classic[1] if classic else None,
            "truncated": bool(truncated) or total > len(kept)}
