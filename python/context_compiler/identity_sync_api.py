"""Automatic identity routes (`/api/account/identity/auto/*`), shared mode only (404 outside it, like the other identity
administration). Org admins configure, test, preview, apply and read history; the mapping routes are also open to a
department admin, who may only map into their own department and its workspaces (decided here from their delegated
scopes; the mapping rows carry the rest). Every change writes an audit row (never a secret; the secret is only a
reference). The decisions (the plan, the cap, who may be granted what) are Rust's; see identity_sync.py."""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import catalog, delegation_store
from context_compiler import identity_sync as sync
from context_compiler import identity_sync_store as st
from context_compiler import workspace_store as ws_store
from context_compiler.catalog_api import _bad, _json_body, _principal_dict

logger = logging.getLogger("context_compiler.identity_sync_api")

ORG = catalog.ORG_DEFAULT
LIST_CAP = 500
ERRORS = {
    "not_configured": "Fill in the tenant, application and secret reference first.",
    "secret_unavailable": "The secret reference does not resolve to a secret on this server.",
    "auth_failed": "Microsoft rejected the application credentials.",
    "insufficient_permissions": "The application lacks directory read permission (admin consent for User.Read.All, Group.Read.All and GroupMember.Read.All).",
    "throttled": "Microsoft is throttling requests; try again later.",
    "timeout": "Microsoft did not answer in time.",
    "network": "Could not reach Microsoft.",
    "host_not_allowed": "A request would leave the provider's own hosts and was refused.",
    "too_large": "The directory is larger than one sync may read.",
    "cap_exceeded": "This plan removes more people than the safety limit allows; confirm to apply it.",
    "empty_directory": "The directory returned no people; nothing is applied.",
    "busy": "Another sync is running.",
}


def schema() -> dict:
    return {
        "providers": [{"id": "entra", "label": "Microsoft Entra ID", "available": True},
                      {"id": "okta", "label": "Okta", "available": False},
                      {"id": "google", "label": "Google Workspace", "available": False}],
        "scopes": [{"id": "mapped", "label": "Members of mapped groups only"}, {"id": "all", "label": "Everyone in the directory"}],
        "ceilings": [{"id": "viewer", "label": "Viewer"}, {"id": "operator", "label": "Operator"}, {"id": "admin", "label": "Admin"}],
        "levels": [{"id": "org", "label": "Organization", "roles": ["viewer", "operator", "admin"]},
                   {"id": "department", "label": "Department", "roles": ["viewer", "admin"]},
                   {"id": "workspace", "label": "Workspace", "roles": ["viewer", "operator", "admin"]}],
        "role_labels": {"org": {"viewer": "Viewer", "operator": "Operator", "admin": "Admin (needs the setting below)"},
                        "department": {"viewer": "Auditor", "admin": "Department admin"},
                        "workspace": {"viewer": "Viewer", "operator": "Operator", "admin": "Admin"}},
    }


def trim(plan: dict) -> dict:
    """The plan for the wire: lists cut at LIST_CAP with the true counts in `summary` and `truncated` saying which."""
    cut: dict = {}

    def lst(path: str, v: Any) -> Any:
        if isinstance(v, list) and len(v) > LIST_CAP:
            cut[path] = len(v)
            return v[:LIST_CAP]
        return v

    out = dict(plan)
    for sect in ("identities", "groups", "grants"):
        out[sect] = {k: lst(f"{sect}.{k}", v) for k, v in plan[sect].items()}
    out["skipped"] = lst("skipped", plan["skipped"])
    out["notes"] = lst("notes", plan["notes"])
    out["truncated"] = cut
    return out


def message(code: Optional[str]) -> str:
    return ERRORS.get(code or "", "The sync failed." if code else "")


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Callable] = None) -> None:
    base = "/api/account/identity/auto"

    def shared() -> bool:
        return getattr(app.state, "install_mode", "local") == "shared"

    def actor() -> str:
        return str(_principal_dict().get("sub") or "unknown")

    def is_org_admin() -> bool:
        from context_compiler.dashboard import permissions
        return bool(permissions.org_admin(_principal_dict().get("role")))

    def not_shared():
        from context_compiler import workspace_mode
        return workspace_mode.shared_only("needs_identity_provider", "not found")

    def gate():
        """None when allowed; the response otherwise. Org admins only."""
        if not shared():
            return not_shared()
        if not is_org_admin():
            return _bad(403, "org admin only")
        return None

    def db_run(fn: Callable, write: bool):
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
            logger.warning("identity sync request failed: %s", type(e).__name__)
            return None, _bad(503, "identity sync request failed")

    async def record(request: Request, action: str, resource: str, detail: str = "") -> None:
        if audit is None:
            return
        try:
            await audit(actor(), action, resource, request, detail[:1000])
        except Exception:  # noqa: BLE001 - auditing never breaks a request
            pass

    def public_config(cfg: dict) -> dict:
        out = dict(cfg)
        out["secret_resolves"] = bool(cfg["client_secret_ref"]) and sync.resolve_secret(cfg["client_secret_ref"]) is not None
        out["configured"] = st.configured(cfg)
        return out

    @app.get(base + "/config")
    async def get_config():
        blocked = gate()
        if blocked is not None:
            return blocked
        out, err = await run_in_threadpool(db_run, lambda c: {
            "config": public_config(st.get_config(c, ORG)), "state": st.get_state(c, ORG),
            "mappings": len(st.list_mappings(c, ORG))}, False)
        if err is not None:
            return err
        import os
        out["schedule"] = {"env": os.environ.get("CC_IDENTITY_SYNC", "off").strip().lower() or "off"}
        out["schema"] = schema()
        out["secret_hint"] = f"env:{st.SECRET_ENV_PREFIX}NAME or file:PATH inside {st.SECRETS_DIR_ENV}"
        return out

    @app.put(base + "/config")
    async def put_config(request: Request):
        blocked = gate()
        if blocked is not None:
            return blocked
        body, error = await _json_body(request)
        if error:
            return error
        who = actor()
        out, err = await run_in_threadpool(db_run, lambda c: public_config(st.put_config(c, body, who, ORG)), True)
        if err is not None:
            return err
        await record(request, "identity_sync_config", ORG, "changed=" + ",".join(sorted(body)))
        return {"config": out}

    @app.post(base + "/test")
    async def test(request: Request):
        blocked = gate()
        if blocked is not None:
            return blocked
        cfg, err = await run_in_threadpool(db_run, lambda c: st.get_config(c, ORG), False)
        if err is not None:
            return err
        out = await run_in_threadpool(sync.test_connection, cfg)
        for s in out["steps"]:
            if s.get("error"):
                s["message"] = message(s["error"])
        await record(request, "identity_sync_test", ORG, "ok" if out["ok"] else "failed")
        return out

    @app.get(base + "/groups")
    async def groups(q: str = ""):
        blocked = gate()
        if blocked is not None:
            return blocked
        cfg, err = await run_in_threadpool(db_run, lambda c: st.get_config(c, ORG), False)
        if err is not None:
            return err

        def read():
            try:
                return {"groups": sync.list_groups(sync.client_for(cfg), q[:100])}
            except sync.SyncFailure as f:
                return {"error": f.code, "message": message(f.code), "groups": []}
        return await run_in_threadpool(read)

    async def run_sync(request: Request, apply: bool, confirm: bool):
        blocked = gate()
        if blocked is not None:
            return blocked
        db = get_db()
        if db is None:
            return _bad(503, "No database")
        if apply and getattr(db, "read_only", False):
            return _bad(403, "dashboard is read-only")
        who = actor()
        users = getattr(app.state, "users", None)
        out = await run_in_threadpool(lambda: sync.run(db, apply=apply, confirm=confirm, trigger="manual", actor=who,
                                                       users=users))
        if "plan" in out:
            out["plan"] = trim(out["plan"])
        if out.get("error"):
            out["message"] = message(out["error"])
        return out

    @app.post(base + "/preview")
    async def preview(request: Request):
        return await run_sync(request, False, False)

    @app.post(base + "/apply")
    async def apply(request: Request):
        body, error = await _json_body(request)
        if error:
            return error
        if set(body) - {"confirm"} or not isinstance(body.get("confirm", False), bool):
            return _bad(400, "body is {confirm: true|false}")
        return await run_sync(request, True, bool(body.get("confirm", False)))

    @app.get(base + "/runs")
    async def runs(limit: int = 30):
        blocked = gate()
        if blocked is not None:
            return blocked
        out, err = await run_in_threadpool(db_run, lambda c: {"runs": st.list_runs(c, ORG, limit),
                                                              "state": st.get_state(c, ORG)}, False)
        if err is not None:
            return err
        for r in out["runs"]:
            r["message"] = message(r["error_code"])
        return out

    # -- mappings: org admins everywhere, department admins inside their own department --

    def department_scope(conn: Any) -> Optional[set]:
        """None for an org admin (everywhere); else the departments the caller administers."""
        if is_org_admin():
            return None
        return set(delegation_store.scopes_of(conn, actor())["department_admin"])

    def allowed(conn: Any, level: str, target: str) -> bool:
        mine = department_scope(conn)
        if mine is None:
            return True
        if level == "org":
            return False
        dep = st.target_department(conn, level, target, ORG)
        return bool(dep) and dep in mine

    @app.get(base + "/mappings")
    async def list_mappings():
        if not shared():
            return not_shared()

        def fn(c):
            rows = st.list_mappings(c, ORG)
            mine = department_scope(c)
            if mine is not None:
                rows = [m for m in rows if m["level"] != "org" and (st.target_department(c, m["level"], m["target_id"], ORG) in mine)]
            return {"mappings": rows}
        out, err = await run_in_threadpool(db_run, fn, False)
        return err or out

    @app.post(base + "/mappings")
    async def put_mapping(request: Request):
        if not shared():
            return not_shared()
        body, error = await _json_body(request)
        if error:
            return error
        who = actor()

        def fn(c):
            m = st.check_mapping(body)
            if not allowed(c, m["level"], m["target_id"]):
                return {"forbidden": True}
            return {"mapping": st.put_mapping(c, body, who, ORG)}
        out, err = await run_in_threadpool(db_run, fn, True)
        if err is not None:
            return err
        if out.get("forbidden"):
            return _bad(403, "you may only map into your own department")
        mp = out["mapping"]
        await record(request, "identity_sync_mapping", mp["mapping_id"],
                     f"set group={mp['group_id']} level={mp['level']} target={mp['target_id']} role={mp['role']}")
        return out

    @app.delete(base + "/mappings/{mapping_id}")
    async def delete_mapping(mapping_id: str, request: Request):
        if not shared():
            return not_shared()

        def fn(c):
            m = st.get_mapping(c, mapping_id, ORG)
            if m is None:
                return {"missing": True}
            if not allowed(c, m["level"], m["target_id"]):
                return {"forbidden": True}
            st.delete_mapping(c, mapping_id, ORG)
            return {"deleted": m}
        out, err = await run_in_threadpool(db_run, fn, True)
        if err is not None:
            return err
        if out.get("missing"):
            return _bad(404, "not found")
        if out.get("forbidden"):
            return _bad(403, "you may only map into your own department")
        m = out["deleted"]
        await record(request, "identity_sync_mapping", mapping_id,
                     f"delete group={m['group_id']} level={m['level']} target={m['target_id']}")
        return {"deleted": True}
