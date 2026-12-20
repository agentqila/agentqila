"""Custom roles and their assignments (access plan, phase C). Account console routes, org admins only (permission
`users`, scope class `account`), 404 outside shared mode:

- `GET /api/account/custom-roles`: `{roles, builtin, actions, levels}`: the organization's custom roles (with their
  assignment counts), the built-in roles (the namespace-admin template is the only assignable one) and every registry
  action with the level it works at and whether a custom role may hold it (`eligible`, else `reason`).
- `POST /api/account/custom-roles` `{name, description, level, actions}` -> 201 `{role}`.
- `PUT /api/account/custom-roles/{role_id}` the same body -> `{role}`; `DELETE` -> 409 `role_in_use` while assigned.
- `GET /api/account/role-assignments[?role_id=&principal_id=]` -> `{assignments}`;
  `POST` `{role_id, principal_id, node_kind, node_id}` -> 201 `{assignment}`;
  `DELETE /api/account/role-assignments/{assignment_id}`.

Role-based views (additive; a body without `capabilities` behaves exactly as before):
- `GET /api/account/role-schema`: the capability catalogue, presets, levels, groups and profile options (static, from Rust).
- `POST` / `PUT` with `capabilities` (ids from the schema) instead of `actions`, plus optional `owner` `{kind, id}`,
  `profile`, `expected_version` (a stale one answers 409 `version_conflict` with the current role) and `note`: Rust
  derives the actions, checks needs, conflicts, level, profile and no-escalation, and answers `{role, diff, impact}`.
  Every save appends a `cc_role_versions` row in the same transaction as the role row.
- `GET .../custom-roles/{role_id}/history`, `POST .../revert {version}` (a revert is a new version),
  `POST .../impact` (the save body, nothing written: `{diff, impact}`: the Roles page's effects before Save),
  `POST .../archive` and `POST .../restore` (an archived role keeps its holders but cannot be newly assigned; deleting a
  role in use answers 409 `role_in_use` with the archive route).
Audit rows (strict, before the write): `role_create`, `role_update`, `role_archive`, `role_restore`, `role_revert`,
`role_assign`, `role_unassign` (the assignment ones beside the older `role_assignment_change`); refusals are audited as
`role_denied` with the refusal code.

Every rule is Rust's (`custom_role_store`: validation, level, content exclusion, deletion); this module carries rows to
it and applies its answer. Every write writes its strict audit row first (`custom_role_change`,
`role_assignment_change`) and changes nothing when that row cannot be written. Errors are fixed messages."""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Awaitable, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import catalog, custom_role_access, custom_role_store as store
from context_compiler.catalog_api import _bad, _json_body, _principal_dict

logger = logging.getLogger("context_compiler.custom_roles_api")

ROLE_ID = re.compile(r"^crole_[0-9a-f]{16}$")
ASSIGNMENT_ID = re.compile(r"^asg_[0-9a-f]{24}$")
PRINCIPAL = re.compile(r"^[A-Za-z0-9_.@-]{1,255}$")
NODE_ID = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
ROLE_BODY = {"name", "description", "level", "actions"}
V2_BODY = {"name", "description", "level", "capabilities", "owner", "profile", "expected_version", "note"}
ASSIGN_BODY = {"role_id", "principal_id", "node_kind", "node_id"}
#: Rust's refusals and the status each answers with (a refusal not listed is 422).
STATUS = {"builtin_immutable": 403, "builtin_not_assignable": 422, "role_in_use": 409, "name_taken": 409,
          "version_conflict": 409, "last_org_admin": 409, "last_workspace_admin": 409, "role_archived": 409,
          "org_roles_admin_only": 403, "roles_manage_required": 403, "legacy_actions_org_admin_only": 403,
          "not_held_by_assigner": 403, "self_escalation": 403, "outside_owner_scope": 403}
#: Fields of a Rust refusal that are passed on (ids only, never data).
REFUSAL_EXTRAS = ("action", "capability", "needs", "with", "workspace")

Audit = Callable[[str, str, str, Any, str], Awaitable[None]]

ROUTES = (("GET", "/api/account/custom-roles"), ("POST", "/api/account/custom-roles"),
          ("PUT", "/api/account/custom-roles/{role_id}"), ("DELETE", "/api/account/custom-roles/{role_id}"),
          ("GET", "/api/account/role-assignments"), ("POST", "/api/account/role-assignments"),
          ("DELETE", "/api/account/role-assignments/{assignment_id}"),
          ("GET", "/api/account/role-schema"), ("GET", "/api/account/custom-roles/{role_id}/history"),
          ("POST", "/api/account/custom-roles/{role_id}/revert"), ("POST", "/api/account/custom-roles/{role_id}/archive"),
          ("POST", "/api/account/custom-roles/{role_id}/restore"),
          ("POST", "/api/account/custom-roles/{role_id}/impact"))


class _Refuse(Exception):
    def __init__(self, status: int, reason: str, **extra: Any) -> None:
        super().__init__(reason)
        self.status, self.reason, self.extra = status, reason, extra

    def response(self):
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=self.status, content={"error": self.reason, "reason": self.reason, **self.extra})


def _refusal(answer: dict) -> _Refuse:
    reason = str(answer.get("reason") or "refused")
    extra = {k: answer[k] for k in REFUSAL_EXTRAS if answer.get(k)}
    status = 403 if reason == "escalation" and "capability" in extra else STATUS.get(reason, 422)
    return _Refuse(status, reason, **extra)


def _holder(principal: dict) -> dict:
    """The saver / assigner as the Rust rules take them: an org admin holds every capability; anyone else is reported
    with none here (a delegated administrator's capabilities are not resolved yet, so every check refuses: fail closed)."""
    from context_compiler.dashboard import permissions
    return {"org_admin": True} if permissions.org_admin(str(principal.get("role") or "")) else {"capabilities": []}


from context_compiler import workspace_mode  # noqa: E402


def register_routes(app: Any, get_db: Callable[[], Any], audit: Optional[Audit] = None, *,
                    strict_audit: Optional[Audit] = None) -> None:
    def shared() -> bool:
        """Whether the workspace hierarchy is on: a shared install, or a local one with CC_LOCAL_WORKSPACES not off."""
        return workspace_mode.workspace_features(app)

    org = catalog.ORG_DEFAULT

    def views_on() -> bool:
        """The role-views editor surface (v2 body, schema, impact, history, revert, archive, restore): shared mode and the
        CC_ROLE_VIEWS flag. It gates the EXPERIENCE of editing, never access control (every route keeps its permission and
        the Rust rules); with it off these answer 404 and the legacy routes are unchanged."""
        from context_compiler import role_view
        return workspace_mode.install_mode(app) == "shared" and role_view.enabled()

    def can_see(conn: Any, role: dict) -> bool:
        """Role definitions are RLS shape `org`, so a role owned by a workspace is filtered here by its owner node: an org
        admin sees every role of the org; anyone else sees only roles owned by a workspace they administer (never another
        workspace's, never the org's)."""
        from context_compiler import workspace_store
        pr = _principal_dict()
        if _holder(pr).get("org_admin"):
            return True
        owner = role.get("owner") or {}
        return owner.get("kind") == "workspace" and str(pr.get("sub") or "") in workspace_store.admin_ids(conn, str(owner.get("id") or ""))

    def run(fn, commit: bool):
        """fn(conn, actor) on a pooled connection; (result, None) or (None, error response). A write commits."""
        db = get_db()
        if db is None:
            return None, _bad(503, "No database")
        if commit and getattr(db, "read_only", False):
            return None, _bad(403, "dashboard is read-only")
        actor = str(_principal_dict().get("sub") or "unknown")
        try:
            with db._pool.connection() as conn:
                try:
                    out = fn(conn, actor)
                    if out is None:
                        conn.rollback()
                        return None, _bad(404, "not found")
                    if commit:  # role-based views: a role or assignment write moves the auth epoch (X-CC-Epoch), same transaction
                        from context_compiler import role_view, workspace_store
                        workspace_store.withdraw_if_ready(conn)
                        role_view.forget_epoch()
                    conn.commit() if commit else conn.rollback()
                    return out, None
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    if commit:  # the live gates read assignments: a change (or a doubtful one) is seen at once here
                        custom_role_access.invalidate()
                        from context_compiler import role_view
                        role_view.forget_epoch()  # the next header reads the bumped epoch
        except _Refuse as e:
            return None, e.response()
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("custom roles failed: %s", type(e).__name__)
            if type(e).__name__ == "UniqueViolation":
                return None, _Refuse(409, "name_taken").response()
            return None, _bad(503, "custom roles unavailable")

    def builtin_admins() -> list:
        """The enabled accounts with the built-in admin role (the dashboard's user store); empty when there is none."""
        users = getattr(app.state, "users", None)
        try:
            return list(users.admin_usernames()) if users else ["admin"]
        except Exception:  # noqa: BLE001 - the user store is the one that refuses removing the last admin
            return ["admin"]

    def lockout(conn: Any, **kw: Any) -> None:
        """Refuse a change that would leave the org without an enabled holder of `roles.manage` and `users.manage`."""
        got = store.lockout_check(store.org_world(conn, org, builtin_admins(), **kw))
        if not got.get("allowed"):
            raise _refusal(got)

    async def denied(request: Request, role_id: str, err: Any) -> None:
        """Audit a refusal (`role_denied`, the refusal code only); never raises."""
        try:
            body = json.loads(err.body) if getattr(err, "body", None) else {}
            await record(request, "role_denied", role_id, f"reason={body.get('reason') or body.get('error') or err.status_code}")
        except Exception:  # noqa: BLE001
            pass

    async def strict(request: Request, action: str, resource: str, detail: str):
        if strict_audit is None:
            return None
        try:
            await strict_audit(str(_principal_dict().get("sub") or "unknown"), action, resource, request, detail[:1000])
        except Exception:  # noqa: BLE001
            return _bad(503, "audit_unavailable")
        return None

    async def record(request: Request, action: str, resource: str, detail: str) -> None:
        if audit is not None:
            await audit(str(_principal_dict().get("sub") or "unknown"), action, resource, request, detail[:1000])

    def role_body(body: dict):
        if "capabilities" in body:
            return v2_body(body)
        extra = set(body) - ROLE_BODY
        if extra:
            return None, _bad(400, "unknown field: " + sorted(extra)[0])
        name, desc, level, actions = body.get("name"), body.get("description", ""), body.get("level"), body.get("actions")
        if not isinstance(name, str) or not isinstance(desc, str) or not isinstance(level, str) \
                or not isinstance(actions, list) or not all(isinstance(a, str) for a in actions):
            return None, _bad(400, "name, level and actions are required (description is text)")
        return {"name": name, "description": desc, "level": level, "actions": actions}, None

    def v2_body(body: dict):
        """A body with `capabilities`: `{name, description, level, capabilities, owner?, profile?, expected_version?,
        note?}` (no `actions`: Rust derives them)."""
        extra = set(body) - V2_BODY
        if extra:
            return None, _bad(400, "unknown field: " + sorted(extra)[0])
        name, desc, level, caps = body.get("name"), body.get("description", ""), body.get("level"), body.get("capabilities")
        owner, profile = body.get("owner"), body.get("profile", {})
        ev, note = body.get("expected_version"), body.get("note", "")
        if not isinstance(name, str) or not isinstance(desc, str) or not isinstance(level, str) \
                or not isinstance(caps, list) or not all(isinstance(c, str) for c in caps) or not isinstance(note, str):
            return None, _bad(400, "name, level and capabilities are required (description and note are text)")
        if owner is not None and not (isinstance(owner, dict) and set(owner) <= {"kind", "id"}
                                      and isinstance(owner.get("kind"), str) and isinstance(owner.get("id", ""), str)):
            return None, _bad(400, "owner is {kind, id}")
        if not isinstance(profile, dict):
            return None, _bad(400, "profile is an object")
        if ev is not None and (not isinstance(ev, int) or isinstance(ev, bool) or ev < 1):
            return None, _bad(400, "expected_version is a positive integer")
        return {"v2": True, "name": name, "description": desc, "level": level, "capabilities": caps, "owner": owner,
                "profile": profile, "expected_version": ev, "note": note[:200]}, None

    def check_role(conn: Any, role_id: str, fields: dict) -> dict:
        got = store.validate({"id": role_id, **fields}, store.role_names(conn, org))
        if not got["allowed"]:
            raise _refusal(got)
        role = got["role"]
        # keep the capability view in step with the actions (the smallest cover plus the hidden remainder)
        mapped = store.reverse_map(role["actions"], role["level"])
        role["capabilities"], role["legacy_actions"] = mapped["capabilities"], mapped["legacy_actions"]
        return role

    def check_v2(conn: Any, role_id: str, fields: dict, cur: Optional[dict]) -> dict:
        """The v2 save check (Rust). `cur` is the stored role (an update): its owner and hidden legacy actions carry over."""
        owner = fields["owner"] or (cur["owner"] if cur else {"kind": "org", "id": org})
        if owner.get("kind") == "org" and not owner.get("id"):
            owner = {"kind": "org", "id": org}
        role = {"id": role_id, "name": fields["name"], "description": fields["description"], "level": fields["level"],
                "capabilities": fields["capabilities"], "legacy_actions": fields.get("legacy_actions", cur["legacy_actions"] if cur else []),
                "profile": fields["profile"]}
        got = store.save_check(role, owner, store.role_names(conn, org), _holder(_principal_dict()))
        if not got["allowed"]:
            raise _refusal(got)
        return got["role"]

    def view_of(role: dict) -> dict:
        return {"capabilities": role.get("capabilities", []), "legacy_actions": role.get("legacy_actions", []),
                "profile": role.get("profile", {})}

    def plan_v2(conn: Any, role_id: str, fields: dict, *, update: bool):
        """`(role, diff, impact)` for a v2 create (`update` False) or update; refuses what Rust refuses."""
        cur = None
        if update:
            cur = store.get_role(conn, org, role_id)
            if cur is None:
                return None
            ev = fields.get("expected_version")
            if ev is not None and ev != cur["version"]:
                raise _Refuse(409, "version_conflict", current=cur)
            if fields["level"] != cur["level"] and cur["assignments"] > 0:
                raise _Refuse(409, "level_locked")
        role = check_v2(conn, role_id, fields, cur)
        if not update:
            return role, None, None
        d = store.diff(view_of(cur), view_of(role))
        holders = store.holders_of(conn, org, role_id)
        world = store.org_world(conn, org, builtin_admins(), role_caps={role_id: role["capabilities"]})
        imp = store.impact(view_of(cur), view_of(role), holders, world_after=world)
        if not imp["lockout"].get("allowed"):
            raise _refusal(imp["lockout"])
        return role, d, imp

    def detail_of(op: str, role: dict, cur: Optional[dict], d: Optional[dict], imp: Optional[dict]) -> str:
        parts = [f"op={op}", f"name={role['name'][:64]}", f"level={role['level']}", f"capabilities={len(role['capabilities'])}"]
        if cur is not None:
            parts.append(f"version={cur['version']}->{cur['version'] + 1}")
        if d:
            parts.append("+caps=" + ",".join(d["capabilities_added"]) + " -caps=" + ",".join(d["capabilities_removed"]))
            if d["profile_changed"]:
                parts.append("profile=" + ",".join(d["profile_changed"]))
        if imp:
            parts.append(f"affected={imp['users_affected']}")
        return " ".join(parts)

    def need_role_id(role_id: str):
        if not ROLE_ID.match(role_id):
            return _refuse_builtin_or_missing(role_id)
        return None

    # ── schema ──

    @app.get("/api/account/role-schema")
    async def schema():
        if not shared() or not views_on():
            return _bad(404, "not found")
        try:
            return {"ok": True, **store.role_schema()}
        except Exception as e:  # noqa: BLE001
            logger.warning("role schema failed: %s", type(e).__name__)
            return _bad(503, "custom roles unavailable")

    # ── roles ──

    @app.get("/api/account/custom-roles")
    async def list_roles():
        if not shared():
            return _bad(404, "not found")

        def read(conn, _actor):
            out = store.catalog()
            out["roles"] = [r for r in store.list_roles(conn, org) if can_see(conn, r)]
            return out
        out, err = await run_in_threadpool(run, read, False)
        return err or out

    @app.post("/api/account/custom-roles")
    async def create_role(request: Request):
        if not shared():
            return _bad(404, "not found")
        body, err = await _json_body(request)
        if err:
            return err
        if "capabilities" in body and not views_on():
            return _bad(404, "not found")  # the v2 body is the role-views editor: off with the flag
        fields, err = role_body(body)
        if err:
            return err
        role_id = store.new_role_id()
        v2 = bool(fields.get("v2"))
        if v2:
            _, err = await run_in_threadpool(run, lambda c, a: plan_v2(c, role_id, fields, update=False), False)
        else:
            _, err = await run_in_threadpool(run, lambda c, a: check_role(c, role_id, fields), False)
        if err:
            await denied(request, role_id, err)
            return err
        if v2:
            failed = await strict(request, "role_create", role_id,
                                  f"op=create name={fields['name'][:64]} level={fields['level']} capabilities={len(fields['capabilities'])}")
        else:
            failed = await strict(request, "custom_role_change", role_id,
                                  f"op=create name={fields['name'][:64]} level={fields['level']} actions={len(fields['actions'])}")
        if failed is not None:
            return failed

        def apply(conn, actor):
            if v2:
                role = plan_v2(conn, role_id, fields, update=False)[0]  # decided again inside the transaction
                store.insert_role(conn, org, role, actor, note=fields["note"])
            else:
                role = check_role(conn, role_id, fields)
                store.insert_role(conn, org, role, actor)
            return store.get_role(conn, org, role_id)
        out, err = await run_in_threadpool(run, apply, True)
        if err:
            return err
        await record(request, "custom_role_changed", role_id, "op=create")
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=201, content={"ok": True, "role": out})

    async def save_existing(request: Request, role_id: str, fields: dict, *, op: str, audit_action: str,
                            note: str = ""):
        """Update (v2 or older) of an existing role: plan, strict audit, then the compare-and-set write."""
        v2 = bool(fields.get("v2"))
        planned: dict = {}

        def plan(conn, _actor):
            if v2:
                got = plan_v2(conn, role_id, fields, update=True)
                if got is None:
                    return None
                planned["role"], planned["diff"], planned["impact"] = got
                return got[0]
            cur = store.get_role(conn, org, role_id)
            if cur is None:
                return None
            role = check_role(conn, role_id, fields)
            if role["level"] != cur["level"] and cur["assignments"] > 0:
                raise _Refuse(409, "level_locked")  # its assignments were checked against the old level
            return role
        _, err = await run_in_threadpool(run, plan, False)
        if err:
            await denied(request, role_id, err)
            return err
        if v2:
            cur = await run_in_threadpool(run, lambda c, a: store.get_role(c, org, role_id), False)
            failed = await strict(request, audit_action, role_id,
                                  detail_of(op, planned["role"], cur[0], planned["diff"], planned["impact"]))
        else:
            failed = await strict(request, "custom_role_change", role_id,
                                  f"op=update name={fields['name'][:64]} level={fields['level']} actions={len(fields['actions'])}")
        if failed is not None:
            return failed

        def apply(conn, actor):
            role = plan(conn, actor)
            if role is None:
                return None
            ok = store.update_role(conn, org, role, actor, note=note or fields.get("note", ""),
                                   expected_version=fields.get("expected_version") if v2 else None) \
                if v2 else store.update_role(conn, org, role, actor)
            if not ok:  # another save got there first (the compare-and-set found a different version)
                raise _Refuse(409, "version_conflict", current=store.get_role(conn, org, role_id))
            return store.get_role(conn, org, role_id)
        out, err = await run_in_threadpool(run, apply, True)
        if err:
            return err
        await record(request, "custom_role_changed", role_id, f"op={op}")
        body = {"ok": True, "role": out}
        if v2:
            body["diff"], body["impact"] = planned["diff"], planned["impact"]
        return body

    @app.put("/api/account/custom-roles/{role_id}")
    async def update_role(role_id: str, request: Request):
        if not shared():
            return _bad(404, "not found")
        if not ROLE_ID.match(role_id):
            return _refuse_builtin_or_missing(role_id)
        body, err = await _json_body(request)
        if err:
            return err
        if "capabilities" in body and not views_on():
            return _bad(404, "not found")
        fields, err = role_body(body)
        if err:
            return err
        return await save_existing(request, role_id, fields, op="update", audit_action="role_update")

    def _refuse_builtin_or_missing(role_id: str):
        got = store.delete_check(role_id, 0)
        if not got["allowed"]:
            return _refusal(got).response()
        return _bad(404, "role_not_found")

    @app.delete("/api/account/custom-roles/{role_id}")
    async def delete_role(role_id: str, request: Request):
        if not shared():
            return _bad(404, "not found")
        if not ROLE_ID.match(role_id):
            return _refuse_builtin_or_missing(role_id)

        def plan(conn, _actor):
            cur = store.get_role(conn, org, role_id)
            if cur is None:
                return None
            got = store.delete_check(role_id, store.assignment_count(conn, org, role_id))
            if not got["allowed"]:
                e = _refusal(got)
                if e.reason == "role_in_use":  # archive instead: holders keep access until reassigned
                    e.extra["archive"] = f"/api/account/custom-roles/{role_id}/archive"
                raise e
            return cur
        cur, err = await run_in_threadpool(run, plan, False)
        if err:
            return err
        failed = await strict(request, "custom_role_change", role_id, f"op=delete name={cur['name'][:64]}")
        if failed is not None:
            return failed

        def apply(conn, actor):
            if plan(conn, actor) is None:
                return None
            store.delete_role(conn, org, role_id)
            return {"ok": True}
        out, err = await run_in_threadpool(run, apply, True)
        if err:
            return err
        await record(request, "custom_role_changed", role_id, "op=delete")
        return {"ok": True, "role_id": role_id}

    # ── history, revert, archive ──

    @app.get("/api/account/custom-roles/{role_id}/history")
    async def history(role_id: str):
        if not shared() or not views_on():
            return _bad(404, "not found")
        bad = need_role_id(role_id)
        if bad is not None:
            return bad

        def read(conn, _actor):
            cur = store.get_role(conn, org, role_id)
            if cur is None or not can_see(conn, cur):
                return None  # another org's role, or a workspace's you do not administer: absent, never forbidden
            versions = store.list_versions(conn, org, role_id)
            for i, v in enumerate(versions):  # newest first: each entry's change is against the one after it
                prev = versions[i + 1] if i + 1 < len(versions) else {"capabilities": [], "legacy_actions": [], "profile": {}}
                v["changes"] = store.diff(view_of(prev), view_of(v))
            return {"role_id": role_id, "versions": versions}
        out, err = await run_in_threadpool(run, read, False)
        return err or out

    @app.post("/api/account/custom-roles/{role_id}/revert")
    async def revert(role_id: str, request: Request):
        if not shared() or not views_on():
            return _bad(404, "not found")
        bad = need_role_id(role_id)
        if bad is not None:
            return bad
        body, err = await _json_body(request)
        if err:
            return err
        extra = set(body) - {"version", "expected_version", "note"}
        target, ev = body.get("version"), body.get("expected_version")
        if extra or not isinstance(target, int) or isinstance(target, bool) or target < 1 \
                or (ev is not None and (not isinstance(ev, int) or isinstance(ev, bool) or ev < 1)):
            return _bad(400, "version (a positive integer) is required; expected_version is optional")

        def load(conn, _actor):
            cur = store.get_role(conn, org, role_id)
            if cur is None:
                return None
            old = next((v for v in store.list_versions(conn, org, role_id) if v["version"] == target), None)
            if old is None:
                raise _Refuse(404, "version_not_found")
            return {"v2": True, "name": cur["name"], "description": cur["description"], "level": cur["level"],
                    "capabilities": old["capabilities"], "legacy_actions": old["legacy_actions"], "owner": None,
                    "profile": old["profile"],
                    "expected_version": ev, "note": f"revert to v{target}"}
        fields, err = await run_in_threadpool(run, load, False)
        if err:
            return err
        return await save_existing(request, role_id, fields, op=f"revert to v{target}", audit_action="role_revert",
                                   note=f"revert to v{target}")

    @app.post("/api/account/custom-roles/{role_id}/impact")
    async def impact_preview(role_id: str, request: Request):
        """A dry run of a v2 save: the same checks and `{diff, impact}` as `PUT`, nothing written, no audit row."""
        if not shared() or not views_on():
            return _bad(404, "not found")
        bad = need_role_id(role_id)
        if bad is not None:
            return bad
        body, err = await _json_body(request)
        if err:
            return err
        fields, err = role_body(body)
        if err:
            return err
        if not fields.get("v2"):
            return _bad(400, "capabilities are required")

        def plan(conn, _actor):
            got = plan_v2(conn, role_id, fields, update=True)
            return None if got is None else {"diff": got[1], "impact": got[2]}
        out, err = await run_in_threadpool(run, plan, False)
        return err or {"ok": True, **out}

    async def set_status(request: Request, role_id: str, status: str, audit_action: str):
        def plan(conn, _actor):
            cur = store.get_role(conn, org, role_id)
            if cur is None:
                return None
            if cur["status"] == status:
                raise _Refuse(409, "already_" + status)
            if status == "archived":  # an archived role keeps its holders; the check proves nobody is locked out
                lockout(conn)
            return cur
        cur, err = await run_in_threadpool(run, plan, False)
        if err:
            await denied(request, role_id, err)
            return err
        failed = await strict(request, audit_action, role_id,
                              f"op={status} name={cur['name'][:64]} holders={cur['assignments']}")
        if failed is not None:
            return failed

        def apply(conn, actor):
            if plan(conn, actor) is None:
                return None
            store.set_status(conn, org, role_id, status, actor)
            return store.get_role(conn, org, role_id)
        out, err = await run_in_threadpool(run, apply, True)
        if err:
            return err
        await record(request, "custom_role_changed", role_id, f"op={status}")
        return {"ok": True, "role": out}

    @app.post("/api/account/custom-roles/{role_id}/archive")
    async def archive(role_id: str, request: Request):
        if not shared() or not views_on():
            return _bad(404, "not found")
        bad = need_role_id(role_id)
        return bad if bad is not None else await set_status(request, role_id, "archived", "role_archive")

    @app.post("/api/account/custom-roles/{role_id}/restore")
    async def restore(role_id: str, request: Request):
        if not shared() or not views_on():
            return _bad(404, "not found")
        bad = need_role_id(role_id)
        return bad if bad is not None else await set_status(request, role_id, "active", "role_restore")

    # ── assignments ──

    @app.get("/api/account/role-assignments")
    async def list_assignments(role_id: Optional[str] = None, principal_id: Optional[str] = None):
        if not shared():
            return _bad(404, "not found")
        for v in (role_id, principal_id):
            if v is not None and not PRINCIPAL.match(v):
                return _bad(400, "invalid filter")
        out, err = await run_in_threadpool(
            run, lambda c, a: {"assignments": store.list_assignments(c, org, role_id=role_id, principal_id=principal_id)},
            False)
        return err or out

    @app.post("/api/account/role-assignments")
    async def assign(request: Request):
        if not shared():
            return _bad(404, "not found")
        body, err = await _json_body(request)
        if err:
            return err
        extra = set(body) - ASSIGN_BODY
        if extra:
            return _bad(400, "unknown field: " + sorted(extra)[0])
        role_id, who, kind, node = (body.get(k) for k in ("role_id", "principal_id", "node_kind", "node_id"))
        if not all(isinstance(v, str) for v in (role_id, who, kind, node)) or not PRINCIPAL.match(who) \
                or not NODE_ID.match(node) or not (role_id == store.NAMESPACE_ADMIN or ROLE_ID.match(role_id)):
            return _bad(400, "role_id, principal_id, node_kind and node_id are required")

        def plan(conn, actor):
            caps, archived, in_owner = [], False, True
            if role_id == store.NAMESPACE_ADMIN:
                level = "namespace"
            else:
                cur = store.get_role(conn, org, role_id)
                if cur is None:
                    raise _Refuse(400, "unknown_role")
                level = cur["level"]
                caps, archived = cur.get("capabilities", []), cur.get("status") == "archived"
                if node_exists_ok(conn, kind, node):
                    owner = cur.get("owner") or {"kind": "org", "id": org}
                    in_owner = store.node_in_owner(conn, org, owner["kind"], owner.get("id", ""), kind, node)
            pkind = store.principal_kind(conn, who)
            if pkind is None:
                raise _Refuse(400, "unknown_principal")
            got = store.assign_check(role_id, level, kind, pkind, capabilities=caps, archived=archived,
                                     node_in_owner=in_owner, self_assign=(who == actor),
                                     assigner=_holder(_principal_dict()))
            if not got["allowed"]:
                raise _refusal(got)
            if not store.node_exists(conn, org, kind, node):
                raise _Refuse(400, "unknown_node")
            return level

        def node_exists_ok(conn, k, n):
            return store.node_exists(conn, org, k, n)
        _, err = await run_in_threadpool(run, plan, False)
        if err:
            await denied(request, role_id, err)
            return err
        detail = f"op=assign principal={who} node={kind}:{node}"
        failed = await strict(request, "role_assign", role_id, detail)
        if failed is None:
            failed = await strict(request, "role_assignment_change", role_id, detail)  # kept for older readers
        if failed is not None:
            return failed

        def apply(conn, actor):
            plan(conn, actor)
            aid = store.add_assignment(conn, org, role_id, who, kind, node, actor)
            if aid is None:
                raise _Refuse(409, "already_assigned")
            return store.get_assignment(conn, org, aid)
        out, err = await run_in_threadpool(run, apply, True)
        if err:
            return err
        await record(request, "role_assignment_changed", role_id, f"op=assign principal={who} node={kind}:{node}")
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=201, content={"ok": True, "assignment": out})

    @app.delete("/api/account/role-assignments/{assignment_id}")
    async def unassign(assignment_id: str, request: Request):
        if not shared():
            return _bad(404, "not found")
        if not ASSIGNMENT_ID.match(assignment_id):
            return _bad(404, "assignment_not_found")

        def plan(conn, _actor):
            cur = store.get_assignment(conn, org, assignment_id)
            if cur is not None:
                lockout(conn, skip_assignment=assignment_id)  # nobody is locked out by taking this one away
            return cur
        cur, err = await run_in_threadpool(run, plan, False)
        if err:
            await denied(request, assignment_id, err)
            return err
        detail = f"op=remove principal={cur['principal_id']} node={cur['node_kind']}:{cur['node_id']}"
        failed = await strict(request, "role_unassign", cur["role_id"], detail)
        if failed is None:
            failed = await strict(request, "role_assignment_change", cur["role_id"], detail)  # kept for older readers
        if failed is not None:
            return failed

        def apply(conn, _actor):
            return {"ok": True} if store.remove_assignment(conn, org, assignment_id) else None
        out, err = await run_in_threadpool(run, apply, True)
        if err:
            return err
        await record(request, "role_assignment_changed", cur["role_id"], f"op=remove principal={cur['principal_id']}")
        return {"ok": True, "assignment_id": assignment_id}
