"""Routes of the configurable, governed judge (design 2026-11-22): policy, review stages and rollback, history and diff, the
dry run, the cost forecast, test sets, reports (trend, failures, export, disagreement, breaches) and import/export.

Registered by `judge_api.register_routes` with its helpers (`h`), so the same flag gate (404 `judges_disabled` while
`judges_rules` is off), workspace scope, strict audit-before-write and error shapes apply. Rust decides everything that is a
decision (`judge_store.op`); this module reads rows, calls Rust and formats answers. Nothing here makes a model call: the dry
run uses a scripted reply, and the live test of a saved set is the existing capped route.
"""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from context_compiler import judge_config_store as cs
from context_compiler import judge_engine as je
from context_compiler import judge_store as js
from context_compiler.catalog_api import _bad
from context_compiler.dashboard import permissions

MAX_PAGE = 500


def _role(user: dict) -> str:
    return str((user or {}).get("role") or "")


def can(user: dict, action: str) -> bool:
    """The Rust registry answers (`permissions.allowed` -> decide): a role holds `judges.author` or `judges.approve` or it does not."""
    return permissions.allowed(_role(user), action)


def _csv(rows: list, cols: tuple, name: str) -> Response:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for d in rows:
        w.writerow([("'" + str(d.get(k)) if isinstance(d.get(k), str) and d.get(k)[:1] in ("=", "+", "-", "@") else d.get(k)) for k in cols])
    return Response(buf.getvalue(), media_type="text/csv", headers={"content-disposition": f"attachment; filename={name}.csv"})


def register(app: Any, h: Any) -> None:
    get_db = h.get_db

    def _policy(c: Any, ws: str) -> dict:
        return cs.effective_policy(c, ws, h.viewer(c, ws)["org_id"])

    def _judge_visible(c: Any, ws: str, judge_id: str) -> dict:
        j = js.get_judge(c, judge_id)
        if j is None or not js.op("scope_visible", {"object": j, "viewer": h.viewer(c, ws)})["visible"]:
            raise js.JudgeError("not_found", 404)
        return j

    def _audit_detail(action: str, judge_id: str, version: Optional[int], ws: str, actor: str, before: Any = None, after: Any = None, **extra) -> str:
        """The audit row of a judge change: Rust builds it from ids, scope, actor and body HASHES; never a prompt."""
        db = get_db()
        j = None
        with db._pool.connection() as c:
            try:
                j = js.get_judge(c, judge_id) if judge_id else None
            finally:
                c.rollback()
        d = js.op("audit_event", {"action": action, "judge_id": judge_id, "version": version, "scope_kind": (j or {}).get("scope_kind", ""),
                                  "scope_id": (j or {}).get("scope_id", ws), "actor": actor, "before": before, "after": after, **extra})
        return json.dumps(d, default=str)

    # ------------------------------------------------------------------------------------------------ context and policy

    @app.get("/api/judge-policy")
    def get_policy(request: Request):
        def f(c, ws, u):
            org = h.viewer(c, ws)["org_id"]
            o = cs.get_policy_row(c, "org", org) if org else None
            w = cs.get_policy_row(c, "workspace", ws)
            return {"org": o, "workspace": w, "effective": cs.effective_policy(c, ws, org), "schema": js.op("schema", {})["policy"],
                    "models": js.op("schema", {})["config"]["models"], "org_id": org, "workspace_id": ws,
                    "you": {"can_author": can(u, "judges.author"), "can_approve": can(u, "judges.approve"), "org_admin": permissions.org_admin(_role(u)),
                            "sub": str((u or {}).get("sub") or "")}}
        return h.read(request, f)

    @app.put("/api/judge-policy")
    async def put_policy(request: Request):
        """Set the organization's (an org admin) or the workspace's (a judges.approve holder) policy. Allowlists, caps and locks."""
        def f(c, ws, b, actor, user):
            scope = str(b.get("scope", "workspace"))
            org = h.viewer(c, ws)["org_id"]
            if not can(user, "judges.approve"):
                raise js.JudgeError("approver_required", 403, message="Setting the judge policy needs the judges.approve permission.")
            if scope == "org":
                if not permissions.org_admin(_role(user)):
                    raise js.JudgeError("org_admin_required", 403, message="Only an org admin can set the organization policy.")
                row = cs.save_policy(c, "org", org, org, None, b.get("policy") or {}, b.get("rev"), actor)
            else:
                row = cs.save_policy(c, "workspace", ws, org, ws, b.get("policy") or {}, b.get("rev"), actor)
            return {"policy": row, "effective": cs.effective_policy(c, ws, org)}

        async def detail(body, user, ws, db):
            return json.dumps({"action": "judge_policy_update", "scope": str(body.get("scope", "workspace")),
                               "policy_hash": js.op("hash_version", {"body": body.get("policy") or {}})["hash"],
                               "cap_after_usd": (body.get("policy") or {}).get("org_daily_cap_usd")})
        return await h.write(request, "judge_policy_update", "", f, detail_fn=detail)

    # ------------------------------------------------------------------------------------------------ lifecycle

    def _transition_route(path: str, action: str, to: str, need: str, needs_approver_flag: bool = False):
        @app.post(f"/api/judges/{{judge_id}}/versions/{{version}}/{path}", name=f"judge_{action}")
        async def route(request: Request, judge_id: str, version: int):
            def f(c, ws, b, actor, user):
                if not can(user, need):
                    raise js.JudgeError("capability_required", 403, message=f"This needs the {need} permission.")
                j = _judge_visible(c, ws, judge_id)
                if j["scope_kind"] in ("org", "department") and not permissions.org_admin(_role(user)):
                    raise js.JudgeError("org_admin_required", 403, message="An org or department judge is changed by an org admin.")
                if j["scope_kind"] not in ("org", "department") and j.get("workspace_id") != ws:
                    raise js.JudgeError("not_found", 404)
                before = js.get_version(c, judge_id, version)
                out = cs.transition(c, judge_id, version, to, actor, policy=_policy(c, ws), approver=can(user, "judges.approve"))
                return {"version": out, "judge": js.get_judge(c, judge_id), "stage_before": (before or {}).get("stage")}

            async def detail(body, user, ws, db):
                return await run_in_threadpool(lambda: _audit_detail(f"judge_{action}", judge_id, version, ws, str((user or {}).get("sub") or ""),
                                                                      stage_after=to))
            return await h.write(request, f"judge_{action}", judge_id, f, needs_body=False, detail_fn=detail, skip_authorize=True)
        return route

    _transition_route("submit", "submit", "in_review", "judges.author")
    _transition_route("withdraw", "withdraw", "draft", "judges.author")
    _transition_route("approve", "approve", "approved", "judges.approve")
    _transition_route("activate", "activate", "active", "judges.author")
    _transition_route("retire", "retire", "retired", "judges.approve")
    _transition_route("rollback", "rollback", "active", "judges.approve")

    @app.get("/api/judges/{judge_id}/history")
    def history(request: Request, judge_id: str):
        def f(c, ws, u):
            j = _judge_visible(c, ws, judge_id)
            return {"judge": j, "history": cs.history(c, judge_id), "used_by": js.rules_using_judge(c, judge_id)}
        return h.read(request, f)

    @app.get("/api/judges/{judge_id}/diff")
    def diff(request: Request, judge_id: str, a: int, b: int):
        def f(c, ws, u):
            _judge_visible(c, ws, judge_id)
            return cs.diff_versions(c, judge_id, a, b)
        return h.read(request, f)

    # ------------------------------------------------------------------------------------------------ dry run and forecast

    @app.post("/api/judges/{judge_id}/versions/{version}/dry-run")
    async def dry_run(request: Request, judge_id: str, version: int):
        """What this version would do with one pasted sample, with a scripted reply: no model call, no webhook call, no spend, no row.
        `scripted` is the reply to pretend ({score} or {verdict, score}); the answer shows the evidence a judge would receive (after
        redaction), the rendered prompt, the score, and Rust's verdict and actions. It also writes an audit row (judge_test)."""
        def f(c, ws, b, actor, user):
            _judge_visible(c, ws, judge_id)
            v = js.get_version(c, judge_id, version)
            if v is None:
                raise js.JudgeError("not_found", 404)
            item = b.get("item") if isinstance(b.get("item"), dict) else b
            res = je.dry_run(v["body"], item, scripted=b.get("scripted") if isinstance(b.get("scripted"), dict) else None, slug=j_slug(c, judge_id))
            return {"result": res, "spent_usd": 0.0, "model_call": False}

        def j_slug(c, jid):
            return (js.get_judge(c, jid) or {}).get("slug", "judge")

        async def detail(body, user, ws, db):
            return await run_in_threadpool(lambda: _audit_detail("judge_dry_run", judge_id, version, ws, str((user or {}).get("sub") or "")))
        return await h.write(request, "judge_dry_run", judge_id, f, detail_fn=detail, skip_authorize=True)

    @app.get("/api/judges/{judge_id}/versions/{version}/forecast")
    def forecast(request: Request, judge_id: str, version: int, sample_pct: float = 5.0, runs_per_day: float = -1.0):
        """Cost before enabling: sample % x expected runs per day x the model price. With no `runs_per_day`, the workspace's last 7 days."""
        def f(c, ws, u):
            j = _judge_visible(c, ws, judge_id)
            v = js.get_version(c, judge_id, version)
            if v is None:
                raise js.JudgeError("not_found", 404)
            body = v["body"]
            eff = js.op("effective", {"body": body})
            n = runs_per_day
            if n < 0:
                agents = (eff.get("applies_to") or {}).get("agents") or []
                clause, args = "r.ended_at > %s", [datetime.now(timezone.utc) - timedelta(days=7)]
                if agents:
                    clause += " AND COALESCE(r.agent_name,'') = ANY(%s)"
                    args.append(list(agents))
                n = c.execute("SELECT COUNT(*) FROM cc_runs r WHERE " + clause + " AND COALESCE((SELECT w.workspace_id FROM cc_run_workspaces w WHERE w.run_id = r.run_id), 'ws_default') = %s",
                              (*args, ws)).fetchone()[0] / 7.0
            pol = _policy(c, ws)
            prices = je._prices(body, je.apply_role_model(c, je.EngineContext(ws, jvalues=_jvalues(c, ws)))) if not eff["free"] else None
            facts = {"runs_per_day": n, "sample_pct": sample_pct, "free": eff["free"], "prompt_chars": len(str(body.get("prompt") or "")), "max_tokens": je.MAX_TOKENS,
                     "price_in_per_mtok": prices[0] if prices else None, "price_out_per_mtok": prices[1] if prices else None,
                     "judge_cap_usd": eff.get("daily_cap_usd") or pol.get("per_judge_cap_max_usd"), "workspace_cap_usd": min(je.workspace_cap_usd(), pol.get("workspace_daily_cap_usd") or 1e9),
                     "org_cap_usd": pol.get("org_daily_cap_usd")}
            return {"forecast": js.op("forecast", facts), "assumptions": {"runs_per_day": n, "sample_pct": sample_pct, "judge": j["slug"], "version": version}}
        return h.read(request, f)

    def _jvalues(c: Any, ws: str) -> dict:
        try:
            return h.judging_effective(c, ws)[1]
        except Exception:
            c.rollback()
            return {}

    # ------------------------------------------------------------------------------------------------ test sets

    @app.get("/api/judge-test-sets")
    def list_sets(request: Request, judge: str = ""):
        return h.read(request, lambda c, ws, u: {"sets": cs.list_test_sets(c, ws, judge)})

    @app.get("/api/judge-test-sets/{set_id}")
    def get_set(request: Request, set_id: str):
        def f(c, ws, u):
            s = cs.get_test_set(c, ws, set_id)
            if s is None:
                raise js.JudgeError("not_found", 404)
            return {"set": s}
        return h.read(request, f)

    @app.post("/api/judge-test-sets")
    async def save_set(request: Request):
        """Save (or, with `set_id`, replace) a test set. Items: {item_id, input, response, context?, human?}. A `human` label (true/false or
        0 to 1) makes it a calibration set. Text is scrubbed (secrets and PII become markers) and stored only with content storage on."""
        def f(c, ws, b, actor, user):
            if not can(user, "judges.author"):
                raise js.JudgeError("capability_required", 403)
            _mode, store, _ceil = h.inputs(ws)
            return {"set": cs.save_test_set(c, ws, str(b.get("judge_id") or ""), str(b.get("name") or ""), b.get("items") or [], actor, store, str(b.get("set_id") or ""))}

        async def detail(body, user, ws, db):
            return json.dumps({"action": "judge_test_set_save", "judge_id": str(body.get("judge_id") or ""), "items": len(body.get("items") or []), "name_chars": len(str(body.get("name") or ""))})
        return await h.write(request, "judge_test_set_save", "", f, detail_fn=detail)

    @app.delete("/api/judge-test-sets/{set_id}")
    async def delete_set(request: Request, set_id: str):
        def f(c, ws, b, actor, user):
            if not can(user, "judges.author"):
                raise js.JudgeError("capability_required", 403)
            if not cs.delete_test_set(c, ws, set_id):
                raise js.JudgeError("not_found", 404)
            return {"deleted": set_id}
        return await h.write(request, "judge_test_set_delete", set_id, f, needs_body=False, skip_authorize=True)

    # ------------------------------------------------------------------------------------------------ reports

    @app.get("/api/judges/{judge_id}/report")
    def report(request: Request, judge_id: str, days: int = 30, version: int = 0, format: str = "", what: str = "trend"):
        """Pass-rate and score trend per day, or (what=failures) the failed verdicts with their run ids. `format=csv` downloads it."""
        def f(c, ws, u):
            j = _judge_visible(c, ws, judge_id)
            if what == "failures":
                rows = cs.failures(c, ws, judge_id, MAX_PAGE, version or None)
                if format == "csv":
                    return _csv(rows, ("run_id", "item_id", "judge_version", "score", "reason", "created_at", "execution_id"), f"{j['slug']}-failures")
                return {"failures": rows}
            rows = cs.trend(c, ws, judge_id, days, version or None)
            stats = cs.pass_stats(c, ws, judge_id, version or None, datetime.now(timezone.utc) - timedelta(days=max(1, min(days, 180))))
            if format == "csv":
                return _csv(rows, ("day", "scored", "passed", "pass_rate", "mean_score"), f"{j['slug']}-trend")
            eff = js.op("effective", {"body": (js.get_version(c, judge_id, int(version or j["latest_version"])) or {}).get("body", {})})
            br = js.op("breach", {"n": stats["n"], "pass_rate": stats["pass_rate"], **{k: (eff.get("breach") or {}).get(k) for k in ("min_pass_rate", "min_samples")}})
            return {"trend": rows, "stats": stats, "breach": br, "drift": [a for a in je.drift(c, ws, datetime.now(timezone.utc)) if a.get("judge_id") == judge_id]}
        return h.read(request, f)

    @app.get("/api/judge-disagreement")
    def disagreement(request: Request, a: str, b: str, days: int = 14):
        """Two judges' verdicts on the same runs: the share they agree on, and a flag when it is low."""
        def f(c, ws, u):
            _judge_visible(c, ws, a)
            _judge_visible(c, ws, b)
            return js.op("disagreement", {"a": cs.verdicts(c, ws, a, days), "b": cs.verdicts(c, ws, b, days)})
        return h.read(request, f)

    @app.get("/api/judge-breaches")
    def breaches(request: Request, days: int = 30):
        def f(c, ws, u):
            rows = c.execute("SELECT judge_id, judge_version, day, pass_rate, samples, min_pass_rate FROM cc_judge_breaches WHERE workspace_id = %s AND day >= %s ORDER BY day DESC LIMIT 200",
                             (ws, datetime.now(timezone.utc).date() - timedelta(days=max(1, min(days, 365))))).fetchall()
            acts = c.execute("SELECT judge_id, action, COUNT(*) FROM cc_judge_action_log WHERE workspace_id = %s AND created_at >= %s GROUP BY 1, 2",
                             (ws, datetime.now(timezone.utc) - timedelta(days=7))).fetchall()
            return {"breaches": [js._row(("judge_id", "judge_version", "day", "pass_rate", "samples", "min_pass_rate"), r) for r in rows],
                    "actions_7d": [{"judge_id": a, "action": b, "count": n} for a, b, n in acts]}
        return h.read(request, f)

    # ------------------------------------------------------------------------------------------------ import and export

    @app.get("/api/judges/{judge_id}/export")
    def export(request: Request, judge_id: str, version: int = 0):
        """A judge version as a portable JSON document (`cc.judge/1`): definition, checks, thresholds, actions. No ids, no run text."""
        def f(c, ws, u):
            j = _judge_visible(c, ws, judge_id)
            v = js.get_version(c, judge_id, version or int(j.get("active_version") or j["latest_version"]))
            if v is None:
                raise js.JudgeError("not_found", 404)
            return js.op("export", {"body": v["body"], "name": j["name"], "slug": j["slug"], "description": j["description"]})
        return h.read(request, f)

    @app.post("/api/judge-import")
    async def import_judge(request: Request):
        """Create a draft judge from an exported document. Validated by Rust like any other body; the policy applies."""
        def f(c, ws, b, actor, user):
            if not can(user, "judges.author"):
                raise js.JudgeError("capability_required", 403)
            try:
                doc = js.op("import", {"document": b.get("document") or {}})
            except Exception as e:
                raise js.JudgeError("bad_document", 422, message=str(e)[:200]) from e
            v = h.viewer(c, ws)
            sc = h.scope_args(b, v, ws, user)
            j = js.create_judge(c, name=str(b.get("name") or doc["name"]).strip(), slug=str(b.get("slug") or doc["slug"]).strip(), description=str(doc["description"])[:500],
                                owner=str(b.get("owner") or actor), body=doc["body"], actor=actor, policy=_policy(c, ws), **sc)
            return {"judge": j}

        async def detail(body, user, ws, db):
            return json.dumps({"action": "judge_import", "document_hash": js.op("hash_version", {"body": body.get("document") or {}})["hash"]})
        return await h.write(request, "judge_import", "", f, detail_fn=detail)
