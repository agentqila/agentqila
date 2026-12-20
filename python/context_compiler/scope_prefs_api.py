"""`GET/PUT /api/account/scope-prefs`: the signed-in person's scope-tree sidebar preferences (spec 2026-11-25-scope-tree-sidebar).

Thin. Every rule (stars cap, hidden keys, order lists, size limit) is Rust (`cc-policy` `scope_prefs`, `_core.scope_prefs_normalize_json`);
the nodes the person may open come from the same facts the organization tree uses (`_core.org_tree_visible_nodes_json`). The document is
kept as one small string in the person's own preferences (`user.prefs["scope_prefs"]`, like the onboarding progress; no new store)
and never shows in the Profile page's preference list. Scope class `global`, permission `read`: the handler only ever reads or writes
the caller's own document (no username in the path or body). An API-key session has no account: GET gives the empty document, PUT 403.

    GET -> the normalized document; PUT {v, stars, hidden, order, page_order, recent} -> the document after normalization; 413 over 32 KB.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import catalog

logger = logging.getLogger("context_compiler.scope_prefs_api")

ROUTES = (("GET", "/api/account/scope-prefs"), ("PUT", "/api/account/scope-prefs"))
PREF = "scope_prefs"
MAX_BODY = 32 * 1024
NOSTORE = {"Cache-Control": "no-store"}


def _core_json(fn: str, arg: str) -> dict:
    from context_compiler import _core
    out = json.loads(getattr(_core, fn)(arg))
    return out if isinstance(out, dict) else {}


def normalize(doc: Any, nodes: dict) -> dict:
    """The Rust normalization: `{ok, doc}` or `{ok: False, error}`."""
    return _core_json("scope_prefs_normalize_json", json.dumps({"doc": doc, "nodes": nodes}))


def empty_doc() -> dict:
    return normalize({}, {})["doc"]


def _stored(user: Any) -> Any:
    try:
        return json.loads((getattr(user, "prefs", None) or {}).get(PREF) or "{}")
    except ValueError:
        return {}


def visible_nodes(guard: Any, principal: dict, get_db: Callable[[], Any]) -> dict:
    """The node ids the person may open (Rust), from the facts the org-tree route reads. Blocking."""
    from context_compiler import org_tree_api
    facts = org_tree_api.base_facts(guard, principal, get_db, None)
    facts["org"] = {"id": catalog.ORG_DEFAULT, "name": "Organization"}
    return _core_json("org_tree_visible_nodes_json", json.dumps(facts))


def register_routes(app: Any, get_db: Callable[[], Any]) -> None:
    def account(request: Request):
        p = getattr(request.state, "user", None) or {}
        name = str(p.get("sub") or "")
        user = app.state.users.get_user(name) if name and p.get("via") != "api_key" else None
        return p, name, user

    @app.get("/api/account/scope-prefs")
    async def get_scope_prefs(request: Request):
        principal, _name, user = account(request)
        if not principal:
            return JSONResponse(status_code=401, content={"error": "Unauthorized. Sign in at /api/auth/login."}, headers=NOSTORE)
        if user is None:
            return JSONResponse(empty_doc(), headers=NOSTORE)
        guard = getattr(request.state, "cc_scope_guard", None)
        try:
            nodes = await run_in_threadpool(visible_nodes, guard, principal, get_db)
        except Exception as e:  # noqa: BLE001 - unreadable facts: serve what is stored, trimmed to the rules that need no node list
            logger.warning("scope-prefs: nodes unavailable: %s", type(e).__name__)
            nodes = None
        res = normalize(_stored(user), nodes) if nodes is not None else {}
        if not res.get("ok"):
            return JSONResponse(empty_doc(), headers=NOSTORE)
        return JSONResponse(res["doc"], headers=NOSTORE)

    @app.put("/api/account/scope-prefs")
    async def put_scope_prefs(request: Request):
        principal, name, user = account(request)
        if not principal:
            return JSONResponse(status_code=401, content={"error": "Unauthorized. Sign in at /api/auth/login."}, headers=NOSTORE)
        if user is None:
            return JSONResponse(status_code=403, content={"error": "no_account", "detail": "this credential is not a person's account, so preferences cannot be saved"}, headers=NOSTORE)
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BODY:
                return JSONResponse(status_code=413, content={"error": "too_large"}, headers=NOSTORE)
        try:
            body = json.loads(bytes(raw))
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"error": "expected a scope_prefs object"}, headers=NOSTORE)
        guard = getattr(request.state, "cc_scope_guard", None)
        try:
            nodes = await run_in_threadpool(visible_nodes, guard, principal, get_db)
        except Exception as e:  # noqa: BLE001
            logger.warning("scope-prefs: nodes unavailable: %s", type(e).__name__)
            return JSONResponse(status_code=503, content={"error": "preferences unavailable"}, headers=NOSTORE)
        res = normalize(body, nodes)
        if not res.get("ok"):
            code = 413 if res.get("error") == "too_large" else 400
            return JSONResponse(status_code=code, content={"error": res.get("error") or "invalid"}, headers=NOSTORE)
        doc = res["doc"]
        done = await run_in_threadpool(lambda: app.state.users.update_profile(name, prefs={PREF: json.dumps(doc, separators=(",", ":"))}))
        if not done:
            return JSONResponse(status_code=403, content={"error": "no_account"}, headers=NOSTORE)
        return JSONResponse(doc, headers=NOSTORE)
