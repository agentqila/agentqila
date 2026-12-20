"""SAML 2.0 single sign-on for the dashboard (SP-initiated; Entra, Okta, Ping). Registered by dashboard/server.py; the
sign-in routes are `public` + `GLOBAL` in the route tables (they authenticate themselves), the admin routes are
`config` + `ACCOUNT`. Shared mode only: in local mode every route answers 404.

Flow: `GET /auth/saml/start` builds an AuthnRequest in Rust (`idp.saml_request`), remembers its id and a RelayState in
the HMAC-signed `cc_saml` cookie (HttpOnly, `SameSite=None; Secure`: the IdP posts back cross-site, so a Lax cookie
would not arrive) and redirects to the IdP (HTTP-Redirect binding). `POST /auth/saml/acs` takes the posted Response:
the cookie and RelayState must agree, Rust validates it (`idp.saml_validate`: signature against the pinned
certificates, audience, destination, recipient, InResponseTo, validity window with skew, signature-wrapping and
DOCTYPE defences), the assertion id is claimed once in the shared single-use table (a replay on any replica is
refused), the optional `require_mfa_claim` policy is applied, and the person is provisioned and handed the dashboard
token exactly as an OIDC sign-in is (`oidc_api.provision_principal`, the same one-time exchange code and bind cookie;
the SPA redeems it at `POST /api/auth/oidc/exchange`). A failure is a plain page naming the failed check and an
`sso_failed` audit row; assertions, responses and cookies are never logged or audited.

Group membership comes from SCIM, as for OIDC; assertion attributes are used only for the person's name and email, and
`subject_attr` (e.g. Entra's object id claim) links the person to the SCIM-provisioned principal."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlencode

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from context_compiler import idp, idp_store, saml_store
from context_compiler import oidc_api
from context_compiler import workspace_store as ws_store
from context_compiler.oidc_api import SignInFailed, failure_page

logger = logging.getLogger("context_compiler.saml_api")

COOKIE = "cc_saml"
COOKIE_PATH = "/auth/saml"
COOKIE_TTL_S = 600
MAX_ACS_BODY = 600 * 1024
FORM_TYPE = "application/x-www-form-urlencoded"


def _mac(body: str) -> str:
    from context_compiler.dashboard.security import token_secret
    # Domain-separated from dashboard tokens and the OIDC cookie.
    return hmac.new(token_secret().encode(), (COOKIE + "." + body).encode(), hashlib.sha256).hexdigest()


def sign_cookie(payload: dict) -> str:
    body = oidc_api._b64(json.dumps(payload, separators=(",", ":")).encode())
    return f"{body}.{_mac(body)}"


def read_cookie(value: Optional[str], now: Optional[float] = None) -> Optional[dict]:
    """The payload of an unexpired, correctly signed `cc_saml` cookie, else None (never raises)."""
    try:
        body, sig = (value or "").split(".")
        if not hmac.compare_digest(sig.encode(), _mac(body).encode()):
            return None
        payload = json.loads(oidc_api._unb64(body))
        if not isinstance(payload, dict) or float(payload.get("exp", 0)) <= (time.time() if now is None else now):
            return None
        if not all(isinstance(payload.get(k), str) and payload[k] for k in ("i", "r")):
            return None
        return payload
    except Exception:  # noqa: BLE001 - anything unreadable is no cookie
        return None


def parse_acs_form(raw: bytes) -> dict:
    """`{name: value}` of the posted form; a repeated parameter or undecodable bytes raise SignInFailed."""
    try:
        pairs = parse_qs(raw.decode("utf-8"), keep_blank_values=True, max_num_fields=20)
    except (UnicodeDecodeError, ValueError):
        raise SignInFailed("malformed") from None
    if any(len(v) != 1 for v in pairs.values()):
        raise SignInFailed("malformed")
    return {k: v[0] for k, v in pairs.items()}


from context_compiler import workspace_mode  # noqa: E402


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Callable] = None) -> None:
    from context_compiler.catalog_api import _bad, _json_body, _principal_dict
    from context_compiler.dashboard.access import RefusalAggregator, public_base, set_session_cookie, cookie_secure

    refusals = RefusalAggregator()

    def shared() -> bool:
        return getattr(app.state, "install_mode", "local") == "shared"

    def not_found() -> JSONResponse:
        return JSONResponse(status_code=404, content={"error": "Not found"})

    async def _audit(actor: str, action: str, resource: str, request: Request, detail: str = "") -> None:
        if audit is None:
            return
        try:
            await audit(actor, action, resource, request, detail)
        except Exception:  # noqa: BLE001 - auditing never breaks a sign-in
            pass

    async def _failed(request: Request, reason: str) -> Response:
        peer = request.client.host if request.client else "unknown"
        for act, res, req, det in refusals.offer(peer, "sso_failed", "/auth/saml/acs", request,
                                                 f"protocol=saml reason={reason}", budget=5):
            await _audit("anonymous", act, res, req, det)
        resp = failure_page(reason)
        resp.delete_cookie(COOKIE, path=COOKIE_PATH, secure=True, samesite="none")
        return resp

    def _read_settings() -> dict:
        db = get_db()
        if db is None or not hasattr(db, "_pool"):
            return saml_store._defaults()
        with db._pool.connection() as conn:
            try:
                return saml_store.get_saml(conn)
            finally:
                conn.rollback()

    def _urls(request: Request, settings: dict) -> tuple:
        base = public_base(request)
        return (settings.get("sp_entity_id") or base + "/auth/saml/metadata"), base + "/auth/saml/acs"

    # ── sign-in ──

    def _start(request: Request) -> Response:
        settings = _read_settings()
        if not saml_store.complete(settings):
            return not_found()
        sp_entity, acs = _urls(request, settings)
        rid = idp.saml_id()
        req = idp.saml_request(rid, sp_entity, acs, settings["sso_url"]) if rid else None
        if not rid or not req:
            raise SignInFailed("sign_in_unavailable")
        relay = secrets.token_urlsafe(24)
        url = settings["sso_url"]
        resp = RedirectResponse(url + ("&" if "?" in url else "?") + urlencode({"SAMLRequest": req, "RelayState": relay}),
                                status_code=302, headers={"Cache-Control": "no-store"})
        resp.set_cookie(COOKIE, sign_cookie({"i": rid, "r": relay, "exp": int(time.time()) + COOKIE_TTL_S}),
                        max_age=COOKIE_TTL_S, path=COOKIE_PATH, httponly=True, samesite="none", secure=True)
        return resp

    @app.get("/auth/saml/start")
    async def saml_start(request: Request):
        if not shared():
            return not_found()
        try:
            return await run_in_threadpool(_start, request)
        except SignInFailed as e:
            return await _failed(request, e.reason)
        except Exception as e:  # noqa: BLE001 - a fixed answer; driver text can carry the DSN
            logger.warning("SAML start failed: %s", type(e).__name__)
            return await _failed(request, "sign_in_unavailable")

    def _acs(request: Request, raw: bytes) -> tuple:
        settings = _read_settings()
        if not saml_store.complete(settings):
            return not_found(), None
        cookie = read_cookie(request.cookies.get(COOKIE))
        form = parse_acs_form(raw)
        relay = form.get("RelayState") or ""
        if cookie is None or not hmac.compare_digest(cookie["r"].encode(), relay.encode()):
            raise SignInFailed("state_mismatch")  # also every IdP-initiated (unsolicited) response
        response = form.get("SAMLResponse") or ""
        if not response:
            raise SignInFailed("missing_response")
        sp_entity, acs = _urls(request, settings)
        out = idp.saml_validate(response, settings["idp_certs"], sp_entity_id=sp_entity, acs_url=acs,
                                idp_entity_id=settings["idp_entity_id"], in_response_to=cookie["i"])
        if not out["valid"]:
            raise SignInFailed(out["reason"])
        db = get_db()
        if getattr(db, "read_only", False):
            raise SignInFailed("read_only")
        # One use: the assertion id is claimed in the shared single-use table before anything is granted.
        with db._pool.connection() as conn:
            try:
                fresh = saml_store.claim_once(conn, "saml:" + settings["idp_entity_id"], out["assertion_id"],
                                              int(out["not_on_or_after"]))
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        if not fresh:
            raise SignInFailed("assertion_replayed")
        if oidc_api.sso_policy_requires_mfa(db) and not idp.mfa_asserted(
                saml_store.amr_values(out), out.get("authn_context") or []):
            raise SignInFailed("mfa_not_asserted")
        claims = saml_store.claims_of(out, settings)
        pid, role, existed = oidc_api.provision_principal(app, db, settings["provider_name"], claims)
        user = oidc_api.dashboard_user(app, pid, role)
        from context_compiler.dashboard.auth import create_token
        token = create_token(user.username, user.role, version=user.token_version)
        bind = secrets.token_urlsafe(32)
        exchange = app.state.oidc_exchange.put({"token": token, "username": user.username, "role": user.role}, bind)
        resp = RedirectResponse("/#/sso?code=" + exchange, status_code=303, headers={"Cache-Control": "no-store"})
        resp.delete_cookie(COOKIE, path=COOKIE_PATH, secure=True, samesite="none")
        resp.set_cookie(oidc_api.BIND_COOKIE, bind, max_age=oidc_api.EXCHANGE_TTL_S, path=oidc_api.BIND_PATH,
                        httponly=True, samesite="strict", secure=cookie_secure(request))
        return resp, (user.username, f"protocol=saml provider={settings['provider_name']} role={user.role} "
                                     f"jit={'no' if existed else 'yes'}")

    @app.post("/auth/saml/acs")
    async def saml_acs(request: Request):
        if not shared():
            return not_found()
        ctype = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if ctype != FORM_TYPE:
            return await _failed(request, "malformed")
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_ACS_BODY:
                return await _failed(request, "malformed")
        try:
            resp, trail = await run_in_threadpool(_acs, request, bytes(raw))
        except SignInFailed as e:
            return await _failed(request, e.reason)
        except Exception as e:  # noqa: BLE001
            logger.warning("SAML ACS failed: %s", type(e).__name__)
            return await _failed(request, "sign_in_unavailable")
        if trail is not None:
            await _audit(trail[0], "sso_login", "/auth/saml/acs", request, trail[1])
        return resp

    @app.get("/auth/saml/metadata")
    async def saml_metadata(request: Request):
        if not shared():
            return not_found()
        try:
            settings = await run_in_threadpool(_read_settings)
        except Exception as e:  # noqa: BLE001
            logger.warning("SAML metadata unavailable: %s", type(e).__name__)
            return JSONResponse(status_code=503, content={"error": "unavailable"})
        sp_entity, acs = _urls(request, settings)
        xml = idp.saml_sp_metadata(sp_entity, acs)
        if xml is None:
            return JSONResponse(status_code=503, content={"error": "unavailable"})
        return Response(xml, media_type="application/samlmetadata+xml", headers={"Cache-Control": "no-store"})

    @app.get("/api/auth/saml")
    async def saml_status():
        if not shared():
            return not_found()
        try:
            settings = await run_in_threadpool(_read_settings)
        except Exception as e:  # noqa: BLE001
            logger.warning("SAML status unavailable: %s", type(e).__name__)
            settings = saml_store._defaults()
        return {"enabled": saml_store.complete(settings), "provider_name": settings["provider_name"]}

    # ── administration ──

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
                if write:
                    conn.commit()
                else:
                    conn.rollback()
                return out, None
        except ws_store.WorkspaceWriteError as e:
            return None, _bad(400, str(e))
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("SAML admin request failed: %s", type(e).__name__)
            return None, _bad(503, "identity request failed")

    async def record(request: Request, action: str, resource: str, detail: str = "") -> None:
        await _audit(actor(), action, resource, request, detail[:1000])

    def settings_view(conn, request: Request) -> dict:
        s = saml_store.get_saml(conn)
        sp_entity, acs = _urls(request, s)
        return {**s, "effective_sp_entity_id": sp_entity, "acs_url": acs,
                "metadata_url": public_base(request) + "/auth/saml/metadata"}

    @app.get("/api/account/identity/saml")
    async def saml_get(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider")
        out, err = await run_in_threadpool(run, lambda c: settings_view(c, request), False)
        return err or out

    def dashboard_admins() -> list:
        return app.state.users.admin_usernames()

    @app.put("/api/account/identity/saml")
    async def saml_put(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider")
        body, err = await _json_body(request)
        if err:
            return err
        try:
            admins = await run_in_threadpool(dashboard_admins)
        except Exception as e:  # noqa: BLE001 - never an empty list
            logger.warning("could not read the dashboard admins: %s", type(e).__name__)
            return _bad(503, "identity request failed")
        who = actor()

        def change(conn):
            changed = saml_store.put_saml(conn, body, who, admins=admins)
            return {"changed": changed, "settings": settings_view(conn, request)}

        out, err = await run_in_threadpool(run, change, True)
        if err is not None:
            return err
        if out["changed"]:
            await record(request, "saml_settings_update", "saml", "fields=" + ",".join(sorted(body)))
        return out

    @app.post("/api/account/identity/saml/metadata")
    async def saml_import(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider")
        body, err = await _json_body(request)
        if err:
            return err
        xml = body.get("xml")
        if not isinstance(xml, str) or not xml.strip():
            return _bad(400, "xml is required")
        parsed = await run_in_threadpool(idp.saml_idp_metadata, xml)
        if not parsed["valid"]:
            return _bad(400, "metadata refused: " + str(parsed["reason"]))
        who = actor()
        changes = {"idp_entity_id": parsed["entity_id"], "sso_url": parsed["sso_url"], "idp_certs": parsed["certs"]}
        out, err = await run_in_threadpool(
            run, lambda c: {"changed": saml_store.put_saml(c, changes, who), "settings": settings_view(c, request)}, True)
        if err is not None:
            return err
        await record(request, "saml_metadata_import", parsed["entity_id"], f"certs={len(parsed['certs'])}")
        out["warnings"] = (["the IdP wants signed AuthnRequests, which AgentQila does not send: turn that "
                            "off at the IdP"] if parsed["wants_signed_requests"] else [])
        return out

    @app.get("/api/account/identity/sso-policy")
    async def policy_get(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider")
        out, err = await run_in_threadpool(run, saml_store.get_policy, False)
        return err or out

    @app.put("/api/account/identity/sso-policy")
    async def policy_put(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider")
        body, err = await _json_body(request)
        if err:
            return err
        who = actor()
        out, err = await run_in_threadpool(
            run, lambda c: (saml_store.put_policy(c, body.get("require_mfa_claim"), who), saml_store.get_policy(c))[1],
            True)
        if err is not None:
            return err
        await record(request, "sso_policy_update", "require_mfa_claim", f"value={str(out['require_mfa_claim']).lower()}")
        return out
