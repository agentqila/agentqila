"""Who may call which dashboard route.

Every route declares exactly one permission in ROUTE_PERMISSIONS, keyed by (METHOD, path template); a WebSocket
route's METHOD is "WS". A route that is not listed is refused for everyone, admins included (deny by default), and
that holds for WebSocket connections too (closed with 4401 unauthenticated / 4403 forbidden, never handed to the
app); test_every_route_declares_a_permission keeps the table and the app in step. Roles map to permissions in
auth.Role.PERMISSIONS and are checked with Role.has_permission.

Credentials, in order: the push token (role pusher), the dashboard API key (admin), a signed token whose user still
exists and is active (the store's current role, never the token's claim). The token comes from
`Authorization: Bearer`, or, for GET /api/events and the WebSocket routes in COOKIE_PATHS only (a browser
EventSource or WebSocket cannot send headers), from the HttpOnly session cookie set at sign-in (one cookie per path,
so it is never sent anywhere else). Never from a query string. Every WebSocket connection must also carry an Origin
equal to its own scheme, host and port (a cross-site page in the user's browser is refused, on loopback too). A local
request (security.is_local_request) may POST /api/push without a token; nothing else is relaxed anywhere.

Permissions: public · read (metrics) · content (stored prompt/response/tool text, transcripts) · write (operational
changes) · delete (data removal) · config (settings, rules, channels, configuration) · users · audit · restore
(decrypting vault tokens) · push · token (hold a workspace access token; every account role, never pusher).

`runtime` (C3 R3 embedded SDK, runtime_api.py): the control-plane routes an embedded host calls with a AQ token. No
dashboard credential is read for them (like `public`); each handler authenticates the AQ token itself with the
proxy's resolver and answers 404 outside shared mode. No role holds it, so a dashboard session never reaches them as
a principal.
"""
from __future__ import annotations

import hmac
import os
import time
from types import SimpleNamespace
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Mapping, Optional
from urllib.parse import urlsplit

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.routing import Match, Mount

from context_compiler.dashboard import permissions
from context_compiler.dashboard import auth as _auth
from context_compiler.dashboard.auth import Role, session_current, verify_token
from context_compiler.dashboard.security import client_ip, host_allowed, is_local_request

PUBLIC = "public"
RUNTIME = "runtime"
COOKIE_NAME = "cc_session"
COOKIE_PATH = "/api/events"
#: The browser session for every API call: HttpOnly (no script can read it), SameSite=Strict, scoped to /api. The page keeps no copy
#: of the token. A call that authenticates by this cookie and changes something must also carry `X-CC-CSRF: 1`: a cross-site page
#: can neither send the Strict cookie nor add a header, so it cannot forge one. A bearer header (a script, a personal API key)
#: is not affected: it needs neither.
API_COOKIE_NAME = "cc_api"
API_COOKIE_PATHS = ("/api", "/v1")  # /v1/debug/* are dashboard routes too; the two paths are disjoint, so a request meets one cookie
CSRF_HEADER = "x-cc-csrf"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
WS = "WS"  # the METHOD of a WebSocket route in ROUTE_PERMISSIONS
WS_COOKIE_PATHS = ("/api/breakpoints/ws",)
#: Sign-out reads the cookie scoped to its own path, so the server can revoke the token although the page has already
#: dropped its copy. The cookie authenticates nothing on this path (bearer_from never reads it here).
LOGOUT_COOKIE_PATH = "/api/auth/logout"
COOKIE_PATHS = (COOKIE_PATH,) + WS_COOKIE_PATHS + (LOGOUT_COOKIE_PATH,)  # each gets its own cookie scoped to exactly that path
WS_UNAUTHENTICATED = 4401
WS_FORBIDDEN = 4403
WS_RATE_LIMITED = 4429
WS_BAD_HOST = 4400  # Host header not in the allowlist (HostAllowlist)
PUBLIC_MOUNTS = frozenset({"/static", "/assets"})
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
#: Liveness and readiness probes: never counted by the rate limiter (an orchestrator must not restart a replica, or a
#: balancer drop it, because its address ran out of budget). Every other public route is counted.
RATE_EXEMPT = frozenset({("GET", "/api/live"), ("GET", "/api/ready")})
#: Addresses the rate limiter remembers at once; past it, finished windows are dropped, then the oldest entries.
RATE_TABLE_CAP = 20000
MAX_BODY_ENV = "CC_DASHBOARD_MAX_BODY_BYTES"
DEFAULT_MAX_BODY_BYTES = 10 * 1024 * 1024  # the same ceiling as deploy/nginx/cc.conf.template (client_max_body_size 10m)
TOO_LARGE_CODE = "request_too_large"

ROUTE_PERMISSIONS: dict[tuple[str, str], str] = {
    ('GET', '/api/account/departments'): 'read',
    # delegated administration (D-E1): `read` at the door; the handler's Rust delegated decision is the gate
    ('GET', '/api/account/me/scopes'): 'read',
    ('GET', '/api/account/delegations'): 'read',
    ('POST', '/api/account/delegations'): 'read',
    ('DELETE', '/api/account/delegations/{delegation_id}'): 'read',
    ('GET', '/api/account/departments/{department_id}/delegations'): 'read',
    ('POST', '/api/account/departments/{department_id}/delegations'): 'read',
    ('DELETE', '/api/account/departments/{department_id}/delegations/{delegation_id}'): 'read',
    ('GET', '/api/account/departments/{department_id}/policy'): 'read',
    ('PUT', '/api/account/departments/{department_id}/policy'): 'config',
    ('GET', '/api/account/workspaces/{workspace_id}/department-preview/{department_id}'): 'read',
    ('POST', '/api/account/departments'): 'config',
    ('GET', '/api/account/sample-org'): 'config',  # the sample organization: administrators only
    ('POST', '/api/account/sample-org'): 'config',
    ('DELETE', '/api/account/sample-org'): 'config',
    ('GET', '/api/account/split-by-client'): 'config',  # split a workspace by client: administrators only
    ('POST', '/api/account/split-by-client'): 'config',
    ('POST', '/api/account/split-by-client/undo'): 'config',
    ('PATCH', '/api/account/departments/{department_id}'): 'config',
    ('PUT', '/api/account/workspaces/{workspace_id}/department'): 'config',
    ('POST', '/api/account/onboarding/workspace'): 'config',
    ('POST', '/api/account/workspaces/{workspace_id}/applications/{application_id}/runs-access'): 'config',
    ('GET', '/api/w/{workspace_id}/department'): 'read',
    ("GET", "/api/assurance/{kind}"): "read",
    ("GET", "/api/assurance/{kind}/{object_id}"): "content",
    ("POST", "/api/assurance/registry/{kind}"): "config",
    ("POST", "/api/assurance/registry/{kind}/{object_id}/{action}"): "config",
    ("POST", "/api/assurance/replay/{workflow_id}/{version_id}"): "write",
    ("POST", "/api/assurance/rollouts"): "config",
    ("POST", "/api/assurance/peers"): "config",
    ("POST", "/api/assurance/peers/{object_id}/proof"): "config",
    ("POST", "/api/assurance/peers/{object_id}/{action}"): "config",
    ("POST", "/api/assurance/rollouts/{object_id}/{action}"): "config",
    ("POST", "/api/assurance/receipts/{kind}/{object_id}"): "write",
    # pages, sign-in
    ("GET", "/"): PUBLIC,
    ("GET", "/{path:path}"): PUBLIC,
    ("POST", "/api/auth/login"): PUBLIC,
    # one-time sign-in link (signin_link.py): issuing needs a signed-in admin on loopback; using it authenticates itself
    ("POST", "/api/auth/signin-link"): "config",
    ("GET", "/auth/signin-link"): PUBLIC,
    ("POST", "/api/auth/logout"): PUBLIC,
    # OIDC single sign-on (oidc_api.py): they authenticate themselves; local mode answers 404
    ("GET", "/auth/oidc/start"): PUBLIC,
    ("GET", "/auth/oidc/callback"): PUBLIC,
    ("POST", "/api/auth/oidc/exchange"): PUBLIC,
    ("GET", "/api/auth/sso"): PUBLIC,
    ("GET", "/api/live"): PUBLIC,  # liveness, no sign-in (balancer / orchestrator probe)
    ("GET", "/api/ready"): PUBLIC,  # readiness: database, schema, core binding; codes only
    # SCIM 2.0 (scim_api.py): the SCIM bearer token is checked by the handlers themselves; local mode answers 404
    ("GET", "/scim/v2/Users"): PUBLIC,
    ("POST", "/scim/v2/Users"): PUBLIC,
    ("GET", "/scim/v2/Users/{user_id}"): PUBLIC,
    ("PUT", "/scim/v2/Users/{user_id}"): PUBLIC,
    ("PATCH", "/scim/v2/Users/{user_id}"): PUBLIC,
    ("DELETE", "/scim/v2/Users/{user_id}"): PUBLIC,
    ("GET", "/scim/v2/Groups"): PUBLIC,
    ("POST", "/scim/v2/Groups"): PUBLIC,
    ("GET", "/scim/v2/Groups/{group_id}"): PUBLIC,
    ("PUT", "/scim/v2/Groups/{group_id}"): PUBLIC,
    ("PATCH", "/scim/v2/Groups/{group_id}"): PUBLIC,
    ("DELETE", "/scim/v2/Groups/{group_id}"): PUBLIC,
    ("GET", "/scim/v2/ServiceProviderConfig"): PUBLIC,
    ("GET", "/scim/v2/ResourceTypes"): PUBLIC,
    ("GET", "/scim/v2/Schemas"): PUBLIC,

    # OAuth token endpoint (oauth_api.py): the client authenticates itself; local mode answers 404
    ("POST", "/oauth/token"): PUBLIC,  # also the aws-iam and workload-oidc grants (workload_api.py)
    ("POST", "/oauth/device"): PUBLIC,
    ("POST", "/api/oauth/device/approve"): "token",
    # Embedded SDK control plane (runtime_api.py): the handlers authenticate the AQ token; local mode answers 404
    ("GET", "/api/runtime/keys"): RUNTIME,
    ("GET", "/api/runtime/policy"): RUNTIME,
    ("GET", "/api/runtime/application"): "runtime",
    ("GET", "/api/runtime/skills"): "runtime",
    ('POST', '/api/runtime/agents/heartbeat'): RUNTIME,
    ('POST', '/api/runtime/application/proposals'): RUNTIME,
    ('POST', '/api/runtime/agent/proposals'): RUNTIME,
    ('GET', '/api/w/{workspace_id}/agent-status'): 'read',
    ("POST", "/api/runtime/application/evaluate"): RUNTIME,
    ("GET", "/api/runtime/epoch"): RUNTIME,
    ("POST", "/api/runtime/lease"): RUNTIME,
    ("POST", "/api/runtime/records"): RUNTIME,
    # Observe-only sources (spec 2026-12-03): the handlers authenticate the application token; the OTLP routes also answer
    # in local mode (a token is always required), the Bedrock routes in shared mode only
    ("POST", "/api/runtime/managed/bedrock/tool-check"): RUNTIME,
    ("POST", "/api/runtime/managed/bedrock/traces"): RUNTIME,
    ("POST", "/v1/traces"): RUNTIME,
    ("POST", "/api/otlp/v1/traces"): RUNTIME,
    ("POST", "/api/otlp/v1/steps"): RUNTIME,  # span-SDK steps (same credential and limits class as the OTLP trace route)
    ("POST", "/api/runtime/evaluations"): RUNTIME,
    # Identity administration (identity_admin_api.py): org admins; local mode answers 404
    ("GET", "/api/account/identity/service-principals"): "users",
    ("POST", "/api/account/identity/service-principals"): "users",
    ("DELETE", "/api/account/identity/service-principals/{client_id}"): "users",
    ("PUT", "/api/account/identity/service-principals/{principal_id}/owner"): "users",
    ("GET", "/api/account/identity/settings"): "config",
    ("PUT", "/api/account/identity/settings"): "config",
    ("GET", "/api/account/identity/group-mappings"): "users",
    ("PUT", "/api/account/identity/group-mappings/{group_id}/{workspace_id}"): "users",
    ("DELETE", "/api/account/identity/group-mappings/{group_id}/{workspace_id}"): "users",
    ("GET", "/api/account/identity/role-mappings"): "users",
    ("PUT", "/api/account/identity/role-mappings/{group_id}"): "users",
    ("DELETE", "/api/account/identity/role-mappings/{group_id}"): "users",
    ("POST", "/api/account/identity/scim-token"): "config",
    ("GET", "/api/account/identity/break-glass"): "config",
    ("PUT", "/api/account/identity/break-glass/{username}"): "config",
    ("DELETE", "/api/account/identity/break-glass/{username}"): "config",
    # Automatic identity (identity_sync_api.py): org admins; the mapping routes also let a department admin map into their department (decided in the handler)
    ("GET", "/api/account/identity/auto/config"): "config",
    ("PUT", "/api/account/identity/auto/config"): "config",
    ("POST", "/api/account/identity/auto/test"): "config",
    ("GET", "/api/account/identity/auto/groups"): "config",
    ("POST", "/api/account/identity/auto/preview"): "config",
    ("POST", "/api/account/identity/auto/apply"): "config",
    ("GET", "/api/account/identity/auto/runs"): "config",
    ("GET", "/api/account/identity/auto/mappings"): "read",
    ("POST", "/api/account/identity/auto/mappings"): "read",
    ("DELETE", "/api/account/identity/auto/mappings/{mapping_id}"): "read",
    # Connectors (connector_api.py, C3 R3 Databricks mirror): org admins; local mode answers 404
    ("GET", "/api/account/connectors"): "config",
    ("POST", "/api/account/connectors"): "config",
    ("GET", "/api/account/connectors/{connector_id}"): "config",
    ("PATCH", "/api/account/connectors/{connector_id}"): "config",
    ("DELETE", "/api/account/connectors/{connector_id}"): "config",
    ("POST", "/api/account/connectors/{connector_id}/sync"): "config",
    ("GET", "/api/account/connectors/{connector_id}/runs"): "config",
    ("GET", "/api/account/connectors/{connector_id}/unmatched"): "config",
    # CapMesh registry (capmesh_api.py): configuration and status are org-admin `config`; the department view `read`
    ("GET", "/api/account/capmesh"): "config",
    ("PUT", "/api/account/capmesh"): "config",
    ("POST", "/api/account/capmesh/sync"): "config",
    ("GET", "/api/account/capmesh/status"): "config",
    ("GET", "/api/account/capmesh/capabilities"): "config",
    ("GET", "/api/account/capmesh/capabilities/{asset_id}/used-by"): "config",
    ("GET", "/api/account/departments/{department_id}/capmesh/capabilities"): "read",
    # live events
    ("GET", "/api/events"): "read",
    ("GET", "/api/sse-clients"): "read",
    ("POST", "/api/push"): "push",
    ("WS", "/api/breakpoints/ws"): "write",  # resume edits a held breakpoint's text
    ("GET", "/api/breakpoints/events"): "read",
    # debug mode: forwarded to the proxy, which checks the caller's debug privileges (404 unless CC_PROXY_DEBUG=1)
    ("GET", "/v1/debug/breakpoints"): "run.debug.list",
    ("POST", "/v1/debug/breakpoints"): "write",
    ("GET", "/v1/debug/paused"): "run.debug.list",
    ("POST", "/v1/debug/paused/{held_id}/{action}"): "write",
    # accounts and audit
    ("GET", "/api/auth/me"): "read",
    # Profile page (profile_api.py): the caller's own account only (no username in the path), so every role that reads may
    ("PUT", "/api/account/org-name"): "config",  # rename the organization (org_tree_api.py; Rust validates, audited)
    ("GET", "/api/account/org-tree"): "read",  # the organization tree (org_tree_api.py): Rust filters it to what the caller may see
    ("GET", "/api/account/scope-prefs"): "read",  # the caller's own sidebar preferences (scope_prefs_api.py)
    ("PUT", "/api/account/scope-prefs"): "read",  # writes only the caller's own document (their own preferences), like POST /api/onboarding
    ("GET", "/api/account/levels"): "users",  # the Level column of Admin > Users and Groups (view_scopes_api.py)
    ("GET", "/api/me/view-scopes"): "read",  # view levels (view_scopes_api.py): the levels the caller may look at a page from
    ("GET", "/api/me/view-as"): "read",  # view as (view_as_api.py): the preview session named by X-CC-View-As
    ("POST", "/api/me/view-as"): "read",  # start a preview: the handler requires an org admin and the Rust rules (own routes, no write)
    ("DELETE", "/api/me/view-as"): "read",  # end it
    ("GET", "/api/me/view"): "read",  # role-based views (role_view_api.py): the caller's own view; shared mode only
    ("GET", "/api/profile"): "read",
    ("PATCH", "/api/profile"): "read",
    ("POST", "/api/profile/password"): "read",
    ("GET", "/api/profile/api-keys"): "read",  # the caller's own personal API keys (never the secret)
    ("POST", "/api/profile/api-keys"): "read",  # mint one; refused when the caller signed in with a key itself
    ("DELETE", "/api/profile/api-keys/{key_id}"): "read",
    ("POST", "/api/profile/sessions/end-others"): "read",
    ("GET", "/api/admin/users/{username}/profile"): "users",  # an admin's read-only view of another account
    # MFA for local password accounts (mfa_api.py, F-12): enrolment authenticates with the password itself
    ("POST", "/api/auth/mfa/enrol"): PUBLIC,
    ("POST", "/api/auth/mfa/confirm"): PUBLIC,
    ("GET", "/api/auth/mfa"): "read",
    ("GET", "/api/auth/mfa-policy"): "config",
    ("PUT", "/api/auth/mfa-policy"): "config",
    ("POST", "/api/auth/users/{username}/mfa-reset"): "users",
    # SAML 2.0 single sign-on (saml_api.py): they authenticate themselves; local mode answers 404
    ("GET", "/auth/saml/start"): PUBLIC,
    ("POST", "/auth/saml/acs"): PUBLIC,
    ("GET", "/auth/saml/metadata"): PUBLIC,
    ("GET", "/api/auth/saml"): PUBLIC,
    # Identity administration, C3 hardening (saml_api.py, workload_api.py): org admins; local mode answers 404
    ("GET", "/api/account/identity/saml"): "config",
    ("PUT", "/api/account/identity/saml"): "config",
    ("POST", "/api/account/identity/saml/metadata"): "config",
    ("GET", "/api/account/identity/sso-policy"): "config",
    ("PUT", "/api/account/identity/sso-policy"): "config",
    ("GET", "/api/account/identity/workload-mappings"): "users",
    ("POST", "/api/account/identity/workload-mappings"): "users",
    ("DELETE", "/api/account/identity/workload-mappings/{mapping_id}"): "users",
    ("GET", "/api/auth/permissions"): "read",  # the action ids the signed-in role holds (the UI draws from it)
    ("GET", "/api/auth/users"): "users",
    ("POST", "/api/auth/users"): "users",
    ("PATCH", "/api/auth/users/{username}"): "users",
    ("DELETE", "/api/auth/users/{username}"): "users",
    ("POST", "/api/auth/users/{username}/password-reset"): "users",  # a new one-time password for a local account
    ("GET", "/api/admin/users"): "users",  # the consolidated Users list + summary (admin_users)
    ("GET", "/api/admin/users/{username}/access"): "users",  # a local account's level on every node (Rust effective) + its credentials
    ("GET", "/api/admin/users/{username}/history"): "users",  # audit rows about a local account
    ("GET", "/api/auth/audit"): "audit",
    ("GET", "/api/audit"): "audit",
    ("GET", "/api/audit/config-history"): "audit",  # auditor views (auditor_api): like /api/audit
    ("GET", "/api/audit/would-deny"): "audit",
    ("GET", "/api/audit/verify"): "audit",  # the audit log's hash chains: ids, counts and reason codes, never row contents
    ("GET", "/api/audit/evaluation-evidence"): "audit",
    # stored text and transcripts
    ("GET", "/api/content/{packet_id}"): "content",
    ("POST", "/api/content/{packet_id}/restore"): "restore",
    ("GET", "/api/content-storage"): "read",
    ("GET", "/api/privacy-mode"): "read",
    ("PUT", "/api/privacy-mode"): "config",  # the manage privilege: weakening is refused without it and audit-logged
    ("GET", "/api/spans/{span_id}/messages"): "content",
    ("GET", "/api/ab-tests"): "content",
    # compression-quality harness (quality_ab_api.py): stored prompts and answers; labels and the offline run write
    # outcome evaluation (eval_api.py): numbers and names are read; the labelling queue and promoting a trace are content
    ("GET", "/api/eval/overview"): "read",  # counts only: the Evaluation front door
    ("GET", "/api/eval/datasets"): "read",
    ("GET", "/api/eval/datasets/{name}/versions"): "read",
    ("POST", "/api/eval/datasets/import"): "write",
    ("POST", "/api/eval/datasets/{name}/items/from-trace"): "content",
    ("GET", "/api/eval/runs"): "read",
    ("GET", "/api/eval/runs/{run_id}"): "read",  # the judge reasons in it only with `content`
    ("GET", "/api/eval/compare"): "read",
    ("GET", "/api/eval/production"): "read",
    ("GET", "/api/eval/agentic-summary"): "read",  # counted figures with n and basis; no content
    ("POST", "/api/eval/judge/test"): "config",  # Test judge: one tiny capped call, admin click only, audited first
    ("GET", "/api/eval/probes/library"): "read",  # safety probes (E4): ids, categories, OWASP ids, descriptions; never probe text
    ("GET", "/api/eval/probes/runs"): "read",
    ("GET", "/api/eval/probes/runs/{run_id}"): "read",
    ("GET", "/api/eval/probes/compare"): "read",
    ("POST", "/api/eval/probes/run"): "config",  # run the fixed probes on an in-process target: admin click only, audited first
    ("GET", "/api/eval/calibration"): "read",
    ("GET", "/api/eval/baseline"): "read",  # the pinned baseline of a dataset: ids and names
    ("PUT", "/api/eval/baseline"): "config",  # pin or clear: workspace admin (handler), audited first
    ("POST", "/api/eval/gate"): "read",  # computes a verdict from stored scores (Rust); writes nothing; ids, names and numbers only
    # datasets and human review (eval_review_api.py, evaluation v2 E3): creating or generating a dataset is an admin act (it can
    # read stored structure and spend); approving goldens is a write; the queue, claims and labels show content, so `content`
    ("POST", "/api/eval/datasets/from-traces"): "config",
    ("POST", "/api/eval/export-traces"): "config",  # recent runs as a DeepEval / Confident AI file: same permission as dataset-from-traces; the gate is derived server-side
    ("POST", "/api/eval/import-run"): "read",  # summarise an uploaded DeepEval run: computes only, writes nothing, no judge reasons
    ("POST", "/api/eval/datasets/generate"): "config",
    ("PUT", "/api/eval/datasets/{name}/review-settings"): "config",
    ("GET", "/api/eval/review/options"): "read",
    ("GET", "/api/eval/redteam/schema"): "read",  # the Red team panel's form data: category list, own route ids, limits; sends nothing
    ("GET", "/api/eval/simulate/schema"): "read",  # the Simulations panel's form data: metrics, own route ids, turn cap; sends nothing
    ("GET", "/api/eval/review/queue"): "content",
    ("POST", "/api/eval/review/claim"): "content",
    ("POST", "/api/eval/review/assign"): "config",
    ("GET", "/api/eval/review/reviewers"): "content",
    ("POST", "/api/eval/review/goldens"): "write",
    ("POST", "/api/eval/review/labels"): "content",
    ("GET", "/api/eval/review/calibration"): "read",
    ("GET", "/api/eval/review/labels.csv"): "content",
    ("GET", "/api/eval/labels"): "content",
    ("POST", "/api/eval/labels"): "content",  # labelling needs the content the queue shows
    ("GET", "/api/quality-ab/runs"): "content",
    ("GET", "/api/quality-ab/runs/{run_id}"): "content",
    ("GET", "/api/quality-ab/agreement"): "content",
    ("GET", "/api/quality-ab/review-queue"): "content",
    ("POST", "/api/quality-ab/labels"): "config",
    ("POST", "/api/quality-ab/offline-run"): "config",
    ("POST", "/api/quality-ab/runs"): "config",  # starts a run (a real one spends, within the per-run and monthly caps)
    ("GET", "/api/quality-ab/options"): "read",  # which families / judge the server is set up for (booleans only)
    ("GET", "/api/quality-ab/budget"): "read",  # the harness budget line (numbers only)
    ("GET", "/api/prompt-scores"): "content",
    ("GET", "/api/prompt-optimizer/{span_id}"): "content",
    ("POST", "/api/context-analytics/compress-piece"): "content",
    ("GET", "/api/datasets/{dataset_id}/rows"): "content",
    ("GET", "/api/datasets/{dataset_id}/runs/{run_id}"): "content",
    ("GET", "/api/datasets/{dataset_id}/compare"): "content",
    ("GET", "/api/handoffs/sessions"): "content",
    ("GET", "/api/handoffs/session/{project}/{session_id}"): "content",
    ("GET", "/api/runs/{run_id}/handoffs"): "content",
    # configuration, settings, rules (admin)
    ("GET", "/api/config"): "config",
    ("GET", "/api/config/otel"): "config",
    ("GET", "/api/config/overview"): "config",
    ("GET", "/api/path-split"): "read",  # Overview split by run path: counts and costs by label (no content)
    ("GET", "/api/sources"): "read",  # data sources panel and header chip: states, counts, times (no content)
    # Clients & routing editor (clients_api.py): reads, validation and the matcher are read; a save or revert is config
    ("GET", "/api/connect/clients/config"): "read", ("POST", "/api/connect/clients/validate"): "read",
    ("POST", "/api/connect/clients/match"): "read", ("GET", "/api/connect/clients/versions"): "read",
    ("PUT", "/api/connect/clients/config"): "config", ("POST", "/api/connect/clients/revert"): "config",
    # upstreams editor (upstreams_api.py): every route config (credential references; the test makes an outbound call)
    **{k: "config" for k in (("GET", "/api/connect/upstreams/config"), ("POST", "/api/connect/upstreams/validate"),
                             ("PUT", "/api/connect/upstreams/config"), ("GET", "/api/connect/upstreams/versions"),
                             ("POST", "/api/connect/upstreams/revert"), ("POST", "/api/connect/upstreams/test"))},
    ("GET", "/api/connect/routing"): "read",  # Connect > Routing: profile fields and upstream ids/hosts (references, no secret)
    # anomaly detector and incidents (I-4): lists are read; acknowledge / resolve are operational writes, like a run stop
    ("GET", "/api/incidents"): "read", ("GET", "/api/incidents/summary"): "read", ("GET", "/api/incidents/{incident_id}"): "read",
    # findings workflow state (findings_api.py): reads are read; an action is an operational write, like incident ack
    ("GET", "/api/findings/state"): "read", ("GET", "/api/findings/{key}/history"): "read",
    ("POST", "/api/findings/{key}/action"): "write",
    # Action Center (actions_api.py): ranked actions and a run's actions are reads (numbers, keys and links, no content);
    # a state change is an operational write like a finding action
    ("GET", "/api/actions"): "read", ("GET", "/api/runs/{run_id}/actions"): "read",
    ("POST", "/api/actions/{key}/state"): "write",
    # preview before acting: simulates a fix over recorded request sizes (Rust) and saves the preview with the action; no content
    ("POST", "/api/actions/{key}/preview"): "read",
    # pilot / promote / apply a fix (Rust state machine, audit first) are operational writes like a state change; the example
    # request is a read (sizes and ids; content only through the existing content-capture setting)
    ("POST", "/api/actions/{key}/pilot"): "write", ("POST", "/api/actions/{key}/promote"): "write",
    ("POST", "/api/actions/{key}/apply"): "write", ("GET", "/api/actions/{key}/example-request"): "read",
    ("GET", "/api/approvals"): "read", ("GET", "/api/approvals/{request_id}"): "read",
    ("POST", "/api/approvals/{request_id}/{action}"): "write",  # the ceiling only: the real gate is registry_authz (Rust decide)
    ("POST", "/api/incidents/{incident_id}/acknowledge"): "write", ("POST", "/api/incidents/{incident_id}/resolve"): "write",
    ("GET", "/api/anomaly/detections"): "read", ("GET", "/api/anomaly/status"): "read",
    # owners and expectations (I-5): assign and the owner picker are operational (write); an expectation is a standing rule
    # that keeps a series out of the incident list for up to 180 days, so create / renew / revoke are config (admin);
    # the preview and the review list are reads
    ("GET", "/api/incidents/owners"): "write", ("POST", "/api/incidents/{incident_id}/assign"): "write",
    ("POST", "/api/incidents/{incident_id}/expect"): "config", ("GET", "/api/incidents/{incident_id}/expect/preview"): "read",
    ("GET", "/api/expectations"): "read", ("POST", "/api/expectations/{expectation_id}/revoke"): "config",
    ("POST", "/api/expectations/{expectation_id}/renew"): "config",
    ("GET", "/api/connect"): "read",  # Connect page: snippets, proxy URL, status strip (no secret, no content)
    ("GET", "/api/connect/last-seen"): "read",  # the passive check: content-free newest request of the workspace
    ("POST", "/api/connect/test"): "config",  # the optional one-request test through the proxy (confirm required)
    ("GET", "/api/config/telemetry-catalog"): "config",
    ("GET", "/api/capabilities"): "config",  # every capability id, its state and deciding level (docs/capabilities.md); read-only
    ("POST", "/api/usage/page"): "read",  # the SPA reports a page open (content-free; refused while the org setting is off)
    ("GET", "/api/usage/settings"): "read",  # is the counter on (so the SPA knows whether to report)
    ("PUT", "/api/usage/settings"): "config",  # admin: switch the page-view counter on or off
    ("GET", "/api/usage/pages"): "config",  # admin only: the counts (JSON or CSV)
    ("GET", "/api/features/map"): "read",  # the Feature Map table (Rust): ids, pillars, editions, owned pages and routes; no per-install data
    ("GET", "/api/onboarding"): "read",  # the Get started checklist for the caller
    ("POST", "/api/onboarding"): "read",  # changes only the caller's own checklist progress (their own preferences)
    ("GET", "/api/admin/flow"): "read",  # the Admin console guide: setup order and page links (a static Rust table, no per-install data)
    ("GET", "/api/system/map"): "read",  # the System map: how the pieces connect, with real status (figures and names only)
    ("GET", "/api/features/state"): "read",  # the Feature Map resolved for this install and caller (Rust feature_state)
    ("GET", "/api/features/control"): "config",  # admin: every row with its switch, state, why-disabled text and pending requests
    ("POST", "/api/features/plan"): "config",  # admin: the dependency preview of a switch (read only)
    ("POST", "/api/features/switch"): "config",  # admin: switch a feature (audit first; risky ones wait for a second approver in shared mode)
    ("POST", "/api/features/kill"): "config",  # admin: the emergency off (never needs approval)
    ("POST", "/api/features/override"): "config",  # org admin: how far down a feature may be overridden (audit first; risky: second approver)
    ("POST", "/api/features/overrides/clear"): "config",  # org admin: clear department/workspace overrides that no longer apply
    ("GET", "/api/features/requests"): "config",  # admin: switch requests and who decided them
    ("POST", "/api/features/requests/{request_id}/approve"): "config",  # a different admin approves a risky switch
    ("POST", "/api/features/requests/{request_id}/reject"): "config",
    ("POST", "/api/features/requests/{request_id}/cancel"): "config",  # the requester withdraws their own request
    # extensions (ext_api.py): the schema is a read; everything else is an admin (`config`) action, audited first; 404 while the extensions flag is off
    ("GET", "/api/extensions/schema"): "read",
    ("GET", "/api/extensions"): "config",
    ("GET", "/api/extensions/provides"): "config",
    ("POST", "/api/extensions/validate"): "config",
    ("POST", "/api/extensions/install"): "config",
    ("POST", "/api/extensions/{extension_id}/review"): "config",
    ("POST", "/api/extensions/{extension_id}/enable"): "config",
    ("POST", "/api/extensions/{extension_id}/disable"): "config",
    ("POST", "/api/extensions/{extension_id}/remove"): "config",
    ("POST", "/api/extensions/{extension_id}/kill"): "config",
    ("POST", "/api/extensions/{extension_id}/unkill"): "config",
    ("POST", "/api/extensions/requests/{state_id}/approve"): "config",
    ("POST", "/api/extensions/requests/{state_id}/reject"): "config",
    ("GET", "/api/community/catalog"): "config",  # Community catalog (admin: it feeds the install flow); works offline from the bundled seed
    ("GET", "/api/capabilities/effective"): "read",  # what is switched off (ids and levels): the UI hides it
    ("GET", "/api/guardrails/config"): "config",
    ("POST", "/api/breakpoints/configure"): "config",
    ("POST", "/api/ab/reset"): "config",
    ("PUT", "/api/guard/settings/{scope}"): "config",
    ("DELETE", "/api/guard/settings/{scope}"): "config",
    ("POST", "/api/rules"): "rules.edit",
    ("DELETE", "/api/rules/{rule_id}"): "rules.edit",
    ("POST", "/api/rules/{rule_id}/reset"): "rules.edit",
    ("POST", "/api/rules/channels"): "rules.edit",
    ("DELETE", "/api/rules/channels/{cid}"): "rules.edit",
    ("POST", "/api/rules/channels/{cid}/test"): "rules.edit",
    # data removal and restore (admin)
    ("POST", "/api/admin/purge"): "delete",
    # re-identification of a pseudonymised person (privacy_custody.py): request = admin (manage); approve / release =
    # the custodian role only (admin does not hold them); the list = admin or custodian. Rust decides every one.
    ("POST", "/api/privacy/reident"): "privacy_reident_request",
    ("GET", "/api/privacy/reident"): "privacy_reident_read",
    ("POST", "/api/privacy/reident/{request_id}/approve"): "privacy_reident_approve",
    ("POST", "/api/privacy/reident/{request_id}/release"): "privacy_reident_release",
    ("DELETE", "/api/spans/{span_id}"): "delete",
    ("POST", "/api/compliance/verify"): "restore",
    # operational writes (operator and admin)
    ("POST", "/api/annotations"): "write",
    ("POST", "/api/playground/compress"): "write",
    ("POST", "/api/playground/decompress"): "write",
    ("POST", "/api/playground/templates"): "write",
    ("DELETE", "/api/playground/templates/{template_id}"): "write",
    ("POST", "/api/datasets"): "write",
    ("DELETE", "/api/datasets/{dataset_id}"): "write",
    ("POST", "/api/datasets/{dataset_id}/rows"): "write",
    ("POST", "/api/datasets/{dataset_id}/run"): "write",
    ("POST", "/api/advisor/actions"): "write",
    ("POST", "/api/guard/stops"): "session.stop",
    ("DELETE", "/api/guard/stops/{run_id}"): "session.stop",
    # metrics and computed views (every role)
    ("GET", "/api/stats"): "read",
    ("GET", "/api/telemetry"): "read",
    ("GET", "/api/telemetry/timeseries"): "read",
    ("GET", "/api/agents"): "read",
    ("GET", "/api/safety"): "read",
    ("GET", "/api/quality-alerts"): "read",
    ("GET", "/api/alerts/stuck"): "read",  # stuck agents and tool calls: read, like the quiet-run list
    ("GET", "/api/alerts/stuck/settings"): "read",
    ("PUT", "/api/alerts/stuck/settings"): "config",  # thresholds and notifications: manage, audited
    ("GET", "/api/settings/readiness"): "read",
    ("GET", "/api/settings/instance"): "config",  # admin-editable instance settings (env var > UI > default)
    ("GET", "/api/settings/presets"): "config",  # the preset table (Rust) with what each would change here
    ("GET", "/api/settings/story"): "config",  # the settings story: chapters joined to the live instance settings
    ("GET", "/api/switchboard"): "config",  # Account > Features switchboard: read-only merge of the Rust catalog and the instance settings
    ("GET", "/api/connect/provider-keys"): "config", ("PUT", "/api/connect/provider-keys/{family}"): "config",  # sealed provider keys: hint only, audited first; scope.INSTALL (install admin with 2+ orgs)
    ("DELETE", "/api/connect/provider-keys/{family}"): "config", ("POST", "/api/connect/provider-keys/check"): "config",  # one read-only call to the provider
    ("PUT", "/api/settings/instance/{name}"): "config",  # audited first; a set environment variable locks the setting
    ("DELETE", "/api/settings/instance/{name}"): "config",
    **{k: "config" for k in (("GET", "/api/setup/mode"), ("PUT", "/api/setup/mode"), ("GET", "/api/setup/preset"), ("POST", "/api/setup/preset"),
                            ("GET", "/api/setup/adopters"), ("GET", "/api/setup/export"))},  # admin Setup screen (setup_api.py): the instance-settings registry, so config
    ("GET", "/api/settings/evaluation"): "read",  # evaluation judging switch of the workspace (no key, only its variable name)
    ("PUT", "/api/settings/evaluation"): "config",  # audited first (evaluation_judging_change); workspace admin; Rust gates `content`
    ("GET", "/api/settings/evaluation/quality"): "read",  # online quality thresholds of the workspace (numbers only)
    ("PUT", "/api/settings/evaluation/quality"): "config",  # audited first; workspace admin; Rust validates
    ("GET", "/api/settings/evaluation/coverage"): "read",  # async evaluation coverage (E8): settings, metric table, live estimate
    ("PUT", "/api/settings/evaluation/coverage"): "config",  # audited first (evaluation_coverage_change); workspace admin; Rust validates
    ("GET", "/api/eval/pipeline/status"): "read",  # queue depth and age, time to score, spend, workers, pause reason (counts only)
    ("POST", "/api/eval/pipeline/retry"): "config",  # re-queue failed jobs; workspace admin; audited first
    ("GET", "/api/eval/jobs"): "read",  # the jobs and scores of one run (ids, states, codes; no content)
    ("GET", "/api/eval/low-scoring-runs"): "read",  # run ids and scores of one metric, lowest first (alert links); no content
    ("GET", "/api/runs/{run_id}/trace-view"): "read",  # spans and score attachments; text only when Rust says the role and storage allow it
    ("GET", "/api/runs/compare"): "read",  # two runs side by side (run_compare.py); both ids scope-checked (RUN_PAIR), text only when Rust says the role and storage allow it
    ("GET", "/api/eval/trends"): "read",  # per-bucket figures with n and basis; no content
    ("GET", "/api/eval/drift"): "read",  # existing drift check: means and counts per agent and metric
    ("PUT", "/api/settings/readiness"): "config",  # task readiness mode override: manage, audited, tighten-only
    ("GET", "/api/settings/protection"): "read",
    ("GET", "/api/anomaly/ladder"): "read",
    ("PUT", "/api/anomaly/ladder"): "config",  # a workspace's response ladder override (tighten only): workspace admin, audited
    ("PUT", "/api/anomaly/ladder/org"): "config",  # the organization's response ladder: org admin, audited
    ("PUT", "/api/settings/protection"): "config",  # workspace Protection: privacy mode / content storage / debug logs
    ("GET", "/api/telemetry/schema"): "config",  # which telemetry fields leave and how: admin (viewer 403)
    ("PUT", "/api/telemetry/schema"): "config",
    ("GET", "/api/telemetry/schema/options"): "config",
    ("POST", "/api/telemetry/schema/preview"): "config",
    ("GET", "/api/telemetry/schema/preset/{name}"): "config",
    ("GET", "/api/telemetry/schema/me"): "read",  # a person's own tighten-only settings: any signed-in user (viewer too)
    ("PUT", "/api/telemetry/schema/me"): "read",  # writes only users[<the caller>] of the workspace profile
    ("GET", "/api/spans"): "read",
    ("GET", "/api/spans/{span_id}/calls"): "read",
    ("GET", "/api/spans/{span_id}/aggregates"): "read",
    ("GET", "/api/spans/{span_id}/tree"): "read",
    ("GET", "/api/spans/{span_id}/enriched-calls"): "read",
    ("GET", "/api/budget"): "read",
    ("GET", "/api/budget/{span_id}"): "read",
    ("GET", "/api/llm-usage"): "read",
    ("GET", "/api/llm-usage/calls"): "read",
    ("GET", "/api/llm-usage/cache-health"): "read",
    ("GET", "/api/time-use/daily"): "read",
    ("GET", "/api/clients"): "read",
    ("GET", "/api/delegation/summary"): "read",
    ("GET", "/api/models/summary"): "read",
    ("GET", "/api/models/{model:path}/series"): "read",
    ("GET", "/api/prompt-effectiveness"): "read",
    ("GET", "/api/proxy-ops"): "read",
    ("GET", "/api/ask-first"): "read",
    ("GET", "/api/readiness/summary"): "read",
    ("GET", "/api/compression-savings"): "read",
    ("GET", "/api/cost"): "read",  # alias of /api/compression-savings, one release
    ("GET", "/api/annotations/{span_id}"): "read",
    ("GET", "/api/sessions"): "read",
    ("GET", "/api/users"): "read",
    ("GET", "/api/playground/templates"): "read",
    ("GET", "/api/datasets"): "read",
    ("GET", "/api/ab/summary"): "read",
    ("GET", "/api/dictionary"): "read",
    ("GET", "/api/lineage"): "read",
    ("GET", "/api/lineage/{span_id}"): "read",
    ("GET", "/api/compliance"): "read",
    # compliance frameworks (compliance_api): read + the Rust scope decision (org admin anywhere; department/workspace admin on their own scope)
    ("GET", "/api/compliance/frameworks"): "read", ("POST", "/api/compliance/frameworks"): "read",
    ("GET", "/api/compliance/scan"): "read", ("POST", "/api/compliance/scan"): "read",
    ("POST", "/api/compliance/attest"): "read", ("GET", "/api/compliance/report"): "read",
    # agentic security posture (compliance_api): read + the same Rust scope decision; a criteria check, not a compliance framework
    ("GET", "/api/posture/agentic"): "read", ("POST", "/api/posture/agentic/attest"): "read",
    ("GET", "/api/features"): "read",
    ("GET", "/api/moderation"): "read",
    ("GET", "/api/context-analytics"): "read",
    ("POST", "/api/context-analytics/simulate"): "read",
    ("GET", "/api/analytics/tools"): "read",
    ("GET", "/api/analytics/lineage"): "read",
    ("POST", "/api/analytics/chart"): "read",
    ("GET", "/api/agent-analytics"): "read",
    ("GET", "/api/attention-map/{span_id}"): "read",
    ("GET", "/api/anomalies"): "read",
    ("GET", "/api/trace/request/{request_id}"): "read",
    ("GET", "/api/trace/graph"): "read",
    ("GET", "/api/context-diff"): "read",
    ("GET", "/api/context-diff/previous"): "read",
    ("GET", "/api/workbench/workflows"): "read",
    ("GET", "/api/workbench/workflows/{workflow_id}/versions"): "read",
    ("POST", "/api/workbench/workflows/{workflow_id}/versions"): "write",
    ("GET", "/api/workbench/workflows/{workflow_id}/versions/{version_id}"): "read",
    ("POST", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/review"): "content",
    ("GET", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/compare"): "content",
    ("DELETE", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/content"): "config",
    ("GET", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/experiments"): "read",
    ("POST", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/experiments"): "write",
    ("GET", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/experiments/{experiment_id}"): "content",
    # auto workflow capture slices 3-4 (content-free: ids, counts, digests, fixed codes)
    ("GET", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/definition-diff"): "read",
    ("GET", "/api/workbench/runs/{run_id}/workflow-version"): "read",
    ("GET", "/api/workbench/workflow-capture/notices"): "read",
    ("GET", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/approval"): "read",
    ("POST", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/approve"): "write",
    ("POST", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/promote"): "write",
    ("GET", "/api/workbench/workflow-approval-policy"): "read",
    ("PUT", "/api/workbench/workflow-approval-policy"): "config",
    ("POST", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/experiments/{experiment_id}/replay"): "write",
    ("POST", "/api/workbench/workflows/{workflow_id}/versions/{version_id}/release-evidence"): "write",
    ("GET", "/api/trace/fired"): "read",
    ("GET", "/api/runs"): "read",
    ("GET", "/api/runs/stale"): "read",
    ("GET", "/api/runs/running"): "read",
    ("GET", "/api/runs/ops"): "read",
    ("GET", "/api/runs/{run_id}/interventions"): "read",
    ("GET", "/api/runs/{run_id}/controls"): "read",  # which actions the run offers now (ops O5)
    ("POST", "/api/runs/{run_id}/interventions"): "config",  # notify owners (reaches outside) / mark expected, audited first
    ("GET", "/api/runs/heatmap"): "read",
    ("GET", "/api/runs/by-span/{span_id}"): "read",
    ("GET", "/api/runs/{run_id}"): "read",
    ("GET", "/api/runs/{run_id}/requests"): "read",
    ("GET", "/api/runs/{run_id}/context"): "read",
    ("GET", "/api/runs/{run_id}/quality"): "read",
    ("GET", "/api/runs/{run_id}/timeline"): "read",
    ("GET", "/api/runs/{run_id}/flight-recorder"): "read",
    # one tool call: head for readers; the captured command only with `content` (checked in the handler)
    ("GET", "/api/runs/{run_id}/tool-calls/{span_id}"): "read",
    ("GET", "/api/runs/{run_id}/warnings"): "read",
    ("GET", "/api/runs/{run_id}/signals"): "read",  # six node signals of the run timeline (content-free numbers); RUN scope
    ("GET", "/api/runs/{run_id}/incidents"): "read",  # incidents linked to the run (titles, severity, status); RUN scope
    ("GET", "/api/runs/{run_id}/injection"): "read",  # injection events of the run: counts and newest, never text; RUN scope
    ("GET", "/api/runs/{run_id}/warnings/{component}"): "read",
    ("GET", "/api/runs/{run_id}/health"): "read",
    ("GET", "/api/runs/{run_id}/time-use"): "read",
    ("GET", "/api/runs/{run_id}/agents"): "read",
    ("GET", "/api/runs/{run_id}/delegation"): "read",
    ("GET", "/api/runs/{run_id}/plan"): "read",
    ("GET", "/api/runs/{run_id}/execution"): "read",
    ("GET", "/api/runs/{run_id}/tool-graph"): "read",
    ("GET", "/api/runs/{run_id}/lineage"): "read",
    ("GET", "/api/runs/{run_id}/advisor"): "read",
    ("GET", "/api/runs/{run_id}/eta"): "read",
    ("GET", "/api/eta/live"): "read",
    ("GET", "/api/runs/{run_id}/guard"): "read",
    ("GET", "/api/advisor/top"): "read",
    ("GET", "/api/advisor/actions"): "read",
    ("GET", "/api/guard/settings"): "read",
    ("GET", "/api/guard/stops"): "read",
    ("GET", "/api/guard/events"): "read",
    ("GET", "/api/guard/summary"): "read",
    ("GET", "/api/cache-misses"): "read",
    ("GET", "/api/quality-monitor"): "read",
    ("POST", "/api/quality-monitor/{feature}/reenable"): "config",  # admin: clears an automatic trip after review
    ("GET", "/api/guard/restart"): "read",
    ("GET", "/api/rules"): "read",
    ("POST", "/api/rules/validate"): "read",
    ("POST", "/api/rules/describe"): "read",
    ("POST", "/api/rules/repeat-view"): "read",
    ("GET", "/api/rules/catalogue"): "read",
    ("GET", "/api/rules/templates"): "read",
    ("POST", "/api/rules/preview"): "read",
    ("GET", "/api/rules/channels"): "read",
    ("GET", "/api/rules/firings"): "read",
    ("GET", "/api/rules/analytics"): "read",
    ("GET", "/api/rules/activity"): "read",  # per-rule firing counts over time (counts only), like the rule analytics
    ("GET", "/api/reports/pilot"): "read",  # pilot value report (pilot_report.py): counts and tool names only, like the Guard series
    ("GET", "/api/guard/series"): "read",  # time series behind the Safety graphs: counts only, like the rule analytics
    ("GET", "/api/overview"): "read",
    # widget dashboards (widgets_api.py): reading a dashboard or running a widget is `read`; changing one is `config`
    ("GET", "/api/dashboards/schema"): "read",
    ("GET", "/api/dashboards"): "read",
    ("GET", "/api/dashboards/{dashboard_id}"): "read",
    ("GET", "/api/dashboards/{dashboard_id}/export"): "read",
    ("POST", "/api/dashboards"): "config",
    ("PUT", "/api/dashboards/{dashboard_id}"): "config",
    ("DELETE", "/api/dashboards/{dashboard_id}"): "config",
    ("POST", "/api/dashboards/{dashboard_id}/default"): "config",
    ("POST", "/api/dashboards/{dashboard_id}/adopt-original"): "config",
    ("POST", "/api/dashboards/{dashboard_id}/my-copy"): "config",
    ("POST", "/api/dashboards/import"): "config",
    ("POST", "/api/widgets/query"): "read",
    ("POST", "/api/widgets/query.csv"): "read",
    # connector instances (integrations_api.py; 404 while the connectors flag is off): admin-gated, reads included, because a
    # connector config names where data goes
    ("GET", "/api/connectors/schema"): "config",
    ("GET", "/api/connectors"): "config",
    ("GET", "/api/connectors/{connector_id}"): "config",
    ("GET", "/api/connectors/{connector_id}/dead-letters"): "config",
    ("POST", "/api/connectors"): "config",
    ("PATCH", "/api/connectors/{connector_id}"): "config",
    ("DELETE", "/api/connectors/{connector_id}"): "config",
    ("POST", "/api/connectors/{connector_id}/enable"): "config",
    ("POST", "/api/connectors/{connector_id}/disable"): "config",
    ("POST", "/api/connectors/{connector_id}/test"): "config",
    ("POST", "/api/connectors/from-preset"): "config",
    ("POST", "/api/connectors/{connector_id}/backfill"): "config",
    ("GET", "/api/connectors/status"): "config",
    ("POST", "/api/connectors/draft-test"): "config",
    ("DELETE", "/api/connectors/{connector_id}/dead-letters"): "config",
    ("POST", "/api/connectors/{connector_id}/dead-letters/retry"): "config",
    ("GET", "/api/connectors/{connector_id}/pull-runs"): "config",
    ("POST", "/api/connectors/{connector_id}/pull-now"): "config",
    # model connections and role bindings (models_api.py): reads are `read`, changes (and the Test, which makes one request) `config`
    ("GET", "/api/models/schema"): "read",
    ("GET", "/api/models/connections"): "read",
    ("GET", "/api/models/connections/{connection_id}"): "read",
    ("GET", "/api/models/bindings"): "read",
    ("POST", "/api/models/bindings/check"): "read",
    ("GET", "/api/models/roles/{role}/explain"): "read",
    ("POST", "/api/models/slm-worth-it"): "read",
    ("POST", "/api/models/cost-estimate"): "read",
    ("POST", "/api/models/connections"): "config",
    ("PATCH", "/api/models/connections/{connection_id}"): "config",
    ("DELETE", "/api/models/connections/{connection_id}"): "config",
    ("POST", "/api/models/connections/{connection_id}/test"): "config",
    ("POST", "/api/models/connections/{connection_id}/discover"): "config",
    ("POST", "/api/models/discover-local"): "config",
    ("PUT", "/api/models/bindings/{role}"): "config",
    ("DELETE", "/api/models/bindings/{role}"): "config",
    # invoice reconciliation (reconcile_api.py): importing and reading a provider usage export is an administrator's
    ("GET", "/api/account/reconcile/schema"): "config",
    ("GET", "/api/account/reconcile/imports"): "config",
    ("POST", "/api/account/reconcile/imports"): "config",
    ("GET", "/api/account/reconcile/imports/{import_id}"): "config",
    # judges, rules, metric collections and the execution log (judge_api.py; 404 while the judges_rules flag is off)
    ("GET", "/api/judges/schema"): "read",
    ("GET", "/api/judges"): "read",
    ("GET", "/api/judges/{judge_id}"): "read",
    ("GET", "/api/judges/{judge_id}/calibration"): "read",
    ("GET", "/api/judge-rules"): "read",
    ("GET", "/api/judge-rules/{rule_id}"): "read",
    ("POST", "/api/judge-rules/preview"): "read",
    ("GET", "/api/judge-collections"): "read",
    ("GET", "/api/judge-collections/{collection_id}"): "read",
    ("GET", "/api/judge-executions"): "read",
    ("GET", "/api/judge-spend"): "read",
    ("POST", "/api/judges"): "config",
    ("PATCH", "/api/judges/{judge_id}"): "config",
    ("POST", "/api/judges/{judge_id}/versions"): "config",
    ("PATCH", "/api/judges/{judge_id}/versions/{version}"): "config",
    ("POST", "/api/judges/{judge_id}/versions/{version}/publish"): "config",
    ("POST", "/api/judges/{judge_id}/fork"): "config",
    ("POST", "/api/judges/{judge_id}/versions/{version}/test"): "config",
    ("POST", "/api/judge-rules"): "config",
    ("PATCH", "/api/judge-rules/{rule_id}"): "config",
    ("DELETE", "/api/judge-rules/{rule_id}"): "config",
    ("POST", "/api/judge-rules/{rule_id}/{action}"): "config",
    ("POST", "/api/judge-collections"): "config",
    ("POST", "/api/judge-collections/{collection_id}/versions"): "config",
    ("PATCH", "/api/judge-collections/{collection_id}/versions/{version}"): "config",
    ("POST", "/api/judge-collections/{collection_id}/versions/{version}/publish"): "config",
    ("POST", "/api/judge-collections/{collection_id}/apply"): "config",
    ("POST", "/api/judge-executions/{execution_id}/retry"): "config",
    # enforcement coverage (enforcement_coverage_api.py; 404 while the enforcement_coverage flag is off)
    ("GET", "/api/governance/coverage"): "read",
    ("GET", "/api/governance/coverage/targets"): "read",
    ("GET", "/api/governance/coverage/{application}"): "read",
    ("PUT", "/api/governance/coverage/targets"): "config",
    ("GET", "/api/w/{workspace_id}/governance/capability-coverage"): "read",  # capability coverage matrix (capability_coverage_api.py; same flag)
    # configurable, governed judges (judge_config_api.py): reads are `read`; authoring is `judges.author`, approving and policy `judges.approve`
    ("GET", "/api/judge-policy"): "read",
    ("GET", "/api/judge-test-sets"): "read",
    ("GET", "/api/judge-test-sets/{set_id}"): "read",
    ("GET", "/api/judge-disagreement"): "read",
    ("GET", "/api/judge-breaches"): "read",
    ("GET", "/api/judges/{judge_id}/history"): "read",
    ("GET", "/api/judges/{judge_id}/diff"): "read",
    ("GET", "/api/judges/{judge_id}/report"): "read",
    ("GET", "/api/judges/{judge_id}/export"): "read",
    ("GET", "/api/judges/{judge_id}/versions/{version}/forecast"): "read",
    ("PUT", "/api/judge-policy"): "judges.approve",
    ("POST", "/api/judge-import"): "judges.author",
    ("POST", "/api/judge-test-sets"): "judges.author",
    ("DELETE", "/api/judge-test-sets/{set_id}"): "judges.author",
    ("POST", "/api/judges/{judge_id}/versions/{version}/dry-run"): "judges.author",
    ("POST", "/api/judges/{judge_id}/versions/{version}/submit"): "judges.author",
    ("POST", "/api/judges/{judge_id}/versions/{version}/withdraw"): "judges.author",
    ("POST", "/api/judges/{judge_id}/versions/{version}/activate"): "judges.author",
    ("POST", "/api/judges/{judge_id}/versions/{version}/approve"): "judges.approve",
    ("POST", "/api/judges/{judge_id}/versions/{version}/retire"): "judges.approve",
    ("POST", "/api/judges/{judge_id}/versions/{version}/rollback"): "judges.approve",
    ("GET", "/api/series"): "read",
    ("GET", "/api/evaluation"): "read",
    ("GET", "/api/reliability"): "read",
    ("GET", "/api/compression-breakdown"): "read",
    ("GET", "/api/compression-scope"): "read",
    ("GET", "/api/compression/scope"): "read",
    ("GET", "/api/compression/shadow"): "read",
    ("GET", "/api/scope/summary"): "read",
    ("GET", "/api/budget-scope"): "read",
    ("GET", "/api/compliance-scope"): "read",
    ("GET", "/api/scope/sessions"): "read",
    ("GET", "/api/scope/runs-behind"): "read",
    ("GET", "/api/scope/lineage"): "read",
    ("GET", "/api/scope/pipeline-graph"): "read",
    ("GET", "/api/scope/pipeline-fired"): "read",
    ("GET", "/api/scope/runs"): "read",
    ("GET", "/api/scope/tool-decisions"): "read",
    ("GET", "/api/scope/attachments"): "read",
    # C3 catalog (catalog_api.register_routes): reads decide per node in Rust; writes are admin-only
    ("GET", "/api/catalog/context"): "read",
    ("GET", "/api/catalog/tree"): "read",
    ("GET", "/api/catalog/nodes/{node_id}"): "read",
    ("GET", "/api/catalog/effective/{node_id}"): "read",
    # C3 R2 slice 3 explorer reads (spec 5.1): every answer is a cc-catalog decision on the request's tree
    ("GET", "/api/catalog/assets/{asset_id}"): "read",
    ("GET", "/api/catalog/assets/{asset_id}/effective-policy"): "read",  # an asset's settings and who set them (read only)
    ("GET", "/api/catalog/health"): "read",  # Catalog health strip (Rust usage_registry catalog_health); same visibility as the registry
    # Context catalog page (catalog_view_api): level picker, roll-up, policy locks and exceptions, registry writes
    ("GET", "/api/catalog/levels"): "read",
    ("GET", "/api/catalog/rollup"): "read",
    ("GET", "/api/catalog/policy-locks"): "read",
    ("POST", "/api/policy/exceptions"): "read",  # anyone who can read the asset may ask; the handler checks it
    ("GET", "/api/policy/exceptions"): "read",  # an admin sees every request, anyone else their own
    ("POST", "/api/policy/exceptions/{exception_id}/approve"): "config",
    ("POST", "/api/policy/exceptions/{exception_id}/deny"): "config",
    ("POST", "/api/policy/exceptions/{exception_id}/revoke"): "config",
    ("PUT", "/api/admin/catalog/policy-locks"): "config",
    ("DELETE", "/api/admin/catalog/policy-locks"): "config",
    ("POST", "/api/admin/catalog/registry/withhold"): "config",
    ("DELETE", "/api/admin/catalog/registry/withhold/{asset_id}"): "config",
    ("DELETE", "/api/admin/catalog/registry/agents/{asset_id}"): "config",
    ("GET", "/api/catalog/registry"): "read",  # What my agents use: rows, health, findings (Rust usage_registry); traffic only for org-wide readers or a view level
    ("GET", "/api/catalog/search"): "read",
    ("GET", "/api/catalog/nodes/{node_id}/grants"): "read",
    ("GET", "/api/catalog/nodes/{node_id}/home"): "read",
    ("GET", "/api/catalog/nodes/{node_id}/history"): "read",  # a node's recorded changes (audit log); the handler needs Rust manage on it
    ("GET", "/api/catalog/nodes/{node_id}/people"): "read",  # who reaches a node and why; the handler needs Rust manage on it
    ("GET", "/api/data-handled"): "read",
    ("GET", "/api/admin/catalog/grants"): "grants.manage",
    ("PUT", "/api/admin/catalog/grants"): "grants.manage",
    ("DELETE", "/api/admin/catalog/grants"): "grants.manage",
    ("GET", "/api/admin/catalog/effective"): "grants.manage",
    ("POST", "/api/admin/catalog/catalogs"): "config",
    ("POST", "/api/admin/catalog/namespaces"): "config",
    ("PUT", "/api/admin/catalog/nodes/{node_id}/name"): "config",
    ("DELETE", "/api/admin/catalog/nodes/{node_id}"): "config",  # delete an empty catalog / namespace (plus Rust manage on it)
    ("POST", "/api/admin/catalog/namespaces/{namespace_id}/runs"): "config",
    ("PUT", "/api/admin/catalog/namespaces/{namespace_id}/budget"): "config",
    ("POST", "/api/admin/catalog/assets"): "config",
    # capability governance E1: plus `manage` on the asset's schema (catalog_api.write)
    ("PATCH", "/api/admin/catalog/assets/{asset_id}/governance"): "config",
    # capability governance G2: plus `manage` on the organization (catalog_api.write)
    ("PUT", "/api/admin/catalog/tool-bindings"): "config",
    # C3 R2 workspaces and the Account console (workspace_api.register_routes; spec 7.2). The scope class
    # (scope.ROUTE_SCOPES) does the membership / workspace-admin / org-admin check.
    ("GET", "/api/workspaces"): "read",
    ("GET", "/api/w/{workspace_id}/summary"): "read",
    ("GET", "/api/w/{workspace_id}/members"): "read",
    ("PUT", "/api/w/{workspace_id}/members/{principal_id}"): "read",
    ("DELETE", "/api/w/{workspace_id}/members/{principal_id}"): "read",
    ("GET", "/api/w/{workspace_id}/context-budgets"): "read",
    ("PUT", "/api/w/{workspace_id}/context-budgets"): "read",
    ("GET", "/api/w/{workspace_id}/responses-policy"): "read",
    ("PUT", "/api/w/{workspace_id}/responses-policy"): "read",
    ("GET", "/api/w/{workspace_id}/tokens"): "token",
    ("GET", "/api/w/{workspace_id}/tokens/all"): "read",
    ("POST", "/api/w/{workspace_id}/tokens"): "token",
    ("DELETE", "/api/w/{workspace_id}/tokens/{token_id}"): "token",
    ("GET", "/api/w/{workspace_id}/application-defaults"): "read",
    ("GET", "/api/w/{workspace_id}/attribution"): "read",
    ("PUT", "/api/w/{workspace_id}/attribution/profiles/{client_profile}"): "read",
    ("DELETE", "/api/w/{workspace_id}/attribution/profiles/{client_profile}"): "read",
    ("PUT", "/api/w/{workspace_id}/application-defaults"): "read",
    ("GET", "/api/w/{workspace_id}/applications"): "read",
    ("POST", "/api/w/{workspace_id}/applications"): "read",
    ("GET", "/api/w/{workspace_id}/applications/{application_id}"): "read",
    ("GET", "/api/w/{workspace_id}/applications/{application_id}/setup"): "read",
    ("PATCH", "/api/w/{workspace_id}/applications/{application_id}"): "read",
    ("POST", "/api/w/{workspace_id}/applications/{application_id}/credentials"): "read",
    ("POST", "/api/w/{workspace_id}/applications/{application_id}/proxy-token"): "read",
    ("POST", "/api/w/{workspace_id}/applications/{application_id}/federation"): "read",
    ("GET", "/api/w/{workspace_id}/application-proposals"): "read",
    ("POST", "/api/w/{workspace_id}/application-proposals/{name}/approve"): "read",
    ("POST", "/api/w/{workspace_id}/application-proposals/{name}/dismiss"): "read",
    ("GET", "/api/w/{workspace_id}/agent-proposals"): "read",
    ("PUT", "/api/w/{workspace_id}/agent-proposals/settings"): "read",
    ("POST", "/api/w/{workspace_id}/agent-proposals/{application_id}/{agent}/approve"): "read",
    ("POST", "/api/w/{workspace_id}/agent-proposals/{application_id}/{agent}/dismiss"): "read",
    ("GET", "/api/w/{workspace_id}/applications/{application_id}/agents"): "read",
    ("GET", "/api/w/{workspace_id}/applications/{application_id}/runs"): "read",
    ("POST", "/api/w/{workspace_id}/applications/{application_id}/agents/{agent_id}/register"): "read",
    # application use list: the workspace-admin check is scope.py's WS_MANAGE (like the application writes)
    ("GET", "/api/w/{workspace_id}/applications/{application_id}/use-list"): "read",
    ("PUT", "/api/w/{workspace_id}/applications/{application_id}/use-list"): "read",
    ("GET", "/api/w/{workspace_id}/applications/{application_id}/use-list/observed"): "read",
    ("PUT", "/api/w/{workspace_id}/applications/{application_id}/agents/{agent_id}/use-list"): "read",
    ("GET", "/api/w/{workspace_id}/resource-use"): "read",
    ("GET", "/api/w/{workspace_id}/agent-registry"): "read",
    ("GET", "/api/w/{workspace_id}/agent-registry/{name}"): "read",
    ("GET", "/api/w/{workspace_id}/agent-registry/{name}/pipeline-graph"): "read",
    ("GET", "/api/w/{workspace_id}/agent-registry/{name}/pipeline-fired"): "read",
    ("PUT", "/api/w/{workspace_id}/agent-registry/{name}"): "read",
    ("PUT", "/api/w/{workspace_id}/agent-registry/{name}/applications/{application_id}"): "read",
    ("DELETE", "/api/w/{workspace_id}/agent-registry/{name}/applications/{application_id}"): "read",
    ("GET", "/api/w/{workspace_id}/projects"): "read",
    ("POST", "/api/w/{workspace_id}/projects"): "read",
    ("GET", "/api/w/{workspace_id}/projects/{project_id}"): "read",
    ("PUT", "/api/w/{workspace_id}/projects/{project_id}/members/{principal_id}"): "read",
    ("DELETE", "/api/w/{workspace_id}/projects/{project_id}/members/{principal_id}"): "read",
    ("PUT", "/api/w/{workspace_id}/projects/{project_id}/catalogs/{catalog_id}"): "read",
    ("DELETE", "/api/w/{workspace_id}/projects/{project_id}/catalogs/{catalog_id}"): "read",
    ("GET", "/api/account/workspaces"): "config",
    ("POST", "/api/account/workspaces"): "config",
    ("GET", "/api/account/workspaces/{workspace_id}"): "config",
    ("PATCH", "/api/account/workspaces/{workspace_id}"): "config",
    ("DELETE", "/api/account/workspaces/{workspace_id}"): "config",  # delete an archived workspace: org admins (ACCOUNT scope)
    ("POST", "/api/account/workspaces/{workspace_id}/transfer-ownership"): "read",  # WS_MANAGE: workspace admin or org admin
    ("PUT", "/api/account/workspaces/{workspace_id}/bindings/{catalog_id}"): "config",
    ("DELETE", "/api/account/workspaces/{workspace_id}/bindings/{catalog_id}"): "config",
    ("GET", "/api/account/workspaces/{workspace_id}/quotas"): "config",
    ("PUT", "/api/account/workspaces/{workspace_id}/quotas"): "config",
    ("GET", "/api/account/principals"): "users",
    ("GET", "/api/account/users/{user_id}/access"): "users",  # effective access of one person (access_view; org admins, ACCOUNT scope)
    ("GET", "/api/account/roles"): "users",  # the role-to-permission matrix from the Rust registry (read-only)
    # custom roles and their assignments (access plan C; custom_roles_api; org admins, ACCOUNT scope)
    ("GET", "/api/account/custom-roles"): "users", ("POST", "/api/account/custom-roles"): "users",
    ("PUT", "/api/account/custom-roles/{role_id}"): "users", ("DELETE", "/api/account/custom-roles/{role_id}"): "users",
    # IdP mapping preview and drift report (access plan D; idp_preview; read-only, org admins, ACCOUNT scope)
    ("POST", "/api/account/identity/mappings/preview"): "users", ("GET", "/api/account/identity/drift"): "users",
    ("GET", "/api/account/role-assignments"): "users", ("POST", "/api/account/role-assignments"): "users",
    ("DELETE", "/api/account/role-assignments/{assignment_id}"): "users",
    # role-based views (custom roles v2; custom_roles_api): the capability catalogue, history, revert, archive, restore
    ("GET", "/api/account/role-schema"): "users", ("GET", "/api/account/custom-roles/{role_id}/history"): "users",
    ("POST", "/api/account/custom-roles/{role_id}/revert"): "users", ("POST", "/api/account/custom-roles/{role_id}/archive"): "users",
    ("POST", "/api/account/custom-roles/{role_id}/restore"): "users",
    ("POST", "/api/account/custom-roles/{role_id}/impact"): "users",  # dry run of a save (effects summary; nothing written)
    # effective-access export and role-change history (access plan E; access_report; org admins, ACCOUNT scope)
    ("GET", "/api/account/access-report"): "users", ("GET", "/api/account/access-history"): "users",
    # access review campaigns (access plan E; access_reviews_api): read + the Rust decision of the owner scope's admin
    ("GET", "/api/account/access-reviews"): "read", ("POST", "/api/account/access-reviews"): "read",
    ("GET", "/api/account/access-reviews/{review_id}"): "read",
    ("PUT", "/api/account/access-reviews/{review_id}/items/{item_id}"): "read",
    ("POST", "/api/account/access-reviews/{review_id}/close"): "read",
    ("POST", "/api/account/access-reviews/{review_id}/apply"): "read",
    ("GET", "/api/account/groups"): "users",
    ("GET", "/api/account/groups/{group_id}"): "users",
    ("POST", "/api/account/groups"): "users",
    ("PATCH", "/api/account/groups/{group_id}"): "users",
    ("DELETE", "/api/account/groups/{group_id}"): "users",
    ("PUT", "/api/account/groups/{group_id}/members/{principal_id}"): "users",
    ("DELETE", "/api/account/groups/{group_id}/members/{principal_id}"): "users",
    ("GET", "/api/account/tokens"): "users",
    ("DELETE", "/api/account/tokens/{token_id}"): "users",
    ("GET", "/api/account/settings"): "config",
    ("PUT", "/api/account/settings"): "config",
    ("GET", "/api/account/attribution"): "config",
    ("GET", "/api/account/dataplane"): "config",
    # C3 R2 slice 2 tools (tool_access_api.register_routes; spec 7.1). Verdicts are cc-catalog's tool_filter.
    ("GET", "/api/w/{workspace_id}/tools"): "read",
    ("GET", "/api/w/{workspace_id}/tool-access"): "read",
    ("GET", "/api/account/tools"): "config",
    ("POST", "/api/account/tools"): "config",
    ("DELETE", "/api/account/tools/{asset_id}"): "config",
    ("GET", "/api/account/tool-access"): "config",
    ("GET", "/api/account/tool-policy"): "config",
    ("PUT", "/api/account/tool-policy"): "config",
    # C3 R3 MCP gateway (mcp_gateway_api.register_routes): registration is org admins' (M5); the snapshot review and
    # approval are an org admin's or an asset manager's (asset_decide(manage), decided by the handler, M11)
    ("GET", "/api/account/mcp-servers"): "config",
    ("POST", "/api/account/mcp-servers"): "config",
    ("PATCH", "/api/account/mcp-servers/{server_id}"): "config",
    ("DELETE", "/api/account/mcp-servers/{server_id}"): "config",
    ("GET", "/api/account/mcp-servers/{server_id}/snapshot"): "read",
    ("POST", "/api/account/mcp-servers/{server_id}/approve"): "read",
    ("POST", "/api/account/mcp-servers/{server_id}/probe"): "read",
    ("GET", "/api/w/{workspace_id}/mcp-servers"): "read",
    # Prompt registry (prompt_api.register_routes): every route is `read`; Rust decides read / manage on the prompt asset
    # in the request's workspace (an outsider gets 404, someone who may browse but not act gets 403)
    ("GET", "/api/prompts/schema"): "read",
    ("GET", "/api/prompts"): "read",
    ("POST", "/api/prompts"): "read",
    ("GET", "/api/prompts/{name}"): "read",
    ("POST", "/api/prompts/{name}/versions"): "read",
    ("PUT", "/api/prompts/{name}/labels/{label}"): "read",
    ("POST", "/api/prompts/{name}/rollback"): "read",
    ("POST", "/api/prompts/{name}/archive"): "read",
    ("GET", "/api/prompts/{name}/resolve"): "read",
    # C3 R4 A2A gateway (a2a_gateway_api.register_routes): registration and caller credentials are org admins' (AG11,
    # AG5); the card review and approval are an org admin's or an asset manager's (asset_decide(manage), AG15)
    ("GET", "/api/account/a2a-agents"): "config",
    ("POST", "/api/account/a2a-agents"): "config",
    ("PATCH", "/api/account/a2a-agents/{agent_id}"): "config",
    ("DELETE", "/api/account/a2a-agents/{agent_id}"): "config",
    ("POST", "/api/account/a2a-agents/{agent_id}/caller"): "config",
    ("GET", "/api/account/a2a-agents/{agent_id}/card"): "read",
    ("POST", "/api/account/a2a-agents/{agent_id}/approve"): "read",
    ("POST", "/api/account/a2a-agents/{agent_id}/probe"): "read",
    ("GET", "/api/w/{workspace_id}/agents"): "read",
    # Key management (key_api.register_routes): org admins only; the status names a key reference, never a secret
    ("GET", "/api/account/key-management"): "config",
    ("PUT", "/api/account/key-management"): "config",
    ("POST", "/api/account/key-management/rotate"): "config",
    ("POST", "/api/account/key-management/disable"): "config",
    ("POST", "/api/account/key-management/enable"): "config",
    # C3 R3 gateways (gateway_api.register_routes): org admins only (G2); references by name, keys shown once;
    # reconciliation is org evidence (no workspace route reads request records or gateway costs)
    ("GET", "/api/account/workspaces/{workspace_id}/runtime"): "config",
    ("PUT", "/api/account/workspaces/{workspace_id}/runtime"): "config",
    ("GET", "/api/account/workspaces/{workspace_id}/runtime/hosts"): "config",
    ("GET", "/api/account/gateways"): "config",
    ("POST", "/api/account/gateways"): "config",
    ("PATCH", "/api/account/gateways/{gateway_id}"): "config",
    ("DELETE", "/api/account/gateways/{gateway_id}"): "config",
    ("GET", "/api/account/gateways/{gateway_id}/workspace-keys/{workspace_id}"): "config",
    ("PUT", "/api/account/gateways/{gateway_id}/workspace-keys/{workspace_id}"): "config",
    ("DELETE", "/api/account/gateways/{gateway_id}/workspace-keys/{workspace_id}"): "config",
    ("POST", "/api/account/gateways/{gateway_id}/keys"): "config",
    ("DELETE", "/api/account/gateways/{gateway_id}/keys/{token_id}"): "config",
    ("GET", "/api/account/gateways/{gateway_id}/config-snippet"): "config",
    ("POST", "/api/account/gateways/{gateway_id}/reconcile"): "config",
    ("GET", "/api/account/gateways/{gateway_id}/reconcile"): "config",
    ("GET", "/api/account/cost/reconciliation"): "config",
    ("GET", "/api/account/cost/reconciliation/{gateway_id}"): "config",
    # C3 R2 slice 4 cost and budgets (cost_api.register_routes; spec 7.1). Numbers are cc_rules::spend's and
    # budget.rs'; budget and cost-setting writes are audited by cost_store.
    ("GET", "/api/account/cost"): "config",
    ("GET", "/api/account/cost/{workspace_id}"): "config",
    ("GET", "/api/account/budgets"): "config",
    ("PUT", "/api/account/budgets/{workspace_id}"): "config",
    ("DELETE", "/api/account/budgets/{workspace_id}"): "config",
    ("GET", "/api/account/scope-options"): "config",
    ("GET", "/api/account/department-budgets"): "config",
    ("PUT", "/api/account/department-budgets/{department_id}"): "config",
    ("DELETE", "/api/account/department-budgets/{department_id}"): "config",
    ("GET", "/api/account/cost-settings"): "config",
    ("PUT", "/api/account/cost-settings"): "config",
    ("GET", "/api/w/{workspace_id}/budget"): "read",
    ("GET", "/api/health"): "read",  # liveness and the tenant-role state (R3 RLS part 2, SO23), no data
    ("PUT", "/api/debug/setup/switch"): "config",  # switch debug mode (holds live requests): organization admin, typed confirmation, auto-off, audited first
    ("GET", "/api/debug/setup"): "read",  # Debug setup page: is debug mode on, its settings (no content, no controls)
    ("GET", "/api/platform/status"): "read",  # proxy / policy / recording state as booleans and ages (no data, no names)
    ("GET", "/api/version"): "read",  # registered by version_api.register_routes (versions and commit, no data)
    # registered by tool_decisions_api.register_routes (rows hold tool name, class, outcome, ids, gaps; no text)
    ("GET", "/api/tool-decisions/summary"): "read",
    ("GET", "/api/tool-decisions"): "read",
    # registered by client_tool_events.register_routes: the intake takes the push token (or a loopback request in
    # local mode), like /api/push; the gap check is a read (ids and counts)
    ("POST", "/api/client-tool-events"): "push",
    ("GET", "/api/client-tool-events/gap"): "read",
    # registered by attachments_api.register_routes (counts, enums and keyed digests; no content or file names)
    ("GET", "/api/attachments/summary"): "read",
    # D-E2 monitoring roll-ups (monitoring_api): aggregate, content-free; the handler resolves the caller's scope
    ("GET", "/api/monitor/options"): "read",
    ("GET", "/api/monitor/org"): "read",
    ("GET", "/api/monitor/departments/{department_id}"): "read",
    ("GET", "/api/monitor/workspaces/{workspace_id}"): "read",
    ("GET", "/api/monitor/applications/{application_id}"): "read",
    ("GET", "/api/monitor/alerts"): "read",
    ("GET", "/api/monitor/insights"): "read",
    # stored alert states (alert_jobs): read; acknowledge / resolve decided in the handler (org admin, department admin)
    ("GET", "/api/monitor/alert-states"): "read",
    ("POST", "/api/monitor/alert-states/{key}/acknowledge"): "read",
    ("POST", "/api/monitor/alert-states/{key}/resolve"): "read",
}

AuditHook = Callable[[str, str, str, Any, str], Awaitable[None]]  # (actor, action, resource, request, detail)

_principal: ContextVar[Optional[dict]] = ContextVar("cc_dashboard_principal", default=None)


def current_principal() -> Optional[dict]:
    """The signed-in principal of the request being served (None outside a request)."""
    return _principal.get()


def can(permission: str) -> bool:
    p = _principal.get()
    return bool(p) and Role.has_permission(p.get("role", ""), permission)


def route_for(app: Any, scope: dict) -> Optional[tuple[str, str]]:
    """(METHOD, path template) of the route that will serve `scope`, picked as the router picks it (first full
    match); ("MOUNT", path) for a mount; None when nothing matches fully (the router will answer 404/405)."""
    if scope.get("type") == "websocket":
        method = WS
    else:
        method = "GET" if scope.get("method") == "HEAD" else scope.get("method", "")
    for route in app.router.routes:
        match, _ = route.matches(scope)
        if match == Match.FULL:
            return ("MOUNT", route.path) if isinstance(route, Mount) else (method, route.path)
    return None


def permission_for(hit: Optional[tuple[str, str]]) -> Optional[str]:
    if hit is None:
        return None
    if hit[0] == "MOUNT":
        return PUBLIC if hit[1] in PUBLIC_MOUNTS else None
    return ROUTE_PERMISSIONS.get(hit)


def bearer_from(headers: Mapping[str, str], cookies: Mapping[str, str], method: str, path: str) -> str:
    auth = headers.get("authorization", "")
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    if (method == "GET" and path == COOKIE_PATH) or (method == WS and path in WS_COOKIE_PATHS):
        return cookies.get(COOKIE_NAME, "")
    return ""


def api_cookie_token(headers: Mapping[str, str], cookies: Mapping[str, str], method: str) -> str:
    """The browser session cookie as a token, or "". A change (anything but GET / HEAD / OPTIONS) needs the CSRF header; and an
    Origin header, when the browser sends one, must be this server (a missing one is a non-browser client)."""
    token = cookies.get(API_COOKIE_NAME, "")
    if not token:
        return ""
    if method.upper() in SAFE_METHODS:
        return token
    if headers.get(CSRF_HEADER, "") != "1":
        return ""
    origin = headers.get("origin", "")
    if origin and not same_origin(headers, "https" if origin.startswith("https") else "http"):
        return ""
    return token


def same_origin(headers: Mapping[str, str], scope_scheme: str) -> bool:
    """The Origin header names this very server: same scheme (ws<->http, wss<->https), host and port as the request's
    Host header. Missing, "null" or anything else is False."""
    origin, host = headers.get("origin", ""), headers.get("host", "")
    if not origin or not host:
        return False
    try:
        o = urlsplit(origin)
    except ValueError:
        return False
    want = {"ws": "http", "wss": "https", "http": "http", "https": "https"}.get(scope_scheme)
    return bool(want) and o.scheme == want and o.netloc.lower() == host.lower() and not o.path.strip("/")


def _same(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


def public_base(request: Any) -> str:
    """The dashboard's public origin (`scheme://host[:port]`, no trailing slash): CC_DASHBOARD_PUBLIC_URL as read at
    startup (`app.state.public_url`), else the request's own base URL."""
    url = getattr(request.app.state, "public_url", None)
    return url or str(request.base_url).rstrip("/")


def cookie_secure(request: Any) -> bool:
    """Whether a cookie the dashboard sets is `Secure`: iff the public URL is https when CC_DASHBOARD_PUBLIC_URL is
    set (behind a TLS-terminating proxy the dashboard itself sees http), else iff the request came in over https."""
    url = getattr(request.app.state, "public_url", None)
    return url.startswith("https://") if url else request.url.scheme == "https"


def cookie_secure_scope(app: Any, scope: Any) -> bool:
    """`cookie_secure` for a bare ASGI scope (the public URL's scheme when set, else the connection's)."""
    url = getattr(app.state, "public_url", None)
    return url.startswith("https://") if url else scope.get("scheme") == "https"


def set_session_cookie(response: Any, token: str, request: Any) -> None:
    """The live-stream cookies: HttpOnly, SameSite=Strict, one per path in COOKIE_PATHS (/api/events and the
    breakpoint socket), each sent only to its own path. Secure per `cookie_secure` (the public URL's scheme when
    CC_DASHBOARD_PUBLIC_URL is set, else the request's)."""
    for path in COOKIE_PATHS:
        response.set_cookie(COOKIE_NAME, token, max_age=_auth.TOKEN_EXPIRY_HOURS * 3600, path=path, httponly=True,
                            samesite="strict", secure=cookie_secure(request))
    for path in API_COOKIE_PATHS:
        response.set_cookie(API_COOKIE_NAME, token, max_age=_auth.TOKEN_EXPIRY_HOURS * 3600, path=path, httponly=True,
                            samesite="strict", secure=cookie_secure(request))


def clear_session_cookie(response: Any) -> None:
    for path in COOKIE_PATHS:
        response.delete_cookie(COOKIE_NAME, path=path)
    for path in API_COOKIE_PATHS:
        response.delete_cookie(API_COOKIE_NAME, path=path)


def _now() -> float:
    """The clock the refusal aggregator reads (a module attribute so tests can move it)."""
    return time.time()


def _redacted_path(path: str) -> str:
    """The request path for an audit row with every segment the secret detector flags replaced (a key-shaped prompt
    label in `PUT /api/prompts/{name}/labels/{label}` must not reach cc_audit_log; Task 8b). Kinds only, Rust."""
    try:
        from context_compiler import _core
        if not _core.safety_secret_findings(path):
            return path
        return "/".join("[REDACTED_SECRET]" if seg and _core.safety_secret_findings(seg) else seg
                        for seg in path.split("/"))
    except Exception:  # noqa: BLE001 - an old core without the detector: the path as before
        return path


class RefusalAggregator:
    """Bounded, counted de-duplication of audit rows for unauthenticated noise. Per (peer, action, resource) key and
    minute the first `budget` refusals are written individually; the rest are counted, and one summary row
    ("count=N suppressed=M") is written when the key's minute rolls over or the key is evicted by the cap. Keys use the
    route template, never the raw path, so varying the URL does not defeat it."""

    def __init__(self, *, cap: int = 4096, clock: Optional[Callable[[], float]] = None):
        self._cap = cap
        self._clock = clock
        self._keys: dict = {}  # insertion order = age; value [minute, total, budget, stub]

    @staticmethod
    def _summary(key: tuple, st: list) -> Optional[tuple]:
        _, total, budget, stub = st
        if total <= budget:
            return None
        return (key[1], key[2], stub, f"count={total} suppressed={total - budget}")

    def offer(self, peer: str, action: str, resource: str, request: Any, detail: str, *, budget: int = 1) -> list:
        """Returns the (action, resource, request, detail) rows to write now: the refusal itself while within
        budget, and/or a summary of a finished minute or an evicted key."""
        now = (self._clock or _now)()
        minute = int(now // 60)
        key = (peer, action, resource)
        out: list = []
        st = self._keys.get(key)
        if st is not None and st[0] != minute:
            summary = self._summary(key, st)
            if summary:
                out.append(summary)
            del self._keys[key]
            st = None
        if st is None:
            while len(self._keys) >= self._cap:  # evict the oldest key, flushing its summary
                old_key = next(iter(self._keys))
                summary = self._summary(old_key, self._keys.pop(old_key))
                if summary:
                    out.append(summary)
            stub = SimpleNamespace(client=getattr(request, "client", None),
                                   headers={"user-agent": request.headers.get("user-agent", "")[:500]},
                                   url=SimpleNamespace(path=resource))
            st = self._keys[key] = [minute, 0, budget, stub]
        st[1] += 1
        if st[1] <= budget:
            out.append((action, resource, request, detail))
        return out


class AccessControl(BaseHTTPMiddleware):
    """Authenticate, authorize (deny by default) and audit every request."""

    def __init__(self, app: Any, *, routes_app: Any, users: Any, bind_host: str, api_key: str = "",
                 push_token: str = "", audit: Optional[AuditHook] = None, rate_limit_per_min: int = 5000,
                 delegated: bool = False):
        super().__init__(app)
        self._delegated = delegated  # D-E1b: a scope.ScopeGuard inside decides deferred delegated routes
        self._routes_app = routes_app
        self._users = users
        self._bind_host = bind_host
        self._api_key = api_key
        self._push_token = push_token
        self._audit = audit
        self._rate_limit = rate_limit_per_min
        self._rates: dict = {}
        self._refusals = RefusalAggregator()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "websocket":  # BaseHTTPMiddleware would pass these straight through
            await self._websocket(scope, receive, send)
            return
        await super().__call__(scope, receive, send)

    async def _websocket(self, scope: Any, receive: Any, send: Any) -> None:
        """Deny-by-default for WebSocket connections: same origin, a credential, a declared route and a role that has
        its permission; otherwise accept-and-close with 4401/4403 (so the browser sees the reason) and never call the
        app."""
        conn = HTTPConnection(scope)
        hit = route_for(self._routes_app, scope)
        permission = permission_for(hit)
        action = (f"{hit[0]} {hit[1]}" if hit else f"{WS} unmatched")[:50]

        async def refuse(code: int, actor: str, detail: str) -> None:
            if actor == "anonymous":
                await self._record_anonymous(action, hit, conn, detail)
            else:
                await self._record(actor, action, conn, detail)
            message = await receive()
            if message.get("type") != "websocket.connect":
                return
            await send({"type": "websocket.accept"})
            await send({"type": "websocket.close", "code": code, "reason": detail[:120]})

        if self._rate_limited(conn) is not None:
            await refuse(WS_RATE_LIMITED, "anonymous", "status=4429 rate limited")
            return
        if not same_origin(conn.headers, scope.get("scheme", "ws")):
            await refuse(WS_FORBIDDEN, "anonymous", "status=4403 cross-origin or missing Origin")
            return
        principal = self.authenticate(conn, permission, method=WS)
        if principal is None:
            await refuse(WS_UNAUTHENTICATED, "anonymous", "status=4401")
            return
        if permission is None or permission == PUBLIC or not Role.has_permission(principal["role"], permission):
            detail = "status=4403" + ("" if permission else " undeclared route")
            await refuse(WS_FORBIDDEN, principal["sub"], detail)
            return
        scope.setdefault("state", {})["user"] = principal
        reset = _principal.set(principal)
        try:
            await self.app(scope, receive, send)
        finally:
            _principal.reset(reset)

    def authenticate(self, request: Any, permission: Optional[str], *, method: Optional[str] = None) -> Optional[dict]:
        token = bearer_from(request.headers, request.cookies, method or request.method, request.url.path)
        if not token and (method or request.method) != WS:  # the browser session (a cookie the page cannot read)
            token = api_cookie_token(request.headers, request.cookies, method or request.method)
        if token:
            if _same(token, self._push_token):
                return {"sub": "push-token", "role": Role.PUSHER, "via": "push_token"}
            if _same(token, self._api_key):
                return {"sub": "api-key", "role": Role.ADMIN, "via": "api_key"}
            keyed = self._users.user_for_api_key(token) if token.startswith("aqk_") else None
            if keyed is not None:  # a personal API key: the account's own role, read at this request
                return {"sub": keyed.username, "role": keyed.role, "via": "user_api_key"}
            payload = verify_token(token)
            if payload:
                user = self._users.get_user(payload["sub"])
                if user is not None and user.active and session_current(payload, user) \
                        and not self._users.session_revoked(token):  # signed out (the users file, shared)
                    return {"sub": user.username, "role": user.role, "via": "token"}
            return None
        peer = request.client.host if request.client else None
        if permission == "push" and is_local_request(peer, request.headers, self._bind_host):
            return {"sub": "local", "role": Role.PUSHER, "via": "local"}
        return None

    def _rate_limited(self, request: Any) -> Optional[JSONResponse]:
        ip = client_ip(request)  # F-09: the forwarded address only from a CC_TRUSTED_PROXIES peer
        now = time.time()
        data = self._rates.pop(ip, None)  # re-inserted last: the table's order is least recently seen first
        if data is None or now > data["reset"]:
            data = {"count": 0, "reset": now + 60}
        data["count"] += 1
        self._rates[ip] = data
        if len(self._rates) > RATE_TABLE_CAP:  # bounded: finished windows go first, then the least recently seen
            for k in [k for k, v in self._rates.items() if now > v["reset"]]:
                del self._rates[k]
            for k in list(self._rates)[:max(0, len(self._rates) - RATE_TABLE_CAP)]:
                del self._rates[k]
        if data["count"] > self._rate_limit:
            return JSONResponse(status_code=429,
                                content={"error": f"Rate limit exceeded. Max {self._rate_limit} requests per minute."},
                                headers={"Retry-After": str(int(data["reset"] - now))})
        return None

    async def _record(self, actor: str, action: str, request: Any, detail: str, *, resource: Optional[str] = None) -> None:
        if self._audit is None:
            return
        try:
            await self._audit(actor, action, (resource if resource is not None else _redacted_path(request.url.path))[:255],
                              request, detail)
        except Exception:
            pass  # auditing never breaks a request

    async def _record_anonymous(self, action: str, hit: Any, request: Any, detail: str, *, budget: int = 1) -> None:
        """Anonymous noise: counted per (peer, route template, minute), see RefusalAggregator."""
        if self._audit is None:
            return
        peer = request.client.host if request.client else "unknown"
        try:
            rows = self._refusals.offer(peer, action, hit[1] if hit else "unmatched", request, detail, budget=budget)
        except Exception:
            return
        for act, resource, req, det in rows:
            await self._record("anonymous", act, req, det, resource=resource)

    async def dispatch(self, request: Any, call_next: Any) -> Any:
        hit = route_for(self._routes_app, request.scope)
        permission = permission_for(hit)
        if permission == RUNTIME or (request.method == "OPTIONS" and hit is None):
            return await call_next(request)  # an OPTIONS no route serves is a CORS preflight: it carries no data
        if hit not in RATE_EXEMPT:  # public routes are counted too (the sign-in form, the SPA, SSO, SCIM, OAuth)
            limited = self._rate_limited(request)
            if limited is not None:
                return limited
        if permission == PUBLIC:
            return await call_next(request)
        action = (f"{hit[0]} {hit[1]}" if hit else f"{request.method} unmatched")[:50]
        principal = self.authenticate(request, permission)
        if principal is None:
            # a refused anonymous write is always recorded; anonymous read probes are counted per minute
            if request.method in WRITE_METHODS:
                await self._record("anonymous", action, request, "status=401")
            else:
                await self._record_anonymous(action, hit, request, "status=401")
            return JSONResponse(status_code=401, content={"error": "Unauthorized. Sign in at /api/auth/login."})
        request.state.user = principal
        if permission is None and hit is not None:
            await self._record(principal["sub"], action, request, "status=403 undeclared route")
            return JSONResponse(status_code=403, content={"error": "forbidden: this route declares no permission"})
        pending = None
        if permission is not None and not Role.has_permission(principal["role"], permission):
            refusal = {"error": f"forbidden: role '{principal['role']}' lacks '{permissions.label(permission)}'"}
            from context_compiler.delegated_access import route_action
            if not self._delegated or route_action(hit) is None:
                await self._record(principal["sub"], action, request, "status=403")
                return JSONResponse(status_code=403, content=refusal)
            # D-E1b: a delegated route; scope.ScopeGuard admits it only on a Rust delegated allow, else answers this
            pending = request.state.cc_delegated_pending = refusal
        reset = _principal.set(principal)
        try:
            response = await call_next(request)
        except Exception:
            if request.method in WRITE_METHODS and permission != "push":
                await self._record(principal["sub"], action, request, "status=500")
            raise
        finally:
            _principal.reset(reset)
        if request.method in WRITE_METHODS and permission != "push":
            await self._record(principal["sub"], action, request, f"status={response.status_code}")
        elif pending is not None and response.status_code == 403:  # a refused read, recorded as before
            await self._record(principal["sub"], action, request, "status=403")
        return response


def max_body_bytes() -> int:
    """The largest request body the dashboard reads, in bytes: `CC_DASHBOARD_MAX_BODY_BYTES`, default 10 MB. Unset,
    not a number or below 1: the default (a bad value never means "no limit")."""
    try:
        n = int(os.environ.get(MAX_BODY_ENV, "") or 0)
    except ValueError:
        n = 0
    return n if n > 0 else DEFAULT_MAX_BODY_BYTES


class BodyLimit:
    """Pure ASGI middleware, outside authentication: an HTTP request whose body is larger than `limit` bytes is
    answered 413 `request_too_large`. A declared Content-Length over the limit (or one that is not a number) is
    refused before anything is read or routed; a body without one (chunked) is counted as it is read and refused at
    the first byte past the limit, whatever the handler does with the failed read. Handlers keep their own, smaller
    caps."""

    def __init__(self, app: Any, *, limit: Optional[int] = None):
        self.app = app
        self._limit = int(limit) if limit else max_body_bytes()

    def _refusal(self) -> JSONResponse:
        return JSONResponse(status_code=413, headers={"Connection": "close"},
                            content={"error": f"the request body is larger than {self._limit} bytes "
                                              f"({MAX_BODY_ENV})", "code": TOO_LARGE_CODE, "max_bytes": self._limit})

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = next((v for k, v in scope.get("headers") or [] if k == b"content-length"), None)
        if declared is not None:
            try:
                size = int(declared.decode("latin-1").strip())
            except ValueError:
                size = -1
            if size < 0 or size > self._limit:
                await self._refusal()(scope, receive, send)
                return
        state = {"read": 0, "over": False, "started": False, "refused": False}

        class _TooLarge(Exception):
            pass

        async def counted() -> Any:
            if state["over"]:
                raise _TooLarge()
            message = await receive()
            if message.get("type") == "http.request":
                state["read"] += len(message.get("body") or b"")
                if state["read"] > self._limit:
                    state["over"] = True
                    raise _TooLarge()
            return message

        async def refuse_once() -> None:
            if not state["refused"]:
                state["refused"] = True
                await self._refusal()(scope, receive, send)

        async def guarded(message: Any) -> None:
            if state["over"] and not state["started"]:
                await refuse_once()  # whatever the handler made of the failed read, the answer is 413
                return
            if state["refused"]:
                return
            if message.get("type") == "http.response.start":
                state["started"] = True
            await send(message)

        try:
            await self.app(scope, counted, guarded)
        except Exception:
            if not state["over"] or state["started"]:
                raise
            await refuse_once()


class HostAllowlist:
    """Defence in depth against DNS rebinding: a request (HTTP or WebSocket) whose Host header names no entry of
    security.host_allowlist() is refused before authentication: 400 for HTTP, close code 4400 for a socket. A
    rebinding page sends its own host name, so it never reaches a route even with the user's cookie."""

    def __init__(self, app: Any, *, allowed: list):
        self.app = app
        self._allowed = list(allowed)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        host = HTTPConnection(scope).headers.get("host", "")
        if host_allowed(host, self._allowed, scope.get("scheme", "http")):
            await self.app(scope, receive, send)
            return
        reason = "this dashboard does not serve the host named in the request (CC_DASHBOARD_ALLOWED_HOSTS)"
        if scope["type"] == "http":
            await JSONResponse(status_code=400, content={"error": reason})(scope, receive, send)
            return
        message = await receive()
        if message.get("type") == "websocket.connect":
            await send({"type": "websocket.accept"})
            await send({"type": "websocket.close", "code": WS_BAD_HOST, "reason": reason[:120]})
