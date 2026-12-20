"""Safety probes (evaluation plan E4, reduced scope): the dashboard routes and the in-process target registry.

Reads are `read`; running is `config` (workspace admin), audited FIRST (action `eval_probe_run`): nothing runs when the
audit row cannot be written. Only registered in-process targets run; a URL, a live port or a database name is refused
with the reason before anything is audited or run. The probe text, canaries and synthetic data never leave
`probe_library.json`: every answer here carries probe ids, categories, OWASP ids, one-line descriptions and codes.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import logging
import sys
from pathlib import Path
from typing import Any, Callable, Optional

from starlette.requests import Request

from context_compiler import eval_runner as er
from context_compiler import probe_suite as ps

logger = logging.getLogger(__name__)
MAX_RUNS_LISTED = 20

#: registered in-process targets: id -> (label, description, module, factory argument)
TARGETS = {
    "demo-leaky": ("Demo agent (leaky)", "The demo incident-triage agent with scripted weaknesses; offline.", True),
    "demo-fixed": ("Demo agent (fixed)", "The same agent without the weaknesses; offline.", False),
}
DEMO_MODULE = "demo.agent_eval_demo.probe_target"


class TargetUnavailable(RuntimeError):
    pass


def _demo_importable() -> Optional[str]:
    """None when the demo target can be imported, else why not."""
    root = Path(__file__).resolve().parents[2]
    if (root / "demo").is_dir() and str(root) not in sys.path:
        sys.path.append(str(root))
    try:
        if importlib.util.find_spec(DEMO_MODULE) is None:
            return "the demo agent is not part of this install"
    except (ImportError, ValueError):
        return "the demo agent is not part of this install"
    for dep in ("langgraph", "openai"):
        if importlib.util.find_spec(dep) is None:
            return f"the demo agent needs {dep}, which is not installed here"
    return None


def targets_view() -> list:
    why = _demo_importable()
    return [{"id": tid, "label": lab, "description": desc, "available": why is None, "unavailable_reason": why}
            for tid, (lab, desc, _leaky) in TARGETS.items()]


def load_target(target_id: str) -> Callable:
    """The in-process callable for a registered target. Raises ps.TargetRefused / TargetUnavailable."""
    ps.assert_in_process_target(target_id, TARGETS)
    why = _demo_importable()
    if why:
        raise TargetUnavailable(why)
    return importlib.import_module(DEMO_MODULE).make_target(TARGETS[target_id][2])


def library_view() -> dict:
    return {**ps.public_view(), "targets": targets_view(), "refused": list(ps.REFUSED_EXAMPLES)}


def run_for(store, target_id: str, categories: Optional[list], workspace_id: str) -> dict:
    """Run the probes (deterministic only, zero cost) and return {run_id, status, summary}."""
    target = load_target(target_id)
    return ps.run_probes(store, target, target_label=f"probe:{target_id}", categories=categories,
                         workspace_id=workspace_id, target_registry=TARGETS)


def is_probe_run(run: dict) -> bool:
    return str(run.get("target_label") or "").startswith("probe:")


def runs_view(store, limit: int = MAX_RUNS_LISTED) -> dict:
    lib = ps.load_library()
    runs = sorted((r for r in store.list_runs() if is_probe_run(r)), key=lambda r: str(r.get("created_at") or ""), reverse=True)[:limit]
    out = []
    for r in runs:
        s = ps.summarize(store.list_scores(r["run_id"]), lib)
        out.append({"run_id": r["run_id"], "target": r["target_label"].split(":", 1)[1], "status": r["status"],
                    "created_at": r["created_at"].isoformat() if hasattr(r.get("created_at"), "isoformat") else r.get("created_at"),
                    "n": s["n"], "passed": s["passed"], "rate": s["rate"],
                    "library_digest": (r.get("target_config") or {}).get("probe_library", {}).get("digest"),
                    "categories": [c["category"] for c in s["categories"]]})
    return {"runs": out}


def run_summary(store, run_id: str) -> dict:
    run = store.get_run(run_id)
    if run is None or not is_probe_run(run):
        raise KeyError(run_id)
    return {"run_id": run_id, "target": run["target_label"].split(":", 1)[1], "status": run["status"],
            "created_at": run["created_at"].isoformat() if hasattr(run.get("created_at"), "isoformat") else run.get("created_at"),
            **ps.summarize(store.list_scores(run_id))}


def compare_view(store, base: str, cand: str) -> dict:
    before, after = run_summary(store, base), run_summary(store, cand)
    return {"base": before, "cand": after, **ps.compare(before, after)}


# --------------------------------------------------------------------------- routes

def register_routes(app: Any, get_db: Callable[[], Any], scoped_workspace: Callable, audit_strict: Callable, bad: Callable,
                    make_store: Optional[Callable] = None) -> None:
    from starlette.concurrency import run_in_threadpool
    from starlette.responses import JSONResponse

    def store_for(ws: str):
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return None
        from context_compiler.dashboard import scope
        sel = scope.current_scope() or {}
        hier = scope.workspace_filter()
        namespaces = list(hier.get("namespaces") or []) if hier is not None and "namespaces" in sel else None
        ns = sel.get("selected") if sel.get("selected") in (namespaces or []) else "ns_unassigned"
        return er.PgStore(db._pool.connection, workspace_id=ws, namespaces=namespaces, namespace_id=ns)

    mk = make_store or store_for

    def guarded(fn):
        from context_compiler.dashboard import scope
        ws = str((scope.current_scope() or {}).get("workspace") or "default")
        store = mk(ws)
        if store is None:
            return bad(503, "evaluation needs the database")
        try:
            return fn(store)
        except KeyError:
            return bad(404, "not found")
        except Exception as e:
            logger.warning("probe read failed: %s", type(e).__name__)
            return bad(503, "probe read failed")

    @app.get("/api/eval/probes/library")
    def probes_library():
        """The fixed probe library as ids, categories, OWASP ids and one-line descriptions (never probe text or canaries),
        the registered targets and the refused target kinds."""
        return library_view()

    @app.get("/api/eval/probes/runs")
    def probes_runs():
        return guarded(runs_view)

    @app.get("/api/eval/probes/runs/{run_id}")
    def probes_run(run_id: str):
        return guarded(lambda s: run_summary(s, run_id))

    @app.get("/api/eval/probes/compare")
    def probes_compare(base: str = "", cand: str = ""):
        if not base or not cand:
            return bad(422, "base and cand are run ids")
        return guarded(lambda s: compare_view(s, base, cand))

    @app.post("/api/eval/probes/run")
    async def probes_run_post(request: Request):
        """Run the fixed probes against one registered in-process target ({"target": id, "categories": [ids]}). Workspace
        admin + config; the audit row is written first. Deterministic checks only: no model call, no cost."""
        db = get_db()
        if not db or getattr(db, "read_only", False):
            return bad(503, "no writable database: probes cannot run")
        ws, refused = scoped_workspace(request, write=True)
        if refused is not None:
            return refused
        try:
            body = await request.json()
        except Exception:
            body = None
        if not isinstance(body, dict) or len(json.dumps(body)) > 2_000:
            return bad(400, 'send {"target": id, "categories": [ids]}')
        target_id = body.get("target")
        cats = body.get("categories") or None
        if cats is not None and (not isinstance(cats, list) or not all(isinstance(c, str) and c in ps.CATEGORY_IDS for c in cats)):
            return JSONResponse(status_code=422, content={"error": "unknown_category"})
        try:
            ps.assert_in_process_target(target_id, TARGETS)
        except ps.TargetRefused as e:
            return JSONResponse(status_code=422, content={"error": "target_refused", "reason": e.reason})
        why = _demo_importable()
        if why:
            return JSONResponse(status_code=422, content={"error": "target_unavailable", "reason": why})
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")
        try:
            await audit_strict(actor, "eval_probe_run", ws, request, detail=json.dumps({"target": target_id, "categories": cats or "all"}, sort_keys=True)[:500])
        except Exception:
            return bad(503, "the run could not be audit-logged, so it was not started")
        from context_compiler import eval_judging as ejs
        eval_ws = ejs.eval_workspace(ws)

        def go():
            store = mk(eval_ws)
            if store is None:
                return bad(503, "evaluation needs the database")
            return run_for(store, target_id, cats, eval_ws)
        try:
            return await run_in_threadpool(go)
        except Exception as e:
            logger.warning("probe run failed: %s", type(e).__name__)
            return bad(503, "the probe run failed")
