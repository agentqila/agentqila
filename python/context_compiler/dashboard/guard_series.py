"""GET /api/guard/series: the time series behind the Safety area's graphs (guard firings, tool decisions, secret and
personal-data findings, loop and runaway stops). Counts only: no message, rule text, matched text, prompt or path leaves
this module. The database does the grouping (one pass per statement, over an index on the row's time); the buckets are
UTC-aligned (hourly for 24h, 6-hourly for 7d, daily for 30d, at most 31 points) and the window before is shifted onto the
same buckets, so every point carries "the same moment one window ago". The first bucket starts at the window's start (not on
a bucket boundary), so it and its comparison value are partial.

The SQL and the shaping live here (pure, testable); server.py only supplies the connection, the caller's run set and the
client filter (`_DashboardDB.query_guard_series`)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

#: range -> (window seconds, bucket seconds, unit name). Every window is a whole number of buckets.
RANGES = {"24h": (24 * 3600, 3600, "hour"), "7d": (7 * 86400, 6 * 3600, "6h"), "30d": (30 * 86400, 86400, "day")}
KINDS = ("firings", "tools", "secrets", "loops")

FIRING_CATS = ("warn", "block", "stop")
LOOP_CATS = ("loop", "no_progress", "spend", "turns", "stopped")
TOOL_CATS = ("approved", "rejected_user", "denied_rule", "denied_hook", "failed", "other")
#: Personal-data kinds the detector names (vault.ALL_PII_TYPES); anything else folds into "other". "secret" is the
#: secrets detector (it records a count per request, not a kind).
PII_KINDS = ("email", "phone_us", "phone_intl", "ssn", "credit_card", "ipv4")
SECRET_CATS = ("secret",) + PII_KINDS + ("other",)
TOOL_REFUSED = ("rejected_user", "denied_rule", "denied_hook")
TOP_RULES = 10
TOP_CLIENTS = 8
TOP_TOOLS = 10

#: The runaway guard's built-in rules (crates/cc-rules builtin ids: builtin.<scope>, builtin.<scope>.block) by the loop
#: category they report under. A budget event (cc_guard_events kind 'budget') is spend. cache_loss_usd is not a runaway.
_LOOP_OF = {"loop": "loop", "no_progress": "no_progress", "session_usd": "spend", "subagent_usd": "spend",
            "day_usd": "spend", "session_turns": "turns"}

NO_PREVIOUS = "the window before"

#: Acted-on enforced actions of a firing (the dashboard's event definition, guard_store._FIRING_EVENTS), with `stop_session`
#: kept apart from `block`; plus the budget events (always from cc_guard_events). `rr` is the root run of the row.
_EVENTS = """SELECT x.ts, x.rr, x.rid, x.act FROM (
  SELECT f.created_at AS ts, COALESCE(f.root_run_id, f.run_id) AS rr, f.rule_id AS rid,
         CASE WHEN a->>'action' = 'stop_session' THEN 'stop'
              WHEN a->>'action' = 'block' OR a->>'outcome' = 'over: block' THEN 'block' ELSE 'warn' END AS act,
         NULLIF(f.request_id, '') AS req
  FROM cc_rule_firings f
  CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(f.actions) = 'array' THEN f.actions
                                               ELSE '[]'::jsonb END) a
  WHERE f.created_at >= %(prev_since)s AND f.mode = 'enforce'
    AND ((a->>'action' IN ('warn', 'block', 'stop_session') AND a->>'outcome' = 'done')
         OR a->>'outcome' IN ('over: warn', 'over: block'))
  UNION ALL
  SELECT g.created_at, COALESCE(g.root_run_id, g.run_id), 'budget', g.action, g.request_id::text
  FROM cc_guard_events g
  WHERE g.kind = 'budget' AND g.action IN ('warn', 'block') AND g.created_at >= %(prev_since)s) x
WHERE TRUE{vis}{pick}"""
_B = ("floor(extract(epoch FROM {ts}) / %(step)s::bigint)::bigint * %(step)s::bigint"
      " + CASE WHEN {ts} < %(since)s THEN %(shift)s::bigint ELSE 0 END")
EVENT_BUCKETS_SQL = ("WITH ev AS (" + _EVENTS + ") SELECT (ts < %(since)s), " + _B.format(ts="ts")
                     + ", act, rid, COUNT(*) FROM ev GROUP BY 1, 2, 3, 4")
EVENT_CLIENTS_SQL = ("WITH ev AS (" + _EVENTS + ") SELECT CASE WHEN ev.rr IS NULL THEN '(no run)' "
                     "ELSE COALESCE(NULLIF(c.client, ''), '(unknown)') END AS cl, COUNT(*), "
                     "COUNT(*) FILTER (WHERE act = 'warn'), COUNT(*) FILTER (WHERE act <> 'warn'), COUNT(DISTINCT ev.rr) "
                     "FROM ev LEFT JOIN cc_runs c ON c.run_id = ev.rr WHERE ts >= %(since)s "
                     "GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT " + str(TOP_CLIENTS))
EVENT_RUNS_SQL = "WITH ev AS (" + _EVENTS + ") SELECT COUNT(DISTINCT rr) FROM ev WHERE ts >= %(since)s"
RULE_NAMES_SQL = "SELECT id, COALESCE(NULLIF(rule->>'name', ''), id) FROM cc_rules WHERE id = ANY(%(ids)s::text[])"

_TOOLS = ("SELECT d.created_at AS ts, d.outcome, d.tool FROM cc_tool_decisions d "
          "WHERE d.created_at >= %(prev_since)s{vis}{pick}")
TOOL_BUCKETS_SQL = ("WITH td AS (" + _TOOLS + ") SELECT (ts < %(since)s), " + _B.format(ts="ts")
                    + ", outcome, COUNT(*) FROM td GROUP BY 1, 2, 3")
TOOL_BY_TOOL_SQL = ("WITH td AS (" + _TOOLS + ") SELECT tool, COUNT(*), "
                    "COUNT(*) FILTER (WHERE outcome = 'approved'), COUNT(*) FILTER (WHERE outcome = 'rejected_user'), "
                    "COUNT(*) FILTER (WHERE outcome = 'denied_rule'), COUNT(*) FILTER (WHERE outcome = 'denied_hook'), "
                    "COUNT(*) FILTER (WHERE outcome = 'failed') FROM td WHERE ts >= %(since)s "
                    "GROUP BY tool ORDER BY COUNT(*) FILTER (WHERE outcome IN ('rejected_user', 'denied_rule', 'denied_hook')) DESC, "
                    "COUNT(*) DESC, tool LIMIT " + str(TOP_TOOLS))

# Findings read cc_telemetry over TWO windows (30d reads 60 days): the heaviest read of this route. The filter below matches the
# partial index idx_telemetry_findings (runs.RUN_INDEX_STATEMENTS, built CONCURRENTLY with the other run indexes, never inline
# in schema.sql), so the scan visits only rows with a finding instead of every request of the 60 days.
_TELEMETRY = "SELECT t.timestamp AS ts, t.secrets_count, t.pii_count, t.pii_types FROM cc_telemetry t " \
             "WHERE t.timestamp >= %(prev_since)s AND (t.secrets_count > 0 OR t.pii_count > 0){vis}{pick}"
SECRET_BUCKETS_SQL = ("WITH tl AS (" + _TELEMETRY + ") SELECT (ts < %(since)s), " + _B.format(ts="ts")
                      + ", 'secret', COUNT(*) FROM tl WHERE secrets_count > 0 GROUP BY 1, 2")
PII_BUCKETS_SQL = ("WITH tl AS (" + _TELEMETRY + ") SELECT (ts < %(since)s), " + _B.format(ts="ts")
                   + ", COALESCE(k.kind, 'unspecified'), COUNT(*) FROM tl "
                   "LEFT JOIN LATERAL (SELECT DISTINCT unnest(tl.pii_types) AS kind) k ON TRUE "
                   "WHERE tl.pii_count > 0 GROUP BY 1, 2, 3")


def window(range_id: str, now: Optional[datetime] = None) -> dict:
    """The SQL parameters of a range: since, prev_since, step (s) and shift (the window length, s)."""
    w, step, unit = RANGES[range_id]
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(seconds=w)
    return {"now": now, "since": since, "prev_since": since - timedelta(seconds=w), "step": step, "shift": w,
            "_unit": unit, "_w": w}


def _skeleton(kind: str, range_id: str, cats: tuple, win: dict) -> dict:
    """An answer with every bucket of the window present at zero and every category named."""
    now_s = int(win["now"].timestamp())
    step = win["step"]
    first = (now_s - win["_w"]) // step * step
    last = now_s // step * step
    buckets = [{"t": datetime.fromtimestamp(b, timezone.utc).isoformat(), "b": b, "n": {c: 0 for c in cats}, "prev": 0}
               for b in range(first, last + 1, step)]
    return {"kind": kind, "range": range_id, "unit": win["_unit"], "step_s": step, "available": True,
            "since": win["since"].isoformat(), "until": win["now"].isoformat(), "categories": list(cats),
            "buckets": buckets, "totals": {c: 0 for c in cats}, "total": 0, "previous_total": 0}


def empty(kind: str, range_id: str) -> dict:
    """The answer of a read that could not run (timeout): no buckets, nothing to draw."""
    return {"kind": kind, "range": range_id, "unit": RANGES.get(range_id, RANGES["7d"])[2], "buckets": [],
            "categories": [], "totals": {}, "total": 0, "previous_total": 0}


def _add(out: dict, rows: list, cat_of: Callable[[Any], Optional[str]]) -> None:
    """Fold grouped rows (prev, bucket, key..., n) into the skeleton: current rows count per bucket and category,
    previous-window rows only in each bucket's `prev` and in `previous_total`."""
    at = {b["b"]: b for b in out["buckets"]}
    for row in rows:
        prev, b, n = bool(row[0]), int(row[1]), int(row[-1])
        cat = cat_of(row)
        if cat is None:
            continue
        if prev:
            out["previous_total"] += n
            if b in at:
                at[b]["prev"] += n
        elif b in at and cat in at[b]["n"]:
            at[b]["n"][cat] += n
            out["totals"][cat] += n
            out["total"] += n


def _finish(out: dict) -> dict:
    for b in out["buckets"]:
        del b["b"]
    return out


def loop_category(rid: str, act: str) -> Optional[str]:
    """The loop-and-runaway category of a stop (a block or a stop action) of rule `rid`; None = not a runaway stop."""
    if act == "stop" or rid == "builtin.stopped":
        return "stopped"
    if rid == "budget":
        return "spend"
    parts = str(rid).split(".")
    if len(parts) >= 2 and parts[0] == "builtin":
        return _LOOP_OF.get(parts[1])
    return None


def firings(rows: list, clients: list, runs: int, names: dict, range_id: str, win: dict) -> dict:
    """Guard firings by action: `rows` (prev, bucket, act, rule id, n), `clients` (client, n, warn, stopped, runs)."""
    out = _skeleton("firings", range_id, FIRING_CATS, win)
    _add(out, rows, lambda r: r[2] if r[2] in FIRING_CATS else None)
    per: dict = {}
    for prev, _b, act, rid, n in rows:
        d = per.setdefault(rid, {"count": 0, "warn": 0, "block": 0, "previous": 0})
        if prev:
            d["previous"] += int(n)
        else:
            d["count"] += int(n)
            d["warn" if act == "warn" else "block"] += int(n)
    total = out["total"]
    top = sorted(((rid, d) for rid, d in per.items() if d["count"] > 0), key=lambda x: (-x[1]["count"], x[0]))[:TOP_RULES]
    out["top_rules"] = [{"rule_id": rid, "name": names.get(rid) or ("Budget" if rid == "budget" else rid),
                         "count": d["count"], "warn": d["warn"], "block": d["block"], "previous": d["previous"],
                         "share_pct": round(100.0 * d["count"] / total, 1) if total else None} for rid, d in top]
    out["by_client"] = [{"client": c, "count": int(n), "warn": int(w), "block": int(s), "runs": int(r),
                         "share_pct": round(100.0 * int(n) / total, 1) if total else None}
                        for c, n, w, s, r in clients]
    out["blocks"] = out["totals"]["block"] + out["totals"]["stop"]
    out["runs"] = int(runs)
    # the loop and runaway stops come from the same bucket rows (no second scan of the events); the dashboard draws its
    # loops chart from this, and GET /api/guard/series?kind=loops answers the same numbers
    out["loops"] = loops(rows, range_id, win)
    return _finish(out)


def loops(rows: list, range_id: str, win: dict) -> dict:
    """Loop and runaway stops by category: only block and stop actions of the runaway guard's rules (a warning is not a
    stop); `warned` counts the warnings left out. The window before counts the same stops."""
    out = _skeleton("loops", range_id, LOOP_CATS, win)
    stops = [r for r in rows if r[2] in ("block", "stop")]
    _add(out, stops, lambda r: loop_category(r[3], r[2]))
    out["warned"] = sum(int(r[-1]) for r in rows if not r[0] and r[2] == "warn" and loop_category(r[3], "block"))
    return _finish(out)


def tools(rows: list, by_tool: list, range_id: str, win: dict) -> dict:
    """Tool decisions by outcome; an outcome the dashboard does not know counts as `other`."""
    out = _skeleton("tools", range_id, TOOL_CATS, win)
    _add(out, rows, lambda r: r[2] if r[2] in TOOL_CATS else "other")
    out["refused"] = sum(out["totals"][c] for c in TOOL_REFUSED)
    out["by_tool"] = [{"tool": str(t)[:128], "count": int(n), "refused": int(ru) + int(dr) + int(dh), "failed": int(fl),
                       "by": {"approved": int(ap), "rejected_user": int(ru), "denied_rule": int(dr), "denied_hook": int(dh),
                              "failed": int(fl)}}
                      for t, n, ap, ru, dr, dh, fl in by_tool]
    return _finish(out)


def secrets(secret_rows: list, pii_rows: list, range_id: str, win: dict) -> dict:
    """Findings by kind: the secrets detector (a count of requests with one or more secrets, no kind is recorded)
    and each personal-data kind (requests where it was found). Counts of requests, never the matched text."""
    out = _skeleton("secrets", range_id, SECRET_CATS, win)
    _add(out, secret_rows, lambda r: "secret")
    _add(out, pii_rows, lambda r: r[2] if r[2] in PII_KINDS else "other")
    return _finish(out)
