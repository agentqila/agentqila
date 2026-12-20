"""Where the workspace hierarchy (organization > departments > workspaces, memberships, delegated administration) is on.

A shared install always has it. A local install (one organization, local password accounts, loopback only) has it
unless CC_LOCAL_WORKSPACES is off; the flag is resolved once, by Rust (cc-catalog `mode` op, see
`catalog.resolve_capabilities`), into `app.state.workspace_ui`. Python only reads it, through the helpers below, so no
route repeats `mode() != "shared"` for what is really "is the hierarchy on".

Not on in local mode, whatever the flag: identity providers (SSO, SCIM, OAuth, SAML, workload identity, break-glass),
connectors, gateways, the data plane and more than one organization. Those routes keep their own guard and give the
specific reason from `shared_only`."""
from __future__ import annotations

from typing import Any

#: Why a route stays shared-only in a local install: {code: reason}. The code is the `error` of the 404, the reason the
#: sentence the UI shows.
SHARED_ONLY_REASONS = {
    "single_user_install": "This install has one organization and local accounts; this needs a shared install.",
    "needs_identity_provider": "Single sign-on, SCIM, OAuth and workload identity need a shared install with an identity provider.",
    "needs_hosted_control_plane": "Connectors, gateways and the data plane need a shared install with a hosted control plane.",
    "workspaces_switched_off": "Workspaces, departments and delegations are switched off on this install (CC_LOCAL_WORKSPACES=off).",
    "needs_multiple_organizations": "More than one organization needs a shared install.",
}


def install_mode(app: Any) -> str:
    return getattr(app.state, "install_mode", "local")


def workspace_features(app: Any) -> bool:
    """Whether departments, workspaces, memberships and delegations are available: shared always, local unless
    CC_LOCAL_WORKSPACES=off."""
    return install_mode(app) == "shared" or bool(getattr(app.state, "workspace_ui", False))


def decision_mode(app: Any) -> str:
    """The install mode Rust decides workspace questions in. A local install with the hierarchy on asks the shared
    path (membership, workspace admin, delegation) with one organization; its catalog and namespace reads keep the
    local role ceiling (see scope.ScopeGuard)."""
    return "shared" if workspace_features(app) else install_mode(app)


def refusal(code: str = "single_user_install", detail: str = "") -> dict:
    """The body of a specific shared-only 404: `{"error": code, "reason": <sentence>}`."""
    return {"error": code, "reason": detail or SHARED_ONLY_REASONS.get(code, SHARED_ONLY_REASONS["single_user_install"])}


#: The error code of a route that is shared-only whatever the flag, and its reason code.
REASON_BY_ERROR = {
    "department_shared_mode_required": "workspaces_switched_off",
    "delegation_shared_mode_required": "workspaces_switched_off",
    "access_reviews_shared_mode_required": "workspaces_switched_off",
    "gateway_shared_only": "needs_hosted_control_plane",
    "mcp_gateway_shared_only": "needs_hosted_control_plane",
    "a2a_gateway_shared_only": "needs_hosted_control_plane",
    "runtime_shared_only": "needs_hosted_control_plane",
    "applications_need_shared_mode": "single_user_install",
    "projects_need_shared_mode": "single_user_install",
    "context_budgets_shared_only": "needs_hosted_control_plane",
    "responses_policy_shared_only": "needs_hosted_control_plane",
    "quotas_shared_only": "needs_hosted_control_plane",
}


def shared_only(code: str, legacy_error: str = "not found"):
    """The 404 of a route that needs a shared install: the legacy `error` text (callers and tests read it), plus the
    specific `code` and `reason` the UI shows instead of a blanket "available in shared mode"."""
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=404, content={"error": legacy_error, "code": code, "reason": refusal(code)["reason"]})
