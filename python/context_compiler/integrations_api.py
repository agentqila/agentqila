"""Routes of the connector framework (track E4): `/api/connectors/...`. Org-wide, admin-gated (the `config` permission for
reads and writes: a connector config names where data goes). Rust validates every body and decides every verdict
(`integrations_core.op`); this module moves rows and formats answers. Every create, update, enable, disable, test and delete
writes the audit row FIRST (the action id and the detail come from Rust) and is refused when that write fails. With the
`connectors` flag off every route answers 404 `connectors_disabled`: the feature is inert.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import catalog
from context_compiler import integrations_core as core
from context_compiler import integrations_store as st
from context_compiler.catalog_api import _bad

logger = logging.getLogger("context_compiler.integrations_api")
MAX_BODY = 32_000

ROUTES = (
    ("GET", "/api/connectors/schema"), ("GET", "/api/connectors"), ("POST", "/api/connectors"),
    ("GET", "/api/connectors/{connector_id}"), ("PATCH", "/api/connectors/{connector_id}"), ("DELETE", "/api/connectors/{connector_id}"),
    ("POST", "/api/connectors/{connector_id}/enable"), ("POST", "/api/connectors/{connector_id}/disable"),
    ("POST", "/api/connectors/{connector_id}/test"), ("POST", "/api/connectors/from-preset"), ("POST", "/api/connectors/{connector_id}/backfill"), ("GET", "/api/connectors/{connector_id}/dead-letters"),
    ("GET", "/api/connectors/status"), ("POST", "/api/connectors/draft-test"),
    ("DELETE", "/api/connectors/{connector_id}/dead-letters"), ("POST", "/api/connectors/{connector_id}/dead-letters/retry"),
    ("GET", "/api/connectors/{connector_id}/pull-runs"), ("POST", "/api/connectors/{connector_id}/pull-now"),
)


def up_kinds() -> tuple:
    from context_compiler.integrations_worker import PULL_KINDS
    return PULL_KINDS


def register_routes(app: Any, get_db: Callable[[], Any], audit_strict: Callable, env: Any = None) -> None:
    def shared() -> bool:
        return getattr(app.state, "install_mode", "local") == "shared"

    def _gate(request: Request, write: bool = False):
        if not core.flag_on(env):
            return None, JSONResponse({"error": "connectors_disabled"}, status_code=404)
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return None, _bad(503, "connectors need the database")
        if write and getattr(db, "read_only", False):
            return None, _bad(503, "no writable database")
        return db, None

    async def _body(request: Request) -> Any:
        try:
            raw = await request.body()
            if len(raw) > MAX_BODY:
                return None
            d = json.loads(raw or b"{}")
            return d if isinstance(d, dict) else None
        except Exception:
            return None

    def _err(e: st.ConnectorError) -> JSONResponse:
        return JSONResponse({"error": e.code, "message": str(e), "errors": e.errors}, status_code=e.status)

    def _actor(request: Request) -> str:
        return str((getattr(request.state, "user", None) or {}).get("sub") or "unknown")

    async def _audited(request: Request, db: Any, op: str, kind: str, cid: str, changed: Any = None) -> bool:
        a = core.op("audit", {"op": op, "kind": kind, "connector_id": cid, "changed": changed or []})
        try:
            await audit_strict(_actor(request), a["action"], cid or kind, request, detail=a["detail"])
            return True
        except Exception:
            return False

    def _workspace_ok(c: Any):
        def ok(ws: str) -> bool:
            r = c.execute("SELECT 1 FROM cc_workspaces WHERE workspace_id = %s AND org_id = %s", (ws, catalog.ORG_DEFAULT)).fetchone()
            return r is not None
        return ok

    def _department_ok(c: Any):
        def ok(dep: str) -> bool:
            r = c.execute("SELECT 1 FROM cc_departments WHERE department_id = %s AND org_id = %s AND status = 'active'",
                          (dep, catalog.ORG_DEFAULT)).fetchone()
            return r is not None
        return ok

    async def _run(db: Any, fn: Callable, write: bool):
        def go():
            with db._pool.connection() as c:
                try:
                    out = fn(c)
                    c.commit() if write else c.rollback()
                    return out
                except Exception:
                    c.rollback()
                    raise
        try:
            return await run_in_threadpool(go)
        except st.ConnectorError as e:
            return _err(e)
        except Exception as e:
            logger.warning("connector request failed: %s", type(e).__name__)
            return _bad(503, "the request could not be completed")

    @app.get("/api/connectors/status")
    def get_status(request: Request):
        """Always answers (even with the flag off) so the page can say why it is off and how to turn it on. No secret, no config."""
        from context_compiler import instance_settings as _is
        setting = str(_is.effective(core.FLAG, env) or "auto").strip().lower()
        setting = setting if setting in ("on", "off", "auto") else "auto"
        return {"enabled": core.flag_on(env), "setting": setting, "shared": shared(), "flag": core.FLAG,
                "reason": "off_setting" if setting == "off" else "auto_shared" if (setting == "auto" and shared()) else ""}

    @app.post("/api/connectors/draft-test")
    async def draft_test(request: Request):
        """Test connection before anything is saved: Rust builds and validates the draft (`preset_draft`), the secret references are
        checked for presence (set or not, never the value), and one synthetic marker event is sent. Nothing is stored; no real data
        leaves. Answers `{ok, errors, secrets: [{name, label, reference, set}], egress, result}`."""
        _, refused = _gate(request)
        if refused is not None:
            return refused
        raw = await _body(request)
        if raw is None:
            return _bad(400, "send a JSON object (at most 32 kB)")
        d = core.op("preset_draft", {"id": str(raw.get("preset", "")), "values": raw.get("values") if isinstance(raw.get("values"), dict) else {}, "shared": shared()})
        if not d["ok"]:
            return JSONResponse({"ok": False, "errors": d["errors"], "secrets": d.get("secrets", [])}, status_code=200)
        secrets = [{**x, "set": core.resolve_secret(x["reference"], env) is not None} for x in d["secrets"]]
        if not await _audited(request, None, "test", d["kind"], ""):
            return _bad(503, "the change could not be audit-logged, so it was not applied")
        res = await run_in_threadpool(core.run_test, d["kind"], d["config"], env)
        target = core.resolved_target(d["kind"], d["config"], env)
        egress = core.op("check_target", {"url": target, "shared": shared()}) if target else {}
        return {"ok": True, "errors": [], "secrets": secrets, "result": res, "egress": {"ok": bool(egress.get("ok", True)), "checked": bool(target)}}

    @app.delete("/api/connectors/{connector_id}/dead-letters")
    async def discard_dead_letters(request: Request, connector_id: str):
        """Discard dead letters (metadata only): one by `?id=`, or all of the connector's."""
        db, refused = _gate(request, write=True)
        if refused is not None:
            return refused
        raw_id = request.query_params.get("id")
        if not await _audited(request, db, "dead_letter", "", connector_id):
            return _bad(503, "the change could not be audit-logged, so it was not applied")

        def f(c):
            if st.get(c, connector_id) is None:
                raise st.ConnectorError("not_found", 404)
            return {"discarded": st.discard_dead_letters(c, connector_id, int(raw_id) if raw_id and raw_id.isdigit() else None)}
        return await _run(db, f, True)

    @app.post("/api/connectors/{connector_id}/dead-letters/retry")
    async def retry_dead_letters(request: Request, connector_id: str):
        """Dead letters hold metadata only, so the events cannot be replayed from them. Retry re-runs the connector's test: the
        outcome is recorded in its health, and a passing test shows the destination is back (a sink can then be backfilled)."""
        return await test_connector(request, connector_id)

    @app.get("/api/connectors/schema")
    def get_schema(request: Request):
        _, refused = _gate(request)
        if refused is not None:
            return refused
        return {**core.schema(), "scope_options": ["org", "department", "workspace"], "shared": shared()}

    @app.get("/api/connectors")
    async def list_connectors(request: Request):
        db, refused = _gate(request)
        if refused is not None:
            return refused
        return await _run(db, lambda c: {"connectors": [st.with_health(c, r) for r in st.list_all(c, catalog.ORG_DEFAULT)]}, False)

    @app.get("/api/connectors/{connector_id}")
    async def get_connector(request: Request, connector_id: str):
        db, refused = _gate(request)
        if refused is not None:
            return refused

        def f(c):
            r = st.get(c, connector_id)
            if r is None or r["org_id"] != catalog.ORG_DEFAULT:
                raise st.ConnectorError("not_found", 404)
            return {"connector": st.with_health(c, r)}
        return await _run(db, f, False)

    @app.post("/api/connectors/from-preset")
    async def create_from_preset(request: Request):
        """Create a connector from a gallery preset: `{preset, name, values}`. Rust builds the config (secret references only);
        the ordinary validation and the audit-first create then apply, so a templated endpoint meets the same egress rules."""
        db, refused = _gate(request, write=True)
        if refused is not None:
            return refused
        raw = await _body(request)
        if raw is None:
            return _bad(400, "send a JSON object (at most 32 kB)")
        built = core.op("preset_build", {"id": str(raw.get("preset", "")), "values": raw.get("values") if isinstance(raw.get("values"), dict) else {}})
        if not built["ok"]:
            return JSONResponse({"error": "invalid_config", "message": "invalid_config", "errors": built["errors"]}, status_code=422)
        body = {"kind": built["kind"], "name": raw.get("name") or built["kind"], "scope": "org", "config": built["config"], "failure_mode": built["failure_mode"]}
        return await _create(request, db, body)

    @app.post("/api/connectors/{connector_id}/backfill")
    async def backfill_connector(request: Request, connector_id: str):
        """Move a sink's cursor: `{from: "beginning"}` replays every event, `{from: "now"}` skips the backlog."""
        db, refused = _gate(request, write=True)
        if refused is not None:
            return refused
        body = await _body(request)
        if body is None or body.get("from") not in ("beginning", "now"):
            return _bad(400, 'send {"from": "beginning"} or {"from": "now"}')
        if not await _audited(request, db, "backfill", "", connector_id):
            return _bad(503, "the change could not be audit-logged, so it was not applied")

        def f(c):
            row = st.get(c, connector_id)
            if row is None or row["kind"] not in ("siem_webhook", "siem_splunk_hec", "siem_file"):
                raise st.ConnectorError("not_found", 404)
            a, g = st.max_ids(c, row)
            cur = core.op("initial_cursor", {"start_from": body["from"], "max_audit": a, "max_guard": g})["cursor"]
            st.get_cursor(c, row)
            st.set_cursor(c, connector_id, cur)
            return {"cursor": json.loads(cur)}
        return await _run(db, f, True)

    @app.post("/api/connectors")
    async def create_connector(request: Request):
        db, refused = _gate(request, write=True)
        if refused is not None:
            return refused
        body = await _body(request)
        if body is None:
            return _bad(400, "send a JSON object (at most 32 kB)")
        return await _create(request, db, body)

    async def _create(request: Request, db: Any, body: dict):
        if not await _audited(request, db, "create", str(body.get("kind", ""))[:64], ""):
            return _bad(503, "the change could not be audit-logged, so it was not applied")
        return await _run(db, lambda c: {"connector": st.with_health(c, st.create(
            c, body, org_id=catalog.ORG_DEFAULT, actor=_actor(request), shared=shared(), workspace_ok=_workspace_ok(c), department_ok=_department_ok(c)))}, True)

    @app.patch("/api/connectors/{connector_id}")
    async def patch_connector(request: Request, connector_id: str):
        db, refused = _gate(request, write=True)
        if refused is not None:
            return refused
        body = await _body(request)
        if body is None:
            return _bad(400, "send a JSON object (at most 32 kB)")
        changed = core.op("changed_fields", {"old": {}, "new": {k: 1 for k in ("name", "config", "failure_mode") if k in body}})
        if not await _audited(request, db, "update", "", connector_id, changed):
            return _bad(503, "the change could not be audit-logged, so it was not applied")

        def f(c):
            row, changed_fields = st.update(c, connector_id, body, actor=_actor(request), shared=shared())
            return {"connector": st.with_health(c, row), "changed": changed_fields}
        return await _run(db, f, True)

    def _toggle(op: str, enabled: bool):
        async def handler(request: Request, connector_id: str):
            db, refused = _gate(request, write=True)
            if refused is not None:
                return refused
            if not await _audited(request, db, op, "", connector_id):
                return _bad(503, "the change could not be audit-logged, so it was not applied")
            return await _run(db, lambda c: {"connector": st.with_health(c, st.set_enabled(c, connector_id, enabled, actor=_actor(request)))}, True)
        return handler

    app.post("/api/connectors/{connector_id}/enable")(_toggle("enable", True))
    app.post("/api/connectors/{connector_id}/disable")(_toggle("disable", False))

    @app.delete("/api/connectors/{connector_id}")
    async def delete_connector(request: Request, connector_id: str):
        db, refused = _gate(request, write=True)
        if refused is not None:
            return refused
        if not await _audited(request, db, "delete", "", connector_id):
            return _bad(503, "the change could not be audit-logged, so it was not applied")

        def f(c):
            if st.get(c, connector_id) is None:
                raise st.ConnectorError("not_found", 404)
            st.delete(c, connector_id)
            return {"deleted": True}
        return await _run(db, f, True)

    @app.post("/api/connectors/{connector_id}/test")
    async def test_connector(request: Request, connector_id: str):
        """One synthetic marker event; the answer is `{ok, latency_bucket, error_class}` and nothing the destination said."""
        db, refused = _gate(request, write=True)
        if refused is not None:
            return refused
        if not await _audited(request, db, "test", "", connector_id):
            return _bad(503, "the change could not be audit-logged, so it was not applied")

        def f(c):
            row = st.get(c, connector_id)
            if row is None:
                raise st.ConnectorError("not_found", 404)
            res = core.run_test(row["kind"], row["config"], env)
            st.record_result(c, row, delivered=res["ok"], error_class=res["error_class"])
            return {"result": res}
        return await _run(db, f, True)

    @app.get("/api/connectors/{connector_id}/pull-runs")
    async def get_pull_runs(request: Request, connector_id: str):
        """The run history of a usage-pull connector (metadata only: window, counts, outcome, error class)."""
        db, refused = _gate(request)
        if refused is not None:
            return refused
        from context_compiler import usage_pull as up

        def f(c):
            r = st.get(c, connector_id)
            if r is None or r["org_id"] != catalog.ORG_DEFAULT or r["kind"] not in up_kinds():
                raise st.ConnectorError("not_found", 404)
            return {"runs": up.runs(c, connector_id)}
        return await _run(db, f, False)

    @app.post("/api/connectors/{connector_id}/pull-now")
    async def pull_now(request: Request, connector_id: str):
        """Pull now, outside the schedule (audited first). Reads the same window a scheduled run would; answers the run's summary."""
        db, refused = _gate(request, write=True)
        if refused is not None:
            return refused
        from context_compiler import usage_pull as up
        if not await _audited(request, db, "pull", "", connector_id):
            return _bad(503, "the change could not be audit-logged, so it was not applied")

        def f(c):
            r = st.get(c, connector_id)
            if r is None or r["org_id"] != catalog.ORG_DEFAULT or r["kind"] not in up_kinds():
                raise st.ConnectorError("not_found", 404)
            return {"result": up.run(c, r, env=env, trigger="manual")}
        return await _run(db, f, True)

    @app.get("/api/connectors/{connector_id}/dead-letters")
    async def get_dead_letters(request: Request, connector_id: str):
        db, refused = _gate(request)
        if refused is not None:
            return refused
        return await _run(db, lambda c: {"dead_letters": st.dead_letters(c, connector_id)}, False)
