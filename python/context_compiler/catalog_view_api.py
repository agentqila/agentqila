"""The Context catalog page's own REST endpoints: the level picker, the "Rolled up from below" table, policy locks and
exceptions, and the registry writes (withhold a shadow name, retire an unused agent).

Documented in docs/api/catalog.md (a test keeps every route listed there). Every decision is Rust's (`cc-catalog`
`level_view` and `policy_model`, through `policy_store.level_view` / `policy_store.model`); this module reads facts,
asks, stores and audits. Registered by `catalog_api.register_routes` with its `read` / `write` / `record` helpers, so the
visibility rules, the admin gate and the audit trail are the same as every other catalog route.
"""
from __future__ import annotations

import time
from typing import Any

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import catalog
from context_compiler import catalog_store as store
from context_compiler import policy_store

#: The routes this module registers (method, path); docs/api/catalog.md must list each one.
ROUTES = (
    ("GET", "/api/catalog/levels"),
    ("GET", "/api/catalog/rollup"),
    ("GET", "/api/catalog/policy-locks"),
    ("PUT", "/api/admin/catalog/policy-locks"),
    ("DELETE", "/api/admin/catalog/policy-locks"),
    ("POST", "/api/policy/exceptions"),
    ("GET", "/api/policy/exceptions"),
    ("POST", "/api/policy/exceptions/{exception_id}/approve"),
    ("POST", "/api/policy/exceptions/{exception_id}/deny"),
    ("POST", "/api/policy/exceptions/{exception_id}/revoke"),
    ("POST", "/api/admin/catalog/registry/withhold"),
    ("DELETE", "/api/admin/catalog/registry/withhold/{asset_id}"),
    ("DELETE", "/api/admin/catalog/registry/agents/{asset_id}"),
)

#: Routes that exist already and gained a parameter or fields (documented next to the new ones).
EXTENDED = (
    ("GET", "/api/catalog/registry"),
    ("GET", "/api/catalog/health"),
    ("GET", "/api/catalog/assets/{asset_id}/effective-policy"),
)

#: Refusal codes of Rust that mean "the thing asked for is not in the state it needs" (409), not a bad request (400).
_CONFLICT = {"not_pending", "not_approved", "expired", "self_approval", "not_shadow", "not_withheld", "not_unused",
             "kind_not_withholdable", "not_agent", "no_registration"}


def register(app: Any, ctx: Any) -> None:
    """`ctx` carries catalog_api's `read`, `write`, `record`, `mode`, `cache` closures."""
    from context_compiler import catalog_api as ca
    from context_compiler import usage_registry as ur
    from context_compiler import view_level

    bad, ok = ca._bad, ca._ok

    async def aread(fn, request=None):
        return await run_in_threadpool(ctx.read, fn, request)

    def refusal(e: policy_store.PolicyRefused):
        body = {"error": e.code, "text": e.text}
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=409 if e.code in _CONFLICT else 400, content=body)

    def is_admin() -> bool:
        # whoever may decide an exception (the `config` action: the same gate as approve / deny / revoke) sees every request;
        # the core decides it, never a role name compared here
        from context_compiler.dashboard import permissions
        return "config" in permissions.effective_permissions(ca._principal_dict())

    def me() -> str:
        return str(ca._principal_dict().get("sub") or "unknown")

    def tree_nodes(snap, who) -> list:
        return [{"id": n["id"], "parent": n.get("parent"), "name": n["name"]} for n in ca._tree(snap, who)]

    def scope_of(snap, who, node: str):
        """(namespaces the caller may read under `node`, level, error response). `node` empty is the whole organization."""
        readable = ca._readable_namespaces(snap, who)
        if not node:
            return readable, "org", None
        if not ca.NODE_ID.match(node):
            return None, None, bad(400, "invalid node")
        nodes = tree_nodes(snap, who)
        try:
            out = policy_store.level_view({"op": "scope", "nodes": nodes, "node": node})
        except RuntimeError as e:
            return None, None, bad(404 if str(e) == "unknown_node" else 503, "no such node" if str(e) == "unknown_node" else "catalog read failed")
        keep = set(out["namespaces"])
        return [n for n in readable if n in keep], out["level"], None

    # ---- level picker ----

    @app.get("/api/catalog/levels")
    def catalog_levels(request: Request, node: str = ""):
        """The hierarchy levels (organization, catalog, namespace) with their nodes and counts, for the level picker.
        Each node carries `subtitle` ("12 assets in 3 namespaces"). Counts cover only the schemas the caller may read."""
        if node and not ca.NODE_ID.match(node):
            return bad(400, "invalid node")

        def build(conn, snap, who):
            readable = ca._readable_namespaces(snap, who)
            counts = dict(conn.execute("SELECT namespace_id, COUNT(*) FROM cc_assets WHERE namespace_id = ANY(%s) GROUP BY 1",
                                       (readable,)).fetchall()) if readable else {}
            out = policy_store.level_view({"op": "levels", "nodes": tree_nodes(snap, who), "node": node or None,
                                           "readable": readable, "asset_counts": {k: int(v) for k, v in counts.items()}})
            return {**out, "mode": ctx.mode()}

        out, err = ctx.read(build, request)
        return err or ok(out)

    # ---- rolled up from below ----

    @app.get("/api/catalog/rollup")
    def catalog_rollup(request: Request, node: str = ""):
        """One row per child of `node` (default: the organization): its health tiles, a `severity` (none, ok, low, medium,
        high) and the `impact` of what fails (assets needing attention, their calls and cost in 30 days)."""
        def build(conn, snap, who):
            import time as _time
            ns, _level, err = scope_of(snap, who, node)
            if err is not None:
                return err
            org_wide = ctx.mode() == "local" or ca._decide(snap, who, catalog.ORG_DEFAULT, "read")
            lv = view_level.current_set()
            traffic = bool(org_wide or lv is not None)
            now = int(_time.time())
            nodes = tree_nodes(snap, who)
            target = node or next((n["id"] for n in nodes if n["id"].startswith("org_")), catalog.ORG_DEFAULT)
            try:
                out = policy_store.level_view({
                    "op": "rollup", "nodes": nodes, "node": target, "now_s": now, "traffic_shown": traffic,
                    "observed": ur.observed_facts(conn, now, lv) if traffic else [],
                    "registered": ur.registered_facts(conn, ns, False, with_namespace=True)})
            except RuntimeError as e:
                if "unknown_node" in str(e):  # a caller who sees no node (no workspace) or names one they cannot see
                    return bad(404, "no such node")
                raise
            return {**out, "mode": ctx.mode(), "window_days": ur.WINDOW_DAYS}

        out, err = ctx.read(build, request)
        if err is not None:
            return err
        return out if hasattr(out, "status_code") else ok(out)

    # ---- locks ----

    @app.get("/api/catalog/policy-locks")
    def catalog_policy_locks(request: Request, node: str = ""):
        """The policy locks set on a node (or every node the caller can see): setting key, mandatory or the level it may be
        overridden to, who set it and when."""
        if node and not ca.NODE_ID.match(node):
            return bad(400, "invalid node")

        def build(conn, snap, who):
            visible = {n["id"] for n in ca._tree(snap, who)}
            if node and node not in visible:
                return None
            rows = [r for r in policy_store.locks_listing(conn, node or None) if r["node_id"] in visible]
            return {"locks": rows, "keys": policy_store.model({"op": "keys"})["keys"],
                    "levels": policy_store.model({"op": "keys"})["levels"]}

        out, err = ctx.read(build, request)
        if err:
            return err
        return ok(out) if out is not None else bad(404, "no such node")

    @app.put("/api/admin/catalog/policy-locks")
    async def admin_put_policy_lock(request: Request):
        """Set the lock of one setting on a node: body `{node_id, key, mandatory}` or `{node_id, key, overridable_to}`.
        Needs `manage` on the node; Rust validates (the override level must be below the node)."""
        body, err = await ca._json_body(request)
        if err:
            return err
        node_id, key = body.get("node_id"), body.get("key")
        if not isinstance(node_id, str) or not ca.NODE_ID.match(node_id):
            return bad(400, "invalid node_id")
        if not isinstance(key, str):
            return bad(400, "invalid key")
        mandatory = body.get("mandatory", False)
        to = body.get("overridable_to")
        if not isinstance(mandatory, bool) or (to is not None and not isinstance(to, str)):
            return bad(400, "mandatory must be true or false and overridable_to a level name")

        def do(conn, actor):
            try:
                return policy_store.lock_set(conn, node_id, key, mandatory, to, actor)
            except policy_store.PolicyRefused as e:
                return e
            except LookupError:
                return None

        out, err = await run_in_threadpool(ctx.write, do, node_id)
        if err:
            return err
        if isinstance(out, policy_store.PolicyRefused):
            return refusal(out)
        if out is None:
            return bad(404, "no such node")
        await ctx.record(request, "policy_lock_set", node_id, f"key={key} mandatory={mandatory} overridable_to={to}")
        return {"ok": True, "lock": out}

    @app.delete("/api/admin/catalog/policy-locks")
    async def admin_delete_policy_lock(request: Request, node_id: str = "", key: str = ""):
        """Remove the lock of one setting on a node (query `node_id`, `key`). Needs `manage` on the node."""
        if not ca.NODE_ID.match(node_id or ""):
            return bad(400, "invalid node_id")
        out, err = await run_in_threadpool(ctx.write, lambda c, actor: policy_store.lock_delete(c, node_id, key), node_id)
        if err:
            return err
        if not out:
            return bad(404, "no such lock")
        await ctx.record(request, "policy_lock_delete", node_id, f"key={key}")
        return {"ok": True}

    # ---- exceptions ----

    def asset_visible(conn, snap, who, asset_id):
        """The asset row when the caller may read it (the effective-policy rule), else None."""
        asset = store.asset_get(conn, asset_id)
        if asset is None or asset["namespace_id"] not in {n["id"] for n in ca._tree(snap, who)}:
            return None
        if isinstance(who, ca._WorkspaceView) and catalog.core_supports_assets():
            return asset if who.asset_answer(asset_id, "read")["allowed"] else None
        return asset if ca._decide(snap, who, asset["namespace_id"], "read") else None

    @app.post("/api/policy/exceptions")
    async def request_exception(request: Request):
        """Ask for an exception to a locked setting of one asset: body `{asset_id, key, reason, expires_s}` (`expires_s`: epoch
        seconds, at most 365 days ahead). Any caller who can read the asset may ask; it stays `pending` until an admin who
        manages the asset's schema approves or denies it."""
        body, err = await ca._json_body(request)
        if err:
            return err
        aid = body.get("asset_id")
        if not isinstance(aid, str) or not store.ASSET_ID.match(aid):
            return bad(400, "invalid asset_id")
        found, err = await aread(lambda conn, snap, who: asset_visible(conn, snap, who, aid) is not None, request)
        if err:
            return err
        if not found:
            return bad(404, "no such asset, or it is not visible to you")

        def do(conn, actor):
            try:
                return policy_store.exception_request(conn, aid, body.get("key"), body.get("reason"), body.get("expires_s"), actor)
            except policy_store.PolicyRefused as e:
                return e

        out, err = await run_in_threadpool(ctx.write, do)
        if err:
            return err
        if isinstance(out, policy_store.PolicyRefused):
            return refusal(out)
        await ctx.record(request, "policy_exception_request", aid, f"id={out['id']} key={out['key']} expires_s={out['expires_s']}")
        return {"ok": True, "exception": out}

    @app.get("/api/policy/exceptions")
    def list_exceptions(request: Request, asset_id: str = "", status: str = ""):
        """Exceptions, newest first, each with `state` (pending, approved, denied, revoked, expired) and `days_left`. An admin
        sees every request; anyone else sees only their own. Filter by `asset_id` and `status`."""
        if asset_id and not store.ASSET_ID.match(asset_id):
            return bad(400, "invalid asset_id")
        if status and status not in ("pending", "approved", "denied", "revoked"):
            return bad(400, "unknown status")
        admin, who_am_i = is_admin(), me()
        out, err = ctx.read(lambda conn, snap, who: {"exceptions": policy_store.exceptions_list(
            conn, asset_id or None, status or None, None if admin else who_am_i)}, request)
        return err or ok({**out, "scope": "all" if admin else "own"})

    def decide_route(action: str):
        async def route(exception_id: str, request: Request):
            if not exception_id.startswith("pex_") or len(exception_id) > 40:
                return bad(404, "no such exception")
            body = {}
            if request.headers.get("content-length", "0") not in ("", "0"):
                body, err = await ca._json_body(request)
                if err:
                    return err
            note = body.get("note", "")
            if not isinstance(note, str):
                return bad(400, "note must be text")
            cur, err = await aread(lambda conn, snap, who: policy_store.exception_get(conn, exception_id), request)
            if err:
                return err
            if cur is None:
                return bad(404, "no such exception")

            def do(conn, actor):
                try:
                    return policy_store.exception_decide(conn, exception_id, action, actor, note, ctx.mode() == "local")
                except policy_store.PolicyRefused as e:
                    return e

            out, err = await run_in_threadpool(ctx.write, do, cur["asset_id"])
            if err:
                return err
            if isinstance(out, policy_store.PolicyRefused):
                return refusal(out)
            if out is None:
                return bad(404, "no such exception")
            await ctx.record(request, f"policy_exception_{action}", cur["asset_id"], f"id={exception_id} key={cur['key']} note={note[:200]}")
            return {"ok": True, "exception": out}
        route.__name__ = f"policy_exception_{action}"
        route.__doc__ = {"approve": "Approve a pending exception: the asset's locked setting may then be changed until it expires.",
                         "deny": "Deny a pending exception.",
                         "revoke": "Revoke an approved exception before it expires."}[action] + \
            " Admin only, and `manage` on the asset's schema. Optional body `{note}`. 409 with Rust's reason when the request is not in a state that allows it (including deciding your own request in shared mode)."
        return route

    for action in ("approve", "deny", "revoke"):
        app.post(f"/api/policy/exceptions/{{exception_id}}/{action}")(decide_route(action))

    # ---- registry writes ----

    async def registry_row(request: Request, kind: str, name: str):
        """The row of the registry for (kind, name) and the namespace the caller may register in; (row, ns, error)."""
        def build(conn, snap, who):
            import time as _time
            readable = ca._readable_namespaces(snap, who)
            org_wide = ctx.mode() == "local" or ca._decide(snap, who, catalog.ORG_DEFAULT, "read")
            lv = view_level.current_set()
            now = int(_time.time())
            out = ur.assess(ur.observed_facts(conn, now, lv) if (org_wide or lv is not None) else [],
                            ur.registered_facts(conn, readable, bool(org_wide)), now)
            row = next((r for r in out["rows"] if r["kind"] == kind and r["name"] == name), None)
            ns = next((n for n in (["ns_default"] + list(readable)) if n in readable and ca._decide(snap, who, n, "manage")), None)
            return row, ns
        out, err = await aread(build, request)
        return (None, None, err) if err else (out[0], out[1], None)

    @app.post("/api/admin/catalog/registry/withhold")
    async def registry_withhold(request: Request):
        """Withhold one unregistered tool or MCP server by name: body `{kind, name, reason?, namespace_id?}`. The name is
        registered in `namespace_id` (default: the schema you manage) as quarantined, so the gate refuses it and the registry
        shows it Withheld. Only a shadow row of kind tool or mcp_server can be withheld. Reverse it with
        `DELETE /api/admin/catalog/registry/withhold/{asset_id}`."""
        body, err = await ca._json_body(request)
        if err:
            return err
        kind, name, reason = body.get("kind"), body.get("name"), body.get("reason") or ""
        if kind not in ur.KINDS or not isinstance(name, str) or not name or len(name) > 128 or not isinstance(reason, str):
            return bad(400, "kind must be tool, mcp_server or agent, name a tool name, reason text")
        row, ns_default, err = await registry_row(request, kind, name)
        if err:
            return err
        decision = policy_store.level_view({"op": "withhold_decide", "row": {"kind": kind, "status": row["status"] if row else "unknown"}})
        if decision.get("allowed") is not True:
            return refusal(policy_store.PolicyRefused(decision["reason"], decision["text"]))
        ns = body.get("namespace_id") or ns_default
        if not isinstance(ns, str) or not ns.startswith("ns_") or not ca.NODE_ID.match(ns):
            return bad(400, "invalid namespace_id")
        withdrew: dict = {}
        out, err = await run_in_threadpool(ctx.write, lambda c, actor: store.withhold_shadow(c, ns, kind, name, actor, reason[:200]), ns, withdrew)
        if err:
            return err
        return await ctx.answer(request, withdrew, "tool_withhold", out, f"namespace={ns} kind={kind} name={name}",
                                {"ok": True, "asset_id": out}, plain="tool_withhold")

    @app.delete("/api/admin/catalog/registry/withhold/{asset_id}")
    async def registry_unwithhold(asset_id: str, request: Request):
        """Reverse a withhold: the name goes back to shadow (its quarantined registration is removed). Only a quarantined
        tool or MCP server registration can be released this way."""
        if not store.ASSET_ID.match(asset_id):
            return bad(404, "no such registration")
        def facts(conn, snap, who):
            from context_compiler import rls
            with rls.unscoped(conn):  # the migration marker table is install-wide: read as the login role
                ready = store.governance_e1_ready(conn)
            return store.asset_get(conn, asset_id), (store.asset_governance(conn, asset_id) if ready else None)

        cur, err = await aread(facts, request)
        if err:
            return err
        if cur[0] is None or cur[0]["kind"] not in ("tool", "mcp_server"):
            return bad(404, "no such registration")
        decision = policy_store.level_view({"op": "unwithhold_decide", "row": {"approval": (cur[1] or {}).get("status", "")}})
        if decision.get("allowed") is not True:
            return refusal(policy_store.PolicyRefused(decision["reason"], decision["text"]))
        withdrew: dict = {}
        out, err = await run_in_threadpool(ctx.write, lambda c, actor: store.unwithhold(c, asset_id, actor), asset_id, withdrew)
        if err:
            return err
        if not out:
            return bad(404, "no such registration")
        return await ctx.answer(request, withdrew, "tool_unwithhold", asset_id, "", {"ok": True}, plain="tool_unwithhold")

    @app.delete("/api/admin/catalog/registry/agents/{asset_id}")
    async def registry_retire_agent(asset_id: str, request: Request):
        """Retire a registered agent that nothing called in the last 30 days: its registration is removed (register it again to
        undo). 409 when it was used in the window (Rust decides from the same rows as the registry), 404 for an unknown
        or non-agent asset."""
        if not store.ASSET_ID.match(asset_id):
            return bad(404, "no such agent registration")

        def build(conn, snap, who):
            import time as _time
            asset = store.asset_get(conn, asset_id)
            if asset is None or asset["kind"] != "agent" or asset["namespace_id"] not in ca._readable_namespaces(snap, who):
                return None
            lv = view_level.current_set()
            org_wide = ctx.mode() == "local" or ca._decide(snap, who, catalog.ORG_DEFAULT, "read")
            now = int(_time.time())
            out = ur.assess(ur.observed_facts(conn, now, lv) if (org_wide or lv is not None) else [],
                            ur.registered_facts(conn, [asset["namespace_id"]], False), now)
            row = next((r for r in out["rows"] if r["asset_id"] == asset_id), None)
            return {"status": row["status"] if row else "registered", "traffic": bool(org_wide or lv is not None)}

        facts, err = await aread(build, request)
        if err:
            return err
        if facts is None:
            return bad(404, "no such agent registration")
        if not facts["traffic"]:
            return refusal(policy_store.PolicyRefused("not_unused", "Usage is not visible to you, so it cannot be shown to be unused."))
        decision = policy_store.level_view({"op": "retire_decide", "row": {"kind": "agent", "status": facts["status"], "has_asset": True}})
        if decision.get("allowed") is not True:
            return refusal(policy_store.PolicyRefused(decision["reason"], decision["text"]))
        out, err = await run_in_threadpool(ctx.write, lambda c, actor: store.retire_agent_asset(c, asset_id, actor), asset_id)
        if err:
            return err
        if not out:
            return bad(404, "no such agent registration")
        await ctx.record(request, "agent_retire", asset_id, "unused 30 days")
        return {"ok": True}
