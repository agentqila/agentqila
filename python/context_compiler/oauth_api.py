"""OAuth 2.0 token endpoint (`POST /oauth/token`, RFC 6749) of C3 R3. Registered by dashboard/server.py; the route is
`public` + `GLOBAL` in the route tables because it authenticates itself with the client's own credentials. Shared mode
only: in local mode it answers 404 before reading anything.

`grant_type=client_credentials` (service principals, Task 6): `client_id` + `client_secret` in the form body or in an
HTTP Basic header (RFC 6749 2.3.1; both at once is `invalid_request`), plus `workspace=<id>`. The secret is checked in
Rust (`idp.secret_check`, hashes only), the principal must be active and a member of the workspace (directly or through
a group); the answer is a 15-minute `ccwt_` workspace token of kind `sp_access` that the proxy's resolver accepts like
any other. The device grant (Task 7) is one more entry in `GRANTS`.

Device authorization (RFC 8628, `cc login`): `POST /oauth/device` (public) starts a flow; the person approves it signed
in at `/device` through `POST /api/oauth/device/approve` (an active principal that is a member of the chosen
workspace; user-code attempts are rate limited per user); `grant_type=urn:ietf:params:oauth:grant-type:device_code`
on `/oauth/token` then yields one `ccwt_` workspace token (default lifetime from the org settings) and the proxy URL,
once: the redemption is a single atomic update, so a second poll never gets a second token.

Failed client authentication is counted per client address (catalog.FailureLimiter, the proxy's limits): a blocked
address gets 429 and is not counted again, yet a valid credential is always accepted (callers behind a reverse proxy
share one address). Errors are RFC 6749 bodies with fixed codes (no driver text). Secrets, access tokens and codes are
never logged or audited."""
from __future__ import annotations

import base64
import logging
import time
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, unquote_plus

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import catalog, idp, idp_store
from context_compiler.dashboard.security import client_ip
from context_compiler import workspace_store as ws_store

logger = logging.getLogger("context_compiler.oauth_api")

MAX_BODY = 64 * 1024
FORM_TYPE = "application/x-www-form-urlencoded"
ACCESS_TOKEN_MINUTES = 15
DUMMY_HASH = "0" * 64
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


class OAuthError(Exception):
    """A request refused with this status and RFC 6749 error code (rolled back)."""

    def __init__(self, status: int, error: str, headers: Optional[dict] = None, *, count: bool = False):
        super().__init__(error)
        self.status, self.error, self.headers, self.count = status, error, headers or {}, count


def _respond(status: int, body: dict, headers: Optional[dict] = None) -> JSONResponse:
    return JSONResponse(status_code=status, content=body, headers={**NO_STORE, **(headers or {})})


def _client_failed(basic: bool) -> OAuthError:
    """`invalid_client` (401); a Basic attempt also names the scheme it expects."""
    return OAuthError(401, "invalid_client", {"WWW-Authenticate": 'Basic realm="oauth"'} if basic else None, count=True)


def parse_form(raw: bytes) -> dict:
    """The form as `{name: value}`; a repeated parameter or undecodable bytes is `invalid_request`."""
    try:
        pairs = parse_qs(raw.decode("utf-8"), keep_blank_values=True, strict_parsing=bool(raw), max_num_fields=50)
    except (UnicodeDecodeError, ValueError):
        raise OAuthError(400, "invalid_request") from None
    if any(len(v) != 1 for v in pairs.values()):
        raise OAuthError(400, "invalid_request")
    return {k: v[0] for k, v in pairs.items()}


def client_credentials_of(request: Request, form: dict) -> tuple:
    """`(client_id, client_secret, via_basic)` from the form or the Basic header; both at once is invalid_request."""
    header = request.headers.get("authorization", "")
    scheme, _, rest = header.partition(" ")
    in_body = "client_id" in form or "client_secret" in form
    if scheme.lower() == "basic":
        if in_body:
            raise OAuthError(400, "invalid_request")
        try:
            decoded = base64.b64decode(rest.strip(), validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            raise _client_failed(True) from None
        cid, sep, secret = decoded.partition(":")
        if not sep:
            raise _client_failed(True)
        return unquote_plus(cid), unquote_plus(secret), True  # RFC 6749 2.3.1: form-urlencoded before base64
    return form.get("client_id"), form.get("client_secret"), False


# --- grants ----------------------------------------------------------------------------------------------------------

def grant_client_credentials(conn: Any, request: Request, form: dict) -> dict:
    """Service principal, or agent principal (C3 R4 AG5: a registered agent enabled as a caller, the same adapter) ->
    `sp_access` token for one workspace it is a member of. Returns `{"body", "audit"}`; raises OAuthError."""
    cid, secret, basic = client_credentials_of(request, form)
    cred = idp_store.service_credential(conn, cid)
    # An unknown client takes the same secret-check path as a wrong secret (against a fixed hash that matches nothing).
    matches = idp.secret_check(secret if isinstance(secret, str) else "",
                               cred["secret_hash"] if cred else DUMMY_HASH)
    if cred is None or not isinstance(secret, str) or not secret or not matches:
        raise _client_failed(basic)
    return issue_sp_token(conn, cred["principal_id"], form.get("workspace"), basic, "client credentials",
                          f"client_id={cred['client_id']}")


def issue_sp_token(conn: Any, principal_id: str, workspace: Any, basic: bool, token_name: str,
                   detail: str) -> dict:
    """The `sp_access` token of an active service or agent principal for one workspace it is a member of: shared by
    every grant that has already authenticated the principal (client secret, workload identity). Returns
    `{"body", "audit"}`; raises OAuthError."""
    facts = ws_store.principal_facts(conn, principal_id)
    if facts is None or facts["kind"] not in idp_store.CLIENT_CREDENTIAL_KINDS or facts["status"] != "active":
        raise _client_failed(basic)  # a disabled principal keeps its credential row
    if not isinstance(workspace, str) or not workspace:
        raise OAuthError(400, "invalid_request")
    # Unknown workspace and not-a-member answer alike (no enumeration of workspace ids).
    if not any(m.get("workspace") == workspace for m in facts["memberships"]):
        raise OAuthError(400, "unauthorized_client")
    try:
        tok = ws_store.create_token(conn, workspace, principal_id, token_name, None,
                                    kind="sp_access", expires_minutes=ACCESS_TOKEN_MINUTES,
                                    actor=principal_id)
    except ws_store.TokenCapError:
        raise OAuthError(429, "temporarily_unavailable") from None  # the per-workspace cap of live tokens
    except ws_store.WorkspaceWriteError:
        raise OAuthError(400, "invalid_request") from None
    # Only a token that would pass at use is issued: Rust's token_check on the facts the proxy would read (same gate
    # as slice-1 token creation). A refusal raises, the request rolls back and no token row survives.
    found = ws_store.token_facts(conn, tok["token_id"])
    check = catalog.token_check(tok["token"], found and found["facts"], int(time.time()))
    if not check.get("allowed"):
        reason = check.get("reason")
        if reason in ("not_member", "workspace_archived"):
            raise OAuthError(400, "unauthorized_client")
        if reason == "principal_disabled":
            raise _client_failed(basic)
        raise OAuthError(400, "invalid_grant")
    return {"body": {"access_token": tok["token"], "token_type": "Bearer", "expires_in": ACCESS_TOKEN_MINUTES * 60},
            "audit": (principal_id, "oauth_token_issued", workspace, f"{detail} token_id={tok['token_id']}")}


DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
#: poll_device_code status -> RFC 8628 error (a code that was already redeemed answers like an unknown one)
DEVICE_ERRORS = {"pending": "authorization_pending", "slow_down": "slow_down", "denied": "access_denied",
                 "expired_token": "expired_token", "invalid_grant": "invalid_grant", "used": "invalid_grant"}


def grant_device_code(conn: Any, request: Request, form: dict) -> dict:
    """An approved device code -> the approver's workspace token (once). Returns `{"body", "audit"}`; raises OAuthError."""
    status = idp_store.poll_device_code(conn, form.get("device_code"))
    if status["status"] != "approved":
        conn.commit()  # the poll time is kept (slow_down), whatever the answer
        raise OAuthError(400, DEVICE_ERRORS.get(status["status"], "invalid_grant"))
    principal, workspace = status["principal_id"], status["workspace_id"]
    settings = ws_store.get_settings(conn)
    try:
        tok = ws_store.create_token(conn, workspace, principal, "cc login", None, settings, actor=principal)
    except ws_store.TokenCapError:
        raise OAuthError(429, "temporarily_unavailable") from None
    except ws_store.WorkspaceWriteError:
        raise OAuthError(400, "invalid_grant") from None
    # The same gate as slice-1 token creation: only a token that would pass at use is issued (membership may have
    # ended since the approval). A refusal rolls everything back, the redemption included.
    found = ws_store.token_facts(conn, tok["token_id"])
    check = catalog.token_check(tok["token"], found and found["facts"], int(time.time()))
    if not check.get("allowed"):
        raise OAuthError(400, "invalid_grant")
    return {"body": {"access_token": tok["token"], "token_type": "Bearer",
                     "expires_in": int(settings["token_default_days"]) * 86400,
                     "proxy_url": settings["proxy_public_url"], "workspace": workspace},
            "audit": (principal, "oauth_token_issued", workspace,
                      f"grant=device_code token_id={tok['token_id']}")}


#: grant_type -> handler(conn, request, form) -> {"body", "audit"}
GRANTS: dict = {"client_credentials": grant_client_credentials, DEVICE_GRANT: grant_device_code}


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Callable] = None) -> None:
    from context_compiler.dashboard.access import RefusalAggregator
    app.state.oauth_refusals = RefusalAggregator()
    app.state.oauth_limiter = catalog.FailureLimiter()  # failed client authentications per address
    app.state.device_start_limiter = catalog.FailureLimiter()  # device requests per address (each one is counted)
    app.state.device_approve_limiter = catalog.FailureLimiter()  # refused user-code attempts per signed-in user

    def mode() -> str:
        return getattr(app.state, "install_mode", "local")

    def execute(request: Request, raw: bytes, content_type: str) -> tuple:
        """Parse, authenticate and run one grant in one transaction: `(response, audit tuple or None)`."""
        db = get_db()
        if db is None:
            return _respond(503, {"error": "temporarily_unavailable"}), None
        limiter = app.state.oauth_limiter
        addr = client_ip(request)
        now = int(time.time())
        try:
            if content_type != FORM_TYPE:
                raise OAuthError(400, "invalid_request")
            if getattr(db, "read_only", False):
                raise OAuthError(503, "temporarily_unavailable")
            form = parse_form(raw)
            handler = GRANTS.get(form.get("grant_type", ""))
            if handler is None:
                raise OAuthError(400, "unsupported_grant_type" if form.get("grant_type") else "invalid_request")
            with db._pool.connection() as conn:
                try:
                    out = handler(conn, request, form)
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
            return _respond(200, out["body"]), out["audit"]
        except OAuthError as e:
            if e.count:
                # A valid credential never reaches here, so a blocked address only turns away bad ones.
                if limiter.blocked(addr, now):
                    return _respond(429, {"error": "temporarily_unavailable"}, {"Retry-After": "60"}), None
                limiter.fail(addr, now)
                if limiter.blocked(addr, now):
                    return _respond(429, {"error": "temporarily_unavailable"}, {"Retry-After": "60"}), None
                return _respond(e.status, {"error": e.error}, e.headers), ("anonymous", "oauth_auth_failed", addr,
                                                                          "status=401")
            headers = dict(e.headers)
            if e.status == 429:
                headers["Retry-After"] = "5"
            return _respond(e.status, {"error": e.error}, headers), None
        except Exception as e:  # noqa: BLE001 - a fixed answer; driver text can carry the DSN
            logger.warning("token request failed: %s", type(e).__name__)
            return _respond(503, {"error": "temporarily_unavailable"}), None

    @app.post("/oauth/token")
    async def token(request: Request):
        if mode() != "shared":
            return JSONResponse(status_code=404, content={"error": "not_found"})
        ctype = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        buf = bytearray()
        async for chunk in request.stream():
            buf += chunk
            if len(buf) > MAX_BODY:
                return _respond(413, {"error": "invalid_request"})
        response, trail = await run_in_threadpool(execute, request, bytes(buf), ctype)
        if trail and audit is not None:
            actor, action, resource, detail = trail
            rows = [(actor, action, resource, request, detail)]
            if action == "oauth_auth_failed":  # anonymous noise: the first 5 per (peer, minute), the rest counted
                rows = [("anonymous", a, r, req, d) for a, r, req, d in
                        app.state.oauth_refusals.offer(resource, action, "/oauth/token", request, detail, budget=5)]
            for row in rows:
                try:
                    await audit(*row)
                except Exception:  # noqa: BLE001 - auditing never breaks a token request
                    pass
        return response

    # -- device authorization (RFC 8628) --

    def start_device(request: Request) -> JSONResponse:
        db = get_db()
        if db is None or getattr(db, "read_only", False):
            return _respond(503, {"error": "temporarily_unavailable"})
        limiter, now = app.state.device_start_limiter, int(time.time())
        addr = client_ip(request)
        if limiter.blocked(addr, now):
            return _respond(429, {"error": "temporarily_unavailable"}, {"Retry-After": "60"})
        limiter.fail(addr, now)  # every request counts: a code is a database row
        try:
            with db._pool.connection() as conn:
                made = idp_store.create_device_code(conn)
                conn.commit()
        except Exception as e:  # noqa: BLE001 - a fixed answer; driver text can carry the DSN
            logger.warning("device request failed: %s", type(e).__name__)
            return _respond(503, {"error": "temporarily_unavailable"})
        from context_compiler.dashboard.access import public_base
        uri = public_base(request) + "/device"  # CC_DASHBOARD_PUBLIC_URL when set
        return _respond(200, {"device_code": made["device_code"], "user_code": made["user_code"],
                              "verification_uri": uri,
                              "verification_uri_complete": f"{uri}?user_code={made['user_code']}",
                              "expires_in": made["expires_in"], "interval": made["interval"]})

    @app.post("/oauth/device")
    async def device(request: Request):
        if mode() != "shared":
            return JSONResponse(status_code=404, content={"error": "not_found"})
        return await run_in_threadpool(start_device, request)

    def decide_device(sub: str, user_code: Any, workspace: Any, approve: bool) -> tuple:
        """`(status, error or None, audit action or None)` of one approval / denial by the signed-in `sub`."""
        from context_compiler.workspace_api import register_routes as _workspace_helpers
        db = get_db()
        if db is None or getattr(db, "read_only", False):
            return 503, "temporarily unavailable", None
        limiter, now = app.state.device_approve_limiter, int(time.time())
        if limiter.blocked(sub, now):
            return 429, "too many attempts, try again in a minute", None
        refused = None
        try:
            with db._pool.connection() as conn:
                facts = ws_store.principal_facts(conn, sub)
                if facts is None or facts["kind"] != "user" or facts["status"] != "active":
                    refused = (403, "not an active user")
                elif approve:
                    helpers = _workspace_helpers(app, get_db, helpers_only=True)
                    # Rust's workspace list (who works where), and the membership the token gate checks at use.
                    listed = any(w["id"] == workspace for w in helpers.my_workspaces(conn))
                    member = any(m.get("workspace") == workspace for m in facts["memberships"])
                    if not (listed and member):
                        refused = (403, "not a member of that workspace")
                if refused is None:
                    done = (idp_store.approve_device_code(conn, user_code, sub, workspace) if approve
                            else idp_store.deny_device_code(conn, user_code))
                    if done:
                        conn.commit()
                    else:
                        refused = (404, "unknown, expired or already answered code")
                if refused is not None:
                    conn.rollback()
        except Exception as e:  # noqa: BLE001
            logger.warning("device approval failed: %s", type(e).__name__)
            return 503, "device approval failed", None
        if refused is not None:
            limiter.fail(sub, now)
            return refused[0], refused[1], None
        return 200, None, "device_approve" if approve else "device_deny"

    @app.post("/api/oauth/device/approve")
    async def device_approve(request: Request):
        from context_compiler.catalog_api import _bad, _json_body, _principal_dict
        if mode() != "shared":
            return _bad(404, "not found")
        body, err = await _json_body(request)
        if err:
            return err
        user_code, workspace, approve = body.get("user_code"), body.get("workspace_id"), body.get("approve")
        if (not isinstance(user_code, str) or not isinstance(approve, bool)
                or (approve and not isinstance(workspace, str))):
            return _bad(400, "user_code, workspace_id and approve (true or false) are required")
        sub = str(_principal_dict().get("sub") or "")
        if not sub:
            return _bad(401, "sign in first")
        status, error, action = await run_in_threadpool(decide_device, sub, user_code, workspace, approve)
        if error is not None:
            return _bad(status, error)
        if audit is not None:
            try:  # never the code
                await audit(sub, action, workspace if isinstance(workspace, str) else "", request, "")
            except Exception:  # noqa: BLE001 - auditing never breaks a request
                pass
        return {"ok": True}
