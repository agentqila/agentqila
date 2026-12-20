"""Six signals on every node of a run's timeline tree: the thin Python side.

Rust decides everything (`cc_analytics::run_signals`, via `_core.run_signals`): the roll-up, the classification, the
thresholds, the unattributed remainders. This module owns only the SQL strings (grouped, one per source, capped) and
the shaping of raw rows into the JSON the Rust function reads. The dashboard server runs the queries
(`_DashboardDB.query_run_signals`) and hands the rows to `build_input`; `compute` calls the core.

Where each signal's facts come from (the same sources as the pages the chips link to):
  cost         cc_llm_usage priced by `spend.spend` per (run, turn) (the run page's turn rows); tokens saved:
               cc_runs.compression_tokens_saved per run (the Runs list figure) and, per turn, the usage_record trace
               step's detail.compression_tokens_saved
  safety       cc_runs.warned + blocked per run (the Runs list Warnings number); per turn, distinct (request, action)
               pairs of cc_trace_steps outside the guard and observe-only components (WARNING_MATCHED_SQL's rule)
  enforcement  the guard view (guard_store.ALIAS_*): warn/block firings per run and request, turn from the request's
               trace steps (REQUEST_TURNS_SQL); the headline is ALIAS_COUNTS_SQL
  quality      cc_telemetry.quality_score of packets a rewrite shrank (compression_ratio < 1), per (run, turn)
  coverage     per request of cc_trace_steps: a compression step applied / a guard component ran / a cc_telemetry packet
  incident     cc_incident_links + cc_incidents (severity, first_seen, last_seen), linked by run, placed on turns by window
"""
from __future__ import annotations

import json
from typing import Any, Callable, Iterable, Optional

#: Rows each grouped read returns at most; a read that hits it marks the answer `truncated`.
SIGNAL_ROWS = 20000
#: Requests whose turn is looked up for the guard firings.
SIGNAL_REQUESTS = 20000
#: Incident links read at most.
SIGNAL_INCIDENTS = 2000


def _compression_components() -> tuple:
    from context_compiler.trace import COMPONENTS
    return tuple(c[0] for c in COMPONENTS if c[2] == "compression")


#: Tokens compression saved, per (run, turn): the figure rides on the request's usage_record step (trace.request_compression).
SAVED_SQL = """SELECT run_id::text, turn_seq, COALESCE(SUM((detail->>'compression_tokens_saved')::bigint), 0)
FROM cc_trace_steps WHERE run_id = ANY(%(ids)s::uuid[]) AND component = 'usage_record' AND detail ? 'compression_tokens_saved'
GROUP BY 1, 2 LIMIT %(cap)s"""
#: Distinct (request, action) pairs of the safety components, per (run, turn of the request): exactly what
#: WARNING_MATCHED_SQL counts, split by run and turn (the request's turn is the MAX over its steps, like REQUEST_TURNS_SQL).
SAFETY_CELLS_SQL = """WITH w AS (SELECT DISTINCT request_id, action, run_id FROM cc_trace_steps
  WHERE run_id = ANY(%(ids)s::uuid[]) AND action IN ('warned', 'blocked') AND NOT (component = ANY(%(skip)s::text[]))),
rt AS (SELECT request_id, MAX(turn_seq) AS turn FROM cc_trace_steps
  WHERE request_id IN (SELECT request_id FROM w) GROUP BY request_id)
SELECT w.run_id::text, rt.turn, w.action, COUNT(*) FROM w LEFT JOIN rt USING (request_id) GROUP BY 1, 2, 3 LIMIT %(cap)s"""
#: Retention score of the packets a rewrite shrank (the lossy ones), per (run, turn).
#: Retention scoring went live on 2026-11-29: before the first packet it scored below 1 (2026-11-29 06:58:22 UTC) every packet
#: was stored with the placeholder 1.0, which is not a measurement. Older rows are "no data", never a clean 1.00.
RETENTION_FROM = "2026-11-29T06:58:00+00:00"
QUALITY_SQL = """SELECT run_id::text, turn_seq, COALESCE(SUM(quality_score), 0), COUNT(*) FROM cc_telemetry
WHERE run_id = ANY(%(ids)s::uuid[]) AND quality_score IS NOT NULL AND compression_ratio < 1 AND timestamp >= %(q_from)s::timestamptz
GROUP BY 1, 2 LIMIT %(cap)s"""
#: Per (run, turn): requests and how many each layer touched.
COVERAGE_SQL = """WITH t AS (SELECT DISTINCT request_id FROM cc_telemetry WHERE run_id = ANY(%(ids)s::uuid[]) AND request_id IS NOT NULL),
r AS (SELECT request_id, MIN(run_id::text) AS run_id, MAX(turn_seq) AS turn,
             BOOL_OR(component = ANY(%(comp)s::text[]) AND action = 'applied') AS comp,
             BOOL_OR(component = ANY(%(guard)s::text[])) AS guard
      FROM cc_trace_steps WHERE run_id = ANY(%(ids)s::uuid[]) GROUP BY request_id),
f AS (SELECT r.*, (r.request_id IN (SELECT request_id FROM t)) AS tel FROM r)
SELECT run_id, turn, COUNT(*), COUNT(*) FILTER (WHERE comp), COUNT(*) FILTER (WHERE guard), COUNT(*) FILTER (WHERE tel),
       COUNT(*) FILTER (WHERE comp AND guard AND tel) FROM f GROUP BY 1, 2 LIMIT %(cap)s"""
INCIDENTS_SQL = """SELECT i.id, l.run_id::text, i.severity, EXTRACT(epoch FROM i.first_seen), EXTRACT(epoch FROM i.last_seen)
FROM cc_incident_links l JOIN cc_incidents i ON i.id = l.incident_id WHERE l.run_id = ANY(%(ids)s::uuid[]) LIMIT %(cap)s"""
#: The incidents linked to the run or its subagents, for the run page's Incidents tab (the same links the incident signal counts).
RUN_INCIDENTS_SQL = """SELECT i.id, i.title, i.severity, i.status, EXTRACT(epoch FROM i.first_seen), EXTRACT(epoch FROM i.last_seen),
       array_agg(DISTINCT l.run_id::text)
FROM cc_incident_links l JOIN cc_incidents i ON i.id = l.incident_id WHERE l.run_id = ANY(%(ids)s::uuid[])
GROUP BY i.id, i.title, i.severity, i.status, i.first_seen, i.last_seen ORDER BY i.last_seen DESC, i.id DESC LIMIT %(cap)s"""


def _int(v: Any) -> Optional[int]:
    return int(v) if v is not None else None


def _epoch(v: Any) -> Optional[float]:
    if v is None:
        return None
    return v.timestamp() if hasattr(v, "timestamp") else float(v)


def _cells(rows: Iterable, make: Callable[[Any], dict]) -> list:
    return [{"run": str(r[0]) if r[0] else None, "turn": _int(r[1]), **make(r)} for r in rows]


def build_input(root: str, family: list, turn_meta: list, *, cost: Optional[dict], saved: Optional[list], safety: Optional[list],
                guard: Optional[tuple], quality: Optional[list], coverage: Optional[list],
                incidents: Optional[list]) -> dict:
    """The JSON `_core.run_signals` reads, from raw rows (a source that could not be read is None: no data, not zero).

    family: dicts with run_id, warned, blocked, compression_tokens_saved (the cc_runs rows, root first);
    turn_meta: (turn, first, last, agents) rows; cost: {"run|turn": spend dict} from spend.spend;
    saved: (run, turn, tokens); safety: (run, turn, action, n); guard: (headline warn, headline block, rows of
    (run, request, action, n), {request: turn}); quality: (run, turn, sum, n); coverage: (run, turn, requests,
    compression, guard, telemetry, all three); incidents: (id, run, severity, first, last)."""
    ids = [str(f["run_id"]) for f in family]
    inp: dict = {"run_id": root, "runs": [{"run_id": i} for i in ids],
                 "turns": [{"turn": int(t or 0), "start": _epoch(a), "end": _epoch(b)} for t, a, b, _n in turn_meta]}
    # cost: lifetime spend of the run page, per (run, turn); savings per run from the Runs list columns
    if cost is None:
        inp["cost"] = {"missing": True}
    else:
        cells, per_run, tot = [], {}, {"usd": 0.0, "rows": 0.0, "saved": 0.0}
        for key, s in cost.items():
            run, _, turn = str(key).partition("|")
            c = {"usd": float(s.get("cost_usd") or 0.0), "rows": float(s.get("requests") or 0)}
            cells.append({"run": run, "turn": int(turn or 0), **c})
            p = per_run.setdefault(run, {"usd": 0.0, "rows": 0.0, "saved": 0.0})
            p["usd"] += c["usd"]
            p["rows"] += c["rows"]
            tot["usd"] += c["usd"]
            tot["rows"] += c["rows"]
        for f in family:
            s = float(f.get("compression_tokens_saved") or 0)
            per_run.setdefault(str(f["run_id"]), {"usd": 0.0, "rows": 0.0, "saved": 0.0})["saved"] = s
            tot["saved"] += s
        for r in saved or ():
            cells.append({"run": str(r[0]), "turn": _int(r[1]), "saved": float(r[2] or 0)})
        inp["cost"] = {"cells": cells, "run_totals": per_run, "total": tot, "saved_by_turn": saved is not None}
    # safety: the Runs list counters are the figures; the trace splits them by turn
    if safety is None:
        inp["safety"] = {"missing": True}
    else:
        rt = {str(f["run_id"]): {"warned": float(f.get("warned") or 0), "blocked": float(f.get("blocked") or 0)} for f in family}
        inp["safety"] = {"run_totals": rt,
                         "total": {"warned": sum(v["warned"] for v in rt.values()), "blocked": sum(v["blocked"] for v in rt.values())},
                         "cells": _cells(safety, lambda r: {"warned" if r[2] == "warned" else "blocked": float(r[3] or 0)})}
    # enforcement: the guard view's counts are the headline; firings are placed by request
    if guard is None:
        inp["enforcement"] = {"missing": True}
    else:
        gw, gb, rows, turns = guard
        cells = []
        for run, req, action, n in rows:
            cells.append({"run": str(run) if run else root, "turn": _int(turns.get(str(req))) if req else None,
                          "blocked" if action == "block" else "warned": float(n or 0)})
        inp["enforcement"] = {"total": {"warned": float(gw or 0), "blocked": float(gb or 0)}, "cells": cells}
    inp["quality"] = {"missing": True} if quality is None else {"cells": _cells(quality, lambda r: {"q_sum": float(r[2] or 0), "q_n": float(r[3] or 0)})}
    if coverage is None:
        inp["coverage"] = {"missing": True}
    else:
        inp["coverage"] = {"cells": _cells(coverage, lambda r: {"requests": float(r[2] or 0), "c_compression": float(r[3] or 0),
                                                              "c_guard": float(r[4] or 0), "c_telemetry": float(r[5] or 0),
                                                              "c_all3": float(r[6] or 0)})}
    inp["incidents"] = None if incidents is None else [
        {"id": int(i), "run": str(r), "severity": str(s or ""), "first": _epoch(a), "last": _epoch(b)} for i, r, s, a, b in incidents]
    return inp


def compute(inp: dict, core: Any = None) -> dict:
    """Rust's roll-up and classification of `inp` (see `cc_analytics::run_signals`)."""
    if core is None:
        from context_compiler import _core as core
    return json.loads(core.run_signals(json.dumps(inp)))
