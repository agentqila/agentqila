"""A2A gateway control plane (C3 R4 Task 10; AG5, AG11, AG13-AG16): register remote A2A agents, review the observed
card against the approved one, approve a digest, enable an agent as a caller, and list a workspace's agents.
Registered by dashboard/server.py with one call (register_routes); every route is in ROUTE_PERMISSIONS and
ROUTE_SCOPES. Shared mode only: in local mode every route answers 404 `a2a_gateway_shared_only` (AG1). The pattern is
mcp_gateway_api.py's; every decision is Rust's (cc-catalog `asset_decide` / `agent_decide`, cc-a2a `card_diff` through
a2a_store.diff) and every write a2a_store's.

- `GET/POST /api/account/a2a-agents`, `PATCH/DELETE /api/account/a2a-agents/{agent_id}`: org admins (class
  `account`). The list answers `{"agents", "assets"}`: the agent rows (with `caller`: principal enabled, live
  credentials) and every hand-registered `agent` asset with the workspaces binding its catalog (for the forms). PATCH takes any of a2a_store._UPDATABLE, or `{"disabled": true|false}` alone (a2a_store.set_disabled).
- `POST /api/account/a2a-agents/{agent_id}/caller` (org admins): `{"enabled": true, "workspaces": [...]}` makes the
  agent a caller (AG5, a2a_store.enable_agent_principal) and answers its new client credential once
  (`client_id`, `client_secret`); `{"enabled": false}` disables the principal and revokes its credentials and tokens.
- `GET /api/account/a2a-agents/{agent_id}/card` and `POST .../approve {"digest"}` and `POST .../probe`: an org admin,
  or a principal Rust's `asset_decide(manage)` allows on the agent's asset in the request's workspace (X-CC-Workspace).
  Class `catalog` (the handler decides); anyone else gets 404 (403 `manage_required` when they may browse the asset).
  Approval names one digest; anything but the newest observation is 409 `card_changed`.
- `GET /api/w/{workspace_id}/agents` (members): the agents whose asset the caller may browse in the workspace, with
  status, the gateway path `url` (`/a2a/<workspace>/<name>`), its card path `card_path`, and whether the caller may
  call it (`may_call`, cc-catalog contract 7 `agent_decide` on the caller's chain, with its `reason` when not). Never
  the card URL, the interface URL or the credential reference.

Credential references are `env:CC_A2A_SECRET_<NAME>` or `file:<path inside CC_A2A_SECRETS_DIR>`; anything else (a
secret value pasted in) is 400 with a fixed message. No answer carries a secret value, a ticket, a push token, or
(outside the org-admin routes) the card URL, the upstream interface URL or the reference: a manager's card review
shows the card with every string naming an upstream host replaced by HIDDEN. A new agent, and an agent whose card URL
or credential changed, is probed once at once (a2a_gateway.Prober) so it has a first observation to approve; a probe
failure leaves it pending and is answered as `probe: <code>`, never an API error.

Every write writes one audit row (actor, action, ids, codes and acknowledgement counts only). A write that withdraws
waits for the proxy replicas (identity.wait_for_ack) and answers `replicas: {"acked", "pending"}`. Errors are fixed
messages."""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import a2a_store
from context_compiler import catalog
from context_compiler import catalog_store
from context_compiler import workspace_store as ws_store
from context_compiler.catalog_api import _bad, _json_body, _principal_dict
from context_compiler.tool_access_api import _ToolSnapshotCache

logger = logging.getLogger("context_compiler.a2a_gateway_api")

MAX_ROWS = 1000
WS_ID = re.compile(r"^ws_[A-Za-z0-9_]{1,45}$")
AGENT_ID = re.compile(r"^a2a_[0-9a-f]{16}$")
DIGEST = re.compile(r"^[0-9a-f]{64}$")
CREATE_FIELDS = frozenset({"asset_id", *a2a_store._UPDATABLE})
UPDATE_FIELDS = frozenset(a2a_store._UPDATABLE)
#: The fields whose change resets the agent to pending (a2a_store.update_agent): the agent is probed again.
UPSTREAM_FIELDS = ("card_url", "credential_ref", "credential_header", "upstream_auth")
#: The replica id the dashboard's own probes are recorded under.
PROBE_REPLICA = "dashboard"
REF_MESSAGE = (f"invalid credential_ref: use env:{a2a_store.SECRET_ENV_PREFIX}<NAME> or file:<path inside "
               f"{a2a_store.SECRETS_DIR_ENV}>")
#: What replaces a string naming an upstream host in a manager's card review.
HIDDEN = "(hidden: only org admins see the upstream address)"
#: What an org admin sees of an agent (the reference is a name, never a value).
ADMIN_KEYS = ("agent_id", "asset_id", "name", "namespace_id", "card_url", "credential_ref", "credential_header",
              "probe_ttl_s", "status", "approved_digest", "approved_at", "approved_by", "max_depth", "delegation",
              "forward_identity", "subject", "task_limits", "caller_rpm", "caller_open_tasks", "allow_binary_parts",
              "upstream_auth", "created_at", "created_by", "observed_digest", "observed_at")
#: The probe answers (a detailed upstream code goes to the log only).
PROBE_CODES = ("observed", "not_recorded", "agent_unavailable", "upstream_credential_unavailable")

Audit = Callable[[str, str, str, Any, str], Awaitable[None]]  # (actor, action, resource, request, detail)


class _Denied(Exception):
    def __init__(self, status: int, error: str):
        super().__init__(error)
        self.status, self.error = status, error


def _ref_error(body: dict) -> Optional[Any]:
    """400 (fixed message) when `credential_ref` is set and is not a valid reference (e.g. a secret value)."""
    ref = body.get("credential_ref")
    if ref is not None and not a2a_store.secret_ref_allowed(ref):
        return _bad(400, REF_MESSAGE)
    return None


# --- a manager's view of a card --------------------------------------------------------------------------------------

def _hosts(card_url: Any, card: Any) -> set:
    """The upstream's network locations: the card URL's and every interface URL's (public and extended card)."""
    urls = [card_url]
    for c in (card, card.get("extended") if isinstance(card, dict) else None):
        if isinstance(c, dict) and isinstance(c.get("supportedInterfaces"), list):
            urls += [i.get("url") for i in c["supportedInterfaces"] if isinstance(i, dict)]
    out = set()
    for u in urls:
        if isinstance(u, str):
            try:
                p = urlsplit(u)
            except ValueError:
                continue
            for h in (p.netloc, p.hostname):
                if h:
                    out.add(h.lower())
    return out


def _masked(value: Any, hosts: set) -> Any:
    """`value` with every string that names one of `hosts` (any case) replaced by HIDDEN."""
    if isinstance(value, dict):
        return {k: _masked(v, hosts) for k, v in value.items()}
    if isinstance(value, list):
        return [_masked(v, hosts) for v in value]
    if isinstance(value, str) and any(h in value.lower() for h in hosts):
        return HIDDEN
    return value


def _parse(text: Any) -> Any:
    if not isinstance(text, str):
        return None
    try:
        return json.loads(text)
    except ValueError:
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
        return _bad(404, "a2a_gateway_shared_only")

    def not_found():
        return _bad(404, "no such A2A agent")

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
        except a2a_store.CardChanged:  # before A2aStoreError, its base
            return None, None, _bad(409, "card_changed")
        except catalog_store.ConnectorOwned:
            return None, None, _bad(409, "connector_owned")
        except (catalog_store.CatalogWriteError, ws_store.WorkspaceWriteError) as e:  # fixed messages, never input
            return None, None, _bad(400, str(e))
        except catalog.CatalogError:
            return None, None, _bad(503, "tool policy unavailable")
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("a2a gateway request failed: %s", type(e).__name__)
            return None, None, _bad(503, "a2a gateway request failed")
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
            logger.warning("a2a gateway audit failed: %s", type(e).__name__)

    def probe(agent_id: str) -> str:
        """Probe the agent once (a fresh Prober, so nothing cached is reused). `observed` only when the observation
        is stored (read back); `not_recorded` when the upstream answered but the store did not keep it. A failure is
        `upstream_credential_unavailable` or `agent_unavailable` (the detailed reason goes to the log only; the agent
        stays pending). Never raises."""
        from context_compiler import a2a_gateway
        from context_compiler.mcp_gateway import CredentialUnavailable
        db = get_db()
        try:
            with db._pool.connection() as conn:
                row = next((r for r in a2a_store.read_agents(conn) if r["agent_id"] == agent_id), None)
                conn.rollback()
            if row is None:
                return "agent_unavailable"
            p = a2a_gateway.Prober(a2a_gateway.PgStore(db._pool), PROBE_REPLICA).get(dict(row))
            with db._pool.connection() as conn:
                d = a2a_store.diff(conn, agent_id)
                conn.rollback()
            return "observed" if d is not None and d.get("observed_digest") == p.digest else "not_recorded"
        except CredentialUnavailable:
            return "upstream_credential_unavailable"
        except a2a_gateway.AgentUnavailable as e:
            logger.info("a2a probe failed: %s", e.reason if isinstance(e.reason, str) else "agent_unavailable")
            return "agent_unavailable"
        except Exception as e:  # noqa: BLE001 - the agent stays pending; the answer is a fixed code
            logger.warning("a2a probe failed: %s", type(e).__name__)
            return "agent_unavailable"

    def caller(conn: Any) -> tuple:
        """(snapshot, the caller's principal2) on the tool snapshot (assets included in shared mode)."""
        from context_compiler.dashboard import scope
        snap = cache().get(conn)[0]
        return snap, scope.principal_of(conn, _principal_dict())[1]

    def manager_check(conn: Any, agent_id: str, workspace: str) -> Optional[dict]:
        """The agent row when the caller may review / approve it: an org admin, or Rust's asset_decide(manage) on its
        asset in `workspace`. None when there is no such agent, or when the caller may not even browse the asset
        there (404, no existence oracle); raises _Denied(403 `manage_required`) when they may browse it."""
        row = a2a_store.get_agent(conn, agent_id)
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

    def admin_rows(conn: Any, viewer: Optional[dict] = None, flt: Optional[dict] = None) -> dict:
        from context_compiler import scoped_rows
        callers = a2a_store.caller_states(conn)
        out = []
        for r in a2a_store.list_agents(conn)[:MAX_ROWS]:
            v = {k: r.get(k) for k in ADMIN_KEYS}
            v["caller"] = callers.get(r["asset_id"], {"enabled": False, "credentials": 0})
            out.append(v)
        assets = a2a_store.agent_assets(conn, MAX_ROWS)
        # an agent's workspaces are those binding its asset's catalog; its owner is whoever registered it
        where = {a["asset_id"]: [w["id"] for w in a["workspaces"]] for a in assets}
        scoped = scoped_rows.row_scopes(conn, [{"id": v["agent_id"], "workspaces": where.get(v["asset_id"], []),
                                                "owner": v.get("created_by") or ""} for v in out],
                                        viewer or {"org_wide": True}, flt)
        return {"agents": scoped_rows.narrow(out, scoped, "agent_id"), "assets": assets,
                "options": scoped["options"], "filtered": scoped["matches"] is not None}

    # ── Account console (org admins; class account) ──

    @app.get("/api/account/a2a-agents")
    def account_agents(request: Request, workspace: str = "", department: str = "", owner: str = ""):
        """The registered A2A agents. `workspace=a,b`, `department=c` and `owner=d` narrow them (Rust: view_scopes.row_scopes);
        `assets` (the registration form's choices) is never narrowed."""
        if not shared():
            return local()
        from context_compiler import scoped_rows
        viewer = scoped_rows.viewer_scope(request, get_db, "admin:agents")
        flt = scoped_rows.filter_of(workspace, department, owner)
        out, _, err = run(lambda conn: admin_rows(conn, viewer, flt), False)
        return err or out

    @app.post("/api/account/a2a-agents")
    async def account_create_agent(request: Request):
        if not shared():
            return local()
        body, err = await _json_body(request)
        if err:
            return err
        if set(body) - CREATE_FIELDS:
            return _bad(400, "only asset_id, " + ", ".join(a2a_store._UPDATABLE) + " may be set")
        err = _ref_error(body)
        if err:
            return err
        actor = me() or "unknown"
        kw = {k: body[k] for k in UPDATE_FIELDS - {"card_url"} if k in body}
        out, _, err = await run_in_threadpool(run, lambda conn: a2a_store.create_agent(
            conn, body.get("asset_id"), body.get("card_url"), actor=actor, **kw), True)
        if err is not None:
            return err
        await record(request, "a2a_agent_create", out, f"asset={body.get('asset_id')}")
        probed = await run_in_threadpool(probe, out)
        return {"ok": True, "agent_id": out, "probe": probed}

    @app.patch("/api/account/a2a-agents/{agent_id}")
    async def account_update_agent(agent_id: str, request: Request):
        if not shared():
            return local()
        if not AGENT_ID.match(agent_id):
            return not_found()
        body, err = await _json_body(request)
        if err:
            return err
        if "disabled" in body:
            if set(body) != {"disabled"} or not isinstance(body["disabled"], bool):
                return _bad(400, "disabled must be true or false and changes alone")
            actor = me() or "unknown"
            out, replicas, err = await run_in_threadpool(
                run, lambda conn: a2a_store.set_disabled(conn, agent_id, body["disabled"], actor) or None, True)
            if err is not None:
                return err
            if out is None:
                return not_found()
            await record(request, "a2a_agent_disable" if body["disabled"] else "a2a_agent_enable", agent_id, "",
                         replicas)
            return {"ok": True, **({"replicas": replicas} if replicas is not None else {})}
        if not body or set(body) - UPDATE_FIELDS:
            return _bad(400, "only " + ", ".join(a2a_store._UPDATABLE) + " or disabled may change")
        err = _ref_error(body)
        if err:
            return err

        def change(conn):
            before = a2a_store.get_agent(conn, agent_id)
            if before is None or not a2a_store.update_agent(conn, agent_id, body):
                return None
            after = a2a_store.get_agent(conn, agent_id)
            return any(before[k] != after[k] for k in UPSTREAM_FIELDS)

        upstream_changed, replicas, err = await run_in_threadpool(run, change, True)
        if err is not None:
            return err
        if upstream_changed is None:
            return not_found()
        await record(request, "a2a_agent_update", agent_id, "fields=" + ",".join(sorted(body)), replicas)
        answer: dict = {"ok": True, "reset": upstream_changed}
        if upstream_changed:
            answer["probe"] = await run_in_threadpool(probe, agent_id)
        if replicas is not None:
            answer["replicas"] = replicas
        return answer

    @app.delete("/api/account/a2a-agents/{agent_id}")
    async def account_delete_agent(agent_id: str, request: Request):
        if not shared():
            return local()
        if not AGENT_ID.match(agent_id):
            return not_found()
        out, replicas, err = await run_in_threadpool(
            run, lambda conn: a2a_store.delete_agent(conn, agent_id) or None, True)
        if err is not None:
            return err
        if out is None:
            return not_found()
        await record(request, "a2a_agent_delete", agent_id, "", replicas)
        return {"ok": True, **({"replicas": replicas} if replicas is not None else {})}

    @app.post("/api/account/a2a-agents/{agent_id}/caller")
    async def account_agent_caller(agent_id: str, request: Request):
        """AG5. Enable: the principal, its memberships and one new client credential, shown once in this answer and
        never again. Disable: the principal off, every credential and token revoked."""
        if not shared():
            return local()
        if not AGENT_ID.match(agent_id):
            return not_found()
        body, err = await _json_body(request)
        if err:
            return err
        enabled = body.get("enabled")
        if not isinstance(enabled, bool) or set(body) - {"enabled", "workspaces"} or (
                not enabled and "workspaces" in body):
            return _bad(400, 'send {"enabled": true, "workspaces": [...]} or {"enabled": false}')
        actor = me() or "unknown"
        if enabled:
            workspaces = body.get("workspaces")

            def enable(conn):
                if a2a_store.get_agent(conn, agent_id) is None:
                    return None
                return a2a_store.enable_agent_principal(conn, agent_id, workspaces, actor)

            out, replicas, err = await run_in_threadpool(run, enable, True)
            if err is not None:
                return err
            if out is None:
                return not_found()
            await record(request, "a2a_agent_caller_enable", agent_id,
                         f"principal={out['principal_id']} client={out['client_id']} "
                         f"workspaces={','.join(workspaces)}", replicas)
            return {"ok": True, "principal_id": out["principal_id"], "client_id": out["client_id"],
                    "client_secret": out["client_secret"], **({"replicas": replicas} if replicas is not None else {})}
        out, replicas, err = await run_in_threadpool(run, lambda conn: a2a_store.disable_caller(conn, agent_id, actor), True)
        if err is not None:
            return err
        if out is None:
            return not_found()
        await record(request, "a2a_agent_caller_disable", agent_id, f"revoked={out}", replicas)
        return {"ok": True, "revoked": out, **({"replicas": replicas} if replicas is not None else {})}

    # ── Review and approval (org admin or asset manager; class catalog: decided here) ──

    @app.get("/api/account/a2a-agents/{agent_id}/card")
    def account_agent_card(agent_id: str, request: Request):
        if not shared():
            return local()
        if not AGENT_ID.match(agent_id):
            return not_found()
        from context_compiler.dashboard import scope
        workspace = scope.request_workspace(request.headers)

        def one(conn):
            row = manager_check(conn, agent_id, workspace)
            if row is None:
                return None
            d = a2a_store.diff(conn, agent_id) or {}
            observed, approved = _parse(d.get("card")), _parse(d.get("approved_card"))
            if not is_org_admin():
                hosts = _hosts(row["card_url"], observed) | _hosts(None, approved)
                observed, approved = _masked(observed, hosts), _masked(approved, hosts)
            return {"agent_id": row["agent_id"], "asset_id": row["asset_id"], "name": row["name"],
                    "status": row["status"], "approved_digest": row["approved_digest"],
                    "observed_digest": d.get("observed_digest"), "approved": approved, "observed": observed,
                    "diff": d.get("diff"), "signed": bool(d.get("signed"))}

        out, _, err = run(one, False)
        if err is not None:
            return err
        return out if out is not None else not_found()

    @app.post("/api/account/a2a-agents/{agent_id}/approve")
    async def account_approve_agent(agent_id: str, request: Request):
        if not shared():
            return local()
        if not AGENT_ID.match(agent_id):
            return not_found()
        body, err = await _json_body(request)
        if err:
            return err
        digest = body.get("digest")
        if set(body) != {"digest"} or not isinstance(digest, str) or not DIGEST.match(digest):
            return _bad(400, "digest must be the 64 hex characters of the observed card")
        from context_compiler.dashboard import scope
        workspace = scope.request_workspace(request.headers)
        actor = me() or "unknown"

        def approve(conn):
            if manager_check(conn, agent_id, workspace) is None:
                return None
            return a2a_store.approve(conn, agent_id, digest, actor) or None

        out, replicas, err = await run_in_threadpool(run, approve, True)
        if err is not None:
            return err
        if out is None:
            return not_found()
        await record(request, "a2a_agent_approve", agent_id, f"digest={digest}", replicas)
        return {"ok": True, "approved_digest": digest, **({"replicas": replicas} if replicas is not None else {})}

    @app.post("/api/account/a2a-agents/{agent_id}/probe")
    async def account_probe_agent(agent_id: str, request: Request):
        if not shared():
            return local()
        if not AGENT_ID.match(agent_id):
            return not_found()
        from context_compiler.dashboard import scope
        workspace = scope.request_workspace(request.headers)

        def allowed(conn):
            return True if manager_check(conn, agent_id, workspace) is not None else None

        out, _, err = await run_in_threadpool(run, allowed, False)
        if err is not None:
            return err
        if out is None:
            return not_found()
        result = await run_in_threadpool(probe, agent_id)
        await record(request, "a2a_agent_probe", agent_id, f"probe={result}")
        return {"ok": True, "probe": result}

    # ── Inside a workspace (ws_member: the guard has checked the path's workspace) ──

    @app.get("/api/w/{workspace_id}/agents")
    def ws_agents(workspace_id: str):
        if not shared():
            return local()
        if not WS_ID.match(workspace_id):
            return _bad(404, "workspace_not_found")

        def one(conn):
            snap, who2 = caller(conn)
            answer, rows = [], a2a_store.read_agents(conn)[:MAX_ROWS]
            # S1 (ownership view): where each agent lives; names only, for the agents the caller may browse
            loc = {n: (c, cn, nn) for n, nn, c, cn in conn.execute(
                """SELECT n.namespace_id, n.name, c.catalog_id, c.name FROM cc_namespaces n
                   JOIN cc_catalogs c ON c.catalog_id = n.catalog_id WHERE n.namespace_id = ANY(%s)""",
                (sorted({r["namespace_id"] for r in rows if r.get("namespace_id")}),)).fetchall()}
            for r in rows:
                if not catalog.asset_decide(snap, who2, workspace_id, r["asset_id"], "browse")["allowed"]:
                    continue
                c_id, c_name, n_name = loc.get(r.get("namespace_id"), (None, None, None))
                d = catalog.agent_decide(snap, who2, workspace_id, {"asset": r["asset_id"], "status": r["status"],
                                                                     "max_depth": r["max_depth"]})
                path = f"/a2a/{workspace_id}/{r['name']}"
                answer.append({"agent_id": r["agent_id"], "asset_id": r["asset_id"], "name": r["name"],
                               "status": r["status"], "url": path, "card_path": path + a2a_store.CARD_PATH,
                               "may_call": d["allowed"] is True,
                               "reason": None if d["allowed"] is True else d.get("reason"),
                               "catalog_id": c_id, "catalog_name": c_name,
                               "namespace_id": r.get("namespace_id") if c_id else None, "namespace_name": n_name})
            return {"agents": answer}

        out, _, err = run(one, False)
        return err or out
