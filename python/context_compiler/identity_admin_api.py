"""Identity administration in the Account console (`/api/account/identity/*`, C3 R3). Registered by
dashboard/server.py; every route is in ROUTE_PERMISSIONS and ROUTE_SCOPES (ACCOUNT: org admins), and answers 404 outside
shared mode. Task 6 adds service principals: create (the client secret is shown once), list (never a secret or hash),
revoke (the credential, its live `sp_access` tokens, and a withdraw that waits for the proxy replicas to acknowledge).
Every write writes one audit row (actor, action, ids; never a secret). Errors are fixed messages (no driver text)."""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import catalog, idp_store
from context_compiler import workspace_store as ws_store
from context_compiler.catalog_api import _bad, _json_body, _principal_dict

logger = logging.getLogger("context_compiler.identity_admin_api")

CLIENT_ID = re.compile(r"^ccsp_[0-9a-f]{16}$")
ID_SEG = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
MAX_ROWS = 1000


from context_compiler import workspace_mode  # noqa: E402


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Callable] = None) -> None:
    def shared() -> bool:
        return getattr(app.state, "install_mode", "local") == "shared"

    def actor() -> str:
        return str(_principal_dict().get("sub") or "unknown")

    def run(fn: Callable, write: bool):
        """fn(conn) in one transaction: `(result, replicas, None)` or `(None, None, error response)`; a result of
        None is a missing target. A write that moved the auth epoch waits for the replicas to acknowledge it."""
        from context_compiler import identity
        db = get_db()
        if db is None:
            return None, None, _bad(503, "No database")
        if write and getattr(db, "read_only", False):
            return None, None, _bad(403, "dashboard is read-only")
        try:
            with db._pool.connection() as conn:
                before = ws_store.current_epoch(conn)
                out = fn(conn)
                after = ws_store.current_epoch(conn)
                if out is None or not write:
                    conn.rollback()
                    return out, None, None
                conn.commit()
        except idp_store.LastBreakGlass as e:  # before WorkspaceWriteError, its base
            return None, None, _bad(409, str(e))
        except ws_store.WorkspaceWriteError as e:
            return None, None, _bad(400, str(e))
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("identity request failed: %s", type(e).__name__)
            return None, None, _bad(503, "identity request failed")
        replicas = None
        if after != before:
            try:
                replicas = identity.wait_for_ack(db._pool.connection, after)
            except Exception as e:  # noqa: BLE001
                logger.warning("replica acknowledgement failed: %s", type(e).__name__)
                replicas = {"acked": 0, "pending": -1}
        return out, replicas, None

    async def record(request: Request, action: str, resource: str, detail: str = "",
                     replicas: Optional[dict] = None) -> None:
        if audit is None:
            return
        if replicas is not None:
            detail = (detail + " " if detail else "") + f"acked={replicas['acked']} pending={replicas['pending']}"
        try:
            await audit(actor(), action, resource, request, detail[:1000])
        except Exception:  # noqa: BLE001 - auditing never breaks a request
            pass

    def not_found():
        return _bad(404, "not found")

    # -- service principals --

    @app.get("/api/account/identity/service-principals")
    async def sp_list(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")
        out, _, err = await run_in_threadpool(run, idp_store.list_service_principals, False)
        return err or {"service_principals": out[:MAX_ROWS]}

    @app.post("/api/account/identity/service-principals")
    async def sp_create(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")
        body, err = await _json_body(request)
        if err:
            return err
        name = body.get("name")
        if not isinstance(name, str):
            return _bad(400, "name is required")
        who = actor()
        owner = body.get("owner_principal_id")
        out, replicas, err = await run_in_threadpool(
            run, lambda c: idp_store.create_service_principal(c, name, who, owner), True)
        if err is not None:
            return err
        await record(request, "service_principal_create", out["client_id"], f"principal_id={out['principal_id']}",
                     replicas)
        return {"principal_id": out["principal_id"], "client_id": out["client_id"],
                "client_secret": out["client_secret"]}

    @app.put("/api/account/identity/service-principals/{principal_id}/owner")
    async def sp_owner(principal_id: str, request: Request):
        """Name (or, with an empty `owner_principal_id`, clear) the accountable user of a service principal or agent
        principal. The Rust core decides who may be named: an active user."""
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")
        if not ID_SEG.match(principal_id) and not re.match(r"^[A-Za-z0-9_.:@/-]{1,255}$", principal_id):
            return _bad(404, "service principal not found")
        body, err = await _json_body(request)
        if err:
            return err
        owner = body.get("owner_principal_id")
        out, replicas, err = await run_in_threadpool(
            run, lambda c: idp_store.set_principal_owner(c, principal_id, owner), True)
        if err is not None:
            return err
        if out is None:
            return _bad(404, "service principal not found")
        await record(request, "service_principal_owner", principal_id, f"owner={out['owner_principal_id'] or ''}", replicas)
        return {**out, "replicas": replicas}

    @app.delete("/api/account/identity/service-principals/{client_id}")
    async def sp_revoke(client_id: str, request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")
        if not CLIENT_ID.match(client_id):
            return _bad(404, "service principal not found")
        who = actor()
        out, replicas, err = await run_in_threadpool(
            run, lambda c: idp_store.revoke_service_credential(c, client_id, who) or None, True)
        if err is not None:
            return err
        if out is None:
            return _bad(404, "service principal not found")
        await record(request, "service_principal_revoke", client_id, "", replicas)
        return {"ok": True, "replicas": replicas}

    # -- settings --

    def settings_view(conn) -> dict:
        out = idp_store.get_settings(conn)
        out["scim_token_active"] = idp_store.scim_token_active(conn)
        return out

    def dashboard_admins() -> list:
        """The active dashboard admins. A failure to read the user store propagates: never an empty list."""
        return [u["username"] for u in app.state.users.list_users() if u.get("role") == "admin" and u.get("active")]

    async def admins_or_503():
        try:
            return await run_in_threadpool(dashboard_admins), None
        except Exception as e:  # noqa: BLE001
            logger.warning("dashboard user store unreadable: %s", type(e).__name__)
            return None, _bad(503, "the dashboard user store could not be read")

    @app.get("/api/account/identity/settings")
    async def settings_get(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")
        out, _, err = await run_in_threadpool(run, settings_view, False)
        return err or {"settings": out}

    @app.put("/api/account/identity/settings")
    async def settings_put(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")
        body, err = await _json_body(request)
        if err:
            return err
        admins, err = await admins_or_503()
        if err is not None:
            return err
        who = actor()

        def work(conn):
            before = {r["username"] for r in idp_store.list_break_glass(conn)}
            changed = idp_store.put_settings(conn, body, who, admins=admins)
            marked = sorted({r["username"] for r in idp_store.list_break_glass(conn)} - before)
            return {"changed": changed, "settings": settings_view(conn), "_marked": marked}

        out, replicas, err = await run_in_threadpool(run, work, True)
        if err is not None:
            return err
        marked = out.pop("_marked")
        if out["changed"]:  # the first SSO enable names the accounts it made break-glass
            detail = "keys=" + ",".join(sorted(body)) + (f" break_glass_marked={','.join(marked)}" if marked else "")
            await record(request, "identity_settings_update", "settings", detail, replicas)
        return out

    # -- group mappings --

    def recomputed(conn, group_id: str) -> dict:
        """Recompute the group's members (same transaction): the answer, with the SSO-made accounts' new roles."""
        roles = idp_store.recompute_group(conn, group_id)
        return {"ok": True, "recomputed": {"principals": len(roles)}, "_roles": idp_store.sso_roles(conn, roles)}

    async def follow_roles(out: dict) -> dict:
        """After commit: the SSO-made dashboard accounts take their computed role (access.py reads the role from
        the user store, so the next request already has it)."""
        out = dict(out)
        roles = out.pop("_roles", None)
        if roles:
            await run_in_threadpool(idp_store.apply_dashboard_roles, getattr(app.state, "users", None), roles)
        return out

    @app.get("/api/account/identity/group-mappings")
    async def gm_list(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")
        out, _, err = await run_in_threadpool(run, idp_store.list_group_mappings, False)
        return err or {"group_mappings": out[:MAX_ROWS]}

    @app.put("/api/account/identity/group-mappings/{group_id}/{workspace_id}")
    async def gm_put(group_id: str, workspace_id: str, request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")
        body, err = await _json_body(request)
        if err:
            return err
        role = body.get("ws_role")
        if not isinstance(role, str):
            return _bad(400, "ws_role is required")
        who = actor()

        def work(conn):
            idp_store.set_group_mapping(conn, group_id, workspace_id, role, who)
            return recomputed(conn, group_id)

        out, replicas, err = await run_in_threadpool(run, work, True)
        if err is not None:
            return err
        out = await follow_roles(out)
        await record(request, "group_mapping_set", group_id, f"workspace={workspace_id} ws_role={role}", replicas)
        return {**out, "replicas": replicas}

    @app.delete("/api/account/identity/group-mappings/{group_id}/{workspace_id}")
    async def gm_delete(group_id: str, workspace_id: str, request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")

        def work(conn):
            if not idp_store.remove_group_mapping(conn, group_id, workspace_id):
                return None
            return recomputed(conn, group_id)

        out, replicas, err = await run_in_threadpool(run, work, True)
        if err is not None:
            return err
        if out is None:
            return _bad(404, "mapping not found")
        out = await follow_roles(out)
        await record(request, "group_mapping_delete", group_id, f"workspace={workspace_id}", replicas)
        return {**out, "replicas": replicas}

    # -- org-role mappings --

    @app.get("/api/account/identity/role-mappings")
    async def rm_list(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")
        out, _, err = await run_in_threadpool(run, idp_store.list_org_role_mappings, False)
        return err or {"role_mappings": out[:MAX_ROWS]}

    @app.put("/api/account/identity/role-mappings/{group_id}")
    async def rm_put(group_id: str, request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")
        body, err = await _json_body(request)
        if err:
            return err
        role = body.get("role")
        if not isinstance(role, str):
            return _bad(400, "role is required")
        who = actor()

        def work(conn):
            idp_store.set_org_role_mapping(conn, group_id, role, who)
            return recomputed(conn, group_id)

        out, replicas, err = await run_in_threadpool(run, work, True)
        if err is not None:
            return err
        out = await follow_roles(out)
        await record(request, "role_mapping_set", group_id, f"role={role}", replicas)
        return {**out, "replicas": replicas}

    @app.delete("/api/account/identity/role-mappings/{group_id}")
    async def rm_delete(group_id: str, request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")

        def work(conn):
            if not idp_store.remove_org_role_mapping(conn, group_id):
                return None
            return recomputed(conn, group_id)

        out, replicas, err = await run_in_threadpool(run, work, True)
        if err is not None:
            return err
        if out is None:
            return _bad(404, "mapping not found")
        out = await follow_roles(out)
        await record(request, "role_mapping_delete", group_id, "", replicas)
        return {**out, "replicas": replicas}

    # -- SCIM token --

    @app.post("/api/account/identity/scim-token")
    async def scim_token_create(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")
        who = actor()
        out, replicas, err = await run_in_threadpool(run, lambda c: idp_store.create_scim_token(c, who), True)
        if err is not None:
            return err
        await record(request, "scim_token_create", "scim", "", replicas)
        return {"token": out}  # the only time the plaintext exists

    # -- break-glass --

    @app.get("/api/account/identity/break-glass")
    async def bg_list(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")
        out, _, err = await run_in_threadpool(run, idp_store.list_break_glass, False)
        return err or {"break_glass": out[:MAX_ROWS]}

    @app.put("/api/account/identity/break-glass/{username}")
    async def bg_put(username: str, request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")
        if not ID_SEG.match(username):
            return _bad(400, "unknown dashboard user")
        user = await run_in_threadpool(app.state.users.get_user, username)
        if user is None or user.role != "admin" or not user.active:
            return _bad(400, "a break-glass account must be an active dashboard admin")
        who = actor()

        def work(conn):
            if idp_store.sso_principal(conn, username) is not None:  # signs in only through the provider
                raise ws_store.WorkspaceWriteError("an account made by single sign-on cannot be break-glass")
            return {"changed": idp_store.set_break_glass(conn, username, True, who)}

        out, replicas, err = await run_in_threadpool(run, work, True)
        if err is not None:
            return err
        await record(request, "break_glass_set", username, "on", replicas)
        return {"ok": True, **out}

    @app.delete("/api/account/identity/break-glass/{username}")
    async def bg_delete(username: str, request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")
        admins, err = await admins_or_503()
        if err is not None:
            return err
        who = actor()

        def work(conn):
            idp_store.guard_break_glass(conn, username, admins)  # locks settings; 409 when it is the last
            return idp_store.set_break_glass(conn, username, False, who) or None

        out, replicas, err = await run_in_threadpool(run, work, True)
        if err is not None:
            return err
        if out is None:
            return _bad(404, "not a break-glass account")
        await record(request, "break_glass_set", username, "off", replicas)
        return {"ok": True}
