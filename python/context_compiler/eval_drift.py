"""Quality drift per client, agent and metric from judged production scores (plan 2026-11-07, Task 14, Decision 16).

Production scores are `cc_eval_scores` rows of runs named `prod-<date>` (Task 12) that carry `client`, `agent` and the
trace they judge. This module reads them and hands the rows to Rust (`eval_op("drift")`), which does the means, the
sample minimums and the threshold. The existing CBE drift check (`check_quality_drift`) is untouched; alerts from here
go to the same `cc_quality_alerts` table with `source = 'eval'`, the client, the metric and the workspace.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Sequence

from context_compiler.eval_datasets import rust

PROD_RUN_PREFIX = "prod-"
DEFAULT_WINDOW_HOURS = 24
DEFAULT_BASELINE_DAYS = 7
MIN_SAMPLES = 20
THRESHOLD_POINTS = 10.0


def collect(conn: Any, *, now: Optional[datetime] = None, window_hours: int = DEFAULT_WINDOW_HOURS,
            baseline_days: int = DEFAULT_BASELINE_DAYS, clients: Optional[Sequence[str]] = None,
            workspace_id: Optional[str] = None) -> dict:
    """Judged scores grouped by workspace/provider/model/rubric/version, never across evaluators.
    `clients` narrows to those client names (the empty string is the unknown client); `None` is every client."""
    now = now or datetime.now(timezone.utc)
    recent_from = now - timedelta(hours=window_hours)
    base_from = recent_from - timedelta(days=baseline_days)
    sql = ["SELECT workspace_id, client, agent, metric, score, created_at >= %s, judge_provider, judge_model, rubric_id, rubric_version FROM cc_eval_scores",
           "WHERE run_id LIKE %s AND trace_ref IS NOT NULL AND NOT unscored AND score IS NOT NULL AND created_at >= %s AND created_at < %s"]
    args: list = [recent_from, PROD_RUN_PREFIX + "%", base_from, now]
    if clients is not None:
        sql.append("AND client = ANY(%s)")
        args.append(list(clients))
    if workspace_id is not None:
        sql.append("AND workspace_id = %s")
        args.append(workspace_id)
    by_ws: dict = {}
    for ws, client, agent, metric, score, recent, provider, model, rubric, version in conn.execute(" ".join(sql), args).fetchall():
        by_ws.setdefault((ws, provider, model, rubric, version), []).append({"client": client or "", "agent": agent or "", "metric": metric, "recent": bool(recent),
                                         "value": float(score)})
    return by_ws


def check(conn: Any, **kw) -> list:
    """Alerts in the shape `record_quality_alert` takes, one per drifting (workspace, client, agent, metric)."""
    cfg = {"min_samples": kw.pop("min_samples", MIN_SAMPLES), "threshold_points": kw.pop("threshold_points", THRESHOLD_POINTS)}
    window_hours = kw.get("window_hours", DEFAULT_WINDOW_HOURS)
    baseline_days = kw.get("baseline_days", DEFAULT_BASELINE_DAYS)
    out = []
    for (ws, provider, model, rubric, version), rows in sorted(collect(conn, **kw).items()):
        for a in rust("drift", {"rows": rows, **cfg})["alerts"]:
            out.append({"source": "eval", "workspace_id": ws, "client": a["client"], "agent_id": a["agent"], "metric": a["metric"],
                        "judge_provider": provider, "judge_model": model, "rubric_id": rubric, "rubric_version": version,
                        "recent_avg": a["recent_mean"], "baseline_avg": a["baseline_mean"], "delta_pct": a["delta_points"],
                        "recent_count": a["recent_n"], "baseline_count": a["baseline_n"],
                        "window_minutes": int(window_hours * 60), "baseline_hours": int(baseline_days * 24)})
    return out


def counts_per_client(conn: Any, **kw) -> dict:
    """Judged production rows per client in the two windows (Rust): the values sum to the unfiltered total."""
    totals: dict = {}
    for rows in collect(conn, **kw).values():
        for client, n in rust("drift", {"rows": rows})["rows_per_client"].items():
            totals[client] = totals.get(client, 0) + n
    return totals
