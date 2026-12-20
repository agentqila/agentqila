"""Routes of outcome evaluation (plan 2026-11-07, Task 17): datasets, runs, comparison, judged production scores,
judge calibration and the blind labelling queue.

Every route is workspace scoped: the store is built for the request workspace (`scope.current_scope()`, `default` in a
local install) and only ever reads or writes that workspace's rows; the tables also carry row level security in shared
mode. Numbers come from Rust through eval_runner / eval_drift; this module formats and checks. Content fields (the
judge reasons, the labelling queue, promoting a trace) need the `content` permission and the workspace privacy mode
that allows them; nothing here sends content anywhere.

`clients=` is parsed and validated by the Rust client filter (`_core.parse_clients`, the same contract the time analytics
use). A build without it answers 503 only when a filter is given; this module has no parser of its own.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from dataclasses import replace
from typing import Any, Callable, Optional

from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import eval_datasets as ed
from context_compiler import eval_drift
from context_compiler import eval_runner as er
from context_compiler import eval_traces as et
from context_compiler.catalog_api import _bad, _principal_dict

from context_compiler.eval_scope import REAL_EVAL_SQL  # noqa: E402

logger = logging.getLogger("context_compiler.eval_api")

MAX_IMPORT_BYTES = 4 << 20
MAX_IMPORT_ROWS = 10_000
CLIENT_FILTER_UNAVAILABLE = "client_filter_unavailable"
#: The CBE estimate beside the judged production figures: the workspace's CBE rows of the window, read through the spans
#: that started in the window (or the day before it: a long run) joined to their workspace row. Bounded by time on both
#: tables and by a statement timeout; a timeout answers "unavailable" for this figure only.
CBE_TIMEOUT_MS = 3000
CBE_SQL = ("SELECT e.agent_id, AVG(e.overall_score), COUNT(*) FROM (SELECT agent_id, overall_score, span_id FROM cc_cbe_evaluations "
           "WHERE overall_score IS NOT NULL AND " + REAL_EVAL_SQL + " AND timestamp >= NOW() - make_interval(hours => %(hours)s)) e "
           "JOIN cc_spans sp ON sp.span_id = e.span_id AND sp.start_time >= NOW() - make_interval(hours => %(hours)s + 24) "
           "LEFT JOIN cc_run_workspaces w ON w.run_id = sp.run_id "
           "WHERE COALESCE(w.workspace_id, 'ws_default') = %(ws)s GROUP BY e.agent_id ORDER BY e.agent_id")


def cbe_estimate(conn, ws: str, hours: int, hierarchy: Optional[dict] = None):
    """(rows, "ok" | "unavailable"). Its own transaction with SET LOCAL statement_timeout, so a slow read cannot hold
    the Results tab or the connection."""
    try:
        with conn.transaction():
            conn.execute(f"SET LOCAL statement_timeout = {int(CBE_TIMEOUT_MS)}")
            sql = CBE_SQL
            params = {"hours": hours, "ws": "ws_default" if ws in ("", "default") else ws}
            if hierarchy is not None:
                from context_compiler.eval_scope import run_hierarchy_predicate
                predicate, args = run_hierarchy_predicate("sp.run_id", hierarchy)
                predicate = predicate.replace("%s::text[]", "%(hierarchy_namespaces)s::text[]").replace("= %s", "= %(hierarchy_workspace)s")
                sql = sql.replace(" GROUP BY e.agent_id", " AND " + predicate + " GROUP BY e.agent_id")
                params.update(hierarchy_namespaces=args[0], hierarchy_workspace=args[1])
            return conn.execute(sql, params).fetchall(), "ok"
    except Exception as e:
        logger.warning("eval production: CBE comparison unavailable: %s", type(e).__name__)
        return [], "unavailable"
OVERVIEW_TTL_S = 15.0  # the front-door read is cached per workspace for this long
READ_TIMEOUT_MS = 10_000
READ_TIMEOUT_REASON = "this read took longer than the dashboard allows (10 s) and was stopped; try again"
PROMOTE_STATUS = {"content_privilege_required": 403, "promote_refused_sealed": 403, "trace_not_found": 404, "already_in_dataset": 409}


def _workspace() -> str:
    from context_compiler.dashboard import scope
    s = scope.current_scope()
    return str((s or {}).get("workspace") or "default")


def _can(permission: str) -> bool:
    from context_compiler.dashboard import access
    return access.can(permission)


def parse_clients(raw: str, core: Any = None):
    """(error response | None, clients | None). None clients = every client (absent or blank)."""
    if not raw:
        return None, None
    if core is None:
        from context_compiler import _core as core
    fn = getattr(core, "parse_clients", None)
    if fn is None:
        return _bad(503, CLIENT_FILTER_UNAVAILABLE), None
    d = json.loads(fn(raw))
    if "error" in d:
        return _bad(422, "clients: " + str(d["error"])), None
    return None, (None if d.get("all") else list(d["clients"]))


async def _body(request: Request, limit: int = MAX_IMPORT_BYTES):
    ctype = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        return None, _bad(415, "Content-Type must be application/json")
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > limit:
            return None, _bad(413, "request body too large")
    try:
        body = json.loads(bytes(raw))
    except (ValueError, RecursionError):
        return None, _bad(400, "invalid JSON body")
    return (body, None) if isinstance(body, dict) else (None, _bad(400, "body must be a JSON object"))


def _verdict_of(comparisons: list) -> Optional[str]:
    """One verdict for a comparison of runs: any metric worse wins, then better, then too few pairs, else within noise."""
    vs = {c.get("verdict") for c in comparisons}
    if not vs:
        return None
    for v in ("worse", "better", "too_few"):
        if v in vs:
            return v
    return "within_noise"


def overview(db: Any, ws: str, now: Optional[datetime] = None, env: Optional[dict] = None, namespaces: Optional[list] = None) -> dict:
    """Counts only, for the Quality > Evaluation front door: datasets, the last run, the latest comparison, calibration per
    judge, production sampling today, and the drift alerts of the last 7 days. Every read runs under READ_TIMEOUT_MS; an
    unknown figure is None (the page shows a dash), never zero. No content leaves here: names, ids, counts, rates."""
    from context_compiler import eval_traces
    now = now or datetime.now(timezone.utc)
    env = os.environ if env is None else env

    @contextlib.contextmanager
    def boxed():
        with db._pool.connection() as c:
            with c.transaction():
                c.execute(f"SET LOCAL statement_timeout = {int(READ_TIMEOUT_MS)}")
                yield c

    s = er.PgStore(boxed, workspace_id=ws, namespaces=namespaces)
    visible_ids = None if namespaces is None else [row[0] for row in s._visible_run_ids()]
    latest: dict = {}
    for d in s.list_datasets():  # ordered by name, then oldest first: the last row of a name is its latest version
        latest[d["name"]] = d
    runs = [r for r in s.list_runs() if not str(r["run_id"]).startswith("prod-")]  # newest first
    out: dict = {"datasets": {"count": len(latest), "items": sum(int(d["items"] or 0) for d in latest.values()),
                              "latest": [{"name": d["name"], "version": d["version"], "items": d["items"]} for d in list(latest.values())[:5]]},
                 "runs": {"count": len(runs)}, "last_run": None, "compare": None}
    if runs:
        r = runs[0]
        rep = er.report(s, r["run_id"])
        cells = [c for c in rep["scores"] if c.get("pass") is not None]
        with boxed() as c:
            rubrics = c.execute("SELECT DISTINCT metric, rubric_id, rubric_version FROM cc_eval_scores WHERE workspace_id = %s AND run_id = %s "
                                "AND COALESCE(judge_model, '') <> '' AND rubric_id IS NOT NULL ORDER BY metric", (ws, r["run_id"])).fetchall()
        out["last_run"] = {
            "run_id": r["run_id"], "dataset_name": r["dataset_name"], "dataset_version": r["dataset_version"], "target_label": r["target_label"] or "",
            "judge_model": r["judge_model"] or "", "status": r["status"], "spend_usd": r["spend_usd"],
            "created_at": r["created_at"].isoformat() if hasattr(r["created_at"], "isoformat") else r["created_at"],
            "rubrics": [{"metric": m, "id": i, "version": v} for m, i, v in rubrics],
            "judged_cells": len(cells), "pass_rate": (sum(1 for c in cells if c["pass"]) / len(cells)) if cells else None,
            # a failed, capped or still running run has no gate verdict to show: its partial scores must not read "gate passed"
            "gate_pass": bool(rep["gate"]["pass"]) if r["status"] == "complete" else None,
            "gate_default": True,  # the stored run carries no thresholds: this is the gate with the default settings
        }
        prev = next((x for x in runs[1:] if x["dataset_name"] == r["dataset_name"] and x["dataset_version"] == r["dataset_version"]), None)
        if prev is not None:
            try:
                crep = er.report(s, r["run_id"], baseline=prev["run_id"])
                v = _verdict_of(crep["comparisons"])
                if v:
                    out["compare"] = {"verdict": v, "base_run_id": prev["run_id"], "cand_run_id": r["run_id"], "metrics": len(crep["comparisons"])}
            except ValueError:  # different dataset content under one version name: nothing to compare
                pass
    unjudged = {er.REFERENCE_CHECK, *er.RETRIEVAL_METRICS, *er.TOOL_METRICS}
    cal = er.calibration(s)
    groups = {(g["metric"], g["rubric_version"], g["judge_model"]): {
        "metric": g["metric"], "rubric_version": g["rubric_version"], "judge_model": g["judge_model"], "n": g.get("n", 0), "status": g.get("status"),
        "kappa": g.get("kappa")} for g in cal.get("groups", [])}
    with boxed() as c:  # judges that scored something but have no label yet are "not yet calibrated", not absent
        for m, v, jm in c.execute("SELECT DISTINCT metric, rubric_version, judge_model FROM cc_eval_scores WHERE workspace_id = %s "
                                 "AND (%s::text[] IS NULL OR run_id=ANY(%s::text[])) "
                                 "AND COALESCE(judge_model, '') <> '' ORDER BY metric, judge_model LIMIT 200", (ws, visible_ids, visible_ids)).fetchall():
            if m in unjudged:
                continue  # reference, retrieval and tool metrics are computed, not judged: no judge to calibrate
            groups.setdefault((m, v, jm), {"metric": m, "rubric_version": v, "judge_model": jm, "n": 0, "status": "too_few_labels", "kappa": None})
    out["calibration"] = {"min_labels": cal.get("min_labels"), "kappa_bar": cal.get("kappa_bar"), "groups": list(groups.values())[:50]}
    day = now.strftime("%Y-%m-%d")
    with boxed() as c:
        n_runs, spend = c.execute("SELECT COUNT(*), COALESCE(SUM(spend_usd), 0) FROM cc_eval_runs WHERE workspace_id = %s AND run_id LIKE %s",
                                  (ws, f"prod-{day}-%")).fetchone() if namespaces is None else (0, 0)
        judged = c.execute("SELECT COUNT(DISTINCT trace_ref) FROM cc_eval_scores WHERE workspace_id = %s AND run_id LIKE %s AND trace_ref IS NOT NULL",
                           (ws, f"prod-{day}-%")).fetchone()[0] if namespaces is None else 0
    # `day` is a parameter of the sampling job (nothing in this repo calls it yet): the read assumes the UTC date and says so
    out["production"] = {"day": day, "day_basis": "UTC", "state": "ran" if n_runs else "not_running", "runs_today": int(n_runs), "judged_traces_today": int(judged),
                         "spend_usd_today": float(spend), "cap_usd": er._float_env(env, "CC_EVAL_PROD_DAY_CAP_USD", eval_traces.DEFAULT_DAY_BUDGET_USD)}
    if namespaces is not None:
        from context_compiler.eval_scope import trace_hierarchy_predicate
        predicate, params = trace_hierarchy_predicate("e.trace_ref", {"workspace": ws, "namespaces": namespaces})
        with boxed() as c:
            nr, nt, cost = c.execute("SELECT COUNT(DISTINCT run_id), COUNT(DISTINCT trace_ref), COALESCE(SUM(cost_usd),0) "
                                    "FROM cc_eval_scores e WHERE workspace_id=%s AND run_id LIKE %s AND " + predicate,
                                    [ws, f"prod-{day}-%", *params]).fetchone()
        out["production"].update(state="ran" if nr else "not_running", runs_today=int(nr), judged_traces_today=int(nt), spend_usd_today=float(cost))
    try:
        sysconn = getattr(db, "_system_connection", None) or db._pool.connection
        with sysconn() as c:
            with c.transaction():
                c.execute(f"SET LOCAL statement_timeout = {int(READ_TIMEOUT_MS)}")
                alerts = c.execute("SELECT COUNT(*) FROM cc_quality_alerts WHERE source = 'eval' AND workspace_id = %s "
                                   "AND timestamp >= NOW() - INTERVAL '7 days'", (ws,)).fetchone()[0]
        out["drift"] = {"alerts_7d": int(alerts) if namespaces is None else None}
    except Exception as e:
        if type(e).__name__ == "QueryCanceled":
            raise
        out["drift"] = {"alerts_7d": None}  # the alert table is unreadable here: unknown, not zero
    out["as_of"] = now.isoformat()
    return out


def register_routes(app: Any, get_db: Callable[[], Any]) -> None:
    ready: dict = {"ok": False}
    overview_cache: dict = {}
    overview_lock = threading.Lock()

    def written(res):
        """After a write that was accepted (dict body, not an error response): the front door's cached figures are stale."""
        if not isinstance(res, JSONResponse):
            with overview_lock:
                overview_cache.clear()
        return res

    def context(hierarchy_aware=False):
        """(db, store, workspace, error response)."""
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return None, None, "", _bad(503, "evaluation needs the database")
        if not ready["ok"]:
            # the dashboard created the tables at start, as the owner: a request never runs DDL (release-4 review)
            if not hasattr(db, "_ensure_eval_schema"):  # a database object without it (tests): create them on a pooled connection
                with db._pool.connection() as c:
                    er.ensure_schema(c)
            ready["ok"] = True
        ws = _workspace()
        from context_compiler.dashboard.scope import workspace_filter, current_scope
        selected = current_scope() or {}
        hierarchy = workspace_filter()
        namespaces = list(hierarchy.get("namespaces") or []) if hierarchy is not None and "namespaces" in selected else None
        default_ns = selected.get("selected") if selected.get("selected") in (namespaces or []) else "ns_unassigned"
        return db, er.PgStore(db._pool.connection, workspace_id=ws, namespaces=namespaces, namespace_id=default_ns), ws, None

    def guarded(fn, hierarchy_aware=False):
        """Run fn(db, store, ws); map the store errors to responses. Nothing but codes and ids in an error."""
        db, store, ws, err = context(hierarchy_aware)
        if err is not None:
            return err
        try:
            return fn(db, store, ws)
        except KeyError:
            return _bad(404, "not found")
        except er.StoreError:
            return _bad(422, "invalid request")
        except ed.DatasetError as e:
            return JSONResponse({"error": "dataset_invalid", "message": str(e), "errors": e.errors}, status_code=422)
        except er.LabelError as e:
            return _bad(422, str(e))  # fixed text from the label rules
        except ValueError as e:
            msg = str(e)
            if msg.startswith(("dataset_mismatch", "duplicate_row")):  # ids and hashes only
                return _bad(409, msg)
            return _bad(422, "invalid request")  # any other text could quote what the caller sent
        except Exception as e:
            logger.warning("eval route failed: %s", type(e).__name__)
            return _bad(503, "evaluation read failed")

    @app.get("/api/eval/overview")
    def eval_overview():
        """The front door's figures in one read (counts only), cached 15 s per workspace, each query under a 10 s limit."""
        def go(db, s, ws):
            now = time.monotonic()
            cache_key = (ws, None if s.namespaces is None else tuple(sorted(s.namespaces)))
            with overview_lock:
                hit = overview_cache.get(cache_key)
                if hit and now - hit[0] < OVERVIEW_TTL_S:
                    return hit[1]
            try:
                body = overview(db, ws, namespaces=s.namespaces) if s.namespaces is not None else overview(db, ws)
            except Exception as e:
                if type(e).__name__ == "QueryCanceled":
                    return {"available": False, "timed_out": True, "reason": READ_TIMEOUT_REASON}  # never cached
                raise
            with overview_lock:
                overview_cache[cache_key] = (now, body)
                if len(overview_cache) > 256:
                    overview_cache.pop(next(iter(overview_cache)))
            return body
        return guarded(go)

    @app.get("/api/eval/datasets")
    def datasets():
        return guarded(lambda db, s, ws: {"datasets": s.list_datasets()})

    @app.get("/api/eval/datasets/{name}/versions")
    def versions(name: str):
        def go(db, s, ws):
            rows = [d for d in s.list_datasets() if d["name"] == name]
            if not rows:
                raise KeyError(name)
            return {"name": name, "versions": rows}
        return guarded(go)

    @app.post("/api/eval/datasets/import")
    async def import_dataset(request: Request):
        body, err = await _body(request)
        if err is not None:
            return err
        name = str(body.get("name") or "").strip()
        if not name or len(name) > 120:
            return _bad(422, "name is required (at most 120 characters)")
        rows = body.get("rows")
        if rows is None and isinstance(body.get("jsonl"), str):
            try:
                rows = [json.loads(l) for l in body["jsonl"].splitlines() if l.strip()]
            except (ValueError, RecursionError):
                return _bad(422, "jsonl: a line is not valid JSON")
        if not isinstance(rows, list) or len(rows) > MAX_IMPORT_ROWS:
            return _bad(422, f"rows must be a list of at most {MAX_IMPORT_ROWS} objects")
        fmt = str(body.get("format") or "auto")

        def go(db, s, ws):
            ds = ed.import_rows(rows, fmt, name)
            namespace = str(body.get("namespace_id") or s.namespace_id)
            if not s._visible(namespace):
                return _bad(403, "namespace_write_required")
            with db._pool.connection() as c:
                if c.execute("SELECT 1 FROM cc_namespaces WHERE namespace_id=%s", (namespace,)).fetchone() is None:
                    return _bad(422, "namespace_not_found")
            ds = replace(ds, meta={**ds.meta, "namespace_id": namespace})
            s.put_dataset(ds, ws)
            return {"name": ds.name, "version": ds.version, "items": len(ds), "set_hash": ds.set_hash, "source": ds.source, "namespace_id": namespace}
        return written(guarded(go))

    @app.post("/api/eval/datasets/{name}/items/from-trace")
    async def from_trace(name: str, request: Request):
        body, err = await _body(request, 64 * 1024)
        if err is not None:
            return err
        ref = str(body.get("trace_ref") or "")
        version = body.get("version")

        def go(db, s, ws):
            from context_compiler import privacy_mode
            ds = s.get_dataset(name, str(version) if version else None)
            if ds is None:
                raise KeyError(name)
            actor = str(_principal_dict().get("sub") or "unknown")

            def audit(who, action, resource, detail):
                with db._pool.connection() as c:
                    et._audit(c, who, action, resource, detail)
            try:
                if s.namespaces is not None:
                    from context_compiler.eval_scope import trace_hierarchy_predicate
                    predicate, args = trace_hierarchy_predicate("%s", {"workspace": ws, "namespaces": s.namespaces})
                    with db._pool.connection() as c:
                        if not c.execute("SELECT " + predicate, [ref, ref, *args]).fetchone()[0]:
                            raise KeyError("trace not found")
                res = et.promote(et.PgTraceReader(db._pool.connection, ws), ref, ds,
                                 {"actor": actor, "permissions": {"content"} if _can("content") else set()},
                                 privacy_mode=privacy_mode.current_mode(ws), audit=audit)
            except et.PromoteRefused as e:
                return JSONResponse({"error": e.code}, status_code=PROMOTE_STATUS.get(e.code, 422))
            s.put_dataset(replace(res["dataset"], meta=ds.meta), ws)
            return {"item_id": res["item_id"], "version": res["dataset"].version, "secrets_redacted": res["secrets_redacted"]}
        return written(guarded(go))

    @app.get("/api/eval/runs")
    def runs():
        def go(db, s, ws):
            from context_compiler.eval_ingest import metadata
            return {"runs": [{**{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in r.items()
                              if k in ("run_id", "dataset_name", "dataset_version", "target_label", "judge_model", "judge_provider", "metrics",
                                       "spend_cap_usd", "spend_usd", "status", "created_at", "namespace_id")},
                              "recorded_evaluation": metadata(r)} for r in s.list_runs()]}
        return guarded(go)

    @app.get("/api/eval/runs/{run_id}")
    def run_detail(run_id: str):
        def go(db, s, ws):
            rep = er.report(s, run_id)
            rep["cells"] = [{k: c[k] for k in ("item_id", "metric", "value", "code", "pass")} for c in rep.pop("scores")]
            if _can("content"):  # the judge reasons are content
                rep["reasons"] = {f"{r['item_id']}|{r['metric']}": r["reason"] for r in s.list_scores(run_id) if r.get("reason")}
            return rep
        return guarded(go)

    @app.get("/api/eval/compare")
    def compare(base: str = "", cand: str = "", min_pairs: Optional[int] = None):
        if not base or not cand:
            return _bad(422, "base and cand are run ids")

        def go(db, s, ws):
            rep = er.report(s, cand, baseline=base, **({"min_pairs": min_pairs} if min_pairs else {}))
            rep.pop("scores", None)
            return rep
        return guarded(go)

    @app.get("/api/eval/agentic-summary")
    def agentic_summary(window: str = "7d", namespace: str = "", agent: str = "", offset: str = ""):
        """The figures behind the Quality score card: per metric {value, n, basis: mechanical|heuristic|judged, judged, source,
        reason}. n is the number of observations; with none, value is null and `reason` says why. Counted from recorded data
        (no model call); judged rows are what the judging scheduler already stored. Scoped like the other eval reads."""
        from context_compiler import eval_agentic, eval_judging as ejs, instance_settings as iset
        from context_compiler.dashboard.scope import workspace_filter, current_scope
        hours = eval_agentic.parse_window(window)
        if hours is None:
            return _bad(422, "window must look like 24h, 7d or 30d (1 hour to 90 days)")
        back = 0
        if offset.strip():  # "7d": the same-length window that ended that long ago (the period before)
            back = eval_agentic.parse_window(offset)
            if back is None:
                return _bad(422, "offset must look like 24h or 7d")
        namespace, agent = namespace.strip()[:200], agent.strip()[:200]

        def go(db, s, ws):
            hierarchy = workspace_filter() if "namespaces" in (current_scope() or {}) else None
            if namespace:
                if hierarchy is not None and namespace not in (hierarchy.get("namespaces") or []):
                    return _bad(403, "namespace_not_in_scope")
                hierarchy = {"workspace": (hierarchy or {}).get("workspace") or "ws_default", "namespaces": [namespace]}
            settings_ws = "ws_default" if ws in ("", "default") else ws
            mode = "metadata"
            try:
                with db._pool.connection() as c:
                    row = ejs.load_row(c, settings_ws)
                    c.rollback()
                mode = ejs.values_of(ejs.resolve(row["settings"], os.environ, iset.effective("CC_EVAL_JUDGING_CEILING")))["evaluation_judging"]
            except Exception as e:
                logger.warning("agentic summary: judging mode unreadable: %s", type(e).__name__)
            return eval_agentic.summary(db, ws, hours=hours, hierarchy=hierarchy, agent=agent, mode=mode, namespace=namespace, offset=back)
        return guarded(go)

    @app.get("/api/eval/production")
    def production(clients: str = "", agent: str = "", hours: int = 24):
        err, sel = parse_clients(clients)
        if err is not None:
            return err
        hours = max(1, min(int(hours), 24 * 30))

        def go(db, s, ws):
            from context_compiler.dashboard.scope import workspace_filter, current_scope
            hierarchy = workspace_filter() if "namespaces" in (current_scope() or {}) else None
            sql = ("SELECT client, agent, metric, score FROM cc_eval_scores e WHERE workspace_id = %s AND run_id LIKE 'prod-%%' "
                   "AND trace_ref IS NOT NULL AND NOT unscored AND score IS NOT NULL AND created_at >= NOW() - make_interval(hours => %s)")
            args: list = [ws, hours]
            if hierarchy is not None:
                from context_compiler.eval_scope import trace_hierarchy_predicate
                predicate, scope_args = trace_hierarchy_predicate("e.trace_ref", hierarchy)
                sql += " AND " + predicate
                args += scope_args
            if sel is not None:
                sql += " AND client = ANY(%s)"
                args.append(sel)
            if agent:
                sql += " AND agent = %s"
                args.append(agent)
            with db._pool.connection() as c:
                rows = c.execute(sql, args).fetchall()
                cbe, cbe_status = cbe_estimate(c, ws, hours, hierarchy) if hierarchy is not None else cbe_estimate(c, ws, hours)
            groups: dict = {}
            for client, ag, metric, score in rows:
                groups.setdefault((client or "", ag or "", metric), []).append(float(score))
            out = []
            for (client, ag, metric), vals in sorted(groups.items()):
                a = er.rust("aggregate", {"scores": [{"item_id": str(i), "metric": metric, "value": v} for i, v in enumerate(vals)]})["aggregates"][0]
                out.append({"client": client, "agent": ag, "metric": metric, "n": a["n"], "mean": a["mean"], "ci_low": a["ci_low"],
                            "ci_high": a["ci_high"], "label": "judged"})
            per_client: dict = {}
            for g in out:
                per_client[g["client"]] = per_client.get(g["client"], 0) + g["n"]
            return {"hours": hours, "clients": sel, "scope": hierarchy, "groups": out, "rows_per_client": per_client,
                    "cbe_status": cbe_status, "cbe_estimate": [{"agent": a, "mean": float(m), "n": int(n), "label": "estimate"} for a, m, n in cbe if not agent or a == agent]}
        return guarded(go, hierarchy_aware=True)

    @app.get("/api/eval/calibration")
    def calibration():
        return guarded(lambda db, s, ws: er.calibration(s))

    @app.get("/api/eval/labels")
    def label_queue(run_id: str = "", limit: int = 50):
        if not run_id:
            return _bad(422, "run_id is required")

        def go(db, s, ws):
            from context_compiler import privacy_mode
            return er.review_queue(s, run_id, privacy_mode=privacy_mode.current_mode(ws), labeller=str(_principal_dict().get("sub") or ""),
                                   limit=max(1, min(int(limit), 200)))
        return guarded(go)

    @app.post("/api/eval/labels")
    async def add_label(request: Request):
        body, err = await _body(request, 16 * 1024)
        if err is not None:
            return err
        labeller = str(_principal_dict().get("sub") or "")

        def go(db, s, ws):
            # the label scale is derived from the metric on the server; a `kind` in the body is ignored
            return er.add_label(s, str(body.get("run_id") or ""), str(body.get("item_id") or ""), str(body.get("metric") or ""),
                                body.get("label"), labeller)
        return written(guarded(go))
