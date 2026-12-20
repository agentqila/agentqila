"""`GET /api/system/map`: how this install's pieces connect (the System map page and the Overview card).

Rust builds the map (`cc-policy::system_map`): layers, nodes with their status and plain-words reason, edges that say what
flows and under which privacy mode, and the gaps. This module only gathers the live facts the Rust code cannot reach
(proxy reachability, 24 hour run counts, applications, connectors, model roles, open incidents) and passes them in. Every
read is best effort: a fact that cannot be read is left out and the map shows it as `unknown`, never as fine. Figures
and names only, never content, keys or connector config. Scope: the caller's workspace (shared mode) or the whole local
install; permission `read`."""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import _core

logger = logging.getLogger("context_compiler.system_map_api")

ROUTES = (("GET", "/api/system/map"),)


def _try(name: str, fn: Callable[[], Any]) -> Any:
    """The fact, or None when it cannot be read (logged by exception type only)."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - a fixed note, never driver text
        logger.warning("system map: %s could not be read: %s", name, type(e).__name__)
        return None


def build(state_input: dict, facts: dict) -> dict:
    """The map for a Feature Map state input and the facts (Rust)."""
    return json.loads(_core.system_map_json(json.dumps({**state_input, "facts": facts})))


def connector_facts(db: Any, env: Optional[dict] = None) -> Optional[dict]:
    """{"items": [{name, kind, family, state}]} from the connector framework, or None when it is off or unreadable."""
    from context_compiler import catalog
    from context_compiler import integrations_core as core
    from context_compiler import integrations_store as st
    if not core.flag_on(env) or db is None or not hasattr(db, "_pool"):
        return None
    families = {k["kind"]: k.get("family", "") for k in (core.schema().get("kinds") or [])}
    with db._pool.connection() as c:
        try:
            rows = [st.with_health(c, r) for r in st.list_all(c, catalog.ORG_DEFAULT)]
        finally:
            c.rollback()
    return {"items": [{"name": str(r["name"]), "kind": str(r["kind"]), "family": families.get(r["kind"], ""),
                       "state": str((r.get("health") or {}).get("state") or "unknown")} for r in rows]}


def _scalar(db: Any, sql: str, params: tuple = ()) -> int:
    with db._pool.connection() as c:
        try:
            return int(c.execute(sql, params).fetchone()[0])
        finally:
            c.rollback()


def register_routes(app: Any, get_db: Callable[[], Any], state_input: Callable[[Request], dict], proxy_status: Callable[[], Any],
                    runs_filter: Callable[[], Optional[dict]], scoped_workspace: Callable, judging_inputs: Callable[[str], tuple]) -> None:
    def gather(request: Request, shared: bool) -> dict:
        db = get_db()
        since = datetime.now(timezone.utc) - timedelta(hours=24)
        f = _try("scope", runs_filter)
        facts: dict = {}
        st = _try("proxy", proxy_status)
        if isinstance(st, dict):
            rec = st.get("recording") if isinstance(st.get("recording"), dict) else {}
            facts["proxy"] = {"reachable": bool(st.get("reachable")), "store_content": rec.get("store_content")}
        if db is None or not hasattr(db, "_pool"):
            return facts
        split = _try("path split", lambda: db.query_path_split(since, f))
        if isinstance(split, dict) and split.get("available"):
            facts["paths"] = [{"path": p["path"], "runs": p["runs"], "requests": p["requests"]} for p in split["paths"]]
            facts["cost_24h_usd"] = (split.get("totals") or {}).get("cost_usd")
        facts["clients"] = _try("clients", lambda: db.query_client_counts(since, f))
        facts["connectors"] = _try("connectors", lambda: connector_facts(db))
        if shared:
            facts["workspaces"] = _try("workspaces", lambda: _scalar(db, "SELECT COUNT(*) FROM cc_workspaces WHERE status = 'active'"))
        ws, refused = None, None
        try:
            ws, refused = scoped_workspace(request)
        except Exception as e:  # noqa: BLE001
            logger.warning("system map: workspace could not be resolved: %s", type(e).__name__)
        if ws and refused is None:
            def apps():
                from context_compiler import application_store as a
                with db._pool.connection() as c:
                    try:
                        rows = a.list_applications(c, ws)
                    finally:
                        c.rollback()
                mode = lambda r: {"both": "hybrid"}.get(r.get("integration_mode"), r.get("integration_mode"))  # noqa: E731
                return {"total": len(rows), **{k: sum(1 for r in rows if mode(r) == k) for k in ("proxy", "embedded", "hybrid")}}
            facts["applications"] = _try("applications", apps)
            facts["incidents_open"] = _try("incidents", lambda: _scalar(
                db, "SELECT COUNT(*) FROM cc_incidents WHERE workspace_id = %s AND status <> 'resolved'", (ws,)))
            inputs = _try("privacy mode", lambda: judging_inputs(ws))
            if inputs:
                facts["privacy_mode"] = inputs[0]

            def models():
                from context_compiler import eval_judging as ejs
                from context_compiler import models_store as ms
                with db._pool.connection() as c:
                    try:
                        values, sources = ms.settings_values(os.environ, ejs.load_row(c, ws)["settings"], inputs[2] if inputs else "content")
                    finally:
                        c.rollback()
                eff = ms.effective(values, sources, None)
                return [{"role": b["role"], "model": b.get("model") or ""} for b in eff["bindings"] if b.get("active")]
            facts["models"] = _try("model roles", models)
        return {k: v for k, v in facts.items() if v is not None}

    app.state.system_facts = gather  # the same best-effort facts feed the Get started checklist (onboarding_api)

    @app.get("/api/system/map")
    async def get_system_map(request: Request):
        """The System map: layers (Sources, Enforce, Record, Review, Integrate, Extend) with real status, reasons and links;
        edges with what flows; gaps. Read permission; scoped to the caller's workspace in a shared install."""
        shared = getattr(app.state, "install_mode", "local") == "shared"
        inp = await run_in_threadpool(lambda: state_input(request))
        facts = await run_in_threadpool(lambda: gather(request, shared))
        out = build(inp, facts)
        out["scope"] = "workspace" if shared else "install"
        return out
