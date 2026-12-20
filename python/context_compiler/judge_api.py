"""Routes of judges, rules, metric collections and the judge execution log (design 2026-11-21, section 7).

Workspace scoped. Reads need the viewer permission of the workspace; writes need workspace admin (an org or department
scoped object needs an org admin, D24) and are audited BEFORE they are applied. Rust validates every body
(`judge_store`, `judge_engine`); this module only moves rows and formats answers. With the `judges_rules` flag off every
route answers 404 `judges_disabled`: the feature is inert. No route makes a model call except the judge test and a
collection apply, and those go through the same spend gate and content gate as a rule (`judge_engine.judge_items`).
"""
from __future__ import annotations

import csv
import io
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from context_compiler import eval_judging as ejs
from context_compiler import judge_engine as je
from context_compiler import judge_store as js
from context_compiler import judge_config_store as cs
from context_compiler.catalog_api import _bad
from context_compiler.dashboard import permissions

logger = logging.getLogger("context_compiler.judge_api")
MAX_BODY = 64_000
MAX_TEST_ITEMS = 50
MAX_PAGE = 200
ORG_SCOPES = ("org", "department")


def register_routes(app: Any, get_db: Callable[[], Any], audit_strict: Callable, scoped_workspace: Callable, inputs: Callable[[str], tuple],
                    engine: Callable[[], Any] = lambda: None, client_factory: Optional[Callable] = None) -> None:
    """`inputs(ws)` -> (privacy mode, content storage or None, org ceiling); `engine()` -> the running JudgeEngine or None;
    `client_factory` builds the judge client for a test or an apply (tests pass the stub; the default is the one live path)."""

    _seeded: list = []

    def _gate(request: Request, write: bool = False):
        """(ws, db, user, None) or (None, None, None, response)."""
        if not je.flag_on():
            return None, None, None, JSONResponse({"error": "judges_disabled"}, status_code=404)
        ws, refused = scoped_workspace(request, write=write)
        if refused is not None:
            return None, None, None, refused
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return None, None, None, _bad(503, "judges need the database")
        if write and getattr(db, "read_only", False):
            return None, None, None, _bad(503, "no writable database")
        if not _seeded:  # the built-in judges are seeded the first time the feature is used, never while it is off
            try:
                with (getattr(db, "_system_connection", None) or db._pool.connection)() as c:
                    js.seed_builtins(c)
                    c.commit()
                _seeded.append(1)
            except Exception as e:
                logger.warning("built-in judges could not be seeded: %s", type(e).__name__)
        u = getattr(request.state, "user", None) or {}
        return ws, db, u, None

    def _viewer(conn: Any, ws: str) -> dict:
        org = dept = ""
        try:
            r = conn.execute("SELECT org_id FROM cc_workspaces WHERE workspace_id = %s", (ws,)).fetchone()
            org = r[0] if r else ""
            d = conn.execute("SELECT department_id FROM cc_workspace_departments WHERE workspace_id = %s", (ws,)).fetchone()
            dept = d[0] if d else ""
        except Exception:
            conn.rollback()
        return {"org_id": org, "workspace_id": ws, "department_ids": [dept] if dept else [], "application_id": "", "agent": ""}

    def _scope_args(body: dict, viewer: dict, ws: str, user: dict) -> dict:
        kind = body.get("scope_kind", "workspace")
        if kind in ORG_SCOPES and not permissions.org_admin(str((user or {}).get("role") or "")):  # the Rust registry says who is an org admin
            raise js.JudgeError("org_admin_required", 403, message="an org or department scoped judge, rule or collection is created by an org admin")
        scope_id = {"org": viewer["org_id"], "department": (viewer["department_ids"] or [""])[0], "workspace": ws}.get(kind, str(body.get("scope_id", "")))
        if kind in ("application", "agent") and not scope_id:
            raise js.JudgeError("bad_scope", 422, message="name the application or agent")
        return {"scope_kind": kind, "scope_id": scope_id, "org_id": viewer["org_id"], "workspace_id": None if kind in ORG_SCOPES else ws}

    async def _body(request: Request) -> Any:
        try:
            raw = await request.body()
            if len(raw) > MAX_BODY:
                return None
            d = json.loads(raw or b"{}")
            return d if isinstance(d, dict) else None
        except Exception:
            return None

    def _err(e: js.JudgeError) -> JSONResponse:
        return JSONResponse({"error": e.code, "message": str(e), "errors": e.errors}, status_code=e.status)

    def _authorize(c: Any, ws: str, user: dict, action: str, resource: str) -> None:
        """Who may touch an EXISTING object (the workspace admin gate already ran). It must be visible in this workspace; changing
        it needs workspace admin of the workspace that owns it, or an org admin when it sits at org or department scope; a
        built-in judge is never changed. A call that only uses an object (test, apply, fork) needs it visible."""
        if not resource or action in ("judge_create", "judge_rule_create", "judge_collection_create", "judge_execution_retry"):
            return
        if action.startswith("judge_rule"):
            obj = js.get_rule(c, resource)
        elif action.startswith("judge_collection"):
            obj = js.get_collection(c, resource)
        else:
            obj = js.get_judge(c, resource)
        if obj is None or not js.op("scope_visible", {"object": obj, "viewer": _viewer(c, ws)})["visible"]:
            raise js.JudgeError("not_found", 404)
        if action in ("judge_test", "judge_fork", "judge_collection_apply"):
            return  # uses it, does not change it (the spend gate and the content gate still apply)
        if obj.get("scope_kind") == "system":
            raise js.JudgeError("read_only", 409, message="built-in judges are read-only: fork one")
        if obj.get("scope_kind") in ORG_SCOPES:  # shared by many workspaces: a workspace admin may use it, only an org admin changes it
            if not permissions.org_admin(str((user or {}).get("role") or "")):
                raise js.JudgeError("org_admin_required", 403, message="an org or department scoped object can only be changed by an org admin")
        elif obj.get("workspace_id") != ws:
            raise js.JudgeError("not_found", 404)

    async def _write(request: Request, action: str, resource: str, fn: Callable, *, needs_body: bool = True,
                     detail_fn: Optional[Callable] = None, skip_authorize: bool = False):
        """`detail_fn(body, user, ws, db)` (async) builds the audit detail; without it the body's scalar fields are logged. Judge
        content (`body`, `items`, `document`) is never in an audit row: configuration changes carry hashes from Rust."""
        ws, db, user, refused = _gate(request, write=True)
        if refused is not None:
            return refused
        body = await _body(request) if needs_body else {}
        if body is None:
            return _bad(400, "send a JSON object (at most 64 kB)")
        actor = str(user.get("sub") or "unknown")
        try:
            if detail_fn is not None:
                detail = (await detail_fn(body, user, ws, db))[:1500]
            else:
                detail = json.dumps({k: v for k, v in body.items() if k not in ("body", "items", "document")}, default=str)[:1500]
            await audit_strict(actor, action, resource or ws, request, detail=detail)
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")

        def go():
            with db._pool.connection() as c:
                try:
                    if not skip_authorize:
                        _authorize(c, ws, user, action, resource)
                    out = fn(c, ws, body, actor, user)
                    c.commit()
                    return out
                except Exception:
                    c.rollback()
                    raise
        try:
            return await run_in_threadpool(go)
        except js.JudgeError as e:
            return _err(e)
        except Exception as e:
            logger.warning("%s failed: %s", action, type(e).__name__)
            return _bad(503, "the change could not be saved")

    def _read(request: Request, fn: Callable):
        ws, db, user, refused = _gate(request)
        if refused is not None:
            return refused
        try:
            with db._pool.connection() as c:
                out = fn(c, ws, user)
                c.rollback()
                return out
        except js.JudgeError as e:
            return _err(e)
        except Exception as e:
            logger.warning("judges read failed: %s", type(e).__name__)
            return _bad(503, "judges could not be read")

    # ------------------------------------------------------------------------------------------------ schema and status

    @app.get("/api/judges/schema")
    def get_schema(request: Request):
        return _read(request, lambda c, ws, u: {**js.schema(), "kill_switch": je.kill_on(), "workspace_cap_usd": je.workspace_cap_usd(),
                                                "can_write": scoped_workspace(request, write=True)[1] is None, "workspace": ws,
                                                "judging_mode": _mode(c, ws)})

    def _mode(c: Any, ws: str) -> str:
        """The evaluation-judging mode in force for the workspace (off, metadata or content), as Rust resolves it."""
        try:
            return _judging_effective(c, ws)[0]["mode"]
        except Exception:
            c.rollback()
            return "unknown"

    def _judging_effective(c: Any, ws: str) -> dict:
        mode, store, ceiling = inputs(ws)
        row = ejs.load_row(c, ws)
        jv = ejs.values_of(ejs.resolve(row["settings"], je._env(), ceiling))
        return json.loads(je._core.eval_judging_effective(json.dumps(jv), json.dumps(ejs.context(mode, store, ceiling, jv, je._env())))), jv

    # ------------------------------------------------------------------------------------------------ judges

    @app.get("/api/judges")
    def list_judges(request: Request, status: str = ""):
        def f(c, ws, u):
            judges = js.list_judges(c, _viewer(c, ws), status)
            since = datetime.now(timezone.utc) - timedelta(days=7)
            spend = dict(c.execute("SELECT judge_id, COALESCE(SUM(cost_usd), 0) FROM cc_judge_executions WHERE workspace_id = %s AND created_at >= %s GROUP BY judge_id", (ws, since)).fetchall())
            ews = ejs.eval_workspace(ws)
            labels: dict = {}
            for m, rv, jm, kind, jl, hl in c.execute("SELECT metric, rubric_version, judge_model, kind, judge_label, human_label FROM cc_eval_labels WHERE workspace_id = %s", (ews,)).fetchall():
                labels.setdefault((m, int(rv)), []).append({"metric": m, "rubric_version": rv, "judge_model": jm, "kind": kind, "judge": jl, "human": hl})
            out = []
            for j in judges:
                rows = labels.get((j["slug"], int(j["latest_version"])), [])
                cal = json.loads(je._core.eval_op("calibration", json.dumps({"rows": rows})))["groups"] if rows else []
                chip = cal[0]["status"] if cal else "uncalibrated"  # a new version always starts uncalibrated
                out.append({**j, "versions": js.list_versions(c, j["judge_id"])[:1], "spend_7d_usd": round(float(spend.get(j["judge_id"], 0.0)), 6),
                            "calibration": {"status": chip, "labels": len(rows), "kappa": cal[0]["kappa"] if cal else None}})
            return {"judges": out}
        return _read(request, f)

    @app.get("/api/judges/{judge_id}")
    def get_judge(request: Request, judge_id: str):
        def f(c, ws, u):
            j = js.get_judge(c, judge_id)
            if j is None or not js.op("scope_visible", {"object": j, "viewer": _viewer(c, ws)})["visible"]:
                raise js.JudgeError("not_found", 404)
            used = js.rules_using_judge(c, judge_id)
            return {"judge": j, "versions": js.list_versions(c, judge_id), "used_by": used,
                    "latest": js.get_version(c, judge_id, int(j["latest_version"]))}
        return _read(request, f)

    @app.post("/api/judges")
    async def create_judge(request: Request):
        def f(c, ws, b, actor, user):
            v = _viewer(c, ws)
            sc = _scope_args(b, v, ws, user)
            return {"judge": js.create_judge(c, name=str(b.get("name", "")).strip(), slug=str(b.get("slug", "")).strip(), description=str(b.get("description", ""))[:500],
                                             owner=str(b.get("owner") or actor), body=b.get("body") or {}, actor=actor, policy=cs.effective_policy(c, ws, v["org_id"]), **sc)}

        async def detail(body, user, ws, db):
            after = await run_in_threadpool(lambda: js.scrub_body(body.get("body") or {}))
            return json.dumps(js.op("audit_event", {"action": "judge_create", "scope_kind": body.get("scope_kind", "workspace"), "scope_id": ws,
                                                    "actor": str(user.get("sub") or ""), "after": after, "stage_after": "draft"}))
        return await _write(request, "judge_create", "", f, detail_fn=detail)

    @app.patch("/api/judges/{judge_id}")
    async def patch_judge(request: Request, judge_id: str):
        return await _write(request, "judge_update", judge_id, lambda c, ws, b, actor, u: {"judge": js.patch_judge(c, judge_id, int(b.get("rev", -1)), b)})

    @app.post("/api/judges/{judge_id}/versions")
    async def new_version(request: Request, judge_id: str):
        return await _write(request, "judge_version_create", judge_id, lambda c, ws, b, actor, u: {"version": js.new_draft(c, judge_id, int(b.get("from_version", 1)), actor)})

    @app.patch("/api/judges/{judge_id}/versions/{version}")
    async def edit_version(request: Request, judge_id: str, version: int):
        async def detail(body, user, ws, db):
            def build():
                with db._pool.connection() as c:
                    try:
                        cur = js.get_version(c, judge_id, version)
                    finally:
                        c.rollback()
                return js.op("audit_event", {"action": "judge_version_edit", "judge_id": judge_id, "version": version, "scope_id": ws, "actor": str(user.get("sub") or ""),
                                             "before": (cur or {}).get("body"), "after": js.scrub_body(body.get("body") or {}), "stage_before": (cur or {}).get("stage", "")})
            return json.dumps(await run_in_threadpool(build))
        return await _write(request, "judge_version_edit", judge_id, lambda c, ws, b, actor, u: {"version": js.update_draft(
            c, judge_id, version, b.get("body") or {}, actor, cs.effective_policy(c, ws, _viewer(c, ws)["org_id"]))}, detail_fn=detail)

    @app.post("/api/judges/{judge_id}/versions/{version}/publish")
    async def publish_version(request: Request, judge_id: str, version: int):
        return await _write(request, "judge_version_publish", judge_id, lambda c, ws, b, actor, u: {"version": js.publish(
            c, judge_id, version, actor, cs.effective_policy(c, ws, _viewer(c, ws)["org_id"]), permissions.allowed(str((u or {}).get("role") or ""), "judges.approve"))})

    @app.post("/api/judges/{judge_id}/fork")
    async def fork_judge(request: Request, judge_id: str):
        def f(c, ws, b, actor, user):
            v = _viewer(c, ws)
            sc = _scope_args(b, v, ws, user)
            return {"judge": js.fork(c, judge_id, slug=str(b.get("slug", "")).strip(), name=str(b.get("name", "")).strip(), owner=str(b.get("owner") or actor), actor=actor,
                                     policy=cs.effective_policy(c, ws, v["org_id"]), **sc)}
        return await _write(request, "judge_fork", judge_id, f)

    @app.post("/api/judges/{judge_id}/versions/{version}/test")
    async def test_version(request: Request, judge_id: str, version: int):
        """Judge up to 50 supplied items ({item_id, input, response, context?}) with this version. Executions are recorded
        with trigger `test`; the content gate and every spend cap apply; the answer is values and costs, never text."""
        def f(c, ws, b, actor, user):
            items = b.get("items")
            saved = None
            if b.get("set_id"):  # a saved test set instead of pasted items
                saved = cs.get_test_set(c, ws, str(b["set_id"]))
                if saved is None:
                    raise js.JudgeError("not_found", 404)
                items = saved["items"]
            if not isinstance(items, list) or not items or len(items) > MAX_TEST_ITEMS:
                raise js.JudgeError("bad_items", 422, message=f"send 1 to {MAX_TEST_ITEMS} items")
            eff, jv = _judging_effective(c, ws)
            mode, store, _ceil = inputs(ws)
            ctx = je.apply_role_model(c, je.EngineContext(ws, _viewer(c, ws)["org_id"], "", mode or "standard", store, eff["mode"], jv, je._env(), {}, je.kill_on(), je.workspace_cap_usd(), live=lambda: (je.flag_on(), je.kill_on())))
            factory = client_factory or je.default_client_factory
            c.commit()
            res = je.judge_items(lambda: db_conn(), ctx, judge_id, version, items, factory, None, trigger="test")
            out = {"results": res, "cost_usd": round(sum(float(r.get("cost") or 0) for r in res), 6), "judging": {"mode": eff["mode"], "reasons": eff.get("reasons", [])}}
            if saved is not None:  # agreement with the human labels of the set, computed by Rust
                with db_conn() as qc:
                    vb = js.get_version(qc, judge_id, version)
                    qc.rollback()
                thr = js.op("effective", {"body": (vb or {}).get("body", {})})["pass_threshold"]
                out["quality"] = cs.quality_of(res, items, float(thr))
            return out
        db_conn = lambda: get_db()._pool.connection()  # noqa: E731
        return await _write(request, "judge_test", judge_id, f)

    @app.get("/api/judges/{judge_id}/calibration")
    def calibration(request: Request, judge_id: str, version: int = 0):
        """Agreement of one judge version with human labels (labels are keyed by metric = slug and rubric version = judge version)."""
        def f(c, ws, u):
            j = js.get_judge(c, judge_id)
            if j is None:
                raise js.JudgeError("not_found", 404)
            ews = ejs.eval_workspace(ws)
            q = "SELECT metric, rubric_version, judge_model, kind, judge_label, human_label FROM cc_eval_labels WHERE workspace_id = %s AND metric = %s"
            args: list = [ews, j["slug"]]
            if version:
                q += " AND rubric_version = %s"
                args.append(version)
            rows = [{"metric": r[0], "rubric_version": r[1], "judge_model": r[2], "kind": r[3], "judge": r[4], "human": r[5]} for r in c.execute(q, tuple(args)).fetchall()]
            from context_compiler import _core
            out = json.loads(_core.eval_op("calibration", json.dumps({"rows": rows})))
            return {"judge_id": judge_id, "groups": out["groups"], "min_labels": out["min_labels"], "kappa_bar": out["kappa_bar"]}
        return _read(request, f)

    # ------------------------------------------------------------------------------------------------ rules

    def _est_cost_per_call(c: Any, rule: dict) -> Optional[float]:
        if rule.get("target_kind") == "judge":
            v = js.get_version(c, rule.get("target_id", ""), int(rule.get("target_version") or 0))
            bodies = [v["body"]] if v else []
        else:
            try:
                ids = [j for j in js.expand_collection(c, rule.get("target_id", ""), int(rule.get("target_version") or 0))["judges"]]
            except js.JudgeError:
                ids = []
            bodies = [js.get_version(c, j["judge_id"], int(j["version"]))["body"] for j in ids]  # type: ignore[index]
        total = 0.0
        for b in bodies:
            e = js.op("estimate", {"prompt_chars": len(b["prompt"]) + 3000, "max_tokens": je.MAX_TOKENS, "price_in_per_mtok": b.get("price_in_per_mtok", 1.0 if b.get("provider") == "stub" else None),
                                   "price_out_per_mtok": b.get("price_out_per_mtok", 1.0 if b.get("provider") == "stub" else None)})
            if not e["known"]:
                return None
            total += float(e["usd"])
        return total if bodies else None

    @app.get("/api/judge-rules")
    def list_rules(request: Request):
        def f(c, ws, u):
            rules = js.list_rules(c, _viewer(c, ws))
            day = je.utc_day(datetime.now(timezone.utc))
            for r in rules:
                s, rs = je._spent(c, ws, day, r["rule_id"])
                st = r.get("state") or {}
                r["today_spend_usd"], r["today_reserved_usd"] = round(s, 6), round(rs, 6)
                r["status"] = f"paused: {st['paused_reason']}" if st.get("paused_reason") else ("on" if r["enabled"] else "off")
            return {"rules": rules}
        return _read(request, f)

    @app.get("/api/judge-rules/{rule_id}")
    def get_rule(request: Request, rule_id: str):
        def f(c, ws, u):
            r = js.get_rule(c, rule_id)
            if r is None or not js.op("scope_visible", {"object": r, "viewer": _viewer(c, ws)})["visible"]:
                raise js.JudgeError("not_found", 404)
            return {"rule": r}
        return _read(request, f)

    def _rule_scope(b: dict, c: Any, ws: str, user: dict) -> dict:
        return _scope_args(b, _viewer(c, ws), ws, user)

    @app.post("/api/judge-rules/preview")
    async def preview(request: Request):
        """What a rule would do, with no model call and no row written: eligible runs in the last 7 days, judged per day and
        the expected spend per day against the cap."""
        ws, db, user, refused = _gate(request)
        if refused is not None:
            return refused
        b = await _body(request)
        if b is None:
            return _bad(400, "send a JSON object")

        def go():
            with db._pool.connection() as c:
                f = b.get("filters") or {}
                clauses, args = ["r.ended_at > %s"], [datetime.now(timezone.utc) - timedelta(days=7)]
                if f.get("agents"):
                    clauses.append("COALESCE(r.agent_name,'') = ANY(%s)")
                    args.append(list(f["agents"]))
                if f.get("models"):
                    clauses.append("r.model = ANY(%s)")
                    args.append(list(f["models"]))
                if f.get("tags"):
                    clauses.append("r.tags && %s::text[]")
                    args.append(list(f["tags"]))
                n = c.execute("SELECT COUNT(*) FROM cc_runs r WHERE " + " AND ".join(clauses) + " AND " +
                              "COALESCE((SELECT w.workspace_id FROM cc_run_workspaces w WHERE w.run_id = r.run_id), 'ws_default') = %s", (*args, ws)).fetchone()[0]
                per_call = _est_cost_per_call(c, b)
                c.rollback()
            errs = js.op("validate_rule", {"rule": {**b, "name": b.get("name") or "preview", "scope_kind": b.get("scope_kind", "workspace"),
                                                    "trigger": b.get("trigger", "run_completed")}, "preview_cost_per_day": None})["errors"]
            if per_call is None:
                return {"known_price": False, "eligible_per_day": n / 7.0, "errors": errs}
            p = js.op("preview", {"eligible_per_day": n / 7.0, "sample_pct": float(b.get("sample_pct", 0)), "est_cost_per_call_usd": per_call,
                                  "daily_cap_usd": float(b.get("daily_cap_usd") or je.store.schema()["limits"]["default_rule_cap_usd"])})
            return {"known_price": True, "eligible_per_day": round(n / 7.0, 2), **p, "est_cost_per_call_usd": per_call, "errors": errs,
                    "privacy_statement": "Enabling sends the judged run's question, answer and context, secret-scrubbed, to the judge model named in the judge version."}
        return await run_in_threadpool(go)

    @app.post("/api/judge-rules")
    async def create_rule(request: Request):
        def f(c, ws, b, actor, user):
            sc = _rule_scope(b, c, ws, user)
            cost = _est_cost_per_call(c, b)
            eligible = c.execute("SELECT COUNT(*) FROM cc_runs WHERE ended_at > NOW() - INTERVAL '7 days'").fetchone()[0] / 7.0
            per_day = None if cost is None else eligible * float(b.get("sample_pct", 0)) / 100.0 * cost
            cs.assert_usable(c, ws, _viewer(c, ws)["org_id"], b)
            return {"rule": js.create_rule(c, {**b, **sc, "trigger": b.get("trigger", "run_completed")}, actor, per_day)}
        return await _write(request, "judge_rule_create", "", f)

    @app.patch("/api/judge-rules/{rule_id}")
    async def patch_rule(request: Request, rule_id: str):
        return await _write(request, "judge_rule_update", rule_id, lambda c, ws, b, actor, u: (cs.assert_usable(c, ws, _viewer(c, ws)["org_id"], {**(js.get_rule(c, rule_id) or {}), **b}),
                                                                                                    {"rule": js.update_rule(c, rule_id, int(b.get("rev", -1)), b, actor)})[1])

    @app.delete("/api/judge-rules/{rule_id}")
    async def delete_rule(request: Request, rule_id: str):
        return await _write(request, "judge_rule_delete", rule_id, lambda c, ws, b, actor, u: {"deleted": js.delete_rule(c, rule_id)}, needs_body=False)

    @app.post("/api/judge-rules/{rule_id}/{action}")
    async def rule_action(request: Request, rule_id: str, action: str):
        if action not in ("enable", "disable", "resume"):
            return _bad(404, "unknown action")
        return await _write(request, f"judge_rule_{action}", rule_id,
                            lambda c, ws, b, actor, u: {"rule": js.set_enabled(c, rule_id, action != "disable", actor, clear_pause=action in ("resume", "enable") and bool(b.get("clear_pause", action == "resume")))},
                            needs_body=False)

    # ------------------------------------------------------------------------------------------------ collections

    @app.get("/api/judge-collections")
    def list_collections(request: Request):
        return _read(request, lambda c, ws, u: {"collections": [{**x, "latest": js.get_collection_version(c, x["collection_id"], int(x["latest_version"]))}
                                                                for x in js.list_collections(c, _viewer(c, ws))]})

    @app.get("/api/judge-collections/{collection_id}")
    def get_collection(request: Request, collection_id: str):
        def f(c, ws, u):
            x = js.get_collection(c, collection_id)
            if x is None or not js.op("scope_visible", {"object": x, "viewer": _viewer(c, ws)})["visible"]:
                raise js.JudgeError("not_found", 404)
            versions = [js.get_collection_version(c, collection_id, n) for n in range(int(x["latest_version"]), 0, -1)]
            rules = [r for r in js.list_rules(c, _viewer(c, ws)) if r["target_kind"] == "collection" and r["target_id"] == collection_id]
            return {"collection": x, "versions": versions, "rules": [{"rule_id": r["rule_id"], "name": r["name"], "enabled": r["enabled"]} for r in rules]}
        return _read(request, f)

    @app.post("/api/judge-collections")
    async def create_collection(request: Request):
        def f(c, ws, b, actor, user):
            sc = _scope_args(b, _viewer(c, ws), ws, user)
            return {"collection": js.create_collection(c, name=str(b.get("name", "")).strip(), slug=str(b.get("slug", "")).strip(), description=str(b.get("description", ""))[:500],
                                                       owner=str(b.get("owner") or actor), members=b.get("members") or [], actor=actor, **sc)}
        return await _write(request, "judge_collection_create", "", f)

    @app.post("/api/judge-collections/{collection_id}/versions")
    async def new_collection_version(request: Request, collection_id: str):
        return await _write(request, "judge_collection_version", collection_id,
                            lambda c, ws, b, actor, u: {"version": js.new_collection_draft(c, collection_id, int(b.get("from_version", 1)), actor)})

    @app.patch("/api/judge-collections/{collection_id}/versions/{version}")
    async def edit_collection_version(request: Request, collection_id: str, version: int):
        return await _write(request, "judge_collection_edit", collection_id,
                            lambda c, ws, b, actor, u: {"version": js.update_collection_draft(c, collection_id, version, b.get("members") or [])})

    @app.post("/api/judge-collections/{collection_id}/versions/{version}/publish")
    async def publish_collection(request: Request, collection_id: str, version: int):
        return await _write(request, "judge_collection_publish", collection_id,
                            lambda c, ws, b, actor, u: {"version": js.publish_collection(c, collection_id, version)}, needs_body=False)

    @app.post("/api/judge-collections/{collection_id}/apply")
    async def apply_collection(request: Request, collection_id: str):
        """Apply a collection version to supplied items: every judge member scores every item (same gates and caps as a rule),
        the verdict is Rust's: each member against its pass bar, the collection passes when all do. Free metrics run in the
        evaluation runner and are listed, not run here."""
        def f(c, ws, b, actor, user):
            version = int(b.get("version", 1))
            items = b.get("items")
            if not isinstance(items, list) or not items or len(items) > MAX_TEST_ITEMS:
                raise js.JudgeError("bad_items", 422, message=f"send 1 to {MAX_TEST_ITEMS} items")
            v = js.get_collection_version(c, collection_id, version)
            if v is None or v["state"] != "published":
                raise js.JudgeError("not_published", 422)
            ex = js.expand_collection(c, collection_id, version)
            eff, jv = _judging_effective(c, ws)
            mode, store, _ceil = inputs(ws)
            ctx = je.apply_role_model(c, je.EngineContext(ws, _viewer(c, ws)["org_id"], "", mode or "standard", store, eff["mode"], jv, je._env(), {}, je.kill_on(), je.workspace_cap_usd(), live=lambda: (je.flag_on(), je.kill_on())))
            run = f"apply-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{collection_id[-6:]}"
            c.commit()
            scores, results = {}, []
            for m in ex["judges"]:
                res = je.judge_items(lambda: db_conn(), ctx, m["judge_id"], int(m["version"]), items, client_factory or je.default_client_factory,
                                     None, trigger="collection_apply", collection=(collection_id, version), dataset=str(b.get("dataset", "")), eval_run=run)
                vals = [r["value"] for r in res if r.get("value") is not None]
                scores[m["slug"]] = sum(vals) / len(vals) if vals else None
                results.append({"slug": m["slug"], "scored": len(vals), "items": len(res), "states": sorted({r["state"] for r in res})})
            members = [{**m, "slug": next((j["slug"] for j in ex["judges"] if j["judge_id"] == m["id"]), m["id"])} for m in v["members"]]
            verdict = js.op("verdict", {"members": members, "scores": {k: x for k, x in scores.items() if x is not None}})
            return {"eval_run": run, "judges": results, "free_metrics": ex["free_metrics"], "verdict": verdict}
        db_conn = lambda: get_db()._pool.connection()  # noqa: E731
        return await _write(request, "judge_collection_apply", collection_id, f)

    # ------------------------------------------------------------------------------------------------ configurable judges (design 2026-11-22)

    from types import SimpleNamespace
    from context_compiler import judge_config_api as _jca
    _jca.register(app, SimpleNamespace(get_db=get_db, viewer=_viewer, write=_write, read=_read, inputs=inputs, scope_args=_scope_args, judging_effective=_judging_effective))

    # ------------------------------------------------------------------------------------------------ execution log and spend

    @app.get("/api/judge-executions")
    def executions(request: Request, state: str = "", judge: str = "", rule: str = "", agent: str = "", since: str = "", limit: int = 100,
                   offset: int = 0, format: str = ""):
        def f(c, ws, u):
            where, args = ["workspace_id = %s"], [ws]
            for col, val in (("state", state), ("judge_id", judge), ("rule_id", rule), ("agent", agent)):
                if val:
                    where.append(f"{col} = %s")
                    args.append(val)
            if since:
                try:
                    args.append(datetime.fromisoformat(since))
                    where.append("created_at >= %s")
                except ValueError:
                    raise js.JudgeError("bad_since", 422)
            lim = max(1, min(int(limit), MAX_PAGE))
            cols = ("execution_id", "run_id", "judge_id", "judge_version", "rule_id", "collection_id", "trigger", "state", "skip_code", "error_code", "attempts",
                    "model_returned", "tokens_in", "tokens_out", "cost_usd", "latency_ms", "agent", "created_at", "finished_at")
            rows = c.execute(f"SELECT {', '.join(cols)} FROM cc_judge_executions WHERE {' AND '.join(where)} ORDER BY execution_id DESC LIMIT %s OFFSET %s",
                             (*args, lim, max(0, int(offset)))).fetchall()
            total = c.execute(f"SELECT COUNT(*) FROM cc_judge_executions WHERE {' AND '.join(where)}", tuple(args)).fetchone()[0]
            data = [js._row(cols, r) for r in rows]
            if format == "csv":
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(cols)
                for d in data:
                    w.writerow([("'" + str(d[k]) if isinstance(d[k], str) and d[k][:1] in ("=", "+", "-", "@") else d[k]) for k in cols])  # no spreadsheet formulas from an agent name
                return Response(buf.getvalue(), media_type="text/csv", headers={"content-disposition": "attachment; filename=judge-executions.csv"})
            return {"executions": data, "total": total, "limit": lim, "offset": offset}
        return _read(request, f)

    @app.post("/api/judge-executions/{execution_id}/retry")
    async def retry_execution(request: Request, execution_id: int):
        def f(c, ws, b, actor, user):
            n = c.execute("UPDATE cc_judge_executions SET state = 'queued', error_code = '', next_attempt_at = NOW(), attempts = 0 WHERE execution_id = %s "
                          "AND workspace_id = %s AND state IN ('failed','dead') AND trigger = 'rule'", (execution_id, ws)).rowcount
            if not n:
                raise js.JudgeError("not_retryable", 409)
            return {"requeued": n}
        return await _write(request, "judge_execution_retry", str(execution_id), f, needs_body=False)

    @app.get("/api/judge-spend")
    def spend(request: Request, window: str = "today"):
        def f(c, ws, u):
            now = datetime.now(timezone.utc)
            day = je.utc_day(now)
            rules = []
            for r in js.list_rules(c, _viewer(c, ws)):
                s, rs = je._spent(c, ws, day, r["rule_id"])
                st = r.get("state") or {}
                cap = float(r["daily_cap_usd"])
                rules.append({"rule_id": r["rule_id"], "name": r["name"], "spent_usd": round(s, 6), "reserved_usd": round(rs, 6), "cap_usd": cap,
                              "remaining_usd": round(max(0.0, cap - s - rs), 6), "paused_reason": st.get("paused_reason") or "", "enabled": r["enabled"]})
            ws_s, ws_r = je._spent(c, ws, day, None)
            counts = dict(c.execute("SELECT state, COUNT(*) FROM cc_judge_executions WHERE workspace_id = %s AND created_at >= %s GROUP BY state", (ws, now - timedelta(days=1))).fetchall())
            attempted = sum(n for s, n in counts.items() if s in ("done", "failed", "dead", "unscored"))
            events = c.execute("SELECT rule_id, code, spent_usd, cap_usd, created_at FROM cc_judge_cap_events WHERE workspace_id = %s ORDER BY created_at DESC LIMIT 20", (ws,)).fetchall()
            return {"day": day.isoformat(), "rules": rules, "workspace": {"spent_usd": round(ws_s, 6), "reserved_usd": round(ws_r, 6), "cap_usd": je.workspace_cap_usd()},
                    "kill_switch": je.kill_on(), "queue_depth": int(counts.get("queued", 0)), "drift": je.drift(c, ws, now),
                    "error_rate": (counts.get("failed", 0) + counts.get("dead", 0)) / attempted if attempted else None,
                    "cap_events": [{"rule_id": e[0], "code": e[1], "spent_usd": e[2], "cap_usd": e[3], "at": e[4].isoformat()} for e in events]}
        return _read(request, f)
