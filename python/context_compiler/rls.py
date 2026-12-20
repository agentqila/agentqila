"""Database-level tenant isolation: Postgres Row-Level Security as a second, independent check behind the
application's own filtering (`dashboard/scope.py`, `ScopeGuard`). Two layers share this module.

Part 2 (C3 R3, SO19-SO24) is the boundary: under the tenant role an unfiltered query returns 0 foreign rows.

- The role. `cc_tenant` (NOLOGIN, fixed name) is granted to the application's login role (`WITH INHERIT FALSE, SET
  TRUE` on Postgres 16+), so only an explicit `SET ROLE cc_tenant` takes its policies. `ensure_roles` (run by
  `agentqila db setup-roles`, serialised by an advisory lock, every error a `RoleSetupError`) creates it and
  its grants; the dashboard's pool wrapper (`wrap_pool(..., tenant=True)`, shared mode) takes it for every checkout
  under a resolved scope and sets `app.workspace_ids` / `app.org_ids` (`'*org'` = every workspace of the orgs).
- The inventory. Every table any `ensure_schema` creates is classified in TENANCY by shape; a `cc_` table missing
  from it gets no grant (closed) and fails python/tests/test_rls_inventory_pg.py. Workspace shapes: `direct`,
  `workspace`, `run`, `run_or_org`, `guard_event`, `span`, `span_run`, `project`, `host`, `packet`, `vault`. Org
  shapes: `org`, `org_via:<path>`, and `directory` (install-wide identity rows, visible to any org-scoped session).
  Non-tenant shapes: `global_config` and `shared_by_hash` (SELECT only), `global_append` (INSERT only), `platform`
  (no grant: the replica, counter and single-use tables, among others).
- The policies. Each tenant table gets ENABLE + FORCE ROW LEVEL SECURITY, a RESTRICTIVE `cc_tenant_rls` with the
  shape's check for USING and WITH CHECK, and a permissive `cc_tenant_open`; the check is false when the scope is
  unset or empty, and `'*'` is never honoured for the role. Run-linked shapes resolve through SECURITY DEFINER helpers
  with a pinned search_path (`cc_runs_in`, `cc_spans_in`, `cc_guard_requests_in`, over the whole run family; a family
  with no `cc_run_workspaces` row belongs to `ws_default`, a runless guard event to its request's workspace).
  Tenant-scoped writes move `cc_catalog_meta.version` and `cc_auth_meta.epoch` only through BUMP_FUNCTIONS.
- The bypass list. Sessions that never take the role: local mode, the proxy and gateways on their own pools,
  background jobs and the retention reaper, schema setup and migrations, and the self-authenticating public routes
  (BYPASS_PATHS: `/scim/v2/`, `/auth/oidc/`, `/api/auth/oidc/`, `/oauth/`). The in-request reads and writes that cross
  workspaces on purpose call `bypass()` / `unscoped()` and are listed in BYPASS_SITES and SYSTEM_CONNECTION_CALLERS;
  a test asserts the source has exactly those.

Part 1 (C3 R2) is the GUC-gated permissive backstop that sessions outside the role still get: a session that sets
`app.workspace_ids` sees only those workspaces' rows on the SCOPED_TABLES shapes below (SELECT only), and one that
never sets it is unaffected (`current_setting(..., true)` is NULL), so the schema is safe to apply on every start.

- `DIRECT_TABLES`: a `workspace_id` column. `RUN_TABLES`: a `run_id` joined to `cc_run_workspaces`. `SPAN_TABLES`: a
  `span_id` joined through `cc_spans.run_id`. `PROJECT_TABLES`: a `project_id` joined through `cc_projects`.
  `ORG_TABLES`: org configuration (MCP servers and snapshots, the Portkey / LiteLLM gateway tables), visible when its
  org is a scoped workspace's org. `HOST_TABLES`: `cc_runtime_batches`, through its runtime host's workspace.
- Content-addressed rows (`cc_prompt_versions`, `cc_prompt_scores`) are shared by hash and never restricted (the embedded
  records route also writes per-run `emb_` ids there, through the system connection, because the tenant role may only
  read the table; those ids are not content hashes and cannot equal one); the
  identity, connector and other org-scoped configuration tables are read only by ACCOUNT routes (org admins) and the
  public routes that authenticate themselves.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import logging
from typing import Any, Callable, Optional

logger = logging.getLogger("context_compiler.rls")

#: workspace_id is a plain column on the table itself.
DIRECT_TABLES = (
    'cc_agent_instances',
    "cc_workspace_departments",
    "cc_workspace_budgets", "cc_budget_ledger", "cc_budget_events", "cc_guard_event_workspaces",
    "cc_tool_access_decisions", "cc_tool_access_minutes", "cc_projects", "cc_mcp_sessions",
    "cc_application_defaults", "cc_applications", "cc_application_proposals", "cc_agent_proposals", "cc_capability_coverage_daily", "cc_run_applications", "cc_agents", "cc_agent_applications", "cc_run_agents", "cc_gateway_workspace_keys", "cc_workspace_runtime", "cc_budget_leases", "cc_runtime_hosts", "cc_runtime_charges", "cc_embedded_content", "cc_otlp_spans_seen", "cc_managed_checks",
    # application use list: per-minute, content-free counts of what each application called
    "cc_application_use_minutes",
    # widget dashboards (dashboard_store.py): one row per workspace dashboard
    "cc_dashboards",
    # client-reported tool events (client_tool_events.py): workspace_id on the row
    "cc_client_tool_events",
    # judge executions, their daily spend and cap events (judge_engine.py): per-workspace facts like cc_eval_scores
    "cc_judge_executions", "cc_judge_spend_day", "cc_judge_cap_events",
    # trust data (plan 2026-11-22): embedded batch verdicts and sampled shadow runs, per workspace
    "cc_ingest_batches", "cc_shadow_runs", "cc_shadow_spend_day", "cc_shadow_cap_events",
    # saved judge test sets, the actions a judge took and its threshold breaches (judge_config_store.py): per-workspace facts
    "cc_judge_test_sets", "cc_judge_action_log", "cc_judge_breaches",
)
#: run_id is a plain column on the table itself, joined to cc_run_workspaces.
RUN_TABLES = ("cc_runs", "cc_spans", "cc_tool_decisions", "cc_attachment_events", "cc_run_projects")
#: span_id only; joined through cc_spans.run_id to cc_run_workspaces (two hops).
SPAN_TABLES = ("cc_telemetry", "cc_annotations", "cc_prompt_usage")
#: project_id only; joined through cc_projects.workspace_id (one hop).
PROJECT_TABLES = ("cc_project_members", "cc_project_bindings")
#: org-scoped: the row's org (an MCP server's through its asset -> namespace -> catalog; a gateway's own `org_id`, a
#: gateway row's through its `gateway_id`) must be a scoped workspace's org.
ORG_TABLES = ("cc_mcp_servers", "cc_mcp_snapshots", "cc_gateways", "cc_gateway_keys", "cc_request_gateways",
              "cc_gateway_costs", "cc_gateway_reconciliations")

#: host_id only; joined through cc_runtime_hosts.workspace_id (one hop).
HOST_TABLES = ("cc_runtime_batches",)

_SCOPED_ORGS = ("SELECT org_id FROM cc_workspaces "
                "WHERE workspace_id = ANY(string_to_array(current_setting('app.workspace_ids', true), ','))")
_SERVERS_IN_SCOPED_ORGS = (
    "SELECT s.server_id FROM cc_mcp_servers s JOIN cc_assets a ON a.asset_id = s.asset_id "
    "JOIN cc_namespaces n ON n.namespace_id = a.namespace_id JOIN cc_catalogs c ON c.catalog_id = n.catalog_id "
    "WHERE c.org_id IN (" + _SCOPED_ORGS + ")")

_GATEWAYS_IN_SCOPED_ORGS = "gateway_id IN (SELECT gateway_id FROM cc_gateways WHERE org_id IN (" + _SCOPED_ORGS + "))"

_SCOPE_CHECK = {
    "direct": "workspace_id = ANY(string_to_array(current_setting('app.workspace_ids', true), ','))",
    "run": (
        "run_id IN (SELECT run_id FROM cc_run_workspaces "
        "WHERE workspace_id = ANY(string_to_array(current_setting('app.workspace_ids', true), ',')))"
    ),
    "span": (
        "span_id IN (SELECT sp.span_id FROM cc_spans sp JOIN cc_run_workspaces rw ON rw.run_id = sp.run_id "
        "WHERE rw.workspace_id = ANY(string_to_array(current_setting('app.workspace_ids', true), ',')))"
    ),
    "project": (
        "project_id IN (SELECT project_id FROM cc_projects "
        "WHERE workspace_id = ANY(string_to_array(current_setting('app.workspace_ids', true), ',')))"
    ),
    "cc_mcp_servers": (
        "asset_id IN (SELECT a.asset_id FROM cc_assets a JOIN cc_namespaces n ON n.namespace_id = a.namespace_id "
        "JOIN cc_catalogs c ON c.catalog_id = n.catalog_id WHERE c.org_id IN (" + _SCOPED_ORGS + "))"
    ),
    "cc_mcp_snapshots": "server_id IN (" + _SERVERS_IN_SCOPED_ORGS + ")",
    "cc_gateways": "org_id IN (" + _SCOPED_ORGS + ")",
    "host": (
        "host_id IN (SELECT host_id FROM cc_runtime_hosts "
        "WHERE workspace_id = ANY(string_to_array(current_setting('app.workspace_ids', true), ',')))"
    ),
    **{t: _GATEWAYS_IN_SCOPED_ORGS for t in ("cc_gateway_keys", "cc_request_gateways", "cc_gateway_costs",
                                             "cc_gateway_reconciliations")},
}

#: One CREATE POLICY block per table: a GUC-gated SELECT policy (restrictive only when the GUC is set) plus fully
#: open write policies, so only reads are ever affected. `string_to_array('', ',')` is `{''}`, not `{}`, so an
#: explicitly-empty scope (a principal visible to zero workspaces) still excludes every row, as intended.
_POLICY_SQL = """
SET LOCAL lock_timeout = '5s';
ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS {table}_rls_select ON {table};
CREATE POLICY {table}_rls_select ON {table} FOR SELECT USING (
    current_setting('app.workspace_ids', true) IS NULL
    OR current_setting('app.workspace_ids', true) = '*'
    OR {scope_check}
);
DROP POLICY IF EXISTS {table}_rls_insert ON {table};
CREATE POLICY {table}_rls_insert ON {table} FOR INSERT WITH CHECK (true);
DROP POLICY IF EXISTS {table}_rls_update ON {table};
CREATE POLICY {table}_rls_update ON {table} FOR UPDATE USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS {table}_rls_delete ON {table};
CREATE POLICY {table}_rls_delete ON {table} FOR DELETE USING (true);
"""

#: Every scoped table, in application order (run/direct tables before span tables doesn't actually matter — policies
#: on different tables are independent — but a stable order keeps RLS_SCHEMA_SQL's diff stable across edits).
SCOPED_TABLES = DIRECT_TABLES + RUN_TABLES + SPAN_TABLES + PROJECT_TABLES + ORG_TABLES + HOST_TABLES


def _kind_of(table: str) -> str:
    if table in DIRECT_TABLES:
        return "direct"
    if table in RUN_TABLES:
        return "run"
    if table in SPAN_TABLES:
        return "span"
    if table in HOST_TABLES:
        return "host"
    if table in ORG_TABLES:
        return table  # each org-scoped table has its own check (keyed by table name)
    assert table in PROJECT_TABLES, table
    return "project"


RLS_SCHEMA_SQL = "\n".join(
    _POLICY_SQL.format(table=t, scope_check=_SCOPE_CHECK[_kind_of(t)]) for t in SCOPED_TABLES)


def ensure_schema(conn: Any) -> None:
    """Apply RLS_SCHEMA_SQL (idempotent: DROP POLICY IF EXISTS then CREATE). The caller commits.
    Requires cc_run_workspaces to already exist (catalog_store.ensure_schema first).

    Skips entirely once every table already has FORCE ROW LEVEL SECURITY on: the ALTER TABLE statements need an
    ACCESS EXCLUSIVE lock even to be a no-op, and this runs on every `_DashboardDB` construction (every dashboard
    start, every test that builds one) — on a long-lived install that lock is held only for an instant, but a
    connection elsewhere left idle-in-transaction on any one of SCOPED_TABLES (a leak, not something this change
    should assume away) would otherwise make every later dashboard start hang on this call forever (a real incident
    hit exactly this during development, against cc_runs, before this guard existed). `SET LOCAL lock_timeout`
    bounds the wait when the ALTER *does* need to run (the first time, or after a manual schema change); the
    skip-check avoids needing a lock at all on every other start."""
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    already = conn.execute(
        "SELECT bool_and(relrowsecurity AND relforcerowsecurity) FROM pg_class "
        "WHERE relname = ANY(%s)", (list(SCOPED_TABLES),)).fetchone()[0]
    if already:
        return
    conn.execute(RLS_SCHEMA_SQL)


#: Explicit "no restriction" value for a session that HAS had the GUC touched before (a pooled connection being
#: reset after a scoped checkout). A genuinely untouched session already reads as SQL NULL from current_setting;
#: set_config(name, NULL, false) does NOT restore that NULL for a custom GUC, it sets an empty string instead,
#: which is indistinguishable from an intentionally-empty (zero-workspace) scope — so resetting needs its own
#: explicit sentinel rather than relying on NULL a second time.
BYPASS = "*"


def set_scope(conn: Any, workspace_ids: Optional[list]) -> None:
    """Set this session's `app.workspace_ids` GUC: None means unrestricted (BYPASS; also the default for a
    session this is never called on at all); a list (possibly empty) restricts SELECT on SCOPED_TABLES to those
    workspace ids for the rest of this physical connection's life in the pool, until the next checkout changes it
    again. Session-level (`set_config(..., is_local=false)`), not SET LOCAL: a pooled connection is reused across
    requests, so every checkout must overwrite whatever the previous request left behind."""
    value = BYPASS if workspace_ids is None else ",".join(workspace_ids)
    conn.execute("SELECT set_config('app.workspace_ids', %s, false)", (value,))


def _workspace_ids_for_scope(scope: dict) -> Optional[list]:
    """None (unrestricted) for local mode or an org-wide/unscoped view — the application itself shows everything
    there, so RLS enforcing anything narrower would be a regression, not a backstop. Otherwise the principal's
    actually-visible workspace ids, from the same catalog.workspaces() call the rest of the app already trusts."""
    if scope.get("mode") != "shared" or scope.get("all") or scope.get("org_wide"):
        return None
    snap, who2 = scope.get("snapshot"), scope.get("principal2")
    if snap is None or who2 is None:
        return None
    from context_compiler import catalog
    return [w.get("id") for w in catalog.workspaces(snap, who2) if isinstance(w, dict) and w.get("id")]


def wrap_pool(pool: Any, get_scope: Callable[[], Optional[dict]], *, tenant: bool = False) -> None:
    """Make every `pool.connection()` checkout set app.workspace_ids from get_scope() (dashboard/scope.py's
    current_scope) before handing the connection to the caller, and clear it (back to unrestricted) on return so a
    later checkout with no resolved scope (a background task, a public route) isn't left holding a stale
    restriction. One-line, additive: nothing else about pool.connection()'s behavior changes.

    With `tenant` (part 2: a shared-mode dashboard whose tenant role is set up), a checkout under a resolved shared
    scope instead takes the role (`tenant_scope`, `enter_tenant`): fail closed, so a connection whose role or GUCs
    cannot be set is closed and the error raised, never handed out unrestricted. On return the caller's transaction
    ends as the pool would end it, then RESET ROLE and the GUCs are cleared (also on error); a connection that cannot
    be reset is closed, so the pool discards it. Wrapping again replaces the earlier wrapper (never stacks)."""
    original = getattr(pool, "_cc_rls_original", None) or pool.connection
    pool._cc_rls_original = original

    @contextlib.contextmanager
    def scoped_connection(*args, **kwargs):
        with original(*args, **kwargs) as conn:
            scope = get_scope()
            target = tenant_scope(scope) if tenant else None
            if target is not None:
                try:
                    enter_tenant(conn, *target)
                except Exception:
                    conn.close()
                    raise
                failed = False
                try:
                    yield conn
                except BaseException:
                    failed = True
                    raise
                finally:
                    try:
                        leave_tenant(conn, failed)
                    except Exception:
                        logger.warning("could not reset the tenant role; the connection is discarded")
                        conn.close()
                return
            workspace_ids = _workspace_ids_for_scope(scope) if scope is not None else None
            try:
                set_scope(conn, workspace_ids)
            except Exception:
                logger.warning("could not set RLS scope; this connection is unrestricted", exc_info=True)
            try:
                yield conn
            finally:
                if workspace_ids is not None:
                    try:
                        set_scope(conn, None)
                    except Exception:
                        pass

    pool.connection = scoped_connection


# --- C3 R3 RLS part 2 (SO19-SO23): the tenancy inventory, the tenant role, restrictive policies, grants --------------
#
# R2 above is a GUC-gated *permissive* backstop for sessions that set `app.workspace_ids`; it fails open for a session
# that does not. Part 2 adds a database role under which an unfiltered query cannot see foreign rows:
#
# - `cc_tenant` (NOLOGIN, name fixed) is granted to the application's login role (`WITH INHERIT FALSE, SET TRUE` on
#   Postgres 16+, so the login role never inherits its policies; only an explicit `SET ROLE cc_tenant` takes them).
# - Every table the schema creates is classified in TENANCY. On every tenant table: ENABLE + FORCE ROW LEVEL SECURITY,
#   a RESTRICTIVE `cc_tenant_rls FOR ALL TO cc_tenant USING (<check>) WITH CHECK (<check>)`, a permissive
#   `cc_tenant_open TO cc_tenant` (so the restrictive check alone decides for the role: R2's permissive policies do
#   not know `'*org'`), and on tables R2 does not cover a permissive `cc_open` (every other session keeps every row).
#   `<check>` is false when `app.workspace_ids` / `app.org_ids` is unset or empty; `'*'` is not honoured for the role;
#   `'*org'` means every workspace of `app.org_ids`. The checks also pass for any `current_user` other than cc_tenant
#   (on Postgres < 16 the login role inherits the policies TO cc_tenant; this keeps them inert there, and inside the
#   SECURITY DEFINER helpers).
# - Grants follow the shape (SO22): tenant shapes get SELECT, INSERT, UPDATE, DELETE; `global_config` and
#   `shared_by_hash` SELECT; `global_append` INSERT; `platform` nothing (a query under the role errors: permission
#   denied). Tenant-scoped writes move two counters (`cc_catalog_meta.version`, `cc_auth_meta.epoch`) only through
#   BUMP_FUNCTIONS, SECURITY DEFINER functions that can only add one.
#   Sequences of INSERT-granted tables get USAGE. A cc_ table missing from TENANCY gets no grant (closed) and fails the
#   inventory test (python/tests/test_rls_inventory_pg.py).
#
# Who takes the role (SO20): the dashboard's pool wrapper (`wrap_pool(..., tenant=True)`) in shared mode, for every
# checkout under a resolved shared scope. Everything else bypasses by never resolving a scope (local mode, the proxy
# and gateways on their own pools, background jobs and the retention reaper, schema setup and migrations, public and
# runtime-token routes, BYPASS_PATHS); the few in-request system reads and global writes that must cross workspaces
# say so explicitly with `bypass()` / `unscoped()` (BYPASS_SITES, asserted by a test against the source).
TENANT_ROLE = "cc_tenant"
_ORG_DEFAULT = "org_default"  # catalog.ORG_DEFAULT (asserted equal by the inventory test; no import cycle here)
#: workspace_store.WS_DEFAULT (asserted equal by the inventory test): the default org's Default workspace, where a run
#: family with no cc_run_workspaces row belongs (catalog_store.RUN_WORKSPACE_FILTER, spec 4.3; cost_store, spec 7.2).
_WS_DEFAULT = "ws_default"
#: `app.workspace_ids` value meaning "every workspace of `app.org_ids`" (org-wide and account checkouts).
ORG_SCOPE = "*org"

#: Every table any `ensure_schema` creates, by shape (SO21). Workspace shapes (A's rows only under workspace A):
#: `direct` (a workspace_id column), `workspace` (cc_workspaces itself: its id, or its org under '*org'), `run`
#: (run_id via cc_run_workspaces), `run_or_org` (a run's rows as `run`; a row with no run, e.g. an org-wide Advisor
#: action, only for the default org's org-wide session, like every unattributed row: such rows have no org link),
#: `guard_event` (a run's rows as `run`; a runless one, an OpenAI-path budget event, by its request's
#: `cc_guard_event_workspaces` row),
#: `span` (span_id via cc_spans.run_id), `span_run` (either link: the table carries both), `project` (project_id via
#: cc_projects), `host` (host_id via cc_runtime_hosts), `packet` (cc_content via cc_telemetry.packet_id), `vault` (cc_pii_vault rows written as `<workspace_id>/<conv>`, SO24). Org shapes (the
#: rows of the orgs in app.org_ids): `org` (an org_id column) and `org_via:<path>`. `directory` (a finding of Task 8:
#: install-wide identity rows with no org link; visible to any session with an org scope, never to an unscoped one).
#: Non-tenant: `global_config`, `global_append`, `shared_by_hash`, `platform`.
TENANCY: dict = {
    **{t: "direct" for t in (
        'cc_agent_instances',
        "cc_workspace_departments",
        "cc_workspace_budgets", "cc_budget_ledger", "cc_budget_events", "cc_guard_event_workspaces",
        "cc_tool_access_decisions", "cc_tool_access_minutes", "cc_projects", "cc_mcp_sessions",
        "cc_application_defaults", "cc_applications", "cc_application_proposals", "cc_agent_proposals", "cc_capability_coverage_daily", "cc_run_applications", "cc_agents", "cc_agent_applications", "cc_run_agents", "cc_gateway_workspace_keys", "cc_workspace_runtime", "cc_budget_leases", "cc_runtime_hosts",
        "cc_application_use_minutes", "cc_client_tool_events", "cc_dashboards",
        "cc_runtime_charges", "cc_embedded_content", "cc_otlp_spans_seen", "cc_managed_checks", "cc_auth_events", "cc_checkpoint_conversations", "cc_checkpoint_pins",
        "cc_checkpoint_seen", "cc_response_chain", "cc_workspace_tokens", "cc_workspace_members", "cc_workspace_bindings",
        "cc_run_workspaces", "cc_device_codes", "cc_workspace_quotas", "cc_group_mappings",
        "cc_workload_mappings", "cc_stale_truncate_month", "cc_quality_signals",
        # anomaly detector (incidents I-3): workspace-scoped rows; the detector writes the default workspace's
        "cc_anomalies", "cc_incidents", "cc_incident_events", "cc_incident_links",
        # expectations (incidents I-5): the same workspace shape
        "cc_run_expectations",
        # embedded execution lifecycle events (exec tree): workspace_id on every row
        "cc_exec_events",
        # stuck agents and tool calls: alert episodes and a workspace's settings override
        "cc_stuck_alerts", "cc_stuck_settings",
        # telemetry schema rules: per-workspace settings and the privacy-setting audit
        "cc_workspace_settings", "cc_privacy_audit",
        # re-identification under dual control (privacy_custody.py): requests and approvals per workspace
        "cc_reident_requests", "cc_reident_approvals",
        # compression shadow: content-free hourly aggregates per workspace
        "cc_compression_shadow",
        # findings workflow state (docs/findings-state.md): per workspace
        "cc_finding_state", "cc_finding_audit", "cc_action_state", "cc_action_previews", "cc_action_meta",
        # task readiness (R1): one row per assessment, workspace_id on the row
        "cc_readiness", "cc_readiness_settings", "cc_eval_judging_settings",
        "cc_eval_quality_thresholds",  # online quality thresholds (eval v2 E5)
        "cc_eval_jobs",  # async evaluation queue (E8): workspace_id on the row
        # run-state facts of embedded hosts (ops O4): workspace_id on the row
        "cc_run_events",
        # workbench M2a: one context manifest per request, workspace_id on the row
        "cc_context_manifest", "cc_flight_events", "cc_assurance_records", "cc_assurance_nonces", "cc_assurance_heads", "cc_peer_requests",
        "cc_workflows", "cc_workflow_versions", "cc_workflow_artifacts", "cc_workflow_reviews", "cc_workflow_experiments",
        # automatic workflow capture (W1-W18): run links, notices, approval policy, approvals, promotions per workspace
        "cc_workflow_run_links", "cc_workflow_capture_notices", "cc_workflow_approval_policy",
        "cc_workflow_approvals", "cc_workflow_promotions",
        # run interventions (ops O5): workspace_id on the row
        "cc_interventions")},
    "cc_workspaces": "workspace",
    **{t: "run" for t in (
        "cc_runs", "cc_spans", "cc_tool_decisions", "cc_attachment_events", "cc_run_projects",
        "cc_guard_stops", "cc_rule_firings", "cc_run_namespaces", "cc_turn_repairs", "cc_cache_misses",
        # plan snapshots: counts per plan tool call, run_id NOT NULL like cc_spans, so the same run shape
        "cc_plan_snapshots")},
    "cc_guard_events": "guard_event",
    "cc_advisor_actions": "run_or_org",
    "cc_debug_holds": "run_or_org",  # a held-and-released request: its run's rows as `run`, a runless one org-wide only
    **{t: "span" for t in ("cc_annotations", "cc_breakpoint_events", "cc_trace_steps")},  # trace steps: span_id only
    **{t: "span_run" for t in (
        "cc_telemetry", "cc_prompt_usage", "cc_ask_first_events", "cc_cbe_evaluations", "cc_guardrail_events",
        "cc_llm_usage")},
    **{t: "project" for t in ("cc_project_members", "cc_project_bindings")},
    "cc_runtime_batches": "host",
    "cc_content": "packet",
    "cc_pii_vault": "vault",
    **{t: "org" for t in (
        "cc_departments", "cc_department_budgets", "cc_onboarding_requests",
        "cc_identity_sync_config", "cc_identity_group_mappings", "cc_identity_sync_runs", "cc_identity_sync_state",
        "cc_identity_sync_owned", "cc_identity_sync_grants",  # automatic identity (directory sync): org_id on every row
        "cc_delegations",  # delegated administration (D-E1): org_id on every row; read by the delegation routes
        "cc_custom_roles", "cc_role_assignments", "cc_access_reviews", "cc_access_review_items",  # custom roles and their assignments (access plan C): org_id on every row
        "cc_role_versions",  # role-based views: the append-only version history of a custom role (org_id on every row)
        "cc_monitor_alerts", "cc_monitor_alert_outbox",  # stored alert episodes and their notification outbox (alert_jobs)
        "cc_organizations", "cc_org_settings", "cc_response_ladder", "cc_cost_settings", "cc_page_views", "cc_usage_settings", "cc_tool_policy", "cc_idp_settings", "cc_catalogs",
        "cc_gateways", "cc_org_keys", "cc_saml_settings", "cc_sso_policy",
        # CapMesh registry consumption (capmesh_sync.py): org configuration and capability provenance, org_id on the row
        "cc_capmesh_registries", "cc_capmesh_assets")},
    "cc_namespaces": "org_via:node:catalog_id",
    "cc_connectors": "org_via:node:catalog_id",
    "cc_namespace_budgets": "org_via:node:namespace_id",
    "cc_assets": "org_via:node:namespace_id",
    "cc_catalog_grants": "org_via:node:scope_id",
    "cc_node_labels": "org_via:node:node_id",
    # Context catalog Policy tab: a lock belongs to its node's org, an exception to its asset's org
    "cc_policy_locks": "org_via:node:node_id",
    "cc_policy_exceptions": "org_via:node:asset_id",
    "cc_mcp_servers": "org_via:node:asset_id",
    "cc_mcp_snapshots": "org_via:server",
    # prompt registry (Confident AI parity Task 8): a prompt's state and events belong to its asset's org
    "cc_prompt_state": "org_via:node:asset_id",
    "cc_prompt_events": "org_via:node:asset_id",
    "cc_prompt_archive": "org_via:node:asset_id",
    # C3 R4 A2A gateway (AG33): an agent row belongs to its asset's org, its cards through the agent; tasks, contexts,
    # tickets and push configs carry their workspace
    "cc_a2a_agents": "org_via:node:asset_id",
    "cc_a2a_cards": "org_via:agent",
    **{t: "direct" for t in ("cc_a2a_tasks", "cc_a2a_contexts", "cc_a2a_tickets", "cc_a2a_push_configs")},
    # outcome evaluation (plan 2026-11-07): every row carries its workspace; a run, its outputs and scores are that
    # workspace's and nobody else's
    **{t: "direct" for t in ("cc_eval_datasets", "cc_eval_items", "cc_eval_runs", "cc_eval_outputs", "cc_eval_scores", "cc_eval_labels", "cc_eval_baselines",
                                "cc_eval_item_reviews", "cc_eval_dataset_settings", "cc_eval_review_claims")},
    # judges, rules and metric collections (design 2026-11-21): per-workspace facts are `direct`; the definitions sit on
    # the scope ladder (org, department, workspace, application, agent) and their versions follow their parent
    **{t: "direct" for t in ("cc_judge_executions", "cc_judge_spend_day", "cc_judge_cap_events",
                             "cc_ingest_batches", "cc_shadow_runs", "cc_shadow_spend_day", "cc_shadow_cap_events",
                             "cc_judge_test_sets", "cc_judge_action_log", "cc_judge_breaches")},
    # imported provider usage exports (invoice reconciliation): the organization's, org_id on every row
    **{t: "org" for t in ("cc_invoice_imports", "cc_invoice_lines", "cc_usage_pull_runs")},
    **{t: "scope_ladder" for t in ("cc_judges", "cc_judge_rules", "cc_judge_collections", "cc_judge_policy")},
    # connector instances (track E4): config, state and metadata-only dead letters, each carrying its scope columns
    **{t: "scope_ladder" for t in ("cc_integration_connectors", "cc_integration_state", "cc_integration_dead_letters")},
    # model connections and roles (E16): definitions on the scope ladder, per-workspace use counters direct
    **{t: "scope_ladder" for t in ("cc_model_connections", "cc_model_bindings")},
    "cc_model_use_day": "direct",
    # admin feature switches (plan 2026-11-22 E3): narrowings and requests on the scope ladder (system, org, workspace)
    "cc_feature_state": "scope_ladder",
    # enforcement coverage (governance plan G-D): the daily roll-up and the targets, on the same scope ladder
    **{t: "scope_ladder" for t in ("cc_coverage_daily", "cc_coverage_targets")},
    # extensions (E10): installs and per-scope enablement on the scope ladder
    **{t: "scope_ladder" for t in ("cc_extensions", "cc_extension_state")},
    # compliance frameworks (2026-11-23): enablement, scans and attestations on the scope ladder
    **{t: "scope_ladder" for t in ("cc_compliance_frameworks", "cc_compliance_scans", "cc_compliance_attestations")},
    "cc_judge_versions": "scope_ladder:judge",
    "cc_judge_collection_versions": "scope_ladder:collection",
    **{t: "org_via:connector" for t in ("cc_connector_nodes", "cc_connector_unmatched", "cc_connector_runs")},
    **{t: "org_via:gateway" for t in ("cc_gateway_keys", "cc_gateway_costs", "cc_gateway_reconciliations")},
    # a request's gateway row (and its relay mark, G15) also belongs to the request: the usage row it marks
    "cc_request_gateways": "org_via:gateway_request",
    **{t: "directory" for t in (
        "cc_principals", "cc_group_members", "cc_org_role_mappings", "cc_scim_tokens", "cc_service_credentials",
        "cc_sso_accounts", "cc_idp_user_attrs", "cc_break_glass",
        # the sample organization's registry of its own rows (exact removal): written by an org admin's load, read by its status
        "cc_sample_rows")},
    **{t: "global_config" for t in (
        "cc_auth_meta", "cc_catalog_meta", "cc_rule_meta", "cc_runtime_meta", "cc_rules", "cc_rule_channels", "cc_rule_versions",
        "cc_guard_settings", "cc_turn_repair_meta",
        # capability governance G2: install-wide name -> registration bindings (single-org installs only); the
        # policy snapshot reads them under a scoped checkout (SELECT); written by an org manager on the owner role
        "cc_tool_bindings")},
    "cc_audit_log": "audit_org",
    "cc_privacy_settings": "privacy_scope",
    **{t: "shared_by_hash" for t in ("cc_prompt_versions", "cc_prompt_scores")},
    **{t: "platform" for t in (
        "cc_schema_migrations", "cc_schema_version", "cc_dataplane_replicas", "cc_dataplane_replica_state", "cc_single_use",
        "cc_counter_windows", "cc_counter_gauges", "cc_ab_tests", "cc_datasets", "cc_dataset_rows", "cc_dataset_runs",
        "cc_quality_alerts", "cc_handoff_decisions", "cc_handoff_operator_events",
        "cc_quality_goldens", "cc_quality_runs", "cc_quality_results", "cc_quality_judgements",
        "cc_quality_human_labels",
        "cc_feature_switches",
        # the audit hash chain's head and meta rows: reached only through the SECURITY DEFINER lock/advance functions
        # (audit_chain.py), which hold a tenant session to its own chain; no direct grant
        "cc_audit_chain_heads", "cc_audit_chain_meta",
        "cc_instance_settings",  # install-wide editable settings: read and written only through instance_settings_connection
        # hourly rollup of trace steps (dashboard/rollup.py): install-wide aggregates, read and written only through
        # the system connection (rollup_connection); a tenant role gets no grant
        "cc_trace_rollup_state", "cc_trace_rollup_requests", "cc_trace_rollup_stage", "cc_trace_rollup_action",
        "cc_trace_rollup_decision", "cc_trace_rollup_substage", "cc_trace_rollup_saved", "cc_trace_rollup_forward",
        "cc_trace_rollup_forward_hour", "cc_trace_rollup_timing", "cc_trace_rollup_facts")},  # install-wide on/tripped state (workspace_id ''): read and re-enabled only through the system connection
}

WORKSPACE_SHAPES = frozenset({"direct", "workspace", "run", "run_or_org", "guard_event", "span", "span_run",
                              "project", "host", "packet", "vault"})
NON_TENANT_SHAPES = frozenset({"global_config", "global_append", "audit_org", "privacy_scope", "shared_by_hash",
                              "platform"})
#: The counter bumps tenant-scoped writes make (catalog_store.BUMP_FUNCTIONS: SECURITY DEFINER, increment by one
#: only). The role has no UPDATE on cc_catalog_meta / cc_auth_meta; ensure_roles gives these to the app role and lets
#: only cc_tenant and the app role execute them.
BUMP_FUNCTIONS = ("cc_bump_version", "cc_bump_epoch")

#: The public routes that authenticate themselves and never take the role (SO20). They resolve no scope (permission
#: PUBLIC), so the pool wrapper bypasses for them anyway; listed so the bypass is stated and tested in one place.
BYPASS_PATHS = ("/scim/v2/", "/auth/oidc/", "/api/auth/oidc/", "/oauth/")

#: Every in-request place that crosses workspaces on purpose (a `bypass()` or `unscoped()` call), as "module:qualname";
#: python/tests/test_rls_inventory_pg.py asserts the source has exactly these.
BYPASS_SITES = (
    "context_compiler.key_api:register_routes.rotate_key.work",  # authorized org-admin, explicit org owner predicates; header-only rotation
    "context_compiler.catalog_store:SnapshotCache.get",  # the shared authorization snapshot (every workspace)
    "context_compiler.workspace_store:delete_workspace",  # the hard delete of an archived workspace: append-only trails and every table that hangs on it, as the login role
    "context_compiler.identity:wait_for_ack",  # replica epochs (platform: cc_dataplane_replicas)
    "context_compiler.catalog_store:withhold_shadow",  # the governance audit row of a withhold: written as the login role, after the admin gate and the manage check
    "context_compiler.catalog_store:governance_e1_ready",  # the install-wide migration marker table (platform): read as the login role
    "context_compiler.catalog_view_api:register.registry_unwithhold.facts",  # the same marker read, for the unwithhold gate
    "context_compiler.dashboard.server:_DashboardDB._system_connection",  # its callers: SYSTEM_CONNECTION_CALLERS
)
#: The _DashboardDB methods that read or write platform / global tables through `_system_connection()`.
SYSTEM_CONNECTION_CALLERS = (
    "_DashboardDB._rules_write",  # global_config writes: cc_rules, cc_rule_channels, cc_guard_settings, cc_rule_meta
    "_DashboardDB.run_stuck_check",  # the periodic stuck check: every workspace's families and episodes
    "_DashboardDB.query_ab_tests", "_DashboardDB.record_quality_alert", "_DashboardDB.query_quality_alerts",
    "_DashboardDB.query_datasets", "_DashboardDB.create_dataset", "_DashboardDB.delete_dataset",
    "_DashboardDB.insert_rows", "_DashboardDB.query_rows", "_DashboardDB.create_run", "_DashboardDB.execute_run",
    "_DashboardDB.query_dataset_run", "_DashboardDB.compare_runs",  # platform: A/B tests, quality alerts, datasets
    "_DashboardDB.quality_ab_connection",  # platform: the quality harness tables (operator-only)
    "_DashboardDB.quality_switch_connection",  # platform: cc_feature_switches (install-wide; every tenant reads it here, admin re-enable writes it)
    "_DashboardDB.check_eval_drift",  # platform: judged-score drift reads cc_eval_scores of every workspace (background tick; alerts are written by record_quality_alert)
    "_DashboardDB.query_dataplane",  # platform: the replica rows (Account › Data plane)
    "_DashboardDB.write_embedded_prompt_scores",  # shared_by_hash: per-run `emb_` score rows of the embedded records route
    "_DashboardDB.query_compliance_scope",  # global_append: the restore count of a scope reads cc_audit_log, for packet ids already in scope
    "_DashboardDB.query_data_handled",  # global_append: the restore count reads cc_audit_log, which the role may only insert
    "_DashboardDB._first_firing_at",  # the old guard events' cutoff: MIN(created_at) of every firing, no row
    "_DashboardDB.purge_old_data",  # the retention job, run from its admin route
    "_DashboardDB._foreign_runs",  # delegation trees: other workspaces' cc_run_workspaces rows, only to REMOVE runs
    "_DashboardDB.rollup_connection",  # platform: the trace rollup tables and the raw steps they are made of (org-wide reads, refresh job)
    "_DashboardDB.query_proxy_replicas",  # platform: the replica registry as proxy-ops counts (Guard > Operations)
    "_DashboardDB.provider_keys_proxies",  # platform: each live replica's published stored-key state, words only (the route rebuilds it from fixed words)
    "_DashboardDB.alert_job_connection",  # the scheduled alert evaluator: every workspace's monitoring facts, writes only the alert tables
    "_DashboardDB.instance_settings_connection",  # platform: cc_instance_settings (install-wide editable settings; admin route and start-up load)
    "_DashboardDB.feature_state_connection",  # cc_feature_state: the admin feature switches (install admin route; system rows span every tenant)
    "_DashboardDB.compliance_connection",  # cc_compliance_*: frameworks, scans, attestations per scope (compliance routes only; system rows span every tenant)
    "_DashboardDB.extension_connection",  # cc_extensions / cc_extension_state: installs and per-scope enablement (admin routes only; system rows span every tenant)
    "_DashboardDB.incident_connection",  # the detector tick: reads install-wide aggregates, writes the incident tables (background, no request scope)
)


def is_tenant(shape: str) -> bool:
    return shape not in NON_TENANT_SHAPES


def tenant_tables() -> tuple:
    return tuple(t for t, s in TENANCY.items() if is_tenant(s))


_WS = "(SELECT cc_tenant_workspaces())::text[]"  # a scalar subquery: one InitPlan per statement
_ORGS = "(SELECT cc_tenant_orgs())::text[]"
#: The run family (spec 7.2, cost_store): a usage row's workspace is its root run's `cc_run_workspaces` row, so a
#: subagent run (no row of its own) belongs to its root's workspace, and a family whose root has no row belongs to
#: ws_default (spec 4.3: the Runs list, Overview and Guard put it there). The sets are read by SECURITY DEFINER helpers
#: (cc_runs reads under its own policy would recurse, and R2's SELECT policy would hide children from the helper's
#: owner), each called once per statement with the session's workspaces.
_RUNS = f"(SELECT cc_runs_in({_WS}))"
_SPANS = f"(SELECT cc_spans_in({_WS}))"
_RUNS_OUT = f"(SELECT cc_runs_in({_WS}, false))"
_SPANS_OUT = f"(SELECT cc_spans_in({_WS}, false))"
#: The requests of runless guard events recorded in the session's workspaces (`inside`) / in any other workspace.
_GREQ = f"(SELECT cc_guard_requests_in({_WS}))"
_GREQ_OUT = f"(SELECT cc_guard_requests_in({_WS}, false))"
#: An org-wide session over the default org (where unattributed usage is counted, spec 7.2) also sees the rows linked
#: to no workspace at all: no run (and, for a guard event, no recorded request), an unknown run, a span of neither.
_UNATTRIBUTED = (f"(current_setting('app.workspace_ids', true) = '{ORG_SCOPE}' "
                 f"AND '{_ORG_DEFAULT}' = ANY({_ORGS}))")


_UUID_RE = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


def _linked_check(run_col: Optional[str], span_col: Optional[str]) -> str:
    """A run- / span-linked row: its run family or span is the session's, or (org-wide over the default org) none of
    its links is another workspace's."""
    inside = [f"{run_col} IN {_RUNS}"] if run_col else []
    inside += [f"{span_col} IN {_SPANS}"] if span_col else []
    outside = [f"({run_col} IS NULL OR {run_col} NOT IN {_RUNS_OUT})"] if run_col else []
    outside += [f"({span_col} IS NULL OR {span_col} NOT IN {_SPANS_OUT})"] if span_col else []
    return f"(({_UNATTRIBUTED} AND {' AND '.join(outside)}) OR {' OR '.join(inside)})"


#: The run family members (`inside`: of the given workspaces; otherwise: of every other workspace) and their spans.
#: A family is a run with a `cc_run_workspaces` row and its descendants; with `inside` and ws_default among the
#: workspaces, also every run with no row whose parent is none or unknown (the families ws_default holds, spec 4.3)
#: and their descendants. The other-workspace set (only the unattributed rule reads it) never holds those.
#: PL/pgSQL so the body can lift R2's GUC for its own query (as the app role, R2's SELECT policy would hide a
#: subagent run, which has no cc_run_workspaces row; a function SET clause on a custom GUC needs superuser) and put
#: the caller's value back before it returns. The workspaces are the argument, read from the caller's session.
_FAMILY_BODY = """
DECLARE prev text := current_setting('app.workspace_ids', true);
BEGIN
    PERFORM set_config('app.workspace_ids', '*', true);
    RETURN QUERY {query};
    PERFORM set_config('app.workspace_ids', coalesce(prev, ''), true);
END
"""
_FAMILY_CTE = f"""WITH RECURSIVE fam(run_id) AS (
            SELECT rw.run_id FROM cc_run_workspaces rw WHERE (rw.workspace_id = ANY(ws)) = inside
            UNION
            SELECT r.run_id FROM cc_runs r
            WHERE inside AND '{_WS_DEFAULT}' = ANY(ws)
              AND NOT EXISTS (SELECT 1 FROM cc_run_workspaces x WHERE x.run_id = r.run_id)
              AND (r.parent_run_id IS NULL
                   OR NOT EXISTS (SELECT 1 FROM cc_runs p WHERE p.run_id = r.parent_run_id))
            UNION
            SELECT r.run_id FROM cc_runs r JOIN fam f ON r.parent_run_id = f.run_id)"""
_RUNS_IN_BODY = _FAMILY_BODY.format(query=f"""
        {_FAMILY_CTE}
        SELECT fam.run_id FROM fam""")
_SPANS_IN_BODY = _FAMILY_BODY.format(query=f"""
        {_FAMILY_CTE}
        SELECT sp.span_id FROM cc_spans sp WHERE sp.run_id IN (SELECT fam.run_id FROM fam)""")
#: cc_guard_event_workspaces is itself a tenant table (`direct`): read as the owner, so the other-workspace set is
#: whole (under the role a foreign workspace's rows would be hidden and the NOT IN would pass them).
_GUARD_REQUESTS_BODY = _FAMILY_BODY.format(query="""
        SELECT g.request_id FROM cc_guard_event_workspaces g WHERE (g.workspace_id = ANY(ws)) = inside""")

#: The tenant helper functions: name -> (arguments, result, SECURITY DEFINER, body). `cc_tenant_workspaces()` expands
#: '*org' from cc_workspaces without that table's own tenant policy (which would recurse), `cc_node_org()` resolves a
#: catalog node's org the same way; both read only org-level hierarchy tables, which have no R2 policy. Every helper
#: is empty / NULL for an unset or empty GUC.
TENANT_FUNCTIONS = {
    "cc_tenant_orgs": ("()", "text[]", False, """
SELECT CASE WHEN coalesce(current_setting('app.org_ids', true), '') IN ('', '*') THEN '{}'::text[]
            ELSE string_to_array(current_setting('app.org_ids', true), ',') END
"""),
    "cc_tenant_ws_list": ("()", "text[]", False, """
SELECT CASE WHEN coalesce(current_setting('app.workspace_ids', true), '') IN ('', '*org') THEN '{}'::text[]
            ELSE string_to_array(current_setting('app.workspace_ids', true), ',') END
"""),
    "cc_tenant_workspaces": ("()", "text[]", True, """
SELECT CASE WHEN current_setting('app.workspace_ids', true) = '*org'
            THEN coalesce((SELECT array_agg(w.workspace_id::text) FROM cc_workspaces w
                           WHERE w.org_id = ANY(cc_tenant_orgs())), '{}'::text[])
            ELSE cc_tenant_ws_list() END
"""),
    "cc_node_org": ("(node text)", "text", True, """
SELECT coalesce(
    (SELECT o.org_id::text FROM cc_organizations o WHERE o.org_id = node),
    (SELECT c.org_id::text FROM cc_catalogs c WHERE c.catalog_id = node),
    (SELECT c.org_id::text FROM cc_namespaces n JOIN cc_catalogs c ON c.catalog_id = n.catalog_id
     WHERE n.namespace_id = node),
    (SELECT c.org_id::text FROM cc_assets a JOIN cc_namespaces n ON n.namespace_id = a.namespace_id
     JOIN cc_catalogs c ON c.catalog_id = n.catalog_id WHERE a.asset_id = node))
"""),
    "cc_runs_in": ("(ws text[], inside boolean DEFAULT true)", "SETOF uuid", True, _RUNS_IN_BODY),
    "cc_spans_in": ("(ws text[], inside boolean DEFAULT true)", "SETOF uuid", True, _SPANS_IN_BODY),
    "cc_guard_requests_in": ("(ws text[], inside boolean DEFAULT true)", "SETOF uuid", True, _GUARD_REQUESTS_BODY),
}
#: The helpers written in PL/pgSQL (the others are SQL).
PLPGSQL_FUNCTIONS = frozenset({"cc_runs_in", "cc_spans_in", "cc_guard_requests_in"})


def search_path_of(schema: str) -> str:
    """The pinned search_path of every SECURITY DEFINER helper: the system catalog first, then the app's schema."""
    return "pg_catalog, " + _ident(schema)


def _ident(name: str) -> str:
    return name if name.isidentifier() and name.islower() else '"' + name.replace('"', '""') + '"'


def _function_sql(name: str, schema: str = "public") -> str:
    args, returns, definer, body = TENANT_FUNCTIONS[name]
    sec = f" SECURITY DEFINER SET search_path = {search_path_of(schema)}" if definer else ""
    lang = "plpgsql" if name in PLPGSQL_FUNCTIONS else "sql"
    return f"CREATE OR REPLACE FUNCTION {name}{args} RETURNS {returns} LANGUAGE {lang} STABLE{sec} AS $fn${body}$fn$"


def _signature(name: str) -> str:
    """`name(type, ...)`: the argument types only (to_regprocedure takes no names or defaults)."""
    args = [a.split(" DEFAULT ")[0].split() for a in TENANT_FUNCTIONS[name][0].strip("()").split(",") if a.strip()]
    return name + "(" + ", ".join(a[-1] for a in args) + ")"


def check_sql(shape: str) -> str:
    """The tenant check of a shape: true only for the rows of the session's workspaces / orgs."""
    if shape == "direct":
        return f"workspace_id = ANY({_WS})"
    if shape == "workspace":  # its own table: the plain list, or its org under '*org' (never recursing into itself)
        return (f"(workspace_id = ANY((SELECT cc_tenant_ws_list())::text[]) OR "
                f"(current_setting('app.workspace_ids', true) = '{ORG_SCOPE}' AND org_id = ANY({_ORGS})))")
    if shape == "run":
        return _linked_check("run_id", None)
    if shape == "run_or_org":  # a row with no run is unattributed like any other: the default org's org-wide session
        return _linked_check("run_id", None)
    if shape == "guard_event":  # a runless event (OpenAI-path budget) is its recorded request's workspace's
        return (f"(run_id IN {_RUNS} OR (run_id IS NULL AND request_id IN {_GREQ}) OR ({_UNATTRIBUTED} AND "
                f"(run_id IS NULL OR run_id NOT IN {_RUNS_OUT}) AND "
                f"(run_id IS NOT NULL OR request_id IS NULL OR request_id NOT IN {_GREQ_OUT})))")
    if shape == "span":
        return _linked_check(None, "span_id")
    if shape == "span_run":
        return _linked_check("run_id", "span_id")
    if shape == "project":
        return f"project_id IN (SELECT p.project_id FROM cc_projects p WHERE p.workspace_id = ANY({_WS}))"
    if shape == "host":
        return f"host_id IN (SELECT h.host_id FROM cc_runtime_hosts h WHERE h.workspace_id = ANY({_WS}))"
    if shape == "packet":
        return f"packet_id IN (SELECT t.packet_id FROM cc_telemetry t WHERE {_linked_check('t.run_id', 't.span_id')})"
    if shape == "vault":
        return f"(position('/' in conversation_id) > 0 AND split_part(conversation_id, '/', 1) = ANY({_WS}))"
    if shape == "org":
        return f"org_id = ANY({_ORGS})"
    if shape.startswith("org_via:node:"):
        return f"cc_node_org({shape.rsplit(':', 1)[1]}) = ANY({_ORGS})"
    if shape == "org_via:server":
        return f"server_id IN (SELECT s.server_id FROM cc_mcp_servers s WHERE cc_node_org(s.asset_id) = ANY({_ORGS}))"
    if shape == "org_via:agent":
        return f"agent_id IN (SELECT g.agent_id FROM cc_a2a_agents g WHERE cc_node_org(g.asset_id) = ANY({_ORGS}))"
    if shape == "org_via:connector":
        return (f"connector_id IN (SELECT k.connector_id FROM cc_connectors k "
                f"WHERE cc_node_org(k.catalog_id) = ANY({_ORGS}))")
    if shape == "org_via:gateway":
        return f"gateway_id IN (SELECT g.gateway_id FROM cc_gateways g WHERE g.org_id = ANY({_ORGS}))"
    if shape == "org_via:gateway_request":  # an org-wide session: the org's gateway; any session: a usage row of the
        # request it sees. A row without a usage row has no workspace, so a workspace session never sees it (OPEN 1).
        return (f"((current_setting('app.workspace_ids', true) = '{ORG_SCOPE}' AND {check_sql('org_via:gateway')}) "
                f"OR EXISTS (SELECT 1 FROM cc_llm_usage u WHERE u.request_id = "
                f"CASE WHEN cc_request_gateways.request_id ~* '{_UUID_RE}' "
                f"THEN cc_request_gateways.request_id::uuid END))")
    if shape == "scope_ladder":  # system rows; else the row's org is a scoped workspace's, inside its workspace and department
        return (f"(scope_kind = 'system' OR (org_id IN (SELECT w.org_id FROM cc_workspaces w WHERE w.workspace_id = ANY({_WS})) "
                f"AND (workspace_id IS NULL OR workspace_id = ANY({_WS})) "
                f"AND (scope_kind <> 'department' OR scope_id IN (SELECT d.department_id FROM cc_workspace_departments d "
                f"WHERE d.workspace_id = ANY({_WS})))))")
    if shape == "scope_ladder:judge":  # a version is visible when its judge is (cc_judges' own policy applies inside)
        return "judge_id IN (SELECT j.judge_id FROM cc_judges j)"
    if shape == "scope_ladder:collection":
        return "collection_id IN (SELECT c.collection_id FROM cc_judge_collections c)"
    if shape == "directory":
        return f"cardinality({_ORGS}) > 0"
    if shape == "deny":
        return "false"
    raise ValueError(f"no tenant check for shape {shape!r}")


#: The columns each shape's check reads.
_NEEDS = {"direct": ("workspace_id",), "workspace": ("workspace_id", "org_id"), "run": ("run_id",),
          "run_or_org": ("run_id",), "guard_event": ("run_id", "request_id"), "span": ("span_id",),
          "span_run": ("run_id", "span_id"),
          "project": ("project_id",), "host": ("host_id",), "packet": ("packet_id",), "vault": ("conversation_id",),
          "scope_ladder": ("scope_kind", "scope_id", "org_id", "workspace_id"), "scope_ladder:judge": ("judge_id",),
          "scope_ladder:collection": ("collection_id",),
          "org": ("org_id",), "org_via:server": ("server_id",), "org_via:agent": ("agent_id",),
          "org_via:connector": ("connector_id",),
          "org_via:gateway": ("gateway_id",), "org_via:gateway_request": ("gateway_id", "request_id"),
          "directory": ()}


#: The tables each shape's check joins through (beyond the workspace and org hierarchy, always created together).
_FAMILY = ("cc_run_workspaces", "cc_runs")  # what cc_runs_in reads (cc_spans_in: these and cc_spans)
_JOINS = {"run": _FAMILY, "run_or_org": _FAMILY, "guard_event": _FAMILY + ("cc_guard_event_workspaces",),
          "span": _FAMILY + ("cc_spans",), "span_run": _FAMILY + ("cc_spans",),
          "project": ("cc_projects",), "host": ("cc_runtime_hosts",),
          "packet": ("cc_telemetry", "cc_spans") + _FAMILY, "org_via:server": ("cc_mcp_servers",),
          "org_via:agent": ("cc_a2a_agents",),
          "scope_ladder": ("cc_workspace_departments",), "scope_ladder:judge": ("cc_judges",),
          "scope_ladder:collection": ("cc_judge_collections",),
          "org_via:connector": ("cc_connectors",), "org_via:gateway": ("cc_gateways",),
          "org_via:gateway_request": ("cc_gateways", "cc_llm_usage")}


def effective_shape(shape: str, columns: set, tables: Optional[set] = None) -> str:
    """The shape a table gets with the columns and tables there are now (a dashboard can start before the proxy has
    created the telemetry tables, or added a link column): `span_run` falls back to the one usable link; a missing
    link column or join table gives `deny` (the role sees and writes nothing there: closed). ensure_roles
    re-applies once they exist (the digest changes)."""
    def usable(sh):
        needs = (sh.rsplit(":", 1)[1],) if sh.startswith("org_via:node:") else _NEEDS.get(sh, ())
        return set(needs) <= columns and (tables is None or set(_JOINS.get(sh, ())) <= tables)
    if shape == "span_run" and not usable(shape):
        shape = next((sh for sh in ("run", "span") if usable(sh)), "deny")
    if shape == "guard_event" and not usable(shape):  # no request link yet: its runs' rows only
        shape = "run"
    if shape == "org_via:gateway_request" and not usable(shape):
        shape = "org_via:gateway"
    return shape if shape == "deny" or usable(shape) else "deny"


def _table_sql(table: str, shape: str, *, rls_on: bool) -> str:
    """Policies of one tenant table. ENABLE / FORCE only when not on yet (each takes an ACCESS EXCLUSIVE lock)."""
    parts = []
    if not rls_on:
        parts += [f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;", f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;"]
    if table not in SCOPED_TABLES:  # R2 left it without policies: every other session keeps every row
        parts += [f"DROP POLICY IF EXISTS cc_open ON {table};",
                  f"CREATE POLICY cc_open ON {table} FOR ALL USING (true) WITH CHECK (true);"]
    check = f"(current_user <> '{TENANT_ROLE}' OR {check_sql(shape)})"
    parts += [f"DROP POLICY IF EXISTS cc_tenant_open ON {table};",
              f"CREATE POLICY cc_tenant_open ON {table} FOR ALL TO {TENANT_ROLE} "
              f"USING (current_user = '{TENANT_ROLE}') WITH CHECK (current_user = '{TENANT_ROLE}');",
              f"DROP POLICY IF EXISTS cc_tenant_rls ON {table};",
              f"CREATE POLICY cc_tenant_rls ON {table} AS RESTRICTIVE FOR ALL TO {TENANT_ROLE} "
              f"USING {check} WITH CHECK {check};"]
    return "\n".join(parts)


#: Who sees which audit rows (cc_audit_log, finding "audit log not per org"). A session sees the rows of its own orgs;
#: a session of the install's default org (the platform operator's: `catalog.ORG_DEFAULT`) also sees every row,
#: including the rows no org was recorded for (written before the org column, or outside any org scope). A write must
#: carry exactly the org the session has (`cc_audit_org()`, also the column default), so the role cannot file a row
#: under another org or hide one under NULL.
_AUDIT_SEE = f"(org_id = ANY(cc_tenant_orgs()) OR '{_ORG_DEFAULT}' = ANY(cc_tenant_orgs()))"
_AUDIT_WRITE = "org_id IS NOT DISTINCT FROM cc_audit_org()"


def _audit_sql(table: str, *, rls_on: bool) -> str:
    """Policies of the audit table: one RESTRICTIVE `cc_tenant_rls` (USING the see rule, WITH CHECK the write rule)
    and a permissive `cc_tenant_open`; every other session keeps every row (`cc_open`)."""
    parts = []
    if not rls_on:
        parts += [f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;", f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;"]
    parts += [f"DROP POLICY IF EXISTS cc_open ON {table};",
              f"CREATE POLICY cc_open ON {table} FOR ALL USING (true) WITH CHECK (true);",
              f"DROP POLICY IF EXISTS cc_tenant_open ON {table};",
              f"CREATE POLICY cc_tenant_open ON {table} FOR ALL TO {TENANT_ROLE} "
              f"USING (current_user = '{TENANT_ROLE}') WITH CHECK (current_user = '{TENANT_ROLE}');",
              f"DROP POLICY IF EXISTS cc_tenant_rls ON {table};",
              f"CREATE POLICY cc_tenant_rls ON {table} AS RESTRICTIVE FOR ALL TO {TENANT_ROLE} "
              f"USING (current_user <> '{TENANT_ROLE}' OR {_AUDIT_SEE}) "
              f"WITH CHECK (current_user <> '{TENANT_ROLE}' OR {_AUDIT_WRITE});"]
    return "\n".join(parts)


#: The column and default (the same statements as metrics/schema.sql) for a dashboard that starts before the proxy has
#: applied the schema.
AUDIT_ORG_DDL = (
    """CREATE OR REPLACE FUNCTION cc_audit_org() RETURNS text LANGUAGE sql STABLE AS $f$
SELECT CASE WHEN coalesce(current_setting('app.org_ids', true), '') NOT IN ('', '*')
             AND position(',' in current_setting('app.org_ids', true)) = 0
            THEN current_setting('app.org_ids', true) END
$f$""",
    "ALTER TABLE cc_audit_log ADD COLUMN IF NOT EXISTS org_id VARCHAR(255)",
    "ALTER TABLE cc_audit_log ALTER COLUMN org_id SET DEFAULT cc_audit_org()",
)


def audit_org_filter(scope: Optional[dict]) -> Optional[list]:
    """The orgs whose audit rows a request may read: None = every row (local mode, no scope, or an admin of the
    default org, the platform operator); else the list of org ids (empty: none). The same rule as the table policy."""
    ts = tenant_scope(scope)
    if ts is None:
        return None
    orgs = [o for o in (ts[1] or "").split(",") if o]
    return None if _ORG_DEFAULT in orgs else orgs


#: Content privacy settings (cc_privacy_settings, privacy_mode.py): scope 'org' is the install-wide floor, any other
#: scope is a workspace id. A tenant sees the floor (it needs it to resolve its own mode) and the rows of its own
#: workspaces, never another workspace's override. It may write only its own workspaces' rows; the floor is written
#: only by an org-wide (account) session of the default org, the platform operator. Per-command restrictive policies,
#: because a DELETE is judged by USING alone and a single FOR ALL policy would let any tenant delete the visible floor.
_PRIV_SEE = f"((scope = 'org' AND cardinality({_WS}) > 0) OR scope = ANY({_WS}))"  # nothing without a scope
_PRIV_WRITE = f"(scope = ANY({_WS}) OR (scope = 'org' AND {_UNATTRIBUTED}))"


def _privacy_sql(table: str, *, rls_on: bool) -> str:
    """Policies of the privacy settings table (see above); every other session keeps every row (`cc_open`)."""
    t = TENANT_ROLE
    parts = []
    if not rls_on:
        parts += [f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;", f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;"]
    parts += [f"DROP POLICY IF EXISTS cc_open ON {table};",
              f"CREATE POLICY cc_open ON {table} FOR ALL USING (true) WITH CHECK (true);",
              f"DROP POLICY IF EXISTS cc_tenant_open ON {table};",
              f"CREATE POLICY cc_tenant_open ON {table} FOR ALL TO {t} "
              f"USING (current_user = '{t}') WITH CHECK (current_user = '{t}');"]
    for name in ("cc_tenant_rls", "cc_tenant_rls_ins", "cc_tenant_rls_upd", "cc_tenant_rls_del"):
        parts.append(f"DROP POLICY IF EXISTS {name} ON {table};")
    parts += [
        f"CREATE POLICY cc_tenant_rls ON {table} AS RESTRICTIVE FOR SELECT TO {t} "
        f"USING (current_user <> '{t}' OR {_PRIV_SEE});",
        f"CREATE POLICY cc_tenant_rls_ins ON {table} AS RESTRICTIVE FOR INSERT TO {t} "
        f"WITH CHECK (current_user <> '{t}' OR {_PRIV_WRITE});",
        f"CREATE POLICY cc_tenant_rls_upd ON {table} AS RESTRICTIVE FOR UPDATE TO {t} "
        f"USING (current_user <> '{t}' OR {_PRIV_WRITE}) WITH CHECK (current_user <> '{t}' OR {_PRIV_WRITE});",
        f"CREATE POLICY cc_tenant_rls_del ON {table} AS RESTRICTIVE FOR DELETE TO {t} "
        f"USING (current_user <> '{t}' OR {_PRIV_WRITE});"]
    return "\n".join(parts)


#: Tenant tables the tenant role may only read and append to; retention and workspace erase delete on the privileged
#: (owner) connection, as they do for every table.
APPEND_ONLY_TABLES = frozenset({"cc_finding_audit", "cc_workflow_versions", "cc_workflow_reviews",
                                "cc_workflow_approvals", "cc_workflow_promotions", "cc_flight_events", "cc_assurance_records", "cc_assurance_nonces", "cc_assurance_heads",
                                "cc_prompt_events", "cc_prompt_archive"})
#: Ciphertext records may be deleted for retention, never overwritten.
NO_UPDATE_TABLES = frozenset({"cc_workflow_artifacts", "cc_workflow_experiments", "cc_workflow_run_links"})


def _grant_sql(table: str, shape: str) -> str:
    parts = [f"REVOKE ALL ON {table} FROM {TENANT_ROLE};"]
    if is_tenant(shape) and table in APPEND_ONLY_TABLES:  # an append-only trail: no UPDATE or DELETE for the app role
        parts.append(f"GRANT SELECT, INSERT ON {table} TO {TENANT_ROLE};")
    elif is_tenant(shape) and table in NO_UPDATE_TABLES:
        parts.append(f"GRANT SELECT, INSERT, DELETE ON {table} TO {TENANT_ROLE};")
    elif is_tenant(shape):
        parts.append(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO {TENANT_ROLE};")
    elif shape in ("global_config", "shared_by_hash"):
        parts.append(f"GRANT SELECT ON {table} TO {TENANT_ROLE};")
    elif shape == "global_append":
        parts.append(f"GRANT INSERT ON {table} TO {TENANT_ROLE};")
    elif shape == "audit_org":  # append-only: no UPDATE or DELETE, and a SELECT the policy narrows to the caller's org
        parts.append(f"GRANT SELECT, INSERT ON {table} TO {TENANT_ROLE};")
    elif shape == "privacy_scope":  # read and written under the per-command policies of _privacy_sql
        parts.append(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO {TENANT_ROLE};")
    return "\n".join(parts)  # platform: nothing


#: The whole tenant policy and grant script over every TENANCY table (for review; ensure_roles applies the same
#: statements to the tables that exist, ENABLE / FORCE only where not on yet).
TENANT_RLS_SQL = "\n".join(
    [_function_sql(f, "public") + ";" for f in TENANT_FUNCTIONS]
    + [_table_sql(t, s, rls_on=False) for t, s in TENANCY.items() if is_tenant(s)]
    + [_grant_sql(t, s) for t, s in TENANCY.items()])


class RoleSetupError(RuntimeError):
    """The database user could not create, grant or apply the tenant role (SO23)."""


SETUP_COMMAND = "agentqila db setup-roles --admin-dsn <a privileged user's DSN>"
#: The transaction advisory lock (keyed by hashtext) that serialises concurrent applies in one database.
SETUP_LOCK = "cc_tenant_setup"


def rls_required() -> bool:
    """CC_RLS_REQUIRED (default on): a shared-mode dashboard refuses to start without the tenant role."""
    import os
    return (os.environ.get("CC_RLS_REQUIRED") or "1").strip() != "0"


def _digest(existing: list, shapes: dict, schema: str, member: str) -> str:
    h = hashlib.sha256(f"{schema}/{member};{BUMP_FUNCTIONS};".encode())
    for name in TENANT_FUNCTIONS:
        h.update(_function_sql(name, schema).encode())
    for t in existing:
        shape = shapes[t]
        h.update(f"{t}={shape};".encode())
        h.update(_table_sql(t, shape, rls_on=True).encode() if is_tenant(shape)
                 else _audit_sql(t, rls_on=True).encode() if shape == "audit_org"
                 else _privacy_sql(t, rls_on=True).encode() if shape == "privacy_scope" else b"-")
        h.update(_grant_sql(t, shape).encode())
    return h.hexdigest()[:32]


_STATE_SQL = r"""
SELECT c.relname, c.relrowsecurity AND c.relforcerowsecurity,
       EXISTS (SELECT 1 FROM pg_policy p WHERE p.polrelid = c.oid AND p.polname = 'cc_tenant_rls')
FROM pg_class c WHERE c.relnamespace = current_schema()::regnamespace AND c.relkind IN ('r', 'p')
  AND c.relname LIKE 'cc\_%'"""


def _member_ok(conn: Any, member: str) -> bool:
    """`member` may SET ROLE cc_tenant (on Postgres 16+: a grant with the SET option)."""
    if conn.info.server_version >= 160000:
        row = conn.execute("""SELECT bool_or(m.set_option) FROM pg_auth_members m
                              JOIN pg_roles r ON r.oid = m.roleid JOIN pg_roles u ON u.oid = m.member
                              WHERE r.rolname = %s AND u.rolname = %s""", (TENANT_ROLE, member)).fetchone()
    else:
        row = conn.execute("SELECT pg_has_role(%s, %s, 'MEMBER')", (member, TENANT_ROLE)).fetchone()
    return bool(row and row[0])


def ensure_roles(conn: Any, member: Optional[str] = None, schema: Optional[str] = None, *,
                 lock_timeout_s: float = 5.0) -> dict:
    """Create `cc_tenant` if absent, grant it to `member` (default: the current user), and apply the tenant policies
    and grants to every TENANCY table that exists (SO19, SO22). Idempotent: when the role, the membership, the
    per-database marker (the comment on cc_tenant_workspaces(): a digest of what was applied to which tables) and
    every tenant table's RLS are in place, it only reads the catalog (no lock, no write). Otherwise it applies in one
    transaction with `lock_timeout` (5 s) and commits; concurrent starts are serialised by the transaction advisory
    lock SETUP_LOCK (the later one re-checks and skips what the first applied). Every failure is a RoleSetupError
    saying what to do: a missing privilege names setup-roles, a lock not granted in time says retry (the caller
    refuses to start or warns, SO23). Returns {"applied", "tables", "unclassified"}.

    The helper functions (TENANT_FUNCTIONS) belong to `member`, the app's login role, never to the privileged user
    who may run this (`db setup-roles`): a SECURITY DEFINER function owned by a superuser would run its body with
    superuser rights. EXECUTE is revoked from PUBLIC and granted to cc_tenant and `member`; the SECURITY DEFINER ones
    pin `search_path = pg_catalog, <schema>`. `schema` is the app's schema (default: this session's current schema;
    the session's search_path is set to it when given)."""
    import psycopg
    from psycopg import sql
    if not conn.autocommit:
        conn.commit()
    member = member or conn.execute("SELECT current_user").fetchone()[0]
    if schema:
        conn.execute("SELECT set_config('search_path', %s, false)", (_ident(schema),))
        if not conn.autocommit:
            conn.commit()
    schema = conn.execute("SELECT current_schema()").fetchone()[0]
    present = {r[0]: (bool(r[1]), bool(r[2])) for r in conn.execute(_STATE_SQL).fetchall()}
    existing = sorted(t for t in present if t in TENANCY)
    unclassified = sorted(t for t in present if t not in TENANCY)
    if unclassified:
        logger.warning("tables not in rls.TENANCY get no tenant grant: %s", ", ".join(unclassified))
    columns: dict = {}
    # pg_attribute, not information_schema.columns: that view lists only the columns the session may use, so a login role
    # that owns nothing (the least-privilege app role) saw no link columns, computed another digest and re-applied
    for t, col in conn.execute(r"""SELECT c.relname, a.attname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
                                   WHERE c.relnamespace = current_schema()::regnamespace AND c.relkind IN ('r', 'p')
                                     AND c.relname LIKE 'cc\_%' AND a.attnum > 0 AND NOT a.attisdropped""").fetchall():
        columns.setdefault(t, set()).add(col)
    shapes = {t: effective_shape(TENANCY[t], columns.get(t, set()), set(present)) if is_tenant(TENANCY[t])
              else "global_append" if TENANCY[t] == "audit_org" and "org_id" not in columns.get(t, set())
              else TENANCY[t] for t in existing}
    degraded = sorted(t for t in existing if shapes[t] != TENANCY[t])
    if degraded:
        logger.warning("tenant checks narrowed for tables lacking a link column: %s", ", ".join(degraded))
    digest = _digest(existing, shapes, schema, member)
    role = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (TENANT_ROLE,)).fetchone() is not None
    marker = conn.execute("SELECT obj_description(to_regprocedure('cc_tenant_workspaces()'), 'pg_proc')").fetchone()[0]
    if (role and marker == digest and _member_ok(conn, member)
            and all(present[t] == (True, True) for t in existing if is_tenant(TENANCY[t]))):
        if not conn.autocommit:
            conn.rollback()
        return {"applied": False, "tables": len(existing), "unclassified": unclassified}
    role_id, member_id = sql.Identifier(TENANT_ROLE), sql.Identifier(member)
    try:
        with conn.transaction():
            conn.execute("SELECT set_config('lock_timeout', %s, true)", (f"{int(lock_timeout_s * 1000)}ms",))
            # The schema-setup lock first, as every other DDL transaction takes it (metrics.postgres.SCHEMA_LOCK_SQL):
            # two locks taken in different orders deadlocked k processes starting together (tenant policies ALTER
            # the tables the schema steps create).
            from context_compiler.metrics.postgres import SCHEMA_LOCK_SQL
            conn.execute(SCHEMA_LOCK_SQL)
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (SETUP_LOCK,))
            again = conn.execute("SELECT obj_description(to_regprocedure('cc_tenant_workspaces()'), 'pg_proc')"
                                 ).fetchone()[0]
            if again == digest and _member_ok(conn, member) and role_exists(conn):
                return {"applied": False, "tables": len(existing), "unclassified": unclassified}
            if not role:
                try:
                    with conn.transaction():
                        conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(role_id))
                except psycopg.errors.DuplicateObject:
                    pass  # a concurrent start created it
            if not _member_ok(conn, member):
                opts = " WITH INHERIT FALSE, SET TRUE" if conn.info.server_version >= 160000 else ""
                conn.execute(sql.SQL("GRANT {} TO {}" + opts).format(role_id, member_id))
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(schema), role_id))
            for name in TENANT_FUNCTIONS:
                conn.execute(_function_sql(name, schema))
                _own_and_close(conn, _signature(name), member)
            for name in BUMP_FUNCTIONS:  # created by catalog_store.ensure_schema with the tables they bump
                if conn.execute("SELECT to_regprocedure(%s)", (name + "()",)).fetchone()[0] is not None:
                    _own_and_close(conn, name + "()", member)
            for t in existing:
                shape = shapes[t]
                if is_tenant(shape):
                    conn.execute(_table_sql(t, shape, rls_on=present[t][0]))
                elif shape == "audit_org":
                    conn.execute(_audit_sql(t, rls_on=present[t][0]))
                elif shape == "privacy_scope":
                    conn.execute(_privacy_sql(t, rls_on=present[t][0]))
                conn.execute(_grant_sql(t, shape))
            inserting = [t for t in existing if is_tenant(TENANCY[t]) or TENANCY[t] in ("global_append", "audit_org", "privacy_scope")]
            seqs = conn.execute("""SELECT DISTINCT s.relname FROM pg_class s
                                   JOIN pg_depend d ON d.objid = s.oid AND d.classid = 'pg_class'::regclass
                                       AND d.deptype IN ('a', 'i')
                                   JOIN pg_class t ON t.oid = d.refobjid
                                   WHERE s.relkind = 'S' AND t.relname = ANY(%s)""", (inserting,)).fetchall()
            for (seq,) in seqs:
                conn.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(sql.Identifier(seq), role_id))
            conn.execute(sql.SQL("COMMENT ON FUNCTION cc_tenant_workspaces() IS {}").format(sql.Literal(digest)))
    except psycopg.errors.InsufficientPrivilege as e:
        raise RoleSetupError(f"the tenant role could not be set up ({type(e).__name__}: this database user may not "
                             f"create or grant it); run once as a privileged user: {SETUP_COMMAND}") from None
    except psycopg.errors.LockNotAvailable:
        raise RoleSetupError(f"the tenant role setup did not get its locks within {lock_timeout_s:g} s (another "
                             "start is applying it, or a long transaction holds a cc_ table); retry") from None
    except psycopg.Error as e:
        raise RoleSetupError(f"the tenant role setup failed ({type(e).__name__})") from None
    if not conn.autocommit:
        conn.commit()
    return {"applied": True, "tables": len(existing), "unclassified": unclassified}


def _own_and_close(conn: Any, signature: str, member: str) -> None:
    """`signature` (e.g. "cc_node_org(text)") belongs to `member`; only cc_tenant and `member` may execute it."""
    from psycopg import sql
    fn = sql.SQL(signature)  # a fixed signature from this module, never user input
    owner = conn.execute("SELECT pg_get_userbyid(proowner) FROM pg_proc WHERE oid = to_regprocedure(%s)",
                         (signature,)).fetchone()[0]
    if owner != member:
        conn.execute(sql.SQL("ALTER FUNCTION {} OWNER TO {}").format(fn, sql.Identifier(member)))
    conn.execute(sql.SQL("REVOKE ALL ON FUNCTION {} FROM PUBLIC").format(fn))
    conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION {} TO {}, {}").format(fn, sql.Identifier(TENANT_ROLE),
                                                                         sql.Identifier(member)))


def role_exists(conn: Any) -> bool:
    return conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (TENANT_ROLE,)).fetchone() is not None


def role_ready(conn: Any) -> bool:
    """Whether this session may SET ROLE cc_tenant (a read-only dashboard checks instead of applying)."""
    try:
        return (conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (TENANT_ROLE,)).fetchone() is not None
                and _member_ok(conn, conn.execute("SELECT current_user").fetchone()[0]))
    except Exception:
        return False


_BYPASS: contextvars.ContextVar = contextvars.ContextVar("cc_rls_bypass", default=False)


@contextlib.contextmanager
def bypass():
    """Checkouts inside this block never take the tenant role (BYPASS_SITES only)."""
    token = _BYPASS.set(True)
    try:
        yield
    finally:
        _BYPASS.reset(token)


@contextlib.contextmanager
def unscoped(conn: Any):
    """Read as the login role on a connection that may be under the tenant role (the shared snapshot rebuild):
    RESET ROLE and an unrestricted R2 scope, then exactly the role and scope the session had. Both are plain session
    settings inside the caller's transaction: a rollback by the caller restores the committed role, never less."""
    who, prev = conn.execute("SELECT current_user, current_setting('app.workspace_ids', true)").fetchone()
    tenant = who == TENANT_ROLE
    if tenant:
        conn.execute("RESET ROLE")
    set_scope(conn, None)
    try:
        yield
    finally:
        if prev is not None:
            conn.execute("SELECT set_config('app.workspace_ids', %s, false)", (prev,))
        if tenant:
            conn.execute(f"SET ROLE {TENANT_ROLE}")


def tenant_scope(scope: Optional[dict]) -> Optional[tuple]:
    """(app.workspace_ids, app.org_ids or None = the orgs of those workspaces) for a checkout that takes the role, or
    None for one that bypasses: no scope, local mode, or inside `bypass()`. Org-wide and account checkouts, and every
    checkout of an org admin, get the org scope: `'*org'` over the org the org-wide decision is made on
    (`catalog.ORG_DEFAULT`: principals have no org of their own yet); others the workspaces they may work in."""
    if scope is None or scope.get("mode") != "shared" or _BYPASS.get():
        return None
    from context_compiler import catalog
    admin = (scope.get("principal") or {}).get("role") == "admin"
    if (scope.get("delegated") is not None and scope.get("workspaces") is not None and not scope.get("org_wide")
            and not admin and not scope.get("all")):
        # a department admin's view level on an org-class page (S5: safety, tool decisions, audit ...): the database
        # role sees the department's workspaces only, so a missed filter in a handler cannot read another department
        return (",".join(scope.get("delegated_workspaces") or []), None)
    if scope.get("all") or scope.get("org_wide") or scope.get("cls") in ("org", "install", "account") or admin:
        return (ORG_SCOPE, catalog.ORG_DEFAULT)
    if scope.get("delegated") is not None:  # a delegated admission (scope.ScopeGuard._delegated): its workspaces only
        return (",".join(scope.get("delegated_workspaces") or []), None)
    snap, who2 = scope.get("snapshot"), scope.get("principal2")
    if snap is None or who2 is None:
        return ("", "")  # nothing resolved: the role with nothing set sees nothing
    ids = [w.get("id") for w in catalog.workspaces(snap, who2) if isinstance(w, dict) and w.get("id")]
    return (",".join(ids), None)


_ENTER_SQL = """SELECT set_config('app.workspace_ids', %(ws)s, false),
  set_config('app.org_ids', coalesce(%(orgs)s, (SELECT string_agg(DISTINCT w.org_id, ',' ORDER BY w.org_id)
      FROM cc_workspaces w WHERE w.workspace_id = ANY(string_to_array(%(ws)s, ','))), ''), false)"""


def enter_tenant(conn: Any, workspace_ids: str, org_ids: Optional[str]) -> None:
    """Set the tenant GUCs (org ids looked up as the login role when None) and SET ROLE cc_tenant, committed so a
    later rollback by the caller cannot undo them."""
    conn.execute(_ENTER_SQL, {"ws": workspace_ids, "orgs": org_ids})
    conn.execute(f"SET ROLE {TENANT_ROLE}")
    if not conn.autocommit:
        conn.commit()


def leave_tenant(conn: Any, failed: bool) -> None:
    """End the caller's transaction as the pool would (commit, or roll back when it failed), then RESET ROLE and
    clear the GUCs."""
    from psycopg.pq import TransactionStatus
    status = conn.info.transaction_status
    if status == TransactionStatus.INERROR or (failed and status == TransactionStatus.INTRANS):
        conn.rollback()
    elif status == TransactionStatus.INTRANS:
        conn.commit()
    conn.execute("RESET ROLE")
    conn.execute("SELECT set_config('app.workspace_ids', %s, false), set_config('app.org_ids', '', false)", (BYPASS,))
    if not conn.autocommit:
        conn.commit()
