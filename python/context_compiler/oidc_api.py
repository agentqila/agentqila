"""OpenID Connect single sign-on for the dashboard (C3 R3, spec I1-I3): authorization code + PKCE (S256) with
`state` and `nonce`, just-in-time principals, org-role mapping, and a one-time exchange code that hands the signed
dashboard token to the single-page app. Registered by dashboard/server.py; the routes are `public` + `GLOBAL` in the
route tables (they authenticate themselves). Shared mode only: in local mode every route answers 404.

Flow: `GET /auth/oidc/start` (SSO on, else 404) reads the provider's discovery document (cached 1 h) and redirects
to its authorization endpoint; `state`, `nonce` and the PKCE verifier travel in the `cc_oidc` cookie (HttpOnly,
SameSite=Lax, 10 min, path /auth/oidc, HMAC-signed with the dashboard token secret). `GET /auth/oidc/callback`
checks the cookie and `state`, redeems the code at the token endpoint (client secret from `client_secret_ref`:
`env:CC_OIDC_<NAME>` or `file:PATH` inside CC_OIDC_SECRETS_DIR), validates the ID token in Rust (`idp.jwt_validate`
against the JWKS, cached 1 h, refetched once on `unknown_kid`), keys the person by (provider, `oid`/`sub`)
(`idp_store.upsert_idp_user`, never by name or email), recomputes mapped memberships and the org role, keeps the
dashboard user store and cc_principals in line, and redirects to `/#/sso?code=<exchange>`. `POST
/api/auth/oidc/exchange` redeems that code (in memory, 60 s, single use, only with the HttpOnly SameSite=Strict
`cc_sso_bind` cookie set by the callback, JSON only, same origin) for the same body and session cookie as a password
sign-in. A failure is a plain page naming the check that failed (never a token) and an `sso_failed` audit
row. The ID token, access token, client secret and exchange code are never logged or audited.

`password_policy` tells the password sign-in whether SSO is on and the user is break-glass (decided per request)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import threading
import time
import urllib.request
from context_compiler.outbound_url import pinned_opener
from typing import Any, Callable, Optional
from urllib.parse import urlencode

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from context_compiler import idp, idp_store
from context_compiler.dashboard.security import client_ip
from context_compiler import workspace_store as ws_store

logger = logging.getLogger("context_compiler.oidc_api")

COOKIE = "cc_oidc"
COOKIE_PATH = "/auth/oidc"
COOKIE_TTL_S = 600
BIND_COOKIE = "cc_sso_bind"
BIND_PATH = "/api/auth/oidc/exchange"
DISCOVERY_TTL_S = 3600
DISCOVERY_FAIL_TTL_S = 10  # a down provider is asked again only after this long
JWKS_TTL_S = 3600
JWKS_FORCED_MIN_S = 30  # an unknown kid refetches the JWKS at most this often
EXCHANGE_TTL_S = 60
EXCHANGE_CAP = 1024
HTTP_TIMEOUT_S = 10
MAX_RESPONSE = 1024 * 1024
MAX_EXCHANGE_BODY = 4096


class SignInFailed(Exception):
    """A sign-in refused for `reason` (a fixed code: never driver text, never a token)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# --- small helpers ---------------------------------------------------------------------------------------------------

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _mac(body: str) -> str:
    from context_compiler.dashboard.security import token_secret
    # Domain-separated from dashboard tokens: a cookie never verifies as a token, nor a token as a cookie.
    return hmac.new(token_secret().encode(), (COOKIE + "." + body).encode(), hashlib.sha256).hexdigest()


def sign_cookie(payload: dict) -> str:
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    return f"{body}.{_mac(body)}"


def read_cookie(value: Optional[str], now: Optional[float] = None) -> Optional[dict]:
    """The payload of an unexpired, correctly signed `cc_oidc` cookie, else None (never raises)."""
    try:
        body, sig = (value or "").split(".")
        if not hmac.compare_digest(sig.encode(), _mac(body).encode()):
            return None
        payload = json.loads(_unb64(body))
        if not isinstance(payload, dict) or float(payload.get("exp", 0)) <= (time.time() if now is None else now):
            return None
        if not all(isinstance(payload.get(k), str) and payload[k] for k in ("s", "n", "v", "r")):
            return None
        return payload
    except Exception:  # noqa: BLE001 - anything unreadable is no cookie
        return None


def pkce_pair() -> tuple:
    """`(verifier, S256 challenge)` per RFC 7636."""
    verifier = secrets.token_urlsafe(64)
    return verifier, _b64(hashlib.sha256(verifier.encode("ascii")).digest())


def resolve_secret(ref: str) -> Optional[str]:
    """The client secret named by `ref`: `env:CC_OIDC_<NAME>`, or `file:PATH` inside CC_OIDC_SECRETS_DIR (checked
    again here, symlinks resolved: the stored reference is not trusted). None for anything else or when unset."""
    return idp_store.read_secret_ref(ref, "CC_OIDC_", idp_store.SECRETS_DIR_ENV)


def claimed_name(claims: dict) -> str:
    """The provider's name for the person (`preferred_username`, else `email`, else `name`, at most 255 characters;
    `user` when none): the userName kept for a new principal, and the hint its id is made from
    (`idp_store.username_hint`). The person is keyed by (provider, external id), never by this."""
    for key in ("preferred_username", "email", "name"):
        v = claims.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()[:255]
    return "user"


def username_hint(claims: dict) -> str:
    """A valid, non-reserved principal id hint from the token (idp_store.username_hint of `claimed_name`)."""
    return idp_store.username_hint(claimed_name(claims))


def _email(claims: dict) -> Optional[str]:
    v = claims.get("email")
    return v.strip() if isinstance(v, str) and v.strip() and len(v.strip()) <= 320 else None


def _fetch_json(url: str, form: Optional[dict] = None) -> dict:
    """GET (or POST a form to) `url` and parse a JSON object; raises on any failure. Only https URLs, or plain http
    to a loopback host (the same rule as the issuer)."""
    if not idp_store.issuer_allowed(url) or not url:
        raise ValueError("refused URL")
    data = urlencode(form).encode() if form is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    with pinned_opener(loopback_ok=True).open(req, timeout=HTTP_TIMEOUT_S) as r:  # noqa: S310 - scheme checked above
        raw = r.read(MAX_RESPONSE + 1)
    if len(raw) > MAX_RESPONSE:
        raise ValueError("response too large")
    out = json.loads(raw)
    if not isinstance(out, dict):
        raise ValueError("not a JSON object")
    return out


# --- provider documents (discovery and JWKS), cached -----------------------------------------------------------------

class ProviderCache:
    """Discovery documents per issuer and JWKS per URI, each kept up to an hour. An unknown `kid` forces one JWKS
    refetch (at most every JWKS_FORCED_MIN_S seconds per URI, so forged kids cannot hammer the provider)."""

    def __init__(self, fetch: Callable[..., dict] = _fetch_json, clock: Callable[[], float] = time.monotonic):
        self._fetch, self._clock = fetch, clock
        self._lock = threading.Lock()
        self._discovery: dict = {}
        self._discovery_failed: dict = {}
        self._jwks: dict = {}
        self._forced: dict = {}

    def discovery(self, issuer: str) -> dict:
        now = self._clock()
        with self._lock:
            hit = self._discovery.get(issuer)
            if hit and now - hit[0] < DISCOVERY_TTL_S:
                return hit[1]
            failed = self._discovery_failed.get(issuer)
            if failed is not None and now - failed < DISCOVERY_FAIL_TTL_S:
                raise SignInFailed("discovery_failed")
        try:
            doc = self._fetch(issuer.rstrip("/") + "/.well-known/openid-configuration")
            ok = doc.get("issuer") == issuer and all(
                isinstance(doc.get(k), str) and idp_store.issuer_allowed(doc[k]) and doc[k]
                for k in ("authorization_endpoint", "token_endpoint", "jwks_uri"))
        except Exception as e:  # noqa: BLE001
            logger.warning("OIDC discovery failed: %s", type(e).__name__)
            ok = False
        if not ok:
            with self._lock:
                self._discovery_failed[issuer] = now
            raise SignInFailed("discovery_failed")
        with self._lock:
            self._discovery[issuer] = (now, doc)
        return doc

    def jwks(self, uri: str, *, refresh: bool = False) -> Optional[dict]:
        """The JWKS; with `refresh`, a fresh copy, or None when a forced refetch ran too recently."""
        now = self._clock()
        with self._lock:
            hit = self._jwks.get(uri)
            if not refresh and hit and now - hit[0] < JWKS_TTL_S:
                return hit[1]
            if refresh:
                last = self._forced.get(uri)
                if last is not None and now - last < JWKS_FORCED_MIN_S:
                    return None
                self._forced[uri] = now
        try:
            doc = self._fetch(uri)
        except Exception as e:  # noqa: BLE001
            logger.warning("OIDC JWKS fetch failed: %s", type(e).__name__)
            raise SignInFailed("jwks_failed") from None
        if not isinstance(doc.get("keys"), list):
            raise SignInFailed("jwks_failed")
        with self._lock:
            self._jwks[uri] = (now, doc)
        return doc


# --- one-time exchange codes -----------------------------------------------------------------------------------------

class ExchangeCodes:
    """Dashboard sign-in results held under a random code for EXCHANGE_TTL_S seconds; each code redeems once, and
    only with the bind value set in the browser that finished the sign-in (kept as a SHA-256 hash): a code planted
    in another browser (login CSRF) is refused, and consumed."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._codes: dict = {}

    def put(self, result: dict, bind: str) -> str:
        code = secrets.token_urlsafe(32)
        bind_hash = hashlib.sha256(bind.encode()).hexdigest()
        now = self._clock()
        with self._lock:
            for k in [k for k, v in self._codes.items() if v[0] <= now]:
                del self._codes[k]
            while len(self._codes) >= EXCHANGE_CAP:
                del self._codes[next(iter(self._codes))]
            self._codes[code] = (now + EXCHANGE_TTL_S, result, bind_hash)
        return code

    def take(self, code: Any, bind: Any) -> Optional[dict]:
        if not isinstance(code, str) or not code:
            return None
        with self._lock:
            hit = self._codes.pop(code, None)  # consumed whatever happens next
        if hit is None or hit[0] <= self._clock():
            return None
        presented = hashlib.sha256(bind.encode()).hexdigest() if isinstance(bind, str) and bind else ""
        if not hmac.compare_digest(presented.encode(), hit[2].encode()):
            return None
        return hit[1]


# --- settings --------------------------------------------------------------------------------------------------------

def _has_pool(db: Any) -> bool:
    return db is not None and hasattr(db, "_pool")


def read_settings(db: Any) -> Optional[dict]:
    """The IdP settings, or None when there is no database with the identity tables. Raises on a database error."""
    if not _has_pool(db):
        return None
    with db._pool.connection() as conn:
        try:
            return idp_store.get_settings(conn)
        finally:
            conn.rollback()


def sso_on(settings: Optional[dict]) -> bool:
    return bool(settings and settings.get("sso_enabled") and settings.get("issuer") and settings.get("client_id"))


def password_policy(db: Any, username: str) -> tuple:
    """`(sso_enabled, break_glass)` for a password sign-in attempt in shared mode. Keyed on `sso_enabled` alone: an
    enabled but misconfigured provider still restricts passwords to break-glass accounts. Raises on a database error
    (the caller refuses the sign-in: fail closed)."""
    if not _has_pool(db):
        return False, False
    with db._pool.connection() as conn:
        try:
            from context_compiler import saml_store
            on = bool(idp_store.get_settings(conn).get("sso_enabled")) or saml_store.saml_enabled(conn)
            return on, (idp_store.is_break_glass(conn, username) if on else False)
        finally:
            conn.rollback()


class CallbackQueryRedactor(logging.Filter):
    """A filter for the `uvicorn.access` logger: the query string of `/auth/oidc/callback` (the authorization code
    and state) is replaced with `[redacted]` before the access line is written."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and any(isinstance(a, str) and a.startswith(COOKIE_PATH + "/callback?")
                                           for a in args):
            record.args = tuple(a.split("?", 1)[0] + "?[redacted]"
                                if isinstance(a, str) and a.startswith(COOKIE_PATH + "/callback?") else a
                                for a in args)
        return True


# --- pages -----------------------------------------------------------------------------------------------------------

#: The failure page follows the dashboard's theme: the saved choice (localStorage `cc.modern-theme`), else the system's, read by one tiny
#: inline script before the first paint. The page sends its own Content-Security-Policy with that script's hash (the dashboard's policy
#: allows no inline script), so nothing else can run in it. The palette is the sign-in screen's (globals.css `.cc-pre`), light and dark.
_FAILURE_SCRIPT = (
    "(function(){var t=null;try{var v=localStorage.getItem('cc.modern-theme');"
    "try{v=JSON.parse(v)}catch(e){}t=(v==='light'||v==='dark')?v:null}catch(e){}"
    "if(!t)t=(window.matchMedia&&window.matchMedia('(prefers-color-scheme: light)').matches)?'light':'dark';"
    "document.documentElement.setAttribute('data-theme',t)})()"
)
_FAILURE_CSS = (
    ":root{--bg:#090d14;--card:#10151d;--text:#e8ecf4;--muted:#9aa5b8;--border:rgba(255,255,255,.14);--accent:#22d3ee;--accent-ink:#031318;--bad:#f87171}"
    ":root[data-theme=light]{--bg:#ffffff;--card:#ffffff;--text:#161a22;--muted:#4b5563;--border:#e8eaee;--accent:#4f46e5;--accent-ink:#ffffff;--bad:#b91c1c}"
    "@media (prefers-color-scheme: light){:root:not([data-theme]){--bg:#ffffff;--card:#ffffff;--text:#161a22;--muted:#4b5563;--border:#e8eaee;--accent:#4f46e5;--accent-ink:#ffffff;--bad:#b91c1c}}"
    "*{box-sizing:border-box}body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px 16px;"
    "background:var(--bg);color:var(--text);font:15px/1.5 -apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,Inter,sans-serif}"
    "main{width:100%;max-width:420px;padding:24px;border:1px solid var(--border);border-radius:12px;background:var(--card)}"
    "h1{margin:0 0 12px;font-size:20px;color:var(--bad)}p{margin:0 0 12px}.muted{color:var(--muted);font-size:13px}"
    "code{font:13px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;padding:1px 6px;border-radius:6px;border:1px solid var(--border)}"
    "a.back{display:block;margin-top:16px;padding:10px 14px;border-radius:8px;background:var(--accent);color:var(--accent-ink);"
    "font-weight:700;text-align:center;text-decoration:none}a.back:focus-visible{outline:2px solid var(--accent);outline-offset:2px}"
)
_FAILURE_CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-"
                + base64.b64encode(hashlib.sha256(_FAILURE_SCRIPT.encode("utf-8")).digest()).decode("ascii")
                + "'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def failure_page(reason: str) -> HTMLResponse:
    safe = html.escape(str(reason)[:64])
    body = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            "<meta name=\"color-scheme\" content=\"light dark\"><title>Sign-in failed</title>"
            f"<script>{_FAILURE_SCRIPT}</script><style>{_FAILURE_CSS}</style></head><body><main>"
            "<h1>Single sign-on failed</h1>"
            f"<p>The sign-in could not be completed. Failed check: <code>{safe}</code></p>"
            "<p class=\"muted\">Nothing was changed. Go back and try again; if it keeps failing, ask an administrator.</p>"
            "<a class=\"back\" href=\"/\">Back to sign in</a></main></body></html>")
    resp = HTMLResponse(body, status_code=400, headers={"Cache-Control": "no-store", "Content-Security-Policy": _FAILURE_CSP})
    resp.delete_cookie(COOKIE, path=COOKIE_PATH)
    return resp


def _not_found() -> JSONResponse:
    return JSONResponse(status_code=404, content={"error": "Not found"})


def provision_principal(app: Any, db: Any, provider: str, claims: dict) -> tuple:
    """JIT principal + recompute in one transaction: `(principal_id, role, existed)`. `provider` is the principal
    source (OIDC or SAML sign-in alike); the person is keyed by (provider, `oid`/`sub`), never by name or email."""
    from context_compiler import identity
    users = app.state.users
    external_id = idp.subject_key(claims)
    if not external_id:
        raise SignInFailed("no_subject")
    user_name = claimed_name(claims)
    name = claims.get("name") if isinstance(claims.get("name"), str) else user_name
    with db._pool.connection() as conn:
        try:
            before = ws_store.current_epoch(conn)
            row = conn.execute("""SELECT principal_id, kind, status FROM cc_principals
                                  WHERE source = %s AND external_id = %s FOR UPDATE""",
                               (provider, external_id)).fetchone()
            if row is not None and row[1] != "user":
                raise SignInFailed("not_a_user")
            if row is not None and row[2] != "active":
                raise SignInFailed("account_disabled")
            try:
                # A local dashboard account the principal table does not know is never taken (suffixed); a
                # userName or email SCIM already stored is kept (keep_attrs).
                pid = idp_store.upsert_idp_user(conn, provider, external_id, user_name, name, _email(claims), True,
                                                taken=lambda n: users.get_user(n) is not None, keep_attrs=True)
            except ws_store.WorkspaceWriteError:
                raise SignInFailed("invalid_identity") from None
            local = users.get_user(pid)
            if local is not None and not idp_store.is_sso_account(conn, pid, pid):
                raise SignInFailed("username_conflict")  # an account sign-in did not make: never take it
            if local is not None and not local.active:
                raise SignInFailed("account_disabled")
            if local is None:
                idp_store.mark_sso_account(conn, pid, pid)  # recorded before the account is made
            role = idp_store.recompute_principal(conn, pid)["role"]
            from context_compiler import identity_sync  # automatic identity: grants at sign-in; no change while it is off
            sync_role = identity_sync.jit_at_sign_in(conn, provider, pid, external_id, claims)
            if sync_role is not None and identity_sync.ROLE_ORDER.get(sync_role, -1) > identity_sync.ROLE_ORDER.get(role, -1):
                role = sync_role
            ws_store.mirror_users(conn, [(pid, role, True)], complete=False)
            after = ws_store.current_epoch(conn)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    if after != before:
        try:
            identity.wait_for_ack(db._pool.connection, after)
        except Exception as e:  # noqa: BLE001
            logger.warning("replica acknowledgement failed: %s", type(e).__name__)
    return pid, role, row is not None


def dashboard_user(app: Any, pid: str, role: str) -> Any:
    """The dashboard account of a signed-in principal (made on first sign-in with a password nobody knows)."""
    users = app.state.users
    user = users.get_user(pid)
    if user is None:
        try:  # a random password nobody knows: this account signs in only through the provider
            users.create_user(pid, secrets.token_urlsafe(48), role)
        except ValueError:
            pass  # a concurrent first sign-in created it
    elif user.role != role:
        users.update_role(pid, role)  # refused only for the last admin, who then stays admin
    user = users.get_user(pid)
    if user is None or not user.active:
        raise SignInFailed("account_disabled")
    return user


def sso_policy_requires_mfa(db: Any) -> bool:
    """Whether the org requires the identity provider to assert MFA (`require_mfa_claim`). Raises on a database error
    (the caller refuses the sign-in: fail closed)."""
    from context_compiler import saml_store
    with db._pool.connection() as conn:
        try:
            return saml_store.get_policy(conn)["require_mfa_claim"]
        finally:
            conn.rollback()


# --- routes ----------------------------------------------------------------------------------------------------------

def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Callable] = None) -> None:
    from context_compiler import identity
    from context_compiler.dashboard.access import RefusalAggregator, cookie_secure, public_base, set_session_cookie
    from context_compiler.dashboard.auth import create_token

    app.state.oidc_cache = ProviderCache()
    app.state.oidc_exchange = ExchangeCodes()
    refusals = RefusalAggregator()
    access_log = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, CallbackQueryRedactor) for f in access_log.filters):
        access_log.addFilter(CallbackQueryRedactor())  # the callback's query carries the authorization code

    def shared() -> bool:
        return getattr(app.state, "install_mode", "local") == "shared"

    async def _audit(actor: str, action: str, resource: str, request: Request, detail: str = "") -> None:
        if audit is None:
            return
        try:
            await audit(actor, action, resource, request, detail)
        except Exception:  # noqa: BLE001 - auditing never breaks a sign-in
            pass

    async def _failed(request: Request, reason: str) -> HTMLResponse:
        peer = client_ip(request)
        for act, res, req, det in refusals.offer(peer, "sso_failed", "/auth/oidc/callback", request,
                                                 f"reason={reason}", budget=5):
            await _audit("anonymous", act, res, req, det)
        return failure_page(reason)

    # ── start ──

    def _start(request: Request) -> Response:
        settings = read_settings(get_db())
        if not sso_on(settings):
            return _not_found()
        doc = app.state.oidc_cache.discovery(settings["issuer"])
        state, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        verifier, challenge = pkce_pair()
        redirect_uri = public_base(request) + "/auth/oidc/callback"
        scopes = settings.get("scopes") or "openid"
        if "openid" not in scopes.split():
            scopes = "openid " + scopes
        query = urlencode({"response_type": "code", "client_id": settings["client_id"], "redirect_uri": redirect_uri,
                           "scope": scopes, "state": state, "nonce": nonce, "code_challenge": challenge,
                           "code_challenge_method": "S256"})
        endpoint = doc["authorization_endpoint"]
        resp = RedirectResponse(endpoint + ("&" if "?" in endpoint else "?") + query, status_code=302,
                                headers={"Cache-Control": "no-store"})
        resp.set_cookie(COOKIE, sign_cookie({"s": state, "n": nonce, "v": verifier, "r": redirect_uri,
                                             "exp": int(time.time()) + COOKIE_TTL_S}),
                        max_age=COOKIE_TTL_S, path=COOKIE_PATH, httponly=True, samesite="lax",
                        secure=cookie_secure(request))
        return resp

    @app.get("/auth/oidc/start")
    async def oidc_start(request: Request):
        if not shared():
            return _not_found()
        try:
            return await run_in_threadpool(_start, request)
        except SignInFailed as e:
            return await _failed(request, e.reason)
        except Exception as e:  # noqa: BLE001 - a fixed answer; driver text can carry the DSN
            logger.warning("OIDC start failed: %s", type(e).__name__)
            return await _failed(request, "sign_in_unavailable")

    # ── callback ──

    def _validate(settings: dict, doc: dict, id_token: str, nonce: str) -> dict:
        cache = app.state.oidc_cache
        jwks = cache.jwks(doc["jwks_uri"])
        out = idp.jwt_validate(id_token, jwks, settings["issuer"], settings["client_id"], nonce)
        if not out["valid"] and out["reason"] == "unknown_kid":
            fresh = cache.jwks(doc["jwks_uri"], refresh=True)
            if fresh is not None:
                out = idp.jwt_validate(id_token, fresh, settings["issuer"], settings["client_id"], nonce)
        if not out["valid"]:
            raise SignInFailed(out["reason"])
        return out["claims"]

    def _principal(db: Any, settings: dict, claims: dict) -> tuple:
        return provision_principal(app, db, settings["provider_name"], claims)

    def _dashboard_user(pid: str, role: str) -> Any:
        return dashboard_user(app, pid, role)

    def _callback(request: Request) -> tuple:
        q = request.query_params
        settings = read_settings(get_db())
        if not sso_on(settings):
            return _not_found(), None
        if q.get("error"):
            raise SignInFailed("provider_error")
        cookie = read_cookie(request.cookies.get(COOKIE))
        state = q.get("state") or ""
        if cookie is None or not hmac.compare_digest(cookie["s"].encode(), state.encode()):
            raise SignInFailed("state_mismatch")
        code = q.get("code") or ""
        if not code:
            raise SignInFailed("missing_code")
        doc = app.state.oidc_cache.discovery(settings["issuer"])
        secret = resolve_secret(settings.get("client_secret_ref") or "")
        if settings.get("client_secret_ref") and secret is None:
            raise SignInFailed("client_secret_unavailable")
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": cookie["r"],
                "client_id": settings["client_id"], "code_verifier": cookie["v"]}
        if secret is not None:
            form["client_secret"] = secret
        try:
            tokens = _fetch_json(doc["token_endpoint"], form)
        except Exception as e:  # noqa: BLE001 - the body may echo the code: never logged
            logger.warning("OIDC token exchange failed: %s", type(e).__name__)
            raise SignInFailed("token_exchange_failed") from None
        id_token = tokens.get("id_token")
        if not isinstance(id_token, str) or not id_token:
            raise SignInFailed("token_exchange_failed")
        claims = _validate(settings, doc, id_token, cookie["n"])
        db = get_db()
        if getattr(db, "read_only", False):
            raise SignInFailed("read_only")
        if sso_policy_requires_mfa(db):  # require_mfa_claim: the provider must say MFA was done
            acr = [claims["acr"]] if isinstance(claims.get("acr"), str) else []
            if not idp.mfa_asserted(claims.get("amr"), acr):
                raise SignInFailed("mfa_not_asserted")
        pid, role, existed = _principal(db, settings, claims)
        user = _dashboard_user(pid, role)
        token = create_token(user.username, user.role, version=user.token_version)
        bind = secrets.token_urlsafe(32)
        exchange = app.state.oidc_exchange.put({"token": token, "username": user.username, "role": user.role}, bind)
        resp = RedirectResponse("/#/sso?code=" + exchange, status_code=302, headers={"Cache-Control": "no-store"})
        resp.delete_cookie(COOKIE, path=COOKIE_PATH)
        resp.set_cookie(BIND_COOKIE, bind, max_age=EXCHANGE_TTL_S, path=BIND_PATH, httponly=True, samesite="strict",
                        secure=cookie_secure(request))
        return resp, (user.username, f"provider={settings['provider_name']} role={user.role} "
                                     f"jit={'no' if existed else 'yes'}")

    @app.get("/auth/oidc/callback")
    async def oidc_callback(request: Request):
        if not shared():
            return _not_found()
        try:
            resp, trail = await run_in_threadpool(_callback, request)
        except SignInFailed as e:
            return await _failed(request, e.reason)
        except Exception as e:  # noqa: BLE001
            logger.warning("OIDC callback failed: %s", type(e).__name__)
            return await _failed(request, "sign_in_unavailable")
        if trail is not None:
            await _audit(trail[0], "sso_login", "/auth/oidc/callback", request, trail[1])
        return resp

    # ── exchange and status ──

    @app.post("/api/auth/oidc/exchange")
    async def oidc_exchange(request: Request):
        if not shared():
            return _not_found()
        ctype = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":  # keeps simple cross-site form posts out
            return JSONResponse(status_code=415, content={"error": "Content-Type must be application/json"})
        origin = request.headers.get("origin")
        if origin is not None:  # the public URL's origin when CC_DASHBOARD_PUBLIC_URL is set
            if origin.rstrip("/").lower() != public_base(request).lower():
                return JSONResponse(status_code=403, content={"error": "cross-origin request refused"})
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_EXCHANGE_BODY:
                return JSONResponse(status_code=413, content={"error": "request body too large"})
        try:
            data = json.loads(bytes(raw))
        except ValueError:
            data = None
        result = app.state.oidc_exchange.take(data.get("code") if isinstance(data, dict) else None,
                                              request.cookies.get(BIND_COOKIE))
        if result is None:
            return JSONResponse(status_code=400, content={"error": "invalid or expired code"})
        resp = JSONResponse(content={"token": result["token"], "username": result["username"],
                                     "role": result["role"]}, headers={"Cache-Control": "no-store"})
        set_session_cookie(resp, result["token"], request)
        resp.delete_cookie(BIND_COOKIE, path=BIND_PATH)
        return resp

    @app.get("/api/auth/sso")
    async def sso_status():
        if not shared():
            return _not_found()
        try:
            settings = await run_in_threadpool(read_settings, get_db())
        except Exception as e:  # noqa: BLE001
            logger.warning("SSO status unavailable: %s", type(e).__name__)
            settings = None
        return {"enabled": sso_on(settings),
                "provider_name": (settings or {}).get("provider_name") or "entra"}
