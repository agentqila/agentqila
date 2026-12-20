"""Workload identity for callers running in a cloud (AWS IAM roles; Azure managed identity / Entra workload tokens and
GCP ID tokens as OIDC tokens): they obtain the normal 15-minute `sp_access` workspace token from `POST /oauth/token`
without holding an AgentQila secret. Registered by dashboard/server.py after the OAuth routes' module is
imported; the two grants are added to `oauth_api.GRANTS`, so the endpoint's content type, size, rate-limit and error
handling are the existing ones. Shared mode only (the token endpoint answers 404 otherwise).

AWS (`grant_type=urn:cc:params:oauth:grant-type:aws-iam`, Vault's AWS IAM auth pattern): the caller sends
`iam_request_url`, `iam_request_body` and `iam_request_headers` (each standard base64; the headers a JSON object) of a
SigV4-presigned STS `GetCallerIdentity` request that carries an `X-CC-Audience` header equal to this installation's
audience (`CC_WORKLOAD_AUDIENCE`, else the public URL). Rust decides whether that request may be replayed at all (only
`https://sts.<region>.amazonaws.com/`, exact body, signed audience header, fresh date, `idp.aws_check`); this module
replays it through `outbound_url.pinned_opener` (https, no redirects, size cap, a handful at a time) and Rust reads
STS's answer (`idp.aws_identity`) and selects the admin-configured mapping (`idp.workload_resolve`). A presigned
request is used once (shared single-use table). AWS's answer is the only proof of identity.

OIDC (`grant_type=urn:cc:params:oauth:grant-type:workload-oidc`, `subject_token=<JWT>`): the token's issuer and
audience select the candidate mappings; the signature, issuer, audience and expiry are validated in Rust against the
issuer's JWKS (`idp.jwt_validate`, the sign-in `ProviderCache`); the subject (`sub`) is matched by Rust.

A refusal is `invalid_client` and counts in the token endpoint's failure limiter; the reason is logged as a fixed code,
never the request. Requests, headers and tokens are never logged or audited."""
from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import idp, oauth_api, saml_store, workload_store
from context_compiler import workspace_store as ws_store
from context_compiler.oauth_api import OAuthError, issue_sp_token
from context_compiler.outbound_url import pinned_opener

logger = logging.getLogger("context_compiler.workload_api")

AWS_GRANT = "urn:cc:params:oauth:grant-type:aws-iam"
OIDC_GRANT = "urn:cc:params:oauth:grant-type:workload-oidc"
AUDIENCE_ENV = "CC_WORKLOAD_AUDIENCE"
STS_TIMEOUT_S = 8
STS_MAX_BYTES = 64 * 1024
STS_CONCURRENCY = 8
REPLAY_TTL_S = 660  # a presigned request is valid 5 minutes (Rust) and AWS allows up to 15
MAX_FIELD = 16 * 1024
_sts_slots = threading.BoundedSemaphore(STS_CONCURRENCY)
MAPPING_ID = re.compile(r"^wm_[0-9a-f]{16}$")


def audience(request: Request) -> str:
    from context_compiler.dashboard.access import public_base
    return os.environ.get(AUDIENCE_ENV, "").strip() or public_base(request)


def sts_post(url: str, headers: list, body: str) -> tuple:
    """POST the replayed request to STS: `(status, body text)`. https only (the URL was checked in Rust), the pinned
    opener (addresses validated at connect time), no redirects, at most STS_MAX_BYTES read. Raises on a transport
    failure. Tests replace this function: no real AWS call."""
    req = urllib.request.Request(url, data=body.encode(), headers=dict(headers), method="POST")
    opener = pinned_opener(follow_redirects=False)
    try:
        with opener.open(req, timeout=STS_TIMEOUT_S) as r:  # noqa: S310 - scheme and host were checked in Rust
            return r.status, r.read(STS_MAX_BYTES + 1)[:STS_MAX_BYTES].decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(STS_MAX_BYTES + 1)[:STS_MAX_BYTES].decode("utf-8", "replace")


def _refuse(reason: str, kind: str) -> OAuthError:
    logger.info("%s workload sign-in refused: %s", kind, reason)  # a fixed code from the core, never the request
    return OAuthError(401, "invalid_client", count=True)


def _unb64(value: Any, *, json_out: bool = False) -> Any:
    if not isinstance(value, str) or not value or len(value) > MAX_FIELD:
        raise OAuthError(400, "invalid_request")
    try:
        raw = base64.b64decode(value, validate=True)
        return json.loads(raw) if json_out else raw.decode("utf-8")
    except (binascii.Error, ValueError):
        raise OAuthError(400, "invalid_request") from None


def _header_pairs(headers: Any) -> list:
    if not isinstance(headers, dict):
        raise OAuthError(400, "invalid_request")
    pairs = []
    for name, value in headers.items():
        values = value if isinstance(value, list) else [value]
        for v in values:
            if not isinstance(name, str) or not isinstance(v, str):
                raise OAuthError(400, "invalid_request")
            pairs.append([name, v])
    return pairs


def _workspace_for(form: dict, mapped: str) -> str:
    asked = form.get("workspace")
    if asked is not None and asked != mapped:
        raise OAuthError(400, "unauthorized_client")  # a mapping is for one workspace
    return mapped


def grant_aws_iam(conn: Any, request: Request, form: dict) -> dict:
    """A presigned STS GetCallerIdentity request -> `sp_access` token of the mapped service principal."""
    method = form.get("iam_http_request_method", "POST")
    url = _unb64(form.get("iam_request_url"))
    body = _unb64(form.get("iam_request_body"))
    headers = _header_pairs(_unb64(form.get("iam_request_headers"), json_out=True))
    now = int(time.time())
    checked = idp.aws_check(method, url, body, headers, audience(request), now)
    if not checked["valid"]:
        raise _refuse(checked["reason"], "aws")
    replay = checked["replay"]
    if not saml_store.claim_once(conn, "aws-iam", replay["request_id"], now + REPLAY_TTL_S - saml_store.REPLAY_SLACK_S):
        raise _refuse("replayed", "aws")
    if not _sts_slots.acquire(blocking=False):
        raise OAuthError(429, "temporarily_unavailable", {"Retry-After": "5"})
    try:
        try:
            status, text = sts_post(replay["url"], replay["headers"], replay["body"])
        except Exception as e:  # noqa: BLE001 - the transport error text can name hosts: type only
            logger.warning("STS call failed: %s", type(e).__name__)
            raise OAuthError(503, "temporarily_unavailable") from None
    finally:
        _sts_slots.release()
    if status != 200:
        raise _refuse(f"sts_status_{status}", "aws")  # AWS rejected the signature (or the credentials expired)
    who = idp.aws_identity(text)
    if not who["valid"]:
        raise _refuse(who["reason"], "aws")
    ident = who["identity"]
    if not ident.get("role_arn"):
        raise _refuse("not_a_role", "aws")  # an IAM user is not a workload identity
    picked = idp.workload_resolve({"provider": "aws_iam", "role_arn": ident["role_arn"], "session": ident["session"]},
                                  workload_store.active(conn))
    if not picked["valid"]:
        raise _refuse(picked["reason"], "aws")
    return issue_sp_token(conn, picked["principal_id"], _workspace_for(form, picked["workspace_id"]), False,
                          "aws iam", f"grant=aws_iam mapping={picked['mapping_id']} account={ident['account']}")


def _peek(token: str) -> Optional[tuple]:
    """`(iss, [aud...])` of a JWT's unverified payload, only to choose which mappings to validate against; None for
    anything unreadable. Nothing here is trusted: validation is Rust's."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        pad = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(pad))
        iss, aud = claims.get("iss"), claims.get("aud")
        if not isinstance(iss, str):
            return None
        auds = [aud] if isinstance(aud, str) else [a for a in aud if isinstance(a, str)] if isinstance(aud, list) else []
        return iss, auds
    except (ValueError, binascii.Error, AttributeError):
        return None


def grant_workload_oidc(conn: Any, request: Request, form: dict) -> dict:
    """A validated cloud OIDC token (Entra managed identity / workload token, GCP ID token) -> `sp_access` token."""
    token = form.get("subject_token")
    if not isinstance(token, str) or not token or len(token) > MAX_FIELD:
        raise OAuthError(400, "invalid_request")
    peeked = _peek(token)
    if peeked is None:
        raise _refuse("unreadable_token", "oidc")
    issuer, auds = peeked
    mappings = workload_store.active(conn)
    pairs = sorted({(m["issuer"], m["audience"]) for m in mappings
                    if m["provider"] == "oidc" and m.get("issuer") == issuer and m.get("audience") in auds})
    if not pairs:
        raise _refuse("no_mapping", "oidc")
    cache = getattr(request.app.state, "oidc_cache", None)
    if cache is None:
        raise OAuthError(503, "temporarily_unavailable")
    from context_compiler.oidc_api import SignInFailed
    claims = None
    reason = "invalid_token"
    for iss, aud in pairs:
        try:
            doc = cache.discovery(iss)
            jwks = cache.jwks(doc["jwks_uri"])
            out = idp.jwt_validate(token, jwks, iss, aud)
            if not out["valid"] and out["reason"] == "unknown_kid":
                fresh = cache.jwks(doc["jwks_uri"], refresh=True)
                if fresh is not None:
                    out = idp.jwt_validate(token, fresh, iss, aud)
        except SignInFailed:
            raise OAuthError(503, "temporarily_unavailable") from None
        if out["valid"]:
            claims, audience_ok = out["claims"], aud
            break
        reason = out["reason"]
    if claims is None:
        raise _refuse(reason, "oidc")
    picked = idp.workload_resolve({"provider": "oidc", "issuer": issuer, "audience": audience_ok,
                                   "subject": claims["sub"]}, mappings)
    if not picked["valid"]:
        raise _refuse(picked["reason"], "oidc")
    return issue_sp_token(conn, picked["principal_id"], _workspace_for(form, picked["workspace_id"]), False,
                          "workload oidc", f"grant=workload_oidc mapping={picked['mapping_id']}")


from context_compiler import workspace_mode  # noqa: E402


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Callable] = None) -> None:
    from context_compiler.catalog_api import _bad, _json_body, _principal_dict

    oauth_api.GRANTS[AWS_GRANT] = grant_aws_iam
    oauth_api.GRANTS[OIDC_GRANT] = grant_workload_oidc

    def shared() -> bool:
        return getattr(app.state, "install_mode", "local") == "shared"

    def actor() -> str:
        return str(_principal_dict().get("sub") or "unknown")

    def run(fn: Callable, write: bool):
        db = get_db()
        if db is None:
            return None, _bad(503, "No database")
        if write and getattr(db, "read_only", False):
            return None, _bad(403, "dashboard is read-only")
        try:
            with db._pool.connection() as conn:
                out = fn(conn)
                if write and out is not None:
                    conn.commit()
                else:
                    conn.rollback()
                return out, None
        except ws_store.WorkspaceWriteError as e:
            return None, _bad(400, str(e))
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("workload mapping request failed: %s", type(e).__name__)
            return None, _bad(503, "identity request failed")

    async def record(request: Request, action: str, resource: str, detail: str = "") -> None:
        if audit is None:
            return
        try:
            await audit(actor(), action, resource, request, detail[:1000])
        except Exception:  # noqa: BLE001 - auditing never breaks a request
            pass

    @app.get("/api/account/identity/workload-mappings")
    async def mappings_list(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider")
        out, err = await run_in_threadpool(run, workload_store.list_all, False)
        return err or {"mappings": out, "audience": audience(request)}

    @app.post("/api/account/identity/workload-mappings")
    async def mappings_create(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider")
        body, err = await _json_body(request)
        if err:
            return err
        who = actor()
        out, err = await run_in_threadpool(run, lambda c: workload_store.create(c, body, who), True)
        if err is not None:
            return err
        await record(request, "workload_mapping_create", out["mapping_id"],
                     f"provider={out['provider']} principal_id={out['principal_id']} workspace={out['workspace_id']}")
        return out

    @app.delete("/api/account/identity/workload-mappings/{mapping_id}")
    async def mappings_revoke(mapping_id: str, request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider")
        if not MAPPING_ID.match(mapping_id):
            return _bad(404, "mapping not found")
        who = actor()
        out, err = await run_in_threadpool(run, lambda c: workload_store.revoke(c, mapping_id, who) or None, True)
        if err is not None:
            return err
        if out is None:
            return _bad(404, "mapping not found")
        await record(request, "workload_mapping_revoke", mapping_id)
        return {"ok": True}
