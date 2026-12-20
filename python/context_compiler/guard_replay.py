"""Offline replay of recorded sessions through the runaway guard (read-only; spec Testing: real-data dry run). The
guard is the Rust rule engine (guard.RunawayGuard wraps it): the replay runs the same rules the proxy runs.

What can be replayed: spend and turn limits (usage rows), model switches and TTL expiry (usage rows' model and
time), the restart guard (proxy start times), loops and no progress (transcript tool calls/results). What cannot:
system/tools/history changes — request bytes are not stored, so replay fingerprints carry no system, tools or
history, and those misses are compared through the Advisor's findings instead."""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from context_compiler.guard import Fingerprint, GuardRequest, RunawayGuard, input_hash

#: What a replay cannot see (reported with every result).
LIMITS = (
    "system/tools/history changes: request bodies are not stored, so those cache misses are never predicted",
    "blocks: replay shows what would have fired; a block would have changed what happened next",
    "pre-boot spend bases: the replay sees every recorded row from the start, as a never-restarted proxy would "
    "after the loader applied its bases",
    "rows without a span id fall back to the run id as the conversation (side calls may merge with the main one)",
    "loops/no-progress need the transcript; subagent tool events only when their transcripts exist",
    "cache TTL: calls without a client (\"claude_code\") and without recorded 5-minute/1-hour writes are taken as "
    "5-minute until a cache hit after a longer idle gap shows the 1-hour cache",
)


class _Clock:
    t = 0.0

    def __call__(self):
        return self.t


def _ts(value) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def transcript_tool_events(path, run_id: str) -> list:
    """Tool calls and tool results of one Claude Code transcript (JSONL), attributed to `run_id`."""
    out = []
    with open(Path(path), encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            t = _ts(obj.get("timestamp"))
            content = (obj.get("message") or {}).get("content") if isinstance(obj.get("message"), dict) else None
            if t is None or not isinstance(content, list):
                continue
            for b in content:
                if not isinstance(b, dict):
                    continue
                if obj.get("type") == "assistant" and b.get("type") == "tool_use":
                    out.append({"time": t, "kind": "tool_call", "run_id": run_id, "id": str(b.get("id") or ""),
                                "name": str(b.get("name") or ""), "input_hash": input_hash(b.get("input") or {}),
                                "is_error": None})
                elif obj.get("type") == "user" and b.get("type") == "tool_result":
                    out.append({"time": t, "kind": "tool_result", "run_id": run_id,
                                "id": str(b.get("tool_use_id") or ""), "name": "", "input_hash": "",
                                "is_error": bool(b.get("is_error"))})
    return out


def _firings(out, t: float, run_id: str, root_run_id: str) -> list:
    got = out.get("firings") if isinstance(out, dict) else getattr(out, "firings", None)
    return [{**f, "time": t, "run_id": run_id, "root_run_id": root_run_id} for f in got or ()]


#: At most this many ticks per replay (7 days of 30 s ticks).
TICKS_MAX = 7 * 24 * 120


def replay(calls: list, tool_events: list, restarts=(), settings: Optional[dict] = None, rules: Optional[list] = None,
           deadline: Optional[Callable[[], bool]] = None, tick_every: Optional[float] = None) -> dict:
    """Feed recorded calls, tool events and proxy restarts, in time order, through a RunawayGuard with a replay
    clock. Returns what would have fired, counts per kind/action, the restarts the restart guard would have
    refused, predicted cache loss by cause and the replay's limits; `firings`: every rule firing (enforced and
    shadow) with its time, run and root run; `warnings_shown`: per kind, how many requests carried a warning (a rule's
    `repeat` decides how often one repeats; events are one per occurrence).

    rules: rule dicts loaded with `settings` (built-in ids override the built-ins). deadline: checked before each
    event; once it returns True the replay stops (`truncated`). tick_every: the engine's tick also runs at every
    multiple of this many seconds up to each event (tick-triggered rules), at most TICKS_MAX ticks."""
    clock = _Clock()
    g = RunawayGuard(settings=settings, clock=clock)
    if rules is not None:
        g.apply_snapshot(settings=settings or {}, rules=rules)
    order = {"restart": 0, "tool_call": 1, "tool_result": 2, "call": 3}
    timeline = ([(r, "restart", None) for r in restarts] + [(e["time"], e["kind"], e) for e in tool_events]
                + [(c["time"], "call", c) for c in calls])
    timeline.sort(key=lambda x: (x[0], order[x[1]]))
    fired, refused, cache, firings = [], [], {}, []
    shown: Counter = Counter()  # warnings shown per kind: one per request a warn finding was on (what users saw)
    truncated, done, ticks, next_tick = False, 0, 0, None
    for t, kind, item in timeline:
        if deadline is not None and deadline():
            truncated = True
            break
        if tick_every:
            if next_tick is None:
                next_tick = (t // tick_every + 1) * tick_every
            while next_tick <= t and ticks < TICKS_MAX:
                clock.t = next_tick
                firings += _firings(g.tick(next_tick), next_tick, "", "")
                next_tick += tick_every
                ticks += 1
        clock.t = t
        done += 1
        if kind == "restart":
            act = g.active_conversations(t)
            if act:
                refused.append({"time": t, "active_sessions": len({a["root_run_id"] for a in act}),
                                "recache_usd": round(sum(a["recache_usd"] for a in act), 4)})
            g.forget_conversations()
        elif kind == "tool_call":
            root = item.get("root_run_id") or item["run_id"]
            firings += _firings(g.note_tool_call(item["run_id"], item["id"], item["name"], item["input_hash"]), t,
                                item["run_id"], root)
        elif kind == "tool_result":
            root = item.get("root_run_id") or item["run_id"]
            firings += _firings(g.note_result(item["run_id"], item["id"], item["is_error"]), t, item["run_id"], root)
        else:
            fp = Fingerprint(item["model"])  # model only: replays have no system, tools or history
            d = g.check(GuardRequest(run_id=item["run_id"], root_run_id=item["root_run_id"],
                                     turn_seq=int(item.get("turn_seq") or 0), conv=str(item.get("conv") or ""),
                                     model=item["model"], body_bytes=int(item.get("body_bytes") or 0),
                                     request_id=str(item.get("request_id") or ""), fingerprint=fp,
                                     client=str(item.get("client") or ""),
                                     starts_turn=bool(item.get("starts_turn")),
                                     subagent_type=str(item.get("subagent_type") or "")))
            cause = (d.cache.get("detail") or {}).get("cause")
            if cause:
                c = cache.setdefault(cause.split(":")[0], {"n": 0, "usd": 0.0})
                c["n"] += 1
                c["usd"] = round(c["usd"] + (d.cache["detail"].get("usd") or 0.0), 4)
            fired += [{**e, "time": t, "turn_seq": item.get("turn_seq")} for e in d.events]
            shown.update(f.kind for f in d.findings if f.action == "warn")
            firings += _firings(d, t, item["run_id"], item["root_run_id"])
            out = g.record_usage({"run_id": item["run_id"], "root_run_id": item["root_run_id"],
                                  "conv": item.get("conv"), "model": item["model"],
                                  "request_bytes_sent": item.get("body_bytes") or 0, "guard_fp": fp,
                                  "client": str(item.get("client") or ""), "guard_at": d.at}, item["usage"])
            firings += _firings(out, t, item["run_id"], item["root_run_id"])
    counts = Counter(f"{f['kind']}/{f['action']}" for f in fired)
    return {"fired": fired, "counts": dict(counts), "restarts_refused": refused, "cache_predicted": cache,
            "limits": list(LIMITS), "firings": firings, "events_replayed": done, "truncated": truncated,
            "warnings_shown": dict(shown)}


# ── Recorded data from the database (read-only) ──

#: Rows per source a load reads at most (`truncated` past it). Memory at the cap, measured with tracemalloc on
#: unique strings: ~1.1 KB per call and ~0.5 KB per tool event (two per span), so ~55 MB + ~50 MB worst case;
#: load_recorded shares repeated strings (run ids, conversations, models, tool names), which lowers it.
ROWS_MAX = 50_000
#: The newest root runs active since a time (one more than asked: more exist -> truncated).
RECORDED_ROOTS_SQL = """SELECT run_id, COALESCE(title, ''), COALESCE(client, '') FROM cc_runs
WHERE parent_run_id IS NULL AND COALESCE(ended_at, started_at) >= %(since)s
ORDER BY COALESCE(ended_at, started_at) DESC LIMIT %(limit)s"""
RECORDED_CHILDREN_SQL = """SELECT run_id, parent_run_id, COALESCE(client, ''), COALESCE(agent_type, '') FROM cc_runs
WHERE parent_run_id = ANY(%(roots)s::uuid[])"""
#: Usage rows (one per request) with their proxy conversation (the row's span: a primary-key lookup).
RECORDED_USAGE_SQL = """SELECT u.run_id, u.created_at, u.model, u.input_tokens, u.output_tokens, u.cache_read_tokens,
       u.cache_write_tokens, u.cache_write_1h_tokens, u.request_bytes_sent, u.request_id, u.turn_seq,
       (SELECT s.conversation_id FROM cc_spans s WHERE s.span_id = u.span_id)
FROM cc_llm_usage u WHERE u.run_id = ANY(%(ids)s::uuid[]) AND u.created_at >= %(since)s
ORDER BY u.created_at LIMIT %(limit)s"""
#: Tool spans: a call at the start, a result at the end (an error: not completed, or error patterns).
RECORDED_TOOLS_SQL = """SELECT run_id, span_id, COALESCE(name, ''), start_time, end_time, metadata->>'tool_use_id',
       (task_completed IS FALSE OR COALESCE(cardinality(error_patterns), 0) > 0)
FROM cc_spans WHERE run_id = ANY(%(ids)s::uuid[]) AND kind = 'tool' AND start_time >= %(since)s
ORDER BY start_time LIMIT %(limit)s"""
#: What a replay of recorded database rows cannot see, besides LIMITS.
RECORDED_LIMITS = (
    "spend and turns before the window are not counted: each session starts at $0 when the window opens",
    "loops: recorded tool spans carry no tool inputs, so identical repeats are never detected",
    "tick rules see time at recorded events and at 30 s ticks between them",
)


class LoadTimeout(TimeoutError):
    """The load ran past its deadline."""


def _bounded(conn, deadline: Optional[float]) -> None:
    """The next statement may run until `deadline` (time.monotonic) at most."""
    if deadline is None:
        return
    import time
    left_ms = int((deadline - time.monotonic()) * 1000)
    if left_ms < 50:
        raise LoadTimeout("no time left")
    conn.execute(f"SET LOCAL statement_timeout = {left_ms}")


def load_recorded(conn, since: float, max_runs: int, rows_max: int = ROWS_MAX,
                  deadline: Optional[float] = None) -> dict:
    """Recorded calls and tool events, ready for replay(), of the newest `max_runs` sessions (root runs with their
    subagents) active since `since` (unix time): {"calls", "tool_events", "titles" {root: title}, "runs" (sessions
    loaded), "truncated" (more sessions or rows existed), "since"}. Read-only. With `deadline` (time.monotonic) every
    statement is cut off by it (psycopg's QueryCanceled, or LoadTimeout before a statement starts)."""
    from datetime import datetime, timezone
    start = datetime.fromtimestamp(since, timezone.utc)
    shared: dict = {}

    def same(v: str) -> str:  # one string object per distinct value
        return shared.setdefault(v, v)
    _bounded(conn, deadline)
    roots = conn.execute(RECORDED_ROOTS_SQL, {"since": start, "limit": max_runs + 1}).fetchall()
    truncated = len(roots) > max_runs
    roots = roots[:max_runs]
    titles = {same(str(r)): t for r, t, _c in roots}
    info = {same(str(r)): (same(str(r)), same(c), "") for r, _t, c in roots}  # run -> (root, client, subagent type)
    if roots:
        _bounded(conn, deadline)
        for rid, parent, client, atype in conn.execute(RECORDED_CHILDREN_SQL, {"roots": list(titles)}).fetchall():
            info[same(str(rid))] = (same(str(parent)), same(client) or info[str(parent)][1], same(atype))
    ids = list(info)
    calls, events, turns = [], [], set()
    if ids:
        _bounded(conn, deadline)
        usage = conn.execute(RECORDED_USAGE_SQL, {"ids": ids, "since": start, "limit": rows_max}).fetchall()
        _bounded(conn, deadline)
        tools = conn.execute(RECORDED_TOOLS_SQL, {"ids": ids, "since": start, "limit": rows_max}).fetchall()
        truncated = truncated or len(usage) >= rows_max or len(tools) >= rows_max
        for rid, at, model, inp, out, cr, cw, cw1h, sent, req, turn, conv in usage:
            rid = same(str(rid))
            root, client, atype = info[rid]
            cw = int(cw or 0)
            cw1h = min(int(cw1h or 0), cw)
            u = {"input_tokens": int(inp or 0), "output_tokens": int(out or 0),
                 "cache_read_input_tokens": int(cr or 0), "cache_creation_input_tokens": cw}
            if cw1h:
                u["cache_creation"] = {"ephemeral_5m_input_tokens": cw - cw1h, "ephemeral_1h_input_tokens": cw1h}
            calls.append({"time": at.timestamp(), "run_id": rid, "root_run_id": root,
                          "conv": same(str(conv)) if conv else rid, "turn_seq": int(turn or 0),
                          "model": same(model or ""), "body_bytes": int(sent or 0), "request_id": str(req or ""),
                          "client": client, "subagent_type": atype,
                          "starts_turn": turn is not None and (rid, turn) not in turns, "usage": u})
            turns.add((rid, turn))
        del usage
        for rid, span, name, st, en, tuid, err in tools:
            rid = same(str(rid))
            base = {"run_id": rid, "root_run_id": info[rid][0], "id": str(tuid or span)}
            # no recorded input: a hash unique to the call (never a false loop)
            events.append({**base, "time": st.timestamp(), "kind": "tool_call", "name": same(name),
                           "input_hash": str(span), "is_error": None})
            if en is not None:
                events.append({**base, "time": en.timestamp(), "kind": "tool_result", "name": "", "input_hash": "",
                               "is_error": bool(err)})
    return {"calls": calls, "tool_events": events, "titles": titles, "runs": len(titles), "truncated": truncated,
            "since": since}
