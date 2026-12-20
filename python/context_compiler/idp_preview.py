"""Dry-run preview and drift report for IdP group mappings (access plan, phase D). Account console routes, org admins
only (permission `users`, scope class `account`), 404 outside shared mode, read-only (no audit row, nothing written):

- `POST /api/account/identity/mappings/preview` body `{ws_set, ws_remove, role_set, role_remove}` (the edit under
  review, each a list; see `cc_catalog::idp_preview`): who would gain, lose or change role, per person and node, before
  and after, capped by the org role. Rows cover the first 200 people; `counts` cover everyone.
- `GET /api/account/identity/drift`: people whose stored role differs from what today's mappings give, provider-made
  people with no mapped role, mapped groups with no members, mappings that point at an archived or missing workspace.

Every decision is Rust's (`_core.catalog_effective_access`, ops `idp_preview` and `idp_drift`); this module reads the
stored rows (principals, group members, workspace rows, mappings, dashboard accounts) and carries JSON across. It
needs a real IdP tenant only for the facts to be real: against a tenant it has not been verified (see
docs/identity.md, "Real-tenant verification")."""
from __future__ import annotations

import json
import logging
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from context_compiler import _core, catalog, idp_store
from context_compiler.catalog_api import _bad, _json_body

logger = logging.getLogger("context_compiler.idp_preview")

#: people sent to the core (the request is bounded at 4 MiB); more than this answers `partial: true`
MAX_PEOPLE = 8000
MAX_EDITS = 200
CHANGE_KEYS = ("ws_set", "ws_remove", "role_set", "role_remove")
#: Rust's refusals that are the caller's input (422); anything else is a core failure (503)
INPUT_ERRORS = {"invalid_ws_role", "invalid_role", "unknown_group", "unknown_workspace", "invalid_request"}

ROUTES = (("POST", "/api/account/identity/mappings/preview"), ("GET", "/api/account/identity/drift"))


def load_facts(conn: Any, accounts: dict, org: str = catalog.ORG_DEFAULT) -> dict:
    """The stored facts the core takes: `{people, workspaces, groups, group_sizes, ws_mappings, role_mappings,
    partial}`. `accounts` maps a username to its dashboard account `{role}`; the SSO flag is read here."""
    prows = conn.execute(
        """SELECT principal_id, display_name, source FROM cc_principals
           WHERE kind = 'user' AND status = 'active' ORDER BY principal_id LIMIT %s""", (MAX_PEOPLE + 1,)).fetchall()
    partial = len(prows) > MAX_PEOPLE
    prows = prows[:MAX_PEOPLE]
    ids = {r[0] for r in prows}
    groups = [r[0] for r in conn.execute(
        "SELECT principal_id FROM cc_principals WHERE kind = 'group' AND status = 'active' ORDER BY principal_id"
    ).fetchall()]
    by_user: dict = {}
    sizes: dict = {}
    for member, gid in conn.execute(
            """SELECT gm.member_id, gm.group_id FROM cc_group_members gm
               JOIN cc_principals gp ON gp.principal_id = gm.group_id AND gp.kind = 'group' AND gp.status = 'active'
               ORDER BY gm.group_id, gm.member_id""").fetchall():
        if member in ids:
            by_user.setdefault(member, []).append(gid)
            sizes[gid] = sizes.get(gid, 0) + 1
    direct: dict = {}
    via_group: dict = {}
    for wid, who, role, by in conn.execute(
            "SELECT workspace_id, principal_id, ws_role, added_by FROM cc_workspace_members ORDER BY workspace_id"
    ).fetchall():
        if who in ids:
            direct.setdefault(who, []).append({"workspace": wid, "ws_role": role, "added_by": by or ""})
        else:
            via_group.setdefault(who, []).append({"workspace": wid, "ws_role": role})
    sso = {r[0] for r in conn.execute(
        "SELECT username FROM cc_sso_accounts WHERE principal_id = username").fetchall()}
    people = []
    for pid, name, source in prows:
        acc = accounts.get(pid)
        gs = by_user.get(pid, [])
        people.append({
            "id": pid, "name": name or pid, "source": source or "local",
            "account": None if acc is None else {"role": str(acc.get("role") or ""), "sso": pid in sso},
            "groups": gs, "memberships": direct.get(pid, []),
            "group_memberships": [row for g in gs for row in via_group.get(g, [])],
        })
    workspaces = [{"id": w, "name": n, "status": s} for w, n, s in conn.execute(
        "SELECT workspace_id, name, status FROM cc_workspaces WHERE org_id = %s ORDER BY workspace_id",
        (org,)).fetchall()]
    ws_maps = [{"group": m["group"], "workspace": m["workspace"], "ws_role": m["ws_role"]}
               for m in idp_store.list_group_mappings(conn)]
    role_maps = [{"group": m["group"], "role": m["role"]} for m in idp_store.list_org_role_mappings(conn)]
    return {"people": people, "workspaces": workspaces, "groups": groups, "group_sizes": sizes,
            "ws_mappings": ws_maps, "role_mappings": role_maps, "partial": partial}


def _call(op: str, facts: dict, extra: Optional[dict] = None) -> dict:
    """The core's answer for `op`; `{"ok": False, "error": ...}` when it fails (never an empty result)."""
    partial = bool(facts.get("partial"))
    request = {"op": op, **{k: v for k, v in facts.items() if k != "partial"}, **(extra or {})}
    try:
        out = json.loads(_core.catalog_effective_access(json.dumps(request)))
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "core_unavailable"}
    if out.get("ok") is True:
        out["partial"] = partial
        out["people_limit"] = MAX_PEOPLE
    return out


def preview(facts: dict, changes: dict) -> dict:
    return _call("idp_preview", facts, {"changes": changes})


def drift(facts: dict) -> dict:
    return _call("idp_drift", facts)


def check_changes(body: Any) -> Optional[str]:
    """None when `body` has the shape of an edit (only the four lists, each of at most MAX_EDITS objects); else a fixed
    message. The values are the core's to judge."""
    if not isinstance(body, dict) or not set(body) <= set(CHANGE_KEYS):
        return "body keys must be among " + ", ".join(CHANGE_KEYS)
    for k in CHANGE_KEYS:
        v = body.get(k, [])
        if not isinstance(v, list) or len(v) > MAX_EDITS or not all(isinstance(x, dict) for x in v):
            return f"{k} must be a list of at most {MAX_EDITS} objects"
    return None


from context_compiler import workspace_mode  # noqa: E402


def register_routes(app: Any, get_db: Callable[[], Any]) -> None:
    def shared() -> bool:
        return getattr(app.state, "install_mode", "local") == "shared"

    def accounts() -> dict:
        users = getattr(app.state, "users", None)
        return {u["username"]: {"role": u.get("role")} for u in users.list_users()} if users is not None else {}

    def facts_of(db: Any) -> dict:
        accs = accounts()
        with db._pool.connection() as conn:
            try:
                return load_facts(conn, accs)
            finally:
                conn.rollback()

    def answer(out: dict):
        if out.get("ok") is True:
            out.pop("ok")
            return out
        err = str(out.get("error") or "failed")
        if err in INPUT_ERRORS:
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=422, content={"error": err, "reason": err})
        return _bad(503, "the identity preview core could not answer")

    def run(op: str, changes: Optional[dict]):
        db = get_db()
        if db is None:
            return _bad(503, "No database")
        try:
            facts = facts_of(db)
        except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
            logger.warning("identity preview failed to read: %s", type(e).__name__)
            return _bad(503, "identity preview failed")
        return answer(preview(facts, changes or {}) if op == "preview" else drift(facts))

    @app.post("/api/account/identity/mappings/preview")
    async def preview_route(request: Request):
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")
        body, err = await _json_body(request)
        if err:
            return err
        msg = check_changes(body)
        if msg:
            return _bad(422, msg)
        return await run_in_threadpool(run, "preview", body)

    @app.get("/api/account/identity/drift")
    async def drift_route():
        if not shared():
            return workspace_mode.shared_only("needs_identity_provider", "not found")
        return await run_in_threadpool(run, "drift", None)
