"""MCP gateway control plane (C3 R3, decisions M5, M6, M7, M10, M11): register gateway servers, review the observed
snapshot against the approved one, approve a digest, and list a workspace's servers. Registered by dashboard/server.py
with one call (register_routes); every route is in ROUTE_PERMISSIONS and ROUTE_SCOPES. Shared mode only: in local mode
every route answers 404 `mcp_gateway_shared_only` (M1).

- `GET/POST /api/account/mcp-servers`, `PATCH/DELETE /api/account/mcp-servers/{server_id}`: org admins (class
  `account`): only an org admin points a credential at a host (M5).
- `GET /api/account/mcp-servers/{server_id}/snapshot` and `POST .../approve {"digest"}` and `POST .../probe` (probe again): an org admin, or a principal
  Rust's `asset_decide(manage)` allows on the server's asset in the request's workspace (X-CC-Workspace, default
  ws_default). Class `catalog` (the handler decides); anyone else gets 404 (403 `manage_required` when they may
  browse the asset). Approval names one digest; anything but the newest observation is 409 `snapshot_changed`.
- `GET /api/w/{workspace_id}/mcp-servers` (members): the servers whose asset the caller may browse in the workspace,
  with status, the gateway path `/mcp/<workspace>/<name>` and how many approved tools the caller's chain may use
  (cc-catalog `tool_filter` on `mcp__<name>__<tool>`). Never the endpoint or the credential reference.

Credential references are `env:CC_MCP_SECRET_<NAME>` or `file:<path inside CC_MCP_SECRETS_DIR>`; anything else in a
request (a secret value pasted in) is 400 with a fixed message, and no answer ever carries a secret value, an
upstream session id, or (outside the org-admin routes) the endpoint or the reference. A new server, and a server whose
endpoint or credential changed, is probed once at once (mcp_gateway.Prober) so it has a first observation to approve;
a probe failure leaves it pending and is answered as `probe: <code>`, never an API error.

Every write writes one audit row (actor, action, ids, codes and acknowledgement counts only). A write that withdraws
(delete, an endpoint/credential edit, an approval) waits for the proxy replicas (identity.wait_for_ack) and answers
`replicas: {"acked", "pending"}`. Errors are fixed messages."""
from __future__ import annotations

import logging
import re
from typing import Any, Awaitable, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import catalog
from context_compiler import catalog_store
from context_compiler import mcp_store
from context_compiler import workspace_store as ws_store
from context_compiler.catalog_api import _bad, _json_body, _principal_dict
from context_compiler.tool_access_api import _ToolSnapshotCache

logger = logging.getLogger("context_compiler.mcp_gateway_api")

MAX_ROWS = 1000
WS_ID = re.compile(r"^ws_[A-Za-z0-9_]{1,45}$")
SERVER_ID = re.compile(r"^mcp_[0-9a-f]{16}$")
DIGEST = re.compile(r"^[0-9a-f]{64}$")
#: A tool key the gateway can decide (M12); a name outside it is withheld `invalid_tool`, so never counted.
TOOL_KEY = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
EXCHANGE_FIELDS = ("credential_mode", *mcp_store._EXCHANGE_COLS, "allow_opaque_token")
CREATE_FIELDS = frozenset({"asset_id", "endpoint", "credential_ref", "credential_header", "probe_ttl_s",
                           *EXCHANGE_FIELDS})
UPDATE_FIELDS = frozenset(mcp_store._UPDATABLE)
FIELDS_MESSAGE = ("only endpoint, credential_ref, credential_header, probe_ttl_s, credential_mode, exchange_style, "
                  "token_endpoint, exchange_audience, exchange_client_id, exchange_secret_ref and "
                  "allow_opaque_token may be set")
#: The replica id the dashboard's own probes are recorded under.
PROBE_REPLICA = "dashboard"
REF_MESSAGE = (f"invalid credential_ref: use env:{mcp_store.SECRET_ENV_PREFIX}<NAME> or file:<path inside "
               f"{mcp_store.SECRETS_DIR_ENV}>")
#: What an org admin sees of a server (the reference is a name, never a value).
ADMIN_KEYS = ("server_id", "asset_id", "name", "namespace_id", "endpoint", "credential_ref", "credential_header",
              "probe_ttl_s", "status", "approved_digest", "approved_at", "approved_by", "created_at", "created_by",
              "credential_mode", "exchange_style", "token_endpoint", "exchange_audience", "exchange_client_id",
              "exchange_secret_ref", "allow_opaque_token", "observed_digest", "observed_at")

#: Probe failure codes an admin is told apart from a plain `upstream_unavailable` (the gateway's own client).
_PROBE_CODES = frozenset({"exchange_denied", "exchange_unavailable", "probe_skipped"})

Audit = Callable[[str, str, str, Any, str], Awaitable[None]]  # (actor, action, resource, request, detail)


class _Denied(Exception):
    def __init__(self, status: int, error: str):
        super().__init__(error)
        self.status, self.error = status, error


def _admin_view(row: dict) -> dict:
    out = {k: row.get(k) for k in ADMIN_KEYS}
    if row.get("credential_mode") == "exchange":
        out["probe_identity"] = "gateway client"  # the server is observed with the gateway's own client token
    return out


def _ref_error(body: dict) -> Optional[Any]:
    """400 (fixed message) when `credential_ref` is set and is not a valid reference (e.g. a secret value)."""
    for k in ("credential_ref", "exchange_secret_ref"):
        ref = body.get(k)
        if ref is not None and not mcp_store.secret_ref_allowed(ref):
            return _bad(400, REF_MESSAGE.replace("credential_ref", k))
    return None


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Audit] = None) -> None:
    def shared() -> bool:
        return getattr(app.state, "install_mode", "local") == "shared"

    def cache() -> _ToolSnapshotCache:
        mode = getattr(app.state, "install_mode", "local")
        c = getattr(app.state, "tool_snapshot_cache", None)
        if c is None or c.mode != mode:
            c = app.state.tool_snapshot_cache = _ToolSnapshotCache(mode)
        return c

    def me() -> str:
        return str(_principal_dict().get("sub") or "")

    def is_org_admin() -> bool:
        from context_compiler.dashboard.auth import Role
        return _principal_dict().get("role") == Role.ADMIN

    def local():
        return _bad(404, "mcp_gateway_shared_only")

    def not_found():
        return _bad(404, "no such MCP server")

    def run(fn: Callable, write: bool):
        """fn(conn) in one transaction: `(result, replicas, None)` or `(None, None, error response)`; a result of None
        is a missing target (404 by the caller). A write that moved the auth epoch waits for the replicas."""
        from context_compiler import identity
        db = get_db()
        if db is None:
            return None, None, _bad(503, "No database")
        if write and getattr(db, "read_only", False):
            return None, None, _bad(403, "dashboard is read-only")
        try:
            with db._pool.connection() as conn:
                before = ws_store.current_epoch(conn)
                out = fn(conn)
                after = ws_store.current_epoch(conn)
                if out is None or not write:
                    conn.rollback()
                    return out, None, None
                conn.commit()
        except _Denied as e:
            return None, None, _bad(e.status, e.error)
        except mcp_store.SnapshotChanged:  # before McpStoreError, its base
            return None, None, _bad(409, "snapshot_changed")
        except catalog_store.ConnectorOwned:
            return None, None, _bad(409, "connector_owned")
        except catalog_store.CatalogWriteError as e:  # McpStoreError is one: fixed messages, never the input
            return None, None, _bad(400, str(e))
        except catalog.CatalogError:
            return None, None, _bad(503, "tool policy unavailable")
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("mcp gateway request failed: %s", type(e).__name__)
            return None, None, _bad(503, "mcp gateway request failed")
        replicas = None
        if after != before:
            try:
                replicas = identity.wait_for_ack(db._pool.connection, after)
            except Exception as e:  # noqa: BLE001
                logger.warning("replica acknowledgement failed: %s", type(e).__name__)
                replicas = {"acked": 0, "pending": -1}
        return out, replicas, None

    async def record(request: Request, action: str, resource: str, detail: str = "",
                     replicas: Optional[dict] = None) -> None:
        if audit is None:
            return
        if replicas is not None:
            detail = (detail + " " if detail else "") + f"acked={replicas['acked']} pending={replicas['pending']}"
        try:
            await audit(me() or "unknown", action, resource, request, detail[:1000])
        except Exception as e:  # noqa: BLE001 - auditing never breaks a committed write's answer
            logger.warning("mcp gateway audit failed: %s", type(e).__name__)

    def probe(server_id: str) -> str:
        """Probe the server once (a fresh Prober, so nothing cached is reused). `observed` only when the observation
        is stored (read back); `not_recorded` when the upstream answered but the store did not keep it. A failure is
        `upstream_credential_unavailable` or `upstream_unavailable` (the detailed code goes to the log only; the
        server stays pending). Never raises."""
        from context_compiler import mcp_gateway
        db = get_db()
        try:
            with db._pool.connection() as conn:
                row = mcp_store.get_server(conn, server_id)
                conn.rollback()
            if row is None:
                return "upstream_unavailable"
            kw: dict = {}
            if row.get("credential_mode") == "exchange":  # observed with the gateway's own client token
                from context_compiler import obo_exchange
                kw["own_token"] = obo_exchange.Exchanger().probe_token_for
            p = mcp_gateway.Prober(mcp_gateway.PgStore(db._pool), PROBE_REPLICA).get(row, **kw)
            with db._pool.connection() as conn:
                d = mcp_store.diff(conn, server_id)
                conn.rollback()
            return "observed" if d is not None and d.get("observed_digest") == p.digest else "not_recorded"
        except mcp_gateway.UpstreamUnavailable as e:
            logger.info("mcp probe failed: %s", e.code if isinstance(e.code, str) else "upstream_unavailable")
            # the gateway's own client being refused is told apart (a fixed code, never provider text)
            return e.code if e.code in _PROBE_CODES else "upstream_unavailable"
        except mcp_gateway.CredentialUnavailable:
            return "upstream_credential_unavailable"
        except Exception as e:  # noqa: BLE001 - the server stays pending; the answer is a fixed code
            logger.warning("mcp probe failed: %s", type(e).__name__)
            return "upstream_unavailable"

    def caller(conn: Any) -> tuple:
        """(snapshot, the caller's principal2) on the tool snapshot (assets included in shared mode)."""
        from context_compiler.dashboard import scope
        snap = cache().get(conn)[0]
        return snap, scope.principal_of(conn, _principal_dict())[1]

    def manager_check(conn: Any, server_id: str, workspace: str) -> Optional[dict]:
        """The server row when the caller may review / approve it: an org admin, or Rust's asset_decide(manage) on
        its asset in `workspace`. None when there is no such server, or when the caller may not even browse the
        asset there (404, no existence oracle); raises _Denied(403 `manage_required`) when they may browse it."""
        row = mcp_store.get_server(conn, server_id)
        if row is None:
            return None
        if is_org_admin():
            return row
        if not workspace:
            return None
        snap, who2 = caller(conn)
        if catalog.asset_decide(snap, who2, workspace, row["asset_id"], "manage")["allowed"]:
            return row
        if catalog.asset_decide(snap, who2, workspace, row["asset_id"], "browse")["allowed"]:
            raise _Denied(403, "manage_required")
        return None

    # ── Account console (org admins; class account) ──

    @app.get("/api/account/mcp-servers")
    def account_servers():
        if not shared():
            return local()
        out, _, err = run(lambda conn: {"servers": [_admin_view(r) for r in mcp_store.list_servers(conn)[:MAX_ROWS]]},
                          False)
        return err or out

    @app.post("/api/account/mcp-servers")
    async def account_create_server(request: Request):
        if not shared():
            return local()
        body, err = await _json_body(request)
        if err:
            return err
        if set(body) - CREATE_FIELDS:
            return _bad(400, "only asset_id, " + FIELDS_MESSAGE[len("only "):])
        err = _ref_error(body)
        if err:
            return err
        actor = me() or "unknown"
        out, _, err = await run_in_threadpool(run, lambda conn: mcp_store.create_server(
            conn, body.get("asset_id"), body.get("endpoint"), credential_ref=body.get("credential_ref"),
            credential_header=body.get("credential_header"), probe_ttl_s=body.get("probe_ttl_s", 60), actor=actor,
            credential_mode=body.get("credential_mode", "static"),
            exchange=({k: body.get(c) for c, k in mcp_store._EXCHANGE_COLS.items() if body.get(c) is not None}
                      or None),
            allow_opaque_token=body.get("allow_opaque_token", False)),
            True)
        if err is not None:
            return err
        await record(request, "mcp_server_create", out, f"asset={body.get('asset_id')}")
        probed = await run_in_threadpool(probe, out)
        return {"ok": True, "server_id": out, "probe": probed}

    @app.patch("/api/account/mcp-servers/{server_id}")
    async def account_update_server(server_id: str, request: Request):
        if not shared():
            return local()
        if not SERVER_ID.match(server_id):
            return not_found()
        body, err = await _json_body(request)
        if err:
            return err
        if not body or set(body) - UPDATE_FIELDS:
            return _bad(400, FIELDS_MESSAGE.replace("be set", "change"))
        err = _ref_error(body)
        if err:
            return err

        def change(conn):
            before = mcp_store.get_server(conn, server_id)
            if before is None or not mcp_store.update_server(conn, server_id, body):
                return None
            after = mcp_store.get_server(conn, server_id)
            return any(before[k] != after[k] for k in mcp_store._UPSTREAM)

        upstream_changed, replicas, err = await run_in_threadpool(run, change, True)
        if err is not None:
            return err
        if upstream_changed is None:
            return not_found()
        await record(request, "mcp_server_update", server_id, "fields=" + ",".join(sorted(body)), replicas)
        answer: dict = {"ok": True, "reset": upstream_changed}
        if upstream_changed:
            answer["probe"] = await run_in_threadpool(probe, server_id)
        if replicas is not None:
            answer["replicas"] = replicas
        return answer

    @app.delete("/api/account/mcp-servers/{server_id}")
    async def account_delete_server(server_id: str, request: Request):
        if not shared():
            return local()
        if not SERVER_ID.match(server_id):
            return not_found()
        out, replicas, err = await run_in_threadpool(
            run, lambda conn: mcp_store.delete_server(conn, server_id) or None, True)
        if err is not None:
            return err
        if out is None:
            return not_found()
        await record(request, "mcp_server_delete", server_id, "", replicas)
        return {"ok": True, **({"replicas": replicas} if replicas is not None else {})}

    # ── Review and approval (org admin or asset manager; class catalog: decided here) ──

    @app.get("/api/account/mcp-servers/{server_id}/snapshot")
    def account_server_snapshot(server_id: str, request: Request):
        if not shared():
            return local()
        if not SERVER_ID.match(server_id):
            return not_found()
        from context_compiler.dashboard import scope
        workspace = scope.request_workspace(request.headers)

        def one(conn):
            row = manager_check(conn, server_id, workspace)
            if row is None:
                return None
            d = mcp_store.diff(conn, server_id) or {}
            return {"server_id": row["server_id"], "asset_id": row["asset_id"], "name": row["name"],
                    "status": row["status"], "approved_digest": row["approved_digest"],
                    "observed_digest": d.get("observed_digest"), "approved": d.get("approved_snapshot"),
                    "observed": d.get("snapshot"), "diff": d.get("diff")}

        out, _, err = run(one, False)
        if err is not None:
            return err
        return out if out is not None else not_found()

    @app.post("/api/account/mcp-servers/{server_id}/approve")
    async def account_approve_server(server_id: str, request: Request):
        if not shared():
            return local()
        if not SERVER_ID.match(server_id):
            return not_found()
        body, err = await _json_body(request)
        if err:
            return err
        digest = body.get("digest")
        if set(body) != {"digest"} or not isinstance(digest, str) or not DIGEST.match(digest):
            return _bad(400, "digest must be the 64 hex characters of the observed snapshot")
        from context_compiler.dashboard import scope
        workspace = scope.request_workspace(request.headers)
        actor = me() or "unknown"

        def approve(conn):
            if manager_check(conn, server_id, workspace) is None:
                return None
            return mcp_store.approve(conn, server_id, digest, actor) or None

        out, replicas, err = await run_in_threadpool(run, approve, True)
        if err is not None:
            return err
        if out is None:
            return not_found()
        await record(request, "mcp_server_approve", server_id, f"digest={digest}", replicas)
        return {"ok": True, "approved_digest": digest, **({"replicas": replicas} if replicas is not None else {})}

    @app.post("/api/account/mcp-servers/{server_id}/probe")
    async def account_probe_server(server_id: str, request: Request):
        if not shared():
            return local()
        if not SERVER_ID.match(server_id):
            return not_found()
        from context_compiler.dashboard import scope
        workspace = scope.request_workspace(request.headers)

        def allowed(conn):
            return True if manager_check(conn, server_id, workspace) is not None else None

        out, _, err = await run_in_threadpool(run, allowed, False)
        if err is not None:
            return err
        if out is None:
            return not_found()
        result = await run_in_threadpool(probe, server_id)
        await record(request, "mcp_server_probe", server_id, f"probe={result}")
        return {"ok": True, "probe": result}

    # ── Inside a workspace (ws_member: the guard has checked the path's workspace) ──

    @app.get("/api/w/{workspace_id}/mcp-servers")
    def ws_servers(workspace_id: str):
        if not shared():
            return local()
        if not WS_ID.match(workspace_id):
            return _bad(404, "workspace_not_found")

        def one(conn):
            snap, who2 = caller(conn)
            approved = mcp_store.approved_tools(conn)
            answer = []
            for r in mcp_store.read_servers(conn)[:MAX_ROWS]:
                if not catalog.asset_decide(snap, who2, workspace_id, r["asset_id"], "browse")["allowed"]:
                    continue
                keys = [k for k in (f"mcp__{r['name']}__{t}" for t in approved.get(r["server_id"], ()))
                        if TOOL_KEY.match(k)]
                usable = 0
                if keys and r["status"] == "approved":
                    out = catalog.tool_filter(snap, who2, workspace_id, keys)
                    usable = len(set(out.get("allowed") or ()) & set(keys))
                answer.append({"server_id": r["server_id"], "asset_id": r["asset_id"], "name": r["name"],
                               "status": r["status"], "url": f"/mcp/{workspace_id}/{r['name']}",
                               "tools_allowed": usable})
            return {"servers": answer}

        out, _, err = run(one, False)
        return err or out
