"""Compare two runs: read each run's facts under the caller's access checks, hand them to Rust, return its answer.

Rust decides (`cc_analytics::run_compare`, via `_core.run_compare`): every delta, which side is better, how spans and
stages line up, and the text diff. This module only reads, per run, with per-run predicates (`run_id = ANY(family ids)`;
no ancestry subquery per span) and formats nothing.

Access: both runs go through the same read the run detail uses (`Db.query_run`), after the route's scope guard decided
each id (scope.RUN_PAIR) and the handler checked the caller's run set again (`_in_callers_workspace`). A run that is
missing, foreign or hidden gives the same answer for either side: `None`, which the route turns into one 404 "run not
found" that does not say which id failed.

Text (the prompt of each turn) is read only when the viewer may see stored text (eval_trace_view's visibility, decided in
Rust); otherwise the answer carries the sentence that says why and no text.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from context_compiler import _core
from context_compiler import eval_trace_view as tv

log = logging.getLogger("context_compiler.run_compare")

#: Stages of one run: cc_trace_steps grouped by component, over the run and its subagent runs (an indexed run_id read).
STAGES_SQL = """SELECT component, COUNT(DISTINCT request_id),
       COUNT(DISTINCT request_id) FILTER (WHERE action <> 'skipped'),
       COUNT(DISTINCT request_id) FILTER (WHERE action IN ('applied', 'warned', 'blocked')),
       COUNT(DISTINCT request_id) FILTER (WHERE action = 'error'),
       COALESCE(SUM(tokens_before) FILTER (WHERE action = 'applied'), 0),
       COALESCE(SUM(tokens_after) FILTER (WHERE action = 'applied'), 0)
FROM cc_trace_steps WHERE run_id = ANY(%(ids)s::uuid[]) GROUP BY component ORDER BY MIN(seq), component"""
APPLICATION_SQL = """SELECT a.name FROM cc_run_applications r JOIN cc_applications a ON a.application_id = r.application_id
WHERE r.run_id = %(id)s::uuid"""


def _duration(run: dict) -> Optional[float]:
    if not run.get("started_at") or not run.get("ended_at"):
        return None  # a run with no end is not given a made-up length
    try:
        a = datetime.fromisoformat(str(run["started_at"]))
        b = datetime.fromisoformat(str(run["ended_at"]))
        return max(0.0, (b - a).total_seconds())
    except ValueError:
        return None


def _sum(rows: list, key: str) -> int:
    return sum(int(r.get(key) or 0) for r in rows)


def _stage_rows(db: Any, ids: list) -> list:
    with db._pool.connection() as conn:
        db._timebox(conn)
        rows = conn.execute(STAGES_SQL, {"ids": ids}).fetchall()
        conn.rollback()
    return [{"component": r[0], "requests": int(r[1] or 0), "ran": int(r[2] or 0), "acted": int(r[3] or 0),
             "errors": int(r[4] or 0), "tokens_before": float(r[5] or 0), "tokens_after": float(r[6] or 0)} for r in rows]


def _application(db: Any, run_id: str) -> Optional[str]:
    try:
        with db._pool.connection() as conn:
            row = conn.execute(APPLICATION_SQL, {"id": run_id}).fetchone()
            conn.rollback()
        return row[0] if row else None
    except Exception as e:  # noqa: BLE001 - an install without applications: the row reads as not recorded
        if type(e).__name__ != "UndefinedTable":
            log.warning("run application not read: %s", type(e).__name__)
        return None


def run_facts(db: Any, run_id: str, workspace: str, viewer: dict, runs_filter: Optional[dict]) -> Optional[dict]:
    """One run's facts for `_core.run_compare`, or None when the run is not there for this caller (the same for a
    missing, a foreign and a hidden run)."""
    from context_compiler import catalog_store as store
    with db._pool.connection() as conn:
        db._timebox(conn)
        visible = db._in_callers_workspace(conn, run_id, runs_filter)
        conn.rollback()
    if not visible:
        return None
    detail = db.query_run(run_id)
    if not detail:
        return None
    run, children = detail["run"], detail.get("children") or []
    family = [run] + children
    ids = [str(r["run_id"]) for r in family]
    guard = db.guard_counts(ids)
    timeline = db.query_run_timeline(run_id, "asc") or {}
    view = tv.build(timeline, [], viewer)
    quality = None
    try:
        ev = (db.query_run_quality(run_id, can_view_content=False) or {}).get("evaluations") or {}
        quality = ev.get("avg_overall") if int(ev.get("count") or 0) else None
    except Exception as e:  # noqa: BLE001 - quality is one row of the comparison, never the whole answer
        log.warning("run quality not read: %s", type(e).__name__)
    with db._pool.connection() as conn:
        ws = store.workspace_of_run(conn, run_id) or workspace
        conn.rollback()
    structure, source = _structure_and_source(db, run, ids, ws, run_id)
    return {
        "_structure": structure, "_source": source,
        "run_id": run_id,
        "headline": {"status": run.get("status"), "title": run.get("title") if view["visibility"]["text"] else None,
                     "models": [m["model"] for m in run.get("total_models_used") or [] if m.get("model")] or ([run["model"]] if run.get("model") else []),
                     "agent": run.get("agent_name") or None, "application": _application(db, run_id), "workspace": ws,
                     "client": run.get("client"), "origin": run.get("origin"), "path": run.get("path"),
                     "started_at": run.get("started_at")},
        "metrics": {"duration_s": _duration(run), "cost_usd": run.get("total_cost_usd"),
                    "cost_approximate": bool(run.get("total_cost_approximate")),
                    "input_tokens": _sum(family, "input_tokens"), "output_tokens": _sum(family, "output_tokens"),
                    "cache_read_tokens": _sum(family, "cache_read_tokens"),
                    "tokens_saved": run.get("total_compression_tokens_saved"),
                    "cache_misses": run.get("total_cache_misses"), "requests": run.get("total_llm_requests"),
                    "guard_warned": sum(w for w, _b in guard.values()), "guard_blocked": sum(b for _w, b in guard.values()),
                    "quality_score": quality},
        "stages": _stage_rows(db, ids),
        "spans": [{k: s.get(k) for k in ("kind", "category", "name", "duration_ms", "status", "input_tokens", "output_tokens", "cost_usd")}
                  for s in view["spans"]],
        "turns": [{"turn_seq": t["turn_seq"] or 0, "text": t["title"]} for t in view["turns"]] if view["visibility"]["text"] else [],
        "_visibility": view["visibility"],
    }


def _structure_and_source(db: Any, run: dict, ids: list, ws: str, run_id: str) -> tuple:
    """(execution structure figures, run source) of one run: facts only, a failed read says `available: False`."""
    from context_compiler import exec_tree, run_source
    try:
        with db._pool.connection() as conn:
            summ = exec_tree.summary(conn, ws, run_id)
            carries = run_source.read_carries(conn, ids, ws, exec_tree.run_key(ws, run_id))
            conn.rollback()
        return summ, run_source.build(run.get("path"), carries)
    except Exception as e:  # noqa: BLE001 - two rows of the comparison, never the whole answer
        log.warning("run structure not read: %s", type(e).__name__)
        return {"available": False}, {"path": run.get("path"), "carries": {}, "not_carried": [], "unavailable": True}


STRUCTURE_ROWS = (("nodes", "Execution nodes"), ("failed", "Failed steps"), ("recovered_failures", "Recovered failures"),
                  ("approvals_pending", "Approvals pending"), ("coverage_ratio", "Coverage"))


def structure_block(sa: dict, sb: dict, pa: Optional[str], pb: Optional[str]) -> dict:
    """Side-by-side structure figures. A side with no execution events says it has no tree (never a zero that reads as a
    measurement); a note names the source when only one side carries one."""
    def has(s: dict) -> bool:
        return bool(s.get("available")) and int(s.get("nodes") or 0) > 0
    ha, hb = has(sa), has(sb)
    rows = [{"key": k, "label": lbl, "a": sa.get(k) if ha else None, "b": sb.get(k) if hb else None} for k, lbl in STRUCTURE_ROWS]
    note = ""
    if ha != hb:
        miss, path = ("A", pa) if not ha else ("B", pb)
        note = f"Run {miss} has no execution tree" + (f": not carried by {path} runs." if path else ".")
    return {"a_has_tree": ha, "b_has_tree": hb, "rows": rows, "note": note}


def compare(a: dict, b: dict) -> dict:
    """Rust's comparison of two runs' facts (see run_compare_facts)."""
    vis = a["_visibility"]
    facts = {"a": {k: v for k, v in a.items() if not k.startswith("_")}, "b": {k: v for k, v in b.items() if not k.startswith("_")},
             "content": {"visible": bool(vis["text"]), "code": vis.get("code") or "", "message": vis.get("message") or ""}}
    out = json.loads(_core.run_compare(json.dumps(facts)))
    sa, sb = a.get("_source") or {}, b.get("_source") or {}
    out["structure"] = structure_block(a.get("_structure") or {}, b.get("_structure") or {}, sa.get("path"), sb.get("path"))
    out["sources"] = {"a": {"path": sa.get("path"), "not_carried": sa.get("not_carried") or []},
                      "b": {"path": sb.get("path"), "not_carried": sb.get("not_carried") or []},
                      "note": ("These runs came in by different paths, so some surfaces exist on one side only: see each side's list."
                               if sa.get("path") != sb.get("path") and sa.get("path") and sb.get("path") else "")}
    out["generated_at"] = datetime.now(timezone.utc).isoformat()
    return out
