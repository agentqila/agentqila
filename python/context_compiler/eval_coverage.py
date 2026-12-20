"""Evaluation coverage settings (Settings > Evaluation > Coverage): storage, the view, the live estimate and saving.

Rust decides (`_core.eval_coverage_*`, crates/cc-safety/src/eval_coverage.rs): the registry, validation, `env > stored >
default` resolution, the cross-field refusals with their exact reasons, the cost estimate and the metric table. This module
keeps the stored values in the `settings` JSON of the workspace's `cc_eval_judging_settings` row (the same row as the
judging switch; the two key sets never overlap), reads the environment, measures recent traffic and formats the answer.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from context_compiler import _core
from context_compiler import eval_judging as ejs

MAX_TEXT = 20_000
TRAFFIC_DAYS = 7
SAMPLE_RUNS = 200
ASSUMED_EVIDENCE_CHARS = 4000.0
_META: dict = {}


class CoverageError(Exception):
    """A change refused. `code` is stable, `errors` the exact reasons shown on the page."""

    def __init__(self, code: str, errors: list, status: int = 422):
        super().__init__(code)
        self.code, self.errors, self.status = code, errors, status


def defs() -> list:
    return json.loads(_core.eval_coverage_defs())


def metric_table() -> dict:
    if not _META:
        _META.update(json.loads(_core.eval_coverage_metrics()))
    return _META


def names() -> set:
    return {d["name"] for d in defs()}


def env_overrides(environ: Mapping[str, str]) -> dict:
    return {d["env"]: environ[d["env"]] for d in defs() if (environ.get(d["env"]) or "").strip()}


def resolve(stored: Mapping[str, Any], environ: Mapping[str, str]) -> list:
    mine = {k: v for k, v in stored.items() if k in names()}
    return json.loads(_core.eval_coverage_resolve(json.dumps(env_overrides(environ)), json.dumps(mine)))


def values_of(resolved: list) -> dict:
    return {r["name"]: r["value"] for r in resolved}


def load_values(conn: Any, workspace_id: str, environ: Mapping[str, str]) -> dict:
    return values_of(resolve(ejs.load_row(conn, workspace_id)["settings"], environ))


def judge_price(judging_values: Mapping[str, str]):
    """(in, out) USD per million tokens of the resolved judge, or None."""
    return ejs._price_of(judging_values)


# ---- recent traffic and the estimate ------------------------------------------------------------------------------

_IN_WS = "COALESCE((SELECT w.workspace_id FROM cc_run_workspaces w WHERE w.run_id = r.run_id), 'ws_default') = %s"


def traffic(conn: Any, workspace_id: str, now: Optional[datetime] = None) -> dict:
    """`{runs_per_day, avg_evidence_chars, failed_share, basis}` from the runs of the last days. Counts and lengths
    only: no text leaves the database."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=TRAFFIC_DAYS)
    try:
        row = conn.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE r.errors > 0 OR r.blocked > 0), MIN(r.ended_at) FROM cc_runs r "
                           "WHERE r.ended_at >= %s AND r.ended_at <= %s AND " + _IN_WS, (since, now, workspace_id)).fetchone()
        n, failed, first = int(row[0]), int(row[1]), row[2]
        chars = None
        if n:
            c = conn.execute(
                """SELECT COUNT(DISTINCT t.run_id), COALESCE(SUM(LEAST(length(c.original_text), %s)), 0)
                   FROM cc_telemetry t JOIN cc_content c ON c.packet_id = t.packet_id
                   WHERE t.run_id IN (SELECT r.run_id FROM cc_runs r WHERE r.ended_at >= %s AND r.ended_at <= %s AND """ + _IN_WS + """
                                      ORDER BY r.ended_at DESC LIMIT %s)
                     AND (t.source_name IN ('assistant_response', 'user_message') OR t.source_type = 'rag')""",
                (MAX_TEXT, since, now, workspace_id, SAMPLE_RUNS)).fetchone()
            if int(c[0]):
                chars = float(c[1]) / int(c[0])
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        n, failed, first, chars = 0, 0, None, None
    span_days = TRAFFIC_DAYS
    if first is not None:
        span_days = max(1.0, min(float(TRAFFIC_DAYS), (now - first).total_seconds() / 86400.0))
    return {"runs_per_day": (n / span_days) if n else 0.0, "avg_evidence_chars": chars if chars else ASSUMED_EVIDENCE_CHARS,
            "failed_share": (failed / n) if n else 0.0, "runs_sampled": n,
            "basis": "recent runs" if chars else "assumed run size (no stored content measured yet)"}


def estimate(values: Mapping[str, str], facts: Mapping[str, Any], price) -> dict:
    payload = {**facts, "price_in": price[0] if price else None, "price_out": price[1] if price else None}
    return json.loads(_core.eval_coverage_estimate(json.dumps(dict(values)), json.dumps(payload)))


def check(values: Mapping[str, str], price_known: bool, est: Optional[dict]) -> list:
    ctx = {"price_known": price_known, "estimate_usd_per_day": (est or {}).get("usd_per_day")}
    return json.loads(_core.eval_coverage_check(json.dumps(dict(values)), json.dumps(ctx)))


# ---- the view and saving ----------------------------------------------------------------------------------------

def _metric_rows(values: Mapping[str, str]) -> list:
    selected = [m for m in values["coverage_metrics"].split(",") if m]
    try:
        ov = json.loads(values.get("metric_overrides") or "{}")
    except ValueError:
        ov = {}
    rows = []
    for m in metric_table()["metrics"]:
        o = ov.get(m["id"]) or {}
        mode, rate = _core.eval_coverage_for(json.dumps(dict(values)), m["id"])
        rows.append({**m, "enabled": m["id"] in selected, "override": o.get("coverage", "inherit"),
                     "override_rate": o.get("sample_rate"), "effective_coverage": mode if m["id"] in selected else "off",
                     "effective_rate": rate})
    return rows


def view(conn: Any, workspace_id: str, *, environ: Mapping[str, str], ceiling: str, privacy_mode: Optional[str],
         store_content: Optional[bool], can_edit: bool, preview: Optional[Mapping[str, str]] = None,
         now: Optional[datetime] = None) -> dict:
    """The settings, their sources, the metric table, the judging state in force and the live estimate. `preview` is a
    set of unsaved values: the estimate and the refusals are computed for them (nothing is written)."""
    row = ejs.load_row(conn, workspace_id)
    resolved = resolve(row["settings"], environ)
    values = values_of(resolved)
    shown = {**values, **{k: str(v) for k, v in (preview or {}).items() if k in names()}}
    jres = ejs.resolve(row["settings"], environ, ceiling)
    jvals = ejs.values_of(jres)
    jctx = ejs.context(privacy_mode, store_content, ceiling, jvals, environ)
    eff = json.loads(_core.eval_judging_effective(json.dumps(jvals), json.dumps(jctx)))
    price = judge_price(jvals)
    facts = traffic(conn, workspace_id, now)
    est = estimate(shown, facts, price)
    meta = {d["name"]: d for d in defs()}
    items = [{**meta[r["name"]], **r} for r in resolved]
    errors = check(shown, price is not None, est if "error" not in est else None)
    running_reason = None
    if shown["coverage_mode"] == "off":
        running_reason = "Coverage is off."
    elif eff["mode"] != "content":
        running_reason = (eff["reasons"][0] if eff["reasons"] else f"Evaluation judging is '{eff['mode']}', so nothing is judged.")
    return {"workspace_id": workspace_id, "items": items, "values": shown, "modes": metric_table()["modes"],
            "priorities": metric_table()["priorities"], "override_modes": metric_table()["override_modes"],
            "metrics": _metric_rows(shown), "estimate": est, "traffic": facts, "errors": errors,
            "judging": {"wanted": jvals["evaluation_judging"], "effective": eff["mode"], "reasons": eff["reasons"]},
            "price": {"known": price is not None, "in_per_mtok": price[0] if price else None, "out_per_mtok": price[1] if price else None,
                      "model": jvals.get("judge_model")},
            "not_running_because": running_reason, "max_prompt_tokens": metric_table()["max_prompt_tokens"],
            "can_edit": can_edit, "edit_privilege": "config", "updated_at": row["updated_at"], "updated_by": row["updated_by"]}


def save(conn: Any, workspace_id: str, changes: Mapping[str, Any], actor: str, *, environ: Mapping[str, str], ceiling: str,
         dry_run: bool = False) -> dict:
    """Apply `{name: value}` (a null reverts that setting to its default). Raises CoverageError; nothing is written then."""
    if not isinstance(changes, Mapping) or not changes:
        raise CoverageError("invalid settings", ['send {"values": {name: value}}'], 400)
    known = {d["name"]: d for d in defs()}
    row = ejs.load_row(conn, workspace_id)
    stored = dict(row["settings"])
    envs = env_overrides(environ)
    errors = []
    for name, raw in changes.items():
        if name not in known:
            errors.append(f"{name}: not_editable")
        elif known[name]["env"] in envs:
            errors.append(f"{name}: set by environment variable {known[name]['env']}; change it there")
        elif raw is None:
            stored.pop(name, None)
        else:
            ok, res = _core.eval_coverage_validate(name, raw if isinstance(raw, str) else json.dumps(raw) if isinstance(raw, (dict, list)) else str(raw))
            if ok:
                stored[name] = res
            else:
                errors.append(f"{name}: {res}")
    if errors:
        raise CoverageError("invalid settings", errors)
    values = values_of(resolve(stored, environ))
    jvals = ejs.values_of(ejs.resolve(stored, environ, ceiling))
    price = judge_price(jvals)
    est = estimate(values, traffic(conn, workspace_id), price)
    refusals = check(values, price is not None, est if "error" not in est else None)
    if refusals:
        raise CoverageError("coverage_not_allowed", refusals)
    if not dry_run:
        ejs.save_stored(conn, workspace_id, stored, actor)
    return {"ok": True}
