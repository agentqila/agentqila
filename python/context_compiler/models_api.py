"""Routes of model connections and role bindings (master plan 4A, track E16).

Workspace scoped. Reads need the viewer permission of the workspace; writes need workspace admin and are audited BEFORE they
are applied. Rust validates and decides everything (`models_store.op`); this module moves rows and formats answers. The only
network calls are the content-free Test and model discovery, each to the connection's own endpoint with a credential read from
the reference at call time (never stored, never returned). Stored bindings are not consulted by the judges, the proxy or the
compressor yet (E16b to E16d): `GET /api/models/bindings` also lists the bindings the existing settings produce (read-only),
which are the ones in force.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Callable

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import eval_judging as ejs
from context_compiler import models_store as ms
from context_compiler.catalog_api import _bad

logger = logging.getLogger("context_compiler.models_api")
MAX_BODY = 32_000


def register_routes(app: Any, get_db: Callable[[], Any], audit_strict: Callable, scoped_workspace: Callable, inputs: Callable[[str], tuple]) -> None:
    """`inputs(ws)` -> (privacy mode, content storage on or None, org ceiling): the Protection resolver's answer."""

    def _gate(request: Request, write: bool = False):
        ws, refused = scoped_workspace(request, write=write)
        if refused is not None:
            return None, None, None, refused
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return None, None, None, _bad(503, "model connections need the database")
        if write and getattr(db, "read_only", False):
            return None, None, None, _bad(503, "no writable database")
        return ws, db, getattr(request.state, "user", None) or {}, None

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

    def _scope(c: Any, ws: str) -> dict:
        return {"scope_kind": "workspace", "scope_id": ws, "org_id": _viewer(c, ws)["org_id"], "workspace_id": ws}

    def _policy(ws: str) -> dict:
        mode, store, ceiling = inputs(ws)
        return ms.op("scope_policy", {"privacy_mode": mode, "content_storage": store, "ceiling": ceiling})

    async def _body(request: Request) -> Any:
        try:
            raw = await request.body()
            if len(raw) > MAX_BODY:
                return None
            d = json.loads(raw or b"{}")
            return d if isinstance(d, dict) else None
        except Exception:
            return None

    def _err(e: ms.ModelsError) -> JSONResponse:
        return JSONResponse({"error": e.code, "message": str(e), "errors": e.errors}, status_code=e.status)

    def _visible_conn(c: Any, ws: str, connection_id: str) -> dict:
        row = ms.get_connection(c, connection_id)
        if row is None or not ms.op_visible(row, _viewer(c, ws)):
            raise ms.ModelsError("not_found", 404)
        return row

    async def _write(request: Request, action: str, resource: str, fn: Callable):
        ws, db, user, refused = _gate(request, write=True)
        if refused is not None:
            return refused
        body = await _body(request)
        if body is None:
            return _bad(400, "send a JSON object (at most 32 kB)")
        actor = str(user.get("sub") or "unknown")
        safe = {k: v for k, v in body.items() if k not in ("credential",)}  # a reference is a name, but keep the audit line minimal
        try:
            await audit_strict(actor, action, resource or ws, request, detail=json.dumps(safe, default=str)[:1500])
        except Exception:
            return _bad(503, "the change could not be audit-logged, so it was not applied")

        def go():
            with db._pool.connection() as c:
                try:
                    out = fn(c, ws, body, actor)
                    c.commit()
                    return out
                except Exception:
                    c.rollback()
                    raise
        try:
            return await run_in_threadpool(go)
        except ms.ModelsError as e:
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
        except ms.ModelsError as e:
            return _err(e)
        except Exception as e:
            logger.warning("models read failed: %s", type(e).__name__)
            return _bad(503, "model connections could not be read")

    # ------------------------------------------------------------------------------------------------ schema

    @app.get("/api/models/schema")
    def get_schema(request: Request):
        def f(c, ws, u):
            return {**ms.schema(), "can_write": scoped_workspace(request, write=True)[1] is None, "workspace": ws, "policy": _policy(ws),
                    "creatable_scope_kinds": ["workspace"], "enforced_roles": [],
                    "enforcement_note": "Roles bound here are recorded; the judges, proxy and compressor follow their existing settings until they are moved onto roles."}
        return _read(request, f)

    # ------------------------------------------------------------------------------------------------ connections

    @app.get("/api/models/connections")
    def list_connections(request: Request):
        def f(c, ws, u):
            viewer = _viewer(c, ws)
            stored = [ms.public(r) for r in ms.list_connections(c, viewer)]
            values, sources = ms.settings_values(os.environ, ejs.load_row(c, ws)["settings"], inputs(ws)[2])
            derived = ms.effective(values, sources, _policy(ws))["connections"]
            return {"connections": stored, "from_settings": derived}
        return _read(request, f)

    @app.get("/api/models/connections/{connection_id}")
    def get_connection(request: Request, connection_id: str):
        def f(c, ws, u):
            row = _visible_conn(c, ws, connection_id)
            return {"connection": ms.public(row), "validation": ms.op("validate_connection", {"connection": ms.to_rust(row)})}
        return _read(request, f)

    @app.post("/api/models/connections")
    async def create_connection(request: Request):
        return await _write(request, "model_connection_create", "", lambda c, ws, b, actor: {"connection": ms.public(ms.create_connection(c, b, scope=_scope(c, ws), actor=actor))})

    @app.patch("/api/models/connections/{connection_id}")
    async def patch_connection(request: Request, connection_id: str):
        def f(c, ws, b, actor):
            row = _visible_conn(c, ws, connection_id)
            if row["workspace_id"] != ws:
                raise ms.ModelsError("org_admin_required", 403, message="a shared connection can only be changed by an org admin")
            return {"connection": ms.public(ms.patch_connection(c, connection_id, int(b.get("rev", -1)), b, actor=actor))}
        return await _write(request, "model_connection_update", connection_id, f)

    @app.delete("/api/models/connections/{connection_id}")
    async def delete_connection(request: Request, connection_id: str):
        def f(c, ws, b, actor):
            row = _visible_conn(c, ws, connection_id)
            if row["workspace_id"] != ws:
                raise ms.ModelsError("org_admin_required", 403, message="a shared connection can only be removed by an org admin")
            ms.delete_connection(c, connection_id)
            return {"deleted": connection_id}
        return await _write(request, "model_connection_delete", connection_id, f)

    @app.post("/api/models/connections/{connection_id}/test")
    async def test_connection(request: Request, connection_id: str):
        """One synthetic request ("ping") to the connection's endpoint. The answer is an error class and a latency bucket."""
        def f(c, ws, b, actor):
            row = _visible_conn(c, ws, connection_id)
            model = str(b.get("model") or (row["models"][0] if row["models"] else ""))
            if not model and row["provider"] != "ollama":
                raise ms.ModelsError("model_required", 422, message="pick a model to test")
            result = ms.run_test(row, model, http=ms.http_call)
            if row["workspace_id"] == ws:
                ms.record_test(c, connection_id, result)
            return {"result": result}
        return await _write(request, "model_connection_test", connection_id, f)

    @app.post("/api/models/connections/{connection_id}/discover")
    async def discover_models(request: Request, connection_id: str):
        def f(c, ws, b, actor):
            return ms.discover(_visible_conn(c, ws, connection_id), http=ms.http_call)
        return await _write(request, "model_connection_discover", connection_id, f)

    @app.post("/api/models/discover-local")
    async def discover_local(request: Request):
        """Is an Ollama listening on this machine? One fixed loopback address, never a scan."""
        return await _write(request, "model_discover_local", "", lambda c, ws, b, actor: ms.probe_local_ollama(http=ms.http_call))

    # ------------------------------------------------------------------------------------------------ bindings

    @app.get("/api/models/bindings")
    def list_bindings(request: Request):
        def f(c, ws, u):
            values, sources = ms.settings_values(os.environ, ejs.load_row(c, ws)["settings"], inputs(ws)[2])
            eff = ms.effective(values, sources, _policy(ws))
            return {"bindings": ms.list_bindings(c, _viewer(c, ws)), "in_force": eff["bindings"], "in_force_connections": eff["connections"],
                    "unmapped_roles": eff["unmapped_roles"], "use_today": ms.use_today(c, ws),
                    "note": "In force: the bindings the existing settings produce. Stored bindings for the judge role are followed by the judges (workspace, then org); the other roles still follow their settings."}
        return _read(request, f)

    @app.post("/api/models/bindings/check")
    async def check_binding(request: Request):
        """What would happen if this role were bound this way: the verdict, with the reason. Writes nothing."""
        ws, db, user, refused = _gate(request)
        if refused is not None:
            return refused
        body = await _body(request)
        if body is None:
            return _bad(400, "send a JSON object (at most 32 kB)")

        def go():
            with db._pool.connection() as c:
                try:
                    return {**ms.bind_verdict(c, body, _policy(ws))["verdict"]}
                finally:
                    c.rollback()
        try:
            return await run_in_threadpool(go)
        except ms.ModelsError as e:
            return _err(e)

    @app.put("/api/models/bindings/{role}")
    async def put_binding(request: Request, role: str):
        def f(c, ws, b, actor):
            body = {**b, "role": role}
            v = ms.bind_verdict(c, body, _policy(ws))
            if not v["verdict"]["allow"]:
                raise ms.ModelsError(v["verdict"]["code"], 422, v["verdict"].get("errors") or [], v["verdict"]["reason"])
            row = ms.set_binding(c, body, v, scope=_scope(c, ws), actor=actor)
            return {"binding": row, "verdict": v["verdict"]}
        return await _write(request, "model_binding_set", role, f)

    @app.delete("/api/models/bindings/{role}")
    async def delete_binding(request: Request, role: str):
        def f(c, ws, b, actor):
            return {"deleted": ms.delete_binding(c, _scope(c, ws), role)}
        return await _write(request, "model_binding_delete", role, f)

    @app.get("/api/models/roles/{role}/explain")
    def explain_role(request: Request, role: str):
        def f(c, ws, u):
            values, sources = ms.settings_values(os.environ, ejs.load_row(c, ws)["settings"], inputs(ws)[2])
            policy = _policy(ws)
            eff = ms.effective(values, sources, policy)
            stored = ms.get_binding(c, "workspace", ws, role)
            if stored is not None and stored["enabled"]:
                conn = ms.get_connection(c, stored["connection_id"])
                b = {**ms.binding_for_rust(stored), "source": {"kind": "stored", "set": []}}
                text = ms.op("explain", {"binding": b, "connection": {**ms.to_rust(conn), "name": conn["name"]} if conn else {}, "policy": policy})
                text["lines"].append("This binding is recorded here but not yet followed: the setting-derived binding below is the one in force.")
                lines = text["lines"]
            else:
                lines = []
            b = next((x for x in eff["bindings"] if x["role"] == role), None)
            cn = next((x for x in eff["connections"] if b and x["connection_id"] == b["connection_id"]), {})
            in_force = ms.op("explain", {"binding": b or {"role": role}, "connection": cn, "policy": policy})
            return {"role": role, "recorded": lines, "in_force": in_force["lines"], "allow": in_force.get("allow", False),
                    "recommendation": in_force.get("recommendation")}
        return _read(request, f)

    # ------------------------------------------------------------------------------------------------ pure computations

    @app.post("/api/models/slm-worth-it")
    async def slm_worth_it(request: Request):
        ws, db, user, refused = _gate(request)
        if refused is not None:
            return refused
        body = await _body(request)
        if body is None:
            return _bad(400, "send a JSON object")
        return ms.op("slm_worth_it", body)

    @app.post("/api/models/cost-estimate")
    async def cost_estimate(request: Request):
        ws, db, user, refused = _gate(request)
        if refused is not None:
            return refused
        body = await _body(request)
        if body is None:
            return _bad(400, "send a JSON object")
        return ms.op("cost_estimate", body)
