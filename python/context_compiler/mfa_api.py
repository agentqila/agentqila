"""MFA routes for local password accounts (security review F-12), registered by dashboard/server.py. The decisions
(TOTP, recovery codes) are Rust's (`mfa.py` over `idp`); the sign-in step itself is in `POST /api/auth/login`
(`otp` field; see mfa.login_gate).

- `POST /api/auth/mfa/enrol` `{username, password}` (public: it authenticates itself with the password, so an account
  the installation requires MFA of can enrol before it has a session): a new secret, sealed and pending. The answer
  carries the secret and the `otpauth://` URI once; the page draws the QR code from the URI.
- `POST /api/auth/mfa/confirm` `{username, password, otp}`: a valid code for the pending secret activates MFA and
  returns the ten recovery codes, once.
- `GET /api/auth/mfa`: the signed-in account's state `{enrolled, required}`.
- `GET|PUT /api/auth/mfa-policy`: whether the installation requires MFA of every local account (admin: `config`).
- `POST /api/auth/users/{username}/mfa-reset`: an admin removes a user's MFA (lost device); audited.

Password and code failures count in the sign-in FailureLimiter (per address and per account) exactly like the login
route, and are audited as `login_failed`. Secrets, codes and recovery codes are never logged or audited."""
from __future__ import annotations

import logging
import time
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import mfa

logger = logging.getLogger("context_compiler.mfa_api")

MAX_BODY = 4096


def register_routes(app: Any, audit: Optional[Callable] = None) -> None:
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
        if audit is None:
            return
        try:
            await audit(actor, action, resource, request, detail)
        except Exception:  # noqa: BLE001 - auditing never breaks a request
            pass

    def peer(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    async def password_user(request: Request, data: dict):
        """`(user, None)` when username + password are right, else `(None, response)`; failures are counted."""
        username = str(data.get("username") or "")[:255]
        keys = (f"ip:{peer(request)}", f"user:{username.lower()}")
        now = int(time.time())
        limiter = app.state.signin_limiter
        if any(limiter.blocked(k, now) for k in keys):
            return None, JSONResponse(status_code=429, content={"error": "Too many sign-in attempts; try again in a minute"},
                                      headers={"Retry-After": "60"})
        user = await run_in_threadpool(users().authenticate, username, str(data.get("password") or ""))
        if not user:
            for k in keys:
                limiter.fail(k, now)
            await record("anonymous", "login_failed", "/api/auth/mfa", request, "mfa enrolment: invalid credentials")
            return None, JSONResponse(status_code=401, content={"error": "Invalid credentials"})
        return user, None

    @app.post("/api/auth/mfa/enrol")
    async def mfa_enrol(request: Request):
        data = await body_of(request)
        if data is None:
            return JSONResponse(status_code=400, content={"error": "expected {\"username\", \"password\"}"})
        user, err = await password_user(request, data)
        if err is not None:
            return err
        if mfa.enrolled(user):
            return JSONResponse(status_code=409, content={"error": "already_enrolled"})
        try:
            made = await run_in_threadpool(mfa.begin, users(), user.username)
        except ValueError:
            return JSONResponse(status_code=409, content={"error": "already_enrolled"})
        except Exception as e:  # noqa: BLE001 - a fixed answer; nothing was stored
            logger.warning("MFA enrolment failed: %s", type(e).__name__)
            return JSONResponse(status_code=503, content={"error": "mfa_unavailable"})
        if made is None:
            return JSONResponse(status_code=503, content={"error": "mfa_unavailable"})
        await record(user.username, "mfa_enrol_started", user.username, request)
        return JSONResponse(content=made, headers={"Cache-Control": "no-store"})

    @app.post("/api/auth/mfa/confirm")
    async def mfa_confirm(request: Request):
        data = await body_of(request)
        if data is None:
            return JSONResponse(status_code=400, content={"error": "expected {\"username\", \"password\", \"otp\"}"})
        user, err = await password_user(request, data)
        if err is not None:
            return err
        now = int(time.time())
        codes = await run_in_threadpool(mfa.confirm, users(), user, str(data.get("otp") or ""), now)
        if codes is None:
            for k in (f"ip:{peer(request)}", f"user:{user.username.lower()}"):
                app.state.signin_limiter.fail(k, now)
            await record(user.username, "mfa_failed", user.username, request, "enrolment confirmation")
            return JSONResponse(status_code=400, content={"error": "invalid_otp"})
        await record(user.username, "mfa_enrolled", user.username, request)
        return JSONResponse(content={"enrolled": True, "recovery_codes": codes}, headers={"Cache-Control": "no-store"})

    @app.get("/api/auth/mfa")
    async def mfa_state(request: Request):
        p = getattr(request.state, "user", None) or {}
        user = users().get_user(str(p.get("sub") or ""))
        return {"enrolled": bool(user and mfa.enrolled(user)), "required": users().mfa_required}

    @app.get("/api/auth/mfa-policy")
    async def mfa_policy_get(request: Request):
        return {"required": users().mfa_required,
                "enrolled": [u["username"] for u in users().list_users() if u.get("mfa")]}

    @app.put("/api/auth/mfa-policy")
    async def mfa_policy_put(request: Request):
        data = await body_of(request)
        if data is None or not isinstance(data.get("required"), bool):
            return JSONResponse(status_code=400, content={"error": "expected {\"required\": true|false}"})
        await run_in_threadpool(users().set_mfa_required, data["required"])
        p = getattr(request.state, "user", None) or {}
        await record(str(p.get("sub") or "unknown"), "mfa_policy_set", "mfa_required", request,
                     f"required={str(data['required']).lower()}")
        return {"required": data["required"]}

    @app.post("/api/auth/users/{username}/mfa-reset")
    async def mfa_reset(username: str, request: Request):
        p = getattr(request.state, "user", None) or {}
        from context_compiler.dashboard import scope as _scope_mod
        refused = await run_in_threadpool(_scope_mod.install_target_refusal, app, p, username)
        if refused is not None:  # an install administrator's account: only an install administrator resets it
            return refused
        done = await run_in_threadpool(users().mfa_reset, username)
        if not done:
            return JSONResponse(status_code=404, content={"error": "no MFA for that user"})
        await record(str(p.get("sub") or "unknown"), "mfa_reset", username, request)
        return {"ok": True}
