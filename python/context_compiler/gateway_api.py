"""Gateway control plane (C3 R3 gateways, plan 2026-10-22-c3-r3-gateways G2-G4, G9-G11, G15, G17-G21): register
Portkey / LiteLLM gateways, their per-workspace managed keys and their inbound `gateway_key`s, give the configuration
snippets, and show and start cost reconciliation. Registered by dashboard/server.py with one call (register_routes),
before cost_api (so `/api/account/cost/reconciliation` is not taken for a workspace id); every route is in
ROUTE_PERMISSIONS (`config`) and ROUTE_SCOPES (`account`: org admins only, 403 `account_only` otherwise). Shared mode
only: in local mode every route answers 404 `gateway_shared_only` (G1).

- `GET/POST /api/account/gateways`, `PATCH/DELETE /api/account/gateways/{gateway_id}`: the gateways (references by
  name, never a value), each with its keys (metadata: id, prefix, name, workspace, dates, status) and workspace keys.
- `GET/PUT/DELETE /api/account/gateways/{gateway_id}/workspace-keys/{workspace_id}`: a workspace's managed key
  references (`key_ref`, Portkey `virtual_key_ref`).
- `POST /api/account/gateways/{gateway_id}/keys` issues a `gateway_key` (`{workspace_id, name, expires_days?}`): the
  token value is in that answer only; `DELETE …/keys/{token_id}` revokes one.
- `GET …/{gateway_id}/config-snippet`: what to put in the gateway (LiteLLM `model_list` / `general_settings` /
  `litellm_settings`, a Portkey config with `custom_host`) and in AQ (`CC_UPSTREAM`). The key is LiteLLM's
  `os.environ/CC_GATEWAY_KEY` or a Portkey stand-in, and the proxy address is an explicit stand-in; each snippet
  lists its `placeholders`. A snippet never holds a key, a reference's contents or a secret.
- `GET /api/account/cost/reconciliation?window=` (every gateway's runs in the window, without discrepancies) and
  `…/reconciliation/{gateway_id}` (its runs with classes and discrepancies): runs whose window ends in the window,
  filtered and capped in SQL (RUNS_MAX per gateway, `truncated` when more exist). Org evidence, org admins only; no
  workspace route reads request records or gateway costs.
- `POST …/{gateway_id}/reconcile` starts an on-demand run (G18) in a background thread of its own (never a request
  worker) and answers 202 `{job_id, status: running}`; while a run started here is still going, a second request
  answers 409 `reconcile_running` with that job's id. Checked in order: the gateway exists (404), the runner is
  there (503 `reconcile_unavailable`, e.g. a read-only database), a direction is on (409 `gateway_not_reconciled`). `GET …/{gateway_id}/reconcile` answers the latest on-demand job's
  status (`running`, `done` with the stored runs, `busy` when another replica or the scheduled pass held the install's
  lock, `failed`). Jobs are this dashboard process's; the stored runs are everyone's.

Credentials are references only: `env:CC_GW_SECRET_<NAME>` or `file:<path inside CC_GATEWAY_SECRETS_DIR>`; anything
else in a reference field (a secret value pasted in) is 400 with a fixed message that never echoes it. Only the fields
a request sets are checked against the environment (gateway_store), so a withdrawal is never blocked by a tightened
environment.

Every write writes one audit row (actor, action, ids, field names and codes only). A write that withdraws (inbound or
outbound off, a mode change, CIDR narrowing, a URL / reference / principal change, a replaced or removed workspace key,
a revoked key, a delete) waits for the proxy replicas (identity.wait_for_ack) after it committed and answers
`replicas: {"acked", "pending"}`. Errors are fixed messages; any failure refuses.

Multi-org: the Account console is install-wide today (one trust domain per install, as the MCP gateway's): an org
admin sees and edits every organization's gateways; a gateway is created in `org_id` (default `org_default`)."""
from __future__ import annotations

import logging
import re
import secrets
import threading
import time
from typing import Any, Awaitable, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import catalog_store
from context_compiler import gateway_store as gs
from context_compiler import workspace_store as ws_store
from context_compiler.catalog_api import _bad, _json_body, _principal_dict

logger = logging.getLogger("context_compiler.gateway_api")

MAX_ROWS = 1000
WS_ID = re.compile(r"^ws_[A-Za-z0-9_]{1,45}$")
GATEWAY_ID = re.compile(r"^gw_[0-9a-f]{16}$")
TOKEN_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
ORG_ID = re.compile(r"^[A-Za-z0-9_]{1,64}$")
CREATE_FIELDS = frozenset(gs._FIELDS) | {"org_id"}
UPDATE_FIELDS = frozenset(gs._FIELDS)
WS_KEY_FIELDS = frozenset({"key_ref", "virtual_key_ref"})
KEY_FIELDS = frozenset({"workspace_id", "name", "expires_days"})
REF_FIELDS = gs._REFS + ("key_ref", "virtual_key_ref")
REF_MESSAGE = (f"invalid credential reference: use env:{gs.SECRET_ENV_PREFIX}<NAME> or file:<path inside "
               f"{gs.SECRETS_DIR_ENV}>")
#: What an org admin sees of a gateway (references are names, never values).
ADMIN_KEYS = ("gateway_id", "org_id") + gs._FIELDS + ("created_at", "created_by", "updated_at", "updated_by")
#: The most runs a reconciliation view answers per gateway (the answer says `truncated` when more are in the window):
#: a 90-day window of 15-minute runs in both directions is about 17k, so a long window is capped, never unbounded.
RUNS_MAX = 2000
#: The window the reconciliation routes default to (cost_api.WINDOWS are the choices).
DEFAULT_WINDOW = "period"
#: LiteLLM reads the key from its own environment (its `os.environ/<NAME>` config idiom); Portkey configs have no
#: environment idiom, so the key is a stand-in the operator replaces. AQ does not know the proxy's address as the
#: gateway reaches it, so that is an explicit stand-in too.
LITELLM_KEY_PLACEHOLDER = "os.environ/CC_GATEWAY_KEY"
PORTKEY_KEY_PLACEHOLDER = "REPLACE-WITH-CC-GATEWAY-KEY"
PROXY_PLACEHOLDER = "https://REPLACE-WITH-CC-PROXY-HOST"

Audit = Callable[[str, str, str, Any, str], Awaitable[None]]  # (actor, action, resource, request, detail)


class _NotFound(Exception):
    """A missing target answered 404 with a fixed code (raised inside a transaction, so nothing is written)."""

    def __init__(self, error: str):
        super().__init__(error)
        self.error = error


def _workspace_known(conn: Any, gateway: dict, workspace_id: str) -> bool:
    """Whether `workspace_id` is a workspace of the gateway's organization (another org's is unknown here)."""
    return conn.execute("SELECT 1 FROM cc_workspaces WHERE workspace_id = %s AND org_id = %s",
                        (workspace_id, gateway["org_id"])).fetchone() is not None


def _admin_view(row: dict) -> dict:
    return {k: row.get(k) for k in ADMIN_KEYS}


def _ref_error(body: dict) -> Optional[Any]:
    """400 (fixed message) when a reference field is set and is not a valid reference (e.g. a secret value)."""
    for k in REF_FIELDS:
        if body.get(k) is not None and not gs.secret_ref_allowed(body[k]):
            return _bad(400, REF_MESSAGE)
    return None


# --- configuration snippets (placeholders only) ----------------------------------------------------------------------

def _litellm_inbound(g: dict) -> str:
    lines = [
        "# LiteLLM proxy config: AgentQila as the provider (AQ behind the gateway).",
        "# Set CC_GATEWAY_KEY in LiteLLM's environment to a gateway key issued in Account > Gateways (shown once);",
        f"# replace {PROXY_PLACEHOLDER} with AQ's proxy address as LiteLLM reaches it.",
        "model_list:",
        "  - model_name: claude-via-cc",
        "    litellm_params:",
        "      model: anthropic/claude-sonnet-4-5",
        f"      api_base: {PROXY_PLACEHOLDER}",
        f"      api_key: {LITELLM_KEY_PLACEHOLDER}",
        "  - model_name: gpt-via-cc",
        "    litellm_params:",
        "      model: openai/gpt-4o",
        f"      api_base: {PROXY_PLACEHOLDER}/v1",
        f"      api_key: {LITELLM_KEY_PLACEHOLDER}",
    ]
    mode = g.get("inbound_identity")
    relay = bool(g.get("outbound"))
    if mode == "user_token" or relay:
        lines += ["general_settings:"]
        if mode == "user_token":
            lines += ["  # forwards the caller's X-CC-User-Token (their own AQ token) to AQ"]
        if relay:
            lines += ["  # forwards X-CC-Hop, the relay marker AQ sends when it calls this gateway outbound, so the",
                      "  # inner AQ charges a relayed request once (AQ -> gateway -> AQ)"]
        lines += ["  forward_client_headers_to_llm_api: true"]
    if mode == "asserted":
        lines += ["litellm_settings:",
                  "  # signs X-CC-Assertion per request; set CC_LITELLM_GATEWAY_ID, CC_LITELLM_ASSERTION_SECRET_FILE",
                  "  # (the secret AQ's assertion_secret_ref names) and CC_LITELLM_USER_MAP in LiteLLM's environment",
                  "  callbacks: context_compiler.integrations.litellm_gateway.proxy_handler_instance",
                  "environment_variables:",
                  f"  CC_LITELLM_GATEWAY_ID: {g['gateway_id']}"]
    return "\n".join(lines) + "\n"


def _portkey_inbound(g: dict) -> str:
    import json
    target = {"provider": "anthropic", "custom_host": PROXY_PLACEHOLDER, "api_key": PORTKEY_KEY_PLACEHOLDER}
    forward = ["x-cc-user-token"] if g.get("inbound_identity") == "user_token" else []
    if g.get("outbound"):  # AQ -> gateway -> AQ: the relay marker must reach the inner AQ (charged once)
        forward.append("x-cc-hop")
    if forward:
        target["forward_headers"] = forward
    return json.dumps(target, indent=2) + "\n"


def _outbound(g: dict) -> str:
    lines = ["# AgentQila proxy environment: AQ in front of the gateway.",
             f"CC_UPSTREAM={g['base_url']}"]
    if g.get("outbound_credentials") == "client":
        lines += ["# client mode: clients send their own gateway key and their AQ token in X-CC-Token"]
    else:
        lines += ["# managed mode: AQ sends the gateway key its reference names (per workspace, else the default)"]
    return "\n".join(lines) + "\n"


def config_snippets(g: dict) -> dict:
    """The gateway's configuration snippets: placeholders for every key and URL AQ does not own, never a value."""
    out = []
    if g.get("outbound"):
        out.append({"direction": "outbound", "target": "cc_proxy", "format": "env", "text": _outbound(g),
                    "placeholders": []})
    if g.get("inbound"):
        if g["kind"] == "litellm":
            out.append({"direction": "inbound", "target": "litellm", "format": "yaml", "text": _litellm_inbound(g),
                        "placeholders": [LITELLM_KEY_PLACEHOLDER, PROXY_PLACEHOLDER]})
        else:
            out.append({"direction": "inbound", "target": "portkey", "format": "json", "text": _portkey_inbound(g),
                        "placeholders": [PORTKEY_KEY_PLACEHOLDER, PROXY_PLACEHOLDER]})
    return {"gateway_id": g["gateway_id"], "kind": g["kind"], "snippets": out}


# --- on-demand reconciliation jobs ------------------------------------------------------------------------------------

class ReconcileJobs:
    """On-demand reconciliation runs of this process, each in a daemon thread of its own (never a request worker):
    at most one running per gateway; the latest job per gateway is kept for its status."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict = {}

    def start(self, gateway_id: str, run: Callable[[str], Optional[list]]) -> tuple:
        """(job, started): the running job and False when one is already running for the gateway."""
        with self._lock:
            cur = self._jobs.get(gateway_id)
            if cur is not None and cur["status"] == "running":
                return dict(cur), False
            job = {"job_id": "rj_" + secrets.token_hex(8), "gateway_id": gateway_id, "status": "running",
                   "started_at": time.time(), "runs": None, "error": None}
            self._jobs[gateway_id] = job

        def work() -> None:
            try:
                runs = run(gateway_id)
                status, result = ("busy", None) if runs is None else ("done", [
                    {k: r.get(k) for k in ("direction", "run_id", "verdict", "error")} for r in runs])
                error = None
            except Exception as e:  # noqa: BLE001 - a fixed code; driver text can carry the DSN
                logger.warning("gateway %s: on-demand reconciliation failed: %s", gateway_id, type(e).__name__)
                status, result, error = "failed", None, "reconcile_failed"
            with self._lock:
                job.update(status=status, runs=result, error=error, finished_at=time.time())

        threading.Thread(target=work, name=f"cc-gw-reconcile-{gateway_id}", daemon=True).start()
        return dict(job), True

    def get(self, gateway_id: str) -> Optional[dict]:
        with self._lock:
            j = self._jobs.get(gateway_id)
            return dict(j) if j is not None else None


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Audit] = None) -> None:
    jobs = ReconcileJobs()
    app.state.gateway_reconcile_jobs = jobs

    def shared() -> bool:
        return getattr(app.state, "install_mode", "local") == "shared"

    def me() -> str:
        return str(_principal_dict().get("sub") or "")

    def local():
        return _bad(404, "gateway_shared_only")

    def not_found():
        return _bad(404, "no such gateway")

    def run(fn: Callable, write: bool):
        """fn(conn) in one transaction: `(result, replicas, None)` or `(None, None, error response)`; a result of None
        is a missing target (404 by the caller). A write that moved the auth epoch waits for the replicas after the
        commit (the withdrawal is never held back by the wait)."""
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
        except _NotFound as e:
            return None, None, _bad(404, e.error)
        except catalog_store.CatalogWriteError as e:  # GatewayStoreError is one: fixed messages, never the input
            return None, None, _bad(400, str(e))
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("gateway request failed: %s", type(e).__name__)
            return None, None, _bad(503, "gateway request failed")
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
            logger.warning("gateway audit failed: %s", type(e).__name__)

    def with_replicas(answer: dict, replicas: Optional[dict]) -> dict:
        return {**answer, **({"replicas": replicas} if replicas is not None else {})}

    def view(conn: Any, g: dict) -> dict:
        out = _admin_view(g)
        out["keys"] = gs.list_gateway_keys(conn, g["gateway_id"])[:MAX_ROWS]
        out["workspace_keys"] = [{k: r[k] for k in ("workspace_id", "key_ref", "virtual_key_ref")}
                                 for r in gs.list_workspace_keys(conn, g["gateway_id"])[:MAX_ROWS]]
        # G15: a gateway both in front of and behind AQ relays AQ -> gateway -> AQ; without a hop key the proxy
        # counts such a relay twice (the page warns).
        out["relays"] = bool(g.get("outbound") and g.get("inbound"))
        return out

    # ── gateways ──

    @app.get("/api/account/gateways")
    def account_gateways():
        if not shared():
            return local()
        out, _, err = run(lambda conn: {"gateways": [view(conn, g) for g in gs.list_gateways(conn)[:MAX_ROWS]]},
                          False)
        return err or out

    @app.post("/api/account/gateways")
    async def account_create_gateway(request: Request):
        if not shared():
            return local()
        body, err = await _json_body(request)
        if err:
            return err
        if set(body) - CREATE_FIELDS:
            return _bad(400, "only the gateway's fields may be set: org_id, " + ", ".join(gs._FIELDS))
        if isinstance(body.get("kind"), str):  # capabilities: gateway:portkey / gateway:litellm switched off
            from context_compiler import capabilities
            excluded = capabilities.check_gateway(body["kind"])
            if excluded is not None:
                return _bad(403, f"capability_excluded: {capabilities.message(excluded)}")
        err = _ref_error(body)
        if err:
            return err
        org = body.pop("org_id", "org_default")
        if not isinstance(org, str) or not ORG_ID.match(org):
            return _bad(400, "unknown organization")
        actor = me() or "unknown"
        out, _, err = await run_in_threadpool(run, lambda conn: gs.create_gateway(conn, org, body, actor), True)
        if err is not None:
            return err
        await record(request, "gateway_create", out, f"org={org} kind={body.get('kind')} fields="
                     + ",".join(sorted(body)))
        return {"ok": True, "gateway_id": out}

    @app.patch("/api/account/gateways/{gateway_id}")
    async def account_update_gateway(gateway_id: str, request: Request):
        if not shared():
            return local()
        if not GATEWAY_ID.match(gateway_id):
            return not_found()
        body, err = await _json_body(request)
        if err:
            return err
        if not body or set(body) - UPDATE_FIELDS:
            return _bad(400, "only the gateway's fields may change: " + ", ".join(gs._FIELDS))
        err = _ref_error(body)
        if err:
            return err
        actor = me() or "unknown"

        def change(conn):
            if gs.get_gateway(conn, gateway_id) is None:
                return None
            return {"changed": gs.update_gateway(conn, gateway_id, body, actor)}

        out, replicas, err = await run_in_threadpool(run, change, True)
        if err is not None:
            return err
        if out is None:
            return not_found()
        await record(request, "gateway_update", gateway_id, "fields=" + ",".join(sorted(body))
                     + f" changed={str(out['changed']).lower()}", replicas)
        return with_replicas({"ok": True, "changed": out["changed"]}, replicas)

    @app.delete("/api/account/gateways/{gateway_id}")
    async def account_delete_gateway(gateway_id: str, request: Request):
        if not shared():
            return local()
        if not GATEWAY_ID.match(gateway_id):
            return not_found()
        actor = me() or "unknown"
        out, replicas, err = await run_in_threadpool(
            run, lambda conn: gs.delete_gateway(conn, gateway_id, actor) or None, True)
        if err is not None:
            return err
        if out is None:
            return not_found()
        await record(request, "gateway_delete", gateway_id, "", replicas)
        return with_replicas({"ok": True}, replicas)

    # ── workspace keys (managed mode) ──

    def ws_key_target(gateway_id: str, workspace_id: str):
        """A malformed id answers as an unknown one: no gateway 404, a workspace 404 `workspace_not_found`."""
        if not GATEWAY_ID.match(gateway_id):
            return not_found()
        if not WS_ID.match(workspace_id):
            return _bad(404, "workspace_not_found")
        return None

    def ws_key_gateway(conn: Any, gateway_id: str, workspace_id: str) -> Optional[dict]:
        """The gateway (None: no such gateway); raises _NotFound(`workspace_not_found`) for a workspace that is not
        one of the gateway's organization, so malformed and unknown workspaces answer the same."""
        g = gs.get_gateway(conn, gateway_id)
        if g is not None and not _workspace_known(conn, g, workspace_id):
            raise _NotFound("workspace_not_found")
        return g

    @app.get("/api/account/gateways/{gateway_id}/workspace-keys/{workspace_id}")
    def account_workspace_key(gateway_id: str, workspace_id: str):
        if not shared():
            return local()
        bad = ws_key_target(gateway_id, workspace_id)
        if bad is not None:
            return bad

        def one(conn):
            if ws_key_gateway(conn, gateway_id, workspace_id) is None:
                return None
            for r in gs.list_workspace_keys(conn, gateway_id):
                if r["workspace_id"] == workspace_id:
                    return {k: r[k] for k in ("gateway_id", "workspace_id", "key_ref", "virtual_key_ref")}
            return {}

        out, _, err = run(one, False)
        if err is not None:
            return err
        if out is None:
            return not_found()
        return out or _bad(404, "no workspace key")

    @app.put("/api/account/gateways/{gateway_id}/workspace-keys/{workspace_id}")
    async def account_set_workspace_key(gateway_id: str, workspace_id: str, request: Request):
        if not shared():
            return local()
        bad = ws_key_target(gateway_id, workspace_id)
        if bad is not None:
            return bad
        body, err = await _json_body(request)
        if err:
            return err
        if "key_ref" not in body or set(body) - WS_KEY_FIELDS:
            return _bad(400, "a workspace key is key_ref and, for portkey gateways, virtual_key_ref")
        err = _ref_error(body)
        if err:
            return err
        actor = me() or "unknown"

        def put(conn):
            if ws_key_gateway(conn, gateway_id, workspace_id) is None:
                return None
            gs.set_workspace_key(conn, gateway_id, workspace_id, body.get("key_ref"), body.get("virtual_key_ref"),
                                 actor)
            return True

        out, replicas, err = await run_in_threadpool(run, put, True)
        if err is not None:
            return err
        if out is None:
            return not_found()
        await record(request, "gateway_workspace_key_set", gateway_id, f"workspace={workspace_id}", replicas)
        return with_replicas({"ok": True}, replicas)

    @app.delete("/api/account/gateways/{gateway_id}/workspace-keys/{workspace_id}")
    async def account_remove_workspace_key(gateway_id: str, workspace_id: str, request: Request):
        if not shared():
            return local()
        bad = ws_key_target(gateway_id, workspace_id)
        if bad is not None:
            return bad
        actor = me() or "unknown"

        def remove(conn):
            g = gs.get_gateway(conn, gateway_id)
            if g is None:
                return "gateway"
            # a stored key is always removed (a withdrawal is never refused); only then is the workspace checked
            if gs.remove_workspace_key(conn, gateway_id, workspace_id, actor):
                return True
            if not _workspace_known(conn, g, workspace_id):
                raise _NotFound("workspace_not_found")
            return None

        out, replicas, err = await run_in_threadpool(run, remove, True)
        if err is not None:
            return err
        if out == "gateway":
            return not_found()
        if out is None:
            return _bad(404, "no workspace key")
        await record(request, "gateway_workspace_key_remove", gateway_id, f"workspace={workspace_id}", replicas)
        return with_replicas({"ok": True}, replicas)

    # ── gateway keys (token kind gateway_key, G9) ──

    @app.post("/api/account/gateways/{gateway_id}/keys")
    async def account_issue_key(gateway_id: str, request: Request):
        if not shared():
            return local()
        if not GATEWAY_ID.match(gateway_id):
            return not_found()
        body, err = await _json_body(request)
        if err:
            return err
        if set(body) - KEY_FIELDS or "workspace_id" not in body or "name" not in body:
            return _bad(400, "a gateway key is workspace_id, name and optional expires_days")
        days = body.get("expires_days")
        if days is not None and (not isinstance(days, int) or isinstance(days, bool)):
            return _bad(400, "expires_days must be a whole number of days (1-90)")
        actor = me() or "unknown"

        def issue(conn):
            if gs.get_gateway(conn, gateway_id) is None:
                return None
            return gs.issue_gateway_key(conn, gateway_id, body["workspace_id"], body["name"], actor,
                                        expires_days=days)

        out, _, err = await run_in_threadpool(run, issue, True)
        if err is not None:
            return err
        if out is None:
            return not_found()
        await record(request, "gateway_key_issue", gateway_id,
                     f"token={out['token_id']} workspace={body['workspace_id']}")
        # The token value is in this answer only: never stored readable, listed or audited.
        return {"ok": True, "token": out["token"], "token_id": out["token_id"], "prefix": out["prefix"],
                "expires_at": out["expires_at"]}

    @app.delete("/api/account/gateways/{gateway_id}/keys/{token_id}")
    async def account_revoke_key(gateway_id: str, token_id: str, request: Request):
        if not shared():
            return local()
        if not GATEWAY_ID.match(gateway_id) or not TOKEN_ID.match(token_id):
            return not_found()
        actor = me() or "unknown"
        out, replicas, err = await run_in_threadpool(
            run, lambda conn: gs.revoke_gateway_key(conn, gateway_id, token_id, actor) or None, True)
        if err is not None:
            return err
        if out is None:
            return _bad(404, "no such gateway key")
        await record(request, "gateway_key_revoke", gateway_id, f"token={token_id}", replicas)
        return with_replicas({"ok": True}, replicas)

    # ── configuration snippets ──

    @app.get("/api/account/gateways/{gateway_id}/config-snippet")
    def account_config_snippet(gateway_id: str):
        if not shared():
            return local()
        if not GATEWAY_ID.match(gateway_id):
            return not_found()
        out, _, err = run(lambda conn: gs.get_gateway(conn, gateway_id), False)
        if err is not None:
            return err
        return config_snippets(out) if out is not None else not_found()

    # ── reconciliation (org evidence: org admins only) ──

    def bad_window(window: str):
        from context_compiler.cost_api import WINDOWS
        return None if window in WINDOWS else _bad(400, "window must be one of: " + ", ".join(WINDOWS))

    def runs_since(conn: Any, gateway_id: str, window: str, discrepancies: bool) -> dict:
        """`{"runs", "truncated"}`: the gateway's runs whose window ends in `window` (filtered and capped in SQL at
        RUNS_MAX, newest window first); the discrepancies column is read only on the per-gateway route."""
        from context_compiler.cost_api import window_since
        rows, truncated = gs.reconciliations_since(conn, gateway_id, window_since(window, time.time()),
                                                   limit=RUNS_MAX, discrepancies=discrepancies)
        return {"runs": rows, "truncated": truncated}

    @app.get("/api/account/cost/reconciliation")
    def account_reconciliation(window: str = DEFAULT_WINDOW):
        if not shared():
            return local()
        if bad_window(window):
            return bad_window(window)

        def all_(conn):
            return {"window": window, "gateways": [
                {"gateway_id": g["gateway_id"], "org_id": g["org_id"], "name": g["name"], "kind": g["kind"],
                 "outbound": g["outbound"], "inbound": g["inbound"],
                 **runs_since(conn, g["gateway_id"], window, False)}
                for g in gs.list_gateways(conn)[:MAX_ROWS]]}

        out, _, err = run(all_, False)
        return err or out

    @app.get("/api/account/cost/reconciliation/{gateway_id}")
    def account_reconciliation_gateway(gateway_id: str, window: str = DEFAULT_WINDOW):
        if not shared():
            return local()
        if not GATEWAY_ID.match(gateway_id):
            return not_found()
        if bad_window(window):
            return bad_window(window)

        def one(conn):
            g = gs.get_gateway(conn, gateway_id)
            if g is None:
                return None
            return {"window": window, "gateway_id": gateway_id, "name": g["name"], "kind": g["kind"],
                    "outbound": g["outbound"], "inbound": g["inbound"],
                    **runs_since(conn, gateway_id, window, True)}

        out, _, err = run(one, False)
        if err is not None:
            return err
        return out if out is not None else not_found()

    def job_view(job: dict) -> dict:
        return {k: job.get(k) for k in ("job_id", "gateway_id", "status", "runs", "error")}

    @app.post("/api/account/gateways/{gateway_id}/reconcile")
    async def account_reconcile(gateway_id: str, request: Request):
        from fastapi.responses import JSONResponse
        if not shared():
            return local()
        if not GATEWAY_ID.match(gateway_id):
            return not_found()
        out, _, err = await run_in_threadpool(run, lambda conn: gs.get_gateway(conn, gateway_id), False)
        if err is not None:
            return err
        if out is None:
            return not_found()
        reconciler = getattr(app.state, "gateway_reconciler", None)
        if reconciler is None:
            return _bad(503, "reconcile_unavailable")
        if not (out.get("outbound") or out.get("inbound")):
            return _bad(409, "gateway_not_reconciled")  # neither direction on: nothing to pull or compare
        job, started = jobs.start(gateway_id, reconciler.run_now)
        if not started:
            return JSONResponse(status_code=409, content={"error": "reconcile_running", "job_id": job["job_id"]})
        await record(request, "gateway_reconcile", gateway_id, f"job={job['job_id']}")
        return JSONResponse(status_code=202, content=job_view(job))

    @app.get("/api/account/gateways/{gateway_id}/reconcile")
    def account_reconcile_status(gateway_id: str):
        if not shared():
            return local()
        if not GATEWAY_ID.match(gateway_id):
            return not_found()
        job = jobs.get(gateway_id)
        return job_view(job) if job is not None else _bad(404, "no reconcile job")
