"""Routes of the compression-quality A/B harness (results, the 'Run a quality check' form, the blind review queue and
the harness budget line on the A/B Tests and A/B Compare pages). Read routes return what quality_ab computes (Rust
maths); nothing here decides a verdict.

A real run (a live model) starts only from POST /api/quality-ab/runs, needs the explicit harness key
(CC_QUALITY_ANTHROPIC_KEY) and is cut to the per-run and monthly caps by the Rust `budget` op before any call is made.
The offline stub run is flagged a test run and hidden from the real view by default."""
from __future__ import annotations

import json
import logging
from typing import Any, Callable

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import quality_ab as qa
from context_compiler.catalog_api import _bad, _json_body

logger = logging.getLogger("context_compiler.quality_ab_api")


def make_providers(family: str, judge: bool):
    """(model, judge) for a real run; a seam so tests never build a network provider."""
    return qa.providers_from_env(family, judge)


def spawn(fn: Callable) -> None:
    """Run a started run in the background; a seam so tests can run it inline."""
    qa._spawn(fn)


def golden_info() -> dict:
    from context_compiler import quality_goldens as g
    try:
        d = json.loads(g.GOLDEN_FILE.read_text(encoding="utf-8"))
        return {"name": d["name"], "count": d["count"], "synthetic": True, "label": d["label"], "kinds": d["kinds"]}
    except (OSError, KeyError, ValueError):
        return {"name": g.SET_NAME, "count": 0, "synthetic": True, "label": g.LABEL, "kinds": []}


def register_routes(app: Any, get_db: Callable) -> None:
    ready: dict = {"ok": False}

    def store():
        db = get_db()
        if db is None:
            return None
        seam = getattr(db, "quality_ab_store", None)  # a database object may hand over a ready store (tests)
        if seam is not None:
            return seam()
        if not hasattr(db, "quality_ab_connection"):
            return None
        if not ready["ok"]:
            with db.quality_ab_connection() as c:
                qa.ensure_schema(c)
            ready["ok"] = True
        return qa.PgStore(db.quality_ab_connection)

    def unavailable():
        return _bad(503, "quality harness needs the database")

    @app.get("/api/quality-ab/runs")
    async def list_runs(include_test: bool = False):
        def work():
            s = store()
            return None if s is None else s.list_runs(include_test)
        runs = await run_in_threadpool(work)
        return unavailable() if runs is None else {"runs": runs, "include_test": include_test}

    @app.post("/api/quality-ab/runs")
    async def start_quality_run(request: Request):
        body, err = await _json_body(request)
        if err is not None:
            return err
        spec = {"levels": body.get("levels") if isinstance(body.get("levels"), list) else [],
                "family": str(body.get("family", "")), "judge": body.get("judge") is True}
        try:
            spec["k"] = int(body.get("k", 3))
            spec["spend_cap_usd"] = float(body.get("spend_cap_usd", 0))
        except (TypeError, ValueError):
            return _bad(400, "samples and spend cap must be numbers")

        def work():
            s = store()
            if s is None:
                return None
            if spec["family"] != "stub":
                opts = qa.run_options()
                fam = next((f for f in opts["families"] if f["id"] == spec["family"]), None)
                if not opts["key_present"]:
                    raise ValueError("no harness key is set on the server (CC_QUALITY_ANTHROPIC_KEY): a real check cannot start")
                if fam is None or not fam["available"]:
                    raise ValueError("that model family is not configured on the server")
                if spec["judge"] and not fam["judge_available"]:
                    raise ValueError("the judge needs the other Claude tier configured as well")
            tasks = qa.golden_tasks("file")
            for g in tasks:
                s.add_golden(g)
            return qa.launch_run(s, tasks, spec, providers=lambda f, j, env: make_providers(f, j), spawn=lambda fn: spawn(fn))
        try:
            rid = await run_in_threadpool(work)
        except (ValueError, qa.GoldenRefused) as e:  # includes BudgetBlocked
            return _bad(400, str(e))
        if rid is None:
            return unavailable()
        return {"run_id": rid, "is_test": spec["family"] == "stub"}

    @app.get("/api/quality-ab/options")
    async def options():
        return {**qa.run_options(), "golden_set": golden_info()}

    @app.get("/api/quality-ab/budget")
    async def budget():
        s = await run_in_threadpool(store)
        return unavailable() if s is None else await run_in_threadpool(qa.budget_line, s)

    @app.get("/api/quality-ab/runs/{run_id}")
    async def get_run(run_id: str):
        def work():
            s = store()
            if s is None:
                return None
            if s.get_run(run_id) is None:
                return {}
            rep = qa.run_report(s, run_id)
            rep["cbe_correlation"] = qa.cbe_correlation(s, run_id)
            return rep
        rep = await run_in_threadpool(work)
        if rep is None:
            return unavailable()
        return rep or _bad(404, "run not found")

    @app.get("/api/quality-ab/agreement")
    async def agreement():
        s = await run_in_threadpool(store)
        return unavailable() if s is None else await run_in_threadpool(qa.agreement_report, s, None)

    @app.get("/api/quality-ab/review-queue")
    async def queue(run_id: str):
        s = await run_in_threadpool(store)
        return unavailable() if s is None else {"queue": await run_in_threadpool(qa.review_queue, s, run_id)}

    @app.post("/api/quality-ab/labels")
    async def label(request: Request):
        body, err = await _json_body(request)
        if err is not None:
            return err
        pair, ab = str(body.get("pair_id", "")), str(body.get("label", ""))
        if ab not in ("A", "B", "same") or pair.count("|") != 3:
            return _bad(400, "label must be A, B or same, for a pair from the review queue")
        s = await run_in_threadpool(store)
        if s is None:
            return unavailable()
        try:
            await run_in_threadpool(qa.add_human_label, s, pair, ab, str(body.get("labeller") or "owner")[:80])
        except KeyError:
            return _bad(404, "pair not found")
        return {"ok": True}

    @app.post("/api/quality-ab/offline-run")
    async def offline_run():
        s = await run_in_threadpool(store)
        if s is None:
            return unavailable()
        rid = await run_in_threadpool(qa.run_offline, s, k=2, n_tasks=12, judge=True)
        return {"run_id": rid, "is_test": True}
