"""Microsoft Copilot Studio external threat-detection endpoint, answered by the AgentQila tool check.

Copilot Studio (generative-orchestration agents) calls an admin-configured HTTPS endpoint before every tool, topic or
knowledge call and acts on `blockAction`. This module is that endpoint as a small WSGI app:

    from context_compiler.cloud_copilot_webhook import make_app, entra_verifier
    app = make_app(Runtime.from_env(), entra_verifier(tenant_id=..., audience="https://cc.example.com",
                                                     allowed_app_ids=["<Copilot Studio app id>"]))
    # gunicorn / waitress serve `app` over HTTPS (TLS is terminated by your ingress)

Contract (https://learn.microsoft.com/en-us/microsoft-copilot-studio/external-security-webhooks-interface-developers,
page updated 2026-10-15, read 2026-11-21): `POST /validate?api-version=2025-05-01` answers `{"isSuccessful": true,
"status": "OK"}`; `POST /analyze-tool-execution?api-version=2025-05-01` receives `plannerContext`, `toolDefinition`,
`inputValues`, `conversationMetadata` and answers `{"blockAction": bool, "reasonCode"?, "reason"?}`; an invalid request
gets `{"errorCode", "message", "httpStatus"}`; authentication is a Microsoft Entra bearer token; the agent allows the
tool when no answer arrives within 1000 ms. NOT verified against a live Copilot Studio tenant.

What it decides with: the tool NAME only, through `rt.tool_call` (Rust). It never reads `plannerContext`,
`inputValues` or any message text, and stores or logs none of it. A request it cannot decide is blocked
(`blockAction: true`): the 1 s allow-on-timeout is Copilot Studio's own behaviour and cannot be changed here, so keep
the bundle warm (the runtime's first call fetches it) and host the endpoint close to the tenant region.

Not covered by Copilot Studio's hook (stated by Microsoft): the user's raw prompt, the model's answer, and any turn with
no tool call; classic topic-authored agents; allow / block only, no transformation.

Token checks: signature, issuer, audience and expiry go through the Rust validator (`idp.jwt_validate`); the extra
allowed-application check compares the (already signature-verified) token's `azp` / `appid` claim to a list you configure.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Callable, Optional

from context_compiler.cloud_gateway_hooks import scoped

logger = logging.getLogger("context_compiler.cloud_copilot_webhook")

ERR_BAD_REQUEST = 4001
ERR_AUTH = 2003
MAX_BODY = 1 << 20


def _json(start_response: Callable, status: int, body: dict) -> list:
    raw = json.dumps(body, separators=(",", ":")).encode()
    start_response(f"{status} {_REASONS.get(status, 'Error')}",
                   [("Content-Type", "application/json"), ("Content-Length", str(len(raw)))])
    return [raw]


_REASONS = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found", 405: "Method Not Allowed",
            413: "Payload Too Large", 500: "Internal Server Error"}


def _error(start_response: Callable, status: int, code: int, message: str) -> list:
    return _json(start_response, status, {"errorCode": code, "message": message, "httpStatus": status})


def decide(rt: Any, payload: dict) -> dict:
    """The `analyze-tool-execution` answer for a parsed request body. Raises KeyError('toolDefinition') /
    ValueError for a body that is not a valid request."""
    tool = payload.get("toolDefinition")
    if not isinstance(tool, dict):
        raise KeyError("toolDefinition")
    name = tool.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError("toolDefinition.name must be text")
    if rt is None:
        return {"blockAction": True, "reason": "cc_not_configured"}
    meta = payload.get("conversationMetadata")
    conv_id = meta.get("conversationId") if isinstance(meta, dict) else None
    scope = None
    if isinstance(conv_id, str) and conv_id:
        try:
            scope = rt.acting_as(conversation=rt.conversation_id("copilotstudio", conv_id))
        except (ValueError, TypeError):
            scope = None
    try:
        if scope is not None:
            with scope, scoped(rt, "copilot_studio"):
                verdict = rt.tool_call(name)
        else:
            with scoped(rt, "copilot_studio"):
                verdict = rt.tool_call(name)
    except Exception as exc:  # noqa: BLE001 - no verdict: the tool must not run
        code = str(getattr(exc, "code", "") or type(exc).__name__)
        logger.warning("tool check unavailable (%s)", code)
        return {"blockAction": True, "reason": code}
    if verdict.allowed:
        return {"blockAction": False}
    return {"blockAction": True, "reason": verdict.code}


def make_app(rt: Any, verify: Callable[[str], bool]) -> Callable:
    """A WSGI app. `verify(authorization_header_value) -> bool` is required: an endpoint that decides tool execution
    must authenticate its caller, so there is no default."""
    if not callable(verify):
        raise TypeError("verify is required: pass entra_verifier(...)")

    def app(environ: dict, start_response: Callable) -> list:
        path = (environ.get("PATH_INFO") or "").rstrip("/")
        route = path.rsplit("/", 1)[-1]
        if route not in ("validate", "analyze-tool-execution"):
            return _error(start_response, 404, ERR_BAD_REQUEST, "unknown path")
        if environ.get("REQUEST_METHOD") != "POST":
            return _error(start_response, 405, ERR_BAD_REQUEST, "POST only")
        try:
            ok = bool(verify(environ.get("HTTP_AUTHORIZATION") or ""))
        except Exception:  # noqa: BLE001 - an unverifiable caller is an unauthenticated caller
            ok = False
        if not ok:
            return _error(start_response, 401, ERR_AUTH, "authentication failed")
        if route == "validate":
            return _json(start_response, 200, {"isSuccessful": True, "status": "OK"})
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            return _error(start_response, 413, ERR_BAD_REQUEST, "body too large")
        try:
            payload = json.loads(environ["wsgi.input"].read(length) or b"null")
        except (ValueError, KeyError):
            return _error(start_response, 400, ERR_BAD_REQUEST, "body is not JSON")
        if not isinstance(payload, dict):
            return _error(start_response, 400, ERR_BAD_REQUEST, "body is not an object")
        try:
            return _json(start_response, 200, decide(rt, payload))
        except KeyError as exc:
            return _error(start_response, 400, ERR_BAD_REQUEST, f"Missing required field: {exc.args[0]}")
        except ValueError as exc:
            return _error(start_response, 400, ERR_BAD_REQUEST, str(exc))
    return app


class _Jwks:
    def __init__(self, url: str, fetch: Callable[[str], dict], ttl: float):
        self.url, self.fetch, self.ttl = url, fetch, ttl
        self._doc: Optional[dict] = None
        self._at = 0.0
        self._lock = threading.Lock()

    def get(self, refresh: bool = False) -> dict:
        with self._lock:
            if refresh or self._doc is None or time.monotonic() - self._at > self.ttl:
                self._doc = self.fetch(self.url)
                self._at = time.monotonic()
            return self._doc


def _http_json(url: str) -> dict:
    import urllib.request
    if not url.startswith("https://"):
        raise ValueError("https only")
    with urllib.request.urlopen(url, timeout=0.8) as resp:  # noqa: S310 - https checked above
        return json.loads(resp.read())


def _app_id(token: str) -> Optional[str]:
    import base64
    try:
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return claims.get("azp") or claims.get("appid")
    except (IndexError, ValueError):
        return None


def entra_verifier(tenant_id: str, audience: str, allowed_app_ids: list, *, fetch_json: Optional[Callable] = None,
                   jwks_ttl: float = 3600.0, now: Optional[Callable[[], float]] = None,
                   issuers: Optional[tuple] = None, jwks_url: Optional[str] = None) -> Callable[[str], bool]:
    """Verifier for the Entra bearer token Copilot Studio sends. `audience`: your app registration's identifier (the
    exposed scope's base URL or client id, whichever your tokens carry as `aud`). Accepts the v2 issuer
    (`https://login.microsoftonline.com/<tenant>/v2.0`) and the v1 issuer (`https://sts.windows.net/<tenant>/`).
    `issuers` / `jwks_url` override both for a sovereign cloud (e.g. login.microsoftonline.us). `allowed_app_ids` must not be empty: the calling application's `azp` / `appid` must be on it."""
    if not allowed_app_ids:
        raise ValueError("allowed_app_ids must name at least one application")
    from context_compiler import idp
    keys = _Jwks(jwks_url or f"https://login.microsoftonline.com/{tenant_id}/discovery/v2.0/keys",
                 fetch_json or _http_json, jwks_ttl)
    issuers = issuers or (f"https://login.microsoftonline.com/{tenant_id}/v2.0", f"https://sts.windows.net/{tenant_id}/")
    allowed = set(allowed_app_ids)

    def verify(header: str) -> bool:
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return False
        claims = None
        for refresh in (False, True):
            try:
                jwks = keys.get(refresh)
            except Exception:  # noqa: BLE001 - keys unreachable: refuse
                return False
            reason = ""
            for issuer in issuers:
                out = idp.jwt_validate(token, jwks, issuer, audience, now=int((now or time.time)()))
                if out["valid"]:
                    claims = out["claims"]
                    break
                reason = out["reason"]
            if claims is not None or reason != "unknown_kid" or refresh:
                break
        if claims is None:
            return False
        app = _app_id(token)  # the Rust claims drop azp / appid; the token's signature is already verified above
        return isinstance(app, str) and app in allowed
    return verify
