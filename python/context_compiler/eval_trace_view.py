"""Evaluation trace viewer (phase E7): the spans of one run with their sizes, latency, tokens and cost, and where each
evaluation score attaches.

Rust decides (`eval_trace_view`): span category, which spans a metric's evidence came from, and whether stored text may
be shown (privacy mode, content storage, role). This module reads the run timeline and the scores and formats the
answer. Text (judge reasons, turn titles) leaves only when Rust says it is visible; otherwise the payload carries the
sentence that explains why, and structure and numbers only.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from starlette.requests import Request

from context_compiler import _core
from context_compiler.eval_judging import eval_workspace

MAX_SCORES = 200


def read_scores(conn: Any, ws: str, run_id: str) -> list:
    """The scores of one run (judged and mechanical), newest last. No text columns other than the judge's reason."""
    rows = conn.execute(
        "SELECT metric, score, unscored, unscored_code, reason, judge_model, rubric_id, rubric_version, cost_usd, created_at "
        "FROM cc_eval_scores WHERE workspace_id = %s AND trace_ref = %s AND run_id LIKE 'prod-%%' ORDER BY created_at LIMIT %s",
        (eval_workspace(ws), run_id, MAX_SCORES)).fetchall()
    return [{"metric": r[0], "score": r[1], "unscored": bool(r[2]), "unscored_code": r[3], "reason": r[4], "judge_model": r[5],
             "rubric_id": r[6], "rubric_version": r[7], "cost_usd": float(r[8] or 0), "created_at": r[9].isoformat() if r[9] else None}
            for r in rows]


def _span(e: dict, turn: dict, t0: Optional[str], category: str) -> dict:
    kind = e.get("kind")
    sid = e.get("request_id") if kind == "request" else (e.get("span_id") or e.get("child_run_id"))
    dur = e.get("latency_ms") if kind == "request" else e.get("duration_ms")
    cache = int(e.get("cache_read_tokens") or 0) + int(e.get("cache_write_tokens") or 0) if kind == "request" else 0
    return {"id": str(sid or ""), "kind": kind, "category": category, "name": e.get("name") or "", "turn_seq": turn.get("turn_seq"),
            "agent": e.get("agent") or "", "time": e.get("time"), "duration_ms": dur, "status": e.get("status") or ("error" if e.get("error") else "ok"),
            "input_tokens": int(e.get("input_tokens") or 0) + cache, "output_tokens": int(e.get("output_tokens") or 0),
            "cost_usd": e.get("cost_usd") if kind == "request" else (e.get("child_cost_usd") if kind == "agent" else None),
            "child_run_id": e.get("child_run_id"), "run_id": e.get("run_id") or None,
            "prompt": _prompt_of(e.get("prompt"))}


def _prompt_of(p: Any) -> Optional[dict]:
    """The registry prompt a request used (Task 9): ids, version, label and content hash only, never text."""
    from context_compiler import eval_runner
    return eval_runner.prompt_meta(p)


def build(timeline: dict, scores: list, viewer: dict) -> dict:
    """`viewer` is `{privacy_mode, store_content (bool or None), can_read_text}`."""
    spans, turns = [], []
    for turn in (timeline or {}).get("turns") or []:
        turns.append({"turn_seq": turn.get("turn_seq"), "title": turn.get("title") or "", "requests": turn.get("requests"), "cost_usd": turn.get("cost_usd")})
        for e in turn.get("events") or []:
            spans.append((e, turn))
    spans.sort(key=lambda p: (p[0].get("time") is None, p[0].get("time") or ""))
    metrics = sorted({s["metric"] for s in scores})
    facts = {"spans": [{"id": str((e.get("request_id") if e.get("kind") == "request" else (e.get("span_id") or e.get("child_run_id"))) or ""),
                        "kind": e.get("kind"), "name": e.get("name") or ""} for e, _ in spans],
             "metrics": metrics, "viewer": viewer}
    answer = json.loads(_core.eval_trace_view(json.dumps(facts)))
    vis = answer["visibility"]
    rows = [_span(e, t, None, answer["categories"].get(str((e.get("request_id") if e.get("kind") == "request" else (e.get("span_id") or e.get("child_run_id"))) or ""), "tool"))
            for e, t in spans]
    on: dict = {}
    for m, ev in answer["evidence"].items():
        for sid in ev["span_ids"]:
            on.setdefault(sid, []).append(m)
    for r in rows:
        r["scores"] = sorted(on.get(r["id"], []))
    out_scores = []
    for s in scores:
        ev = answer["evidence"].get(s["metric"], {"kinds": [], "span_ids": []})
        out_scores.append({**{k: s[k] for k in ("metric", "score", "unscored", "unscored_code", "judge_model", "rubric_id", "rubric_version", "cost_usd", "created_at")},
                           "reason": s["reason"] if vis["text"] else None, "has_reason": bool(s["reason"]),
                           "evidence": ev["kinds"], "span_ids": ev["span_ids"]})
    return {"run_id": (timeline or {}).get("run_id"), "spans": rows, "scores": out_scores, "visibility": vis,
            "turns": [{**t, "title": t["title"] if vis["text"] else ""} for t in turns],
            "truncated": bool((timeline or {}).get("truncated"))}


def low_scoring(conn: Any, ws: str, metric: str, agent: str, limit: int = 5) -> list:
    """The runs whose judged or mechanical `metric` score is lowest (ids, scores and times only), for the alert links."""
    rows = conn.execute(
        "SELECT trace_ref, score, created_at FROM cc_eval_scores WHERE workspace_id = %s AND run_id LIKE 'prod-%%' AND trace_ref IS NOT NULL "
        "AND NOT unscored AND score IS NOT NULL AND metric = %s AND (%s = '' OR agent = %s) ORDER BY score ASC, created_at DESC LIMIT %s",
        (eval_workspace(ws), metric, agent, agent, max(1, min(int(limit), 20)))).fetchall()
    return [{"run_id": r[0], "score": float(r[1]), "created_at": r[2].isoformat() if r[2] else None} for r in rows]


def register_routes(app: Any, get_db: Any, scoped_workspace: Any, inputs: Any, can_read_text: Any, is_uuid: Any, bad: Any) -> None:
    """`inputs(ws)` -> (privacy mode, content storage on or None, org ceiling); `can_read_text(request)` -> bool."""
    log = logging.getLogger("context_compiler.eval_trace_view")

    @app.get("/api/runs/{run_id}/trace-view")
    def get_trace_view(run_id: str, request: Request):
        ws, refused = scoped_workspace(request)
        if refused is not None:
            return refused
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return bad(503, "the trace view needs the database")
        if not is_uuid(run_id):
            return bad(400, "invalid run id")
        try:
            tl = db.query_run_timeline(run_id.lower(), "asc")
            if tl is None:
                return bad(404, "run not found")
            with db._pool.connection() as c:
                scores = read_scores(c, ws, run_id.lower())
                c.rollback()
            mode, store, _ceiling = inputs(ws)
            return build(tl, scores, {"privacy_mode": mode or "standard", "store_content": store, "can_read_text": bool(can_read_text(request))})
        except Exception as e:
            log.warning("trace view failed: %s", type(e).__name__)
            return bad(503, "the trace view could not be read")

    @app.get("/api/eval/low-scoring-runs")
    def get_low_scoring(request: Request, metric: str = "", agent: str = "", limit: int = 5):
        ws, refused = scoped_workspace(request)
        if refused is not None:
            return refused
        if not metric.strip() or len(metric) > 64 or len(agent) > 200:
            return bad(422, "metric is required")
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return bad(503, "evaluation needs the database")
        try:
            with db._pool.connection() as c:
                runs = low_scoring(c, ws, metric.strip(), agent.strip(), limit)
                c.rollback()
            return {"metric": metric.strip(), "agent": agent.strip(), "runs": [r for r in runs if is_uuid(str(r["run_id"]))]}
        except Exception as e:
            log.warning("low scoring read failed: %s", type(e).__name__)
            return bad(503, "the scores could not be read")
