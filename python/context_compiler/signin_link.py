"""One-time dashboard sign-in link (ten-minute setup): `aq quickstart` prints a link that opens the dashboard signed in.

An admin (already signed in) asks for a link; the dashboard keeps only a hash of it, in memory. Opening the link signs in as
that admin, once: a second use, an expired link (the core's lifetime, at most 5 minutes) and a request from a non-loopback peer
are refused. Whether a presented link is valid is the core's decision (`onboarding_signin_decision`); this module holds the
tokens and sets the session cookie, as the password sign-in does. The link carries no password and is never logged.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
from typing import Any, Callable, Optional

from starlette.requests import Request  # module level: FastAPI resolves the handlers' annotations here

MAX_PENDING = 8
LINK_PATH = "/auth/signin-link"
ISSUE_PATH = "/api/auth/signin-link"


def _core() -> Any:
    from context_compiler import _core as core
    return core


class LinkStore:
    """Hashes of issued links: {sha256: [username, issued_at, used]}. Process memory only; a restart voids every link."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._links: dict = {}

    @staticmethod
    def _h(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def issue(self, username: str) -> str:
        token = secrets.token_urlsafe(32)
        now = int(self._clock())
        ttl = _core().onboarding_signin_ttl()
        with self._lock:
            for k in [k for k, v in self._links.items() if v[2] or now - v[1] > ttl]:
                del self._links[k]
            while len(self._links) >= MAX_PENDING:
                del self._links[min(self._links, key=lambda k: self._links[k][1])]
            self._links[self._h(token)] = [username, now, False]
        return token

    def redeem(self, token: str, peer: str) -> tuple:
        """`(decision, username)`: `allow` consumes the link. The core decides; an unknown link is `expired`."""
        key = self._h(token or "")
        with self._lock:
            row = self._links.get(key)
            if row is None:
                return ("expired" if _core().onboarding_is_loopback(peer) else "not_loopback"), ""
            decision = _core().onboarding_signin_decision(row[1], int(self._clock()), bool(row[2]), _core().onboarding_is_loopback(peer))
            if decision == "allow":
                row[2] = True
            return decision, row[0] if decision == "allow" else ""


def safe_next(value: Optional[str]) -> str:
    """Where to land: a path on this dashboard only (never another site)."""
    v = (value or "").strip()
    return v if v.startswith("/") and not v.startswith("//") and "\\" not in v and len(v) <= 200 else "/"


def register_routes(app: Any, users: Any, audit: Optional[Callable] = None, clock: Callable[[], float] = time.time) -> LinkStore:
    from fastapi.responses import JSONResponse, RedirectResponse

    from context_compiler.dashboard.access import public_base, set_session_cookie
    from context_compiler.dashboard.auth import create_token

    store = LinkStore(clock)
    app.state.signin_links = store

    async def _audit(actor: str, action: str, resource: str, request: Request, detail: str = "") -> None:
        if audit is None:
            return
        try:
            await audit(actor, action, resource, request, detail)
        except Exception:  # noqa: BLE001 - auditing never breaks a sign-in
            pass

    @app.post(ISSUE_PATH)
    async def issue_link(request: Request):
        """An admin asks for a one-time link to this dashboard (loopback callers only). Returns `{url, expires_in}`."""
        p = getattr(request.state, "user", None) or {}
        peer = request.client.host if request.client else ""
        if not _core().onboarding_is_loopback(peer):
            return JSONResponse(status_code=403, content={"error": "sign-in links are issued to loopback callers only"})
        name = str(p.get("sub") or "")
        user = users.get_user(name) if p.get("via") == "token" else None
        if user is None or str(user.role) != "admin":
            return JSONResponse(status_code=403, content={"error": "a sign-in link is issued to a signed-in admin"})
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        nxt = safe_next(body.get("next") if isinstance(body, dict) else None)
        token = store.issue(user.username)
        await _audit(user.username, "signin_link_issued", ISSUE_PATH, request)
        return JSONResponse(content={"url": f"{public_base(request)}{LINK_PATH}?t={token}&next={nxt}",
                                     "expires_in": _core().onboarding_signin_ttl()})

    @app.get(LINK_PATH)
    async def use_link(request: Request):
        peer = request.client.host if request.client else ""
        decision, name = store.redeem(request.query_params.get("t", ""), peer)
        if decision != "allow":
            await _audit("anonymous", "signin_link_refused", LINK_PATH, request, f"reason={decision}")
            return JSONResponse(status_code=401 if decision != "not_loopback" else 403,
                                content={"error": "this sign-in link cannot be used", "reason": decision})
        user = users.get_user(name)
        if user is None:
            return JSONResponse(status_code=401, content={"error": "this sign-in link cannot be used", "reason": "expired"})
        token = create_token(user.username, user.role, version=user.token_version)
        resp = RedirectResponse(safe_next(request.query_params.get("next")), status_code=303)
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Referrer-Policy"] = "no-referrer"
        set_session_cookie(resp, token, request)
        await _audit(user.username, "signin_link_login", LINK_PATH, request)
        return resp

    return store
