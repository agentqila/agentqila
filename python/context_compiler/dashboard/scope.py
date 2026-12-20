"""Scoped reads in shared mode: which workspace and namespaces a request may see, decided by cc-catalog (Rust).

Every route has a scope class in ROUTE_SCOPES, keyed like ROUTE_PERMISSIONS by (METHOD, path template). The
workspace of a data route comes from the X-CC-Workspace header (default ws_default; a malformed value is an unknown
workspace); a workspace resource names it in the path (`{workspace_id}`).

- `global`: no team data (pages, sign-in, the push endpoint, versions, the catalog context).
- `runs_list`: GET /api/runs; the handler keeps the runs attributed to the workspace (a run with no attribution is in
  ws_default) whose namespace the principal may read in it (`ws_visible(read)` within X-CC-Scope, default the whole
  workspace). A non-member, an unknown workspace or an invisible selection gives an empty list, never an error that
  would tell them apart.
- `run`: a route under /api/runs/{run_id}; the run's workspace (its own, else its nearest attributed ancestor's, else
  ws_default) must be the request's workspace and `ws_decide` must allow the route's privilege on the run's
  namespace, or the answer is 404 "run not found", the same as a run that does not exist.
- `workspace`: Overview and Guard; the handler filters by the same run set as `runs_list`. Parts with no run key are
  left out for anyone without an org-wide view and named in `"org_only"`.
- `ws_member`: member of the workspace in the path (or org admin), else 404 `workspace_not_found`.
  An org admin is the default organization's: a workspace of another organization is not found for it (every class
  that names a workspace, the stream and the workspace list; `other_org_workspaces`) unless it is a named member.
- `ws_manage`: `ws_admin` of the workspace in the path; a non-member gets 404 `workspace_not_found`, a member who is
  not an admin 403 `ws_admin_required`.
- `stream`: GET /api/events (the live stream). The handler subscribes with the workspaces the principal works in
  (`stream_access`: members, through a group, or as an org admin) and whether it is org-wide; each event goes only to
  the subscribers of its workspace, and an unattributed event (no run, an unknown run, no workspace) only to org-wide
  subscribers of the default org. Membership changes re-resolve the set before the next delivery; an unresolvable set
  receives nothing (SSEManager in server.py).
- `account`: the Account console: org admins only, else 403 `account_only`.
- `catalog`: the catalog routes decide per node themselves (catalog_api.py), with the same snapshot cache; inside a
  workspace they show only the catalogs bound to it.
- `org`: everything else, including any route not listed (deny by default): in shared mode only a principal who may
  do the route's privilege on the whole organization (the admin role, or an org-level grant) gets through; others
  get 403 `org_wide_view`.
- `install`: what the installation has once (provider keys, instance settings, debug mode): decided like `org`, and
  when the installation holds more than one organization only an install administrator (CC_INSTALL_ADMINS, default
  the bootstrap `admin` account) gets through; another org admin gets 403 `install_admin_required`. With one
  organization the org admin is the install admin.

Local mode (the default on loopback) changes nothing else: every other class passes, and the Runs list is not
filtered. The `account` class needs the admin role there too (403 `account_only`). With CC_LOCAL_WORKSPACES off, a
workspace other than ws_default is refused (404), since that install has no other, and `ws_manage` needs the admin
role (403 `ws_admin_required`), since it has no workspace admins. With it on (the default), the classes that name a
workspace (`runs_list`, `run`, `workspace`, `ws_member`, `ws_manage`) are decided on the shared path with one
organization: the dashboard admin role is the org admin and reaches every workspace, another account needs a
membership (404 `workspace_not_found` otherwise), `ws_manage` needs a workspace admin (403 `ws_admin_required`); the
data an allowed account reads is still the local role ceiling's (no namespace filter: workspaces organize here, they
do not isolate; per-workspace data is phase L3). The route's permission
(ROUTE_PERMISSIONS, checked first by access.AccessControl) stays the ceiling: a scope never widens it. Any failure
(no database, unreadable hierarchy, engine error) is a denial."""
from __future__ import annotations

import logging
import os
import re
import unicodedata
from contextvars import ContextVar
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Match

from context_compiler import catalog
from context_compiler.dashboard import permissions
from context_compiler.dashboard.access import PUBLIC, RUNTIME, WS_FORBIDDEN, permission_for, route_for

logger = logging.getLogger("context_compiler.dashboard.scope")

SCOPE_HEADER = "x-cc-scope"
WORKSPACE_HEADER = "x-cc-workspace"
WS_DEFAULT = "ws_default"
GLOBAL, RUNS_LIST, RUN, CATALOG, ORG = "global", "runs_list", "run", "catalog", "org"
#: GET /api/runs/compare?a=&b=: the `run` rule applied to BOTH ids; either one missing, foreign or hidden is one "run not found".
RUN_PAIR = "run_pair"
WORKSPACE, WS_MEMBER, WS_MANAGE, ACCOUNT = "workspace", "ws_member", "ws_manage", "account"
STREAM = "stream"
#: What the installation has once (provider keys, instance settings, debug mode): `org`, and with more than one
#: organization in shared mode only an install administrator (`is_install_admin`); 403 `install_admin_required`.
INSTALL = "install"
#: Comma-separated account names (the token `sub`) of the install administrators; unset: the bootstrap `admin` account.
INSTALL_ADMINS_ENV = "CC_INSTALL_ADMINS"
BOOTSTRAP_ADMIN = "admin"
INSTALL_ADMIN_DETAIL = "this covers the whole installation; ask an install administrator"
_RUN_ROUTES = ("", "/requests", "/context", "/quality", "/timeline", "/flight-recorder", "/warnings", "/warnings/{component}", "/health", "/time-use",
               "/agents", "/tool-graph", "/advisor", "/guard", "/handoffs", "/lineage", "/eta", "/delegation", "/plan", "/execution",
               "/tool-calls/{span_id}", "/trace-view", "/signals", "/incidents", "/injection", "/actions")
#: Classes that read the workspace from the X-CC-Workspace header / from the `workspace_id` path parameter.
_HEADER_CLASSES = (RUNS_LIST, RUN, RUN_PAIR, WORKSPACE)
_PATH_CLASSES = (WS_MEMBER, WS_MANAGE)

ROUTE_SCOPES: dict[tuple[str, str], str] = {
    ('GET', '/api/account/departments'): ACCOUNT,
    # delegated administration (D-E1): no team data by class; the handler decides by delegated scope (Rust)
    ('GET', '/api/account/me/scopes'): GLOBAL,
    # access review campaigns (access plan E): no team data by class; the handler decides by owner scope (Rust)
    **{route: GLOBAL for route in (
        ('GET', '/api/account/access-reviews'), ('POST', '/api/account/access-reviews'),
        ('GET', '/api/account/access-reviews/{review_id}'),
        ('PUT', '/api/account/access-reviews/{review_id}/items/{item_id}'),
        ('POST', '/api/account/access-reviews/{review_id}/close'),
        ('POST', '/api/account/access-reviews/{review_id}/apply'))},
    # compliance frameworks (2026-11-23): no team data by class; the handler decides by scope (org admin, or the scope's own admin)
    **{route: GLOBAL for route in (
        ('GET', '/api/compliance/frameworks'), ('POST', '/api/compliance/frameworks'),
        ('GET', '/api/compliance/scan'), ('POST', '/api/compliance/scan'),
        ('POST', '/api/compliance/attest'), ('GET', '/api/compliance/report'),
        ('GET', '/api/posture/agentic'), ('POST', '/api/posture/agentic/attest'))},
    ('GET', '/api/account/delegations'): GLOBAL,
    ('POST', '/api/account/delegations'): GLOBAL,
    ('DELETE', '/api/account/delegations/{delegation_id}'): GLOBAL,
    ('GET', '/api/account/departments/{department_id}/delegations'): GLOBAL,
    ('POST', '/api/account/departments/{department_id}/delegations'): GLOBAL,
    ('DELETE', '/api/account/departments/{department_id}/delegations/{delegation_id}'): GLOBAL,
    ('GET', '/api/account/departments/{department_id}/policy'): ACCOUNT,
    ('PUT', '/api/account/departments/{department_id}/policy'): ACCOUNT,
    ('GET', '/api/account/workspaces/{workspace_id}/department-preview/{department_id}'): ACCOUNT,
    ('POST', '/api/account/departments'): ACCOUNT,
    ('GET', '/api/account/sample-org'): ACCOUNT,
    ('POST', '/api/account/sample-org'): ACCOUNT,
    ('DELETE', '/api/account/sample-org'): ACCOUNT,
    ('GET', '/api/account/split-by-client'): ACCOUNT,
    ('POST', '/api/account/split-by-client'): ACCOUNT,
    ('POST', '/api/account/split-by-client/undo'): ACCOUNT,
    ('PATCH', '/api/account/departments/{department_id}'): ACCOUNT,
    ('PUT', '/api/account/workspaces/{workspace_id}/department'): ACCOUNT,
    ('POST', '/api/account/onboarding/workspace'): ACCOUNT,
    ('POST', '/api/account/workspaces/{workspace_id}/applications/{application_id}/runs-access'): ACCOUNT,
    ('GET', '/api/w/{workspace_id}/department'): WS_MEMBER,
    **{route: WORKSPACE for route in (
        ("GET", "/api/assurance/{kind}"),
        ("GET", "/api/assurance/{kind}/{object_id}"),
        ("POST", "/api/assurance/registry/{kind}"),
        ("POST", "/api/assurance/registry/{kind}/{object_id}/{action}"),
        ("POST", "/api/assurance/replay/{workflow_id}/{version_id}"),
        ("POST", "/api/assurance/rollouts"),
        ("POST", "/api/assurance/peers"),
        ("POST", "/api/assurance/peers/{object_id}/proof"),
        ("POST", "/api/assurance/peers/{object_id}/{action}"),
        ("POST", "/api/assurance/rollouts/{object_id}/{action}"),
        ("POST", "/api/assurance/receipts/{kind}/{object_id}"))},
    ("GET", "/"): GLOBAL,
    ("GET", "/{path:path}"): GLOBAL,
    ("POST", "/api/auth/login"): GLOBAL,
    ("POST", "/api/auth/signin-link"): GLOBAL,
    ("GET", "/auth/signin-link"): GLOBAL,
    ("POST", "/api/auth/logout"): GLOBAL,
    # OIDC single sign-on (oidc_api.py): they authenticate themselves; local mode answers 404
    ("GET", "/auth/oidc/start"): GLOBAL,
    ("GET", "/auth/oidc/callback"): GLOBAL,
    ("POST", "/api/auth/oidc/exchange"): GLOBAL,
    ("GET", "/api/auth/sso"): GLOBAL,
    # SCIM 2.0 (scim_api.py): the SCIM bearer token is checked by the handlers themselves; local mode answers 404
    ("GET", "/scim/v2/Users"): GLOBAL,
    ("POST", "/scim/v2/Users"): GLOBAL,
    ("GET", "/scim/v2/Users/{user_id}"): GLOBAL,
    ("PUT", "/scim/v2/Users/{user_id}"): GLOBAL,
    ("PATCH", "/scim/v2/Users/{user_id}"): GLOBAL,
    ("DELETE", "/scim/v2/Users/{user_id}"): GLOBAL,
    ("GET", "/scim/v2/Groups"): GLOBAL,
    ("POST", "/scim/v2/Groups"): GLOBAL,
    ("GET", "/scim/v2/Groups/{group_id}"): GLOBAL,
    ("PUT", "/scim/v2/Groups/{group_id}"): GLOBAL,
    ("PATCH", "/scim/v2/Groups/{group_id}"): GLOBAL,
    ("DELETE", "/scim/v2/Groups/{group_id}"): GLOBAL,
    ("GET", "/scim/v2/ServiceProviderConfig"): GLOBAL,
    ("GET", "/scim/v2/ResourceTypes"): GLOBAL,
    ("GET", "/scim/v2/Schemas"): GLOBAL,
    # OAuth token endpoint (oauth_api.py): the client authenticates itself; local mode answers 404
    ("POST", "/oauth/token"): GLOBAL,
    ("POST", "/oauth/device"): GLOBAL,
    ("POST", "/api/oauth/device/approve"): GLOBAL,
    # Embedded SDK control plane (runtime_api.py, EM29): workspace-scoped, but the workspace is decided by the handler
    # from the AQ token (and X-CC-User-Token), never from X-CC-Workspace; no dashboard principal reaches them, so this
    # guard passes them through (access.RUNTIME)
    **{k: WORKSPACE for k in (
        ('POST', '/api/runtime/agents/heartbeat'), ('POST', '/api/runtime/application/proposals'), ('POST', '/api/runtime/agent/proposals'),
        ("POST", "/api/runtime/application/evaluate"), ("GET", "/api/runtime/application"), ("GET", "/api/runtime/skills"), ("GET", "/api/runtime/keys"), ("GET", "/api/runtime/policy"), ("GET", "/api/runtime/epoch"),
        ("POST", "/api/runtime/lease"), ("POST", "/api/runtime/records"), ("POST", "/api/runtime/evaluations"),
        ("POST", "/api/runtime/managed/bedrock/tool-check"), ("POST", "/api/runtime/managed/bedrock/traces"),
        ("POST", "/v1/traces"), ("POST", "/api/otlp/v1/traces"), ("POST", "/api/otlp/v1/steps"))},
    # Identity administration (identity_admin_api.py): org admins; local mode answers 404
    **{k: ACCOUNT for k in (
        ("GET", "/api/account/identity/service-principals"), ("POST", "/api/account/identity/service-principals"),
        ("DELETE", "/api/account/identity/service-principals/{client_id}"),
        ("PUT", "/api/account/identity/service-principals/{principal_id}/owner"),
        ("GET", "/api/account/identity/settings"), ("PUT", "/api/account/identity/settings"),
        ("GET", "/api/account/identity/group-mappings"),
        ("PUT", "/api/account/identity/group-mappings/{group_id}/{workspace_id}"),
        ("DELETE", "/api/account/identity/group-mappings/{group_id}/{workspace_id}"),
        ("GET", "/api/account/identity/role-mappings"), ("PUT", "/api/account/identity/role-mappings/{group_id}"),
        ("DELETE", "/api/account/identity/role-mappings/{group_id}"), ("POST", "/api/account/identity/scim-token"),
        ("GET", "/api/account/identity/break-glass"), ("PUT", "/api/account/identity/break-glass/{username}"),
        ("DELETE", "/api/account/identity/break-glass/{username}"),
        ("GET", "/api/account/identity/auto/config"), ("PUT", "/api/account/identity/auto/config"),
        ("POST", "/api/account/identity/auto/test"), ("GET", "/api/account/identity/auto/groups"),
        ("POST", "/api/account/identity/auto/preview"), ("POST", "/api/account/identity/auto/apply"),
        ("GET", "/api/account/identity/auto/runs"))},
    # Automatic identity mappings: the handler decides (org admin, or a department admin inside their department)
    **{k: GLOBAL for k in (
        ("GET", "/api/account/identity/auto/mappings"), ("POST", "/api/account/identity/auto/mappings"),
        ("DELETE", "/api/account/identity/auto/mappings/{mapping_id}"))},
    # Connectors (connector_api.py, C3 R3 Databricks mirror): org admins; local mode answers 404
    **{k: ACCOUNT for k in (
        ("GET", "/api/account/connectors"), ("POST", "/api/account/connectors"),
        ("GET", "/api/account/connectors/{connector_id}"), ("PATCH", "/api/account/connectors/{connector_id}"),
        ("DELETE", "/api/account/connectors/{connector_id}"),
        ("POST", "/api/account/connectors/{connector_id}/sync"),
        ("GET", "/api/account/connectors/{connector_id}/runs"),
        ("GET", "/api/account/connectors/{connector_id}/unmatched"))},
    # CapMesh registry (capmesh_api.py): org admins; the department view also admits that department's administrator
    # through delegated_access (delegated.department.view); local mode answers 404
    **{k: ACCOUNT for k in (
        ("GET", "/api/account/capmesh"),
        ("PUT", "/api/account/capmesh"),
        ("POST", "/api/account/capmesh/sync"),
        ("GET", "/api/account/capmesh/status"),
        ("GET", "/api/account/capmesh/capabilities"),
        ("GET", "/api/account/capmesh/capabilities/{asset_id}/used-by"),
        ("GET", "/api/account/departments/{department_id}/capmesh/capabilities"))},
    ("GET", "/api/auth/me"): GLOBAL,
    **{k: GLOBAL for k in (
        ("GET", "/api/profile"), ("PATCH", "/api/profile"), ("POST", "/api/profile/password"),
        ("GET", "/api/profile/api-keys"), ("POST", "/api/profile/api-keys"), ("DELETE", "/api/profile/api-keys/{key_id}"),
        ("POST", "/api/profile/sessions/end-others"))},
    # MFA for local password accounts (mfa_api.py, F-12)
    **{k: GLOBAL for k in (
        ("POST", "/api/auth/mfa/enrol"), ("POST", "/api/auth/mfa/confirm"), ("GET", "/api/auth/mfa"))},
    # the install-wide MFA requirement (and the enrolled usernames of every org): install admin
    ("GET", "/api/auth/mfa-policy"): INSTALL, ("PUT", "/api/auth/mfa-policy"): INSTALL,
    # an admin resets another account's MFA: user administration, org-wide like /api/auth/users (and the install-admin
    # facts its handler needs in shared mode come from that decision)
    ("POST", "/api/auth/users/{username}/mfa-reset"): ORG,
    # SAML 2.0 single sign-on (saml_api.py): they authenticate themselves; local mode answers 404
    **{k: GLOBAL for k in (
        ("GET", "/auth/saml/start"), ("POST", "/auth/saml/acs"), ("GET", "/auth/saml/metadata"),
        ("GET", "/api/auth/saml"))},
    # Identity administration, C3 hardening (saml_api.py, workload_api.py): org admins; local mode answers 404
    **{k: ACCOUNT for k in (
        ("GET", "/api/account/identity/saml"), ("PUT", "/api/account/identity/saml"),
        ("POST", "/api/account/identity/saml/metadata"),
        ("GET", "/api/account/identity/sso-policy"), ("PUT", "/api/account/identity/sso-policy"),
        ("GET", "/api/account/identity/workload-mappings"), ("POST", "/api/account/identity/workload-mappings"),
        ("DELETE", "/api/account/identity/workload-mappings/{mapping_id}"))},
    ("POST", "/api/push"): GLOBAL,
    ("POST", "/api/client-tool-events"): GLOBAL,  # the push token has no workspace: rows land in ws_default
    ("GET", "/api/platform/status"): GLOBAL,  # install-wide facts as booleans and ages; the same answer in every workspace
    ("GET", "/api/version"): GLOBAL,
    ("GET", "/api/debug/setup"): GLOBAL,
    ("PUT", "/api/debug/setup/switch"): INSTALL,  # install-wide debug mode: an install admin once there are two orgs
    ("GET", "/api/health"): GLOBAL,
    ("GET", "/api/live"): GLOBAL,
    ("GET", "/api/ready"): GLOBAL,
    ("GET", "/api/catalog/context"): GLOBAL,
    ("PUT", "/api/account/org-name"): ACCOUNT,  # org admins; the handler also checks the role
    ("GET", "/api/account/org-tree"): GLOBAL,  # about the caller alone; the Rust org_tree decides which nodes they see
    ("GET", "/api/account/scope-prefs"): GLOBAL, ("PUT", "/api/account/scope-prefs"): GLOBAL,  # the caller's own sidebar preferences
    ("GET", "/api/me/view-scopes"): GLOBAL,
    ("GET", "/api/me/view-as"): GLOBAL,
    ("POST", "/api/me/view-as"): GLOBAL,
    ("DELETE", "/api/me/view-as"): GLOBAL,
    ("GET", "/api/me/view"): GLOBAL,
    ("GET", "/api/runs"): RUNS_LIST,
    ("GET", "/api/runs/stale"): RUNS_LIST,  # root runs of the workspace run set, like the Runs list
    ("GET", "/api/runs/running"): RUNS_LIST,  # root runs of the workspace run set, like the quiet-run list
    ("GET", "/api/runs/{run_id}/interventions"): RUN,  # the run's interventions (ops O5)
    ("POST", "/api/runs/{run_id}/interventions"): RUN,
    ("GET", "/api/runs/{run_id}/controls"): RUN,
    ("GET", "/api/runs/ops"): RUNS_LIST,  # run states of the workspace run set (cc-runstate), like Running now
    ("GET", "/api/runs/heatmap"): RUNS_LIST,
    **{("GET", "/api/runs/{run_id}" + tail): RUN for tail in _RUN_ROUTES},
    ("GET", "/api/runs/compare"): RUN_PAIR,  # two runs side by side: each id is decided like a run route's
    ("GET", "/api/events"): STREAM,
    ("GET", "/api/overview"): WORKSPACE,
    # widget dashboards (widgets_api.py): the request's workspace (X-CC-Workspace); the query reuses the Overview's run set
    **{route: WORKSPACE for route in (
        ("GET", "/api/dashboards/schema"),
        ("GET", "/api/dashboards"),
        ("GET", "/api/dashboards/{dashboard_id}"),
        ("GET", "/api/dashboards/{dashboard_id}/export"),
        ("POST", "/api/dashboards"),
        ("PUT", "/api/dashboards/{dashboard_id}"),
        ("DELETE", "/api/dashboards/{dashboard_id}"),
        ("POST", "/api/dashboards/{dashboard_id}/default"),
        ("POST", "/api/dashboards/{dashboard_id}/adopt-original"),
        ("POST", "/api/dashboards/{dashboard_id}/my-copy"),
        ("POST", "/api/dashboards/import"),
        ("POST", "/api/widgets/query"),
        ("POST", "/api/widgets/query.csv"))},
    **{route: WORKSPACE for route in (  # enforcement coverage: the caller's workspace (the page shows its applications)
        ("GET", "/api/governance/coverage"),
        ("GET", "/api/governance/coverage/targets"),
        ("GET", "/api/governance/coverage/{application}"),
        ("PUT", "/api/governance/coverage/targets"))},
    # invoice reconciliation (reconcile_api.py): an invoice is the organization's, so org admins only
    **{k: ACCOUNT for k in (
        ("GET", "/api/account/reconcile/schema"), ("GET", "/api/account/reconcile/imports"),
        ("POST", "/api/account/reconcile/imports"), ("GET", "/api/account/reconcile/imports/{import_id}"))},
    **{route: WORKSPACE for route in (
        ("GET", "/api/models/schema"),
        ("GET", "/api/models/connections"),
        ("GET", "/api/models/connections/{connection_id}"),
        ("GET", "/api/models/bindings"),
        ("POST", "/api/models/bindings/check"),
        ("GET", "/api/models/roles/{role}/explain"),
        ("POST", "/api/models/slm-worth-it"),
        ("POST", "/api/models/cost-estimate"),
        ("POST", "/api/models/connections"),
        ("PATCH", "/api/models/connections/{connection_id}"),
        ("DELETE", "/api/models/connections/{connection_id}"),
        ("POST", "/api/models/connections/{connection_id}/test"),
        ("POST", "/api/models/connections/{connection_id}/discover"),
        ("POST", "/api/models/discover-local"),
        ("PUT", "/api/models/bindings/{role}"),
        ("DELETE", "/api/models/bindings/{role}"),
    )},  # model connections and role bindings (models_api.py)
    **{route: WORKSPACE for route in (
        ("GET", "/api/judges/schema"),
        ("GET", "/api/judges"),
        ("GET", "/api/judges/{judge_id}"),
        ("GET", "/api/judges/{judge_id}/calibration"),
        ("GET", "/api/judge-rules"),
        ("GET", "/api/judge-rules/{rule_id}"),
        ("POST", "/api/judge-rules/preview"),
        ("GET", "/api/judge-collections"),
        ("GET", "/api/judge-collections/{collection_id}"),
        ("GET", "/api/judge-executions"),
        ("GET", "/api/judge-spend"),
        ("GET", "/api/judge-policy"),
        ("PUT", "/api/judge-policy"),
        ("GET", "/api/judge-test-sets"),
        ("GET", "/api/judge-test-sets/{set_id}"),
        ("POST", "/api/judge-test-sets"),
        ("DELETE", "/api/judge-test-sets/{set_id}"),
        ("GET", "/api/judge-disagreement"),
        ("GET", "/api/judge-breaches"),
        ("POST", "/api/judge-import"),
        ("GET", "/api/judges/{judge_id}/history"),
        ("GET", "/api/judges/{judge_id}/diff"),
        ("GET", "/api/judges/{judge_id}/report"),
        ("GET", "/api/judges/{judge_id}/export"),
        ("GET", "/api/judges/{judge_id}/versions/{version}/forecast"),
        ("POST", "/api/judges/{judge_id}/versions/{version}/dry-run"),
        ("POST", "/api/judges/{judge_id}/versions/{version}/submit"),
        ("POST", "/api/judges/{judge_id}/versions/{version}/withdraw"),
        ("POST", "/api/judges/{judge_id}/versions/{version}/activate"),
        ("POST", "/api/judges/{judge_id}/versions/{version}/approve"),
        ("POST", "/api/judges/{judge_id}/versions/{version}/retire"),
        ("POST", "/api/judges/{judge_id}/versions/{version}/rollback"),
        ("POST", "/api/judges"),
        ("PATCH", "/api/judges/{judge_id}"),
        ("POST", "/api/judges/{judge_id}/versions"),
        ("PATCH", "/api/judges/{judge_id}/versions/{version}"),
        ("POST", "/api/judges/{judge_id}/versions/{version}/publish"),
        ("POST", "/api/judges/{judge_id}/fork"),
        ("POST", "/api/judges/{judge_id}/versions/{version}/test"),
        ("POST", "/api/judge-rules"),
        ("PATCH", "/api/judge-rules/{rule_id}"),
        ("DELETE", "/api/judge-rules/{rule_id}"),
        ("POST", "/api/judge-rules/{rule_id}/{action}"),
        ("POST", "/api/judge-collections"),
        ("POST", "/api/judge-collections/{collection_id}/versions"),
        ("PATCH", "/api/judge-collections/{collection_id}/versions/{version}"),
        ("POST", "/api/judge-collections/{collection_id}/versions/{version}/publish"),
        ("POST", "/api/judge-collections/{collection_id}/apply"),
        ("POST", "/api/judge-executions/{execution_id}/retry"),
    )},
    **{k: ORG for k in (("GET", "/api/connectors/schema"), ("GET", "/api/connectors"), ("POST", "/api/connectors"),
                        ("GET", "/api/connectors/{connector_id}"), ("PATCH", "/api/connectors/{connector_id}"),
                        ("DELETE", "/api/connectors/{connector_id}"), ("POST", "/api/connectors/{connector_id}/enable"),
                        ("POST", "/api/connectors/{connector_id}/disable"), ("POST", "/api/connectors/{connector_id}/test"),
                        ("POST", "/api/connectors/from-preset"), ("POST", "/api/connectors/{connector_id}/backfill"),
                        ("GET", "/api/connectors/{connector_id}/dead-letters"), ("GET", "/api/connectors/status"), ("POST", "/api/connectors/draft-test"),
                        ("DELETE", "/api/connectors/{connector_id}/dead-letters"), ("POST", "/api/connectors/{connector_id}/dead-letters/retry"),
                        ("GET", "/api/connectors/{connector_id}/pull-runs"), ("POST", "/api/connectors/{connector_id}/pull-now"))},  # connector instances: org-wide, admin config
    ("GET", "/api/alerts/stuck"): WORKSPACE,  # episodes carry their root run's workspace
    ("GET", "/api/alerts/stuck/settings"): WORKSPACE,
    ("PUT", "/api/alerts/stuck/settings"): WORKSPACE,  # a workspace's own override
    **{k: INSTALL for k in (("GET", "/api/connect/provider-keys"), ("PUT", "/api/connect/provider-keys/{family}"),
                            ("DELETE", "/api/connect/provider-keys/{family}"),
                            ("POST", "/api/connect/provider-keys/check"))},  # the installation's provider keys and replicas: install admin
    **{k: INSTALL for k in (("GET", "/api/settings/instance"), ("GET", "/api/settings/story"), ("GET", "/api/settings/presets"), ("PUT", "/api/settings/instance/{name}"),
                            ("DELETE", "/api/settings/instance/{name}"))},  # instance settings (one value per installation): install admin
    **{k: INSTALL for k in (("GET", "/api/setup/mode"), ("PUT", "/api/setup/mode"), ("GET", "/api/setup/preset"), ("POST", "/api/setup/preset"),
                            ("GET", "/api/setup/adopters"), ("GET", "/api/setup/export"))},  # admin Setup screen: instance settings, install admin
    ("GET", "/api/switchboard"): INSTALL,  # install-wide switch states, joined to the instance settings: install admin
    ("GET", "/api/settings/readiness"): WORKSPACE,
    ("GET", "/api/settings/evaluation"): WORKSPACE,
    ("PUT", "/api/settings/evaluation"): WORKSPACE,  # a workspace's own judging switch
    **{k: WORKSPACE for k in (("GET", "/api/settings/evaluation/quality"), ("PUT", "/api/settings/evaluation/quality"),
                              ("GET", "/api/eval/trends"), ("GET", "/api/eval/drift"))},  # online quality (eval v2 E5)
    **{k: WORKSPACE for k in (("GET", "/api/settings/evaluation/coverage"), ("PUT", "/api/settings/evaluation/coverage"),
                              ("GET", "/api/eval/pipeline/status"), ("POST", "/api/eval/pipeline/retry"), ("GET", "/api/eval/jobs"), ("GET", "/api/eval/low-scoring-runs"))},  # async evaluation pipeline (E8)
    ("PUT", "/api/settings/readiness"): WORKSPACE,  # a workspace's own readiness override
    ("GET", "/api/settings/protection"): WORKSPACE,
    ("GET", "/api/anomaly/ladder"): WORKSPACE,
    ("PUT", "/api/anomaly/ladder"): WORKSPACE,  # a workspace's own response ladder override
    ("PUT", "/api/anomaly/ladder/org"): WORKSPACE,  # the organization's ladder, written from a workspace; the handler needs an org admin
    ("PUT", "/api/settings/protection"): WORKSPACE,  # a workspace's own protection overrides
    ("GET", "/api/telemetry/schema"): WORKSPACE,  # a workspace's own telemetry schema profile
    ("PUT", "/api/telemetry/schema"): WORKSPACE,
    ("GET", "/api/telemetry/schema/options"): WORKSPACE,
    ("POST", "/api/telemetry/schema/preview"): WORKSPACE,
    ("GET", "/api/telemetry/schema/preset/{name}"): WORKSPACE,
    ("POST", "/api/privacy/reident"): WORKSPACE, ("GET", "/api/privacy/reident"): WORKSPACE,  # custody (S5b)
    ("POST", "/api/privacy/reident/{request_id}/approve"): WORKSPACE,
    ("POST", "/api/privacy/reident/{request_id}/release"): WORKSPACE,
    ("GET", "/api/telemetry/schema/me"): WORKSPACE,  # the caller's own rules in the workspace
    ("PUT", "/api/telemetry/schema/me"): WORKSPACE,
    ("GET", "/api/eta/live"): WORKSPACE,  # run ETA of the workspace's live runs (run_eta.py)
    ("GET", "/api/series"): WORKSPACE,
    ("GET", "/api/time-use/daily"): WORKSPACE,  # filtered by the workspace run set, like /api/series
    ("GET", "/api/clients"): WORKSPACE,  # counts the workspace run set
    ("GET", "/api/delegation/summary"): WORKSPACE,  # root runs of the workspace run set, like /api/time-use/daily
    ("GET", "/api/models/summary"): WORKSPACE,  # the workspace run set, like /api/llm-usage (no-run calls out in shared mode)
    ("GET", "/api/models/{model:path}/series"): WORKSPACE,
    ("GET", "/api/prompt-effectiveness"): WORKSPACE,  # root runs of the workspace run set, like the delegation summary
    # Connect page (connect_api.py): about the request's workspace; the check is content-free
    ("GET", "/api/path-split"): WORKSPACE,
    ("GET", "/api/sources"): WORKSPACE,  # the workspace's hosts, placement and requests; the proxy facts are install-wide
    # anomaly detector and incidents (I-4): the detector watches install-wide aggregates, so its incidents are the organisation's
    **{k: ORG for k in (
        ("GET", "/api/incidents"), ("GET", "/api/incidents/summary"), ("GET", "/api/incidents/{incident_id}"),
        ("POST", "/api/incidents/{incident_id}/acknowledge"), ("POST", "/api/incidents/{incident_id}/resolve"),
        ("GET", "/api/anomaly/detections"), ("GET", "/api/anomaly/status"),
        ("GET", "/api/incidents/owners"), ("POST", "/api/incidents/{incident_id}/assign"),
        ("POST", "/api/incidents/{incident_id}/expect"), ("GET", "/api/incidents/{incident_id}/expect/preview"),
        ("GET", "/api/expectations"), ("POST", "/api/expectations/{expectation_id}/revoke"),
        ("POST", "/api/expectations/{expectation_id}/renew")
    )},
    # approvals queue (approvals_api.py): the handler asks registry_authz (Rust decide) per request scope itself
    **{k: CATALOG for k in (("GET", "/api/approvals"), ("GET", "/api/approvals/{request_id}"), ("POST", "/api/approvals/{request_id}/{action}"))},
    # findings workflow state (findings_api.py): rows of the request's workspace only; a non-member sees none
    **{k: WORKSPACE for k in (("GET", "/api/findings/state"), ("POST", "/api/findings/{key}/action"),
                              ("GET", "/api/findings/{key}/history"))},
    # Action Center (actions_api.py): the list is leveled (X-CC-Level) over the caller's run set; state rows are the workspace's
    **{k: WORKSPACE for k in (("GET", "/api/actions"), ("POST", "/api/actions/{key}/state"), ("POST", "/api/actions/{key}/preview"),
                              ("POST", "/api/actions/{key}/pilot"), ("POST", "/api/actions/{key}/promote"), ("POST", "/api/actions/{key}/apply"),
                              ("GET", "/api/actions/{key}/example-request"))},
    # client profiles and upstreams: one install-wide file each, holding upstream hosts and credential references
    # (env names, file paths) that every organization's traffic uses: install admin, reads included
    **{k: INSTALL for k in (("GET", "/api/connect/clients/config"), ("POST", "/api/connect/clients/validate"),
                            ("POST", "/api/connect/clients/match"), ("PUT", "/api/connect/clients/config"),
                            ("GET", "/api/connect/clients/versions"), ("POST", "/api/connect/clients/revert"))},
    **{k: INSTALL for k in (("GET", "/api/connect/upstreams/config"), ("POST", "/api/connect/upstreams/validate"),
                            ("PUT", "/api/connect/upstreams/config"), ("GET", "/api/connect/upstreams/versions"),
                            ("POST", "/api/connect/upstreams/revert"), ("POST", "/api/connect/upstreams/test"))},
    ("GET", "/api/connect/routing"): INSTALL,  # the install-wide client profiles joined to the upstreams
    **{k: WORKSPACE for k in (("GET", "/api/connect"),("GET", "/api/connect/last-seen"), ("POST", "/api/connect/test"))},
    ("POST", "/api/usage/page"): GLOBAL,  # counts of route patterns, no team data
    ("GET", "/api/usage/settings"): GLOBAL,
    ("PUT", "/api/usage/settings"): INSTALL,  # page-use recording for the whole installation
    ("GET", "/api/usage/pages"): INSTALL,  # page-use counts of every organization's people
    ("GET", "/api/features/map"): GLOBAL,  # static table
    ("GET", "/api/onboarding"): GLOBAL, ("POST", "/api/onboarding"): GLOBAL,  # the caller's own checklist
    ("GET", "/api/admin/flow"): GLOBAL,  # static table
    ("GET", "/api/system/map"): WORKSPACE,  # the caller's workspace in shared mode, the install in local mode
    ("GET", "/api/features/state"): WORKSPACE,  # resolved for the caller
    # feature switches, kill switches and overrides act on every organization: install admin (the control view too)
    # plan and switch stay `org`: a department admin switches a workspace through delegated access (delegated_access.ROUTES);
    # a switch that writes an instance setting needs an install admin, checked in the handler (feature_control_api)
    ("POST", "/api/features/plan"): ORG, ("POST", "/api/features/switch"): ORG,
    **{k: INSTALL for k in (("GET", "/api/features/control"), ("POST", "/api/features/kill"), ("POST", "/api/features/override"),
                            ("POST", "/api/features/overrides/clear"), ("GET", "/api/features/requests"),
                            ("POST", "/api/features/requests/{request_id}/approve"),
                            ("POST", "/api/features/requests/{request_id}/reject"),
                            ("POST", "/api/features/requests/{request_id}/cancel"))},
    ("GET", "/api/extensions/schema"): GLOBAL,
    # extensions are installed, enabled and killed for the whole installation: install admin
    **{k: INSTALL for k in (("GET", "/api/extensions"), ("GET", "/api/extensions/provides"), ("POST", "/api/extensions/validate"),
                            ("POST", "/api/extensions/install"), ("POST", "/api/extensions/{extension_id}/review"),
                            ("POST", "/api/extensions/{extension_id}/enable"), ("POST", "/api/extensions/{extension_id}/disable"),
                            ("POST", "/api/extensions/{extension_id}/remove"), ("POST", "/api/extensions/{extension_id}/kill"),
                            ("POST", "/api/extensions/{extension_id}/unkill"),
                            ("POST", "/api/extensions/requests/{state_id}/approve"),
                            ("POST", "/api/extensions/requests/{state_id}/reject"), ("GET", "/api/community/catalog"))},
    ("GET", "/api/capabilities/effective"): WORKSPACE,  # what is switched off for the caller's workspace
    ("GET", "/api/evaluation"): WORKSPACE,
    ("GET", "/api/reliability"): WORKSPACE,
    ("GET", "/api/compression-breakdown"): WORKSPACE,
    ("GET", "/api/compression-scope"): WORKSPACE,
    ("GET", "/api/compression/scope"): WORKSPACE,
    ("GET", "/api/compression/shadow"): WORKSPACE,
    ("GET", "/api/scope/summary"): WORKSPACE,
    ("GET", "/api/budget-scope"): WORKSPACE,
    ("GET", "/api/compliance-scope"): WORKSPACE,
    ("GET", "/api/scope/sessions"): WORKSPACE,
    ("GET", "/api/scope/runs-behind"): WORKSPACE,
    ("GET", "/api/scope/lineage"): WORKSPACE,
    ("GET", "/api/scope/pipeline-graph"): WORKSPACE,
    ("GET", "/api/scope/pipeline-fired"): WORKSPACE,
    ("GET", "/api/scope/runs"): WORKSPACE,
    ("GET", "/api/scope/tool-decisions"): WORKSPACE,
    ("GET", "/api/scope/attachments"): WORKSPACE,
    ("GET", "/api/guard/events"): WORKSPACE,
    ("GET", "/api/guard/summary"): WORKSPACE,
    ("GET", "/api/quality-monitor"): WORKSPACE,  # the workspace's own aggregates; the switch state is install-wide
    ("POST", "/api/quality-monitor/{feature}/reenable"): ORG,
    ("GET", "/api/cache-misses"): WORKSPACE,  # cache misses of the workspace's run set, like the Guard events
    ("GET", "/api/reports/pilot"): WORKSPACE,  # pilot value report: the workspace run set, like the Guard series
    ("GET", "/api/guard/series"): WORKSPACE,  # guard firings, tool decisions, findings and stops over time: the workspace run set
    ("GET", "/api/rules/activity"): WORKSPACE,  # per-rule firing buckets: the workspace run set, like the rule analytics
    ("GET", "/api/rules/analytics"): WORKSPACE,  # rule-firing analytics: the workspace run set, like the Guard events
    ("GET", "/api/catalog/tree"): CATALOG,
    ("GET", "/api/catalog/nodes/{node_id}"): CATALOG,
    ("GET", "/api/catalog/effective/{node_id}"): CATALOG,
    ("GET", "/api/catalog/assets/{asset_id}"): CATALOG,
    ("GET", "/api/catalog/assets/{asset_id}/effective-policy"): CATALOG,
    ("GET", "/api/catalog/health"): CATALOG,
    ("GET", "/api/catalog/registry"): CATALOG,
    ("GET", "/api/catalog/levels"): CATALOG,
    ("GET", "/api/catalog/rollup"): CATALOG,
    ("GET", "/api/catalog/policy-locks"): CATALOG,
    ("POST", "/api/policy/exceptions"): CATALOG,
    ("GET", "/api/policy/exceptions"): CATALOG,
    ("GET", "/api/catalog/search"): CATALOG,
    ("GET", "/api/catalog/nodes/{node_id}/grants"): CATALOG,
    ("GET", "/api/catalog/nodes/{node_id}/home"): CATALOG,
    ("GET", "/api/catalog/nodes/{node_id}/history"): CATALOG,
    ("GET", "/api/catalog/nodes/{node_id}/people"): CATALOG,
    ("GET", "/api/data-handled"): ORG,
    # compression-quality harness (quality_ab_api.py): platform data, org-wide; stored prompts and answers, spend
    **{k: ORG for k in (
        ("GET", "/api/quality-ab/runs"), ("POST", "/api/quality-ab/runs"), ("GET", "/api/quality-ab/runs/{run_id}"),
        ("GET", "/api/quality-ab/agreement"), ("GET", "/api/quality-ab/review-queue"), ("POST", "/api/quality-ab/labels"),
        ("POST", "/api/quality-ab/offline-run"), ("GET", "/api/quality-ab/options"), ("GET", "/api/quality-ab/budget"))},
    # outcome evaluation (eval_api.py): the workspace's own datasets, runs, scores and labels (store and RLS both scope)
    **{k: WORKSPACE for k in (
        ("GET", "/api/eval/overview"), ("GET", "/api/eval/datasets"), ("GET", "/api/eval/datasets/{name}/versions"), ("POST", "/api/eval/datasets/import"),
        ("POST", "/api/eval/datasets/{name}/items/from-trace"), ("GET", "/api/eval/runs"), ("GET", "/api/eval/runs/{run_id}"),
        ("GET", "/api/eval/compare"), ("GET", "/api/eval/production"), ("GET", "/api/eval/calibration"),
        ("GET", "/api/eval/labels"), ("POST", "/api/eval/labels"), ("GET", "/api/eval/agentic-summary"), ("POST", "/api/eval/judge/test"),
        ("GET", "/api/eval/baseline"), ("PUT", "/api/eval/baseline"), ("POST", "/api/eval/gate"),
        ("POST", "/api/eval/datasets/from-traces"), ("POST", "/api/eval/export-traces"), ("POST", "/api/eval/import-run"), ("POST", "/api/eval/datasets/generate"), ("PUT", "/api/eval/datasets/{name}/review-settings"),
        ("GET", "/api/eval/review/options"), ("GET", "/api/eval/redteam/schema"), ("GET", "/api/eval/simulate/schema"), ("GET", "/api/eval/review/queue"), ("POST", "/api/eval/review/claim"), ("POST", "/api/eval/review/assign"),
        ("GET", "/api/eval/review/reviewers"), ("POST", "/api/eval/review/goldens"), ("POST", "/api/eval/review/labels"),
        ("GET", "/api/eval/review/calibration"), ("GET", "/api/eval/review/labels.csv"),
        ("GET", "/api/eval/probes/library"), ("GET", "/api/eval/probes/runs"), ("GET", "/api/eval/probes/runs/{run_id}"),
        ("GET", "/api/eval/probes/compare"), ("POST", "/api/eval/probes/run"))},
    # workspace_api.py (spec 7.2): my workspaces answer from the principal only; the rest name the workspace in the
    # path (ws_member / ws_manage) or are the Account console (account)
    ("GET", "/api/workspaces"): GLOBAL,
    ("GET", "/api/w/{workspace_id}/summary"): WS_MEMBER,
    ("GET", "/api/w/{workspace_id}/members"): WS_MEMBER,
    ("PUT", "/api/w/{workspace_id}/members/{principal_id}"): WS_MANAGE,
    ("DELETE", "/api/w/{workspace_id}/members/{principal_id}"): WS_MANAGE,
    ("GET", "/api/w/{workspace_id}/context-budgets"): WS_MEMBER,
    ("PUT", "/api/w/{workspace_id}/context-budgets"): WS_MANAGE,
    ("GET", "/api/w/{workspace_id}/responses-policy"): WS_MEMBER,
    ("PUT", "/api/w/{workspace_id}/responses-policy"): WS_MANAGE,
    ("GET", "/api/w/{workspace_id}/tokens"): WS_MEMBER,
    ("GET", "/api/w/{workspace_id}/tokens/all"): WS_MANAGE,
    ("POST", "/api/w/{workspace_id}/tokens"): WS_MEMBER,
    ("DELETE", "/api/w/{workspace_id}/tokens/{token_id}"): WS_MEMBER,
    ("GET", "/api/w/{workspace_id}/application-defaults"): WS_MEMBER,
    ("GET", "/api/w/{workspace_id}/attribution"): WS_MEMBER,
    ("PUT", "/api/w/{workspace_id}/attribution/profiles/{client_profile}"): WS_MANAGE,
    ("DELETE", "/api/w/{workspace_id}/attribution/profiles/{client_profile}"): WS_MANAGE,
    ("PUT", "/api/w/{workspace_id}/application-defaults"): WS_MANAGE,
    ("GET", "/api/w/{workspace_id}/applications"): WS_MEMBER,
    ("GET", "/api/w/{workspace_id}/governance/capability-coverage"): WS_MEMBER,  # capability coverage matrix: ids, counts, reason codes
    ("POST", "/api/w/{workspace_id}/applications"): WS_MANAGE,
    ("GET", "/api/w/{workspace_id}/applications/{application_id}"): WS_MEMBER,
    ("GET", "/api/w/{workspace_id}/applications/{application_id}/setup"): WS_MEMBER,
    ("PATCH", "/api/w/{workspace_id}/applications/{application_id}"): WS_MANAGE,
    ("POST", "/api/w/{workspace_id}/applications/{application_id}/credentials"): WS_MANAGE,
    ("POST", "/api/w/{workspace_id}/applications/{application_id}/proxy-token"): WS_MANAGE,
    ("POST", "/api/w/{workspace_id}/applications/{application_id}/federation"): WS_MANAGE,
    # discovery: proposals are admin-only (they become applications); the per-agent view is for members like the detail
    ("GET", "/api/w/{workspace_id}/application-proposals"): WS_MANAGE,
    ("POST", "/api/w/{workspace_id}/application-proposals/{name}/approve"): WS_MANAGE,
    ("POST", "/api/w/{workspace_id}/application-proposals/{name}/dismiss"): WS_MANAGE,
    ("GET", "/api/w/{workspace_id}/agent-proposals"): WS_MANAGE,
    ("PUT", "/api/w/{workspace_id}/agent-proposals/settings"): WS_MANAGE,
    ("POST", "/api/w/{workspace_id}/agent-proposals/{application_id}/{agent}/approve"): WS_MANAGE,
    ("POST", "/api/w/{workspace_id}/agent-proposals/{application_id}/{agent}/dismiss"): WS_MANAGE,
    ("GET", "/api/w/{workspace_id}/applications/{application_id}/agents"): WS_MEMBER,
    ("GET", "/api/w/{workspace_id}/applications/{application_id}/runs"): WS_MEMBER,
    ("POST", "/api/w/{workspace_id}/applications/{application_id}/agents/{agent_id}/register"): WS_MANAGE,
    # application use list: workspace admins (org admins pass ws_admin) only, reads included
    ("GET", "/api/w/{workspace_id}/applications/{application_id}/use-list"): WS_MANAGE,
    ("PUT", "/api/w/{workspace_id}/applications/{application_id}/use-list"): WS_MANAGE,
    ("GET", "/api/w/{workspace_id}/applications/{application_id}/use-list/observed"): WS_MANAGE,
    ("PUT", "/api/w/{workspace_id}/applications/{application_id}/agents/{agent_id}/use-list"): WS_MANAGE,
    # counts of applications per resource (no person data): members see 'used by N' on Tools / MCP gateway
    ("GET", "/api/w/{workspace_id}/resource-use"): WS_MEMBER,
    ("GET", "/api/w/{workspace_id}/agent-registry"): WS_MEMBER,
    ("GET", "/api/w/{workspace_id}/agent-registry/{name}"): WS_MEMBER,
    ("GET", "/api/w/{workspace_id}/agent-registry/{name}/pipeline-graph"): WS_MEMBER,
    ("GET", "/api/w/{workspace_id}/agent-registry/{name}/pipeline-fired"): WS_MEMBER,
    ("PUT", "/api/w/{workspace_id}/agent-registry/{name}"): WS_MANAGE,
    ("PUT", "/api/w/{workspace_id}/agent-registry/{name}/applications/{application_id}"): WS_MANAGE,
    ("DELETE", "/api/w/{workspace_id}/agent-registry/{name}/applications/{application_id}"): WS_MANAGE,
    ("GET", "/api/w/{workspace_id}/projects"): WS_MEMBER,
    ("POST", "/api/w/{workspace_id}/projects"): WS_MANAGE,
    ("GET", "/api/w/{workspace_id}/projects/{project_id}"): WS_MEMBER,
    ("PUT", "/api/w/{workspace_id}/projects/{project_id}/members/{principal_id}"): WS_MANAGE,
    ("DELETE", "/api/w/{workspace_id}/projects/{project_id}/members/{principal_id}"): WS_MANAGE,
    ("PUT", "/api/w/{workspace_id}/projects/{project_id}/catalogs/{catalog_id}"): WS_MANAGE,
    ("DELETE", "/api/w/{workspace_id}/projects/{project_id}/catalogs/{catalog_id}"): WS_MANAGE,
    ("POST", "/api/account/workspaces/{workspace_id}/transfer-ownership"): WS_MANAGE,  # workspace admin or org admin
    **{k: ACCOUNT for k in (
        ("GET", "/api/account/workspaces"), ("POST", "/api/account/workspaces"),
        ("GET", "/api/account/workspaces/{workspace_id}"), ("PATCH", "/api/account/workspaces/{workspace_id}"),
        ("DELETE", "/api/account/workspaces/{workspace_id}"),
        ("PUT", "/api/account/workspaces/{workspace_id}/bindings/{catalog_id}"),
        ("DELETE", "/api/account/workspaces/{workspace_id}/bindings/{catalog_id}"),
        ("GET", "/api/account/workspaces/{workspace_id}/quotas"),
        ("PUT", "/api/account/workspaces/{workspace_id}/quotas"),
        ("GET", "/api/account/workspaces/{workspace_id}/runtime"),
        ("PUT", "/api/account/workspaces/{workspace_id}/runtime"),
        ("GET", "/api/account/workspaces/{workspace_id}/runtime/hosts"),
        ("GET", "/api/account/principals"), ("GET", "/api/account/groups"), ("POST", "/api/account/groups"),
        ("GET", "/api/account/levels"),  # view_scopes_api.py
        ("GET", "/api/account/users/{user_id}/access"), ("GET", "/api/account/roles"),  # access_view.py
        ("GET", "/api/account/access-report"), ("GET", "/api/account/access-history"),  # access_report.py
        ("GET", "/api/account/custom-roles"), ("POST", "/api/account/custom-roles"),  # custom_roles_api.py
        ("PUT", "/api/account/custom-roles/{role_id}"), ("DELETE", "/api/account/custom-roles/{role_id}"),
        ("GET", "/api/account/role-schema"), ("GET", "/api/account/custom-roles/{role_id}/history"),  # custom_roles_api.py (role-based views)
        ("POST", "/api/account/custom-roles/{role_id}/revert"), ("POST", "/api/account/custom-roles/{role_id}/archive"),
        ("POST", "/api/account/custom-roles/{role_id}/restore"), ("POST", "/api/account/custom-roles/{role_id}/impact"),
        ("POST", "/api/account/identity/mappings/preview"), ("GET", "/api/account/identity/drift"),  # idp_preview.py
        ("GET", "/api/account/role-assignments"), ("POST", "/api/account/role-assignments"),
        ("DELETE", "/api/account/role-assignments/{assignment_id}"),
        ("GET", "/api/account/groups/{group_id}"), ("PATCH", "/api/account/groups/{group_id}"),
        ("DELETE", "/api/account/groups/{group_id}"),
        ("PUT", "/api/account/groups/{group_id}/members/{principal_id}"),
        ("DELETE", "/api/account/groups/{group_id}/members/{principal_id}"),
        ("GET", "/api/account/tokens"), ("DELETE", "/api/account/tokens/{token_id}"),
        ("GET", "/api/account/settings"), ("PUT", "/api/account/settings"), ("GET", "/api/account/attribution"),
        ("GET", "/api/account/dataplane"))},
    # tool_access_api.py (slice 2 spec 7.1)
    ("GET", "/api/w/{workspace_id}/tools"): WS_MEMBER,
    ("GET", "/api/w/{workspace_id}/tool-access"): WS_MEMBER,
    **{k: ACCOUNT for k in (
        ("GET", "/api/account/tools"), ("POST", "/api/account/tools"), ("DELETE", "/api/account/tools/{asset_id}"),
        ("GET", "/api/account/tool-access"), ("GET", "/api/account/tool-policy"),
        ("PUT", "/api/account/tool-policy"))},
    # mcp_gateway_api.py (C3 R3): registration is the Account console; the review and approval decide per server
    # (org admin, or asset_decide(manage) on its asset in the request's workspace); local mode answers 404
    **{k: ACCOUNT for k in (
        ("GET", "/api/account/mcp-servers"), ("POST", "/api/account/mcp-servers"),
        ("PATCH", "/api/account/mcp-servers/{server_id}"), ("DELETE", "/api/account/mcp-servers/{server_id}"))},
    ("GET", "/api/account/mcp-servers/{server_id}/snapshot"): CATALOG,
    ("POST", "/api/account/mcp-servers/{server_id}/approve"): CATALOG,
    ("POST", "/api/account/mcp-servers/{server_id}/probe"): CATALOG,
    ("GET", "/api/w/{workspace_id}/mcp-servers"): WS_MEMBER,
    # prompt_api.py (Confident AI parity Task 8): the handler decides per prompt asset in the request's workspace
    **{k: CATALOG for k in (
        ("GET", "/api/prompts/schema"), ("GET", "/api/prompts"), ("POST", "/api/prompts"),
        ("GET", "/api/prompts/{name}"), ("POST", "/api/prompts/{name}/versions"),
        ("PUT", "/api/prompts/{name}/labels/{label}"), ("POST", "/api/prompts/{name}/rollback"),
        ("POST", "/api/prompts/{name}/archive"), ("GET", "/api/prompts/{name}/resolve"))},
    # a2a_gateway_api.py (C3 R4): registration and caller credentials are the Account console; the card review and
    # approval decide per agent (org admin, or asset_decide(manage) on its asset in the request's workspace)
    **{k: ACCOUNT for k in (
        ("GET", "/api/account/a2a-agents"), ("POST", "/api/account/a2a-agents"),
        ("PATCH", "/api/account/a2a-agents/{agent_id}"), ("DELETE", "/api/account/a2a-agents/{agent_id}"),
        ("POST", "/api/account/a2a-agents/{agent_id}/caller"))},
    ("GET", "/api/account/a2a-agents/{agent_id}/card"): CATALOG,
    ("POST", "/api/account/a2a-agents/{agent_id}/approve"): CATALOG,
    ("POST", "/api/account/a2a-agents/{agent_id}/probe"): CATALOG,
    ("GET", "/api/w/{workspace_id}/agents"): WS_MEMBER,
    ('GET', '/api/w/{workspace_id}/agent-status'): WS_MEMBER,
    # key_api.py (BYOK): the Account console, org admins only (the org is the caller's, or ?org_id= for the operator)
    **{k: ACCOUNT for k in (
        ("GET", "/api/account/key-management"), ("PUT", "/api/account/key-management"),
        ("POST", "/api/account/key-management/rotate"), ("POST", "/api/account/key-management/disable"),
        ("POST", "/api/account/key-management/enable"))},
    # gateway_api.py (C3 R3 gateways): the Account console, org admins only; local mode answers 404
    **{k: ACCOUNT for k in (
        ("GET", "/api/account/gateways"), ("POST", "/api/account/gateways"),
        ("PATCH", "/api/account/gateways/{gateway_id}"), ("DELETE", "/api/account/gateways/{gateway_id}"),
        ("GET", "/api/account/gateways/{gateway_id}/workspace-keys/{workspace_id}"),
        ("PUT", "/api/account/gateways/{gateway_id}/workspace-keys/{workspace_id}"),
        ("DELETE", "/api/account/gateways/{gateway_id}/workspace-keys/{workspace_id}"),
        ("POST", "/api/account/gateways/{gateway_id}/keys"),
        ("DELETE", "/api/account/gateways/{gateway_id}/keys/{token_id}"),
        ("GET", "/api/account/gateways/{gateway_id}/config-snippet"),
        ("POST", "/api/account/gateways/{gateway_id}/reconcile"),
        ("GET", "/api/account/gateways/{gateway_id}/reconcile"),
        ("GET", "/api/account/cost/reconciliation"), ("GET", "/api/account/cost/reconciliation/{gateway_id}"))},
    # cost_api.py (slice 4 spec 7.1)
    ("GET", "/api/w/{workspace_id}/budget"): WS_MEMBER,
    **{k: ACCOUNT for k in (
        ("GET", "/api/account/cost"), ("GET", "/api/account/cost/{workspace_id}"), ("GET", "/api/account/budgets"),
        ("PUT", "/api/account/budgets/{workspace_id}"), ("DELETE", "/api/account/budgets/{workspace_id}"),
        ("GET", "/api/account/scope-options"),
        ("GET", "/api/account/department-budgets"), ("PUT", "/api/account/department-budgets/{department_id}"),
        ("DELETE", "/api/account/department-budgets/{department_id}"),
        ("GET", "/api/account/cost-settings"), ("PUT", "/api/account/cost-settings"))},
    # Org-wide routes, listed explicitly (they were the implicit default): in shared mode only a principal who may do
    # the route's privilege on the whole organization gets through. test_every_route_declares_a_scope keeps this list whole.
    # /api/admin/catalog
    **{k: ORG for k in (
        ("DELETE", "/api/admin/catalog/grants"), ("GET", "/api/admin/catalog/effective"),
        ("GET", "/api/admin/catalog/grants"), ("POST", "/api/admin/catalog/assets"),
        ("POST", "/api/admin/catalog/catalogs"), ("POST", "/api/admin/catalog/namespaces"),
        ("POST", "/api/admin/catalog/namespaces/{namespace_id}/runs"), ("PUT", "/api/admin/catalog/grants"),
        ("PUT", "/api/admin/catalog/namespaces/{namespace_id}/budget"),
        ("PUT", "/api/admin/catalog/nodes/{node_id}/name"), ("DELETE", "/api/admin/catalog/nodes/{node_id}"),
        # capability governance E1: org-wide like its siblings, ahead of the handler's Rust manage check
        ("PATCH", "/api/admin/catalog/assets/{asset_id}/governance"),
        # capability governance G2: org-wide (the handler also needs manage on the organization)
        ("PUT", "/api/admin/catalog/tool-bindings"),
        # Context catalog page: org-wide like its siblings, ahead of the handler's Rust manage check
        ("PUT", "/api/admin/catalog/policy-locks"), ("DELETE", "/api/admin/catalog/policy-locks"),
        ("POST", "/api/admin/catalog/registry/withhold"), ("DELETE", "/api/admin/catalog/registry/withhold/{asset_id}"),
        ("DELETE", "/api/admin/catalog/registry/agents/{asset_id}"),
        ("POST", "/api/policy/exceptions/{exception_id}/approve"), ("POST", "/api/policy/exceptions/{exception_id}/deny"),
        ("POST", "/api/policy/exceptions/{exception_id}/revoke"),
    )},
    # /api/auth
    **{k: ORG for k in (
        ("DELETE", "/api/auth/users/{username}"), ("GET", "/api/auth/audit"), ("GET", "/api/auth/permissions"),
        ("GET", "/api/auth/users"), ("PATCH", "/api/auth/users/{username}"), ("POST", "/api/auth/users"),
        ("POST", "/api/auth/users/{username}/password-reset"),
        # the consolidated Users view: admin-only like /api/auth/users (the `users` permission)
        ("GET", "/api/admin/users"), ("GET", "/api/admin/users/{username}/access"),
        ("GET", "/api/admin/users/{username}/history"), ("GET", "/api/admin/users/{username}/profile")
    )},
    # /api/datasets
    **{k: ORG for k in (
        ("DELETE", "/api/datasets/{dataset_id}"), ("GET", "/api/datasets"),
        ("GET", "/api/datasets/{dataset_id}/compare"), ("GET", "/api/datasets/{dataset_id}/rows"),
        ("GET", "/api/datasets/{dataset_id}/runs/{run_id}"), ("POST", "/api/datasets"),
        ("POST", "/api/datasets/{dataset_id}/rows"), ("POST", "/api/datasets/{dataset_id}/run")
    )},
    # /api/guard
    **{k: ORG for k in (
        ("DELETE", "/api/guard/settings/{scope}"), ("DELETE", "/api/guard/stops/{run_id}"),
        ("GET", "/api/guard/restart"), ("GET", "/api/guard/settings"), ("GET", "/api/guard/stops"),
        ("GET", "/api/guardrails/config"), ("POST", "/api/guard/stops"), ("PUT", "/api/guard/settings/{scope}")
    )},
    # /api/playground
    **{k: ORG for k in (
        ("DELETE", "/api/playground/templates/{template_id}"), ("GET", "/api/playground/templates"),
        ("POST", "/api/playground/compress"), ("POST", "/api/playground/decompress"),
        ("POST", "/api/playground/templates")
    )},
    # /api/rules
    **{k: ORG for k in (
        ("DELETE", "/api/rules/channels/{cid}"), ("DELETE", "/api/rules/{rule_id}"), ("GET", "/api/rules"),
        ("GET", "/api/rules/catalogue"), ("GET", "/api/rules/channels"), ("GET", "/api/rules/firings"),
        ("GET", "/api/rules/templates"), ("POST", "/api/rules"), ("POST", "/api/rules/channels"),
        ("POST", "/api/rules/channels/{cid}/test"), ("POST", "/api/rules/describe"), ("POST", "/api/rules/preview"),
        ("POST", "/api/rules/repeat-view"), ("POST", "/api/rules/validate"), ("POST", "/api/rules/{rule_id}/reset")
    )},
    # /api/spans
    **{k: ORG for k in (
        ("DELETE", "/api/spans/{span_id}"), ("GET", "/api/spans"), ("GET", "/api/spans/{span_id}/aggregates"),
        ("GET", "/api/spans/{span_id}/calls"), ("GET", "/api/spans/{span_id}/enriched-calls"),
        ("GET", "/api/spans/{span_id}/messages"), ("GET", "/api/spans/{span_id}/tree")
    )},
    # /api/ab
    **{k: ORG for k in (
        ("GET", "/api/ab-tests"), ("GET", "/api/ab/summary"), ("POST", "/api/ab/reset")
    )},
    # /api/advisor
    **{k: ORG for k in (
        ("GET", "/api/advisor/actions"), ("GET", "/api/advisor/top"), ("POST", "/api/advisor/actions")
    )},
    # other /api reads
    **{k: ORG for k in (
        ("GET", "/api/agent-analytics"), ("GET", "/api/agents"), ("GET", "/api/anomalies"),
        ("GET", "/api/attachments/summary"), ("GET", "/api/attention-map/{span_id}"),
        ("GET", "/api/audit"), ("GET", "/api/audit/config-history"), ("GET", "/api/audit/would-deny"),
        ("GET", "/api/audit/verify"), ("GET", "/api/audit/evaluation-evidence"), ("GET", "/api/capabilities"), ("GET", "/api/compression-savings"),
        ("GET", "/api/cost"), ("GET", "/api/dictionary"), ("GET", "/api/features"), ("GET", "/api/moderation"),
        ("GET", "/api/privacy-mode"), ("GET", "/api/prompt-optimizer/{span_id}"), ("GET", "/api/prompt-scores"),
        ("GET", "/api/quality-alerts"), ("GET", "/api/runs/by-span/{span_id}"), ("GET", "/api/safety"),
        ("GET", "/api/sessions"), ("GET", "/api/sse-clients"), ("GET", "/api/stats"), ("GET", "/api/telemetry"),
        ("GET", "/api/telemetry/timeseries"), ("GET", "/api/tool-decisions"), ("GET", "/api/tool-decisions/summary"),
        ("GET", "/api/client-tool-events/gap"),
        ("GET", "/api/users"), ("POST", "/api/admin/purge"), ("PUT", "/api/privacy-mode")
    )},
    # /api/analytics
    **{k: ORG for k in (
        ("GET", "/api/analytics/lineage"), ("GET", "/api/analytics/tools"), ("POST", "/api/analytics/chart")
    )},
    # /api/annotations
    **{k: ORG for k in (
        ("GET", "/api/annotations/{span_id}"), ("POST", "/api/annotations")
    )},
    # /api/breakpoints
    **{k: ORG for k in (
        ("GET", "/api/breakpoints/events"), ("POST", "/api/breakpoints/configure"), ("WS", "/api/breakpoints/ws")
    )},
    # /api/budget
    **{k: ORG for k in (
        ("GET", "/api/budget"), ("GET", "/api/budget/{span_id}")
    )},
    # /api/compliance
    **{k: ORG for k in (
        ("GET", "/api/compliance"), ("POST", "/api/compliance/verify")
    )},
    # /api/config
    **{k: ORG for k in (
        ("GET", "/api/config"), ("GET", "/api/config/otel"), ("GET", "/api/config/overview"),
        ("GET", "/api/config/telemetry-catalog")
    )},
    # /api/content
    **{k: ORG for k in (
        ("GET", "/api/content-storage"), ("GET", "/api/content/{packet_id}"),
        ("POST", "/api/content/{packet_id}/restore")
    )},
    # /api/context-analytics
    **{k: ORG for k in (
        ("GET", "/api/context-analytics"), ("POST", "/api/context-analytics/compress-piece"),
        ("POST", "/api/context-analytics/simulate")
    )},
    # /api/handoffs
    **{k: ORG for k in (
        ("GET", "/api/handoffs/session/{project}/{session_id}"), ("GET", "/api/handoffs/sessions")
    )},
    # /api/lineage
    **{k: ORG for k in (
        ("GET", "/api/lineage"), ("GET", "/api/lineage/{span_id}")
    )},
    # /api/llm-usage and /api/ask-first: the caller's workspace run set (Decision 24, least privilege); calls with
    # no run belong to no workspace and are left out in shared mode
    **{k: WORKSPACE for k in (
        ("GET", "/api/llm-usage"), ("GET", "/api/llm-usage/cache-health"), ("GET", "/api/llm-usage/calls"),
        ("GET", "/api/ask-first"), ("GET", "/api/proxy-ops"), ("GET", "/api/readiness/summary")
    )},
    # /api/trace
    **{k: ORG for k in (
        ("GET", "/api/trace/fired"), ("GET", "/api/trace/graph"), ("GET", "/api/trace/request/{request_id}")
    )},
    # workbench M2a context diff: the caller's workspace rows only (cc_context_manifest.workspace_id)
    ("GET", "/api/context-diff"): WORKSPACE,
    ("GET", "/api/context-diff/previous"): WORKSPACE,
    **{route: WORKSPACE for route in (
        ("GET", "/api/workbench/workflows"),
        ("GET", "/api/workbench/workflows/{workflow_id}/versions"),
        ("POST", "/api/workbench/workflows/{workflow_id}/versions"),
        ("GET", "/api/workbench/workflows/{workflow_id}/versions/{version_id}"),
        ("POST", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/review"),
        ("GET", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/compare"),
        ("DELETE", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/content"),
        ("GET", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/experiments"),
        ("POST", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/experiments"),
        ("GET", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/experiments/{experiment_id}"),
        ("GET", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/definition-diff"),
        ("GET", "/api/workbench/runs/{run_id}/workflow-version"),
        ("GET", "/api/workbench/workflow-capture/notices"),
        ("GET", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/approval"),
        ("POST", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/approve"),
        ("POST", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/promote"),
        ("GET", "/api/workbench/workflow-approval-policy"),
        ("PUT", "/api/workbench/workflow-approval-policy"),
        ("POST", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/experiments/{experiment_id}/replay"),
        ("POST", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/release-evidence"))},
    # /v1/debug
    **{k: ORG for k in (
        ("GET", "/v1/debug/breakpoints"), ("GET", "/v1/debug/paused"), ("POST", "/v1/debug/breakpoints"),
        ("POST", "/v1/debug/paused/{held_id}/{action}")
    )},
    # D-E2 monitoring roll-ups: like the catalog routes they decide per entity themselves. monitoring_scope.scope_for
    # (delegated roles when installed, else admin = org, members = their workspaces) gives the ids that are the SQL
    # scope predicate of every query; an entity outside it is 404 and the org view without org scope 403.
    ("GET", "/api/monitor/options"): GLOBAL,  # the closed lists from Rust: no team data
    ("GET", "/api/monitor/org"): CATALOG,
    ("GET", "/api/monitor/departments/{department_id}"): CATALOG,
    ("GET", "/api/monitor/workspaces/{workspace_id}"): CATALOG,
    ("GET", "/api/monitor/applications/{application_id}"): CATALOG,
    ("GET", "/api/monitor/alerts"): CATALOG,
    ("GET", "/api/monitor/insights"): CATALOG,
    ("GET", "/api/monitor/alert-states"): CATALOG,
    ("POST", "/api/monitor/alert-states/{key}/acknowledge"): CATALOG,
    ("POST", "/api/monitor/alert-states/{key}/resolve"): CATALOG,
}

_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_WS_ID = re.compile(r"^ws_[A-Za-z0-9_]{1,45}$")
_scope: ContextVar[Optional[dict]] = ContextVar("cc_dashboard_scope", default=None)


def scope_class(hit: Optional[tuple]) -> str:
    """The route's class; `org` for anything not listed."""
    return ROUTE_SCOPES.get(hit, ORG) if hit else ORG


def workspace_id(raw: Any) -> str:
    """A workspace id as sent (header or path): None or empty is ws_default; anything malformed is "" (an unknown
    workspace: nothing matches it, every check denies)."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return WS_DEFAULT
    raw = raw.strip() if isinstance(raw, str) else ""
    return raw if _WS_ID.match(raw) else ""


def request_workspace(headers: Any) -> str:
    """The request's workspace from X-CC-Workspace (default ws_default)."""
    return workspace_id(headers.get(WORKSPACE_HEADER))


def current_scope() -> Optional[dict]:
    """What the guard resolved for this request: {"mode", "workspace", "selected", "all", "namespaces", "snapshot",
    "principal" (contract 1), "principal2" (contract 2), "org_wide", "cls" (the route's scope class)}; None outside a
    request or for a global route."""
    return _scope.get()


def runs_filter() -> Optional[list]:
    """For the Runs list: None (no filter: local mode or the guard did not run) or the namespace ids to keep."""
    s = _scope.get()
    if s is None or s.get("all"):
        return None
    return list(s.get("namespaces") or [])


def workspace_filter() -> Optional[dict]:
    """For a workspace-scoped read: None (no filter: local mode or the guard did not run) or
    `{"workspace", "namespaces", "org_wide"}`: keep the root runs attributed to `workspace` (ws_default when not
    attributed) whose namespace is in `namespaces`; `org_wide` says whether parts with no run key may be shown.
    A request at the department or org level (X-CC-Level, view_level) answers `{"workspaces": [...], "namespaces",
    "org_wide", "level", "department"}` instead: the run set of every workspace the level covers."""
    s = _scope.get()
    if s is None or s.get("all"):
        return None
    if s.get("workspaces") is not None:  # a view level's set (X-CC-Level): the workspaces it covers, no single "workspace"
        return {"workspaces": list(s["workspaces"]), "namespaces": list(s.get("namespaces") or []),
                "org_wide": s.get("org_wide") is True, "level": s.get("level") or "",
                "department": s.get("department") or "",
                **({"owner": s["owner"]} if s.get("owner") else {})}  # the User level: only this person's runs (S8)
    return {"workspace": s.get("workspace") or "", "namespaces": list(s.get("namespaces") or []),
            "org_wide": s.get("org_wide") is True}


def principal_of(conn: Any, principal: dict) -> tuple:
    """(contract 1 principal, contract 2 principal2) of a signed-in dashboard principal: the role is the dashboard
    user's; grants (own and its groups'), groups and memberships come from workspace_store.principal_facts. An
    unknown, disabled or non-user principal has none (it keeps only what its role gives an org admin)."""
    from context_compiler import workspace_store
    sub, role = str(principal.get("sub") or ""), str(principal.get("role") or "")
    facts = workspace_store.principal_facts(conn, sub)
    if facts is None or facts.get("status") != "active" or facts.get("kind") != "user":
        facts = {"kind": "user", "groups": [], "grants": [], "memberships": []}
    who = catalog.principal(sub, role, facts["grants"])
    who2 = catalog.principal2(sub, role, facts["kind"], facts["groups"], facts["grants"], facts["memberships"])
    return who, who2


def other_org_workspaces(conn: Any, who2: dict) -> frozenset:
    """The workspaces of another organization that an org admin would otherwise reach: Rust's `workspaces` gives an org
    admin every active workspace, but an admin is the default organization's (principals have no org of their own
    yet), so a workspace of any other organization is not theirs unless they are a named member of it. Everyone else
    works only where they are a member, so nothing is removed for them. The set is empty in a one-organization
    install."""
    if not permissions.org_admin(str(who2.get("role"))):
        return frozenset()
    named = {m.get("workspace") for m in who2.get("memberships") or ()}
    rows = conn.execute("SELECT workspace_id FROM cc_workspaces WHERE org_id <> %s", (catalog.ORG_DEFAULT,)).fetchall()
    return frozenset(r[0] for r in rows) - named


def stream_access(snap: Any, who: dict, who2: dict, outside: frozenset = frozenset()) -> dict:
    """What the live stream may deliver to a principal: `{"workspaces": [ids], "org_wide": bool}`. The workspaces are
    those it works in (Rust's `workspaces`: member, through a group, or org admin, less `outside`: the other
    organizations' workspaces an org admin does not work in); org-wide (the org-level `read` decision over the default
    org) additionally receives the unattributed events."""
    ids = sorted({w["id"] for w in catalog.workspaces(snap, who2) if isinstance(w, dict) and w.get("id")} - outside)
    need = catalog.NEED_FOR_PERMISSION.get("read", "read")
    return {"workspaces": ids, "org_wide": bool(catalog.decide(snap, who, catalog.ORG_DEFAULT, need)["allowed"])}


def resolve_stream(db: Any, cache: Any, principal: dict) -> dict:
    """`stream_access` of a signed-in principal, read now, with the hierarchy version it was read at. Raises when the
    catalog cannot be read (the caller delivers nothing)."""
    with db._pool.connection() as conn:
        snap = cache.get(conn)
        who, who2 = principal_of(conn, principal)
        outside = other_org_workspaces(conn, who2)
        conn.rollback()
    return {**stream_access(snap, who, who2, outside), "version": snap.version}


def install_admins(env: Any = None) -> frozenset:
    """The install administrators' account names: CC_INSTALL_ADMINS, else the bootstrap `admin` account."""
    raw = (os.environ if env is None else env).get(INSTALL_ADMINS_ENV, "") or ""
    named = frozenset(n.strip() for n in raw.split(",") if n.strip())
    return named or frozenset({BOOTSTRAP_ADMIN})


def is_install_admin(principal: dict) -> bool:
    """An org admin (the admin role) who is named an install administrator."""
    return permissions.org_admin(str(principal.get("role") or "")) and str(principal.get("sub") or "") in install_admins()


def several_orgs(conn: Any) -> bool:
    """Whether the installation holds an organization other than the default one (shared multi-org)."""
    row = conn.execute("SELECT EXISTS (SELECT 1 FROM cc_organizations WHERE org_id <> %s)", (catalog.ORG_DEFAULT,)).fetchone()
    return bool(row and row[0])


#: Names no account may take: the principal ids of the shared API key, the push token and a loopback peer.
RESERVED_ACCOUNT_NAMES = frozenset({"api-key", "push-token", "local"})


def norm_name(name: Any) -> str:
    """An account name for comparison: NFKC, surrounding whitespace removed, casefolded."""
    return unicodedata.normalize("NFKC", str(name or "")).strip().casefold()


def is_reserved_account_name(name: Any) -> bool:
    return norm_name(name) in RESERVED_ACCOUNT_NAMES


def names_install_admin(name: Any) -> bool:
    """Whether `name` is (a lookalike of) an install administrator's name: such an account is protected."""
    n = norm_name(name)
    return bool(n) and n in {norm_name(a) for a in install_admins()}


def is_local_account(conn: Any, name: str) -> bool:
    """A dashboard account the user store made itself: not made by SSO sign-in, not an identity-provider, SCIM or
    service principal. Only such an account can be an install administrator."""
    if conn.execute("SELECT 1 FROM cc_sso_accounts WHERE username = %s", (name,)).fetchone() is not None:
        return False
    return conn.execute("SELECT 1 FROM cc_principals WHERE principal_id = %s AND source <> 'local'",
                        (name,)).fetchone() is None


def install_admin_ok(conn: Any, principal: dict) -> bool:
    """`is_install_admin` and a local account (an SSO or SCIM namesake never inherits the install admin)."""
    return is_install_admin(principal) and is_local_account(conn, str(principal.get("sub") or ""))


def install_target_refusal(app: Any, caller: Any, target: str, *, removing: bool = False) -> Optional[JSONResponse]:
    """User administration of an install administrator's account (reset, MFA reset, change, delete, create with the
    name) in shared mode with more than one organization: only an install administrator may do it (403
    `install_admin_required`), and the last install administrator is not deleted, demoted or disabled (400
    `last_install_admin`). None: carry on. Blocking: call it from a thread. Fails closed (503) when unreadable."""
    if not names_install_admin(target):
        return None
    refused = install_admin_refusal(app, caller)
    if refused is not None or not removing:
        return refused
    if getattr(app.state, "install_mode", "local") == "shared":
        users = app.state.users
        left = [n for n in install_admins() if n != target and (u := users.get_user(n)) is not None
                and u.active and permissions.org_admin(str(u.role))]
        if not left:  # install_admin_refusal passed: one organization answered early, so there are several here
            return _deny(400, "last_install_admin", "the last install administrator cannot be deleted, demoted or disabled")
    return None


def install_admin_refusal(app: Any, caller: Any) -> Optional[JSONResponse]:
    """For a handler whose action is install-wide only for some inputs (a feature switch that writes an instance
    setting, an install administrator's account): 403 `install_admin_required` in shared mode with more than one
    organization unless `caller` is an install administrator; None otherwise. The facts come from the request's
    resolved scope (ScopeGuard reads them as the login role: under the tenant role another organization's row is not
    visible); a request without them in shared mode is refused (fail closed)."""
    if getattr(app.state, "install_mode", "local") != "shared":
        return None
    s = current_scope() or {}
    if "several_orgs" not in s:
        return _deny(403, "install_admin_required", INSTALL_ADMIN_DETAIL)
    if not s["several_orgs"]:
        return None
    ok = bool(s.get("install_admin")) and isinstance(caller, dict) and str(caller.get("sub") or "") == str(
        (s.get("principal_sub") or ""))
    if not ok:
        return _deny(403, "install_admin_required", INSTALL_ADMIN_DETAIL)
    return None


def _deny(status: int, error: str, detail: str = "") -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": error, **({"detail": detail} if detail else {})})


def _missing_run() -> JSONResponse:
    return _deny(404, "run not found")  # the handlers' own answer for a missing run, byte for byte


def is_member(snap: Any, who2: dict, workspace: str) -> bool:
    """Whether `who2` works in the active `workspace` (directly, through a group, or as an org admin): Rust's
    `workspaces` answer."""
    return bool(workspace) and any(w.get("id") == workspace for w in catalog.workspaces(snap, who2)
                                   if isinstance(w, dict))


def check_workspace_class(snap: Any, who2: dict, principal: dict, cls: str, workspace: Optional[str],
                          outside: frozenset = frozenset()):
    """The shared-mode check of `ws_member`, `ws_manage` and `account` (spec 7.3): None when allowed, else the
    denial to answer. `workspace` is the path's `workspace_id` (ignored for `account`); a workspace in `outside`
    (another organization's, see other_org_workspaces) is not found."""
    if cls == ACCOUNT:  # the role is the org-admin bit Rust reads (cc-catalog is_org_admin)
        return None if permissions.org_admin(principal.get("role")) else _deny(403, "account_only")
    ws = workspace_id(workspace) if workspace is not None else ""
    if ws in outside or not is_member(snap, who2, ws):
        return _deny(404, "workspace_not_found")
    if cls == WS_MANAGE and not catalog.ws_admin(snap, who2, ws):
        return _deny(403, "ws_admin_required")
    return None


def _path_params(app: Any, scope: dict) -> dict:
    for route in app.router.routes:
        match, child = route.matches(scope)
        if match == Match.FULL:
            return dict(child.get("path_params") or {})
    return {}


def _local_refusal(cls: str, headers: Any, params: dict) -> Optional[JSONResponse]:
    """Local mode has one workspace: a header or path naming another is 404 (a run route answers as a missing run)."""
    if cls in _HEADER_CLASSES and request_workspace(headers) != WS_DEFAULT:
        return _missing_run() if cls in (RUN, RUN_PAIR) else _deny(404, "workspace_not_found")
    if cls in _PATH_CLASSES and workspace_id(params.get("workspace_id")) != WS_DEFAULT:
        return _deny(404, "workspace_not_found")
    return None


_NO_FACTS = object()


def _local_scope(workspace: str) -> dict:
    """The resolved scope of a local request: the whole organization's data (the role ceiling is the access layer's)."""
    return {"mode": "local", "workspace": workspace, "selected": catalog.ORG_DEFAULT, "all": True,
            "namespaces": [], "snapshot": None, "principal": None, "principal2": None, "org_wide": True}


def _local_ws_admin(principal: dict) -> bool:
    """Local mode has no workspace roles: managing ws_default (its members, every member's tokens) is the admin role's,
    as workspace_api's local token revoke decides."""
    return permissions.org_admin(principal.get("role"))


#: Aggregate-only workspaces (privacy_stage mode `aggregate_only`): the GET routes that show a person, a session or a
#: run. A trailing `*` is a prefix. /api/audit (administrator accountability, decision 5), /api/telemetry/schema* and
#: /api/privacy-mode are deliberately absent: an admin must be able to read the audit trail and change the mode back.
_AGGREGATE_ONLY_ROUTES = (
    "/api/users", "/api/sessions", "/api/scope/sessions", "/api/handoffs/sessions", "/api/handoffs/session/*",
    "/api/w/{workspace_id}/members", "/api/w/{workspace_id}/tokens/all", "/api/account/principals",
    "/api/runs", "/api/runs/*", "/api/trace/*", "/api/spans*", "/api/content/*", "/api/scope/runs",
    "/api/scope/lineage", "/api/scope/pipeline-graph", "/api/scope/pipeline-fired", "/api/w/{workspace_id}/agent-registry/{name}/pipeline-*",
    "/api/scope/tool-decisions", "/api/llm-usage/calls", "/api/cache-misses",
    "/api/context-diff*", "/api/events", "/api/delegation/summary", "/api/tool-decisions", "/api/client-tool-events/gap", "/api/lineage",
    "/api/lineage/{span_id}", "/api/analytics/lineage", "/api/guard/events", "/api/scope/runs-behind",
    "/api/breakpoints/events", "/api/agent-analytics", "/api/models/{model:path}/series",
    # an application's per-agent and attributed-run lists are run rows of the workspace: withheld like /api/runs
    "/api/w/{workspace_id}/applications/{application_id}/agents", "/api/w/{workspace_id}/applications/{application_id}/runs",
    # unfloored time series / per-group figures (S4b round 2): gated, not floored
    "/api/series", "/api/compression-breakdown", "/api/telemetry/timeseries", "/api/guard/series", "/api/analytics/tools",
    "/api/reports/pilot", "/api/evaluation", "/api/reliability", "/api/time-use/daily")
#: Org-wide lists whose SQL has no workspace filter: blocked when ANY workspace of the install is aggregate-only.
_ORG_WIDE_LISTS = ("/api/users", "/api/sessions", "/api/account/principals")
#: Any GET carrying one of these query parameters (a per-session or per-run view of an otherwise aggregate route) is
#: refused in an aggregate-only workspace.
_SCOPE_PARAMS = ("session", "run", "runs", "clients", "span_id")
#: WebSocket routes refused in an aggregate-only workspace (closed 1008).
_AGGREGATE_ONLY_WS = ("/api/breakpoints/ws",)


def aggregate_only_routes() -> tuple:
    """The route templates (GET) that answer 403 `aggregate_only` for a non-custodian in an aggregate-only workspace."""
    return _AGGREGATE_ONLY_ROUTES


#: Page names for the settings screen: (name, route prefixes). A route is listed under the first name whose prefix starts
#: it; a route that matches none is listed by its own template, so a new entry in `_AGGREGATE_ONLY_ROUTES` is never hidden.
_PAGE_NAMES = (
    ("Users and sessions", ("/api/users", "/api/sessions", "/api/scope/sessions", "/api/account/principals")),
    ("Runs, traces and spans", ("/api/runs", "/api/trace", "/api/spans", "/api/scope/runs", "/api/scope/lineage")),
    ("Stored content", ("/api/content",)),
    ("Lineage and tool decisions", ("/api/lineage", "/api/tool-decisions", "/api/client-tool-events", "/api/scope/tool-decisions",
                                    "/api/analytics/lineage", "/api/analytics/tools", "/api/events", "/api/delegation")),
    ("Handoffs", ("/api/handoffs",)),
    ("Application agents and runs", ("/api/w/{workspace_id}/applications/",)),
    ("Pipeline graph of a session or agent", ("/api/scope/pipeline-", "/api/w/{workspace_id}/agent-registry/")),
    ("Workspace members and tokens", ("/api/w/",)),
    ("Guard events and breakpoints", ("/api/guard", "/api/breakpoints")),
    ("Agent analytics and per-model series", ("/api/agent-analytics", "/api/models/")),
    ("Evaluation and reliability", ("/api/evaluation", "/api/reliability")),
    ("Time use per day", ("/api/time-use",)),
    ("Cache misses and context diffs", ("/api/cache-misses", "/api/context-diff", "/api/llm-usage/calls")),
    ("Time series and breakdowns", ("/api/series", "/api/compression-breakdown", "/api/telemetry/timeseries")),
    ("Pilot value report", ("/api/reports/pilot",)),
)


def aggregate_only_page_names() -> list:
    """The names of the pages that `aggregate_only_routes()` blocks, in a stable order, for the settings screen."""
    out: list = []
    for route in _AGGREGATE_ONLY_ROUTES:
        name = next((n for n, prefixes in _PAGE_NAMES if route.startswith(prefixes)), route)
        if name not in out:
            out.append(name)
    return out


def role_aggregate_only(view: Optional[dict]) -> bool:
    """Role-based views: the person's narrowed view holds no `runs.view_rows`, so for the aggregate-only routes they are
    treated as if the workspace were aggregate-only (same 403, same lists). False for no view or an unnarrowed one."""
    return bool(view) and view.get("restricted") is True and view.get("aggregate_only") is True


def has_scope_param(request: Any) -> bool:
    return any((request.query_params.get(k) or "").strip() for k in _SCOPE_PARAMS)


def is_aggregate_only_route(hit: Optional[tuple]) -> bool:
    """Whether the route `hit` (route_for's (METHOD, template)) is one of aggregate_only_routes()."""
    if hit is None or hit[0] != "GET":
        return False
    return any(hit[1].startswith(r[:-1]) if r.endswith("*") else hit[1] == r for r in _AGGREGATE_ONLY_ROUTES)


def is_custodian(request: Any, workspace: str) -> bool:
    """Whether the AUTHENTICATED caller of `request` is a custodian of `workspace`: the account the access layer signed in
    (`request.state.user`, never a header, query or body value) is an ACTIVE member of that workspace and the Rust
    decision allows `privacy_reident_approve` for its role. The `custodian` role is its own role: an admin is not one.
    Local mode has one workspace and no memberships, so the role decides. Anything unreadable is False. Blocking
    (one catalog read in shared mode): call it from a thread in async code."""
    from context_compiler.dashboard.permissions import allowed
    try:
        user = getattr(request.state, "user", None)
        role = str(user.get("role") or "") if isinstance(user, dict) else ""
        if not role or not isinstance(workspace, str) or not workspace or not allowed(role, "privacy_reident_approve"):
            return False
        guard = getattr(request.state, "cc_scope_guard", None)
        return isinstance(guard, ScopeGuard) and guard._is_active_member(user, workspace)
    except Exception as e:  # noqa: BLE001 - fail closed
        logger.warning("custodian check failed: %s", type(e).__name__)
        return False


class ScopeGuard(BaseHTTPMiddleware):
    """Runs inside access.AccessControl (added before it, so it is the inner middleware): the principal is known."""

    def __init__(self, app: Any, *, routes_app: Any, mode: str, get_db: Callable[[], Any], cache: Any = None,
                 workspaces: bool = False, ws_cache: Any = None):
        super().__init__(app)
        from context_compiler.catalog_store import SnapshotCache
        self._routes_app = routes_app
        self._mode = mode
        self._get_db = get_db
        self._cache = cache or SnapshotCache(mode)
        #: a local install with the workspace hierarchy on (CC_LOCAL_WORKSPACES, resolved by Rust in server.create_app)
        self._ws = bool(workspaces) and mode == "local"
        #: its snapshot answers membership and workspace-admin questions on the shared path; the plain one keeps the
        #: local role ceiling for the catalog reads
        self._ws_cache = (ws_cache or SnapshotCache("shared")) if self._ws else None

    @property
    def _snap_cache(self) -> Any:
        return self._ws_cache if self._ws else self._cache

    def _is_active_member(self, principal: dict, workspace: str) -> bool:
        """Whether the signed-in `principal` works in `workspace` (an active member, directly or through a group; local
        mode: the one workspace). Used by is_custodian."""
        if self._mode == "local" and not self._ws:
            return workspace == WS_DEFAULT
        db = self._get_db()
        if self._mode == "local" and (db is None or not hasattr(db, "mirror_users")):  # no catalog tables: one workspace
            return workspace == WS_DEFAULT
        if db is None:
            return False
        with db._pool.connection() as conn:
            snap = self._snap_cache.get(conn)
            _who, who2 = principal_of(conn, principal)
            outside = other_org_workspaces(conn, who2)
            conn.rollback()
        return workspace not in outside and is_member(snap, who2, workspace)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "websocket":  # BaseHTTPMiddleware would pass these straight through
            scope.setdefault("state", {})["cc_scope_guard"] = self
            await self._websocket(scope, receive, send)
            return
        await super().__call__(scope, receive, send)

    def _is_aggregate_only(self, workspace: str) -> bool:
        """The workspace's stored mode is `aggregate_only` (a degraded profile is pseudonymised, never a block)."""
        from context_compiler import privacy_stage
        try:
            db = self._get_db()
            if db is None:
                return privacy_stage.of(None, workspace).mode == "aggregate_only"
            with db._pool.connection() as conn:
                mode = privacy_stage.of(conn, workspace).mode
                conn.rollback()
            return mode == "aggregate_only"
        except Exception as e:  # noqa: BLE001 - no profile can be read: the last good value, else Standard
            logger.warning("aggregate-only check failed: %s", type(e).__name__)
            return privacy_stage.of(None, workspace).mode == "aggregate_only"

    def _aggregate_only_workspaces(self) -> list:
        from context_compiler import privacy_stage
        try:
            db = self._get_db()
            if db is None:
                return []
            with db._pool.connection() as conn:
                found = privacy_stage.any_aggregate_only_workspaces(conn)
                conn.rollback()
            return found
        except Exception as e:  # noqa: BLE001 - fails open; the org-wide lists are database reads that fail too
            logger.warning("aggregate-only scan failed: %s", type(e).__name__)
            return []

    async def _aggregate_only_denial(self, request: Any, hit: Any) -> Optional[JSONResponse]:
        if not hit or hit[0] != "GET":
            return None
        by_role = role_aggregate_only(getattr(request.state, "cc_role_view", None))  # role-based views: totals-only view
        if hit[1] in _ORG_WIDE_LISTS:  # no workspace filter in their SQL: every aggregate-only workspace must allow it
            workspaces = await run_in_threadpool(self._aggregate_only_workspaces)
            if by_role and request_workspace(request.headers) not in workspaces:
                workspaces = [*workspaces, request_workspace(request.headers)]
            if workspaces and not await run_in_threadpool(lambda: all(is_custodian(request, ws) for ws in workspaces)):
                return _deny(403, "aggregate_only")
            return None
        if not is_aggregate_only_route(hit) and not has_scope_param(request):
            return None
        params = _path_params(self._routes_app, request.scope) if "{workspace_id}" in hit[1] else {}
        workspace = (workspace_id(params.get("workspace_id")) if "{workspace_id}" in hit[1]
                     else request_workspace(request.headers))
        if (by_role or await run_in_threadpool(self._is_aggregate_only, workspace)) and not await run_in_threadpool(is_custodian, request, workspace):
            return _deny(403, "aggregate_only")
        return None

    def view_for(self, principal: dict, workspace: str, preview: Optional[str] = None, *, always: bool = False) -> Optional[dict]:
        """The role view of `principal` working in `workspace` (role_view.resolve), or None when it is not narrowed:
        an org admin, or a person with no custom-role assignment, and no preview header (`always` resolves anyway:
        `GET /api/me/view`). Blocking: call it from a thread. Raises PreviewRefused, RuntimeError (no database, core)."""
        from context_compiler import custom_role_access, role_view
        db = self._get_db()
        if db is None:
            raise RuntimeError("no database")
        with db._pool.connection() as conn:
            try:
                if not always and not preview:
                    if permissions.org_admin(str(principal.get("role") or "")) or not custom_role_access.view_assignments_for(conn, principal):
                        return None
                snap = self._snap_cache.get(conn)
                _who, who2 = principal_of(conn, principal)
                return role_view.resolve(conn, principal, workspace, lambda ws: catalog.ws_admin(snap, who2, ws), preview=preview)
            finally:
                conn.rollback()

    def _audit_preview(self, request: Any, sub: str, view: dict) -> None:
        """`role_preview` once per preview start, `role_denied` (once a minute) for a header from someone who may not
        preview. Best effort: a preview is read-only, so an audit row that cannot be written does not stop it."""
        from context_compiler import role_view
        pv = view.get("preview") or {}
        ref = str(pv.get("role") or "")[:255]
        if not ref:
            return
        client = getattr(request, "client", None)
        ip, ua = (client.host if client else ""), request.headers.get("user-agent", "")
        try:
            if pv.get("honoured"):
                if role_view.preview_start(sub, ref):
                    self._get_db().log_audit("role_preview", ref, ip, ua, actor=sub,
                                             detail=f"op=preview name={str(pv.get('name') or '')[:64]} node={str(pv.get('node') or '')[:64]}")
            elif role_view.denied_due(sub, ref):
                self._get_db().log_audit("role_denied", ref, ip, ua, actor=sub, detail="op=preview reason=roles_manage_required")
        except Exception as e:  # noqa: BLE001
            logger.warning("role preview audit failed: %s", type(e).__name__)

    async def _role_view_step(self, request: Any, hit: Any, principal: Any) -> Optional[JSONResponse]:
        """Role-based views (flag CC_ROLE_VIEWS, shared mode): resolve the view of a person it narrows, or of a preview,
        keep it in `request.state.cc_role_view` and refuse what it does not reach: a write under a preview (403
        `preview_read_only`), a route whose action the view does not hold (403 `capability_required` + capability id).
        None: the request carries on (not narrowed, flag off, or allowed). Nothing here widens anything."""
        from context_compiler import delegated_access as da, role_view
        request.state.cc_role_view = None
        if self._mode == "local" or not principal or hit is None or hit[0] == "MOUNT" or not role_view.enabled():
            return None
        permission = permission_for(hit)
        if permission in (None, PUBLIC, RUNTIME):
            return None
        raw = request.headers.get(role_view.PREVIEW_HEADER)
        if not raw and permissions.org_admin(str(principal.get("role") or "")):
            return None
        params = _path_params(self._routes_app, request.scope) if "{workspace_id}" in hit[1] else {}
        workspace = workspace_id(params.get("workspace_id")) if "{workspace_id}" in hit[1] else request_workspace(request.headers)
        try:
            view = await run_in_threadpool(self.view_for, principal, workspace, raw)
        except role_view.PreviewRefused as e:
            return _deny(e.status, e.code)
        except Exception as e:  # noqa: BLE001 - a view that cannot be read narrows nothing it cannot name: refuse
            logger.warning("role view failed: %s", type(e).__name__)
            return _deny(503, "scope_unavailable", "the role view could not be read; nothing is shown")
        if view is None:
            return None
        request.state.cc_role_view = view
        if raw:
            await run_in_threadpool(self._audit_preview, request, str(principal.get("sub") or ""), view)
        if not view.get("restricted"):
            return None
        action = "" if da.route_action(hit) is not None else (permission or "")  # a delegated route has its own Rust decision
        g = role_view.gate(view, method=request.method, route=hit[1], action=action)
        if g.get("allowed"):
            return None
        return JSONResponse(status_code=403, content=role_view.refusal_body(g))

    async def _stamp_epoch(self, request: Any, response: Any) -> Any:
        """`X-CC-Epoch` on every answer to a signed-in person (flag on, shared mode): the auth epoch role and assignment
        writes bump, so a page that sees it change refetches `/api/me/view`."""
        from context_compiler import role_view
        try:
            if self._mode == "local" or getattr(request.state, "user", None) is None or not role_view.enabled():
                return response
            v = role_view.epoch_fresh()
            if v is None:
                v = await run_in_threadpool(role_view.epoch_of, self._get_db())
            if v is not None:
                response.headers[role_view.EPOCH_HEADER] = str(v)
        except Exception as e:  # noqa: BLE001 - a header never breaks an answer
            logger.warning("epoch header failed: %s", type(e).__name__)
        return response

    async def _decide(self, scope: Any, headers: Any, principal: dict, cls: str, permission: str):
        """The resolved scope dict, or the denial (JSONResponse). Raises when the catalog cannot be read."""
        need = catalog.NEED_FOR_PERMISSION.get(permission, "manage")
        wants = cls in _PATH_CLASSES or (cls in (RUN, RUN_PAIR) and self._mode != "local")
        params = _path_params(self._routes_app, scope) if wants else {}
        if cls == RUN_PAIR and wants:
            from urllib.parse import parse_qs
            q = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
            params["run_ids"] = [(q.get(k) or [""])[0].lower() for k in ("a", "b")]
        if self._mode == "local":
            if cls == ACCOUNT and not permissions.org_admin(principal.get("role")):  # the Account console is the admin role's, flag or not
                return _deny(403, "account_only")
            if self._ws and cls in _HEADER_CLASSES + _PATH_CLASSES:
                workspace = workspace_id(params.get("workspace_id")) if cls in _PATH_CLASSES else request_workspace(headers)
                got = await run_in_threadpool(self._resolve_local, principal, cls, workspace, params)
                if got is not _NO_FACTS:
                    return got
            refused = _local_refusal(cls, headers, params)
            if refused is not None:
                return refused
            if cls == WS_MANAGE and not _local_ws_admin(principal):
                return _deny(403, "ws_admin_required")
            return _local_scope(WS_DEFAULT)
        within = (headers.get(SCOPE_HEADER) or "").strip() or None
        workspace = workspace_id(params.get("workspace_id")) if cls in _PATH_CLASSES else request_workspace(headers)
        return await run_in_threadpool(self._resolve, principal, cls, need, workspace, within, params)

    def _resolve_local(self, principal: dict, cls: str, workspace: str, params: dict):
        """Local mode with the hierarchy on: the shared decision (Rust membership and workspace admin over the
        principal's stored facts) for a class that names a workspace, with one organization. The local scope of that
        workspace, or the denial; `_NO_FACTS` when there is no database to ask (the single implicit workspace then).
        Raises when the hierarchy cannot be read (the caller denies)."""
        db = self._get_db()
        if db is None or not hasattr(db, "_pool") or not hasattr(db, "mirror_users"):  # no database with the catalog tables
            return _NO_FACTS
        import psycopg
        with db._pool.connection() as conn:
            if conn is None:
                return _NO_FACTS
            try:
                snap = self._ws_cache.get(conn)
                _who, who2 = principal_of(conn, principal)
                outside = other_org_workspaces(conn, who2)
            except psycopg.errors.UndefinedTable:  # a database the hierarchy was never created in: no workspaces yet
                conn.rollback()
                return _NO_FACTS
            conn.rollback()
        if cls in _PATH_CLASSES:
            refused = check_workspace_class(snap, who2, principal, cls, params.get("workspace_id"), outside)
            return refused if refused is not None else _local_scope(workspace)
        if not workspace or workspace in outside or not is_member(snap, who2, workspace):
            return _missing_run() if cls in (RUN, RUN_PAIR) else _deny(404, "workspace_not_found")
        return _local_scope(workspace)

    async def _websocket(self, scope: Any, receive: Any, send: Any) -> None:
        """Sockets get the same classes as requests; any denial (org-wide, a foreign run, an unreadable catalog) is
        accept-and-close 4403, as access.AccessControl refuses a forbidden socket, and the app is never called."""
        from starlette.requests import HTTPConnection
        hit = route_for(self._routes_app, scope)
        cls = scope_class(hit)
        principal = (scope.get("state") or {}).get("user")
        permission = permission_for(hit)
        if hit and hit[1] in _AGGREGATE_ONLY_WS and principal:
            ws = request_workspace(HTTPConnection(scope).headers)
            if await run_in_threadpool(self._is_aggregate_only, ws) and not await run_in_threadpool(is_custodian, HTTPConnection(scope), ws):
                message = await receive()
                if message.get("type") == "websocket.connect":
                    await send({"type": "websocket.close", "code": 1008, "reason": "aggregate_only"})
                return
        if self._mode == "local" or cls in (GLOBAL, CATALOG) or permission in (None, PUBLIC) or not principal:
            await self.app(scope, receive, send)
            return
        try:
            resolved = await self._decide(scope, HTTPConnection(scope).headers, principal, cls, permission)
        except Exception as e:  # no database, unreadable hierarchy: deny
            logger.warning("scope check failed: %s", type(e).__name__)
            resolved = None
        if resolved is None or isinstance(resolved, JSONResponse):
            message = await receive()
            if message.get("type") == "websocket.connect":
                await send({"type": "websocket.accept"})
                await send({"type": "websocket.close", "code": WS_FORBIDDEN, "reason": "status=4403 scope"})
            return
        reset = _scope.set({**resolved, "cls": cls})  # the class: rls.tenant_scope gives org routes the org scope
        try:
            await self.app(scope, receive, send)
        finally:
            _scope.reset(reset)

    async def dispatch(self, request: Any, call_next: Any) -> Any:
        return await self._stamp_epoch(request, await self._dispatch(request, call_next))

    async def _dispatch(self, request: Any, call_next: Any) -> Any:
        hit = route_for(self._routes_app, request.scope)
        permission = permission_for(hit)
        cls = scope_class(hit)
        principal = getattr(request.state, "user", None)
        request.state.cc_scope_guard = self  # for is_custodian (the guard owns the catalog cache and the mode)
        va_denied = await self._view_as_step(request, hit, principal)  # view as: read-only, validated against the session
        if va_denied is not None:
            return va_denied
        view_denied = await self._role_view_step(request, hit, principal)  # role-based views: narrowing only
        if view_denied is not None:
            return view_denied
        pending = getattr(request.state, "cc_delegated_pending", None)  # AccessControl deferred a role refusal
        if pending is None and (cls in (GLOBAL, CATALOG) or permission in (None, PUBLIC, RUNTIME) or not principal):
            return await call_next(request)
        level_denied, level_scope = await self._level_step(request, hit, cls, principal) if pending is None else (None, None)
        if level_denied is not None:
            return level_denied
        if level_scope is not None:  # a department or org request: its own privacy gates ran in the step
            reset = _scope.set({**level_scope, "cls": cls})
            try:
                return await call_next(request)
            finally:
                _scope.reset(reset)
        denied = await self._aggregate_only_denial(request, hit)  # privacy gates first: delegation never bypasses
        if denied is not None:
            return denied
        population = await self._population_family(request, hit)  # S9: aggregate routes of a too-small workspace
        if population == "deny":
            return _deny(403, "aggregate_only_population")
        try:
            resolved = await self._decide(request.scope, request.headers, principal, cls, permission)
        except Exception as e:  # no database, unreadable hierarchy: deny
            logger.warning("scope check failed: %s", type(e).__name__)
            return _deny(503, "scope_unavailable", "the catalog could not be read; nothing is shown")
        if pending is not None or (isinstance(resolved, JSONResponse) and resolved.status_code in (403, 404)):
            resolved = await self._delegated(request, hit, principal, resolved, pending)
        if isinstance(resolved, JSONResponse):
            return resolved
        reset = _scope.set({**resolved, "cls": cls})  # the class: rls.tenant_scope gives org routes the org scope
        try:
            response = await call_next(request)
        finally:
            _scope.reset(reset)
        if population == "blank":
            return await _blanked(response)
        return response

    async def _view_as_step(self, request: Any, hit: Any, principal: Any) -> Optional[JSONResponse]:
        """View as (`X-CC-View-As: <session>`, view_as.py): the session must be the signed-in person's own, not ended and
        not expired, else 403 `view_as_expired` (the page ends the preview); while it runs every write is 403
        `view_as_read_only`. The session is kept in `request.state.cc_view_as` for the leveled reads and the levels route.
        The header is ignored on a local install (one level, nothing to preview) and without a person. None: carry on."""
        from context_compiler import view_as
        request.state.cc_view_as = None
        sid = request.headers.get(view_as.HEADER)
        if not sid or self._mode == "local" or not principal or hit is None or hit[0] == "MOUNT":
            return None
        own = hit[1] == "/api/me/view-as" or hit[1] == "/api/auth/logout"  # the preview's own routes, and signing out
        actor = str(principal.get("sub") or "")
        try:
            session, expired = await run_in_threadpool(self._view_as_session, sid, actor)
        except Exception as e:  # noqa: BLE001 - a preview that cannot be checked is refused, never assumed
            logger.warning("view-as check failed: %s", type(e).__name__)
            return _deny(503, "scope_unavailable", "the preview could not be checked; nothing is shown")
        if expired is not None:
            await run_in_threadpool(self._view_as_expired_audit, request, actor, sid, expired)
        if session is None:
            return None if own else _deny(403, "view_as_expired", "the preview ended; exit it to carry on")
        request.state.cc_view_as = session
        if request.method not in view_as.READ_METHODS and not own:
            return _deny(403, "view_as_read_only", "you are viewing as another role; this view is read-only")
        return None

    def _view_as_session(self, sid: str, actor: str):
        """(active session or None, the description of a session this call found expired and ended, or None). Blocking."""
        from context_compiler import view_as
        db = self._get_db()
        if db is None:
            raise RuntimeError("no database")
        with db._pool.connection() as conn:
            s = view_as.active(conn, sid, actor)
            return s, (None if s else view_as.expire_if_due(conn, sid, actor))

    def _view_as_expired_audit(self, request: Any, actor: str, sid: str, ended: dict) -> None:
        from context_compiler import view_as
        client = getattr(request, "client", None)
        try:
            self._get_db().log_audit("view_as_expire", sid, client.host if client else "", request.headers.get("user-agent", ""),
                                     actor=actor, detail=view_as.audit_detail("expire", ended["target"], ended["label"], sid))
        except Exception as e:  # noqa: BLE001 - the session has ended either way
            logger.warning("view-as expiry audit failed: %s", type(e).__name__)

    async def _level_step(self, request: Any, hit: Any, cls: str, principal: Any):
        """View levels (X-CC-Level, spec 2026-11-23 D3/D8). `(denial, None)`: refused; `(None, scope)`: a department,
        org or department-granted workspace request, resolved; `(None, None)`: no header, a route class the header
        does not apply to, or a workspace request the ordinary membership path decides (today's behaviour exactly,
        404 for a workspace the person is not in)."""
        from context_compiler import view_level
        req = view_level.parse_header(request.headers)
        preview = getattr(request.state, "cc_view_as", None)  # view as: the previewed role's reads, never a fall-through
        if req is None and preview is not None and hit is not None and tuple(hit) in view_level.LEVELED_ROUTES:
            req = {"level": "", "department": ""}  # no header while previewing: the previewed role's default level
        org_class_leveled = cls == ORG and hit is not None and tuple(hit) in view_level.LEVELED_ROUTES  # S5: ORG pages whose rows carry a run
        if req is None or not principal or hit is None or (cls not in (RUNS_LIST, WORKSPACE) and not org_class_leveled):
            return None, None
        level = req["level"]
        if level not in view_level.LEVELS and not (preview is not None and level == ""):
            return _deny(403, "level_not_allowed", "unknown level"), None
        if self._mode == "local":  # one org, one department, one workspace: the levels collapse to the person's role
            if level == "workspace":
                return None, None
            return _deny(403, "level_not_allowed", "this install has one level"), None
        page = view_level.LEVELED_ROUTES.get(tuple(hit))
        if page is None:
            if level == "workspace":
                return None, None
            if level == "user":
                return _deny(403, "level_not_allowed", "this page has no personal level"), None
            return _deny(403, "level_not_supported", "this page answers at the workspace level only"), None
        workspace = request_workspace(request.headers)
        if preview is not None and (preview.get("target") or {}).get("kind") in ("workspace_admin", "member"):
            workspace = str(preview["target"].get("workspace") or "")  # a workspace role previews its one workspace
        try:
            out = await run_in_threadpool(self._level_resolve, principal, page, req, workspace, preview)
        except Exception as e:  # noqa: BLE001 - no database, unreadable hierarchy: deny
            logger.warning("view level check failed: %s", type(e).__name__)
            return _deny(503, "scope_unavailable", "the view level could not be resolved; nothing is shown"), None
        res, snap, who, who2, namespaces = out
        if not res.get("ok"):
            return _deny(503 if res.get("denied") == "engine_unavailable" else 403, res.get("denied") or "level_not_allowed"), None
        sel = res.get("selected")
        if res.get("denied") or not sel:
            if level == "workspace" and preview is None:  # a workspace outside the person's grants: as today (404, or an empty list)
                return None, None
            return _deny(403, "level_not_allowed", "you do not hold this level here"), None
        if preview is not None:
            level = str(sel.get("level") or level)
        org_admin = permissions.org_admin(str((principal or {}).get("role") or ""))
        if level == "workspace" and sel.get("via") == "member" and preview is None and not (org_class_leveled and org_admin):
            return None, None  # the ordinary membership path decides (an ORG-class page keeps saying org_wide_view to a member)
        if level == "user" and tuple(hit) not in view_level.OWN_ROWS_ROUTES:  # no row of this route is attributed to a person
            return _deny(403, "level_not_allowed", "this page has no personal level"), None
        wss = [str(w) for w in sel.get("workspace_ids") or []]
        if is_aggregate_only_route(hit):  # stored rows of an aggregate-only workspace: its custodians only
            by_role = role_aggregate_only(getattr(request.state, "cc_role_view", None))
            hidden = set(wss) & set(await run_in_threadpool(self._aggregate_only_workspaces))
            if by_role or (hidden and (preview is not None or not await run_in_threadpool(lambda: all(is_custodian(request, w) for w in hidden)))):
                return _deny(403, "aggregate_only"), None
        if preview is not None:  # a previewed role holds the org level only when the target is the org role
            org_admin = (preview.get("target") or {}).get("kind") == "org"
        scope = {"mode": "shared", "workspace": "", "selected": level, "all": False, "namespaces": namespaces,
                 "snapshot": snap, "principal": who, "principal2": who2, "workspaces": wss, "level": level,
                 "department": ",".join(sel.get("department_ids") or []) if level != "org" else "",
                 "org_wide": level == "org" and org_admin}
        if level == "user":  # "my runs": the person's own workspaces, only the runs recorded under their name (S8)
            scope["owner"] = str(principal.get("sub") or "")
            scope["department"] = ""
            return None, scope
        if not org_admin:  # a grant by delegation (D6): the tenant role reads exactly these workspaces
            scope["delegated"] = {"action": view_level.METRICS_ACTION, "held_as": "department_admin",
                                  "departments": list(sel.get("department_ids") or [])}
            scope["delegated_workspaces"] = wss
        return None, scope

    def _level_resolve(self, principal: dict, page: str, req: dict, workspace: str, preview: Any = None):
        """(resolver answer, snapshot, who, who2, namespaces of a set) for one level request. Blocking."""
        from context_compiler import view_level
        db = self._get_db()
        if db is None:
            raise RuntimeError("no database")
        with db._pool.connection() as conn:
            snap = self._snap_cache.get(conn)
            who, who2 = principal_of(conn, principal)
            outside = other_org_workspaces(conn, who2)
            facts = view_level.gather_facts(conn, snap, principal, who2, outside, attribution=True)
            if preview is not None:  # the previewed role's facts (Rust view_as); the same resolver then answers for it
                from context_compiler import view_scopes_api
                facts = view_scopes_api.preview_facts(facts, preview)
            res = view_level.resolve(page, facts, req["level"], req["department"], workspace)
            ns = view_level.all_namespace_ids(conn) if (res.get("selected") or {}).get("level") in ("org", "department", "workspace", "user") else []
            conn.rollback()
        return res, snap, who, who2, ns

    async def _population_family(self, request: Any, hit: Any) -> Optional[str]:
        """'blank' or 'deny' when `hit` is a population-gated route (population_gate) of an aggregate-only workspace
        below its minimum and the caller is not a custodian of it; else None (every other mode: never consulted)."""
        from context_compiler import population_gate
        fam = population_gate.family(hit)
        if fam is None:
            return None
        workspace = request_workspace(request.headers)
        if not await run_in_threadpool(self._is_aggregate_only, workspace):
            return None
        if not await run_in_threadpool(population_gate.is_below, self._get_db, workspace):
            return None
        if await run_in_threadpool(is_custodian, request, workspace):
            return None
        return fam

    async def _delegated(self, request: Any, hit: Any, principal: dict, resolved: Any, pending: Any):
        """The delegated-access step (D-E1b): a request the role or the class refused reaches the handler only when
        the Rust delegated decision allows the route's action on the resource named in the path (delegated_access).
        Otherwise the answer is today's refusal, or the Rust reason when the caller holds a delegation. `pending` is
        AccessControl's deferred role refusal (answered unchanged when not admitted)."""
        from context_compiler import delegated_access as da
        refusal = JSONResponse(status_code=403, content=pending) if pending is not None else resolved
        entry = da.route_action(hit)
        if entry is None or (self._mode == "local" and not self._ws) or not principal:
            return refusal
        body = await request.body() if da.reads_body(hit) else None
        params = _path_params(self._routes_app, request.scope)
        try:
            out = await run_in_threadpool(self._admit, principal, hit, params, body, request.state)
        except Exception as e:  # noqa: BLE001 - no facts: no delegated authority
            logger.warning("delegated check failed: %s", type(e).__name__)
            return refusal
        if out is None:
            return refusal
        verdict, base = out
        if not verdict["allowed"]:
            return _deny(403, verdict["reason"]) if da.holds_any(verdict["actor"]["scopes"]) else refusal
        request.state.cc_delegated = {k: verdict.get(k) for k in (
            "action", "held_as", "lineage", "departments", "workspaces", "org_wide")}
        return {**base, "delegated": request.state.cc_delegated, "delegated_workspaces": verdict["workspaces"]}

    def _admit(self, principal: dict, hit: Any, params: dict, body: Optional[bytes], state: Any = None):
        """(verdict, base scope) or None; writes the `delegated_allow` audit row for an allow (no row, no allow)."""
        from context_compiler import delegated_access as da
        db = self._get_db()
        if db is None:
            return None
        with db._pool.connection() as conn:
            snap = self._snap_cache.get(conn)
            who, who2 = principal_of(conn, principal)
            verdict = da.admit(conn, principal, hit, params, body, lambda ws: catalog.ws_admin(snap, who2, ws), state)
            conn.rollback()
        if verdict is None:
            return None
        reason = da.field_refusal(hit, verdict, body) if verdict["allowed"] else None
        if reason:  # a lifecycle field (workspace status) needs a department or org admin
            verdict = {**verdict, "allowed": False, "reason": reason}
        if verdict["allowed"]:
            try:
                db.log_audit("delegated_allow", da.resource_of(verdict), "", "", actor=str(principal.get("sub") or ""),
                             detail=da.audit_detail(verdict))
            except Exception as e:  # noqa: BLE001 - an allow that cannot be audited is refused
                logger.warning("delegated audit failed: %s", type(e).__name__)
                return None
        ws = params.get("workspace_id") or ""
        base = {"mode": self._mode, "workspace": ws, "selected": ws, "all": False, "namespaces": [], "snapshot": snap,
                "principal": who, "principal2": who2, "org_wide": False}
        return verdict, base

    def _resolve(self, principal: dict, cls: str, need: str, workspace: str, within: Optional[str], params: dict):
        from context_compiler import catalog_store as store
        db = self._get_db()
        if db is None:
            raise RuntimeError("no database")
        run_id = params.get("run_id") if cls == RUN else None
        pair = [i for i in params.get("run_ids") or [] if _UUID.match(i)] if cls == RUN_PAIR else []
        with db._pool.connection() as conn:
            snap = self._cache.get(conn)
            who, who2 = principal_of(conn, principal)
            outside = other_org_workspaces(conn, who2)
            multi = cls in (ORG, INSTALL) and several_orgs(conn)
            install_ok = multi and install_admin_ok(conn, principal)
            ns = run_ws = None
            if run_id and _UUID.match(run_id):
                ns, run_ws = store.namespace_of_run(conn, run_id), store.workspace_of_run(conn, run_id)
            pair_facts = [(store.namespace_of_run(conn, i), store.workspace_of_run(conn, i)) for i in pair]
            conn.rollback()
        base = {"mode": "shared", "workspace": workspace, "selected": within or workspace, "all": False,
                "namespaces": [], "snapshot": snap, "principal": who, "principal2": who2, "org_wide": False}
        if cls in (ORG, INSTALL):
            if not catalog.decide(snap, who, catalog.ORG_DEFAULT, need)["allowed"]:
                return _deny(403, "org_wide_view", "this view covers the whole organization; ask an admin")
            if cls == INSTALL and multi and not install_ok:  # an org admin is not the install admin once there are two orgs
                return _deny(403, "install_admin_required", INSTALL_ADMIN_DETAIL)
            # for handlers that are install-wide for some inputs only (install_admin_refusal)
            return {**base, "org_wide": True, "several_orgs": multi, "install_admin": install_ok,
                    "principal_sub": str(principal.get("sub") or "")}
        if cls == RUN:
            if ns is None:  # malformed id: the handler answers 400 as before
                return base
            if (run_ws != workspace or workspace in outside
                    or not catalog.ws_decide(snap, who2, workspace, ns, need)["allowed"]):
                return _missing_run()
            return base
        if cls == RUN_PAIR:
            if len(pair) != 2:  # a malformed id: the handler answers 400 as before
                return base
            for pns, pws in pair_facts:  # each id as the RUN class decides it; one failure answers for both alike
                if (pns is None or pws != workspace or workspace in outside
                        or not catalog.ws_decide(snap, who2, workspace, pns, need)["allowed"]):
                    return _missing_run()
            return base
        if cls in (RUNS_LIST, WORKSPACE):  # a non-member, an unknown workspace or selection: no namespaces
            seen = bool(workspace) and workspace not in outside  # another organization's workspace: as an unknown one
            vis = catalog.ws_visible(snap, who2, workspace, within, need) if seen else {"namespaces": []}
            org_wide = seen and cls == WORKSPACE and catalog.decide(snap, who, catalog.ORG_DEFAULT, need)["allowed"]
            return {**base, "namespaces": vis["namespaces"], "org_wide": org_wide}
        if cls == STREAM:
            return {**base, "stream": {**stream_access(snap, who, who2, outside), "version": snap.version}}
        if cls in _PATH_CLASSES + (ACCOUNT,):
            refused = check_workspace_class(snap, who2, principal, cls, params.get("workspace_id"), outside)
            return refused if refused is not None else base
        return base


async def _blanked(response: Any) -> Any:
    """A 200 JSON answer with its figures removed (population_gate.blank_body); anything else is replaced by an empty
    blanked object, never passed through."""
    import json
    from context_compiler import population_gate
    if getattr(response, "status_code", 500) != 200:
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    try:
        payload = json.loads(body or b"null")
    except ValueError:
        payload = {}
    return JSONResponse(population_gate.blank_body(payload), status_code=200)
