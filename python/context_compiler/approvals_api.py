"""Approvals routes (slice 8, part B). Registered by dashboard/server.py with one call (register_routes).

The split of responsibilities (docs/registry-approvals.md):
- WHO MAY act is asked of `registry_authz` (the Rust decide), for every call, BEFORE the backend is touched. The UI never
  decides: it reads `can` from these routes and shows the reason when an action is not allowed.
- WHAT THE RULES REQUIRE (quorum, stages, separation of duties, two-key) is the approvals engine's, behind the backend.
- The page shows the queue.

Routes (every one is in ROUTE_PERMISSIONS, ROUTE_SCOPES (`catalog`: the handler decides per scope itself) and
ADDED_SINCE; `read` for the lists, `write` for the actions: the ceiling only, the real gate is `registry_authz`):
- `GET /api/approvals?view=mine|pending|all&status=&q=`: the queue. `pending` is "waiting for me": open requests the
  caller may approve. Honest when no backend is connected: `backend.connected` is false and the list is empty.
- `GET /api/approvals/{id}`: one request with its audit trail, the explanation text, `can` per action (allowed + why)
  and the two-key state of a cross-organization request.
- `POST /api/approvals/{id}/{action}` (`approve`, `reject`, `request-changes`, `comment`, `delegate`, `withdraw`,
  `revoke`): body `{reason (required), expected_version (required), to (delegate)}`. Audit row first, strictly (nothing
  changes when it cannot be written); a stale `expected_version` is 409 `stale_request`.

The actor (organization, role, groups) is built from the authenticated session and the server's stores
(`registry_authz.actor_for`), never from the body. Content-free: names, ids, scopes, reasons the people wrote.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import approvals_backend as ab, registry_authz as ra

logger = logging.getLogger("context_compiler.approvals_api")

ROUTES = (
    ("GET", "/api/approvals"), ("GET", "/api/approvals/{request_id}"), ("POST", "/api/approvals/{request_id}/{action}"),
)
VIEWS = ("mine", "pending", "all")
#: URL action -> backend method / audit action.
ACTION_OF = {"approve": "approve", "reject": "reject", "request-changes": "request_changes", "comment": "comment",
             "delegate": "delegate", "withdraw": "withdraw", "revoke": "revoke"}
MAX_LIST = 200
REASON_TEXT = {
    "grant": "You hold this permission at this scope.",
    "role_admin": "You are an administrator of this organization.",
    "local_mode": "This install has one user.",
    "no_grant": "You do not hold the approve permission at this scope. Ask an administrator for the permission.",
    "deny_grant": "A rule denies this action for you or one of your groups at this scope.",
    "environment_not_granted": "Your permission is limited to other environments than this asset's.",
    "environment_mismatch": "You are working in a different environment than this asset's.",
    "cross_org_requires_two_key": "This asset belongs to another organization. Approval across organizations needs a key from each organization.",
    "other_org": "This scope belongs to another organization.",
    "no_role": "Your account has no role here.",
    "insufficient": "Your role is not high enough for this action.",
    "unknown_scope": "This request's scope is not in the catalog.",
    "unsupported_core": "The policy engine is out of date and refuses this action. Rebuild or upgrade the core.",
    "engine_error": "The policy engine could not decide, so the action is refused.",
    "not_submitter": "Only the person who submitted the request can withdraw it.",
    "not_open": "This request is no longer open.",
    "invalid_environment": "This request names an environment the engine does not know.",
}
_NEEDS_OPEN = ("approve", "reject", "request_changes", "delegate", "withdraw")


def _err(status: int, code: str, message: str = "") -> JSONResponse:
    return JSONResponse({"error": code, **({"message": message} if message else {})}, status_code=status)


def explain_reason(reason: str) -> str:
    return REASON_TEXT.get(str(reason), "The policy engine refused this action.")


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Callable[..., Any]] = None,
                    mode: Any = "shared") -> None:
    """`audit(actor, action, resource_id, request, detail)` is the dashboard's strict audit writer. The backend and the
    facts provider are read from `app.state` at request time (`approvals_backend`, `registry_facts`), so a host or a test
    can set them after the app is built; the defaults are the not-connected stub and the catalog tables."""
    if not hasattr(app.state, "approvals_backend"):
        app.state.approvals_backend = ab.RemoteCapMeshBackend()
    if not hasattr(app.state, "registry_facts"):
        app.state.registry_facts = ra.DbFacts(get_db)

    def _mode() -> str:
        m = mode() if callable(mode) else mode
        return "local" if str(m) == "local" else "shared"

    def _user(request: Request) -> dict:
        u = getattr(request.state, "user", None)
        return u if isinstance(u, dict) else {}

    def _actor(request: Request) -> dict:
        u = _user(request)
        extras = {}
        try:
            extras = app.state.registry_facts.actor_extras(str(u.get("sub") or ""))
        except Exception as e:  # noqa: BLE001 - no facts: no groups, default organization (nothing is widened)
            logger.debug("actor facts: %s", type(e).__name__)
        return ra.actor_for(u, extras)

    def _facts() -> ra.RegistryFacts:
        return app.state.registry_facts.facts()

    def _decide(key: str, row: dict, actor: dict, facts: ra.RegistryFacts) -> dict:
        """The decision for `key` (a backend action) on this request: always the Rust engine's."""
        env = row.get("environment") or None
        m = _mode()
        if key in _NEEDS_OPEN and row.get("status") not in ab.OPEN_STATUSES:
            return {"allowed": False, "reason": "not_open"}
        if key == "revoke" and row.get("status") != "approved":
            return {"allowed": False, "reason": "not_open"}
        scope = row.get("scope") or ""
        facts = _with_asset(facts, row)
        if key in ("approve", "reject", "request_changes", "delegate"):
            if row.get("partner_org"):  # two-key: act in the organization the actor belongs to
                if actor.get("org") == row.get("org"):
                    pass
                elif actor.get("org") == row.get("partner_org"):
                    scope = row.get("partner_scope") or ""
                else:
                    return {"allowed": False, "reason": "cross_org_requires_two_key"}
            return ra.may_approve(actor, scope, facts, env, m)
        if key == "comment":
            if actor.get("sub") and actor.get("sub") == row.get("submitter"):
                return {"allowed": True, "reason": "submitter"}
            return ra.may_approve(actor, scope, facts, env, m)
        if key == "withdraw":
            if actor.get("sub") != row.get("submitter"):
                return {"allowed": False, "reason": "not_submitter"}
            return ra.may_submit(actor, scope, facts, env, m)
        if key == "revoke":
            return ra.may_revoke(actor, scope, facts, env, m)
        return {"allowed": False, "reason": "unknown_action"}

    def _with_asset(facts: ra.RegistryFacts, row: dict) -> ra.RegistryFacts:
        ns = row.get("asset_namespace")
        if ns and row.get("scope") and row["scope"] not in facts.asset_namespaces:
            return ra.RegistryFacts(nodes=facts.nodes, grants=facts.grants, admins=facts.admins, memberships=facts.memberships,
                                    asset_namespaces={**facts.asset_namespaces, row["scope"]: ns})
        return facts

    def _can(row: dict, actor: dict, facts: ra.RegistryFacts) -> dict:
        out = {}
        for url, key in ACTION_OF.items():
            d = _decide(key, row, actor, facts)
            out[url] = {"allowed": bool(d.get("allowed")), "reason": d.get("reason"),
                        "text": explain_reason(d.get("reason")) if not d.get("allowed") else ""}
        return out

    def _two_key(row: dict, facts: ra.RegistryFacts, actor: dict) -> Optional[dict]:
        if not row.get("partner_org"):
            return None
        keys = row.get("keys") or {}
        held = [{"org": o, "sub": keys[o]} for o in (row["org"], row["partner_org"]) if o in keys]
        return {"orgs": [row["org"], row["partner_org"]], "held": held,
                "missing": [o for o in (row["org"], row["partner_org"]) if o not in keys]}

    def _backend() -> ab.ApprovalsBackend:
        return app.state.approvals_backend

    def _backend_info(b: ab.ApprovalsBackend) -> dict:
        return {"connected": bool(b.connected), "name": b.name,
                "message": "" if b.connected else "No approvals backend connected"}

    @app.get("/api/approvals")
    async def approvals_list(request: Request, view: str = "all", status: str = "", q: str = ""):
        if view not in VIEWS:
            return _err(422, "unknown_view")
        if status and status not in ab.STATUSES:
            return _err(422, "unknown_status")
        b = _backend()
        info = _backend_info(b)
        actor = _actor(request)

        def build() -> dict:
            try:
                rows = b.list_requests({"view": view, "status": status, "q": q[:100]}, actor)
            except ab.ApprovalError as e:
                if e.code == "approvals_unavailable":
                    return {"backend": info, "view": view, "requests": [], "counts": {}}
                raise
            facts = _facts()
            out, counts = [], {}
            for r in rows[:MAX_LIST]:
                counts[r["status"]] = counts.get(r["status"], 0) + 1
                d = _decide("approve", r, actor, facts)
                r = {**r, "can_approve": bool(d.get("allowed"))}
                if view == "pending" and not r["can_approve"]:
                    continue
                out.append(r)
            return {"backend": info, "view": view, "requests": out, "counts": counts, "truncated": len(rows) > MAX_LIST}
        try:
            return await run_in_threadpool(build)
        except ab.ApprovalError as e:
            return _err(e.status, e.code, str(e))
        except Exception as e:  # noqa: BLE001
            logger.warning("approvals list: %s", type(e).__name__)
            return _err(503, "approvals_unavailable", "The approvals queue could not be read.")

    @app.get("/api/approvals/{request_id}")
    async def approvals_get(request_id: str, request: Request):
        b = _backend()
        actor = _actor(request)

        def build() -> dict:
            row = b.get_request(request_id)
            facts = _facts()
            actor_org = actor.get("org")
            if actor_org not in (row.get("org"), row.get("partner_org")):
                raise ab.ApprovalError("not_found")  # another organization's request does not exist for this caller
            return {"backend": _backend_info(b), "request": row, "can": _can(row, actor, facts),
                    "two_key": _two_key(row, facts, actor)}
        try:
            return await run_in_threadpool(build)
        except ab.ApprovalError as e:
            return _err(e.status, e.code, str(e))
        except Exception as e:  # noqa: BLE001
            logger.warning("approvals get: %s", type(e).__name__)
            return _err(503, "approvals_unavailable", "The request could not be read.")

    @app.post("/api/approvals/{request_id}/{action}")
    async def approvals_act(request_id: str, action: str, request: Request):
        key = ACTION_OF.get(action)
        if key is None:
            return _err(404, "unknown_action")
        db = get_db()
        if db is not None and getattr(db, "read_only", False):
            return _err(403, "dashboard is read-only")
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        if not isinstance(body, dict):
            body = {}
        reason = str(body.get("reason") or "").strip()
        ev = body.get("expected_version")
        if not reason:
            return _err(422, "reason_required", "A reason is required.")
        if len(reason) > 1000:
            return _err(422, "invalid_request", "The reason is too long.")
        if not isinstance(ev, int) or isinstance(ev, bool):
            return _err(422, "invalid_request", "expected_version is required.")
        to = str(body.get("to") or "").strip()[:128]
        if key == "delegate" and not to:
            return _err(422, "invalid_request", "Name the person to delegate to.")
        b = _backend()
        actor = _actor(request)

        # 1. who may: the Rust decide, before the backend is called
        def authorise() -> tuple:
            row = b.get_request(request_id)
            if actor.get("org") not in (row.get("org"), row.get("partner_org")):
                raise ab.ApprovalError("not_found")
            return row, _decide(key, row, actor, _facts())
        try:
            row, verdict = await run_in_threadpool(authorise)
        except ab.ApprovalError as e:
            return _err(e.status, e.code, str(e))
        except Exception as e:  # noqa: BLE001
            logger.warning("approvals authorise: %s", type(e).__name__)
            return _err(503, "approvals_unavailable", "The request could not be read.")
        if not verdict.get("allowed"):
            return JSONResponse({"error": "forbidden", "reason": verdict.get("reason"),
                                 "message": explain_reason(verdict.get("reason"))}, status_code=403)
        # 2. audit before the change (strict)
        if audit is not None:
            try:
                await audit(actor.get("sub") or "unknown", f"approval_{key}", request_id, request,
                            f"{row.get('name', '')} [{row.get('scope', '')}] v{ev}: {reason}"[:500])
            except Exception:  # noqa: BLE001
                return _err(503, "audit_unavailable", "The audit log could not be written; the request was not changed.")

        # 3. the engine applies its rules and the change
        def apply() -> dict:
            fn = getattr(b, key)
            if key == "delegate":
                return fn(request_id, actor, reason, ev, to=to)
            return fn(request_id, actor, reason, ev)
        try:
            got = await run_in_threadpool(apply)
        except ab.ApprovalError as e:
            return _err(e.status, e.code, str(e))
        except Exception as e:  # noqa: BLE001
            logger.warning("approvals %s failed: %s", key, type(e).__name__)
            return _err(503, "approvals_unavailable", "The change was not applied.")
        return {"ok": True, "request": got, "two_key": _two_key(got, ra.RegistryFacts(), actor)}
