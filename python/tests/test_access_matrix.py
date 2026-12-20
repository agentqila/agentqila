"""Golden role x route matrix (access control slice A1): who gets through the access middleware for every route in the
table, recorded from the code BEFORE the route table became route -> registered action, compared after.

`fixtures/access/role_route_matrix.json` holds, per route and per credential, the middleware's verdict (status and, for
a refusal, the message). 0 diffs is the success measure; regenerate only with `CC_RECORD_GOLDEN=1` and only to record
an intended change of who may do what (never as part of a refactor).
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from starlette.requests import Request  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402

from context_compiler.dashboard import access  # noqa: E402
from context_compiler.dashboard.auth import create_token  # noqa: E402

MATRIX = Path(__file__).resolve().parents[2] / "fixtures" / "access" / "role_route_matrix.json"
API_KEY, PUSH = "k" * 40, "p" * 40
#: judges, rules, collections and the execution log (judge_api.py): reads are `read`, changes `config`; 404 while the flag is off
JUDGE_ROUTES = {
    "GET /api/judges/schema", "GET /api/judges", "GET /api/judges/{judge_id}", "GET /api/judges/{judge_id}/calibration", "GET /api/judge-rules",
    "GET /api/judge-rules/{rule_id}", "POST /api/judge-rules/preview", "GET /api/judge-collections", "GET /api/judge-collections/{collection_id}",
    "GET /api/judge-executions", "GET /api/judge-spend", "POST /api/judges", "PATCH /api/judges/{judge_id}", "POST /api/judges/{judge_id}/versions",
    "PATCH /api/judges/{judge_id}/versions/{version}", "POST /api/judges/{judge_id}/versions/{version}/publish", "POST /api/judges/{judge_id}/fork",
    "POST /api/judges/{judge_id}/versions/{version}/test", "POST /api/judge-rules", "PATCH /api/judge-rules/{rule_id}", "DELETE /api/judge-rules/{rule_id}",
    "POST /api/judge-rules/{rule_id}/{action}", "POST /api/judge-collections", "POST /api/judge-collections/{collection_id}/versions",
    "PATCH /api/judge-collections/{collection_id}/versions/{version}", "POST /api/judge-collections/{collection_id}/versions/{version}/publish",
    "POST /api/judge-collections/{collection_id}/apply", "POST /api/judge-executions/{execution_id}/retry",
    # configurable, governed judges (judge_config_api.py): reads `read`, authoring `judges.author`, approving and policy `judges.approve`
    "GET /api/judge-policy", "GET /api/judge-test-sets", "GET /api/judge-test-sets/{set_id}", "GET /api/judge-disagreement", "GET /api/judge-breaches",
    "GET /api/judges/{judge_id}/history", "GET /api/judges/{judge_id}/diff", "GET /api/judges/{judge_id}/report", "GET /api/judges/{judge_id}/export",
    "GET /api/judges/{judge_id}/versions/{version}/forecast", "PUT /api/judge-policy", "POST /api/judge-import", "POST /api/judge-test-sets",
    "DELETE /api/judge-test-sets/{set_id}", "POST /api/judges/{judge_id}/versions/{version}/dry-run", "POST /api/judges/{judge_id}/versions/{version}/submit",
    "POST /api/judges/{judge_id}/versions/{version}/withdraw", "POST /api/judges/{judge_id}/versions/{version}/activate",
    "POST /api/judges/{judge_id}/versions/{version}/approve", "POST /api/judges/{judge_id}/versions/{version}/retire",
    "POST /api/judges/{judge_id}/versions/{version}/rollback",
}
#: connector instances (integrations_api.py): admin-gated (`config`) for reads and changes, ORG scope; 404 while the connectors flag is off
CONNECTOR_ROUTES = {
    "GET /api/connectors/schema", "GET /api/connectors", "POST /api/connectors", "GET /api/connectors/{connector_id}",
    "PATCH /api/connectors/{connector_id}", "DELETE /api/connectors/{connector_id}", "POST /api/connectors/{connector_id}/enable",
    "POST /api/connectors/{connector_id}/disable", "POST /api/connectors/{connector_id}/test", "GET /api/connectors/{connector_id}/dead-letters",
    "POST /api/connectors/from-preset", "POST /api/connectors/{connector_id}/backfill", "GET /api/connectors/status", "POST /api/connectors/draft-test",
    "DELETE /api/connectors/{connector_id}/dead-letters", "POST /api/connectors/{connector_id}/dead-letters/retry",  # preset gallery and audit-sink backfill (E5)
    "GET /api/connectors/{connector_id}/pull-runs", "POST /api/connectors/{connector_id}/pull-now",  # usage pull run history and Pull now
}
#: model connections and role bindings (models_api.py): reads are `read`, changes `config`
MODEL_ROUTES = {
    "GET /api/models/schema",
    "GET /api/models/connections",
    "GET /api/models/connections/{connection_id}",
    "GET /api/models/bindings",
    "POST /api/models/bindings/check",
    "GET /api/models/roles/{role}/explain",
    "POST /api/models/slm-worth-it",
    "POST /api/models/cost-estimate",
    "POST /api/models/connections",
    "PATCH /api/models/connections/{connection_id}",
    "DELETE /api/models/connections/{connection_id}",
    "POST /api/models/connections/{connection_id}/test",
    "POST /api/models/connections/{connection_id}/discover",
    "POST /api/models/discover-local",
    "PUT /api/models/bindings/{role}",
    "DELETE /api/models/bindings/{role}",
}
#: enforcement coverage (enforcement_coverage_api.py): reads are `read`, the target change `config`; 404 while the flag is off
COVERAGE_ROUTES = {
    "GET /api/governance/coverage", "GET /api/governance/coverage/targets", "GET /api/governance/coverage/{application}",
    "PUT /api/governance/coverage/targets",
    "GET /api/w/{workspace_id}/governance/capability-coverage",  # capability coverage matrix: read, workspace member
}
#: invoice reconciliation (reconcile_api.py): `config` (administrators), ACCOUNT scope
RECONCILE_ROUTES = {
    "GET /api/account/reconcile/schema", "GET /api/account/reconcile/imports", "POST /api/account/reconcile/imports",
    "GET /api/account/reconcile/imports/{import_id}",
}
#: extensions (ext_api.py): the schema is a read, everything else an admin (`config`) action
EXTENSION_ROUTES = {
    "GET /api/extensions/schema",
    "GET /api/extensions",
    "GET /api/extensions/provides",
    "POST /api/extensions/validate",
    "POST /api/extensions/install",
    "POST /api/extensions/{extension_id}/review",
    "POST /api/extensions/{extension_id}/enable",
    "POST /api/extensions/{extension_id}/disable",
    "POST /api/extensions/{extension_id}/remove",
    "POST /api/extensions/{extension_id}/kill",
    "POST /api/extensions/{extension_id}/unkill",
    "POST /api/extensions/requests/{state_id}/approve",
    "POST /api/extensions/requests/{state_id}/reject",
    "GET /api/community/catalog",
}
IDENTITY_SYNC_ROUTES = {  # automatic identity (identity_sync_api.py): org admins; mappings also for a department admin (decided in the handler)
    "GET /api/account/identity/auto/config", "PUT /api/account/identity/auto/config", "POST /api/account/identity/auto/test",
    "GET /api/account/identity/auto/groups", "POST /api/account/identity/auto/preview", "POST /api/account/identity/auto/apply",
    "GET /api/account/identity/auto/runs", "GET /api/account/identity/auto/mappings", "POST /api/account/identity/auto/mappings",
    "DELETE /api/account/identity/auto/mappings/{mapping_id}",
}
#: prompt registry (prompt_api.py): the role gate is `read` for every method; the namespace read/manage decision is made in the handler
PROMPT_ROUTES = {
    "GET /api/prompts/schema", "GET /api/prompts", "POST /api/prompts", "GET /api/prompts/{name}",
    "POST /api/prompts/{name}/versions", "PUT /api/prompts/{name}/labels/{label}", "POST /api/prompts/{name}/rollback",
    "GET /api/prompts/{name}/resolve", "POST /api/prompts/{name}/archive",
}
ADDED_SINCE = PROMPT_ROUTES | IDENTITY_SYNC_ROUTES | JUDGE_ROUTES | CONNECTOR_ROUTES | MODEL_ROUTES | COVERAGE_ROUTES | RECONCILE_ROUTES | EXTENSION_ROUTES | {
    "GET /api/reports/pilot",  # pilot value report (read; workspace scope class; counts and tool names only)
    "GET /api/setup/mode", "PUT /api/setup/mode", "GET /api/setup/preset", "POST /api/setup/preset", "GET /api/setup/adopters", "GET /api/setup/export",  # admin Setup screen (config; setup_api.py)
    "POST /api/auth/signin-link", "GET /auth/signin-link",  # one-time loopback sign-in link for `aq quickstart` (signin_link.py)
    "GET /api/spans/{span_id}/tree",  # span subtree (read, same gate as the span calls)
    "GET /api/posture/agentic", "POST /api/posture/agentic/attest",  # agentic security posture (read; the Rust scope rule gates it, like compliance frameworks)
    "GET /api/features/control", "POST /api/features/plan", "POST /api/features/switch", "POST /api/features/kill", "POST /api/features/override", "POST /api/features/overrides/clear",  # admin feature switches (config): audit first, risky ones need a second approver
    "GET /api/features/requests", "POST /api/features/requests/{request_id}/approve", "POST /api/features/requests/{request_id}/reject",
    "POST /api/features/requests/{request_id}/cancel",
    "GET /api/system/map",  # System map (read): how the pieces connect
    "GET /api/profile/api-keys", "POST /api/profile/api-keys", "DELETE /api/profile/api-keys/{key_id}",  # personal API keys (the caller's own; read)
    "POST /api/otlp/v1/traces", "POST /api/otlp/v1/steps", "POST /v1/traces", "POST /api/runtime/managed/bedrock/traces", "POST /api/runtime/managed/bedrock/tool-check",  # observe-only ingest (runtime-token routes: their own credential, not a role)
    "GET /api/catalog/levels", "GET /api/catalog/rollup", "GET /api/catalog/policy-locks", "POST /api/policy/exceptions", "GET /api/policy/exceptions",  # Context catalog page (read; catalog scope class)
    "POST /api/policy/exceptions/{exception_id}/approve", "POST /api/policy/exceptions/{exception_id}/deny", "POST /api/policy/exceptions/{exception_id}/revoke",  # admin (config)
    "PUT /api/admin/catalog/policy-locks", "DELETE /api/admin/catalog/policy-locks", "POST /api/admin/catalog/registry/withhold",
    "DELETE /api/admin/catalog/registry/withhold/{asset_id}", "DELETE /api/admin/catalog/registry/agents/{asset_id}",  # registry writes (config)
    "GET /api/catalog/registry", "GET /api/catalog/health","GET /api/catalog/assets/{asset_id}/effective-policy",  # What my agents use and an asset's effective policy (read, catalog scope class)
    "GET /api/account/scope-options", "GET /api/account/department-budgets", "PUT /api/account/department-budgets/{department_id}", "DELETE /api/account/department-budgets/{department_id}",  # scope ladders: department budgets and the scope picker (config)
    "GET /api/account/levels",  # the Level, Workspace and Department columns of Admin > Users and Groups (users, account class)
    "PUT /api/account/identity/service-principals/{principal_id}/owner",  # name the accountable user of a service principal (users, account class)
    "GET /api/onboarding", "POST /api/onboarding",  # Get started checklist (read; the caller's own progress)
    "GET /api/admin/flow",  # Admin console guide (read, global): the setup order and page links, a static Rust table
    "GET /api/features/map", "GET /api/features/state",  # Feature Map (cc-policy features): read, so every role's UI can resolve what is on
    "GET /api/scope/pipeline-fired", "GET /api/scope/pipeline-graph",  # pipeline graph per run/session/agent: scope-decided reads
    "GET /api/w/{workspace_id}/agent-registry/{name}/pipeline-fired", "GET /api/w/{workspace_id}/agent-registry/{name}/pipeline-graph",
    "GET /api/me/view-as", "POST /api/me/view-as", "DELETE /api/me/view-as",  # view as: an org admin's read-only role preview (read; the handler requires an org admin)
    "GET /api/account/org-tree", "PUT /api/account/org-name",  # the organization tree (read, scope class global): Rust filters it to what the caller may see
    "GET /api/account/scope-prefs", "PUT /api/account/scope-prefs",  # the caller's own sidebar preferences (read, scope class global)
    "GET /api/me/view-scopes",  # view levels: the levels the caller may look at a page from (read, scope class global)
    "GET /api/me/view",  # role-based views: the caller's own view (read, scope class global; shared mode only, 404 locally)
    "GET /api/profile", "PATCH /api/profile", "POST /api/profile/password", "POST /api/profile/sessions/end-others",  # Profile page: the caller's own account, read
    "GET /api/admin/users/{username}/profile",  # an admin's read-only view of another account: users permission
    # widget dashboards (widgets_api.py): reads are `read`, changes `config`; the query is a POST that only reads
    "GET /api/dashboards/schema", "GET /api/dashboards", "GET /api/dashboards/{dashboard_id}", "GET /api/dashboards/{dashboard_id}/export", "POST /api/dashboards", "PUT /api/dashboards/{dashboard_id}", "DELETE /api/dashboards/{dashboard_id}", "POST /api/dashboards/{dashboard_id}/default", "POST /api/dashboards/{dashboard_id}/adopt-original", "POST /api/dashboards/{dashboard_id}/my-copy","POST /api/dashboards/import", "POST /api/widgets/query", "POST /api/widgets/query.csv",
    "GET /api/w/{workspace_id}/agent-registry", "GET /api/w/{workspace_id}/agent-registry/{name}",  # agent registry: members read (scope.py WS_MEMBER)
    "PUT /api/w/{workspace_id}/agent-registry/{name}", "PUT /api/w/{workspace_id}/agent-registry/{name}/applications/{application_id}",
    "DELETE /api/w/{workspace_id}/agent-registry/{name}/applications/{application_id}",  # registry writes: workspace admin (WS_MANAGE)
    "POST /api/runtime/agent/proposals",  # autowire: an SDK reports an agent id its application does not list (runtime credential, pending proposal only)
    "GET /api/w/{workspace_id}/agent-proposals", "PUT /api/w/{workspace_id}/agent-proposals/settings",
    "POST /api/w/{workspace_id}/agent-proposals/{application_id}/{agent}/approve", "POST /api/w/{workspace_id}/agent-proposals/{application_id}/{agent}/dismiss",  # agent proposals: workspace admin (scope.py WS_MANAGE)
    "POST /api/runtime/application/proposals",  # lab applications: an SDK reports its framework (runtime credential, pending proposal only)
    "GET /api/w/{workspace_id}/application-proposals", "POST /api/w/{workspace_id}/application-proposals/{name}/approve",
    "POST /api/w/{workspace_id}/application-proposals/{name}/dismiss",  # proposals: workspace admin (scope.py WS_MANAGE)
    "GET /api/w/{workspace_id}/applications/{application_id}/agents", "GET /api/w/{workspace_id}/applications/{application_id}/runs",  # per-agent view, attributed runs: members
    "POST /api/w/{workspace_id}/applications/{application_id}/agents/{agent_id}/register",  # register a discovered agent: workspace admin
    "GET /api/settings/evaluation/coverage", "PUT /api/settings/evaluation/coverage", "GET /api/eval/pipeline/status", "POST /api/eval/pipeline/retry", "GET /api/eval/jobs",  # eval E8: async pipeline (read / config), WORKSPACE scope
    "GET /api/runs/compare",  # compare two runs: read, RUN_PAIR scope (both ids decided like a run route)
    "GET /api/runs/{run_id}/signals",  # run timeline node signals (read, RUN scope)
    "POST /api/actions/{key}/pilot", "POST /api/actions/{key}/promote", "POST /api/actions/{key}/apply", "GET /api/actions/{key}/example-request",  # Action cards: pilot steps (write) and the example request (read)
    "GET /api/actions", "GET /api/runs/{run_id}/actions", "POST /api/actions/{key}/state", "POST /api/actions/{key}/preview",  # Action Center (read / read RUN scope / write / preview: read)
    "GET /api/runs/{run_id}/incidents",  # incidents linked to the run (read, RUN scope)
    "GET /api/runs/{run_id}/injection",  # injection events of the run (read, RUN scope)
    "GET /api/runs/{run_id}/trace-view","GET /api/eval/low-scoring-runs",  # eval v2 E7: trace viewer (read; text gated by Rust visibility), run scope / WORKSPACE scope
    "GET /api/settings/evaluation/quality", "PUT /api/settings/evaluation/quality", "GET /api/eval/trends", "GET /api/eval/drift",  # eval v2 E5: online quality (read / config)
    "GET /api/eval/baseline", "PUT /api/eval/baseline", "POST /api/eval/gate",  # eval E6: pinned baseline (read; config + workspace admin) and the regression gate (read, computes only)
    "POST /api/eval/datasets/from-traces", "POST /api/eval/export-traces", "POST /api/eval/import-run", "POST /api/eval/datasets/generate", "PUT /api/eval/datasets/{name}/review-settings",  # evaluation v2 E3: datasets and human review
    "GET /api/eval/review/options", "GET /api/eval/review/queue", "POST /api/eval/review/claim", "POST /api/eval/review/assign",
    "GET /api/eval/review/reviewers", "POST /api/eval/review/goldens", "POST /api/eval/review/labels",
    "GET /api/eval/review/calibration", "GET /api/eval/review/labels.csv",
    "GET /api/catalog/nodes/{node_id}/history",  # namespace console: a node's recorded changes: read; the handler needs Rust manage on it
    "GET /api/catalog/nodes/{node_id}/people",  # namespace console: who reaches a node and why: read; the handler needs Rust manage on it
    "GET /api/account/access-report", "GET /api/account/access-history",  # access plan E: export and history (users permission, ACCOUNT scope)
    "GET /api/account/access-reviews", "POST /api/account/access-reviews", "GET /api/account/access-reviews/{review_id}",  # access plan E: review campaigns (read + Rust owner-scope decision, GLOBAL scope)
    "PUT /api/account/access-reviews/{review_id}/items/{item_id}", "POST /api/account/access-reviews/{review_id}/close",
    "POST /api/account/access-reviews/{review_id}/apply",
    "POST /api/account/identity/mappings/preview", "GET /api/account/identity/drift",  # access plan D: IdP mapping preview and drift (users permission, ACCOUNT scope)
    "GET /api/account/custom-roles", "POST /api/account/custom-roles", "PUT /api/account/custom-roles/{role_id}",  # access plan C: custom roles and assignments (users permission, ACCOUNT scope)
    "DELETE /api/account/custom-roles/{role_id}", "GET /api/account/role-assignments", "POST /api/account/role-assignments",
    "DELETE /api/account/role-assignments/{assignment_id}",
    "GET /api/account/role-schema", "GET /api/account/custom-roles/{role_id}/history",  # role-based views (custom roles v2): users permission, ACCOUNT scope
    "POST /api/account/custom-roles/{role_id}/revert", "POST /api/account/custom-roles/{role_id}/archive",
    "POST /api/account/custom-roles/{role_id}/restore", "POST /api/account/custom-roles/{role_id}/impact",
    "DELETE /api/account/workspaces/{workspace_id}", "POST /api/account/workspaces/{workspace_id}/transfer-ownership",  # access plan B: delete (config, ACCOUNT scope) and ownership transfer (read, WS_MANAGE)
    "POST /api/auth/users/{username}/password-reset",  # admin-issued one-time password: users permission, ORG scope
    "GET /api/admin/users", "GET /api/admin/users/{username}/access", "GET /api/admin/users/{username}/history",  # consolidated Users view (admin_users): users permission, ORG scope
    "GET /api/account/users/{user_id}/access", "GET /api/account/roles",  # access_view: users permission, ACCOUNT scope (org admins)
    "GET /api/connect/provider-keys", "PUT /api/connect/provider-keys/{family}", "DELETE /api/connect/provider-keys/{family}", "POST /api/connect/provider-keys/check",  # sealed provider keys: config
    "GET /api/switchboard", "GET /api/settings/instance", "GET /api/settings/story", "GET /api/settings/presets", "PUT /api/settings/instance/{name}", "DELETE /api/settings/instance/{name}",  # admin-editable instance settings: config
    "GET /api/monitor/alert-states", "POST /api/monitor/alert-states/{key}/acknowledge", "POST /api/monitor/alert-states/{key}/resolve",  # stored alerts (alert_jobs): read; the handler decides who may act
    "GET /api/audit/config-history", "GET /api/audit/would-deny", "GET /api/audit/verify", "GET /api/audit/evaluation-evidence",  # E1b auditor views: audit, like /api/audit
    "GET /api/account/capmesh", "PUT /api/account/capmesh", "POST /api/account/capmesh/sync",
    "GET /api/account/capmesh/status", "GET /api/account/capmesh/capabilities",
    "GET /api/account/capmesh/capabilities/{asset_id}/used-by",  # CapMesh registry: config (org admins), ACCOUNT scope
    "GET /api/account/departments/{department_id}/capmesh/capabilities",  # read; delegated.department.view
    "GET /api/account/me/scopes", "GET /api/account/delegations", "POST /api/account/delegations",
    "DELETE /api/account/delegations/{delegation_id}", "GET /api/account/departments/{department_id}/delegations",
    "POST /api/account/departments/{department_id}/delegations",
    "DELETE /api/account/departments/{department_id}/delegations/{delegation_id}",  # D-E1 delegations: read + Rust delegated decide
    "POST /api/privacy/reident", "GET /api/privacy/reident", "POST /api/privacy/reident/{request_id}/approve",
    "POST /api/privacy/reident/{request_id}/release",  # custody: privacy_reident_request / _read / _approve / _release
    "GET /api/telemetry/schema", "PUT /api/telemetry/schema",  # telemetry schema rules: config (admin), WORKSPACE scope
    "GET /api/telemetry/schema/options", "POST /api/telemetry/schema/preview", "GET /api/telemetry/schema/preset/{name}",  # editor option lists / preview: config
    "GET /api/telemetry/schema/me", "PUT /api/telemetry/schema/me",  # a person's own tighten-only rules: read (viewer too), WORKSPACE scope
    "GET /api/runs/{run_id}/execution",  # execution tree of a run: read, like /api/runs/{run_id}/delegation
    "GET /api/context-diff",  # workbench M2a context diff: read, like /api/trace/request/{request_id}
    "GET /api/eval/probes/library", "GET /api/eval/probes/runs", "GET /api/eval/probes/runs/{run_id}", "GET /api/eval/probes/compare",
    "POST /api/eval/probes/run",  # safety probes (E4): read / config (admin, audited first), WORKSPACE scope
    "GET /api/settings/evaluation", "PUT /api/settings/evaluation", "GET /api/eval/agentic-summary", "POST /api/eval/judge/test",  # evaluation judging switch: read / config, WORKSPACE scope
    "GET /api/settings/readiness", "PUT /api/settings/readiness",  # task readiness R4: read / config (manage), WORKSPACE scope
    "GET /api/readiness/summary",  # task readiness R5: read, like /api/ask-first
    "GET /api/settings/protection", "PUT /api/settings/protection",  # workspace Protection: read / config, WORKSPACE scope
    "GET /api/anomaly/ladder", "PUT /api/anomaly/ladder", "PUT /api/anomaly/ladder/org",  # response ladder by criticality: read / config, WORKSPACE scope; org level needs an org admin
    "DELETE /api/admin/catalog/nodes/{node_id}",  # namespace console: delete an empty catalog / namespace: config + Rust manage
    "PATCH /api/admin/catalog/assets/{asset_id}/governance",  # capgov E1: config + manage on the schema, like POST assets
    "PUT /api/admin/catalog/tool-bindings",  # capgov G2: config + manage on the organization
    "GET /api/platform/status",  # platform strip: proxy / policy / recording as booleans and ages: read, like /api/health
    "GET /api/proxy-ops",  # proxy hardening ops tab (Guard > Operations): read, like /api/reliability
    "GET /api/runs/heatmap", "GET /api/debug/setup",  # sub-agent heatmap and Debug setup state: read, like /api/runs
    "PUT /api/debug/setup/switch",  # debug mode switch (holds live requests): config + org-wide session (organization admin), typed confirmation, audited first
    "GET /api/compression/shadow",  # what compression would save (shadow recorder): read, like /api/compression/scope
    "GET /api/compression/scope",  # what compression could touch: read, like /api/compression-breakdown
    "GET /api/auth/permissions",  # A1: read, like /api/auth/me
    "GET /api/privacy-mode", "PUT /api/privacy-mode",  # ent-privacy-modes: read / config (manage)
    "GET /api/runs/{run_id}/tool-calls/{span_id}",  # tool call detail: read; the command itself needs `content`
    "GET /api/account/key-management", "PUT /api/account/key-management", "POST /api/account/key-management/rotate",
    "POST /api/account/key-management/disable", "POST /api/account/key-management/enable",  # BYOK: config (manage)
    "GET /api/live", "GET /api/ready",  # ent-deployment: PUBLIC probes
    "GET /api/eval/overview", "GET /api/eval/datasets", "GET /api/eval/datasets/{name}/versions", "POST /api/eval/datasets/import",
    "POST /api/eval/datasets/{name}/items/from-trace", "GET /api/eval/runs", "GET /api/eval/runs/{run_id}", "GET /api/eval/compare",
    "GET /api/eval/production", "GET /api/eval/calibration", "GET /api/eval/labels", "POST /api/eval/labels",  # outcome evaluation
    "GET /api/quality-ab/runs", "GET /api/quality-ab/runs/{run_id}", "GET /api/quality-ab/agreement",
    "GET /api/quality-ab/review-queue", "POST /api/quality-ab/labels", "POST /api/quality-ab/offline-run",  # quality harness
    # identity hardening: MFA for local accounts, SAML SSO, workload identity mappings
    "POST /api/auth/mfa/enrol", "POST /api/auth/mfa/confirm", "GET /api/auth/mfa",
    "GET /api/auth/mfa-policy", "PUT /api/auth/mfa-policy", "POST /api/auth/users/{username}/mfa-reset",
    "GET /auth/saml/start", "POST /auth/saml/acs", "GET /auth/saml/metadata", "GET /api/auth/saml",
    "GET /api/account/identity/saml", "PUT /api/account/identity/saml", "POST /api/account/identity/saml/metadata",
    "GET /api/account/identity/sso-policy", "PUT /api/account/identity/sso-policy",
    "GET /api/account/identity/workload-mappings", "POST /api/account/identity/workload-mappings",
    "DELETE /api/account/identity/workload-mappings/{mapping_id}",
    "POST /api/quality-ab/runs", "GET /api/quality-ab/options", "GET /api/quality-ab/budget",  # quality harness: run form, budget
    "GET /api/quality-monitor", "POST /api/quality-monitor/{feature}/reenable",  # quality monitor: read / config (admin)
    "GET /api/sources", "GET /api/path-split",  # sources panel and the Overview split by path: read
    "GET /api/connect", "GET /api/connect/last-seen", "POST /api/connect/test",  # OC3 Connect page: read / read / config
    "GET /api/connect/clients/config", "POST /api/connect/clients/validate", "POST /api/connect/clients/match",
    "GET /api/connect/clients/versions", "PUT /api/connect/clients/config", "POST /api/connect/clients/revert",  # clients editor: read x4 / config x2
    "GET /api/connect/upstreams/config", "POST /api/connect/upstreams/validate", "PUT /api/connect/upstreams/config",
    "GET /api/connect/upstreams/versions", "POST /api/connect/upstreams/revert", "POST /api/connect/upstreams/test",  # upstreams editor: config x6
    "GET /api/connect/routing",  # Connect > Routing (read-only client profiles and upstreams): read, like /api/sources
    "GET /api/runs/{run_id}/eta", "GET /api/eta/live",  # run ETA: read, like the run's other reads
    "GET /api/runs/{run_id}/time-use", "GET /api/time-use/daily", "GET /api/clients",  # time use per run / per day: read, like /api/llm-usage
    "GET /api/runs/{run_id}/delegation", "GET /api/runs/{run_id}/plan", "GET /api/delegation/summary",  # delegation and plans: read, like /agents
    "GET /api/runs/stale",  # quiet open runs: read, like the Runs list
    "GET /api/guard/series",  # time series behind the Safety graphs: read, like the rule analytics
    "GET /api/rules/activity",  # per-rule firing counts over time (counts only): read, like the rule analytics
    "GET /api/alerts/stuck", "GET /api/alerts/stuck/settings",  # stuck alerts: read, like the quiet-run list
    "PUT /api/alerts/stuck/settings",  # stuck-alert thresholds: config (manage), audited
    "GET /api/runs/running",  # runs active in the last 2 min: read, like the quiet-run list
    "GET /api/runs/ops",  # run states (cc-runstate) of the run set: read, like Running now
    "GET /api/runs/{run_id}/interventions", "POST /api/runs/{run_id}/interventions", "GET /api/runs/{run_id}/controls",  # run interventions: read / config (audited; notify reaches outside)
    "GET /api/models/summary", "GET /api/models/{model:path}/series",  # model analytics (Cost > By model): read, like /api/llm-usage
    "GET /api/prompt-effectiveness",  # prompt outcomes per client: read, like the delegation summary
    "GET /api/incidents", "GET /api/incidents/summary", "GET /api/incidents/{incident_id}", "GET /api/anomaly/detections",
    "GET /api/anomaly/status", "POST /api/incidents/{incident_id}/acknowledge", "POST /api/incidents/{incident_id}/resolve",  # incidents: read / write
    "GET /api/incidents/owners", "POST /api/incidents/{incident_id}/assign",  # owners: write
    "POST /api/incidents/{incident_id}/expect", "POST /api/expectations/{expectation_id}/revoke",
    "POST /api/expectations/{expectation_id}/renew",  # expectations: config (a standing rule hides detections)
    "GET /api/incidents/{incident_id}/expect/preview", "GET /api/expectations",  # preview and review list: read
    "GET /api/approvals", "GET /api/approvals/{request_id}", "POST /api/approvals/{request_id}/{action}",  # approvals queue: read / write (the real gate is registry_authz)
    "POST /api/usage/page", "GET /api/usage/settings", "PUT /api/usage/settings", "GET /api/usage/pages",  # page-view counter: read / read / config / config (admin)
    "GET /api/capabilities/effective",  # optional-feature switches: read, so every role's UI can hide what is off
    "GET /api/findings/state", "GET /api/findings/{key}/history", "POST /api/findings/{key}/action",  # findings state: read / read / write
    "GET /api/scope/tool-decisions", "GET /api/scope/attachments",  # scoped reads of the org-wide pages: read, like /api/scope/runs
    "POST /api/client-tool-events",  # client-reported tool events: push (push token or loopback in local mode), like /api/push
    "GET /api/client-tool-events/gap",  # gap check against the proxy's tool decisions: read, ids and counts only
    # workbench workflows / assurance / departments / applications / runtime: routes added with those slices (verdicts reviewed: reads open to every role,
    # writes need write or config, content-bearing reads need content; /api/runtime/* are public to the middleware and authenticate in the route)
    "DELETE /api/workbench/workflows/{workflow_id}/versions/{version_id}/content",
    "GET /api/account/departments",
    "GET /api/account/sample-org", "POST /api/account/sample-org", "DELETE /api/account/sample-org",  # sample organization: config (administrators), ACCOUNT scope
    "GET /api/account/split-by-client", "POST /api/account/split-by-client", "POST /api/account/split-by-client/undo",  # split by client: config, ACCOUNT scope
    # department evaluation policy (delegated governance): reads need `read`, the policy write needs `config`, ACCOUNT scope
    "GET /api/account/departments/{department_id}/policy", "PUT /api/account/departments/{department_id}/policy",
    "GET /api/account/workspaces/{workspace_id}/department-preview/{department_id}",
    "GET /api/assurance/{kind}",
    "GET /api/assurance/{kind}/{object_id}",
    "GET /api/context-diff/previous",
    "GET /api/runs/{run_id}/flight-recorder",
    "GET /api/runtime/application", "GET /api/runtime/skills",  # skills the application's use list allows (U2): embedded credential, authenticates in the route
    "GET /api/w/{workspace_id}/agent-status",
    "GET /api/w/{workspace_id}/application-defaults", "GET /api/w/{workspace_id}/attribution",
    "GET /api/w/{workspace_id}/applications",
    "GET /api/w/{workspace_id}/applications/{application_id}",
    "GET /api/w/{workspace_id}/applications/{application_id}/setup",  # onboarding snippets: no secret, members read
    "GET /api/w/{workspace_id}/department",
    "GET /api/workbench/runs/{run_id}/workflow-version",
    "GET /api/workbench/workflow-approval-policy",
    "GET /api/workbench/workflow-capture/notices",
    "GET /api/workbench/workflows",
    "GET /api/workbench/workflows/{workflow_id}/versions",
    "GET /api/workbench/workflows/{workflow_id}/versions/{version_id}",
    "GET /api/workbench/workflows/{workflow_id}/versions/{version_id}/approval",
    "GET /api/workbench/workflows/{workflow_id}/versions/{version_id}/compare",
    "GET /api/workbench/workflows/{workflow_id}/versions/{version_id}/definition-diff",
    "GET /api/workbench/workflows/{workflow_id}/versions/{version_id}/experiments",
    "GET /api/workbench/workflows/{workflow_id}/versions/{version_id}/experiments/{experiment_id}",
    "PATCH /api/account/departments/{department_id}",
    "PATCH /api/w/{workspace_id}/applications/{application_id}",
    "POST /api/account/departments",
    "POST /api/account/onboarding/workspace",
    "POST /api/account/workspaces/{workspace_id}/applications/{application_id}/runs-access",
    "POST /api/assurance/peers",
    "POST /api/assurance/peers/{object_id}/proof",
    "POST /api/assurance/peers/{object_id}/{action}",
    "POST /api/assurance/receipts/{kind}/{object_id}",
    "POST /api/assurance/registry/{kind}",
    "POST /api/assurance/registry/{kind}/{object_id}/{action}",
    "POST /api/assurance/replay/{workflow_id}/{version_id}",
    "POST /api/assurance/rollouts",
    "POST /api/assurance/rollouts/{object_id}/{action}",
    "POST /api/runtime/agents/heartbeat",
    "POST /api/runtime/application/evaluate",
    "POST /api/runtime/evaluations",
    "POST /api/w/{workspace_id}/applications",
    "POST /api/w/{workspace_id}/applications/{application_id}/credentials",
    "POST /api/w/{workspace_id}/applications/{application_id}/proxy-token",  # a proxy token of the application's principal (hybrid): workspace admin
    "POST /api/w/{workspace_id}/applications/{application_id}/federation",
    # application use list: `read` here, the workspace-admin check is scope.py's WS_MANAGE (resource-use: WS_MEMBER,
    # counts of applications per resource, no person data)
    "GET /api/w/{workspace_id}/applications/{application_id}/use-list",
    "PUT /api/w/{workspace_id}/applications/{application_id}/use-list",
    "GET /api/w/{workspace_id}/applications/{application_id}/use-list/observed",
    "PUT /api/w/{workspace_id}/applications/{application_id}/agents/{agent_id}/use-list",
    "GET /api/w/{workspace_id}/resource-use",
    "POST /api/workbench/workflows/{workflow_id}/versions",
    "POST /api/workbench/workflows/{workflow_id}/versions/{version_id}/approve",
    "POST /api/workbench/workflows/{workflow_id}/versions/{version_id}/experiments",
    "POST /api/workbench/workflows/{workflow_id}/versions/{version_id}/experiments/{experiment_id}/replay",
    "POST /api/workbench/workflows/{workflow_id}/versions/{version_id}/promote",
    "POST /api/workbench/workflows/{workflow_id}/versions/{version_id}/release-evidence",
    "POST /api/workbench/workflows/{workflow_id}/versions/{version_id}/review",
    "PUT /api/account/workspaces/{workspace_id}/department",
    "PUT /api/w/{workspace_id}/application-defaults", "PUT /api/w/{workspace_id}/attribution/profiles/{client_profile}",
    "DELETE /api/w/{workspace_id}/attribution/profiles/{client_profile}",
    "PUT /api/workbench/workflow-approval-policy",
    # D-E2 monitoring roll-ups: `read`, aggregate and content-free; scope decided in the handler (monitoring_scope)
    "GET /api/monitor/options", "GET /api/monitor/org", "GET /api/monitor/departments/{department_id}",
    "GET /api/monitor/workspaces/{workspace_id}", "GET /api/monitor/applications/{application_id}",
    "GET /api/monitor/alerts",
    "GET /api/monitor/insights",
}  # routes added after the recording
ROLES = ("admin", "operator", "viewer", "nobody")  # signed-in accounts (nobody: a role no rule knows)
CREDENTIALS = ROLES + ("api_key", "push_token", "anonymous")


class _Users:
    def session_revoked(self, token):
        return False  # a sign-out record (UserStore): none in this test

    def get_user(self, name):
        role = name.split("-", 1)[0]
        return SimpleNamespace(username=name, role=role, active=True, token_version=0)


def _request(method: str, token: str) -> Request:
    headers = [(b"host", b"dash.example:8741")]
    if token:
        headers.append((b"authorization", b"Bearer " + token.encode()))
    return Request({"type": "http", "method": method if method != "WS" else "GET", "path": "/x", "headers": headers,
                    "client": ("203.0.113.7", 50000), "query_string": b"", "scheme": "http",
                    "server": ("dash.example", 8741), "state": {}})


def _tokens() -> dict:
    t = {r: create_token(f"{r}-matrix", r) for r in ROLES}
    t.update(api_key=API_KEY, push_token=PUSH, anonymous="")
    return t


async def _verdict(mw, method: str, token: str) -> str:
    async def call_next(_request):
        return JSONResponse({"ok": True})

    resp = await mw.dispatch(_request(method, token), call_next)
    if resp.status_code == 403:
        return "403 " + json.loads(resp.body)["error"]
    return str(resp.status_code)


def compute(monkeypatch) -> dict:
    keys = sorted(access.ROUTE_PERMISSIONS)
    current = {"hit": None}
    monkeypatch.setattr(access, "route_for", lambda app, scope: current["hit"])
    mw = access.AccessControl(lambda *a, **k: None, routes_app=SimpleNamespace(), users=_Users(),
                              bind_host="127.0.0.1", api_key=API_KEY, push_token=PUSH, audit=None,
                              rate_limit_per_min=10 ** 9)
    tokens = _tokens()
    out = {}

    async def run():
        for key in keys:
            current["hit"] = key
            out[f"{key[0]} {key[1]}"] = {c: await _verdict(mw, key[0], tokens[c]) for c in CREDENTIALS}

    asyncio.run(run())
    return out


def test_role_route_matrix_has_no_diffs(monkeypatch):
    now = compute(monkeypatch)
    if os.environ.get("CC_RECORD_GOLDEN"):
        MATRIX.parent.mkdir(parents=True, exist_ok=True)
        MATRIX.write_text(json.dumps(now, indent=0, sort_keys=True) + "\n", encoding="utf-8")
        return
    want = json.loads(MATRIX.read_text(encoding="utf-8"))
    assert set(want) <= set(now), sorted(set(want) - set(now))[:10]  # a recorded route may not disappear
    assert set(now) - set(want) <= ADDED_SINCE, sorted(set(now) - set(want) - ADDED_SINCE)
    diffs = [(k, c, want[k][c], now[k][c]) for k in want for c in CREDENTIALS if want[k][c] != now[k][c]]
    assert not diffs, f"{len(diffs)} diffs, first: {diffs[:5]}"


def test_delegated_deferral_changes_only_the_delegated_routes(monkeypatch):
    """D-E1b: with a ScopeGuard installed (delegated=True), a role refusal on a route of delegated_access.ROUTES is
    deferred to the guard's Rust delegated decision; every other verdict is the golden one. Without the flag (an app
    without the guard) nothing is deferred, so the golden matrix above stays 0 diffs."""
    from context_compiler import delegated_access
    want = json.loads(MATRIX.read_text(encoding="utf-8"))
    real = access.AccessControl.__init__
    monkeypatch.setattr(access.AccessControl, "__init__", lambda self, *a, **k: real(self, *a, **{**k, "delegated": True}))
    now = compute(monkeypatch)
    keys = {f"{m} {p}" for m, p in delegated_access.ROUTES}
    assert keys <= set(now)
    changed = {k for k in want for c in CREDENTIALS if want[k][c] != now[k][c]}
    assert changed <= keys, sorted(changed - keys)
    for k in changed:  # deferred: reached the (stub) handler, which the real ScopeGuard would decide
        assert all(now[k][c] in ("200", want[k][c]) for c in CREDENTIALS)
