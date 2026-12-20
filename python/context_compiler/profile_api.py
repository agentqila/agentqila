"""The signed-in person's own profile (Profile page), registered by dashboard/server.py. Thin: the Rust core decides what
a value may be (`profile_validate_field`, `profile_check_password`, `profile_options`); this module authenticates, stores
in the users file (`UserStore.update_profile`) and audits.

- `GET /api/profile`: the caller's identity, security state, preferences and the option lists for the dropdowns.
  The caller is the token's own account: there is no username in the path, so a person can neither read nor write
  another person's profile through it. A credential with no account (the dashboard API key) gets 404 `no_profile`.
- `PATCH /api/profile` `{display_name?, email?, preferences?: {theme, ui_mode, landing_page, time_zone, date_format}}`.
- `POST /api/profile/password` `{current_password, new_password}`: the current password is checked first and counted
  in the sign-in FailureLimiter (per address and per account, exactly like `POST /api/auth/login`); the rules are
  Rust's; the audit row is written first (503 when it cannot be); the session version moves up, so every older
  sign-in ends, and the caller gets a fresh session token (the same credential a sign-in returns).
- `POST /api/profile/sessions/end-others`: moves the session version up and returns a fresh token for this browser.
- `GET /api/admin/users/{username}/profile` (users permission): read-only view of another account. 404 when there is none.

No password, hash, MFA secret or recovery code is ever in a response, a log or an audit row."""
from __future__ import annotations

import logging
import time
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import mfa
from context_compiler.dashboard.permissions import allowed  # the core decides who holds `users` (an administrator)

logger = logging.getLogger("context_compiler.profile_api")

MAX_BODY = 8192
NOSTORE = {"Cache-Control": "no-store"}
PREF_FIELDS = ("theme", "ui_mode", "landing_page", "time_zone", "date_format")


def _core():
    from context_compiler import _core as core
    if not hasattr(core, "profile_options"):
        raise RuntimeError("core_too_old")
    return core


def register_routes(app: Any, audit: Optional[Callable] = None, audit_strict: Optional[Callable] = None,
                    sso_made: Optional[Callable] = None) -> None:
    def users():
        return app.state.users

    async def body_of(request: Request) -> Optional[dict]:
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BODY:
                return None
        import json
        try:
            data = json.loads(bytes(raw))
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    async def record(actor: str, action: str, resource: str, request: Request, detail: str = "") -> None:
        if audit is not None:
            try:
                await audit(actor, action, resource, request, detail)
            except Exception:  # noqa: BLE001 - auditing never breaks a request
                pass

    def peer(request: Request) -> str:
        from context_compiler.dashboard.security import client_ip
        return client_ip(request)

    def me(request: Request):
        p = getattr(request.state, "user", None) or {}
        name = str(p.get("sub") or "")
        return name, (users().get_user(name) if name else None)

    def unavailable(e: Exception) -> JSONResponse:
        logger.warning("profile core unavailable: %s", type(e).__name__)
        return JSONResponse(status_code=503, content={"error": "the profile service is unavailable; the core needs a rebuild"})

    async def is_sso(username: str) -> bool:
        if sso_made is None:
            return False
        try:
            return bool(await run_in_threadpool(sso_made, username))
        except Exception:  # noqa: BLE001 - fail closed: treat as not changeable
            return True

    def mfa_state(user) -> dict:
        return {"enrolled": bool(mfa.enrolled(user)), "required": users().mfa_required}

    def public_identity(user) -> dict:
        return {"username": user.username, "display_name": user.display_name or "", "email": user.email or "",
                "role": user.role, "is_admin": allowed(user.role, "users"), "active": user.active,
                "created_at": user.created_at or None, "last_login": user.last_login or None}

    def prefs_of(user, options: dict) -> dict:
        return {name: user.prefs.get(name) if user.prefs.get(name) in {o["value"] for o in options[name]["options"]}
                else options[name]["default"] for name in PREF_FIELDS}

    @app.get("/api/profile")
    async def profile_get(request: Request):
        name, user = me(request)
        if user is None:
            return JSONResponse(status_code=404, content={"error": "no_profile",
                                "detail": "this credential is not a person's account, so it has no profile"})
        try:
            core = _core()
        except RuntimeError as e:
            return unavailable(e)
        from context_compiler.dashboard.security import MIN_PASSWORD_LEN
        options = core.profile_options()
        sso = await is_sso(name)
        return JSONResponse(headers=NOSTORE, content={
            **public_identity(user),
            "sso": sso,
            "mfa": mfa_state(user),
            "password": {"can_change": not sso, "min_length": MIN_PASSWORD_LEN,
                         "reason": "This account signs in through your identity provider; change the password there." if sso else "",
                         "rules": core.profile_password_rules(MIN_PASSWORD_LEN)},
            # Sign-in tokens are signed and stateless: the server keeps a session version per account, not a list of
            # devices. So there is nothing honest to list; what exists is ending every other sign-in at once.
            "sessions": {"listed": False, "can_end_others": True,
                         "note": "Sign-ins are not stored per device, so there is no device list. "
                                 "You can end every other sign-in of this account at once."},
            "preferences": prefs_of(user, options),
            "options": options,
        })

    @app.patch("/api/profile")
    async def profile_patch(request: Request):
        name, user = me(request)
        data = await body_of(request)
        if user is None:
            return JSONResponse(status_code=404, content={"error": "no_profile"})
        if data is None or not data or set(data) - {"display_name", "email", "preferences"}:
            return JSONResponse(status_code=400, content={
                "error": "expected {display_name?, email?, preferences?}"})
        try:
            core = _core()
        except RuntimeError as e:
            return unavailable(e)
        fields: dict = {}
        problems: dict = {}

        def check(field: str, value: Any) -> None:
            if not isinstance(value, str):
                problems[field] = f"{field}: expected text"
                return
            ok, out = core.profile_validate_field(field, value)
            if ok:
                fields[field] = out
            else:
                problems[field] = out

        for f in ("display_name", "email"):
            if f in data:
                check(f, data[f])
        prefs: dict = {}
        if "preferences" in data:
            raw = data["preferences"]
            if not isinstance(raw, dict) or not raw or set(raw) - set(PREF_FIELDS):
                return JSONResponse(status_code=400, content={"error": "preferences: expected some of " + ", ".join(PREF_FIELDS)})
            for f, v in raw.items():
                check(f, v)
                if f in fields:
                    prefs[f] = fields.pop(f)
        if problems:
            return JSONResponse(status_code=422, content={"error": "invalid", "fields": problems})
        done = await run_in_threadpool(lambda: users().update_profile(
            name, display_name=fields.get("display_name"), email=fields.get("email"), prefs=prefs or None))
        if not done:
            return JSONResponse(status_code=404, content={"error": "no_profile"})
        await record(name, "profile_update", name, request,
                     "fields=" + ",".join(sorted([*fields, *(f"pref.{k}" for k in prefs)])))
        return await profile_get(request)

    def signed_in_only(request: Request, what: str) -> Optional[JSONResponse]:
        """A refusal when the caller came in with a personal API key: credentials and sessions are changed by a person who
        signed in, never by a key (a leaked key would otherwise swap itself for a session and mint keys that outlive it)."""
        if (getattr(request.state, "user", None) or {}).get("via") == "user_api_key":
            return JSONResponse(status_code=403, content={"error": "sign_in_required", "reason": f"an API key cannot {what}: sign in"})
        return None

    async def fresh_session(request: Request, username: str, body: dict) -> JSONResponse:
        """The answer with a new session token for this browser (the old one ended with the version bump)."""
        from context_compiler.dashboard.access import set_session_cookie
        from context_compiler.dashboard.auth import create_token
        user = users().get_user(username)
        token = create_token(user.username, user.role, version=user.token_version)
        resp = JSONResponse(content={**body, "token": token}, headers=NOSTORE)
        set_session_cookie(resp, token, request)
        return resp

    @app.post("/api/profile/password")
    async def profile_password(request: Request):
        name, user = me(request)
        if (refused := signed_in_only(request, "change the password")) is not None:
            return refused
        data = await body_of(request)
        if user is None:
            return JSONResponse(status_code=404, content={"error": "no_profile"})
        if data is None or not isinstance(data.get("current_password"), str) or not isinstance(data.get("new_password"), str):
            return JSONResponse(status_code=400, content={"error": "expected {\"current_password\", \"new_password\"}"})
        try:
            core = _core()
        except RuntimeError as e:
            return unavailable(e)
        # Same limiter and keys as the sign-in route: a stolen session cannot be used to guess the password offline.
        keys = (f"ip:{peer(request)}", f"user:{name.lower()}")
        now, limiter = int(time.time()), app.state.signin_limiter
        if any(limiter.blocked(k, now) for k in keys):
            await record(name, "password_change_rate_limited", name, request)
            return JSONResponse(status_code=429, headers={"Retry-After": "60"},
                                content={"error": "Too many attempts; try again in a minute"})
        if await is_sso(name):
            return JSONResponse(status_code=422, content={
                "error": "this account signs in through the identity provider and has no local password"})
        ok = await run_in_threadpool(users().authenticate, name, data["current_password"])
        if not ok:
            for k in keys:
                limiter.fail(k, now)
            await record(name, "password_change_failed", name, request, "current password refused")
            return JSONResponse(status_code=403, content={"error": "current_password_wrong"})
        from context_compiler.dashboard.security import MIN_PASSWORD_LEN
        broken = core.profile_check_password(name, data["current_password"], data["new_password"], MIN_PASSWORD_LEN)
        if broken:
            return JSONResponse(status_code=422, content={"error": "weak_password", "broken": broken})
        if audit_strict is not None:  # the row first, without the password; no record, no change
            try:
                await audit_strict(name, "password_change", name, request)
            except Exception as e:  # noqa: BLE001
                logger.warning("password change refused, audit failed: %s", type(e).__name__)
                return JSONResponse(status_code=503, content={"error": "the audit record could not be written; nothing was changed"})
        try:
            await run_in_threadpool(users().set_password, name, data["new_password"])
        except ValueError as e:  # the store's own rule (default password) — the same decision, reported plainly
            return JSONResponse(status_code=422, content={"error": "weak_password", "broken": ["default_password"], "detail": str(e)})
        except Exception as e:  # noqa: BLE001 - the store could not write: nothing changed
            logger.warning("password change failed: %s", type(e).__name__)
            return JSONResponse(status_code=503, content={"error": "the user store is unavailable; nothing was changed"})
        return await fresh_session(request, name, {"ok": True, "other_sessions_ended": True})

    @app.get("/api/profile/api-keys")
    async def api_keys_list(request: Request):
        name, user = me(request)
        if user is None:
            return JSONResponse(status_code=404, content={"error": "no_profile"})
        return JSONResponse(headers=NOSTORE, content={"keys": users().list_api_keys(name)})

    @app.post("/api/profile/api-keys")
    async def api_keys_create(request: Request):
        """`{name, expires_days?}` -> the key, once. A key cannot mint another (a leaked key would then outlive its own
        revocation): the caller must have signed in."""
        name, user = me(request)
        if user is None:
            return JSONResponse(status_code=404, content={"error": "no_profile"})
        if (refused := signed_in_only(request, "create another key")) is not None:
            return refused
        data = await body_of(request)
        label = (data or {}).get("name")
        days = (data or {}).get("expires_days", 90)
        if data is None or not isinstance(label, str) or not label.strip() or isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= 365:
            return JSONResponse(status_code=400, content={"error": "expected {\"name\": text, \"expires_days\": 0-365 (0: no expiry)}"})
        if audit_strict is not None:
            try:
                await audit_strict(name, "api_key_create", name, request, f"label={label.strip()[:40]}")
            except Exception as e:  # noqa: BLE001
                logger.warning("api key refused, audit failed: %s", type(e).__name__)
                return JSONResponse(status_code=503, content={"error": "the audit record could not be written; nothing was changed"})
        made = await run_in_threadpool(users().create_api_key, name, label, days)
        if made is None:
            return JSONResponse(status_code=409, content={"error": "key_limit", "reason": "revoke one first (10 keys per account)"})
        key, record = made
        return JSONResponse(status_code=201, headers=NOSTORE, content={"key": key, "record": record,
                                                                         "note": "copy it now: it is not shown again"})

    @app.delete("/api/profile/api-keys/{key_id}")
    async def api_keys_revoke(key_id: str, request: Request):
        name, user = me(request)
        if user is None:
            return JSONResponse(status_code=404, content={"error": "no_profile"})
        if not await run_in_threadpool(users().revoke_api_key, name, key_id):
            return JSONResponse(status_code=404, content={"error": "no such key"})
        await record(name, "api_key_revoke", name, request, f"key={key_id}")
        return JSONResponse(headers=NOSTORE, content={"ok": True})

    @app.post("/api/profile/sessions/end-others")
    async def profile_end_others(request: Request):
        name, user = me(request)
        if (refused := signed_in_only(request, "end sessions")) is not None:
            return refused
        if user is None:
            return JSONResponse(status_code=404, content={"error": "no_profile"})
        if audit_strict is not None:
            try:
                await audit_strict(name, "sessions_end_others", name, request)
            except Exception as e:  # noqa: BLE001
                logger.warning("session end refused, audit failed: %s", type(e).__name__)
                return JSONResponse(status_code=503, content={"error": "the audit record could not be written; nothing was changed"})
        try:
            await run_in_threadpool(users().bump_session, name)
        except Exception as e:  # noqa: BLE001
            logger.warning("session end failed: %s", type(e).__name__)
            return JSONResponse(status_code=503, content={"error": "the user store is unavailable; nothing was changed"})
        return await fresh_session(request, name, {"ok": True})

    @app.get("/api/admin/users/{username}/profile")
    async def admin_profile_get(username: str, request: Request):
        user = users().get_user(username)
        if user is None:
            return JSONResponse(status_code=404, content={"error": "no such user"})
        return JSONResponse(headers=NOSTORE, content={
            **public_identity(user), "sso": await is_sso(username), "mfa": {"enrolled": bool(mfa.enrolled(user))},
            "read_only": True})
