"""`GET/POST/DELETE /api/account/sample-org`: the sample organization ("Acme Corp (sample)"), administrators only (`config`, ACCOUNT scope).

Thin: Rust decides what the sample is and whether the install may take it (`sample_org`, `cc_policy::sample_org`); this module runs
the load or the removal in one transaction through the workspace helpers, and audits it.

- GET: `{present, org_label, creates, counts, summary, ids, mode, workspaces_on, plan}`; `plan` is what a load would do now (`create`, `present` or `refuse` with the reason).
- POST `{force?: bool}`: load it. 409 `looks_real` / `real_runs_in_targets` (a refusal `force` can override), 409 `name_taken` (it cannot).
- DELETE: remove exactly what it made.
Answers 404 `workspaces_off` where the workspaces UI is off (a single-user install with CC_LOCAL_WORKSPACES=off)."""
from __future__ import annotations

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import sample_org, workspace_api
from context_compiler.catalog_api import _bad, _json_body

PATH = "/api/account/sample-org"


def register_routes(app, get_db, audit=None):
    h = workspace_api.register_routes(app, get_db, audit, helpers_only=True)

    def off():
        return None if h.features() else _bad(404, "workspaces_off")

    def mode() -> str:
        return "shared" if h.mode() == "shared" else "local"

    @app.get(PATH)
    def sample_status():
        if off():
            return off()

        def read(c):
            out = sample_org.status(c)
            out["plan"] = sample_org.plan(c, mode(), False)
            out["mode"], out["workspaces_on"] = mode(), True
            return out
        out, error = h.read(read)
        return error or JSONResponse(out, headers={"Cache-Control": "no-store"})

    @app.post(PATH)
    async def sample_load(request: Request):
        if off():
            return off()
        body, error = await _json_body(request) if (await request.body()) else ({}, None)
        if error:
            return error
        force = bool((body or {}).get("force"))
        refused: dict = {}

        def op(c, actor):
            try:
                return sample_org.create(c, mode(), force, actor)
            except sample_org.SampleError as e:
                refused.update(code=e.code, reason=e.reason, forceable=e.forceable)
                return {"refused": True}
        out, replicas, err = await run_in_threadpool(h.write, op)
        if err:
            return err
        if out and out.get("refused"):
            return JSONResponse(status_code=409, content={"error": refused["code"], "reason": refused["reason"], "forceable": refused["forceable"]})
        await h.record(request, "sample_org_load", "sample-org", f"{out['action']} forced={force}", replicas)
        return {**out, **({"replicas": replicas} if replicas else {})}

    @app.delete(PATH)
    async def sample_remove(request: Request):
        if off():
            return off()
        out, replicas, err = await run_in_threadpool(h.write, lambda c, actor: sample_org.remove(c, actor))
        if err:
            return err
        await h.record(request, "sample_org_remove", "sample-org", "", replicas)
        return {"removed": out, **({"replicas": replicas} if replicas else {})}
