"""Tool registry, tool access and tool policy routes of C3 R2 slice 2 (spec 7.1). Registered by dashboard/server.py
with one call (register_routes); every route is in ROUTE_PERMISSIONS and ROUTE_SCOPES (the ScopeGuard has already
checked membership or org admin before a handler runs). Every verdict is cc-catalog's `tool_filter` (a `tool` row)
or `server_filter` (an `mcp_server` row) (Rust) on the caller's own chain, from a snapshot carrying the registry and
the policy; which registrations govern nothing is the snapshot's `skipped` (Rust's `Registry::skipped`). This module
reads and writes rows through
tool_access_store. Every write writes one audit row (actor, action, target ids, acknowledgement counts; never a
description). A write that withdraws access waits for the proxy replicas (identity.wait_for_ack) and answers
`replicas: {"acked", "pending"}`. Errors are fixed messages.

`GET /api/w/{workspace_id}/tools` answers exactly one shape:

    {"tools": [{"asset_id", "kind": "tool" | "mcp_server", "name", "catalog_id", "catalog_name", "namespace_id",
                "namespace_name", "verdict": "allowed" | <reason code>, "chain_failed": int | null}],
     "policy": {"unregistered_tools": "allow" | "withhold"}, "policy_version": int}
"""
from __future__ import annotations

import logging
import re
import threading
from typing import Any, Awaitable, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import catalog
from context_compiler import catalog_store
from context_compiler import tool_access_store as tstore
from context_compiler import workspace_mode
from context_compiler import workspace_store as ws_store
from context_compiler.catalog_api import _bad, _json_body, _principal_dict

logger = logging.getLogger("context_compiler.tool_access_api")

MAX_ROWS = 1000
WS_ID = re.compile(r"^ws_[A-Za-z0-9_]{1,45}$")
NS_ID = re.compile(r"^ns_[a-z0-9_]{1,44}$")
ASSET_ID = re.compile(r"^asset_[A-Za-z0-9_]{1,42}$")

Audit = Callable[[str, str, str, Any, str], Awaitable[None]]  # (actor, action, resource, request, detail)


class _ToolSnapshotCache:
    """One contract 3 snapshot (hierarchy, workspaces, bindings, registry, policy; in shared mode the assets of
    contract 5 too) per cc_catalog_meta.version: every registry, policy, grant, binding, membership and asset write
    bumps it. Read in one transaction (the caller's)."""

    def __init__(self, mode: str):
        self.mode = mode
        self._lock = threading.Lock()
        self._entry: Optional[tuple] = None  # (version, snapshot, policy)

    def invalidate(self) -> None:
        """Drop the snapshot (a `catalog` move from a `scale.SnapshotHub`). `get` already checks the version in the
        caller's transaction on every call (never stale), so this only frees the memory sooner."""
        with self._lock:
            self._entry = None

    def register(self, hub: Any) -> None:
        """Register with a `scale.SnapshotHub` (kind `catalog`)."""
        hub.register("catalog", self.invalidate)

    def get(self, conn: Any) -> tuple:
        """(snapshot, policy, version); raises catalog.CatalogError when the rows do not form a snapshot."""
        version = catalog_store.hierarchy_version(conn)
        with self._lock:
            if self._entry is not None and self._entry[0] == version:
                return self._entry[1], self._entry[2], version
        version, nodes = catalog_store.read_nodes(conn)
        workspaces, bindings = ws_store.read_workspaces(conn)
        registry, policy, _ = tstore.read_registry(conn)
        shared = self.mode == "shared" and catalog.core_supports_assets()
        assets = catalog_store.read_assets(conn, nodes) if shared else None
        snap = catalog.snapshot(self.mode, nodes, version, workspaces, bindings, registry, policy, assets=assets)
        with self._lock:
            self._entry = (version, snap, policy)
        return snap, policy, version


def verdicts(snap: Any, chain: Any, workspace: str, rows: list) -> list:
    """Each registration row with its `verdict` (`allowed` or the reason code) and `chain_failed`, as the proxy
    decides a request carrying it: one `catalog.tool_filter` call (Rust) over the `tool` rows' names and one
    `catalog.server_filter` call over the `mcp_server` rows' names (a server attached whole). A name the answer does
    not decide reads as withheld (`engine_error`)."""
    def decided(fn, kind: str) -> tuple:
        names = [r["name"] for r in rows if r["kind"] == kind]
        if not names:
            return set(), {}
        out = fn(snap, chain, workspace, names)
        return (set(out.get("allowed") or ()),
                {w.get("key"): w for w in out.get("withheld") or () if isinstance(w, dict)})

    by_kind = {"tool": decided(catalog.tool_filter, "tool"), "mcp_server": decided(catalog.server_filter, "mcp_server")}
    answer = []
    for r in rows:
        allowed, withheld = by_kind.get(r["kind"], (set(), {}))
        w = withheld.get(r["name"])
        if r["name"] in allowed and w is None:
            verdict, failed = "allowed", None
        elif w is not None:
            verdict, failed = str(w.get("reason") or "engine_error"), w.get("chain_failed")
        else:
            verdict, failed = "engine_error", None
        answer.append({"asset_id": r["asset_id"], "kind": r["kind"], "name": r["name"],
                       "catalog_id": r["catalog_id"], "catalog_name": r["catalog"],
                       "namespace_id": r["namespace_id"], "namespace_name": r["namespace"],
                       "verdict": verdict, "chain_failed": failed if isinstance(failed, int) else None})
    return answer


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Audit] = None) -> None:
    def mode() -> str:
        """The mode Rust decides tool and workspace questions in: shared, also for a local install with the workspace
        hierarchy on (membership and workspace admin by the shared path, one organization)."""
        return workspace_mode.decision_mode(app)

    def cache() -> _ToolSnapshotCache:
        # a local install with the hierarchy on keeps its shared-path snapshot apart from the A2A gateway's local one
        attr = "tool_snapshot_cache" if mode() == getattr(app.state, "install_mode", "local") else "tool_ws_snapshot_cache"
        c = getattr(app.state, attr, None)
        if c is None or c.mode != mode():
            c = _ToolSnapshotCache(mode())
            setattr(app.state, attr, c)
        return c

    def me() -> str:
        return str(_principal_dict().get("sub") or "")

    def read(fn):
        """fn(conn) on a pooled connection, rolled back; (result, None) or (None, error response)."""
        db = get_db()
        if db is None:
            return None, _bad(503, "No database")
        try:
            with db._pool.connection() as conn:
                out = fn(conn)
                conn.rollback()
                return out, None
        except catalog.CatalogError:
            return None, _bad(503, "tool policy unavailable")
        except Exception as e:
            logger.warning("tool access read failed: %s", type(e).__name__)
            return None, _bad(503, "tool access read failed")

    def write(fn):
        """fn(conn, actor) in one transaction; (result, replicas or None, None) or (None, None, error response). A
        result of None is a missing target (rolled back; 404 by the caller). When the write withdrew access (the
        auth epoch moved) wait for the replicas to acknowledge it after commit."""
        from context_compiler import identity
        db = get_db()
        if db is None:
            return None, None, _bad(503, "No database")
        if getattr(db, "read_only", False):
            return None, None, _bad(403, "dashboard is read-only")
        actor = me() or "unknown"
        try:
            with db._pool.connection() as conn:
                before = ws_store.current_epoch(conn)
                out = fn(conn, actor)
                after = ws_store.current_epoch(conn)
                if out is None:
                    conn.rollback()
                    return None, None, None
                conn.commit()
        except catalog_store.ConnectorOwned:  # a connector's catalog is its mirror
            return None, None, _bad(409, "connector_owned")
        except tstore.ToolAccessWriteError as e:
            return None, None, _bad(400, str(e))
        except Exception as e:
            logger.warning("tool access write failed: %s", type(e).__name__)
            return None, None, _bad(503, "tool access write failed")
        replicas = None
        if after != before:
            try:
                replicas = identity.wait_for_ack(db._pool.connection, after)
            except Exception as e:
                logger.warning("replica acknowledgement failed: %s", type(e).__name__)
                replicas = {"acked": 0, "pending": -1}
        return out, replicas, None

    async def record(request: Request, action: str, resource: str, detail: str, replicas: Optional[dict]) -> None:
        if audit is None:
            return
        if replicas is not None:
            detail = (detail + " " if detail else "") + f"acked={replicas['acked']} pending={replicas['pending']}"
        try:
            await audit(me() or "unknown", action, resource, request, detail[:1000])
        except Exception as e:  # auditing never breaks a committed write's answer
            logger.warning("tool access audit failed: %s", type(e).__name__)

    def chain_and_admin(conn: Any, snap: Any, workspace_id: str) -> tuple:
        """(the caller's principal2, whether they administer the workspace): Rust's answers in shared mode."""
        from context_compiler.dashboard import scope
        p = _principal_dict()
        who2 = scope.principal_of(conn, p)[1]
        if mode() == "shared":
            return who2, bool(catalog.ws_admin(snap, who2, workspace_id))
        return who2, p.get("role") == "admin"

    # ── Inside a workspace (ws_member: the guard has checked the path's workspace) ──

    @app.get("/api/w/{workspace_id}/tools")
    def ws_tools(workspace_id: str):
        if not WS_ID.match(workspace_id):
            return _bad(404, "workspace_not_found")

        def one(conn):
            snap, policy, version = cache().get(conn)
            who2, _ = chain_and_admin(conn, snap, workspace_id)
            skipped = set(catalog.skipped(snap))
            rows = [r for r in tstore.registrations(conn) if r["asset_id"] not in skipped
                    and any(w.get("id") == workspace_id for w in r["workspaces"] or ())]
            return {"tools": verdicts(snap, who2, workspace_id, rows[:MAX_ROWS]),
                    "policy": {"unregistered_tools": policy}, "policy_version": version}

        out, err = read(one)
        return err or out

    @app.get("/api/w/{workspace_id}/tool-access")
    def ws_tool_access(workspace_id: str, days: int = 7):
        if not WS_ID.match(workspace_id):
            return _bad(404, "workspace_not_found")

        def one(conn):
            _, admin = chain_and_admin(conn, cache().get(conn)[0], workspace_id)
            out = tstore.workspace_access(conn, workspace_id, None if admin else me(), days)
            return {"counts": out["counts"][:MAX_ROWS], "rows": out["rows"], "rows_scope": "all" if admin else "own"}

        out, err = read(one)
        return err or out

    # ── Account console (org admins; class account) ──

    @app.get("/api/account/tools")
    def account_tools(request: Request, workspace: str = "", department: str = "", owner: str = ""):
        """The tool directory. `workspace=a,b`, `department=c` and `owner=d` narrow it (any-of inside one, all together);
        each row carries its `scope` (workspaces, departments, chips) and `options` lists what the viewer may filter by.
        Which rows and options a viewer is shown is Rust's answer (`view_scopes.row_scopes`)."""
        from context_compiler import scoped_rows
        viewer = scoped_rows.viewer_scope(request, get_db, "admin:tools")
        flt = scoped_rows.filter_of(workspace, department, owner)

        def rows(conn):
            skipped = catalog.skipped(cache().get(conn)[0])
            skip = set(skipped)
            regs = tstore.registrations(conn)[:MAX_ROWS]
            for r in regs:
                r["governs"] = r["asset_id"] not in skip
                r["workspaces"] = (r["workspaces"] or [])[:MAX_ROWS]
            # the owner of a registration is whoever registered it
            out = scoped_rows.row_scopes(conn, [{"id": r["asset_id"], "workspaces": [w["id"] for w in r["workspaces"]],
                                                 "owner": r.get("created_by") or ""} for r in regs], viewer, flt)
            return {"tools": scoped_rows.narrow(regs, out, "asset_id"), "skipped": skipped[:MAX_ROWS],
                    "options": out["options"], "filtered": out["matches"] is not None}

        out, err = read(rows)
        return err or out

    @app.post("/api/account/tools")
    async def account_register_tool(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        ns, kind, name, desc = (body.get(k) for k in ("namespace_id", "kind", "name", "description"))
        if not isinstance(ns, str) or not NS_ID.match(ns):
            return _bad(400, "invalid namespace_id")
        if kind not in catalog_store.TOOL_KINDS:
            return _bad(400, "kind must be tool or mcp_server")
        if not isinstance(name, str) or catalog_store.TOOL_NAME_RE[kind].fullmatch(name) is None:
            return _bad(400, "a tool name must be 1-128 of A-Z a-z 0-9 _ . : -" if kind == "tool" else
                        "an MCP server name must be 1-64 of A-Z a-z 0-9 _ -")
        if desc is not None and not isinstance(desc, str):
            return _bad(400, "description must be text")
        out, replicas, err = await run_in_threadpool(
            write, lambda c, actor: tstore.register_tool(c, ns, kind, name, desc or "", actor))
        if err is not None:
            return err
        await record(request, "tool_register", out, f"namespace={ns} kind={kind} name={name}", replicas)
        return {"ok": True, "asset_id": out, **({"replicas": replicas} if replicas is not None else {})}

    @app.delete("/api/account/tools/{asset_id}")
    async def account_unregister_tool(asset_id: str, request: Request):
        if not ASSET_ID.match(asset_id):
            return _bad(404, "no such tool registration")
        out, replicas, err = await run_in_threadpool(
            write, lambda c, actor: tstore.unregister_tool(c, asset_id, actor) or None)
        if err is not None:
            return err
        if out is None:
            return _bad(404, "no such tool registration")
        await record(request, "tool_unregister", asset_id, "", replicas)
        return {"ok": True, **({"replicas": replicas} if replicas is not None else {})}

    @app.get("/api/account/tool-access")
    def account_tool_access(days: int = 7):
        out, err = read(lambda conn: {"counts": tstore.account_access(conn, days)[:MAX_ROWS],
                                      "unregistered": tstore.top_unregistered(conn, days)})
        return err or out

    @app.get("/api/account/tool-policy")
    def account_tool_policy():
        out, err = read(tstore.get_policy)
        return err or out

    @app.put("/api/account/tool-policy")
    async def account_put_tool_policy(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        value = body.get("unregistered_tools")
        if value not in tstore.POLICIES:
            return _bad(400, "unregistered_tools must be allow or withhold")
        out, replicas, err = await run_in_threadpool(
            write, lambda c, actor: (tstore.put_policy(c, value, actor), tstore.get_policy(c)))
        if err is not None:
            return err
        changed, policy = out
        if changed:
            await record(request, "tool_policy_update", catalog.ORG_DEFAULT, f"unregistered_tools={value}", replicas)
        return {**policy, "changed": changed, **({"replicas": replicas} if replicas is not None else {})}
