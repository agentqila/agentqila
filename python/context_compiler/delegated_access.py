"""Delegated access to the existing administrative routes (enterprise model D-E1b).

The routes below keep their org-admin behaviour unchanged. A caller the existing gates refuse (the dashboard role
lacks the route's permission, or the scope class refuses it) is additionally admitted when the Rust delegated decision
(`delegation.decide`, op `delegated_decide`) allows the route's `delegated.*` action on the resource named in the
request. Nothing here decides: this module resolves FACTS (the caller's delegated scopes from cc_delegations, the
workspace-admin fact from the catalog snapshot, and the resource lineage org > department > workspace > application
from cc_departments / cc_workspaces / cc_workspace_departments / cc_applications) and calls the core.

The caller's identity and role come from the authenticated principal only; resource ids come from the path (and, for
workspace creation, the department named in the body, which is itself resolved server side). Scope is never read from
a body, query or header. Every allow is audited (`delegated_allow`: actor, delegated role, scope, action)."""
from __future__ import annotations

import json
import logging
from typing import Any, Callable, Optional

from context_compiler import catalog, delegation, delegation_store
from context_compiler.dashboard import permissions

logger = logging.getLogger("context_compiler.delegated_access")
ORG = catalog.ORG_DEFAULT

# resolver kinds: how the resource lineage is found from the request
DEPARTMENT, WORKSPACE, APPLICATION, PREVIEW, CREATE, AUDIT, BODY_WORKSPACE = (
    "department", "workspace", "application", "preview", "create", "audit", "body_workspace")
#: alert channels: the scope named in the body / stored under the path id, and the viewer's own channels (list)
CHANNEL_BODY, CHANNEL_ID, CHANNEL_LIST = "channel_body", "channel_id", "channel_list"

#: (METHOD, route template) -> (delegated action, resolver). The route-to-action table (docs/enterprise/ROLES.md).
ROUTES: dict = {
    # department policy
    ("GET", "/api/account/departments/{department_id}/policy"): ("delegated.department.view", DEPARTMENT),
    ("PUT", "/api/account/departments/{department_id}/policy"): ("delegated.department.policy", DEPARTMENT),
    ("GET", "/api/account/workspaces/{workspace_id}/department-preview/{department_id}"):
        ("delegated.department.view", PREVIEW),
    # workspaces
    ("POST", "/api/account/onboarding/workspace"): ("delegated.workspace.create", CREATE),
    ("GET", "/api/account/workspaces/{workspace_id}"): ("delegated.workspace.view", WORKSPACE),
    ("PATCH", "/api/account/workspaces/{workspace_id}"): ("delegated.workspace.administer", WORKSPACE),
    ("PUT", "/api/account/workspaces/{workspace_id}/department"): ("delegated.workspace.move_department", WORKSPACE),
    ("GET", "/api/w/{workspace_id}/summary"): ("delegated.workspace.view", WORKSPACE),
    ("GET", "/api/w/{workspace_id}/department"): ("delegated.workspace.view", WORKSPACE),
    ("GET", "/api/w/{workspace_id}/members"): ("delegated.workspace.view", WORKSPACE),
    ("PUT", "/api/w/{workspace_id}/members/{principal_id}"): ("delegated.workspace.administer", WORKSPACE),
    ("DELETE", "/api/w/{workspace_id}/members/{principal_id}"): ("delegated.workspace.administer", WORKSPACE),
    ("PUT", "/api/w/{workspace_id}/context-budgets"): ("delegated.workspace.administer", WORKSPACE),
    ("PUT", "/api/w/{workspace_id}/responses-policy"): ("delegated.workspace.administer", WORKSPACE),
    ("PUT", "/api/w/{workspace_id}/application-defaults"): ("delegated.workspace.administer", WORKSPACE),
    # applications
    ("POST", "/api/account/workspaces/{workspace_id}/applications/{application_id}/runs-access"):
        ("delegated.application.approve_onboarding", APPLICATION),
    ("GET", "/api/w/{workspace_id}/applications/{application_id}"): ("delegated.application.view", APPLICATION),
    ("PATCH", "/api/w/{workspace_id}/applications/{application_id}"): ("delegated.application.manage", APPLICATION),
    ("POST", "/api/w/{workspace_id}/applications/{application_id}/credentials"):
        ("delegated.application.manage", APPLICATION),
    ("GET", "/api/w/{workspace_id}/applications/{application_id}/use-list"): ("delegated.application.view", APPLICATION),
    ("PUT", "/api/w/{workspace_id}/applications/{application_id}/use-list"):
        ("delegated.application.manage", APPLICATION),
    ("GET", "/api/w/{workspace_id}/applications/{application_id}/use-list/observed"):
        ("delegated.application.view", APPLICATION),
    ("PUT", "/api/w/{workspace_id}/applications/{application_id}/agents/{agent_id}/use-list"):
        ("delegated.application.manage", APPLICATION),
    # budget and feature edits of a workspace of the caller's own department (department admins only: `department.policy`;
    # a workspace admin never raises their own cap, and org level / kill / instance scope stay with org admins)
    ("PUT", "/api/account/budgets/{workspace_id}"): ("delegated.department.policy", WORKSPACE),
    ("DELETE", "/api/account/budgets/{workspace_id}"): ("delegated.department.policy", WORKSPACE),
    ("POST", "/api/features/plan"): ("delegated.department.policy", BODY_WORKSPACE),
    ("POST", "/api/features/switch"): ("delegated.department.policy", BODY_WORKSPACE),
    # alert channels at the caller's own department or workspace (never organization channels): the action follows the
    # channel's scope (department -> delegated.department.policy, workspace -> delegated.workspace.administer)
    ("GET", "/api/rules/channels"): ("delegated.workspace.view", CHANNEL_LIST),
    ("POST", "/api/rules/channels"): ("delegated.department.policy", CHANNEL_BODY),
    ("DELETE", "/api/rules/channels/{cid}"): ("delegated.department.policy", CHANNEL_ID),
    ("POST", "/api/rules/channels/{cid}/test"): ("delegated.department.policy", CHANNEL_ID),
    # audit
    ("GET", "/api/audit"): ("delegated.audit.read", AUDIT),
    # auditor views (auditor_api): configuration history, would-deny records, evaluation evidence summaries
    ("GET", "/api/audit/config-history"): ("delegated.audit.read", AUDIT),
    ("GET", "/api/audit/would-deny"): ("delegated.audit.read", AUDIT),
    ("GET", "/api/audit/evaluation-evidence"): ("delegated.audit.read", AUDIT),
    # CapMesh capabilities of one department (capmesh_api.py)
    ("GET", "/api/account/departments/{department_id}/capmesh/capabilities"): ("delegated.department.view", DEPARTMENT),
}


def route_action(hit: Optional[tuple]) -> Optional[tuple]:
    """(action, resolver) of a delegated route, else None."""
    return ROUTES.get(tuple(hit)) if hit else None


def org_lineage() -> dict:
    return {"org_id": ORG, "department_id": "", "workspace_id": "", "application_id": ""}


def department_lineage(conn: Any, department_id: Any) -> Optional[dict]:
    if not isinstance(department_id, str) or not department_id:
        return None
    return delegation_store.lineage(conn, ORG, "department", department_id)


def workspace_lineage(conn: Any, workspace_id: Any) -> Optional[dict]:
    if not isinstance(workspace_id, str) or not workspace_id:
        return None
    r = conn.execute("SELECT w.org_id, COALESCE(m.department_id, '') FROM cc_workspaces w "
                     "LEFT JOIN cc_workspace_departments m ON m.workspace_id = w.workspace_id "
                     "WHERE w.workspace_id = %s", (workspace_id,)).fetchone()
    return {"org_id": r[0], "department_id": r[1], "workspace_id": workspace_id, "application_id": ""} if r else None


def application_lineage(conn: Any, workspace_id: Any, application_id: Any) -> Optional[dict]:
    """The application's lineage, only when it belongs to the path's workspace (else None: not found)."""
    if not isinstance(application_id, str) or not application_id:
        return None
    lin = delegation_store.lineage(conn, ORG, "application", application_id)
    return lin if lin is not None and lin["workspace_id"] == workspace_id else None


def actor_facts(conn: Any, principal: dict, *, ws_admin: Callable[[str], bool], workspace: str = "",
                state: Any = None) -> dict:
    """The Rust actor: identity and role from the authenticated principal, delegated scopes from cc_delegations, the
    workspace-admin fact for the resource's workspace from the catalog snapshot, and the person's custom-role
    assignments (`Scopes.custom`, custom_role_access: [] when they cannot be loaded; Rust applies them under the org
    role ceiling and never for content)."""
    from context_compiler import custom_role_access
    sub = str(principal.get("sub") or "")
    scopes = delegation.delegated_scopes(conn, sub)
    admin_of = [workspace] if workspace and ws_admin(workspace) else []
    return {"sub": sub, "role": str(principal.get("role") or ""), "org_id": ORG,
            "scopes": {**scopes, "workspace_admin": admin_of,
                       "custom": custom_role_access.assignments_for(conn, principal, state)}}


def holds_any(scopes: dict) -> bool:
    s = scopes or {}
    aud = s.get("auditor") or {}
    return bool(s.get("department_admin") or s.get("application_owner") or s.get("workspace_admin")
                or aud.get("org") or aud.get("departments"))


def _body_dict(body: Optional[bytes]) -> dict:
    try:
        data = json.loads(body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _body_department(conn: Any, body: Optional[bytes]) -> Optional[str]:
    """The department a workspace is created in: the body's `department_id` (resolved server side), else the org's
    default department, exactly as department_store.bootstrap_workspace picks it."""
    try:
        data = json.loads(body or b"{}")
    except (ValueError, UnicodeDecodeError):
        data = {}
    dep = data.get("department_id") if isinstance(data, dict) else None
    if isinstance(dep, str) and dep:
        return dep
    from context_compiler import department_store
    return department_store.default_department(conn, ORG)


def _stored_channel_scope(conn: Any, cid: Any) -> Optional[tuple]:
    """`(scope_kind, scope_id)` of the stored channel `cid`, or None when there is no such stored channel."""
    if not isinstance(cid, str) or not cid.strip():
        return None
    r = conn.execute("SELECT scope_kind, scope_id FROM cc_rule_channels WHERE id = %s", (cid.strip(),)).fetchone()
    return (r[0], r[1]) if r else None


def _scope_target(conn: Any, kind: str, sid: Any) -> tuple:
    """`(action, lineage)` for one channel scope; an organization scope has no delegated action (None, org lineage)."""
    if kind == "department":
        return "delegated.department.policy", department_lineage(conn, sid)
    if kind == "workspace":
        return "delegated.workspace.administer", workspace_lineage(conn, sid)
    return None, org_lineage()


def _admit_channel(conn: Any, principal: dict, kind: str, action: str, params: dict, body: Optional[bytes],
                   ws_admin: Callable[[str], bool], state: Any) -> Optional[dict]:
    """Channel writes. Every scope involved must be in the caller's own scope: the one named in the body (create or
    edit) and the one already stored for the id (edit, delete, test). An organization channel, or a body without a
    scope, is an organization-level change."""
    scopes_in = []  # (scope_kind, scope_id)
    if kind == CHANNEL_BODY:
        data = _body_dict(body)
        sk = data.get("scope_kind") or "org"
        scopes_in.append((sk, str(data.get("scope_id") or "") if sk != "org" else ""))
        stored = _stored_channel_scope(conn, data.get("id"))
    else:
        stored = _stored_channel_scope(conn, params.get("cid"))
        if stored is None:
            return None  # no such stored channel: the handler answers as today
    if stored is not None:
        scopes_in.append(stored)
    resolved = [(k, i, *_scope_target(conn, k, i)) for k, i in scopes_in]
    actor = actor_facts(conn, principal, ws_admin=lambda _w: False, state=state)
    actor["scopes"]["workspace_admin"] = [i for k, i, _a, _l in resolved if k == "workspace" and ws_admin(i)]
    if any(a is None for _k, _i, a, _l in resolved):
        return {"allowed": False, "reason": "org_level_needs_org_admin", "held_as": "", "action": action,
                "lineage": org_lineage(), "actor": actor, "workspaces": [], "departments": []}
    if any(lin is None for _k, _i, _a, lin in resolved):
        return None  # an unknown department or workspace: not found
    verdict, first = None, resolved[0]
    for item in resolved:
        verdict = delegation.decide(actor, item[2], item[3])
        if not verdict["allowed"]:
            first = item
            break
    return {**verdict, "action": first[2], "lineage": first[3], "actor": actor,
            "workspaces": sorted({r[3]["workspace_id"] for r in resolved if r[3]["workspace_id"]}),
            "departments": sorted({r[3]["department_id"] for r in resolved if r[3]["department_id"]})}


def _admit_channel_list(conn: Any, principal: dict, action: str, ws_admin: Callable[[str], bool],
                        state: Any) -> dict:
    """The channel list: allowed for a caller who may view at least one department or workspace of their own (the handler
    then answers only the channels of those scopes)."""
    actor = actor_facts(conn, principal, ws_admin=lambda _w: False, state=state)
    deps = actor["scopes"].get("department_admin") or []
    ws_rows = [r[0] for r in conn.execute("SELECT workspace_id FROM cc_workspaces WHERE org_id = %s", (ORG,)).fetchall()]
    admin_ws = [w for w in ws_rows if ws_admin(w)]
    actor["scopes"]["workspace_admin"] = admin_ws
    targets = [department_lineage(conn, d) for d in deps] + [workspace_lineage(conn, w) for w in admin_ws]
    targets = [t for t in targets if t is not None]
    for t in targets:
        v = delegation.decide(actor, action, t)
        if v["allowed"]:
            return {**v, "action": action, "lineage": t, "actor": actor,
                    "departments": sorted({x["department_id"] for x in targets if x["department_id"]}),
                    "workspaces": sorted({x["workspace_id"] for x in targets if x["workspace_id"]})}
    return {"allowed": False, "reason": "no_delegated_scope", "held_as": "", "action": action, "lineage": org_lineage(),
            "actor": actor, "workspaces": [], "departments": []}


def admit(conn: Any, principal: dict, hit: tuple, params: dict, body: Optional[bytes],
          ws_admin: Callable[[str], bool], state: Any = None) -> Optional[dict]:
    """The delegated decision for a refused request: None when the route is not delegated or the resource is not
    found (the caller answers as today); else `{"allowed", "reason", "held_as", "action", "lineage", "actor",
    "workspaces", "departments"}`. `workspaces` are the workspaces the admitted request may touch (tenant scope)."""
    entry = route_action(hit)
    if entry is None:
        return None
    action, kind = entry
    ws = params.get("workspace_id") or ""
    if kind in (CHANNEL_BODY, CHANNEL_ID):
        return _admit_channel(conn, principal, kind, action, params, body, ws_admin, state)
    if kind == CHANNEL_LIST:
        return _admit_channel_list(conn, principal, action, ws_admin, state)
    if kind == DEPARTMENT:
        targets = [department_lineage(conn, params.get("department_id"))]
    elif kind == WORKSPACE:
        targets = [workspace_lineage(conn, ws)]
    elif kind == APPLICATION:
        targets = [application_lineage(conn, ws, params.get("application_id"))]
    elif kind == PREVIEW:  # the workspace (in its current department) and the target department must both be in scope
        targets = [workspace_lineage(conn, ws), department_lineage(conn, params.get("department_id"))]
    elif kind == CREATE:
        targets = [department_lineage(conn, _body_department(conn, body))]
    elif kind == AUDIT:
        targets = None
    elif kind == BODY_WORKSPACE:
        data = _body_dict(body)
        sc = data.get("scope")
        ws = data.get("workspace_id") if sc == "workspace" and isinstance(data.get("workspace_id"), str) else ""
        dep = data.get("department_id") if sc == "department" and isinstance(data.get("department_id"), str) else ""
        if not (ws or dep) or data.get("kill"):
            # instance and organization switches and the emergency kill are organization-level changes
            actor = actor_facts(conn, principal, ws_admin=lambda _w: False, state=state)
            return {"allowed": False, "reason": "org_level_needs_org_admin", "held_as": "", "action": action,
                    "lineage": org_lineage(), "actor": actor, "workspaces": [], "departments": []}
        targets = [workspace_lineage(conn, ws) if ws else department_lineage(conn, dep)]
    else:
        return None
    if targets is not None and any(t is None for t in targets):
        return None
    actor = actor_facts(conn, principal, ws_admin=ws_admin, workspace=ws if kind in (WORKSPACE, APPLICATION, PREVIEW, BODY_WORKSPACE)
                        else "", state=state)
    if kind == AUDIT:
        aud = actor["scopes"]["auditor"]
        targets = [org_lineage()] if aud.get("org") or permissions.org_admin(actor["role"]) else [
            department_lineage(conn, d) for d in aud.get("departments") or []]
        targets = [t for t in targets if t is not None] or [org_lineage()]
        verdicts = [delegation.decide(actor, action, t) for t in targets]
        allowed = [(t, v) for t, v in zip(targets, verdicts) if v["allowed"]]
        if not allowed:
            v = verdicts[0]
            return {**v, "action": action, "lineage": targets[0], "actor": actor, "workspaces": [], "departments": []}
        deps = [t["department_id"] for t, _v in allowed if t["department_id"]]
        org_wide = any(not t["department_id"] for t, _v in allowed)
        return {**allowed[0][1], "action": action, "lineage": allowed[0][0], "actor": actor, "org_wide": org_wide,
                "departments": sorted(deps), "workspaces": []}
    verdict = None
    for t in targets:
        verdict = delegation.decide(actor, action, t)
        if not verdict["allowed"]:
            break
    return {**verdict, "action": action, "lineage": targets[0], "actor": actor,
            "workspaces": sorted({t["workspace_id"] for t in targets if t["workspace_id"]}),
            "departments": sorted({t["department_id"] for t in targets if t["department_id"]})}


#: Lifecycle fields a delegated holder may change only as a department admin (the org admin never reaches this step).
_LIFECYCLE = {("PATCH", "/api/account/workspaces/{workspace_id}"): ("status", "department_admin",
                                                                   "status_change_needs_department_or_org_admin")}


def reads_body(hit: Optional[tuple]) -> bool:
    entry = route_action(hit)
    return bool(entry) and (entry[1] in (CREATE, BODY_WORKSPACE, CHANNEL_BODY) or tuple(hit) in _LIFECYCLE)


def field_refusal(hit: tuple, verdict: dict, body: Optional[bytes]) -> Optional[str]:
    """The reason to refuse an allowed delegated request that changes a lifecycle field (workspace `status`) without
    holding it as a department admin; None otherwise."""
    rule = _LIFECYCLE.get(tuple(hit))
    if rule is None or verdict.get("held_as") == rule[1]:
        return None
    try:
        data = json.loads(body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return None  # the handler answers 400 for an unreadable body
    return rule[2] if isinstance(data, dict) and rule[0] in data else None


def audit_detail(v: dict) -> str:
    lin = v.get("lineage") or {}
    scope = next((f"{k}={lin[k]}" for k in ("application_id", "workspace_id", "department_id") if lin.get(k)),
                 f"org_id={lin.get('org_id', '')}")
    return f"action={v.get('action')} delegated_role={v.get('held_as') or ''} scope={scope}"[:1000]


def resource_of(v: dict) -> str:
    lin = v.get("lineage") or {}
    return next((lin[k] for k in ("application_id", "workspace_id", "department_id") if lin.get(k)),
                lin.get("org_id") or ORG)[:255]


def audit_resources_of_workspaces(conn: Any, workspaces: list, departments: Optional[list] = None) -> list:
    """The audit `resource_id`s of a view level's set (X-CC-Level, department or workspace): its workspaces, their
    applications and (a department level) the departments themselves. Same row rule as `audit_resources`."""
    ws = [str(w) for w in workspaces]
    apps = [r[0] for r in conn.execute("SELECT application_id FROM cc_applications WHERE workspace_id = ANY(%s)",
                                       (ws,)).fetchall()] if ws else []
    return sorted(set(departments or []) | set(ws) | set(apps))


def audit_resources(conn: Any, departments: list) -> list:
    """The audit `resource_id`s a department auditor may read: its departments, their workspaces and those
    workspaces' applications."""
    if not departments:
        return []
    ws = [r[0] for r in conn.execute("SELECT workspace_id FROM cc_workspace_departments WHERE department_id = ANY(%s)",
                                     (list(departments),)).fetchall()]
    apps = [r[0] for r in conn.execute("SELECT application_id FROM cc_applications WHERE workspace_id = ANY(%s)",
                                       (ws,)).fetchall()] if ws else []
    return sorted(set(departments) | set(ws) | set(apps))
