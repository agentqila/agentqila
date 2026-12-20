"""`GET/POST /api/onboarding`: the "Get started" checklist. Thin. Rust owns the steps, who sees which, the done-rules and the progress
rules (`cc-policy::onboarding`); this module gathers the facts that already exist (the System map facts, the user store), keeps the
person's own progress as one small string in their own preferences (`user.prefs["onboarding"]`, no new store), and calls the core.

- `GET /api/onboarding` (read): the checklist for the caller: steps with state (done / skipped / todo), percent, `show_banner`, `next`.
- `POST /api/onboarding {action, step?}` (read: it changes only the caller's own progress): done | skip | reset | dismiss | resume | restart.
  409 `no_account` when the credential is not a person's account (nothing to save progress on).
Facts are counts and flags only. Administrators get the user count; a plain user does not."""
from __future__ import annotations

import json
import logging
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import _core
from context_compiler.dashboard.permissions import allowed

logger = logging.getLogger("context_compiler.onboarding_api")

ROUTES = (("GET", "/api/onboarding"), ("POST", "/api/onboarding"))
PREF = "onboarding"
MAX_BODY = 1024
NOSTORE = {"Cache-Control": "no-store"}


def evaluate(admin: bool, facts: dict, progress: dict, can_save: bool) -> dict:
    return json.loads(_core.onboarding_json(json.dumps({"admin": admin, "facts": facts, "progress": progress, "can_save": can_save})))


def apply(admin: bool, progress: dict, req: dict) -> dict:
    return json.loads(_core.onboarding_apply_json(json.dumps({"admin": admin, "progress": progress, "request": req})))


def _progress_of(user: Any) -> dict:
    try:
        v = json.loads((getattr(user, "prefs", None) or {}).get(PREF) or "{}")
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def register_routes(app: Any, facts_of: Optional[Callable[[Request], dict]] = None, org_name_of: Optional[Callable[[], Optional[str]]] = None) -> None:
    """`facts_of(request)` returns the System map facts (best effort; may be empty). Injectable for tests. `org_name_of()` returns the
    organization's stored name on a shared install (None when it cannot be read); the Rust step rule decides whether it counts as named."""
    def users():
        return app.state.users

    def me(request: Request):
        p = getattr(request.state, "user", None) or {}
        name = str(p.get("sub") or "")
        return name, (users().get_user(name) if name else None), bool(allowed(str(p.get("role") or ""), "users"))

    def gather(request: Request, user: Any, admin: bool) -> dict:
        facts: dict = {}
        try:
            facts.update(facts_of(request) if facts_of else {})
        except Exception as e:  # noqa: BLE001 - a fact that cannot be read is left out: the step says it could not be checked
            logger.warning("onboarding: facts could not be read: %s", type(e).__name__)
        if user is not None:
            facts["account_weak"] = bool(getattr(user, "weak_password", False))
        if admin:
            if org_name_of is not None and getattr(app.state, "install_mode", "local") == "shared":
                facts["shared"] = True
                try:
                    facts["org_name"] = org_name_of()
                except Exception as e:  # noqa: BLE001 - unreadable: the step says it could not be checked
                    logger.warning("onboarding: organization name could not be read: %s", type(e).__name__)
            try:
                facts["users"] = sum(1 for u in users().list_users() if u.get("active"))
            except Exception as e:  # noqa: BLE001
                logger.warning("onboarding: users could not be counted: %s", type(e).__name__)
        return facts

    async def view(request: Request):
        _name, user, admin = me(request)
        facts = await run_in_threadpool(lambda: gather(request, user, admin))
        out = evaluate(admin, facts, _progress_of(user) if user is not None else {}, user is not None)
        return JSONResponse(out, headers=NOSTORE)

    @app.get("/api/onboarding")
    async def get_onboarding(request: Request):
        """The Get started checklist for this caller (Rust rules)."""
        return await view(request)

    @app.post("/api/onboarding")
    async def post_onboarding(request: Request):
        """Mark a step done, skip it, reset it, dismiss or resume the checklist: this caller's own progress only."""
        name, user, admin = me(request)
        if user is None:
            return JSONResponse(status_code=409, content={"error": "no_account", "detail": "this credential is not a person's account, so progress cannot be saved"})
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BODY:
                return JSONResponse(status_code=413, content={"error": "too large"})
        try:
            req = json.loads(bytes(raw))
        except ValueError:
            req = None
        if not isinstance(req, dict):
            return JSONResponse(status_code=400, content={"error": "expected {action, step?}"})
        res = apply(admin, _progress_of(user), req)
        if not res.get("ok"):
            return JSONResponse(status_code=422, content={"error": res.get("error") or "invalid"})
        done = await run_in_threadpool(lambda: users().update_profile(name, prefs={PREF: json.dumps(res["progress"], separators=(",", ":"))}))
        if not done:
            return JSONResponse(status_code=409, content={"error": "no_account"})
        return await view(request)
