"""Workspace (`/api/w/{workspace_id}/...`) and Account console (`/api/account/...`) routes of C3 R2 slice 1 (spec 7.2).
Registered by dashboard/server.py with one call (register_routes); every route is in ROUTE_PERMISSIONS and
ROUTE_SCOPES (the ScopeGuard has already checked membership, workspace admin or org admin before a handler runs).
Decisions are cc-catalog's (Rust); this module reads and writes rows through workspace_store. Every write writes one
audit row (actor, action, target ids; never a token or secret). A write that withdraws access waits for the proxy
replicas to acknowledge it (identity.wait_for_ack) and answers `{"ok": true, "replicas": {"acked", "pending"}}`.
Errors are fixed messages (no driver text, which can carry the DSN)."""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Awaitable, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import catalog
from context_compiler import catalog_store
from context_compiler import workspace_mode
from context_compiler import workspace_store as ws_store
from context_compiler import ws_roles as wsr
from context_compiler.catalog_api import _bad, _json_body, _principal_dict

logger = logging.getLogger("context_compiler.workspace_api")

MAX_ROWS = 1000
PRINCIPAL = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
GROUP_ID = re.compile(r"^grp_[0-9a-f]{16}$")
TOKEN_ID = re.compile(r"^[0-9a-f]{16}$")
CATALOG_ID = re.compile(r"^cat_[a-z0-9_]{1,44}$")
WS_ID = re.compile(r"^ws_[A-Za-z0-9_]{1,45}$")

_RESPONSES_CHOICES = {k: list(v) for k, v in ws_store.RESPONSES_POLICY_CHOICES.items()}
_BUDGET_LIMITS = {"min": ws_store.CONTEXT_BUDGET_MIN, "max": ws_store.CONTEXT_BUDGET_MAX,
                  "tool_name_max": ws_store.CONTEXT_BUDGET_TOOL_NAME_MAX,
                  "defaults": {"tool": 6000, "code": 4000, "document": 6000, "table": 2000}}

Audit = Callable[[str, str, str, Any, str], Awaitable[None]]  # (actor, action, resource, request, detail)


class _Forbidden(Exception):
    """A write refused with 403 and this fixed message (rolled back)."""


class _Conflict(Exception):
    """A write refused with 409 and this fixed message (rolled back)."""


class _Refusal(Exception):
    """A write refused by a Rust rule: `status` with `{"error": reason, "reason": reason, **extra}` (rolled back)."""

    def __init__(self, status: int, reason: str, **extra: Any) -> None:
        super().__init__(reason)
        self.status, self.reason, self.extra = status, reason, extra

    def response(self):
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=self.status,
                            content={"error": self.reason, "reason": self.reason, **self.extra})


def _cap(rows: list) -> list:
    return rows[:MAX_ROWS]


def _token_row(t: dict) -> dict:
    """Token metadata for the client (never a secret or hash)."""
    return {"token_id": t["token_id"], "name": t["name"], "prefix": t["prefix"], "created_at": t["created_at"],
            "last_used_at": t["last_used_at"], "expires_at": t["expires_at"], "revoked_at": t["revoked_at"],
            "principal_id": t["principal"], "workspace_id": t["workspace"], "status": t["status"],
            "created_by": t["created_by"], "revoked_by": t["revoked_by"]}


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Audit] = None, *,
                    helpers_only: bool = False, strict_audit: Optional[Audit] = None) -> Any:
    """Registers the routes; with `helpers_only` registers nothing and returns the shared helpers (mode, who, read,
    write, do_write, bad_ws, my_workspaces) for the other API modules (project_api). `strict_audit` raises when its row
    cannot be written (the lifecycle routes write their audit row first and change nothing without it)."""
    def mode() -> str:
        return getattr(app.state, "install_mode", "local")

    def features() -> bool:
        """Whether the workspace hierarchy is on (shared always; local unless CC_LOCAL_WORKSPACES=off)."""
        return workspace_mode.workspace_features(app)

    def cache():
        """The snapshot cache workspace decisions are asked of: in a local install with the hierarchy on, the shared
        path's (membership, workspace admin), kept apart from the catalog reads' local-ceiling cache."""
        if mode() == "local" and features():
            c = getattr(app.state, "workspace_cache", None)
            if c is None:
                c = app.state.workspace_cache = catalog_store.SnapshotCache("shared")
            return c
        c = getattr(app.state, "catalog_cache", None)
        if c is None or c.mode != mode():
            c = app.state.catalog_cache = catalog_store.SnapshotCache(mode())
        return c

    def who(conn: Any) -> tuple:
        """(snapshot, principal2) of the signed-in principal."""
        from context_compiler.dashboard import scope
        snap = cache().get(conn)
        return snap, scope.principal_of(conn, _principal_dict())[1]

    def my_workspaces(conn: Any) -> list:
        """`[{"id", "name", "ws_role", "department_id"?, "department_name"?}]`: Rust's answer (shared mode, and a local
        install with the hierarchy on); a local install with it off has only ws_default."""
        if features():
            from context_compiler.dashboard import scope
            snap, who2 = who(conn)
            outside = scope.other_org_workspaces(conn, who2)  # an org admin's workspaces are its own organization's
            mine = [{"id": w.get("id"), "name": w.get("name"), "ws_role": w.get("ws_role")}
                    for w in catalog.workspaces(snap, who2) if isinstance(w, dict) and w.get("id") not in outside]
            # The stored department of each workspace (ownership tree: Organization > Department > Workspace), so the
            # switcher can offer the department step. Absent when the workspace has no stored department.
            ids = [w["id"] for w in mine if w["id"]]
            depts = {r[0]: (r[1], r[2]) for r in conn.execute(
                "SELECT m.workspace_id, m.department_id, d.name FROM cc_workspace_departments m "
                "JOIN cc_departments d ON d.department_id = m.department_id WHERE m.workspace_id = ANY(%s)",
                (ids,)).fetchall()} if ids else {}
            for w in mine:
                if w["id"] in depts:
                    w["department_id"], w["department_name"] = depts[w["id"]]
            return mine
        s = ws_store.workspace_summary(conn, ws_store.WS_DEFAULT)
        role = "admin" if _principal_dict().get("role") == "admin" else "operator"
        return [{"id": ws_store.WS_DEFAULT, "name": s["name"] if s else "Default", "ws_role": role}]

    def read(fn):
        """fn(conn) on a pooled connection, rolled back; (result, None) or (None, error response)."""
        db = get_db()
        if db is None:
            return None, _bad(503, "No database")
        try:
            with db._pool.connection() as conn:
                out = fn(conn)
                conn.rollback()
                return out, None
        except ws_store.WorkspaceWriteError as e:
            return None, _bad(400, str(e))
        except Exception as e:
            logger.warning("workspace read failed: %s", type(e).__name__)
            return None, _bad(503, "workspace read failed")

    def write(fn, ack: bool = False):
        """fn(conn, actor) in one transaction; (result, replicas or None, None) or (None, None, error response).
        A result of None is a missing target (404 by the caller). When the write withdrew access (the auth epoch
        moved) or `ack` is set, wait for the replicas to acknowledge the epoch after commit."""
        from context_compiler import identity
        db = get_db()
        if db is None:
            return None, None, _bad(503, "No database")
        if getattr(db, "read_only", False):
            return None, None, _bad(403, "dashboard is read-only")
        actor = str(_principal_dict().get("sub") or "unknown")
        try:
            with db._pool.connection() as conn:
                before = ws_store.current_epoch(conn)
                out = fn(conn, actor)
                after = ws_store.current_epoch(conn)
                if out is None:
                    conn.rollback()
                    return None, None, None
                conn.commit()
        except catalog_store.ConnectorOwned:  # a runs-read grant on a connector's schema: its grants are the mirror
            return None, None, _bad(409, "connector_owned")
        except (ws_store.WorkspaceWriteError, catalog_store.CatalogWriteError) as e:
            return None, None, _bad(400, str(e))
        except _Forbidden as e:
            return None, None, _bad(403, str(e))
        except _Conflict as e:
            return None, None, _bad(409, str(e))
        except _Refusal as e:
            return None, None, e.response()
        except Exception as e:
            logger.warning("workspace write failed: %s", type(e).__name__)
            return None, None, _bad(503, "workspace write failed")
        replicas = None
        if ack or after != before:
            try:
                replicas = identity.wait_for_ack(db._pool.connection, after)
            except Exception as e:
                logger.warning("replica acknowledgement failed: %s", type(e).__name__)
                replicas = {"acked": 0, "pending": -1}
        return out, replicas, None

    async def record(request: Request, action: str, resource: str, detail: str = "",
                     replicas: Optional[dict] = None) -> None:
        if audit is None:
            return
        if replicas is not None:
            detail = (detail + " " if detail else "") + f"acked={replicas['acked']} pending={replicas['pending']}"
        await audit(str(_principal_dict().get("sub") or "unknown"), action, resource, request, detail[:1000])

    async def do_write(request: Request, fn, action: str, resource: str, detail: str = "", *, ack: bool = False,
                       missing: str = "not found", answer: Optional[Callable[[Any], dict]] = None):
        out, replicas, err = await run_in_threadpool(write, fn, ack)
        if err is not None:
            return err
        if out is None:
            return _bad(404, missing)
        await record(request, action, resource, detail, replicas)
        body = answer(out) if answer else {"ok": True}
        if replicas is not None:
            body["replicas"] = replicas
        return body

    def bad_ws(workspace_id: str):
        return None if WS_ID.match(workspace_id or "") else _bad(404, "workspace_not_found")

    def org_roles_of(conn: Any, rows: list) -> dict:
        """`{principal_id: org role}` of the persons among `rows` (`[(principal_id, kind)]`); a group, service
        principal or agent has none and is absent (Rust reads that as uncapped)."""
        from context_compiler import access_view
        ids = sorted({pid for pid, kind in rows if kind == "user"})
        if not ids:
            return {}
        store = getattr(app.state, "users", None)
        accounts = {i: {"role": str(a.role)} for i in ids if store is not None and (a := store.get_user(i)) is not None}
        got = access_view.org_roles(conn, ids, accounts)
        return {i: str((got.get(i) or {}).get("role") or "") for i in ids}

    def org_role_of(conn: Any, principal_id: str) -> Optional[str]:
        kind = ws_store._kind(conn, principal_id)
        return org_roles_of(conn, [(principal_id, kind)]).get(principal_id)

    def refusal_of(answer: dict, statuses: dict, default: int = 409) -> "_Refusal":
        reason = str(answer.get("reason") or "refused")
        extra = {k: answer[k] for k in ("cap", "capped_to") if answer.get(k) is not None}
        return _Refusal(statuses.get(reason, default), reason, **extra)

    def member_plan(conn: Any, workspace_id: str, principal_id: str, role: Optional[str]) -> Optional["_Refusal"]:
        """Rust's two rules for setting (`role`) or removing (None) a direct member: the role is not above the org
        role's cap (422 `above_org_role`), and the last workspace admin stays (409 `last_workspace_admin`)."""
        if role is not None:
            got = wsr.role_set(org_role_of(conn, principal_id), role)
            if not got["allowed"]:
                return refusal_of(got, {"above_org_role": 422})
        chg = wsr.member_change(ws_store.admin_ids(conn, workspace_id), principal_id, role)
        if not chg["allowed"]:
            return refusal_of(chg, {"last_workspace_admin": 409})
        return None

    async def strict(request: Request, action: str, resource: str, detail: str):
        """The audit row, written first; None when written, else the 503 that stops the change."""
        if strict_audit is None:
            return None
        try:
            await strict_audit(str(_principal_dict().get("sub") or "unknown"), action, resource, request, detail[:1000])
        except Exception:  # noqa: BLE001
            return _bad(503, "audit_unavailable")
        return None

    if helpers_only:
        from types import SimpleNamespace
        return SimpleNamespace(mode=mode, features=features, cache=cache, who=who, my_workspaces=my_workspaces, read=read, write=write,
                               do_write=do_write, bad_ws=bad_ws, record=record)

    # ── My workspaces ──

    @app.get("/api/workspaces")
    def my_workspaces_route():
        out, err = read(my_workspaces)
        return err or {"workspaces": _cap(out)}

    # ── Inside a workspace (ws_member / ws_manage; the guard has checked the path's workspace) ──

    @app.get("/api/w/{workspace_id}/summary")
    def ws_summary(workspace_id: str):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)

        def one(conn):
            s = ws_store.workspace_summary(conn, workspace_id)
            if s is None:
                return None
            role = next((w["ws_role"] for w in my_workspaces(conn) if w["id"] == workspace_id), None)
            settings = ws_store.get_settings(conn)
            return {"id": s["id"], "name": s["name"], "description": s["description"], "my_role": role,
                    "department_id": s.get('department_id'), "department_name": s.get('department_name'),
                    "bindings": s["bindings"], "runs_schema_id": s["runs_schema_id"],
                    "proxy_public_url": s["proxy_public_url"], "status": s["status"],
                    "token_default_days": settings["token_default_days"],
                    "token_max_days": settings["token_max_days"]}

        out, err = read(one)
        return err or (out if out is not None else _bad(404, "workspace_not_found"))

    @app.get("/api/w/{workspace_id}/members")
    def ws_members(workspace_id: str):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)

        def rows(conn):
            out = [{"principal_id": m["principal"], "kind": m["kind"], "display_name": m["name"],
                    "status": m["status"], "ws_role": ws_store.norm_ws_role(m["ws_role"]) or m["ws_role"], "via": None}
                   for m in ws_store.list_members(conn, workspace_id)]
            out += [{"principal_id": pid, "kind": kind, "display_name": name, "status": status,
                     "ws_role": ws_store.norm_ws_role(role) or role, "via": gid}
                    for pid, kind, name, status, gid, role in ws_store.group_members_in(conn, workspace_id)]
            # Rust's view of each row: the cap its org role sets, the dropdown options with their reasons, and the
            # last-admin lock (the UI shows these; it decides nothing)
            roles = org_roles_of(conn, [(m["principal_id"], m["kind"]) for m in out])
            view = wsr.members_view(ws_store.admin_ids(conn, workspace_id), [
                {"principal": m["principal_id"], "org_role": roles.get(m["principal_id"]), "ws_role": m["ws_role"]}
                for m in out])["members"]
            for m, v in zip(out, view):
                m["org_role"] = roles.get(m["principal_id"])
                m.update({k: v[k] for k in ("effective_role", "capped", "cap", "options")})
                m["locked"] = v["locked"] if m["via"] is None else None
            return out

        out, err = read(rows)
        return err or {"members": _cap(out)}

    @app.put("/api/w/{workspace_id}/members/{principal_id}")
    async def ws_set_member(workspace_id: str, principal_id: str, request: Request):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        if not PRINCIPAL.match(principal_id):
            return _bad(400, "invalid principal")
        body, err = await _json_body(request)
        if err:
            return err
        role = ws_store.norm_ws_role(body.get("ws_role", "operator"))  # the legacy `user` is `operator`
        if role is None:
            return _bad(400, "ws_role must be admin, operator or viewer")

        def put(conn, actor):
            refused = member_plan(conn, workspace_id, principal_id, role)
            if refused is not None:
                raise refused
            return ws_store.set_member(conn, workspace_id, principal_id, role, actor) or True
        return await do_write(request, put, "ws_member_set", workspace_id, f"principal={principal_id} ws_role={role}")

    @app.delete("/api/w/{workspace_id}/members/{principal_id}")
    async def ws_remove_member(workspace_id: str, principal_id: str, request: Request):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        if not PRINCIPAL.match(principal_id):
            return _bad(400, "invalid principal")
        def remove(conn, actor):
            refused = member_plan(conn, workspace_id, principal_id, None)
            if refused is not None:
                raise refused
            return ws_store.remove_member(conn, workspace_id, principal_id, actor) or None
        return await do_write(request, remove, "ws_member_remove", workspace_id, f"principal={principal_id}", ack=True,
                              missing="no such member")

    # C3 R3 CT25: the workspace's per-kind context budgets. Shared mode only (the proxy and the embedded bundle read
    # them there). Read by members; changed by the workspace's admins (ws_manage: any other caller gets 403).
    @app.get("/api/w/{workspace_id}/context-budgets")
    def ws_context_budgets(workspace_id: str):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        if mode() != "shared":
            return _bad(404, "context_budgets_shared_only")
        out, err = read(lambda conn: ws_store.get_context_budgets(conn, workspace_id)
                        if ws_store._workspace_exists(conn, workspace_id) else None)
        return err or ({**out, "limits": _BUDGET_LIMITS} if out is not None else _bad(404, "workspace_not_found"))

    @app.put("/api/w/{workspace_id}/context-budgets")
    async def ws_put_context_budgets(workspace_id: str, request: Request):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        if mode() != "shared":
            return _bad(404, "context_budgets_shared_only")
        body, err = await _json_body(request)
        if err:
            return err
        out, replicas, err = await run_in_threadpool(write, lambda c, actor: (
            ws_store.put_context_budgets(c, workspace_id, body, actor), ws_store.get_context_budgets(c, workspace_id)),
            True)
        if err is not None:
            return err
        await record(request, "context_budgets_set", workspace_id, f"changed={out[0]}", replicas)
        return {"ok": True, "changed": out[0], **out[1], "limits": _BUDGET_LIMITS, "replicas": replicas}

    # C3 R4 RA12 / RA15: the workspace's Responses API policy (server-held history, provider-side storage). Shared mode
    # only; read by members, changed by the workspace's admins; a change reaches every replica and embedded host.
    @app.get("/api/w/{workspace_id}/responses-policy")
    def ws_responses_policy(workspace_id: str):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        if mode() != "shared":
            return _bad(404, "responses_policy_shared_only")
        out, err = read(lambda conn: ws_store.get_responses_policy(conn, workspace_id)
                        if ws_store._workspace_exists(conn, workspace_id) else None)
        return err or ({**out, "choices": _RESPONSES_CHOICES} if out is not None else _bad(404, "workspace_not_found"))

    @app.put("/api/w/{workspace_id}/responses-policy")
    async def ws_put_responses_policy(workspace_id: str, request: Request):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        if mode() != "shared":
            return _bad(404, "responses_policy_shared_only")
        body, err = await _json_body(request)
        if err:
            return err
        out, replicas, err = await run_in_threadpool(write, lambda c, actor: (
            ws_store.put_responses_policy(c, workspace_id, body, actor), ws_store.get_responses_policy(c, workspace_id)),
            True)
        if err is not None:
            return err
        await record(request, "responses_policy_set", workspace_id, f"changed={out[0]}", replicas)
        return {"ok": True, "changed": out[0], **out[1], "choices": _RESPONSES_CHOICES, "replicas": replicas}

    @app.get("/api/w/{workspace_id}/tokens")
    def ws_my_tokens(workspace_id: str):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        me = str(_principal_dict().get("sub") or "")
        out, err = read(lambda conn: ws_store.list_tokens(conn, workspace_id, me))
        return err or {"tokens": _cap([_token_row(t) for t in out])}

    @app.get("/api/w/{workspace_id}/tokens/all")
    def ws_all_tokens(workspace_id: str):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        out, err = read(lambda conn: ws_store.list_tokens(conn, workspace_id))
        return err or {"tokens": _cap([_token_row(t) for t in out])}

    @app.post("/api/w/{workspace_id}/tokens")
    async def ws_create_token(workspace_id: str, request: Request):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        body, err = await _json_body(request)
        if err:
            return err
        days = body.get("expires_days")
        if days is not None and (isinstance(days, bool) or not isinstance(days, int)):
            return _bad(400, "expires_days must be between 1 and the organization's maximum")
        me = str(_principal_dict().get("sub") or "")

        def create(conn, actor):
            settings = ws_store.get_settings(conn)
            minted = ws_store.create_token(conn, workspace_id, me, body.get("name"), days, settings, actor=actor)
            # Only a token that would pass at use is created: Rust's token_check on the facts the proxy would read
            # (an org admin who is not a member would hold a token refused as not_member). Rolled back otherwise.
            facts = ws_store.token_facts(conn, minted["token_id"])
            check = catalog.token_check(minted["token"], facts and facts["facts"], int(time.time()))
            if not check.get("allowed"):
                raise _Forbidden("not_a_member" if check.get("reason") == "not_member"
                                 else "a token cannot be created here: " + str(check.get("reason")))
            return {**minted, "snippets_base_url": settings["proxy_public_url"]}

        out, _replicas, err = await run_in_threadpool(write, create)
        if err is not None:
            return err
        # the audit row names the token id and prefix only, never the token
        await record(request, "ws_token_create", out["token_id"], f"workspace={workspace_id} prefix={out['prefix']}")
        return {"token": out["token"], "token_id": out["token_id"], "prefix": out["prefix"],
                "expires_at": out["expires_at"], "snippets_base_url": out["snippets_base_url"]}

    @app.delete("/api/w/{workspace_id}/tokens/{token_id}")
    async def ws_revoke_token(workspace_id: str, token_id: str, request: Request):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        if not TOKEN_ID.match(token_id):
            return _bad(404, "token not found")
        me = str(_principal_dict().get("sub") or "")

        def revoke(conn, actor):
            row = conn.execute("SELECT principal_id FROM cc_workspace_tokens WHERE token_id = %s AND workspace_id = %s",
                               (token_id, workspace_id)).fetchone()
            if row is None:
                return None
            if row[0] != me:  # another member's token: only a workspace admin (Rust), else it reads as missing
                if features():
                    snap, who2 = who(conn)
                    allowed = catalog.ws_admin(snap, who2, workspace_id)
                else:
                    allowed = _principal_dict().get("role") == "admin"
                if not allowed:
                    return None
            return ws_store.revoke_token(conn, token_id, actor, "revoked") or None

        return await do_write(request, revoke, "ws_token_revoke", token_id, f"workspace={workspace_id}", ack=True,
                              missing="token not found")

    # ── Account console (org admins; class account) ──

    @app.get("/api/account/workspaces")
    def account_workspaces():
        out, err = read(ws_store.account_workspaces)
        return err or {"workspaces": _cap(out)}

    @app.post("/api/account/workspaces")
    async def account_create_workspace(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        lists = [body.get(k) or [] for k in ("bindings", "members", "admins")]
        if not all(isinstance(x, list) and len(x) <= MAX_ROWS for x in lists):
            return _bad(400, "bindings, members and admins must be lists")
        if not all(isinstance(p, str) and PRINCIPAL.match(p) for p in lists[1] + lists[2]):
            return _bad(400, "invalid principal")
        rs = body.get("runs_schema_id")
        if rs is not None and not isinstance(rs, str):
            return _bad(400, "invalid runs_schema_id")
        department = body.get("department_id")
        if department is not None and not (isinstance(department, str) and department):
            return _bad(400, "invalid department_id")
        out, replicas, err = await run_in_threadpool(write, lambda c, actor: ws_store.create_workspace(
            c, body.get("name"), body.get("description"), lists[0], rs, lists[1], lists[2],
            body.get("grant_runs_read") is True, actor, department))
        if err is not None:
            return err
        await record(request, "workspace_create", out,
                     f"bindings={','.join(str(b.get('catalog')) for b in lists[0] if isinstance(b, dict))} "
                     f"runs_schema={rs} members={','.join(lists[1])} admins={','.join(lists[2])}")
        return {"ok": True, "id": out}

    @app.get("/api/account/workspaces/{workspace_id}")
    def account_workspace(workspace_id: str):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)

        def one(conn):
            s = ws_store.workspace_summary(conn, workspace_id)
            if s is None:
                return None
            stats = next((w for w in ws_store.account_workspaces(conn) if w["id"] == workspace_id), {})
            return {**s, "members": stats.get("members", 0), "tokens": stats.get("tokens", 0),
                    "runs_30d": stats.get("runs_30d", 0)}

        out, err = read(one)
        return err or (out if out is not None else _bad(404, "workspace_not_found"))

    @app.patch("/api/account/workspaces/{workspace_id}")
    async def account_update_workspace(workspace_id: str, request: Request):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        body, err = await _json_body(request)
        if err:
            return err
        allowed = {"name", "description", "runs_schema_id", "status"}
        if not body or set(body) - allowed:
            return _bad(400, "a workspace may change only: " + ", ".join(sorted(allowed)))
        kw = {k: body[k] for k in ("name", "description", "status") if k in body}
        if "runs_schema_id" in body:
            kw["runs_schema_id"] = body["runs_schema_id"]
        return await do_write(request, lambda c, actor: ws_store.update_workspace(c, workspace_id, actor, **kw) or None,
                              "workspace_update", workspace_id, "fields=" + ",".join(sorted(body)),
                              missing="workspace_not_found")

    @app.post("/api/account/workspaces/{workspace_id}/transfer-ownership")
    async def account_transfer_ownership(workspace_id: str, request: Request):
        """Make `to_principal` the workspace admin; the caller, when an admin of it, becomes operator (or less when
        its org role caps it). Workspace admin or org admin. The audit row is written first (strict)."""
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        body, err = await _json_body(request)
        if err:
            return err
        target = body.get("to_principal")
        if not isinstance(target, str) or not PRINCIPAL.match(target):
            return _bad(400, "to_principal is required")
        me = str(_principal_dict().get("sub") or "")

        def plan(conn):
            if not ws_store._workspace_exists(conn, workspace_id):
                return None, _Refusal(404, "workspace_not_found")
            kind = ws_store._kind(conn, target)
            if kind is None:
                return None, _Refusal(400, "unknown principal")
            if kind == "agent":
                return None, _Refusal(400, "an agent cannot be a workspace member")
            roles = org_roles_of(conn, [(me, ws_store._kind(conn, me)), (target, kind)])
            got = wsr.transfer(ws_store.admin_ids(conn, workspace_id), me, roles.get(me), target, roles.get(target))
            if not got["allowed"]:
                return None, refusal_of(got, {"above_org_role": 422, "same_principal": 422})
            return got, None

        got, err = read(plan)
        if err is not None:
            return err
        decision, refused = got
        if refused is not None:
            return refused.response()
        failed = await strict(request, "ws_ownership_transfer", workspace_id,
                              f"to={target} demote={(decision['demote'] or {}).get('principal')}")
        if failed is not None:
            return failed

        def apply(conn, actor):
            decision2, refused2 = plan(conn)  # decided again inside the transaction
            if refused2 is not None:
                raise refused2
            ws_store.set_member(conn, workspace_id, decision2["promote"]["principal"],
                                decision2["promote"]["ws_role"], actor)
            if decision2["demote"]:
                ws_store.set_member(conn, workspace_id, decision2["demote"]["principal"],
                                    decision2["demote"]["ws_role"], actor)
            return decision2
        out, replicas, err = await run_in_threadpool(write, apply, True)
        if err is not None:
            return err
        await record(request, "ws_ownership_transferred", workspace_id, f"to={target}", replicas)
        return {"ok": True, "workspace_id": workspace_id, "owner": out["promote"], "demoted": out["demote"],
                "replicas": replicas}

    @app.delete("/api/account/workspaces/{workspace_id}")
    async def account_delete_workspace(workspace_id: str, request: Request):
        """Delete an archived workspace for good: body `{confirm: <the workspace's name>}`. Org admins only (the scope
        class `account`). Erases its recorded activity, removes memberships, bindings, tokens, budgets and every other
        row that references it, then the workspace row. Audit row first (strict)."""
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        body, err = await _json_body(request)
        if err:
            return err
        confirm = body.get("confirm")

        def plan(conn):
            s = ws_store.workspace_summary(conn, workspace_id)
            if s is None:
                return None, _Refusal(404, "workspace_not_found")
            got = wsr.delete_check(workspace_id, s["name"], s["status"], confirm,
                                   ws_store.delete_blockers(conn, workspace_id))
            if not got["allowed"]:
                return None, refusal_of(got, {"default_workspace": 403, "confirm_mismatch": 422})
            return s, None

        got, err = read(plan)
        if err is not None:
            return err
        summary, refused = got
        if refused is not None:
            return refused.response()
        failed = await strict(request, "workspace_delete", workspace_id, f"name={summary['name']}")
        if failed is not None:
            return failed

        def apply(conn, actor):
            _s, refused2 = plan(conn)
            if refused2 is not None:
                raise refused2
            return ws_store.delete_workspace(conn, workspace_id, actor)
        out, replicas, err = await run_in_threadpool(write, apply, True)
        if err is not None:
            return err
        await record(request, "workspace_deleted", workspace_id,
                     f"erased_rows={out['erased']} removed_tables={len(out['removed'])}", replicas)
        return {"ok": True, "workspace_id": workspace_id, "erased_rows": out["erased"], "removed": out["removed"],
                "replicas": replicas}

    @app.put("/api/account/workspaces/{workspace_id}/bindings/{catalog_id}")
    async def account_bind(workspace_id: str, catalog_id: str, request: Request):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        if not CATALOG_ID.match(catalog_id):
            return _bad(400, "invalid catalog id")
        body, err = await _json_body(request)
        if err:
            return err
        access = body.get("access", "read_write")
        return await do_write(request, lambda c, actor: ws_store.set_binding(c, workspace_id, catalog_id, access, actor)
                              or True, "workspace_bind", workspace_id,
                              f"catalog={catalog_id} access={access if access in ws_store.ACCESS else '?'}")

    @app.delete("/api/account/workspaces/{workspace_id}/bindings/{catalog_id}")
    async def account_unbind(workspace_id: str, catalog_id: str, request: Request):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        if not CATALOG_ID.match(catalog_id):
            return _bad(400, "invalid catalog id")
        return await do_write(request, lambda c, actor: ws_store.remove_binding(c, workspace_id, catalog_id, actor)
                              or None, "workspace_unbind", workspace_id, f"catalog={catalog_id}", ack=True,
                              missing="no such binding")

    # C3 R3 SO9: per-workspace quotas (requests per minute, concurrent streams; null = none). Shared mode only: the
    # proxy reads them only there (local mode has no quotas, no page and no route).
    @app.get("/api/account/workspaces/{workspace_id}/quotas")
    def account_quotas(workspace_id: str):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        if mode() != "shared":
            return _bad(404, "quotas_shared_only")

        def one(conn):
            return ws_store.get_quota(conn, workspace_id) if ws_store._workspace_exists(conn, workspace_id) else None

        out, err = read(one)
        return err or (out if out is not None else _bad(404, "workspace_not_found"))

    @app.put("/api/account/workspaces/{workspace_id}/quotas")
    async def account_put_quotas(workspace_id: str, request: Request):
        if bad_ws(workspace_id):
            return bad_ws(workspace_id)
        if mode() != "shared":
            return _bad(404, "quotas_shared_only")
        body, err = await _json_body(request)
        if err:
            return err
        out, _, err = await run_in_threadpool(write, lambda c, actor: (
            ws_store.put_quota(c, workspace_id, body, actor), ws_store.get_quota(c, workspace_id)))
        if err is not None:
            return err
        return {"ok": True, "changed": out[0], **out[1]}

    @app.get("/api/account/principals")
    def account_principals(kind: str = "", q: str = ""):
        def rows(conn):
            out = ws_store.list_principals(conn, kind or None, q or None)
            ids = [p["id"] for p in out if p["kind"] == "user"][:MAX_ROWS]
            if ids:
                from context_compiler import access_view
                store = getattr(app.state, "users", None)
                accounts = {i: {"role": str(a.role)} for i in ids
                            if store is not None and (a := store.get_user(i)) is not None}
                roles = access_view.org_roles(conn, ids, accounts)
                for p in out:
                    if p["id"] in roles:
                        p["org_role"] = roles[p["id"]]
            return out
        out, err = read(rows)
        return err or {"principals": _cap(out)}

    @app.get("/api/account/groups")
    def account_groups(q: str = ""):
        out, err = read(lambda conn: ws_store.list_principals(conn, "group", q or None))
        return err or {"groups": _cap(out)}

    @app.get("/api/account/groups/{group_id}")
    def account_group(group_id: str):
        if not GROUP_ID.match(group_id):
            return _bad(404, "no such group")
        out, err = read(lambda conn: ws_store.group_detail(conn, group_id))
        if err:
            return err
        if out is None:
            return _bad(404, "no such group")
        return {**out, "members": _cap(out["members"])}

    @app.post("/api/account/groups")
    async def account_create_group(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        out, _r, err = await run_in_threadpool(write, lambda c, actor: ws_store.create_group(c, body.get("name"), actor))
        if err is not None:
            return err
        await record(request, "group_create", out)
        return {"ok": True, "id": out}

    @app.patch("/api/account/groups/{group_id}")
    async def account_rename_group(group_id: str, request: Request):
        if not GROUP_ID.match(group_id):
            return _bad(404, "no such group")
        body, err = await _json_body(request)
        if err:
            return err
        return await do_write(request, lambda c, actor: ws_store.rename_group(c, group_id, body.get("name"), actor)
                              or None, "group_rename", group_id, missing="no such group")

    async def group_write(request: Request, fn, action: str, resource: str, detail: str = "", *, ack: bool = False,
                          missing: str = "not found"):
        """A group change: `fn(conn, actor)` returns `{principal_id: role}` of the recomputed principals (None: a
        missing target). The dashboard accounts SSO made for them take their computed role after commit."""
        from context_compiler import idp_store

        def work(conn, actor):
            roles = fn(conn, actor)
            return None if roles is None else idp_store.sso_roles(conn, roles)
        out, replicas, err = await run_in_threadpool(write, work, ack)
        if err is not None:
            return err
        if out is None:
            return _bad(404, missing)
        if out:
            await run_in_threadpool(idp_store.apply_dashboard_roles, getattr(app.state, "users", None), out)
        await record(request, action, resource, detail, replicas)
        return {"ok": True, **({"replicas": replicas} if replicas is not None else {})}

    def _member_edit(group_id: str, principal_id: str, add: bool):
        from context_compiler import idp_store

        def fn(conn, actor):
            try:  # a hand-made group: the member's mapped access and org role are recomputed in this transaction
                return idp_store.edit_group_member(conn, group_id, principal_id, actor, add=add)
            except idp_store.IdpOwnedGroup:
                raise _Conflict("idp_owned_group") from None  # the provider owns its groups' members
        return fn

    @app.delete("/api/account/groups/{group_id}")
    async def account_delete_group(group_id: str, request: Request):
        if not GROUP_ID.match(group_id):
            return _bad(404, "no such group")
        from context_compiler import idp_store

        def delete(conn, actor):  # with its mappings; the former members are recomputed
            if conn.execute("SELECT 1 FROM cc_principals WHERE principal_id = %s AND kind = 'group'",
                            (group_id,)).fetchone() is None:
                return None
            return idp_store.delete_idp_group(conn, group_id, actor)
        return await group_write(request, delete, "group_delete", group_id, ack=True, missing="no such group")

    @app.put("/api/account/groups/{group_id}/members/{principal_id}")
    async def account_add_group_member(group_id: str, principal_id: str, request: Request):
        if not GROUP_ID.match(group_id):
            return _bad(404, "no such group")
        if not PRINCIPAL.match(principal_id):
            return _bad(400, "invalid principal")
        return await group_write(request, _member_edit(group_id, principal_id, True), "group_member_add", group_id,
                                 f"principal={principal_id}")

    @app.delete("/api/account/groups/{group_id}/members/{principal_id}")
    async def account_remove_group_member(group_id: str, principal_id: str, request: Request):
        if not GROUP_ID.match(group_id):
            return _bad(404, "no such group")
        if not PRINCIPAL.match(principal_id):
            return _bad(400, "invalid principal")
        return await group_write(request, _member_edit(group_id, principal_id, False), "group_member_remove",
                                 group_id, f"principal={principal_id}", ack=True, missing="no such member")

    @app.get("/api/account/tokens")
    def account_tokens():
        """Every workspace token, each with its holder's kind and the "Role / owner" chip (Rust's wording): a service
        account or agent names its accountable user or says Unowned; a person's token says User."""
        from context_compiler import owners

        def listing(conn):
            toks = ws_store.list_tokens(conn, None)
            ids = sorted({t["principal"] for t in toks})
            info = {pid: (kind, oid) for pid, kind, oid in conn.execute(
                "SELECT principal_id, kind, owner_principal_id FROM cc_principals WHERE principal_id = ANY(%s)", (ids,)).fetchall()} if ids else {}
            named = owners.names(conn, [v[1] for v in info.values()])
            rows = []
            for t in toks:
                kind, oid = info.get(t["principal"], ("user", None))
                rows.append({**_token_row(t), "principal_kind": kind, "owner_principal_id": oid,
                             "owner_chip": owners.chip(kind, oid, named.get(oid, ""))})
            return rows
        out, err = read(listing)
        return err or {"tokens": _cap(out)}

    @app.delete("/api/account/tokens/{token_id}")
    async def account_revoke_token(token_id: str, request: Request):
        if not TOKEN_ID.match(token_id):
            return _bad(404, "token not found")
        return await do_write(request, lambda c, actor: ws_store.revoke_token(c, token_id, actor, "revoked by admin")
                              or None, "token_revoke", token_id, ack=True, missing="token not found")

    @app.get("/api/account/settings")
    def account_settings():
        out, err = read(ws_store.get_settings)
        warning = (getattr(app.state, "rls_status", None) or {}).get("warning")
        return err or ({**out, "rls_warning": warning} if warning else out)  # SO23: CC_RLS_REQUIRED=0

    @app.put("/api/account/settings")
    async def account_put_settings(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        out, replicas, err = await run_in_threadpool(
            write, lambda c, actor: (ws_store.put_settings(c, body, actor), ws_store.get_settings(c))[1])
        if err is not None:
            return err
        await record(request, "org_settings_update", catalog.ORG_DEFAULT, "fields=" + ",".join(sorted(body)),
                     replicas)
        return {**out, **({"replicas": replicas} if replicas is not None else {})}

    @app.get("/api/account/dataplane")
    def account_dataplane():
        """Account › Data plane (C3 R3 SO14, SO27): the proxy replicas that heartbeat in the last day, each with its
        liveness, readiness, snapshot versions, sync numbers and key fingerprints (8 hex, never a key). Org admins
        only (the scope class `account` answers 403 to anyone else). Ids, versions, fingerprints and numbers only.
        The tables are platform tables, read through the dashboard's system connection (rls.BYPASS_SITES)."""
        db = get_db()
        if db is None or not hasattr(db, "query_dataplane"):
            return _bad(503, "No database")
        try:
            return db.query_dataplane()
        except Exception as e:
            logger.warning("data plane read failed: %s", type(e).__name__)
            return _bad(503, "data plane read failed")

    @app.get("/api/account/attribution")
    def account_attribution(days: int = 7):
        out, err = read(lambda conn: ws_store.auth_event_totals(conn, days))
        return err or {"totals": _cap(out)}
