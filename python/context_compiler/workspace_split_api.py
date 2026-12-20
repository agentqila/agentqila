"""`/api/account/split-by-client`: split a workspace's runs by client, administrators only (ACCOUNT scope, like the sample organization).

Thin: the plan, the moves and the undo are `workspace_split` (Rust decides, `cc_policy::split_workspaces`). The same code as the CLI.

- GET `?source=ws_default`: the dry run `{ok, refused, create, moves, totals, left_in_source, left_in_place, risks, routes, noop, ...}`; writes nothing.
- `move_history=false` (GET query) / `{"move_history": false}` (POST body): the mode for a pseudonymised source: create the three workspaces with
  the source's privacy and route new traffic only; no run moves. The routes are written by a later POST: it answers `action: "waiting"` with
  `wait_s` until the new workspaces' privacy settings are surely seen by the proxy, then `action: "applied"` with a manifest of the routes only.
- POST `{source?}`: apply in one transaction. Returns `{action, plan, manifest, moved}`: the manifest is the undo; the page keeps it (the
  server stores only the audit row). 409 with the refusal code (`privacy_mode`, ...) when refused.
- POST `/undo` `{manifest}`: restore from it. Idempotent.
Answers 404 `workspaces_off` where the workspaces UI is off."""
from __future__ import annotations

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import workspace_api, workspace_split
from context_compiler.catalog_api import _bad, _json_body

PATH = "/api/account/split-by-client"


def register_routes(app, get_db, audit=None):
    h = workspace_api.register_routes(app, get_db, audit, helpers_only=True)

    def off():
        return None if h.features() else _bad(404, "workspaces_off")

    def mode() -> str:
        return "shared" if h.mode() == "shared" else "local"

    @app.get(PATH)
    def split_plan(source: str = workspace_split.SOURCE, move_history: bool = True):
        if off():
            return off()
        out, error = h.read(lambda c: workspace_split.plan(c, source, move_history))
        return error or JSONResponse({**out, "mode": mode()}, headers={"Cache-Control": "no-store"})

    @app.post(PATH)
    async def split_apply(request: Request):
        if off():
            return off()
        body, error = await _json_body(request) if (await request.body()) else ({}, None)
        if error:
            return error
        source = str((body or {}).get("source") or workspace_split.SOURCE)
        move_history = (body or {}).get("move_history", True) is not False
        refused: dict = {}

        def op(c, actor):
            try:
                return workspace_split.apply(c, source, actor, mode(), move_history)
            except workspace_split.SplitError as e:
                refused.update(code=e.code, reason=e.reason)
                return {"refused": True}
        out, replicas, err = await run_in_threadpool(h.write, op, True)
        if err:
            return err
        if out and out.get("refused"):
            return JSONResponse(status_code=409, content={"error": refused["code"], "reason": refused["reason"]})
        if out["action"] == "applied":
            await h.record(request, "workspaces_split_by_client", source,
                           f"runs={out['plan']['totals']['runs']}" + ("" if move_history else " move_history=false"), replicas)
        return JSONResponse({**out, **({"replicas": replicas} if replicas else {})}, headers={"Cache-Control": "no-store"})

    @app.post(PATH + "/undo")
    async def split_undo(request: Request):
        if off():
            return off()
        body, error = await _json_body(request)
        if error:
            return error
        manifest = (body or {}).get("manifest")
        refused: dict = {}

        def op(c, actor):
            try:
                return workspace_split.undo(c, manifest if isinstance(manifest, dict) else {}, actor)
            except workspace_split.SplitError as e:
                refused.update(code=e.code, reason=e.reason)
                return {"refused": True}
        out, replicas, err = await run_in_threadpool(h.write, op, True)
        if err:
            return err
        if out and out.get("refused"):
            return JSONResponse(status_code=409, content={"error": refused["code"], "reason": refused["reason"]})
        await h.record(request, "workspaces_split_by_client_undo", str((manifest or {}).get("source", "")), "", replicas)
        return JSONResponse({**out, **({"replicas": replicas} if replicas else {})}, headers={"Cache-Control": "no-store"})
