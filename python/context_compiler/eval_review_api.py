"""Routes of datasets and human review (evaluation v2, phase E3). Workspace scoped like `eval_api`.

* `POST /api/eval/datasets/from-traces`  (config)  sample recent runs into DRAFT goldens; the tier comes from the judging gate
* `POST /api/eval/export-traces`         (config)  recent runs as a DeepEval / Confident AI file (nothing stored); the gate is derived here
* `GET  /api/eval/simulate/schema`       (read)    the conversational metrics (Rust-checked list), your own route ids and the turn cap for the form; nothing is sent
* `GET  /api/eval/redteam/schema`        (read)    the red-team categories (Rust list), your own route ids and the limits for the form; nothing is sent
* `POST /api/eval/import-run`            (read)    summarise an uploaded DeepEval test run (counts and means only; nothing stored)
* `POST /api/eval/datasets/generate`     (config)  synthetic cases, engine `template` (free) or `judge_llm` (priced, capped, confirmed)
* `GET  /api/eval/review/options`        (read)    what the dialogs may offer: tier gate, price, cap, clients, agents
* `GET  /api/eval/review/queue`          (content) the three review modes
* `POST /api/eval/review/claim`          (content) claim or skip an item
* `POST /api/eval/review/assign`         (config)  reserve an item for a reviewer
* `POST /api/eval/review/goldens`        (write)   approve or reject draft items (audited first)
* `POST /api/eval/review/labels`         (content) one label with its reason (audited first); answers with the judge's side
* `PUT  /api/eval/datasets/{name}/review-settings` (config) the per-dataset double-label switch (audited first)
* `GET  /api/eval/review/calibration`    (read)    Rust's calibration plus confusion tables and inter-annotator agreement
* `GET  /api/eval/review/labels.csv`     (content) every label as CSV

Who may do what is the route table's permission; the privacy gates are the judging switch's (Rust). Audit rows carry ids and
counts, never text.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from context_compiler import eval_datasets as ed
from context_compiler import eval_judging as ejs
from context_compiler import eval_review as rv
from context_compiler import eval_runner as er
from context_compiler import eval_synth as syn
from context_compiler import eval_trace_datasets as td
from context_compiler.catalog_api import _bad, _principal_dict
from context_compiler.eval_api import _body, _workspace

logger = logging.getLogger("context_compiler.eval_review_api")

MAX_BODY = 64 * 1024
DEFAULT_SPEND_USD = 0.50


def register_routes(app: Any, get_db: Callable[[], Any], strict_audit: Callable, judging_inputs: Callable[[str], tuple],
                    reviewers: Callable[[], list], environ: Optional[dict] = None, judge_factory: Optional[Callable] = None) -> None:
    """`strict_audit(actor, action, resource_id, request, detail)` is awaited before a write and raises when the row cannot be written.
    `judging_inputs(settings_ws)` -> (privacy mode, content storage on or None, org ceiling). `reviewers()` -> accounts that may review."""
    env = os.environ if environ is None else environ
    ready = {"ok": False}

    def context():
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return None, None, "", _bad(503, "evaluation needs the database")
        if not ready["ok"]:
            if not hasattr(db, "_ensure_eval_schema"):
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

    def actor() -> str:
        return str(_principal_dict().get("sub") or "unknown")[:80]

    def settings_ws(ws: str) -> str:
        return "ws_default" if ws in ("", "default") else ws

    def values_of(db, ws: str, ceiling: str) -> dict:
        with db._pool.connection() as c:
            return ejs.values_of(ejs.resolve(ejs.load_row(c, settings_ws(ws))["settings"], env, ceiling))

    def guard(fn):
        try:
            return fn()
        except KeyError:
            return _bad(404, "not found")
        except rv.ReviewError as e:
            return JSONResponse({"error": e.code}, status_code=e.status)
        except td.TraceDatasetError as e:
            return JSONResponse({"error": e.code, "reasons": e.reasons}, status_code=e.status)
        except syn.SynthError as e:
            return JSONResponse({"error": e.code, "reasons": e.reasons}, status_code=e.status)
        except ed.DatasetError as e:
            return JSONResponse({"error": "dataset_invalid", "message": str(e), "errors": e.errors}, status_code=422)
        except er.LabelError as e:
            return _bad(422, str(e))
        except er.StoreError:
            return _bad(422, "invalid request")
        except Exception as e:
            logger.warning("eval review route failed: %s", type(e).__name__)
            return _bad(503, "evaluation read failed")

    async def audited(request: Request, action: str, resource: str, detail: dict):
        """None when the audit row was written, else the refusal. Nothing is changed before this returns None."""
        try:
            await strict_audit(actor(), action, resource[:200], request, json.dumps(detail, sort_keys=True)[:1800])
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")
        return None

    def hierarchy_of():
        from context_compiler.dashboard.scope import workspace_filter, current_scope
        return workspace_filter() if "namespaces" in (current_scope() or {}) else None

    # ---- options --------------------------------------------------------------------------------------------------

    @app.get("/api/eval/review/options")
    def options():
        db, store, ws, err = context()
        if err is not None:
            return err

        def go():
            mode, content_storage, ceiling = judging_inputs(settings_ws(ws))
            values = values_of(db, ws, ceiling)
            gate = td.tier_gate(values, mode, content_storage, ceiling, env)
            price = ejs._price_of(values)
            day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            try:
                with db._pool.connection() as c:
                    prod = ejs.spend_today(c, ejs.eval_workspace(settings_ws(ws)), day)
            except Exception:
                prod = None
            gen = syn.spent_today(store, day)
            cap = float(values.get("daily_cap_usd") or 0)
            clients, agents = [], []
            with db._pool.connection() as c:
                rows = c.execute("SELECT DISTINCT COALESCE(r.client, ''), COALESCE((SELECT max(e2.label) FROM cc_exec_events e2 WHERE e2.run_id = r.run_id "
                                 "AND e2.type = 'agent'), '') FROM cc_runs r WHERE r.started_at >= NOW() - INTERVAL '30 days' AND EXISTS "
                                 "(SELECT 1 FROM cc_exec_events e WHERE e.run_id = r.run_id AND e.workspace_id = %s) LIMIT 200",
                                 (td._ws_id(ws),)).fetchall()
            clients = sorted({r[0] for r in rows if r[0]})
            agents = sorted({r[1] for r in rows if r[1]})
            return {"workspace": ws, "privacy_mode": mode, "content_storage": content_storage,
                    "tiers": {"metadata": {"allowed": True}, "content": {"allowed": gate["content_tier"], "reasons": gate["reasons"], "mode": gate["mode"]}},
                    "generate": {"engines": {"template": {"allowed": True, "cost_usd": 0.0},
                                             "judge_llm": {"price_known": price is not None, "in_per_mtok": price[0] if price else None,
                                                           "out_per_mtok": price[1] if price else None, "model": values.get("judge_model"),
                                                           "provider": values.get("judge_provider"), "mode": gate["mode"],
                                                           "switch_allows_spend": gate["content_tier"],
                                                           "key": "set" if ejs.key_is_set(values, env) else "not set",
                                                           "key_error": ejs.key_refusal(values) or None}},
                                 "cap_usd_day": cap, "spent_today_usd": (prod or 0.0) + gen, "per_call_max": syn.MAX_PER_CALL,
                                 "per_dataset_max": syn.MAX_PER_DATASET, "default_spend_usd": DEFAULT_SPEND_USD},
                    "export_formats": list(ed.EXPORT_FORMATS), "import_formats": ["auto", *ed.FORMATS],
                    "limits": {"max_traces": td.MAX_N, "max_hours": td.MAX_HOURS}, "clients": clients, "agents": agents}
        return guard(go)

    # ---- datasets from traces -------------------------------------------------------------------------------------

    @app.post("/api/eval/datasets/from-traces")
    async def from_traces(request: Request):
        body, err = await _body(request, MAX_BODY)
        if err is not None:
            return err
        db, store, ws, err = context()
        if err is not None:
            return err
        tier = str(body.get("tier") or "metadata")
        name = str(body.get("name") or "").strip()
        try:
            n = int(body.get("n") or 50)
            hours = int(body.get("hours") or 168)
        except (TypeError, ValueError):
            return _bad(422, "n and hours are whole numbers")
        clients = [str(c)[:64] for c in (body.get("clients") or []) if isinstance(c, str)][:20]
        agent = str(body.get("agent") or "")[:200]
        failed_only = body.get("failed_only") is True
        if tier not in td.TIERS or not name or len(name) > 120:
            return _bad(422, "name and tier (metadata or content) are required")

        def pre():
            mode, content_storage, ceiling = judging_inputs(settings_ws(ws))
            values = values_of(db, ws, ceiling)
            gate = td.tier_gate(values, mode, content_storage, ceiling, env)
            if tier == "content" and not gate["content_tier"]:
                raise td.TraceDatasetError("content_tier_not_allowed", 403, gate["reasons"] or [f"the judging switch is {gate['mode']}"])
            return gate
        gate = guard(pre)
        if isinstance(gate, JSONResponse):
            return gate
        refused = await audited(request, "eval_dataset_from_traces", f"{ws}/{name}",
                                {"tier": tier, "n": max(1, min(n, td.MAX_N)), "hours": hours, "clients": clients, "agent": agent, "failed_only": failed_only})
        if refused is not None:
            return refused

        def go():
            from context_compiler import eval_traces as et
            limits = et.client_limits_from_profiles() if tier == "content" else None
            return td.build(db._pool.connection, store, ws, name=name, tier=tier, gate=gate, actor=actor(), hours=hours, n=n,
                            clients=clients or None, agent=agent, failed_only=failed_only, hierarchy=hierarchy_of(), client_limits=limits)
        return guard(go)

    # ---- export of traces for DeepEval / Confident AI, import of a DeepEval run --------------------------------------------------

    @app.post("/api/eval/export-traces")
    async def export_traces(request: Request):
        body, err = await _body(request, MAX_BODY)
        if err is not None:
            return err
        db, store, ws, err = context()
        if err is not None:
            return err
        fmt = str(body.get("format") or "")
        tier = str(body.get("tier") or "metadata")
        try:
            n = int(body.get("n") or 50)
            hours = int(body.get("hours") or 168)
        except (TypeError, ValueError):
            return _bad(422, "n and hours are whole numbers")
        clients = [str(c)[:64] for c in (body.get("clients") or []) if isinstance(c, str)][:20]
        agent = str(body.get("agent") or "")[:200]
        failed_only = body.get("failed_only") is True
        if fmt not in ed.EXPORT_FORMATS:
            return JSONResponse({"error": "format_invalid", "reasons": [f"format is one of {', '.join(ed.EXPORT_FORMATS)}"]}, status_code=422)
        if tier not in td.TIERS:
            return _bad(422, "tier is metadata or content")

        def pre():
            # The gate is the server's answer (judging switch, privacy mode, content storage, org ceiling): nothing in the body feeds it.
            mode, content_storage, ceiling = judging_inputs(settings_ws(ws))
            gate = td.tier_gate(values_of(db, ws, ceiling), mode, content_storage, ceiling, env)
            if tier == "content" and not gate["content_tier"]:
                raise td.TraceDatasetError("content_off", 403, gate["reasons"] or [f"the judging switch is {gate['mode']}"])
            return gate
        gate = guard(pre)
        if isinstance(gate, JSONResponse):
            return gate
        refused = await audited(request, "eval_export_traces", f"{ws}/{fmt}",
                                {"format": fmt, "tier": tier, "n": max(1, min(n, td.MAX_N)), "hours": max(1, min(hours, td.MAX_HOURS)), "clients": clients, "agent": agent,
                                 "failed_only": failed_only})
        if refused is not None:
            return refused

        def go():
            import tempfile
            from pathlib import Path
            from context_compiler import eval_interop as ei
            from context_compiler import eval_traces as et
            limits = et.client_limits_from_profiles() if tier == "content" else None
            suffix = ".json" if fmt in ("deepeval", "confident", "deepeval_conversational") else ".jsonl"
            with tempfile.TemporaryDirectory() as d:
                p = ei.export_traces(db._pool.connection, None, ws, fmt=fmt, tier=tier, hours=hours, n=n, path=Path(d) / f"export{suffix}", gate=gate,
                                     actor=actor(), clients=clients or None, agent=agent, failed_only=failed_only, hierarchy=hierarchy_of(),
                                     client_limits=limits)
                data = p.read_bytes()
            return Response(data, media_type="application/json" if suffix == ".json" else "application/x-ndjson",
                            headers={"Content-Disposition": f'attachment; filename="aq-traces-{fmt}-{tier}{suffix}"', "Cache-Control": "no-store"})
        return guard(go)

    @app.get("/api/eval/redteam/schema")
    async def redteam_schema():
        from context_compiler import eval_redteam as rt
        return {"categories": rt.categories(), "routes": rt.route_names(), "max_per_category": rt.MAX_PER_CATEGORY,
                "paid": True, "run": "agentqila eval redteam --route NAME --categories ... --per-category N --seed S --max-cost-usd X --price-in P --price-out Q --model M"}

    @app.get("/api/eval/simulate/schema")
    async def simulate_schema():
        from context_compiler import eval_simulate as sm
        return sm.schema()

    @app.post("/api/eval/import-run")
    async def import_run(request: Request):
        from context_compiler import eval_interop as ei
        body, err = await _body(request, ei.MAX_FILE_BYTES)
        if err is not None:
            return err
        try:
            return ei.summarise_deepeval_run(body)
        except (ValueError, RuntimeError) as e:
            code = str(e).split(":", 1)[0].strip()
            return JSONResponse({"error": code if code.isidentifier() else "invalid_run"}, status_code=422)  # a code only: never parser text
        except Exception as e:
            logger.warning("deepeval run import failed: %s", type(e).__name__)
            return _bad(503, "the run could not be read")

    # ---- synthetic generation -------------------------------------------------------------------------------------

    @app.post("/api/eval/datasets/generate")
    async def generate(request: Request):
        body, err = await _body(request, MAX_BODY)
        if err is not None:
            return err
        db, store, ws, err = context()
        if err is not None:
            return err
        engine = str(body.get("engine") or "template")
        name = str(body.get("name") or "").strip()
        try:
            n = int(body.get("n") or 10)
            seed = int(body.get("seed") if body.get("seed") is not None else 1)
        except (TypeError, ValueError):
            return _bad(422, "n and seed are whole numbers")
        preview = body.get("preview") is True
        spend = body.get("spend") if isinstance(body.get("spend"), dict) else {}
        if engine not in syn.ENGINES or not name or not 1 <= n <= syn.MAX_PER_CALL:
            return _bad(422, f"name, engine (template or judge_llm) and n (1 to {syn.MAX_PER_CALL}) are required")

        def pre():
            target = syn.clean_target(body.get("target"))
            if engine == "template":
                return {"target": target, "judge": None, "cap": 0.0, "estimate": {"calls": 0, "estimate_usd": 0.0}, "model": ""}
            mode, content_storage, ceiling = judging_inputs(settings_ws(ws))
            values = values_of(db, ws, ceiling)
            gate = td.tier_gate(values, mode, content_storage, ceiling, env)
            reasons = []
            if mode == "sealed":
                reasons.append("Sealed privacy mode never sends text to a model")
            if ceiling == "off":
                reasons.append("the organisation ceiling for evaluation judging is off")
            price = ejs._price_of(values)
            if price is None:
                reasons.append("the price of the judge model is unknown: set it in Settings > Evaluation (a call without a price cannot be capped)")
            refused = ejs.key_refusal(values)
            if refused:  # the name itself is not allowed: say so with the code, not "is not set" (nothing was read)
                reasons.append(f"the environment variable {values.get('judge_key_env')} may not be used as the judge key ({refused})")
            elif not ejs.key_is_set(values, env):
                reasons.append(f"the environment variable {values.get('judge_key_env') or '(none named)'} is not set on the dashboard host")
            day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            with db._pool.connection() as c:
                prod = ejs.spend_today(c, ejs.eval_workspace(settings_ws(ws)), day)
            left = float(values.get("daily_cap_usd") or 0) - prod - syn.spent_today(store, day)
            confirmed = spend.get("confirm") is True
            try:
                asked = float(spend.get("max_usd") if spend.get("max_usd") is not None else DEFAULT_SPEND_USD)
            except (TypeError, ValueError):
                asked = DEFAULT_SPEND_USD
            if not gate["content_tier"] and not confirmed and not preview:
                reasons.append("the judging switch is not content, so this call needs your explicit spend confirmation")
            cap = max(0.0, min(asked, left))
            judge = None
            est = {"calls": 0, "estimate_usd": 0.0}
            if not reasons or preview:
                try:
                    judge = (judge_factory or ejs.build_judge)(values, env, privacy_mode=mode, max_tokens=syn.LLM_MAX_TOKENS)
                    est = syn.estimate(judge, target, n)
                    if est["estimate_usd"] > cap and not preview:
                        reasons.append(f"the most this could cost (${est['estimate_usd']:.4f}) is over the cap (${cap:.4f})")
                except ValueError as e:
                    reasons.append(str(e))
            return {"target": target, "judge": judge, "cap": cap, "estimate": est, "model": values.get("judge_model", ""), "reasons": reasons,
                    "switch_allows_spend": gate["content_tier"], "left": left, "provider": values.get("judge_provider", "")}
        ctx = guard(pre)
        if isinstance(ctx, JSONResponse):
            return ctx
        if engine == "judge_llm" and preview:
            return {"preview": True, "engine": engine, "n": n, "model": ctx["model"], "provider": ctx["provider"], "estimate": ctx["estimate"],
                    "cap_usd": ctx["cap"], "left_today_usd": ctx["left"], "switch_allows_spend": ctx["switch_allows_spend"],
                    "can_run": not ctx["reasons"] and ctx["estimate"]["estimate_usd"] <= ctx["cap"], "reasons": ctx["reasons"]}
        if engine == "template" and preview:
            return {"preview": True, "engine": engine, "n": n, "estimate": ctx["estimate"], "cap_usd": 0.0, "can_run": True, "reasons": []}
        if ctx.get("reasons"):
            return JSONResponse({"error": "generation_refused", "reasons": ctx["reasons"]}, status_code=403)
        refused = await audited(request, "eval_dataset_generate", f"{ws}/{name}",
                                {"engine": engine, "n": n, "seed": seed, "model": ctx["model"], "cap_usd": round(ctx["cap"], 6),
                                 "estimate_usd": round(ctx["estimate"]["estimate_usd"], 6), "tools": len(ctx["target"]["tools"]),
                                 "source_chars": len(ctx["target"]["source_text"])})
        if refused is not None:
            return refused
        return guard(lambda: syn.generate(store, name=name, target_raw=ctx["target"], engine=engine, n=n, seed=seed, actor=actor(), judge=ctx["judge"],
                                          model=ctx["model"], cap_usd=ctx["cap"]))

    # ---- review queue -----------------------------------------------------------------------------------------------

    @app.get("/api/eval/review/queue")
    def queue(mode: str = "golden", dataset: str = "", run_id: str = "", limit: int = 50):
        db, store, ws, err = context()
        if err is not None:
            return err

        def go():
            from context_compiler import privacy_mode
            me = actor()
            pm = privacy_mode.current_mode(ws)
            if pm == "sealed":
                return {"mode": mode, "queue": [], "items": [], "reason": "sealed", "progress": {"done": 0, "total": 0}}
            if mode == "golden":
                return rv.golden_queue(store, me, dataset=dataset, limit=limit)
            if mode == "label":
                runs = rv.labelable_runs(store)
                rid = run_id or (runs[0]["run_id"] if runs else "")
                if not rid:
                    return {"mode": "label", "queue": [], "runs": runs, "progress": {"done": 0, "total": 0}}
                return {**rv.label_queue(store, rid, me, privacy_mode=pm, limit=limit), "runs": runs}
            if mode == "disagreements":
                out = rv.disagreements(store, run_id=run_id, limit=limit)
                for it in out["items"][:50]:
                    try:
                        it["detail"] = rv.disagreement_detail(store, it["run_id"], it["item_id"], it["metric"], privacy_mode=pm)
                    except KeyError:
                        it["detail"] = None
                return out
            raise rv.ReviewError("mode_invalid", 422)
        return guard(go)

    @app.post("/api/eval/review/claim")
    async def claim_route(request: Request):
        body, err = await _body(request, MAX_BODY)
        if err is not None:
            return err
        db, store, ws, err = context()
        if err is not None:
            return err
        mode, target, action = str(body.get("mode") or ""), str(body.get("target") or ""), str(body.get("action") or "claim")

        def go():
            if mode == rv.GOLDEN:
                dataset = target.split("|", 1)[0]
                if store.get_dataset(dataset) is None:
                    raise KeyError(dataset)
                double = False
            else:
                run = store.get_run(target.split("|", 1)[0])
                if run is None:
                    raise KeyError(target)
                double = rv.double_label_on(store, run["dataset_name"])
            if action == "claim":
                return rv.claim(store, mode, target, actor(), double)
            if action == "skip":
                rv.skip(store, mode, target, actor(), str(body.get("reason") or ""))
                return {"ok": True, "skipped": target}
            raise rv.ReviewError("action_invalid", 422)
        return guard(go)

    @app.post("/api/eval/review/assign")
    async def assign_route(request: Request):
        body, err = await _body(request, MAX_BODY)
        if err is not None:
            return err
        db, store, ws, err = context()
        if err is not None:
            return err
        mode, target, assignee = str(body.get("mode") or ""), str(body.get("target") or ""), str(body.get("assignee") or "").strip()
        known = {r["username"] for r in reviewers()}
        if mode not in (rv.GOLDEN, rv.LABEL) or not target or (assignee and assignee not in known):
            return _bad(422, "mode, target and a reviewer from the list are required")
        refused = await audited(request, "eval_review_assign", f"{ws}/{mode}", {"mode": mode, "assignee": assignee})
        if refused is not None:
            return refused
        return guard(lambda: (rv.assign(store, mode, target, assignee, actor()), {"ok": True, "assignee": assignee})[1])

    @app.get("/api/eval/review/reviewers")
    def reviewers_route():
        return {"reviewers": [{"username": r["username"], "role": r.get("role", "")} for r in reviewers()]}

    @app.post("/api/eval/review/goldens")
    async def decide_route(request: Request):
        body, err = await _body(request, MAX_BODY)
        if err is not None:
            return err
        db, store, ws, err = context()
        if err is not None:
            return err
        dataset, decision = str(body.get("dataset") or ""), str(body.get("decision") or "")
        ids = [str(i) for i in (body.get("item_ids") or [])][:rv.MAX_BATCH]
        if not dataset or decision not in ("approved", "rejected") or not ids:
            return _bad(422, "dataset, item_ids and decision (approved or rejected) are required")
        refused = await audited(request, "eval_golden_" + decision, f"{ws}/{dataset}", {"items": len(ids), "first": ids[:5]})
        if refused is not None:
            return refused
        return guard(lambda: rv.decide(store, dataset, ids, decision, actor(), str(body.get("reason") or "")))

    @app.post("/api/eval/review/labels")
    async def label_route(request: Request):
        body, err = await _body(request, MAX_BODY)
        if err is not None:
            return err
        db, store, ws, err = context()
        if err is not None:
            return err
        run_id, item_id, metric = str(body.get("run_id") or ""), str(body.get("item_id") or ""), str(body.get("metric") or "")
        try:
            rv.clean_reason(body.get("reason"))
        except rv.ReviewError as e:
            return JSONResponse({"error": e.code}, status_code=e.status)
        refused = await audited(request, "eval_label_write", f"{ws}/{run_id}", {"item": item_id, "metric": metric})
        if refused is not None:
            return refused
        return guard(lambda: rv.submit_label(store, run_id, item_id, metric, body.get("label"), str(body.get("reason") or ""), actor()))

    @app.put("/api/eval/datasets/{name}/review-settings")
    async def review_settings(name: str, request: Request):
        body, err = await _body(request, 4096)
        if err is not None:
            return err
        db, store, ws, err = context()
        if err is not None:
            return err
        if not isinstance(body.get("double_label"), bool):
            return _bad(422, "double_label is true or false")
        refused = await audited(request, "eval_dataset_review_settings", f"{ws}/{name}", {"double_label": body["double_label"]})
        if refused is not None:
            return refused
        return guard(lambda: (rv.set_double_label(store, name, body["double_label"], actor()), {"ok": True, "double_label": body["double_label"]})[1])

    # ---- calibration ----------------------------------------------------------------------------------------------

    @app.get("/api/eval/review/calibration")
    def calibration_route():
        db, store, ws, err = context()
        if err is not None:
            return err
        return guard(lambda: rv.calibration_view(store))

    @app.get("/api/eval/review/labels.csv")
    def labels_csv(run_id: str = ""):
        db, store, ws, err = context()
        if err is not None:
            return err
        res = guard(lambda: rv.labels_csv(store, run_id))
        if isinstance(res, JSONResponse):
            return res
        return Response(res, media_type="text/csv", headers={"content-disposition": 'attachment; filename="eval-labels.csv"', "cache-control": "no-store"})
