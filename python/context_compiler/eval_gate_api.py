"""Routes of the regression gate (evaluation v2, E6): the pinned baseline and the gate verdict for the compare page.

    GET  /api/eval/baseline?dataset=D&target=T   the pinned baseline of a dataset (read)
    PUT  /api/eval/baseline                      {"dataset", "target", "run_id"} pins; run_id null clears (workspace admin + config;
                                                 the audit row is written first, and the pin is not changed when it cannot be)
    POST /api/eval/gate                          {"baseline": "pinned" | run id, "candidate": run id, "dataset", "target", "policy"}
                                                 the gate result, JSON; computed in Rust, read-only. `?format=markdown|junit` downloads text.

Every number and verdict comes from Rust through `eval_gate.evaluate`; this module scopes (workspace, namespaces), checks
and formats. Responses carry ids, metric names, numbers and codes: never prompt, output or judge reason text.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from context_compiler import eval_gate as eg
from context_compiler import eval_runner as er
from context_compiler.catalog_api import _bad

logger = logging.getLogger("context_compiler.eval_gate_api")
MAX_BODY = 64 * 1024


async def _json_body(request: Request):
    ctype = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        return None, _bad(415, "Content-Type must be application/json")
    raw = await request.body()
    if len(raw) > MAX_BODY:
        return None, _bad(413, "request body too large")
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        return None, _bad(400, "invalid JSON body")
    return (body, None) if isinstance(body, dict) else (None, _bad(400, "body must be a JSON object"))


def _store(get_db: Callable, workspace: str):
    """(store, error response). The same scoping as the other eval routes: workspace and visible namespaces."""
    from context_compiler.dashboard.scope import current_scope, workspace_filter
    db = get_db()
    if db is None or not hasattr(db, "_pool"):
        return None, _bad(503, "evaluation needs the database")
    selected = current_scope() or {}
    hierarchy = workspace_filter()
    namespaces = list(hierarchy.get("namespaces") or []) if hierarchy is not None and "namespaces" in selected else None
    return er.PgStore(db._pool.connection, workspace_id=workspace, namespaces=namespaces), None


def _name(v: Any, default: str = "") -> str:
    return v.strip() if isinstance(v, str) and v.strip() else default


def register_routes(app: Any, get_db: Callable, scoped_workspace: Callable, audit_write_strict: Callable) -> None:
    def ensure(db) -> None:
        if hasattr(db, "_ensure_eval_schema"):
            return
        with db._pool.connection() as c:
            er.ensure_schema(c)

    @app.get("/api/eval/baseline")
    def get_baseline(request: Request, dataset: str = "", target: str = eg.DEFAULT_TARGET):
        if not dataset:
            return _bad(422, "dataset is required")
        ws, refused = scoped_workspace(request)
        if refused is not None:
            return refused
        store, err = _store(get_db, ws)
        if err is not None:
            return err
        try:
            ensure(get_db())
            pin = eg.get_pin(store, dataset, target or eg.DEFAULT_TARGET)
        except eg.GateInputError:
            return _bad(422, "invalid request")
        except Exception as e:
            logger.warning("eval baseline read failed: %s", type(e).__name__)
            return _bad(503, "evaluation read failed")
        return {"dataset": dataset, "target": target or eg.DEFAULT_TARGET, "baseline": pin}

    @app.put("/api/eval/baseline")
    async def put_baseline(request: Request):
        body, err = await _json_body(request)
        if err is not None:
            return err
        ws, refused = scoped_workspace(request, write=True)
        if refused is not None:
            return refused
        dataset, target = _name(body.get("dataset")), _name(body.get("target"), eg.DEFAULT_TARGET)
        run_id = body.get("run_id")
        if not dataset or not (run_id is None or isinstance(run_id, str)):
            return _bad(422, "dataset and run_id (a run id, or null to clear) are required")
        store, err = _store(get_db, ws)
        if err is not None:
            return err
        db = get_db()
        if getattr(db, "read_only", False):
            return _bad(503, "no writable database: the baseline cannot be changed")

        def check():
            ensure(db)
            if run_id is None:
                return
            rec = store.get_run(run_id)
            if rec is None:
                raise KeyError(run_id)
            if rec["dataset_name"] != dataset:
                raise eg.GateInputError("that run is not a run of this dataset")
            if rec["status"] != "complete":
                raise eg.GateInputError("only a complete run can be a baseline")
        try:  # validate before auditing: a refused request leaves no audit row of a change that did not happen
            await run_in_threadpool(check)
        except KeyError:
            return _bad(404, "not found")
        except eg.GateInputError as e:
            return _bad(422, str(e))
        u = getattr(request.state, "user", None) or {}
        actor = str(u.get("sub") or "unknown")
        try:
            await audit_write_strict(actor, "evaluation_baseline_pin" if run_id else "evaluation_baseline_clear", ws, request,
                                     detail=json.dumps({"dataset": dataset[:200], "target": target[:200], "run_id": run_id}, sort_keys=True))
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")
        try:
            if run_id is None:
                await run_in_threadpool(lambda: eg.clear_pin(store, dataset, target))
                pin = None
            else:
                pin = await run_in_threadpool(lambda: eg.pin_run(store, dataset, run_id, target, actor))
        except eg.GateInputError as e:
            return _bad(422, str(e))
        except Exception as e:
            logger.warning("eval baseline write failed: %s", type(e).__name__)
            return _bad(503, "the baseline could not be saved")
        return {"dataset": dataset, "target": target, "baseline": pin}

    @app.post("/api/eval/gate")
    async def post_gate(request: Request, format: str = "json"):
        if format not in ("json", "markdown", "junit"):
            return _bad(422, "format is json, markdown or junit")
        body, err = await _json_body(request)
        if err is not None:
            return err
        ws, refused = scoped_workspace(request)
        if refused is not None:
            return refused
        store, err = _store(get_db, ws)
        if err is not None:
            return err
        baseline, candidate = _name(body.get("baseline"), "pinned"), _name(body.get("candidate"))
        dataset, target = _name(body.get("dataset")), _name(body.get("target"), eg.DEFAULT_TARGET)
        if not candidate:
            return _bad(422, "candidate is a run id")
        policy = body.get("policy")
        if policy is not None and not isinstance(policy, dict):
            return _bad(422, "policy must be an object")

        def go():
            ensure(get_db())
            pol = eg.policy_from_obj(policy)
            if baseline == "pinned":
                ds = dataset or (store.get_run(candidate) or {}).get("dataset_name", "")
                pin = eg.get_pin(store, ds, target) if ds else None
                if pin is None:
                    raise eg.GateInputError("no baseline is pinned for this dataset and target")
                base_side = eg.side_from_store(store, pin["run_id"])
            else:
                base_side = eg.side_from_store(store, baseline)
            return eg.evaluate(base_side, eg.side_from_store(store, candidate), pol)
        try:
            res = await run_in_threadpool(go)
        except eg.GateInputError as e:
            return _bad(422, str(e))
        except KeyError:
            return _bad(404, "not found")
        except Exception as e:
            logger.warning("eval gate failed: %s", type(e).__name__)
            return _bad(503, "evaluation read failed")
        if format == "markdown":
            return Response(eg.markdown(res), media_type="text/markdown; charset=utf-8",
                            headers={"content-disposition": 'attachment; filename="eval-gate.md"'})
        if format == "junit":
            return Response(eg.junit_xml(res), media_type="application/xml",
                            headers={"content-disposition": 'attachment; filename="eval-gate.xml"'})
        return JSONResponse(res)
