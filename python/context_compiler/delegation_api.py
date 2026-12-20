"""Delegated administration routes (enterprise model D-E1): list, appoint and remove department admins, application
owners and auditors, and the caller's own delegated scopes. Shared mode only (404 otherwise, like departments).

Every authority check is the Rust core's (`delegation.decide`, op `delegated_decide`) from scope facts: the caller's
dashboard role (`admin` = org admin of the default organization), its delegated scopes (`delegation.delegated_scopes`)
and the workspaces it administers, against the target scope's ancestry. The route permission is `read` and the scope
class `global`: the handler's Rust decision is the gate. Every grant and revoke writes an audit row with the actor's
role and the scope."""
from __future__ import annotations

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import catalog, delegation, delegation_store as store, workspace_api
from context_compiler import workspace_store as ws_store
from context_compiler.catalog_api import _bad, _json_body, _principal_dict
from context_compiler.dashboard import permissions

ORG = catalog.ORG_DEFAULT


def facts_of_actor(conn, h) -> dict:
    """The caller as the Rust delegated decider takes it: `{sub, role, org_id, scopes}` (delegated scopes, the
    workspaces it administers, its custom-role assignments). `h` is the workspace helpers object."""
    p = _principal_dict()
    sub = str(p.get("sub") or "")
    scopes = delegation.delegated_scopes(conn, sub)
    try:
        ws_admin = sorted(w["id"] for w in h.my_workspaces(conn) if w.get("ws_role") == "admin" and w.get("id"))
    except Exception:  # noqa: BLE001 - no workspace-admin facts: fewer allowances, never more
        ws_admin = []
    from context_compiler import custom_role_access
    return {"sub": sub, "role": str(p.get("role") or ""), "org_id": ORG,
            "scopes": {**scopes, "workspace_admin": ws_admin,
                       "custom": custom_role_access.assignments_for(conn, p)}}


def register_routes(app, get_db, audit=None):
    h = workspace_api.register_routes(app, get_db, audit, helpers_only=True)

    def unavailable():
        return None if h.features() else _bad(404, "delegation_shared_mode_required")

    def actor_facts(conn) -> dict:
        return facts_of_actor(conn, h)

    def options():
        out = delegation.core_op("delegated_roles")
        return out["roles"] if out else []

    def read_list(action, kind, sid, **filters):
        def fn(conn):
            lin = store.lineage(conn, ORG, kind, sid)
            if lin is None or lin["org_id"] != ORG:
                return None
            v = delegation.decide(actor_facts(conn), action, lin)
            if not v["allowed"]:
                return {"__deny__": v["reason"]}
            return {"delegations": store.listing(conn, ORG, **filters), "role_options": options(),
                    "candidates": store.candidates(conn, department_id=filters.get("department_id"),
                                                   application_id=filters.get("application_id"))}
        out, error = h.read(fn)
        if error:
            return error
        if out is None:
            return _bad(404, "scope_not_found")
        if "__deny__" in out:
            return _bad(403, out["__deny__"])
        return out

    @app.get("/api/account/me/scopes")
    def my_scopes():
        if unavailable():
            return unavailable()

        def fn(conn):
            facts = actor_facts(conn)
            return {"principal_id": facts["sub"], "org_id": ORG, "org_admin": permissions.org_admin(facts["role"]),
                    **{k: v for k, v in facts["scopes"].items() if k != "custom"},
                    "departments": store.department_names(conn, facts["scopes"]["department_admin"]),
                    "department_admin_scope": delegation.effective_scope_for(conn, facts["sub"], "department_admin"),
                    "role_options": options()}
        out, error = h.read(fn)
        return error or out

    @app.get("/api/account/delegations")
    def org_delegations(application_id: str = "", scope_kind: str = ""):
        if unavailable():
            return unavailable()
        if application_id:
            return read_list("delegated.application.view", "application", application_id,
                             application_id=application_id)
        if scope_kind and scope_kind not in ("org", "department", "application"):
            return _bad(400, "invalid_scope_kind")
        return read_list("delegated.delegations.read", "org", ORG, scope_kind=scope_kind or None)

    @app.get("/api/account/departments/{department_id}/delegations")
    def department_delegations(department_id: str):
        if unavailable():
            return unavailable()
        return read_list("delegated.delegations.read", "department", department_id, department_id=department_id)

    async def grant(request: Request, department_id: str = ""):
        if unavailable():
            return unavailable()
        body, error = await _json_body(request)
        if error:
            return error
        held: dict = {}

        def work(conn, actor):
            if not isinstance(body, dict):
                raise ws_store.WorkspaceWriteError("invalid_delegation_fields")
            lin = store.lineage(conn, ORG, str(body.get("scope_kind") or ""), str(body.get("scope_id") or ""))
            if lin is None or lin["org_id"] != ORG or (department_id and lin["department_id"] != department_id):
                raise ws_store.WorkspaceWriteError("scope_not_found")
            v = delegation.decide(actor_facts(conn), "delegated.grant", lin, target_role=str(body.get("role") or ""))
            if not v["allowed"]:
                raise workspace_api._Forbidden(v["reason"])
            held["as"] = v.get("held_as") or ""
            return store.create(conn, ORG, body, actor, held["as"])
        out, replicas, err = await run_in_threadpool(h.write, work)
        if err is not None:
            return err
        await h.record(request, "delegation_grant", out["delegation_id"], store.detail(out, held.get("as", "")), replicas)
        return {"delegation": out}

    async def revoke(request: Request, delegation_id: str, department_id: str = ""):
        if unavailable():
            return unavailable()
        held: dict = {}

        def work(conn, actor):
            row = store.get(conn, ORG, delegation_id)
            if row is None or row["revoked_at"] is not None:
                return None
            lin = store.lineage(conn, ORG, row["scope_kind"], row["scope_id"])
            if lin is None or (department_id and lin["department_id"] != department_id):
                return None
            v = delegation.decide(actor_facts(conn), "delegated.revoke", lin, target_role=row["role"])
            if not v["allowed"]:
                raise workspace_api._Forbidden(v["reason"])
            held["as"] = v.get("held_as") or ""
            return store.revoke(conn, ORG, delegation_id, actor)
        out, replicas, err = await run_in_threadpool(h.write, work)
        if err is not None:
            return err
        if out is None:
            return _bad(404, "delegation_not_found")
        await h.record(request, "delegation_revoke", delegation_id, store.detail(out, held.get("as", "")), replicas)
        return {"delegation": out}

    @app.post("/api/account/delegations")
    async def org_grant(request: Request):
        return await grant(request)

    @app.delete("/api/account/delegations/{delegation_id}")
    async def org_revoke(delegation_id: str, request: Request):
        return await revoke(request, delegation_id)

    @app.post("/api/account/departments/{department_id}/delegations")
    async def department_grant(department_id: str, request: Request):
        return await grant(request, department_id)

    @app.delete("/api/account/departments/{department_id}/delegations/{delegation_id}")
    async def department_revoke(department_id: str, delegation_id: str, request: Request):
        return await revoke(request, delegation_id, department_id)
