"""Admin feature switches: the routes (track E3). Admin only (`config`), scope class org. Rust decides, this moves rows.

- `GET  /api/features/control?org_id=&workspace_id=`: every Feature Map row with its state, how it is switched here (kind,
  scopes, env lock, kill), the plain-words "why disabled", its catalog text, a pending request if one waits, and the
  requests list. The page renders this and nothing else.
- `POST /api/features/plan` `{id, desired, scope, kill?, org_id?, workspace_id?}`: the dependency preview (cascade, blocks,
  writes, consequences). Read only.
- `POST /api/features/switch` `{id, desired, scope, confirm: true, kill?, note?, org_id?, workspace_id?}`: plans again on the
  server (the client's plan is never trusted), then applies (200), waits for a second approver when the switch is risky on a
  shared install (202), or refuses (409 blocked, 422 confirmation_required, 403 self_approval).
- `POST /api/features/kill` `{id}`: the emergency off; never needs approval, always live.
- `GET  /api/features/requests`, `POST /api/features/requests/{id}/approve|reject|cancel`.

Every change writes its audit row FIRST (`feature.set|kill|request|approve|reject|cancel`, with before/after, scope, actor)
and is NOT applied when the row cannot be written. Settings write THROUGH the instance-settings registry (env locks and
Live/Restart labels apply); narrowings and requests live in `cc_feature_state`. Errors are fixed messages."""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import feature_control as fc
from context_compiler import feature_scope as fscope
from context_compiler import features
from context_compiler.catalog_api import _bad, _json_body

logger = logging.getLogger("context_compiler.feature_control_api")

ID = re.compile(r"^[A-Za-z0-9_.@:-]{1,80}$")
REQ_ID = re.compile(r"^fs_[0-9a-f]{24}$")
SOLO_ENV = "CC_FEATURES_SOLO_APPROVAL"
BODY = {"id", "desired", "scope", "kill", "note", "confirm", "org_id", "workspace_id", "department_id", "override_at"}
ROUTES = (("GET", "/api/features/control"), ("POST", "/api/features/plan"), ("POST", "/api/features/switch"),
          ("POST", "/api/features/kill"), ("POST", "/api/features/override"), ("POST", "/api/features/overrides/clear"),
          ("GET", "/api/features/requests"),
          ("POST", "/api/features/requests/{request_id}/approve"), ("POST", "/api/features/requests/{request_id}/reject"),
          ("POST", "/api/features/requests/{request_id}/cancel"))
STATUS = {"unknown_feature": 404}


def solo_optin(env: Optional[dict] = None) -> bool:
    return str((env if env is not None else os.environ).get(SOLO_ENV, "")).strip().lower() in ("1", "true", "yes", "on")


def register_routes(app: Any, get_db: Callable[[], Any], audit_strict: Callable, linked: Callable[[bool], dict],
                    admins: Callable[[], int]) -> None:
    """`linked(shared)` -> the on/off state rows another page owns read; `admins()` -> the number of active administrators."""

    def shared() -> bool:
        return getattr(app.state, "install_mode", "local") == "shared"

    def db_or_refusal(write: bool):
        db = get_db()
        if db is None or not hasattr(db, "feature_state_connection"):
            return None, _bad(503, "feature switches need the database")
        if write and getattr(db, "read_only", False):
            return None, _bad(503, "no writable database: features cannot be switched")
        return db, None

    def actor_of(request: Request) -> str:
        return str((getattr(request.state, "user", None) or {}).get("sub") or "unknown")

    def resolve_scope(db: Any, scope: str, body: dict):
        """(scope_kind, scope_id, org_id, workspace_id) or an error response."""
        if scope == "instance":
            return ("system", "", "", None), None
        if not shared():
            return None, _bad(409, "scope_unavailable")
        from context_compiler import catalog
        if scope == "org":
            org = str(body.get("org_id") or catalog.ORG_DEFAULT)
            if not ID.match(org):
                return None, _bad(422, "bad org_id")
            return ("org", org, org, None), None
        if scope == "department":
            dep = str(body.get("department_id") or "")
            if not ID.match(dep):
                return None, _bad(422, "department_id is required for a department switch")
            with db.feature_state_connection() as c:
                r = c.execute("SELECT org_id FROM cc_departments WHERE department_id = %s AND status = 'active'", (dep,)).fetchone()
                c.rollback()
            if not r:
                return None, _bad(404, "no such department")
            return ("department", dep, r[0], None), None
        ws = str(body.get("workspace_id") or "")
        if not ID.match(ws):
            return None, _bad(422, "workspace_id is required for a workspace switch")
        with db.feature_state_connection() as c:
            r = c.execute("SELECT org_id FROM cc_workspaces WHERE workspace_id = %s", (ws,)).fetchone()
            c.rollback()
        if not r:
            return None, _bad(404, "no such workspace")
        return ("workspace", ws, r[0], ws), None

    def gather(db: Any, org: str, ws: str, dept: str = "") -> dict:
        with db.feature_state_connection() as c:
            off = fc.narrowings(c, org, ws, dept)
            allowed = fc.override_map(c, org)
            c.rollback()
        return features.state_input_with(shared(), os.environ, off, linked(shared()), override_at=allowed)

    def make_plan(db: Any, body: dict, kill: bool):
        """(plan, scope tuple, None) or (None, None, error response)."""
        fid, desired, scope = body.get("id"), body.get("desired"), body.get("scope") or "instance"
        if not isinstance(fid, str) or not ID.match(fid) or desired not in ("on", "off") or scope not in ("instance", "org", "department", "workspace"):
            return None, None, _bad(422, 'send {"id", "desired": "on"|"off", "scope": "instance"|"org"|"department"|"workspace"}')
        sc, err = resolve_scope(db, scope, body)
        if err is not None:
            return None, None, err
        inp = gather(db, sc[2], sc[3] or "", sc[1] if sc[0] == "department" else "")
        return features.plan(fid, desired, scope, inp, os.environ, kill=kill), sc, None

    async def parse(request: Request):
        body, err = await _json_body(request)
        if err is not None:
            return None, err
        if not isinstance(body, dict) or not set(body) <= BODY:
            return None, _bad(400, "unknown field in the request")
        return body, None

    def refusal(plan: dict):
        from fastapi.responses import JSONResponse
        if plan.get("blocks") and plan["blocks"][0]["code"] == "unknown_feature":
            return _bad(404, "unknown_feature")
        return JSONResponse(status_code=409, content={"error": "blocked", "plan": plan})

    def detail(plan: dict, sc: tuple, before: Any, actor: str, extra: Optional[dict] = None) -> str:
        d = {"feature": plan["id"], "desired": plan["desired"], "scope": plan["scope"], "scope_id": sc[1], "kill": bool(plan.get("kill")),
             "before": before, "writes": plan["writes"], "cascades": [c["id"] for c in plan["cascades"] if c["action"] == "enable"],
             "risky": plan["risky"], "actor": actor, **(extra or {})}
        return json.dumps(d, sort_keys=True)[:4000]

    async def apply(db: Any, request: Request, plan: dict, sc: tuple, actor: str, request_id: str, audit_action: str, extra: dict):
        """Audit first (refuse when it fails), then the registry writes, then the narrowing rows; returns None or an error response."""
        before = plan.get("state", {}).get("reason") or "on"
        try:
            await audit_strict(actor, audit_action, plan["id"], request, detail=detail(plan, sc, before, actor, extra))
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")
        try:
            for w in plan["writes"]:
                if w["kind"] == "setting":
                    await run_in_threadpool(lambda w=w: db.instance_setting_save(w["name"], w["value"], actor))

            def narrow():
                with db.feature_state_connection() as c:
                    fc.apply_scope_writes(c, plan["writes"], scope_id=sc[1], org_id=sc[2], workspace_id=sc[3], actor=actor, source_request=request_id)
                    c.commit()
            await run_in_threadpool(narrow)
            fscope.invalidate()  # a switch (and a kill) takes effect on the next request in this process; others within the TTL
        except Exception as e:
            logger.warning("feature switch failed after its audit row: %s", type(e).__name__)
            return _bad(503, "the change could not be stored")
        return None

    @app.get("/api/features/control")
    def get_control(request: Request, org_id: str = "", workspace_id: str = "", department_id: str = ""):
        from fastapi.responses import JSONResponse
        db = get_db()
        if db is None or not hasattr(db, "feature_state_connection"):
            return _bad(503, "feature switches need the database")
        if (org_id and not ID.match(org_id)) or (workspace_id and not ID.match(workspace_id)) or (department_id and not ID.match(department_id)):
            return _bad(422, "bad scope id")
        sh = shared()
        if sh and not org_id:  # the org of the workspace asked about, else the default org
            from context_compiler import catalog
            org_id = catalog.ORG_DEFAULT
            if workspace_id:
                with db.feature_state_connection() as c:
                    r = c.execute("SELECT org_id FROM cc_workspaces WHERE workspace_id = %s", (workspace_id,)).fetchone()
                    c.rollback()
                org_id = r[0] if r else org_id
        inp = gather(db, org_id, workspace_id, department_id)
        mp = features.feature_map()["features"]
        sts = {s["id"]: s for s in features.states(inp)}
        ctl = features.controls(inp, os.environ)
        try:
            with db.feature_state_connection() as c:
                reqs = fc.list_requests(c, limit=50)
                c.rollback()
        except Exception as e:
            logger.warning("feature requests could not be read: %s", type(e).__name__)
            reqs = []
        pending = {(r["feature_id"], r["scope_kind"]): r for r in reqs if r["state"] == "pending"}
        ov = {"features": {}, "stale_total": 0}
        if sh:
            try:
                with db.feature_state_connection() as c:
                    ov = fc.overrides_view(c, org_id, inp.get("override_at") or {})
                    c.rollback()
            except Exception as e:
                logger.warning("feature overrides could not be read: %s", type(e).__name__)
        rows = []
        for r in mp:
            c = ctl.get(r["id"], {})
            rows.append({"id": r["id"], "name": r["name"], "category": r["category"], "edition": r["edition"], "set_at": r.get("set_at", "organization"), "override_at": c.get("override_at", "none"),
                         "suggested_override": r.get("suggested_override", "none"), "overrides": ov["features"].get(r["id"], {"active": [], "stale": []}),
                         "risky": r["risky"],
                         "requires": r["requires"], "default_on": r["default_on"], "kill_switch": r["kill_switch"], "shared_only": r["shared_only"],
                         "nav": r.get("nav", []), "catalog": r.get("catalog"), "state": sts.get(r["id"]), "control": c, "why": c.get("why", ""),
                         "pending": next((p for (fid, _k), p in pending.items() if fid == r["id"]), None)})
        pillars = list(dict.fromkeys(r["category"] for r in rows))
        return JSONResponse({"shared": sh, "edition": inp["edition"], "scope": {"org_id": org_id, "workspace_id": workspace_id},
                             "solo_optin": solo_optin(), "pillars": pillars, "rows": rows, "requests": reqs,
                             "override_options": features.feature_map().get("override_options", []), "stale_total": ov["stale_total"],
                             "pending_count": sum(1 for r in reqs if r["state"] == "pending")})

    @app.post("/api/features/plan")
    async def post_plan(request: Request):
        db, err = db_or_refusal(False)
        if err is not None:
            return err
        body, err = await parse(request)
        if err is not None:
            return err
        plan, _sc, err = await run_in_threadpool(lambda: make_plan(db, body, bool(body.get("kill"))))
        if err is not None:
            return err
        from fastapi.responses import JSONResponse
        return JSONResponse(plan)

    async def switch(request: Request, body: dict, kill: bool):
        from fastapi.responses import JSONResponse
        db, err = db_or_refusal(True)
        if err is not None:
            return err
        plan, sc, err = await run_in_threadpool(lambda: make_plan(db, body, kill))
        if err is not None:
            return err
        if not plan.get("ok"):
            return refusal(plan)
        if plan.get("noop"):
            return JSONResponse({"applied": False, "noop": True, "plan": plan})
        if getattr(request.state, "cc_delegated", None) and any(w.get("kind") != "scope" for w in plan.get("writes") or []):
            # a department admin may narrow a workspace; a switch that would write an instance setting is above their level
            return _bad(403, "above_policy")
        if any(w.get("kind") != "scope" for w in plan.get("writes") or []):  # an instance setting: the whole installation
            from context_compiler.dashboard import scope as _scope_mod
            refused = await run_in_threadpool(_scope_mod.install_admin_refusal, request.app, getattr(request.state, "user", None))
            if refused is not None:
                return refused
        if body.get("confirm") is not True:
            return _bad(422, "confirmation_required")
        actor = actor_of(request)
        verdict = features.approval(bool(plan["needs_approval"]), shared(), actor)
        if verdict["code"] == "pending":
            with db.feature_state_connection() as c:
                dup = fc.pending_for(c, plan["id"], sc[0], sc[1])
                c.rollback()
            if dup:
                return JSONResponse(status_code=409, content={"error": "already_pending", "request": dup})
            try:
                await audit_strict(actor, "feature.request", plan["id"], request, detail=detail(plan, sc, plan.get("state", {}).get("reason") or "on", actor, {"note": str(body.get("note") or "")[:300]}))
            except Exception:
                return _bad(503, "the change could not be audit-logged, so it was not applied")

            def make():
                with db.feature_state_connection() as c:
                    r = fc.create_request(c, plan, scope_kind=sc[0], scope_id=sc[1], org_id=sc[2], workspace_id=sc[3], actor=actor,
                                          state="pending", note=str(body.get("note") or "")[:300])
                    c.commit()
                    return r
            try:
                req = await run_in_threadpool(make)
            except Exception as e:
                logger.warning("feature request failed: %s", type(e).__name__)
                return _bad(503, "the request could not be stored")
            return JSONResponse(status_code=202, content={"applied": False, "pending": True, "request": req, "plan": plan})
        if not verdict["allowed"]:
            return _bad(403, verdict["code"])
        rid = fc.new_id()
        action = "feature.kill" if plan.get("kill") else "feature.set"
        e = await apply(db, request, plan, sc, actor, rid, action, {"approval": verdict["code"]})
        if e is not None:
            return e

        def record():
            with db.feature_state_connection() as c:
                r = fc.create_request(c, plan, scope_kind=sc[0], scope_id=sc[1], org_id=sc[2], workspace_id=sc[3], actor=actor,
                                      state="applied", approval_code=verdict["code"], note=str(body.get("note") or "")[:300])
                c.commit()
                return r
        try:
            req = await run_in_threadpool(record)
        except Exception:
            req = None
        return JSONResponse({"applied": True, "request": req, "plan": plan})

    @app.post("/api/features/switch")
    async def post_switch(request: Request):
        body, err = await parse(request)
        if err is not None:
            return err
        return await switch(request, body, bool(body.get("kill")) and body.get("desired") == "off")

    @app.post("/api/features/override")
    async def post_override(request: Request):
        """The organization admin sets how far down a feature may be overridden: `{id, override_at: none|department|workspace,
        confirm: true, org_id?, note?}`. Audit first; a risky feature waits for a second approver, as its switch does."""
        from fastapi.responses import JSONResponse
        db, err = db_or_refusal(True)
        if err is not None:
            return err
        body, err = await parse(request)
        if err is not None:
            return err
        fid, to = body.get("id"), body.get("override_at")
        org = str(body.get("org_id") or "")
        if not shared():
            return _bad(409, "scope_unavailable")
        if not org:
            from context_compiler import catalog
            org = catalog.ORG_DEFAULT
        if not isinstance(fid, str) or not ID.match(fid) or not isinstance(to, str) or not ID.match(org):
            return _bad(422, 'send {"id", "override_at": "none"|"department"|"workspace"}')
        if getattr(request.state, "cc_delegated", None):
            return _bad(403, "above_policy")  # only an organization admin changes what the levels below may override
        p, audit = await run_in_threadpool(lambda: override_plans(db, org, fid, to))
        if not p.get("ok"):
            return refusal(p)
        if p.get("noop"):
            return JSONResponse({"applied": False, "noop": True, "plan": p})
        if body.get("confirm") is not True:
            return _bad(422, "confirmation_required")
        actor = actor_of(request)
        sc = ("org", org, org, None)
        verdict = features.approval(bool(p["needs_approval"]), shared(), actor)
        store = {"id": fc.OVERRIDE_PREFIX + fid, "desired": "on", "kind": "override", "override_at": to, "from": p["from"], "writes": p["writes"],
                 "risky": bool(p["risky"]), "kill": False}
        if verdict["code"] == "pending":
            with db.feature_state_connection() as c:
                dup = fc.pending_for(c, store["id"], "org", org)
                c.rollback()
            if dup:
                return JSONResponse(status_code=409, content={"error": "already_pending", "request": dup})
            try:
                await audit_strict(actor, "feature.override_request", fid, request, detail=detail(audit, sc, p["from"], actor, {"note": str(body.get("note") or "")[:300]}))
            except Exception:
                return _bad(503, "the change could not be audit-logged, so it was not applied")

            def make():
                with db.feature_state_connection() as c:
                    r = fc.create_request(c, store, scope_kind="org", scope_id=org, org_id=org, workspace_id=None, actor=actor, state="pending",
                                          note=str(body.get("note") or "")[:300])
                    c.commit()
                    return r
            try:
                req = await run_in_threadpool(make)
            except Exception as e:
                logger.warning("override request failed: %s", type(e).__name__)
                return _bad(503, "the request could not be stored")
            return JSONResponse(status_code=202, content={"applied": False, "pending": True, "request": req, "plan": p})
        if not verdict["allowed"]:
            return _bad(403, verdict["code"])
        rid = fc.new_id()
        e = await apply(db, request, audit, sc, actor, rid, "feature.override", {"approval": verdict["code"]})
        if e is not None:
            return e

        def record():
            with db.feature_state_connection() as c:
                r = fc.create_request(c, store, scope_kind="org", scope_id=org, org_id=org, workspace_id=None, actor=actor, state="applied",
                                      approval_code=verdict["code"], note=str(body.get("note") or "")[:300])
                c.commit()
                return r
        try:
            req = await run_in_threadpool(record)
        except Exception:
            req = None
        return JSONResponse({"applied": True, "request": req, "plan": p})

    @app.post("/api/features/overrides/clear")
    async def post_clear_overrides(request: Request):
        """Clears the department and workspace overrides that no longer apply (the organization narrowed what may be overridden):
        `{org_id?, id?, confirm: true}`. Audit first. They are never cleared on their own, so widening again restores them."""
        from fastapi.responses import JSONResponse
        db, err = db_or_refusal(True)
        if err is not None:
            return err
        body, err = await parse(request)
        if err is not None:
            return err
        if not shared():
            return _bad(409, "scope_unavailable")
        if getattr(request.state, "cc_delegated", None):
            return _bad(403, "above_policy")
        from context_compiler import catalog
        org = str(body.get("org_id") or catalog.ORG_DEFAULT)
        fid = body.get("id")
        if not ID.match(org) or (fid is not None and (not isinstance(fid, str) or not ID.match(fid))):
            return _bad(422, "bad id")
        if body.get("confirm") is not True:
            return _bad(422, "confirmation_required")

        def stale():
            with db.feature_state_connection() as c:
                allowed = fc.override_map(c, org)
                v = fc.overrides_view(c, org, allowed)
                c.rollback()
            return [it for f, d in v["features"].items() if fid in (None, f) for it in d["stale"]]
        items = await run_in_threadpool(stale)
        if not items:
            return JSONResponse({"applied": False, "noop": True, "cleared": 0})
        actor = actor_of(request)
        try:
            await audit_strict(actor, "feature.override_clear", fid or "*", request, detail=json.dumps(
                {"org": org, "feature": fid, "cleared": [[i["feature_id"], i["scope_kind"], i["scope_id"]] for i in items][:60], "actor": actor}, sort_keys=True)[:4000])
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")

        def clear():
            with db.feature_state_connection() as c:
                n = fc.clear_stale(c, items, org_id=org, actor=actor)
                c.commit()
                return n
        try:
            n = await run_in_threadpool(clear)
            fscope.invalidate()
        except Exception as e:
            logger.warning("override clear failed: %s", type(e).__name__)
            return _bad(503, "the change could not be stored")
        return JSONResponse({"applied": True, "cleared": n})

    @app.post("/api/features/kill")
    async def post_kill(request: Request):
        body, err = await parse(request)
        if err is not None:
            return err
        body = {**body, "desired": "off", "scope": "instance", "confirm": True}
        return await switch(request, body, True)

    @app.get("/api/features/requests")
    def get_requests():
        from fastapi.responses import JSONResponse
        db, err = db_or_refusal(False)
        if err is not None:
            return err
        with db.feature_state_connection() as c:
            reqs = fc.list_requests(c, limit=100)
            c.rollback()
        return JSONResponse({"requests": reqs})

    async def decide(request: Request, request_id: str, verb: str):
        from fastapi.responses import JSONResponse
        db, err = db_or_refusal(True)
        if err is not None:
            return err
        if not REQ_ID.match(request_id):
            return _bad(404, "no such request")
        actor = actor_of(request)
        with db.feature_state_connection() as c:
            req = fc.get_request(c, request_id)
            c.rollback()
        if req is None:
            return _bad(404, "no such request")
        if req["state"] != "pending":
            return _bad(409, "request_not_pending")
        body = {}
        if request.headers.get("content-length", "0") not in ("0", ""):
            body, err = await parse(request)
            if err is not None:
                return err
        note = str(body.get("note") or "")[:300]
        if verb in ("reject", "cancel"):
            if verb == "reject" and actor == req["requested_by"]:
                return _bad(403, "use cancel for your own request")
            if verb == "cancel" and actor != req["requested_by"]:
                return _bad(403, "only the requester may cancel")
            try:
                await audit_strict(actor, f"feature.{verb}", req["feature_id"], request, detail=json.dumps(
                    {"feature": req["feature_id"], "request": request_id, "scope": req["scope_kind"], "scope_id": req["scope_id"], "note": note, "actor": actor}, sort_keys=True))
            except Exception:
                return _bad(503, "the change could not be audit-logged, so it was not applied")
            done = await run_in_threadpool(lambda: _decide(db, request_id, "rejected" if verb == "reject" else "cancelled", actor, note))
            return JSONResponse({"request": done}) if done else _bad(409, "request_not_pending")
        if str(req["feature_id"]).startswith(fc.OVERRIDE_PREFIX):
            return await approve_override(db, request, req, actor, note)
        # approve: plan again against what is true now; the stored plan is only what was asked
        body2 = {"id": req["feature_id"], "desired": req["desired"], "scope": {"system": "instance"}.get(req["scope_kind"], req["scope_kind"]),
                 "org_id": req["org_id"], "workspace_id": req["workspace_id"] or ""}
        plan, sc2, err = await run_in_threadpool(lambda: make_plan(db, body2, bool(req["kill"])))
        if err is not None:
            return err
        if not plan.get("ok"):
            return refusal(plan)
        verdict = features.approval(bool(plan["needs_approval"]), shared(), req["requested_by"], actor, solo_optin(), admins())
        if not verdict["allowed"]:
            return _bad(403, verdict["code"])
        if plan.get("noop"):
            done = await run_in_threadpool(lambda: _decide(db, request_id, "applied", actor, note, verdict["code"]))
            return JSONResponse({"applied": False, "noop": True, "request": done})
        e = await apply(db, request, plan, sc2, actor, request_id, "feature.approve",
                        {"request": request_id, "requested_by": req["requested_by"], "approval": verdict["code"], "marker": verdict["marker"], "note": note})
        if e is not None:
            return e
        done = await run_in_threadpool(lambda: _decide(db, request_id, "applied", actor, note, verdict["code"]))
        return JSONResponse({"applied": True, "request": done, "plan": plan, "marker": verdict["marker"]})

    def override_plans(db: Any, org: str, fid: str, to: str):
        """(Rust plan, plan shaped for the audit row and the writes) for changing how far down `org` lets `fid` be overridden."""
        with db.feature_state_connection() as c:
            allowed = fc.override_map(c, org)
            c.rollback()
        p = fc.override_plan(fid, to, shared(), allowed)
        audit = {**p, "id": fid, "desired": to, "scope": "org", "kill": False, "cascades": [],
                 "state": {"reason": f"override_at={p.get('from', 'none')}"}}
        return p, audit

    async def approve_override(db: Any, request: Request, req: dict, actor: str, note: str):
        from fastapi.responses import JSONResponse
        fid, org = str(req["feature_id"])[len(fc.OVERRIDE_PREFIX):], req["scope_id"]
        to = str((req.get("plan") or {}).get("override_at") or "")
        p, audit = await run_in_threadpool(lambda: override_plans(db, org, fid, to))
        if not p.get("ok"):
            return refusal(p)
        verdict = features.approval(bool(p["needs_approval"]), shared(), req["requested_by"], actor, solo_optin(), admins())
        if not verdict["allowed"]:
            return _bad(403, verdict["code"])
        if not p.get("noop"):
            e = await apply(db, request, audit, ("org", org, org, None), actor, req["request_id"], "feature.override_approve",
                            {"request": req["request_id"], "requested_by": req["requested_by"], "approval": verdict["code"], "marker": verdict["marker"], "note": note})
            if e is not None:
                return e
        done = await run_in_threadpool(lambda: _decide(db, req["request_id"], "applied", actor, note, verdict["code"]))
        return JSONResponse({"applied": not p.get("noop"), "request": done, "plan": p, "marker": verdict["marker"]})

    def _decide(db: Any, request_id: str, state: str, actor: str, note: str, code: str = "") -> Optional[dict]:
        with db.feature_state_connection() as c:
            r = fc.decide(c, request_id, state, actor, note, code)
            c.commit()
            return r

    @app.post("/api/features/requests/{request_id}/approve")
    async def approve(request_id: str, request: Request):
        return await decide(request, request_id, "approve")

    @app.post("/api/features/requests/{request_id}/reject")
    async def reject(request_id: str, request: Request):
        return await decide(request, request_id, "reject")

    @app.post("/api/features/requests/{request_id}/cancel")
    async def cancel(request_id: str, request: Request):
        return await decide(request, request_id, "cancel")
