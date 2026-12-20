"""C3 catalog storage: the Organization > Catalog > Namespace tables, grants, run assignments, assets and budgets.
Postgres I/O only; every decision is cc-catalog's (context_compiler.catalog).

All DDL is additive (CREATE ... IF NOT EXISTS) and the well-known rows are inserted ON CONFLICT DO NOTHING, so
applying the schema twice changes nothing. No existing table is altered: a run belongs to a namespace through
cc_run_namespaces, and a run without a row there (every run written before this table existed) is in
Legacy/Unassigned (ns_unassigned). Ids are immutable; names may change. Every hierarchy write bumps
cc_catalog_meta.version in the same transaction, which is how readers know to rebuild their snapshot."""
from __future__ import annotations

import re
import secrets
import threading
from typing import Any, Optional

from context_compiler import catalog

#: cc_guard_event_workspaces (slice 4) holds the workspace of a guard event by its request: an OpenAI-path budget event
#: has no run, so the run set alone would leave it out of the workspace's Guard view (cc_guard_events is not altered).
CATALOG_SCHEMA_SQL = """
SET LOCAL lock_timeout = '5s';
CREATE TABLE IF NOT EXISTS cc_catalog_meta (
    id      SMALLINT PRIMARY KEY CHECK (id = 1),
    version BIGINT NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS cc_organizations (
    org_id     VARCHAR(48) PRIMARY KEY,
    name       VARCHAR(128) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS cc_catalogs (
    catalog_id VARCHAR(48) PRIMARY KEY,
    org_id     VARCHAR(48) NOT NULL REFERENCES cc_organizations(org_id),
    name       VARCHAR(128) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by VARCHAR(255) NOT NULL DEFAULT 'system',
    UNIQUE (org_id, name)
);
CREATE TABLE IF NOT EXISTS cc_namespaces (
    namespace_id VARCHAR(48) PRIMARY KEY,
    catalog_id   VARCHAR(48) NOT NULL REFERENCES cc_catalogs(catalog_id),
    name         VARCHAR(128) NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by   VARCHAR(255) NOT NULL DEFAULT 'system',
    UNIQUE (catalog_id, name)
);
CREATE TABLE IF NOT EXISTS cc_assets (
    asset_id     VARCHAR(48) PRIMARY KEY,
    namespace_id VARCHAR(48) NOT NULL REFERENCES cc_namespaces(namespace_id),
    kind         VARCHAR(24) NOT NULL,
    name         VARCHAR(128) NOT NULL,
    description  VARCHAR(500) NOT NULL DEFAULT '',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by   VARCHAR(255) NOT NULL DEFAULT 'system',
    UNIQUE (namespace_id, kind, name)
);
CREATE TABLE IF NOT EXISTS cc_catalog_grants (
    principal  VARCHAR(255) NOT NULL,
    scope_id   VARCHAR(48) NOT NULL,
    privilege  VARCHAR(16) NOT NULL CHECK (privilege IN ('browse', 'read', 'content', 'manage')),
    granted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    granted_by VARCHAR(255) NOT NULL,
    PRIMARY KEY (principal, scope_id)
);
CREATE TABLE IF NOT EXISTS cc_run_namespaces (
    run_id       UUID PRIMARY KEY,
    namespace_id VARCHAR(48) NOT NULL REFERENCES cc_namespaces(namespace_id),
    assigned_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    assigned_by  VARCHAR(255) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_run_namespaces_ns ON cc_run_namespaces(namespace_id);
CREATE TABLE IF NOT EXISTS cc_namespace_budgets (
    namespace_id VARCHAR(48) PRIMARY KEY REFERENCES cc_namespaces(namespace_id),
    monthly_usd  DOUBLE PRECISION NOT NULL CHECK (monthly_usd >= 0),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   VARCHAR(255) NOT NULL
);
INSERT INTO cc_catalog_meta (id, version) VALUES (1, 1) ON CONFLICT (id) DO NOTHING;
INSERT INTO cc_organizations (org_id, name) VALUES ('org_default', 'Organization') ON CONFLICT (org_id) DO NOTHING;
INSERT INTO cc_catalogs (catalog_id, org_id, name) VALUES ('cat_default', 'org_default', 'Default'),
    ('cat_legacy', 'org_default', 'Legacy') ON CONFLICT (catalog_id) DO NOTHING;
INSERT INTO cc_namespaces (namespace_id, catalog_id, name) VALUES ('ns_default', 'cat_default', 'Default'),
    ('ns_unassigned', 'cat_legacy', 'Unassigned') ON CONFLICT (namespace_id) DO NOTHING;
-- R2 slice 1
CREATE TABLE IF NOT EXISTS cc_principals (
    principal_id VARCHAR(255) PRIMARY KEY,
    kind         VARCHAR(24) NOT NULL CHECK (kind IN ('user', 'group', 'service_principal', 'agent')),
    display_name VARCHAR(128) NOT NULL DEFAULT '',
    source       VARCHAR(16) NOT NULL DEFAULT 'local',
    external_id  VARCHAR(255),
    status       VARCHAR(16) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by   VARCHAR(255) NOT NULL DEFAULT 'system',
    UNIQUE (source, external_id)
);
CREATE TABLE IF NOT EXISTS cc_group_members (
    group_id  VARCHAR(255) NOT NULL REFERENCES cc_principals(principal_id),
    member_id VARCHAR(255) NOT NULL REFERENCES cc_principals(principal_id),
    added_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    added_by  VARCHAR(255) NOT NULL,
    PRIMARY KEY (group_id, member_id)
);
CREATE TABLE IF NOT EXISTS cc_workspaces (
    workspace_id   VARCHAR(48) PRIMARY KEY,
    org_id         VARCHAR(48) NOT NULL REFERENCES cc_organizations(org_id),
    name           VARCHAR(128) NOT NULL,
    description    VARCHAR(500) NOT NULL DEFAULT '',
    runs_schema_id VARCHAR(48) REFERENCES cc_namespaces(namespace_id),
    status         VARCHAR(16) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by     VARCHAR(255) NOT NULL DEFAULT 'system',
    UNIQUE (org_id, name)
);
CREATE TABLE IF NOT EXISTS cc_workspace_members (
    workspace_id VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
    principal_id VARCHAR(255) NOT NULL REFERENCES cc_principals(principal_id),
    ws_role      VARCHAR(16) NOT NULL DEFAULT 'user' CHECK (ws_role IN ('user', 'admin')),
    added_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    added_by     VARCHAR(255) NOT NULL,
    PRIMARY KEY (workspace_id, principal_id)
);
CREATE TABLE IF NOT EXISTS cc_workspace_bindings (
    workspace_id VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
    catalog_id   VARCHAR(48) NOT NULL REFERENCES cc_catalogs(catalog_id),
    access       VARCHAR(16) NOT NULL DEFAULT 'read_write' CHECK (access IN ('read_write', 'read_only')),
    bound_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    bound_by     VARCHAR(255) NOT NULL,
    PRIMARY KEY (workspace_id, catalog_id)
);
CREATE TABLE IF NOT EXISTS cc_workspace_tokens (
    token_id      CHAR(16) PRIMARY KEY,
    kind          VARCHAR(24) NOT NULL DEFAULT 'workspace_token',
    principal_id  VARCHAR(255) NOT NULL REFERENCES cc_principals(principal_id),
    workspace_id  VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
    name          VARCHAR(128) NOT NULL,
    prefix        VARCHAR(24) NOT NULL,
    token_hash    CHAR(64) NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by    VARCHAR(255) NOT NULL,
    expires_at    TIMESTAMPTZ NOT NULL,
    last_used_at  TIMESTAMPTZ,
    revoked_at    TIMESTAMPTZ,
    revoked_by    VARCHAR(255),
    revoke_reason VARCHAR(64)
);
CREATE INDEX IF NOT EXISTS idx_ws_tokens_ws_principal ON cc_workspace_tokens(workspace_id, principal_id);
CREATE TABLE IF NOT EXISTS cc_run_workspaces (
    run_id        UUID PRIMARY KEY,
    workspace_id  VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
    principal_id  VARCHAR(255),
    credential_id VARCHAR(48),
    chain         JSONB NOT NULL DEFAULT '[]',
    unattributed  BOOLEAN NOT NULL DEFAULT FALSE,
    attributed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_run_workspaces_ws ON cc_run_workspaces(workspace_id);
-- telemetry stage 2 custody (decision 8): the raw principal sealed to the workspace's recipient public key (an enc1
-- token the server cannot open), only in pseudonymised_controlled; NULL in every other mode and after retention.
ALTER TABLE cc_run_workspaces ADD COLUMN IF NOT EXISTS principal_sealed TEXT;
CREATE TABLE IF NOT EXISTS cc_org_settings (
    org_id                     VARCHAR(48) PRIMARY KEY REFERENCES cc_organizations(org_id),
    unattributed_requests      VARCHAR(16) NOT NULL DEFAULT 'refuse'
                               CHECK (unattributed_requests IN ('refuse', 'flag')),
    allow_client_provider_keys BOOLEAN NOT NULL DEFAULT FALSE,
    token_default_days         INT NOT NULL DEFAULT 90,
    token_max_days             INT NOT NULL DEFAULT 365,
    proxy_public_url           VARCHAR(255) NOT NULL DEFAULT 'http://127.0.0.1:8760',
    updated_at                 TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by                 VARCHAR(255) NOT NULL DEFAULT 'system'
);
CREATE TABLE IF NOT EXISTS cc_auth_meta (
    id    SMALLINT PRIMARY KEY CHECK (id = 1),
    epoch BIGINT NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS cc_dataplane_replicas (
    replica_id   VARCHAR(48) PRIMARY KEY,
    kind         VARCHAR(16) NOT NULL DEFAULT 'proxy',
    started_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    auth_epoch   BIGINT NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cc_auth_events (
    minute       TIMESTAMPTZ NOT NULL,
    outcome      VARCHAR(32) NOT NULL,
    workspace_id VARCHAR(48) NOT NULL DEFAULT '',
    token_id     VARCHAR(16) NOT NULL DEFAULT '',
    count        INT NOT NULL DEFAULT 0,
    PRIMARY KEY (minute, outcome, workspace_id, token_id)
);
CREATE TABLE IF NOT EXISTS cc_schema_migrations (
    name       VARCHAR(64) PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
INSERT INTO cc_auth_meta (id, epoch) VALUES (1, 1) ON CONFLICT (id) DO NOTHING;
INSERT INTO cc_org_settings (org_id) VALUES ('org_default') ON CONFLICT (org_id) DO NOTHING;
-- R2 slice 2
CREATE TABLE IF NOT EXISTS cc_tool_policy (
    org_id             VARCHAR(48) PRIMARY KEY REFERENCES cc_organizations(org_id),
    unregistered_tools VARCHAR(16) NOT NULL DEFAULT 'allow' CHECK (unregistered_tools IN ('allow', 'withhold')),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by         VARCHAR(255) NOT NULL DEFAULT 'system'
);
CREATE TABLE IF NOT EXISTS cc_tool_access_decisions (
    id             BIGSERIAL PRIMARY KEY,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    request_id     UUID NOT NULL,
    run_id         UUID NULL,
    workspace_id   VARCHAR(48) NOT NULL,
    principal_id   VARCHAR(255) NULL,
    chain          JSONB NOT NULL DEFAULT '[]',
    phase          VARCHAR(8) NOT NULL CHECK (phase IN ('request', 'reply')),
    tool           VARCHAR(128) NOT NULL,
    asset_id       VARCHAR(48) NULL,
    outcome        VARCHAR(16) NOT NULL CHECK (outcome IN ('withheld', 'refused')),
    reason         VARCHAR(32) NOT NULL,
    chain_failed   SMALLINT NULL,
    policy_version BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tool_access_decisions_ws ON cc_tool_access_decisions(workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tool_access_decisions_run ON cc_tool_access_decisions(run_id);
CREATE TABLE IF NOT EXISTS cc_tool_access_minutes (
    minute       TIMESTAMPTZ NOT NULL,
    workspace_id VARCHAR(48) NOT NULL,
    tool         VARCHAR(128) NOT NULL,
    outcome      VARCHAR(16) NOT NULL CHECK (outcome IN ('allowed', 'withheld', 'unregistered', 'refused')),
    count        INT NOT NULL DEFAULT 0,
    PRIMARY KEY (minute, workspace_id, tool, outcome)
);
INSERT INTO cc_tool_policy (org_id) VALUES ('org_default') ON CONFLICT (org_id) DO NOTHING;
-- R2 slice 4
CREATE TABLE IF NOT EXISTS cc_workspace_budgets (
    workspace_id VARCHAR(48) PRIMARY KEY REFERENCES cc_workspaces(workspace_id),
    limit_usd    NUMERIC(14,2) NOT NULL CHECK (limit_usd > 0 AND limit_usd <= 10000000),
    warn_pct     SMALLINT NOT NULL DEFAULT 80 CHECK (warn_pct BETWEEN 1 AND 100),
    enforce      VARCHAR(8) NOT NULL DEFAULT 'warn' CHECK (enforce IN ('warn', 'block')),
    period       VARCHAR(8) NOT NULL DEFAULT 'month' CHECK (period IN ('month')),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   VARCHAR(255) NOT NULL DEFAULT 'system'
);
CREATE TABLE IF NOT EXISTS cc_cost_settings (
    org_id          VARCHAR(48) PRIMARY KEY REFERENCES cc_organizations(org_id),
    cost_rules_fail VARCHAR(8) NOT NULL DEFAULT 'open' CHECK (cost_rules_fail IN ('open', 'closed')),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by      VARCHAR(255) NOT NULL DEFAULT 'system'
);
CREATE TABLE IF NOT EXISTS cc_budget_ledger (
    workspace_id VARCHAR(48) NOT NULL,
    period       CHAR(7) NOT NULL,
    replica_id   VARCHAR(48) NOT NULL,
    usd_micros   BIGINT NOT NULL DEFAULT 0,
    requests     BIGINT NOT NULL DEFAULT 0,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, period, replica_id)
);
CREATE INDEX IF NOT EXISTS idx_budget_ledger_period ON cc_budget_ledger(period);
CREATE TABLE IF NOT EXISTS cc_budget_events (
    minute       TIMESTAMPTZ NOT NULL,
    workspace_id VARCHAR(48) NOT NULL,
    outcome      VARCHAR(16) NOT NULL CHECK (outcome IN ('warned', 'exceeded', 'blocked', 'unknown', 'unavailable')),
    count        INT NOT NULL DEFAULT 0,
    PRIMARY KEY (minute, workspace_id, outcome)
);
CREATE TABLE IF NOT EXISTS cc_guard_event_workspaces (
    request_id   UUID PRIMARY KEY,
    workspace_id VARCHAR(48) NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_guard_event_workspaces_ws ON cc_guard_event_workspaces(workspace_id);
INSERT INTO cc_cost_settings (org_id) VALUES ('org_default') ON CONFLICT (org_id) DO NOTHING;
-- C3 v3 scopes (spec 2026-10-20 section 6): projects, personal projects, run attribution to project and conversation
CREATE TABLE IF NOT EXISTS cc_projects (
    project_id   VARCHAR(48) PRIMARY KEY,
    workspace_id VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
    name         VARCHAR(128) NOT NULL,
    kind         VARCHAR(16) NOT NULL CHECK (kind IN ('team', 'personal')),
    owner_id     VARCHAR(255) REFERENCES cc_principals(principal_id),
    status       VARCHAR(16) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by   VARCHAR(255) NOT NULL,
    CHECK ((kind = 'personal') = (owner_id IS NOT NULL)),
    UNIQUE (workspace_id, owner_id),
    UNIQUE (workspace_id, kind, name)
);
CREATE TABLE IF NOT EXISTS cc_project_members (
    project_id   VARCHAR(48) NOT NULL REFERENCES cc_projects(project_id),
    principal_id VARCHAR(255) NOT NULL REFERENCES cc_principals(principal_id),
    added_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    added_by     VARCHAR(255) NOT NULL,
    PRIMARY KEY (project_id, principal_id)
);
CREATE TABLE IF NOT EXISTS cc_project_bindings (
    project_id VARCHAR(48) NOT NULL REFERENCES cc_projects(project_id),
    catalog_id VARCHAR(48) NOT NULL REFERENCES cc_catalogs(catalog_id),
    bound_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    bound_by   VARCHAR(255) NOT NULL,
    PRIMARY KEY (project_id, catalog_id)
);
CREATE TABLE IF NOT EXISTS cc_run_projects (
    run_id          UUID PRIMARY KEY,
    project_id      VARCHAR(48) NOT NULL REFERENCES cc_projects(project_id),
    conversation_id VARCHAR(64) NOT NULL DEFAULT '',
    attributed_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_run_projects_project ON cc_run_projects(project_id);
-- C3 R3 identity (spec 2026-10-20-c3-r3-identity): SSO settings, group mappings, SCIM, service principals, device flow
CREATE TABLE IF NOT EXISTS cc_idp_settings (
    org_id            VARCHAR(48) PRIMARY KEY REFERENCES cc_organizations(org_id),
    provider_name     VARCHAR(32) NOT NULL DEFAULT 'entra',
    issuer            VARCHAR(512) NOT NULL DEFAULT '',
    client_id         VARCHAR(255) NOT NULL DEFAULT '',
    client_secret_ref VARCHAR(512) NOT NULL DEFAULT '',
    scopes            VARCHAR(255) NOT NULL DEFAULT 'openid profile email',
    sso_enabled       BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by        VARCHAR(255) NOT NULL DEFAULT 'system'
);
CREATE TABLE IF NOT EXISTS cc_group_mappings (
    group_id     VARCHAR(255) NOT NULL REFERENCES cc_principals(principal_id),
    workspace_id VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
    ws_role      VARCHAR(16) NOT NULL DEFAULT 'user' CHECK (ws_role IN ('user', 'admin')),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by   VARCHAR(255) NOT NULL,
    PRIMARY KEY (group_id, workspace_id)
);
CREATE TABLE IF NOT EXISTS cc_org_role_mappings (
    group_id   VARCHAR(255) PRIMARY KEY REFERENCES cc_principals(principal_id),
    role       VARCHAR(16) NOT NULL CHECK (role IN ('admin', 'operator', 'viewer')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by VARCHAR(255) NOT NULL
);
CREATE TABLE IF NOT EXISTS cc_scim_tokens (
    token_id   CHAR(16) PRIMARY KEY,
    token_hash CHAR(64) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by VARCHAR(255) NOT NULL,
    revoked_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS cc_idp_user_attrs (
    principal_id VARCHAR(255) PRIMARY KEY REFERENCES cc_principals(principal_id),
    user_name    VARCHAR(255) NOT NULL,
    email        VARCHAR(320),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_idp_user_attrs_user_name ON cc_idp_user_attrs (lower(user_name));
CREATE TABLE IF NOT EXISTS cc_service_credentials (
    client_id    VARCHAR(48) PRIMARY KEY,
    principal_id VARCHAR(255) NOT NULL REFERENCES cc_principals(principal_id),
    secret_hash  CHAR(64) NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by   VARCHAR(255) NOT NULL,
    revoked_at   TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS cc_device_codes (
    device_code_hash CHAR(64) PRIMARY KEY,
    user_code        VARCHAR(16) NOT NULL UNIQUE,
    expires_at       TIMESTAMPTZ NOT NULL,
    last_poll_at     TIMESTAMPTZ,
    principal_id     VARCHAR(255) REFERENCES cc_principals(principal_id),
    workspace_id     VARCHAR(48) REFERENCES cc_workspaces(workspace_id),
    status           VARCHAR(16) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'denied', 'used'))
);
CREATE TABLE IF NOT EXISTS cc_break_glass (
    username   VARCHAR(255) PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by VARCHAR(255) NOT NULL
);
CREATE TABLE IF NOT EXISTS cc_sso_accounts (
    username     VARCHAR(255) PRIMARY KEY,
    principal_id VARCHAR(255) NOT NULL REFERENCES cc_principals(principal_id),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
INSERT INTO cc_idp_settings (org_id) VALUES ('org_default') ON CONFLICT (org_id) DO NOTHING;
-- Identity hardening (2026-11-04-identity-saml-aws-mfa): SAML SSO settings, SSO MFA-claim policy, workload identity
CREATE TABLE IF NOT EXISTS cc_saml_settings (
    org_id         VARCHAR(48) PRIMARY KEY REFERENCES cc_organizations(org_id),
    saml_enabled   BOOLEAN NOT NULL DEFAULT FALSE,
    provider_name  VARCHAR(32) NOT NULL DEFAULT 'entra',
    idp_entity_id  VARCHAR(512) NOT NULL DEFAULT '',
    sso_url        VARCHAR(1024) NOT NULL DEFAULT '',
    idp_certs      TEXT NOT NULL DEFAULT '[]',
    sp_entity_id   VARCHAR(512) NOT NULL DEFAULT '',
    subject_attr   VARCHAR(512) NOT NULL DEFAULT '',
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by     VARCHAR(255) NOT NULL DEFAULT 'system'
);
CREATE TABLE IF NOT EXISTS cc_sso_policy (
    org_id            VARCHAR(48) PRIMARY KEY REFERENCES cc_organizations(org_id),
    require_mfa_claim BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by        VARCHAR(255) NOT NULL DEFAULT 'system'
);
CREATE TABLE IF NOT EXISTS cc_workload_mappings (
    mapping_id    VARCHAR(32) PRIMARY KEY,
    provider      VARCHAR(16) NOT NULL CHECK (provider IN ('aws_iam', 'oidc')),
    match_value   VARCHAR(512) NOT NULL,
    session_match VARCHAR(128),
    issuer        VARCHAR(512),
    audience      VARCHAR(255),
    principal_id  VARCHAR(255) NOT NULL REFERENCES cc_principals(principal_id),
    workspace_id  VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by    VARCHAR(255) NOT NULL,
    revoked_at    TIMESTAMPTZ
);
INSERT INTO cc_saml_settings (org_id) VALUES ('org_default') ON CONFLICT (org_id) DO NOTHING;
INSERT INTO cc_sso_policy (org_id) VALUES ('org_default') ON CONFLICT (org_id) DO NOTHING;
-- C3 R3 connectors (spec 2026-10-21-c3-r3-databricks-mirror): connector rows and the rows a connector mirrors
CREATE TABLE IF NOT EXISTS cc_connectors (
    connector_id      VARCHAR(48) PRIMARY KEY,
    kind              VARCHAR(16) NOT NULL DEFAULT 'databricks' CHECK (kind IN ('databricks')),
    name              VARCHAR(128) NOT NULL UNIQUE,
    host              VARCHAR(512) NOT NULL,
    client_id         VARCHAR(255) NOT NULL,
    client_secret_ref VARCHAR(512) NOT NULL,
    catalog_id        VARCHAR(48) NOT NULL REFERENCES cc_catalogs(catalog_id),
    enabled           BOOLEAN NOT NULL DEFAULT TRUE,
    sync_interval_s   INTEGER NOT NULL DEFAULT 300 CHECK (sync_interval_s >= 60),
    sync_deadline_s   INTEGER NOT NULL DEFAULT 1800 CHECK (sync_deadline_s BETWEEN 60 AND 7200),
    status            VARCHAR(16) NOT NULL DEFAULT 'never' CHECK (status IN ('never', 'ok', 'stale', 'error')),
    last_sync_at      TIMESTAMPTZ,
    last_error_code   VARCHAR(64),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by        VARCHAR(255) NOT NULL
);
CREATE TABLE IF NOT EXISTS cc_connector_nodes (
    connector_id     VARCHAR(48) NOT NULL REFERENCES cc_connectors(connector_id),
    node_id          VARCHAR(48) NOT NULL,
    source_full_name VARCHAR(512) NOT NULL,
    source_type      VARCHAR(32) NOT NULL,
    owner            VARCHAR(255) NOT NULL DEFAULT '',
    comment          VARCHAR(500) NOT NULL DEFAULT '',
    mirrored_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (connector_id, node_id),
    UNIQUE (connector_id, source_full_name)
);
CREATE INDEX IF NOT EXISTS idx_connector_nodes_node ON cc_connector_nodes(node_id);
CREATE TABLE IF NOT EXISTS cc_node_labels (
    node_id VARCHAR(48) NOT NULL,
    label   VARCHAR(64) NOT NULL,
    source  VARCHAR(64) NOT NULL,
    PRIMARY KEY (node_id, label)
);
CREATE TABLE IF NOT EXISTS cc_connector_unmatched (
    connector_id     VARCHAR(48) NOT NULL REFERENCES cc_connectors(connector_id),
    source_principal VARCHAR(255) NOT NULL,
    kind             VARCHAR(24) NOT NULL DEFAULT 'user' CHECK (kind IN ('user', 'group', 'service_principal')),
    grant_count      INTEGER NOT NULL DEFAULT 0,
    reason           VARCHAR(24) NOT NULL DEFAULT '',
    seen_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (connector_id, source_principal)
);
CREATE TABLE IF NOT EXISTS cc_connector_runs (
    run_id          BIGSERIAL PRIMARY KEY,
    connector_id    VARCHAR(48) NOT NULL REFERENCES cc_connectors(connector_id),
    started_at      TIMESTAMPTZ NOT NULL,
    finished_at     TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    outcome         VARCHAR(16) NOT NULL CHECK (outcome IN ('ok', 'stale', 'error')),
    nodes_added     INTEGER NOT NULL DEFAULT 0,
    nodes_changed   INTEGER NOT NULL DEFAULT 0,
    nodes_removed   INTEGER NOT NULL DEFAULT 0,
    grants_added    INTEGER NOT NULL DEFAULT 0,
    grants_changed  INTEGER NOT NULL DEFAULT 0,
    grants_removed  INTEGER NOT NULL DEFAULT 0,
    labels_added    INTEGER NOT NULL DEFAULT 0,
    labels_changed  INTEGER NOT NULL DEFAULT 0,
    labels_removed  INTEGER NOT NULL DEFAULT 0,
    nodes_skipped   INTEGER NOT NULL DEFAULT 0,
    notes           VARCHAR(255),
    error_code      VARCHAR(64)
);
CREATE INDEX IF NOT EXISTS idx_connector_runs_connector ON cc_connector_runs(connector_id, run_id);
-- C3 R3 mcp gateway (plan 2026-10-22-c3-r3-mcp-gateway, M5-M17): gateway rows, observed snapshots, sessions
CREATE TABLE IF NOT EXISTS cc_mcp_servers (
    server_id         VARCHAR(48) PRIMARY KEY,
    asset_id          VARCHAR(48) NOT NULL UNIQUE REFERENCES cc_assets(asset_id),
    endpoint          VARCHAR(512) NOT NULL,
    credential_ref    VARCHAR(512),
    credential_header VARCHAR(64),
    probe_ttl_s       INTEGER NOT NULL DEFAULT 60 CHECK (probe_ttl_s BETWEEN 15 AND 3600),
    status            VARCHAR(16) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'quarantined')),
    approved_digest   CHAR(64),
    approved_at       TIMESTAMPTZ,
    approved_by       VARCHAR(255),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by        VARCHAR(255) NOT NULL,
    -- OBO token exchange (plan 2026-12-13-obo-token-exchange): static injects credential_ref, exchange swaps the
    -- caller's token at token_endpoint (https, loopback http only under CC_MCP_ALLOW_LOOPBACK_HTTP=1, checked in code)
    credential_mode   VARCHAR(8) NOT NULL DEFAULT 'static' CHECK (credential_mode IN ('static', 'exchange')),
    exchange_style    VARCHAR(16) CHECK (exchange_style IN ('entra_obo', 'rfc8693')),
    token_endpoint    VARCHAR(512),
    exchange_audience VARCHAR(512),
    exchange_client_id VARCHAR(255),
    exchange_secret_ref VARCHAR(512),
    allow_opaque_token BOOLEAN NOT NULL DEFAULT FALSE,
    CHECK (credential_header IS NULL OR credential_ref IS NOT NULL),
    CHECK (status <> 'approved' OR approved_digest IS NOT NULL),
    CONSTRAINT cc_mcp_servers_exchange_check CHECK (credential_mode = 'static' OR (exchange_style IS NOT NULL
        AND token_endpoint IS NOT NULL AND exchange_audience IS NOT NULL AND exchange_client_id IS NOT NULL
        AND exchange_secret_ref IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS cc_mcp_snapshots (
    server_id   VARCHAR(48) NOT NULL REFERENCES cc_mcp_servers(server_id),
    digest      CHAR(64) NOT NULL,
    snapshot    JSONB NOT NULL CHECK (octet_length(snapshot::text) <= 2097152),
    observed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    observed_by VARCHAR(48) NOT NULL,
    PRIMARY KEY (server_id, digest)
);
CREATE INDEX IF NOT EXISTS idx_mcp_snapshots_observed ON cc_mcp_snapshots(server_id, observed_at DESC);
CREATE TABLE IF NOT EXISTS cc_mcp_sessions (
    session_hash     CHAR(64) PRIMARY KEY,
    server_id        VARCHAR(48) NOT NULL REFERENCES cc_mcp_servers(server_id),
    workspace_id     VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
    principal_id     VARCHAR(255) NOT NULL,
    credential_id    VARCHAR(48) NOT NULL,
    upstream_session VARCHAR(256),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at       TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mcp_sessions_expires ON cc_mcp_sessions(expires_at);
CREATE INDEX IF NOT EXISTS idx_mcp_sessions_server ON cc_mcp_sessions(server_id);
-- C3 R3 gateways (plan 2026-10-22-c3-r3-gateways, G2-G26): gateway rows, workspace keys, key links, records, costs
CREATE TABLE IF NOT EXISTS cc_gateways (
    gateway_id              VARCHAR(48) PRIMARY KEY,
    org_id                  VARCHAR(48) NOT NULL REFERENCES cc_organizations(org_id),
    name                    VARCHAR(128) NOT NULL,
    kind                    VARCHAR(16) NOT NULL CHECK (kind IN ('litellm', 'portkey')),
    base_url                VARCHAR(512) NOT NULL,
    admin_url               VARCHAR(512) NOT NULL,
    log_credential_ref      VARCHAR(512),
    outbound                BOOLEAN NOT NULL DEFAULT FALSE,
    outbound_credentials    VARCHAR(8) NOT NULL DEFAULT 'managed' CHECK (outbound_credentials IN ('managed', 'client')),
    default_key_ref         VARCHAR(512),
    default_virtual_key_ref VARCHAR(512),
    portkey_config_id       VARCHAR(128),
    litellm_key_header_name VARCHAR(64),
    inbound                 BOOLEAN NOT NULL DEFAULT FALSE,
    inbound_identity        VARCHAR(16) NOT NULL DEFAULT 'gateway_only'
                            CHECK (inbound_identity IN ('gateway_only', 'user_token', 'asserted')),
    principal_id            VARCHAR(255) REFERENCES cc_principals(principal_id),
    assertion_secret_ref    VARCHAR(512),
    source_cidrs            TEXT[] NOT NULL DEFAULT '{}' CHECK (cardinality(source_cidrs) <= 32),
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by              VARCHAR(255) NOT NULL,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by              VARCHAR(255) NOT NULL,
    UNIQUE (org_id, name),
    CHECK (NOT outbound OR org_id = 'org_default'),
    CHECK (NOT inbound OR principal_id IS NOT NULL),
    CHECK (inbound_identity <> 'asserted' OR (kind = 'litellm' AND assertion_secret_ref IS NOT NULL)),
    CHECK (kind = 'portkey' OR (default_virtual_key_ref IS NULL AND portkey_config_id IS NULL)),
    CHECK (kind = 'litellm' OR litellm_key_header_name IS NULL)
);
-- Key management / BYOK (plan 2026-11-04-kms-byok): which key service key protects an org's stored content. A reference
-- (ARN, URL, resource name) and non-secret settings only. Credentials come from the SDKs' own chains. No row = `local`.
CREATE TABLE IF NOT EXISTS cc_org_keys (
    org_id      VARCHAR(48) PRIMARY KEY REFERENCES cc_organizations(org_id),
    provider    VARCHAR(8) NOT NULL CHECK (provider IN ('local', 'aws', 'azure', 'gcp')),
    key_ref     VARCHAR(512) NOT NULL DEFAULT '',
    key_version INTEGER NOT NULL DEFAULT 1,
    status      VARCHAR(8) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    config      TEXT NOT NULL DEFAULT '{}',
    rotated_at  TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by  VARCHAR(255) NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS cc_gateway_workspace_keys (
    gateway_id      VARCHAR(48) NOT NULL REFERENCES cc_gateways(gateway_id),
    workspace_id    VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
    key_ref         VARCHAR(512) NOT NULL,
    virtual_key_ref VARCHAR(512),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by      VARCHAR(255) NOT NULL,
    PRIMARY KEY (gateway_id, workspace_id)
);
CREATE TABLE IF NOT EXISTS cc_gateway_keys (
    token_id   CHAR(16) PRIMARY KEY REFERENCES cc_workspace_tokens(token_id),
    gateway_id VARCHAR(48) NOT NULL REFERENCES cc_gateways(gateway_id)
);
CREATE INDEX IF NOT EXISTS idx_gateway_keys_gateway ON cc_gateway_keys(gateway_id);
CREATE TABLE IF NOT EXISTS cc_request_gateways (
    request_id              VARCHAR(64) PRIMARY KEY,
    gateway_id              VARCHAR(48) NOT NULL,
    direction               VARCHAR(8) NOT NULL CHECK (direction IN ('outbound', 'inbound')),
    gateway_call_id         VARCHAR(128),
    correlation             VARCHAR(16) NOT NULL DEFAULT 'none' CHECK (correlation IN ('merged', 'unchanged', 'none')),
    provisional_cost_micros BIGINT CHECK (provisional_cost_micros >= 0),
    gateway_cache_hit       BOOLEAN NOT NULL DEFAULT FALSE,
    relay_of                VARCHAR(64),
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_request_gateways_gw ON cc_request_gateways(gateway_id, created_at);
CREATE TABLE IF NOT EXISTS cc_gateway_costs (
    gateway_id         VARCHAR(48) NOT NULL,
    gw_row_id          VARCHAR(128) NOT NULL,
    call_id            VARCHAR(128),
    cc_request_id      VARCHAR(64),
    model              VARCHAR(128) NOT NULL DEFAULT '',
    input              BIGINT NOT NULL DEFAULT 0 CHECK (input >= 0),
    cache_read         BIGINT NOT NULL DEFAULT 0 CHECK (cache_read >= 0),
    cache_write        BIGINT NOT NULL DEFAULT 0 CHECK (cache_write >= 0),
    output             BIGINT NOT NULL DEFAULT 0 CHECK (output >= 0),
    cost_micros        BIGINT CHECK (cost_micros >= 0),
    currency           VARCHAR(8) NOT NULL DEFAULT 'USD',
    error              VARCHAR(24),
    cache_hit          BOOLEAN NOT NULL DEFAULT FALSE,
    at                 TIMESTAMPTZ NOT NULL,
    matched_request_id VARCHAR(64),
    class              VARCHAR(24) CHECK (class IN ('gateway_cache_hit', 'unpriced', 'model_mismatch',
                                                    'token_mismatch', 'price_mismatch', 'outside_cc')),
    PRIMARY KEY (gateway_id, gw_row_id)
);
CREATE INDEX IF NOT EXISTS idx_gateway_costs_at ON cc_gateway_costs(gateway_id, at);
CREATE TABLE IF NOT EXISTS cc_gateway_reconciliations (
    run_id        VARCHAR(48) PRIMARY KEY,
    gateway_id    VARCHAR(48) NOT NULL,
    direction     VARCHAR(8) NOT NULL CHECK (direction IN ('outbound', 'inbound')),
    window_start  TIMESTAMPTZ NOT NULL,
    window_end    TIMESTAMPTZ NOT NULL,
    totals        JSONB NOT NULL DEFAULT '{}',
    classes       JSONB NOT NULL DEFAULT '{}',
    discrepancies JSONB NOT NULL DEFAULT '[]' CHECK (octet_length(discrepancies::text) <= 262144),
    verdict       VARCHAR(8) NOT NULL CHECK (verdict IN ('ok', 'drift', 'unknown')),
    error         VARCHAR(64),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (window_end >= window_start)
);
CREATE INDEX IF NOT EXISTS idx_gateway_reconciliations_gw ON cc_gateway_reconciliations(gateway_id, direction,
    created_at DESC);
-- C3 R3 embedded SDK (plan 2026-10-22-c3-r3-embedded-sdk, EM3, EM13, EM15, EM16, EM28): placement, leases, hosts
CREATE TABLE IF NOT EXISTS cc_workspace_runtime (
    workspace_id     VARCHAR(48) PRIMARY KEY REFERENCES cc_workspaces(workspace_id),
    placement        VARCHAR(20) NOT NULL DEFAULT 'proxy_only' CHECK (placement IN ('proxy_only', 'proxy_or_embedded')),
    bundle_ttl_s     INT NOT NULL DEFAULT 120 CHECK (bundle_ttl_s BETWEEN 30 AND 300),
    max_lease_micros BIGINT NOT NULL DEFAULT 2000000 CHECK (max_lease_micros BETWEEN 1 AND 10000000000000),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by       VARCHAR(255) NOT NULL DEFAULT 'system'
);
CREATE TABLE IF NOT EXISTS cc_runtime_hosts (
    host_id          VARCHAR(64) PRIMARY KEY,
    workspace_id     VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
    principal_id     VARCHAR(255) NOT NULL,
    sdk_language     VARCHAR(8) NOT NULL CHECK (sdk_language IN ('python', 'node')),
    sdk_version      VARCHAR(32) NOT NULL DEFAULT '',
    core_build       VARCHAR(64) NOT NULL DEFAULT '',
    bundle_version   BIGINT NOT NULL DEFAULT 0 CHECK (bundle_version >= 0),
    first_seen       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    records_accepted BIGINT NOT NULL DEFAULT 0,
    records_refused  BIGINT NOT NULL DEFAULT 0,
    records_dropped  BIGINT NOT NULL DEFAULT 0,
    lease_grants     BIGINT NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_runtime_hosts_ws ON cc_runtime_hosts(workspace_id, last_seen DESC);
CREATE INDEX IF NOT EXISTS idx_runtime_hosts_seen ON cc_runtime_hosts(last_seen);
CREATE TABLE IF NOT EXISTS cc_budget_leases (
    lease_id      VARCHAR(48) PRIMARY KEY,
    workspace_id  VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
    host_id       VARCHAR(64) NOT NULL,
    period        CHAR(7) NOT NULL,
    micros        BIGINT NOT NULL CHECK (micros >= 0),
    limit_micros  BIGINT NOT NULL CHECK (limit_micros > 0),
    exhausted     BOOLEAN NOT NULL DEFAULT FALSE,
    used_micros   BIGINT NOT NULL DEFAULT 0 CHECK (used_micros >= 0),
    requests      BIGINT NOT NULL DEFAULT 0,
    excess_micros BIGINT NOT NULL DEFAULT 0 CHECK (excess_micros >= 0),
    spent_micros  BIGINT NULL,
    state         VARCHAR(16) NOT NULL DEFAULT 'active'
                  CHECK (state IN ('active', 'settled', 'expired_charged', 'corrected')),
    granted_at    TIMESTAMPTZ NOT NULL,
    expires_at    TIMESTAMPTZ NOT NULL,
    settled_at    TIMESTAMPTZ NULL,
    CHECK (expires_at > granted_at)
);
CREATE INDEX IF NOT EXISTS idx_budget_leases_active ON cc_budget_leases(workspace_id, period) WHERE state = 'active';
CREATE INDEX IF NOT EXISTS idx_budget_leases_expiry ON cc_budget_leases(expires_at) WHERE state = 'active';
CREATE INDEX IF NOT EXISTS idx_budget_leases_exhausted ON cc_budget_leases(workspace_id, period) WHERE exhausted;
CREATE INDEX IF NOT EXISTS idx_budget_leases_period ON cc_budget_leases(period) WHERE state = 'active';
CREATE INDEX IF NOT EXISTS idx_budget_leases_granted ON cc_budget_leases(granted_at);
CREATE TABLE IF NOT EXISTS cc_runtime_charges (
    workspace_id          VARCHAR(48) NOT NULL,
    request_id            VARCHAR(128) NOT NULL,
    lease_id              VARCHAR(48),
    host_id               VARCHAR(64),
    period                CHAR(7) NOT NULL,
    model                 VARCHAR(128) NOT NULL,
    input_tokens          BIGINT NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens         BIGINT NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cache_read_tokens     BIGINT NOT NULL DEFAULT 0 CHECK (cache_read_tokens >= 0),
    cache_write_tokens    BIGINT NOT NULL DEFAULT 0 CHECK (cache_write_tokens >= 0),
    cache_write_1h_tokens BIGINT NOT NULL DEFAULT 0 CHECK (cache_write_1h_tokens >= 0),
    micros                BIGINT NOT NULL CHECK (micros >= 0),
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, request_id)
);
CREATE INDEX IF NOT EXISTS idx_runtime_charges_created ON cc_runtime_charges(created_at);
CREATE INDEX IF NOT EXISTS idx_runtime_charges_lease ON cc_runtime_charges(lease_id);
CREATE TABLE IF NOT EXISTS cc_runtime_batches (
    batch_key   VARCHAR(200) PRIMARY KEY,
    host_id     VARCHAR(64) NOT NULL,
    accepted    INT NOT NULL DEFAULT 0 CHECK (accepted >= 0),
    refused     INT NOT NULL DEFAULT 0 CHECK (refused >= 0),
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_runtime_batches_received ON cc_runtime_batches(received_at);
CREATE INDEX IF NOT EXISTS idx_runtime_batches_host ON cc_runtime_batches(host_id);
-- observe-only ingest (Bedrock traces, OTLP, spec 2026-12-03 ruling 9): the spans already taken, so an exporter's retry of a
-- whole batch writes and charges nothing twice. Ids only (workspace, 32-hex trace id, span or part id), kept 30 days.
CREATE TABLE IF NOT EXISTS cc_otlp_spans_seen (
    workspace_id VARCHAR(48) NOT NULL,
    trace_id     CHAR(32) NOT NULL,
    span_id      VARCHAR(32) NOT NULL,
    first_seen   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, trace_id, span_id)
);
CREATE INDEX IF NOT EXISTS idx_otlp_spans_seen_first ON cc_otlp_spans_seen(first_seen);
-- Bedrock tool checks per minute, credential principal and agent name ('' when the caller named none): what the capability
-- coverage credits tool governance from, per agent. Counts and identifiers only.
CREATE TABLE IF NOT EXISTS cc_managed_checks (
    minute       TIMESTAMPTZ NOT NULL,
    workspace_id VARCHAR(48) NOT NULL,
    principal_id VARCHAR(255) NOT NULL,
    agent        VARCHAR(128) NOT NULL DEFAULT '',
    count        INT NOT NULL DEFAULT 0 CHECK (count >= 0),
    PRIMARY KEY (minute, workspace_id, principal_id, agent)
);
CREATE TABLE IF NOT EXISTS cc_runtime_meta (
    key        VARCHAR(32) PRIMARY KEY,
    digest     CHAR(64) NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- C3 R3 cache recovery (plan 2026-10-23-c3-r3-cache-recovery, CR9-CR15, CR22): shared-mode compile checkpoint rows
CREATE TABLE IF NOT EXISTS cc_checkpoint_conversations (
    org_id       VARCHAR(48) NOT NULL CHECK (org_id ~ '^[A-Za-z0-9_-]{1,48}$'),
    workspace_id VARCHAR(48) NOT NULL,
    namespace    VARCHAR(64) NOT NULL CHECK (namespace ~ '^[a-z][a-z0-9_-]{0,63}$'),
    scope_id     BYTEA NOT NULL CHECK (octet_length(scope_id) = 16),
    compat       BYTEA NOT NULL CHECK (octet_length(compat) = 16),
    model        VARCHAR(128) NOT NULL DEFAULT '' CHECK (model ~ '^[A-Za-z0-9._:/@-]{0,128}$'),
    uses_1h      BOOLEAN NOT NULL DEFAULT FALSE,
    last_used_at TIMESTAMPTZ NOT NULL,
    expires_at   TIMESTAMPTZ NOT NULL,
    pin_count    INT NOT NULL DEFAULT 0 CHECK (pin_count >= 0),
    PRIMARY KEY (workspace_id, namespace, scope_id)
);
CREATE INDEX IF NOT EXISTS idx_checkpoint_conv_expires ON cc_checkpoint_conversations(expires_at);
CREATE INDEX IF NOT EXISTS idx_checkpoint_conv_lru ON cc_checkpoint_conversations(workspace_id, last_used_at);
CREATE TABLE IF NOT EXISTS cc_checkpoint_pins (
    workspace_id VARCHAR(48) NOT NULL,
    namespace    VARCHAR(64) NOT NULL,
    scope_id     BYTEA NOT NULL,
    item         BYTEA NOT NULL CHECK (octet_length(item) = 16),
    level        SMALLINT NOT NULL CHECK (level BETWEEN 0 AND 3),
    mask         BYTEA NULL CHECK (octet_length(mask) <= 327685),
    out          BYTEA NOT NULL CHECK (octet_length(out) = 16),
    created_at   TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (workspace_id, namespace, scope_id, item)
);
CREATE TABLE IF NOT EXISTS cc_checkpoint_seen (
    workspace_id VARCHAR(48) NOT NULL,
    namespace    VARCHAR(64) NOT NULL,
    scope_id     BYTEA NOT NULL,
    instance     SMALLINT NOT NULL CHECK (instance >= 0),
    last_order   BYTEA NULL CHECK (octet_length(last_order) <= 1048576),
    seen         BYTEA NOT NULL CHECK (octet_length(seen) <= 1048576),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, namespace, scope_id, instance)
);
-- C3 R4 response chain (RA36): which run a Responses reply belongs to, so a turn that sends only
-- previous_response_id joins its conversation's run on any replica. Hashes and ids only, never content: the reply's
-- id is stored as the first 16 bytes of its SHA-256, and conv_key is the 16-character conversation key (ASCII hex).
-- Rows expire after 30 days (OpenAI's default retention): readers ignore older rows, the writer prunes them.
CREATE TABLE IF NOT EXISTS cc_response_chain (
    workspace_id  VARCHAR(48) NOT NULL,
    response_hash BYTEA NOT NULL CHECK (octet_length(response_hash) = 16),
    conv_key      BYTEA NOT NULL CHECK (octet_length(conv_key) = 16),
    run_id        UUID NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, response_hash)
);
CREATE INDEX IF NOT EXISTS idx_response_chain_created ON cc_response_chain(created_at);
-- C3 R3 scale-out (plan 2026-10-23-c3-r3-scale-out, SO4-SO9, SO15): shared counters, single-use digests, replica state
CREATE TABLE IF NOT EXISTS cc_counter_windows (
    scope        VARCHAR(32) NOT NULL,
    key          VARCHAR(256) NOT NULL,
    window_start BIGINT NOT NULL CHECK (window_start >= 0 AND window_start % 60 = 0),
    replica_id   VARCHAR(48) NOT NULL,
    workspace_id VARCHAR(48) NOT NULL DEFAULT '',
    value        BIGINT NOT NULL DEFAULT 0 CHECK (value >= 0),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (scope, key, window_start, replica_id)
);
CREATE INDEX IF NOT EXISTS idx_counter_windows_start ON cc_counter_windows(window_start);
CREATE TABLE IF NOT EXISTS cc_counter_gauges (
    scope        VARCHAR(32) NOT NULL,
    key          VARCHAR(256) NOT NULL,
    replica_id   VARCHAR(48) NOT NULL,
    workspace_id VARCHAR(48) NOT NULL DEFAULT '',
    value        BIGINT NOT NULL DEFAULT 0 CHECK (value >= 0),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (scope, key, replica_id)
);
CREATE INDEX IF NOT EXISTS idx_counter_gauges_replica ON cc_counter_gauges(replica_id);
CREATE TABLE IF NOT EXISTS cc_single_use (
    kind         VARCHAR(8) NOT NULL CHECK (kind IN ('nonce', 'hop')),
    value_digest BYTEA NOT NULL CHECK (octet_length(value_digest) = 16),
    expires_at   TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (kind, value_digest)
);
CREATE INDEX IF NOT EXISTS idx_single_use_expires ON cc_single_use(expires_at);
CREATE TABLE IF NOT EXISTS cc_dataplane_replica_state (
    replica_id        VARCHAR(48) PRIMARY KEY,
    kind              VARCHAR(16) NOT NULL DEFAULT 'proxy',
    snapshot_versions JSONB NOT NULL DEFAULT '{}',
    last_sync_at      TIMESTAMPTZ NULL,
    sync_lag_ms       INT NOT NULL DEFAULT 0,
    sync_errors       BIGINT NOT NULL DEFAULT 0,
    key_fps           JSONB NOT NULL DEFAULT '{}',
    ready             BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS cc_workspace_quotas (
    workspace_id VARCHAR(48) PRIMARY KEY REFERENCES cc_workspaces(workspace_id),
    rpm          INT NULL CHECK (rpm >= 0),
    streams      INT NULL CHECK (streams >= 0),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   VARCHAR(255) NOT NULL DEFAULT 'system'
);
-- C3 R4 A2A gateway (plan 2026-10-23-c3-r4-a2a-gateway, AG8 AG11 AG18 AG24 AG29): agents, observed cards, tasks, contexts, tickets, push configs
CREATE TABLE IF NOT EXISTS cc_a2a_agents (
    agent_id          VARCHAR(48) PRIMARY KEY,
    asset_id          VARCHAR(48) NOT NULL UNIQUE REFERENCES cc_assets(asset_id),
    card_url          VARCHAR(512) NOT NULL,
    credential_ref    VARCHAR(512),
    credential_header VARCHAR(64),
    probe_ttl_s       INTEGER NOT NULL DEFAULT 60 CHECK (probe_ttl_s BETWEEN 15 AND 3600),
    status            VARCHAR(16) NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'approved', 'quarantined', 'disabled')),
    approved_digest   CHAR(64),
    approved_at       TIMESTAMPTZ,
    approved_by       VARCHAR(255),
    max_depth         INTEGER NOT NULL DEFAULT 3 CHECK (max_depth BETWEEN 1 AND 7),
    delegation        BOOLEAN NOT NULL DEFAULT FALSE,
    forward_identity  VARCHAR(8) NOT NULL DEFAULT 'none' CHECK (forward_identity IN ('none', 'cc_jwt')),
    subject           VARCHAR(16) NOT NULL DEFAULT 'pairwise' CHECK (subject IN ('pairwise', 'principal_id')),
    task_limits       JSONB NOT NULL DEFAULT '{}',
    caller_rpm        INTEGER NOT NULL DEFAULT 60 CHECK (caller_rpm BETWEEN 1 AND 100000),
    caller_open_tasks INTEGER NOT NULL DEFAULT 8 CHECK (caller_open_tasks BETWEEN 1 AND 1000),
    allow_binary_parts BOOLEAN NOT NULL DEFAULT FALSE,
    upstream_auth     VARCHAR(16) NOT NULL DEFAULT 'secret_ref' CHECK (upstream_auth = 'secret_ref'),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by        VARCHAR(255) NOT NULL,
    CHECK (credential_header IS NULL OR credential_ref IS NOT NULL),
    CHECK (status <> 'approved' OR approved_digest IS NOT NULL)
);
CREATE TABLE IF NOT EXISTS cc_a2a_cards (
    agent_id    VARCHAR(48) NOT NULL REFERENCES cc_a2a_agents(agent_id),
    digest      CHAR(64) NOT NULL,
    card        JSONB NOT NULL CHECK (octet_length(card::text) <= 1048576),
    observed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    observed_by VARCHAR(48) NOT NULL,
    signed      BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (agent_id, digest)
);
CREATE INDEX IF NOT EXISTS idx_a2a_cards_observed ON cc_a2a_cards(agent_id, observed_at DESC);
CREATE TABLE IF NOT EXISTS cc_a2a_tasks (
    workspace_id     VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
    task_id          VARCHAR(48) NOT NULL,
    agent_id         VARCHAR(48) NOT NULL REFERENCES cc_a2a_agents(agent_id),
    origin_principal VARCHAR(255) NOT NULL,
    chain            JSONB NOT NULL,
    chain_digest     CHAR(64) NOT NULL,
    depth            INTEGER NOT NULL DEFAULT 0 CHECK (depth BETWEEN 0 AND 8),
    upstream_task_id VARCHAR(1024),
    context_id       VARCHAR(48),
    caller_run_id    UUID,
    task_run_id      UUID,
    state            VARCHAR(40) NOT NULL DEFAULT 'TASK_STATE_SUBMITTED',
    messages         INTEGER NOT NULL DEFAULT 0 CHECK (messages >= 0),
    bytes            BIGINT NOT NULL DEFAULT 0 CHECK (bytes >= 0),
    limits           JSONB NOT NULL DEFAULT '{}',
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deadline         TIMESTAMPTZ NOT NULL,
    ended_at         TIMESTAMPTZ,
    last_refusal     VARCHAR(64),
    PRIMARY KEY (workspace_id, task_id),
    UNIQUE (workspace_id, agent_id, upstream_task_id)
);
CREATE INDEX IF NOT EXISTS idx_a2a_tasks_open ON cc_a2a_tasks(workspace_id, agent_id, origin_principal);
CREATE INDEX IF NOT EXISTS idx_a2a_tasks_agent ON cc_a2a_tasks(agent_id);
CREATE TABLE IF NOT EXISTS cc_a2a_contexts (
    workspace_id        VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
    context_id          VARCHAR(48) NOT NULL,
    agent_id            VARCHAR(48) NOT NULL REFERENCES cc_a2a_agents(agent_id),
    origin_principal    VARCHAR(255) NOT NULL,
    chain_digest        CHAR(64) NOT NULL,
    upstream_context_id VARCHAR(1024) NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, context_id),
    UNIQUE (workspace_id, agent_id, upstream_context_id)
);
CREATE INDEX IF NOT EXISTS idx_a2a_contexts_agent ON cc_a2a_contexts(agent_id);
CREATE TABLE IF NOT EXISTS cc_a2a_tickets (
    ticket_hash  CHAR(64) PRIMARY KEY,
    workspace_id VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
    task_id      VARCHAR(48) NOT NULL,
    agent_id     VARCHAR(48) NOT NULL REFERENCES cc_a2a_agents(agent_id),
    chain        JSONB NOT NULL,
    depth        INTEGER NOT NULL CHECK (depth BETWEEN 1 AND 8),
    audience     VARCHAR(255) NOT NULL,
    epoch        BIGINT NOT NULL CHECK (epoch >= 0),
    recheck      JSONB NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at   TIMESTAMPTZ NOT NULL,
    ended_at     TIMESTAMPTZ,
    FOREIGN KEY (workspace_id, task_id) REFERENCES cc_a2a_tasks(workspace_id, task_id)
);
CREATE INDEX IF NOT EXISTS idx_a2a_tickets_task ON cc_a2a_tickets(workspace_id, task_id);
ALTER TABLE cc_a2a_tickets ADD COLUMN IF NOT EXISTS federation JSONB;
CREATE INDEX IF NOT EXISTS idx_a2a_tickets_expires ON cc_a2a_tickets(expires_at);
CREATE TABLE IF NOT EXISTS cc_a2a_push_configs (
    config_id          VARCHAR(48) PRIMARY KEY,
    workspace_id       VARCHAR(48) NOT NULL REFERENCES cc_workspaces(workspace_id),
    task_id            VARCHAR(48) NOT NULL,
    agent_id           VARCHAR(48) NOT NULL REFERENCES cc_a2a_agents(agent_id),
    origin_principal   VARCHAR(255) NOT NULL,
    chain_digest       CHAR(64) NOT NULL,
    url                VARCHAR(2048) NOT NULL,
    auth_scheme        VARCHAR(32),
    auth_credential    BYTEA,
    token_hash         CHAR(64) NOT NULL,
    upstream_config_id VARCHAR(1024),
    -- the caller's chain (principal ids, origin first) the config was made under: every webhook delivery decides
    -- every hop of it again (C3 R4 Task 9), and a row without one is never delivered (fail closed)
    chain              JSONB,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    FOREIGN KEY (workspace_id, task_id) REFERENCES cc_a2a_tasks(workspace_id, task_id)
);
CREATE INDEX IF NOT EXISTS idx_a2a_push_task ON cc_a2a_push_configs(workspace_id, task_id);
"""

#: The one-time R1 -> R2 slice 1 step (spec 4.4), run by apply_r2_migration only when its cc_schema_migrations marker
#: is new: the Default workspace, bound read_write to every catalog that exists now, and the seeds again.
R2_MIGRATION = "c3_r2s1_seed"
R2_MIGRATION_SQL = """
INSERT INTO cc_workspaces (workspace_id, org_id, name, runs_schema_id, created_by)
    VALUES ('ws_default', 'org_default', 'Default', 'ns_default', 'system') ON CONFLICT (workspace_id) DO NOTHING;
INSERT INTO cc_workspace_bindings (workspace_id, catalog_id, access, bound_by)
    SELECT 'ws_default', catalog_id, 'read_write', 'system' FROM cc_catalogs
    ON CONFLICT (workspace_id, catalog_id) DO NOTHING;
INSERT INTO cc_departments (department_id, org_id, name, is_default, created_by)
    VALUES ('dep_' || md5('org_default'), 'org_default', 'General', TRUE, 'system') ON CONFLICT DO NOTHING;
INSERT INTO cc_workspace_departments (workspace_id, org_id, department_id, updated_by)
    SELECT 'ws_default', 'org_default', department_id, 'system' FROM cc_departments
    WHERE org_id = 'org_default' AND is_default ON CONFLICT (workspace_id) DO NOTHING;
INSERT INTO cc_org_settings (org_id) VALUES ('org_default') ON CONFLICT (org_id) DO NOTHING;
INSERT INTO cc_auth_meta (id, epoch) VALUES (1, 1) ON CONFLICT (id) DO NOTHING;
UPDATE cc_catalog_meta SET version = version + 1 WHERE id = 1;
"""

#: Asset kinds the catalog records (metadata only). `tool` and `mcp_server` assets are the tool registry (slice 2
#: spec 4.1): a write of either kind withdraws access.
# Programme 16.10's kinds. `context_pack` and `a2ui_catalog` are registrations only (metadata) until their releases.
ASSET_KINDS = ("agent", "skill", "mcp_server", "dataset", "policy", "prompt", "tool", "context_pack", "a2ui_catalog")
ASSET_ID = re.compile(r"^asset_[0-9a-f]{16}$")
#: The asset kinds that govern tools.
TOOL_KINDS = ("tool", "mcp_server")
NAME_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,128}$")
#: Registry names (slice 2 spec 4.1): a tool's name as the model sees it; an MCP server's name as it appears in
#: `mcp__<server>__<tool>` (whole-string matches: use fullmatch).
TOOL_NAME_RE = {"tool": re.compile(r"[A-Za-z0-9_.:-]{1,128}"), "mcp_server": re.compile(r"[A-Za-z0-9_-]{1,64}")}
#: The run's own assignment wins, else the nearest ancestor's (a subagent follows its parent), else Unassigned.
RUN_NAMESPACE_SQL = """WITH RECURSIVE up(run_id, parent_run_id, depth) AS (
    SELECT run_id, parent_run_id, 0 FROM cc_runs WHERE run_id = %(id)s::uuid
    UNION ALL
    SELECT r.run_id, r.parent_run_id, up.depth + 1 FROM cc_runs r JOIN up ON r.run_id = up.parent_run_id
    WHERE up.depth < 8)
SELECT rn.namespace_id FROM up JOIN cc_run_namespaces rn ON rn.run_id = up.run_id ORDER BY up.depth LIMIT 1"""
#: The Runs list filter (shared mode only): a root run's namespace, Unassigned when it has none.
RUN_SCOPE_FILTER = ("\n  AND COALESCE((SELECT rn.namespace_id FROM cc_run_namespaces rn WHERE rn.run_id = r.run_id),"
                    " 'ns_unassigned') = ANY(%(scope_namespaces)s::text[])")
#: The Runs list's workspace filter (shared mode only, next to RUN_SCOPE_FILTER): a root run with no cc_run_workspaces
#: row is in ws_default (spec 4.3).
#: One workspace is a list of one (view levels D4): the department and org levels pass the workspaces they cover, so
#: no query reads only the first workspace of a set. Parameter scope_workspaces (a list), always from run_set_params.
#: S8: the User level ("my runs"): when `scope_owner` is not '' only the root runs whose recorded principal (the person the
#: proxy attributed the run to at creation, cc_run_workspaces.principal_id) is that person, and not an unattributed run.
#: Always a parameter (run_set_params supplies ''), so a set that is not the User level is unchanged.
RUN_OWNER_FILTER = ("\n  AND (%(scope_owner)s::text = '' OR EXISTS (SELECT 1 FROM cc_run_workspaces o WHERE o.run_id = r.run_id"
                    " AND o.principal_id = %(scope_owner)s::text AND NOT o.unattributed))")
RUN_WORKSPACE_FILTER = ("\n  AND COALESCE((SELECT workspace_id FROM cc_run_workspaces w WHERE w.run_id = r.run_id),"
                        " 'ws_default') = ANY(%(scope_workspaces)s::text[])") + RUN_OWNER_FILTER
#: A run's workspace: its own row, else its nearest attributed ancestor's (as RUN_NAMESPACE_SQL), else ws_default.
RUN_WORKSPACE_SQL = """WITH RECURSIVE up(run_id, parent_run_id, depth) AS (
    SELECT run_id, parent_run_id, 0 FROM cc_runs WHERE run_id = %(id)s::uuid
    UNION ALL
    SELECT r.run_id, r.parent_run_id, up.depth + 1 FROM cc_runs r JOIN up ON r.run_id = up.parent_run_id
    WHERE up.depth < 8)
SELECT rw.workspace_id FROM up JOIN cc_run_workspaces rw ON rw.run_id = up.run_id ORDER BY up.depth LIMIT 1"""
#: The root runs a workspace-scoped read may show (params scope_workspace, scope_namespaces): the Runs list's two
#: filters over every root run. Overview and Guard keep rows whose root run is in this set.
RUN_SET_SQL = "SELECT r.run_id FROM cc_runs r WHERE r.parent_run_id IS NULL" + RUN_SCOPE_FILTER + RUN_WORKSPACE_FILTER
#: The org-level run set (the widget query of an org admin, `scope: "org"`): every root run attributed to one of the
#: caller's workspaces (param scope_workspaces); a root run with no cc_run_workspaces row is ws_default. No namespace
#: filter: whoever sees the organization sees every namespace of those workspaces.
RUN_WORKSPACES_FILTER = ("\n  AND COALESCE((SELECT workspace_id FROM cc_run_workspaces w WHERE w.run_id = r.run_id),"
                         " 'ws_default') = ANY(%(scope_workspaces)s::text[])")
ORG_RUN_SET_SQL = "SELECT r.run_id FROM cc_runs r WHERE r.parent_run_id IS NULL" + RUN_WORKSPACES_FILTER


def run_set_params(runs_filter: dict) -> dict:
    """The SQL parameters of RUN_SET_SQL / the Runs list filters. `{"workspace", "namespaces"}` is one workspace;
    `{"workspaces": [...], "namespaces": [...]}` is a level's set (department or org: the workspaces it covers, every
    namespace); `{"workspaces": [...]}` alone is the org-level run set (ORG_RUN_SET_SQL, no namespace filter).
    `scope_workspaces` is always a list; `scope_workspace` stays for the one-workspace case ("" for a set)."""
    sets = runs_filter.get("workspaces")
    out: dict = {"scope_owner": str(runs_filter.get("owner") or "")}
    if sets is not None:
        out["scope_workspaces"] = [str(w) for w in sets]
        out["scope_workspace"] = str(sets[0]) if len(sets) == 1 else ""
    else:
        one = str(runs_filter.get("workspace") or "")
        out["scope_workspaces"] = [one]
        out["scope_workspace"] = one
    if sets is None or "namespaces" in runs_filter:
        out["scope_namespaces"] = [str(n) for n in runs_filter.get("namespaces") or ()]
    return out


def own_run_stats(conn: Any, workspaces: list, owner: str) -> dict:
    """What the User level can say about itself: `{"recorded": root runs of these workspaces whose person is recorded,
    "mine": those of `owner`}`. `recorded` 0 means this client's runs are not attributed to people (the page says so);
    `mine` 0 with `recorded` > 0 means attribution works and the person has no run."""
    row = conn.execute(
        "SELECT COUNT(*) FILTER (WHERE rw.principal_id IS NOT NULL AND NOT rw.unattributed),"
        " COUNT(*) FILTER (WHERE rw.principal_id = %s AND NOT rw.unattributed)"
        " FROM cc_runs r JOIN cc_run_workspaces rw ON rw.run_id = r.run_id"
        " WHERE r.parent_run_id IS NULL AND rw.workspace_id = ANY(%s::text[])", (owner, [str(w) for w in workspaces])).fetchone()
    return {"recorded": int(row[0] or 0), "mine": int(row[1] or 0)}


def run_set_clause(runs_filter: Optional[dict], column: str = "run_id") -> tuple:
    """(SQL, params) keeping only the rows whose `column` is a run of the run set (a root run of the set or one of its
    subagent runs): `(" AND <column> IN (...)", run_set_params(f))`, or `("", {})` when there is no filter. The one
    place a table that carries a run id (tool decisions, attachments, telemetry) joins to a department's or the
    organization's run set (view levels, D4)."""
    if runs_filter is None:
        return "", {}
    return (f" AND {column} IN (SELECT k.run_id FROM cc_runs k WHERE COALESCE(k.parent_run_id, k.run_id) IN ({RUN_SET_SQL}))",
            run_set_params(runs_filter))


class CatalogWriteError(ValueError):
    """A write the catalog refuses (unknown parent, bad name, duplicate); the message is safe to show."""


class ConnectorOwned(CatalogWriteError):
    """A hand write on a catalog a connector mirrors, or on its namespaces, assets or grants (spec M6; answered 409
    `connector_owned`). Only the owning connector itself writes there, until it is deleted."""

    def __init__(self) -> None:
        super().__init__("connector_owned")


def owning_connector(conn: Any, node_id: Any) -> Optional[str]:
    """The id of the connector whose catalog holds `node_id` (a catalog, namespace or asset id), or None. Takes a
    share lock on the connector row, so a concurrent connector delete waits for the caller's transaction."""
    if not isinstance(node_id, str):
        return None
    if node_id.startswith("cat_"):
        cat: Any = node_id
    elif node_id.startswith("ns_"):
        row = conn.execute("SELECT catalog_id FROM cc_namespaces WHERE namespace_id = %s", (node_id,)).fetchone()
        cat = row and row[0]
    elif node_id.startswith("asset_"):
        row = conn.execute("""SELECT n.catalog_id FROM cc_assets a
                              JOIN cc_namespaces n ON n.namespace_id = a.namespace_id WHERE a.asset_id = %s""",
                           (node_id,)).fetchone()
        cat = row and row[0]
    else:
        return None
    if not cat:
        return None
    row = conn.execute("SELECT connector_id FROM cc_connectors WHERE catalog_id = %s FOR SHARE", (cat,)).fetchone()
    return None if row is None else row[0]


def refuse_connector_owned(conn: Any, node_id: Any, connector: Optional[str] = None) -> None:
    """Raise ConnectorOwned when `node_id` is in a connector's catalog and `connector` is not that connector's id."""
    owner = owning_connector(conn, node_id)
    if owner is not None and owner != connector:
        raise ConnectorOwned()


#: The one change to an existing table (C3 R3 MCP gateway, M17): cc_tool_access_decisions.phase also takes `mcp_list`
#: and `mcp_call` (C3 R3), `a2a_card` and `a2a_call` (C3 R4 A2A gateway, AG29), and `execute` (C3 R5 FM31, a tool
#: decision taken when a framework runs the tool). Kept out of CATALOG_SCHEMA_SQL (whose blocks are additive only) and
#: idempotent: the CHECK is dropped and re-added only while its definition lacks `a2a_call` or `execute`, so a current
#: install takes no table lock here.
#: When it does run, DROP/ADD CONSTRAINT take ACCESS EXCLUSIVE on the table until the caller commits (writers of
#: decision rows wait); `lock_timeout` bounds the wait for that lock to 5 s (the migration then fails and the caller
#: rolls back, rather than queueing every writer behind it). The new CHECK is wider than the old one, so it is added
#: NOT VALID and then validated (the validating scan itself runs under SHARE UPDATE EXCLUSIVE, but the ACCESS
#: EXCLUSIVE lock taken by the DROP/ADD is held until commit regardless).
PHASE_MIGRATION_SQL = """
SET LOCAL lock_timeout = '5s';
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'cc_tool_access_decisions'::regclass
                   AND conname = 'cc_tool_access_decisions_phase_check'
                   AND pg_get_constraintdef(oid) LIKE '%a2a_call%'
                   AND pg_get_constraintdef(oid) LIKE '%''execute''%') THEN
        ALTER TABLE cc_tool_access_decisions DROP CONSTRAINT IF EXISTS cc_tool_access_decisions_phase_check;
        ALTER TABLE cc_tool_access_decisions ADD CONSTRAINT cc_tool_access_decisions_phase_check
            CHECK (phase IN ('request', 'reply', 'mcp_list', 'mcp_call', 'a2a_card', 'a2a_call', 'execute')) NOT VALID;
        ALTER TABLE cc_tool_access_decisions VALIDATE CONSTRAINT cc_tool_access_decisions_phase_check;
    END IF;
END $$;
"""


#: Access plan phase B: the workspace role set grows from user|admin to admin|operator|viewer. Additive and idempotent
#: like PHASE_MIGRATION_SQL: the CHECK on `ws_role` (workspace members and group mappings) is replaced only while its
#: definition lacks `viewer`; it still accepts the legacy `user` (an older replica may write it during a rolling deploy;
#: Rust reads `user` as `operator`). Stored `user` rows become `operator`; the column default becomes `operator`.
WS_ROLE_MIGRATION_SQL = """
SET LOCAL lock_timeout = '5s';
DO $$
DECLARE t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY['cc_workspace_members', 'cc_group_mappings'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = t::regclass AND conname = t || '_ws_role_check'
                       AND pg_get_constraintdef(oid) LIKE '%viewer%') THEN
            EXECUTE format('ALTER TABLE %I DROP CONSTRAINT IF EXISTS %I', t, t || '_ws_role_check');
            EXECUTE format('ALTER TABLE %I ADD CONSTRAINT %I CHECK (ws_role IN (''admin'', ''operator'', ''viewer'', ''user'')) NOT VALID',
                           t, t || '_ws_role_check');
            EXECUTE format('ALTER TABLE %I VALIDATE CONSTRAINT %I', t, t || '_ws_role_check');
        END IF;
        EXECUTE format('ALTER TABLE %I ALTER COLUMN ws_role SET DEFAULT ''operator''', t);
        EXECUTE format('UPDATE %I SET ws_role = ''operator'' WHERE ws_role = ''user''', t);
    END LOOP;
END $$;
"""


#: C3 R4 A2A gateway (AG25): the shared single-use store also takes `handoff` (a governed package id imported at the A2A
#: gateway, so a package is imported once across replicas). Kept out of CATALOG_SCHEMA_SQL (additive blocks only) and
#: idempotent like PHASE_MIGRATION_SQL: the CHECK is replaced only while its definition lacks `handoff`; the wider CHECK
#: is added NOT VALID and then validated, with the same 5 s lock timeout.
SINGLE_USE_KIND_SQL = """
SET LOCAL lock_timeout = '5s';
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'cc_single_use'::regclass
                   AND conname = 'cc_single_use_kind_check'
                   AND pg_get_constraintdef(oid) LIKE '%handoff%') THEN
        ALTER TABLE cc_single_use DROP CONSTRAINT IF EXISTS cc_single_use_kind_check;
        ALTER TABLE cc_single_use ADD CONSTRAINT cc_single_use_kind_check
            CHECK (kind IN ('nonce', 'hop', 'handoff')) NOT VALID;
        ALTER TABLE cc_single_use VALIDATE CONSTRAINT cc_single_use_kind_check;
    END IF;
END $$;
"""


#: C3 R3 gateways (G3): at most one `outbound` gateway row per install, a partial unique index on the new cc_gateways
#: table. Kept beside CATALOG_SCHEMA_SQL rather than in its block because the older blocks' schema tests read to the
#: end of that string and allow only `CREATE TABLE` / `CREATE INDEX` there; idempotent, applied by ensure_schema.
GATEWAY_INDEX_SQL = """
SET LOCAL lock_timeout = '5s';
CREATE UNIQUE INDEX IF NOT EXISTS idx_gateways_one_outbound ON cc_gateways(outbound) WHERE outbound;
DO $$
BEGIN
    -- a cc_gateway_costs made before the `outside_cc` class (C3 R3 Task 8 fix round) gets the grown class list
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'cc_gateway_costs'::regclass
                   AND conname = 'cc_gateway_costs_class_check'
                   AND pg_get_constraintdef(oid) LIKE '%outside_cc%') THEN
        ALTER TABLE cc_gateway_costs DROP CONSTRAINT IF EXISTS cc_gateway_costs_class_check;
        ALTER TABLE cc_gateway_costs ADD CONSTRAINT cc_gateway_costs_class_check
            CHECK (class IN ('gateway_cache_hit', 'unpriced', 'model_mismatch', 'token_mismatch', 'price_mismatch',
                             'outside_cc'));
    END IF;
    -- C3 R3 CT25: the workspace's context budgets ({tool: {...}, code, document, table}); NULL = every default.
    -- Guarded so a current install takes no ACCESS EXCLUSIVE lock (ADD COLUMN IF NOT EXISTS locks before it checks).
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_workspace_runtime' AND column_name = 'context_budgets') THEN
        ALTER TABLE cc_workspace_runtime ADD COLUMN context_budgets JSONB;
    END IF;
    -- C3 R4 RA12 / RA15: the workspace's Responses API policy ({server_history, store}); NULL = both allow.
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_workspace_runtime' AND column_name = 'responses_policy') THEN
        ALTER TABLE cc_workspace_runtime ADD COLUMN responses_policy JSONB;
    END IF;
    -- Multi-proxy stored keys: each proxy's console-stored-key state ({mode, readable, reason, families}); NULL = not
    -- published. Guarded (the replicas write this table every tick: no ACCESS EXCLUSIVE lock on a current install).
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_dataplane_replica_state' AND column_name = 'stored_keys') THEN
        ALTER TABLE cc_dataplane_replica_state ADD COLUMN stored_keys JSONB;
    END IF;
    -- OBO token exchange: the credential mode and exchange settings of a gateway server made before them (guarded).
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_mcp_servers' AND column_name = 'credential_mode') THEN
        ALTER TABLE cc_mcp_servers ADD COLUMN credential_mode VARCHAR(8) NOT NULL DEFAULT 'static'
            CHECK (credential_mode IN ('static', 'exchange'));
        ALTER TABLE cc_mcp_servers ADD COLUMN exchange_style VARCHAR(16)
            CHECK (exchange_style IN ('entra_obo', 'rfc8693'));
        ALTER TABLE cc_mcp_servers ADD COLUMN token_endpoint VARCHAR(512);
        ALTER TABLE cc_mcp_servers ADD COLUMN exchange_audience VARCHAR(512);
        ALTER TABLE cc_mcp_servers ADD COLUMN exchange_client_id VARCHAR(255);
        ALTER TABLE cc_mcp_servers ADD COLUMN exchange_secret_ref VARCHAR(512);
        ALTER TABLE cc_mcp_servers ADD COLUMN allow_opaque_token BOOLEAN NOT NULL DEFAULT FALSE;
        ALTER TABLE cc_mcp_servers ADD CONSTRAINT cc_mcp_servers_exchange_check
            CHECK (credential_mode = 'static' OR (exchange_style IS NOT NULL AND token_endpoint IS NOT NULL
                AND exchange_audience IS NOT NULL AND exchange_client_id IS NOT NULL
                AND exchange_secret_ref IS NOT NULL));
    END IF;
END $$;
"""


#: C3 R3 cache recovery (CR22): the checkpoint rows go with their workspace (`ON DELETE CASCADE` to cc_workspaces) and
#: pins / seen rows with their conversation row. Kept beside CATALOG_SCHEMA_SQL because the older blocks' schema tests
#: read to the end of that string and refuse the word DELETE there. Idempotent: each foreign key is added only while
#: missing (new tables only; adding one takes a short lock on cc_workspaces, bounded by `lock_timeout`).
CHECKPOINT_FK_SQL = """
SET LOCAL lock_timeout = '5s';
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'cc_checkpoint_conversations'::regclass
                   AND conname = 'cc_checkpoint_conversations_ws_fk') THEN
        ALTER TABLE cc_checkpoint_conversations ADD CONSTRAINT cc_checkpoint_conversations_ws_fk
            FOREIGN KEY (workspace_id) REFERENCES cc_workspaces(workspace_id) ON DELETE CASCADE;
    END IF;
    -- C3 R4 RA36: the response chain goes with its workspace
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'cc_response_chain'::regclass
                   AND conname = 'cc_response_chain_ws_fk') THEN
        ALTER TABLE cc_response_chain ADD CONSTRAINT cc_response_chain_ws_fk
            FOREIGN KEY (workspace_id) REFERENCES cc_workspaces(workspace_id) ON DELETE CASCADE;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'cc_checkpoint_pins'::regclass
                   AND conname = 'cc_checkpoint_pins_conv_fk') THEN
        ALTER TABLE cc_checkpoint_pins ADD CONSTRAINT cc_checkpoint_pins_conv_fk
            FOREIGN KEY (workspace_id, namespace, scope_id)
            REFERENCES cc_checkpoint_conversations(workspace_id, namespace, scope_id) ON DELETE CASCADE;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'cc_checkpoint_seen'::regclass
                   AND conname = 'cc_checkpoint_seen_conv_fk') THEN
        ALTER TABLE cc_checkpoint_seen ADD CONSTRAINT cc_checkpoint_seen_conv_fk
            FOREIGN KEY (workspace_id, namespace, scope_id)
            REFERENCES cc_checkpoint_conversations(workspace_id, namespace, scope_id) ON DELETE CASCADE;
    END IF;
END $$;
"""


#: C3 R3 scale-out (SO12): the tables whose writes move a snapshot, and the kind each notifies on `cc_snapshot`.
SNAPSHOT_TABLES = {"cc_catalog_meta": "catalog", "cc_rules": "rules", "cc_rule_channels": "rules",
                   "cc_guard_settings": "rules", "cc_guard_stops": "rules", "cc_rule_meta": "rules",
                   "cc_runtime_meta": "runtime", "cc_workspace_runtime": "runtime",
                   "cc_gateways": "gateway", "cc_gateway_keys": "gateway",
                   "cc_mcp_servers": "mcp", "cc_mcp_snapshots": "mcp", "cc_workspace_quotas": "quota",
                   "cc_a2a_agents": "a2a", "cc_a2a_cards": "a2a"}

#: The body of `cc_notify_snapshot()` (SO12), a statement-level AFTER trigger: one `pg_notify('cc_snapshot',
#: '<kind>:<version>')` per write statement, in the writer's transaction (delivered at commit, never on rollback).
#: `catalog` notifies cc_catalog_meta's version; the other kinds have no version column, so they notify the
#: transaction id and store it as cc_rule_meta('snapshot:<kind>') = {"version": txid} for the 1 s version pull. That
#: bump is a write on cc_rule_meta itself: the transaction-local flag `cc.snapshot_bump` keeps it from notifying a
#: second time (any other nested write, e.g. a cascade, still notifies). cc_rule_meta is created by the run schema;
#: without it the bump is skipped.
SNAPSHOT_NOTIFY_BODY = """
DECLARE
    k text := TG_ARGV[0];
    v text;
BEGIN
    IF current_setting('cc.snapshot_bump', true) = 'on' THEN
        RETURN NULL;
    END IF;
    IF k = 'catalog' THEN
        SELECT version::text INTO v FROM cc_catalog_meta WHERE id = 1;
    END IF;
    IF v IS NULL THEN
        v := txid_current()::text;
        IF to_regclass('cc_rule_meta') IS NOT NULL THEN
            PERFORM set_config('cc.snapshot_bump', 'on', true);
            INSERT INTO cc_rule_meta (key, value, updated_at)
                VALUES ('snapshot:' || k, jsonb_build_object('version', txid_current()), NOW())
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW();
            PERFORM set_config('cc.snapshot_bump', 'off', true);
        END IF;
    END IF;
    PERFORM pg_notify('cc_snapshot', k || ':' || v);
    RETURN NULL;
END
"""

#: Kept beside CATALOG_SCHEMA_SQL because the older blocks' schema tests read to the end of that string and refuse
#: the words DROP / UPDATE / DELETE there. Idempotent: a trigger is created only while missing (or replaced when its
#: kind changed), so a current install takes no table lock; `lock_timeout` bounds the wait when it does. Tables that
#: do not exist yet (the run schema's guard tables on a catalog-only database) are skipped and get their trigger on
#: the next ensure_schema after they exist.
SNAPSHOT_TRIGGERS_SQL = """
SET LOCAL lock_timeout = '5s';
DO $$
DECLARE
    t text;
    k text;
    def text;
BEGIN
    FOR t, k IN SELECT * FROM (VALUES %s) AS v(t, k) LOOP
        CONTINUE WHEN to_regclass(t) IS NULL;
        SELECT pg_get_triggerdef(oid) INTO def FROM pg_trigger
            WHERE tgrelid = to_regclass(t) AND tgname = 'cc_notify_snapshot';
        CONTINUE WHEN def IS NOT NULL AND def LIKE '%%cc_notify_snapshot(' || quote_literal(k) || ')';
        IF def IS NOT NULL THEN
            EXECUTE format('DROP TRIGGER cc_notify_snapshot ON %%I', t);
        END IF;
        EXECUTE format('CREATE TRIGGER cc_notify_snapshot AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON %%I '
                       'FOR EACH STATEMENT EXECUTE FUNCTION cc_notify_snapshot(%%L)', t, k);
    END LOOP;
END $$;
""" % ", ".join(f"('{t}', '{k}')" for t, k in SNAPSHOT_TABLES.items())


def ensure_snapshot_notify(conn: Any) -> None:
    """`cc_notify_snapshot()` (replaced only when its body or its security differs: no catalog write on a current
    install) and its triggers on SNAPSHOT_TABLES (SNAPSHOT_TRIGGERS_SQL). The caller commits. SECURITY DEFINER (R3
    RLS part 2): a write by a session under the tenant role (`rls.TENANT_ROLE`, which may only read cc_rule_meta)
    still records and notifies its snapshot bump."""
    from context_compiler import rls
    path = rls.search_path_of(conn.execute("SELECT current_schema()").fetchone()[0])
    row = conn.execute("SELECT prosrc, prosecdef, proconfig FROM pg_proc WHERE proname = 'cc_notify_snapshot' "
                       "AND pronamespace = current_schema()::regnamespace").fetchone()
    if row is None or row[0] != SNAPSHOT_NOTIFY_BODY or row[1] is not True or row[2] != ["search_path=" + path]:
        conn.execute("CREATE OR REPLACE FUNCTION cc_notify_snapshot() RETURNS trigger LANGUAGE plpgsql "
                     f"SECURITY DEFINER SET search_path = {path} AS $fn$" + SNAPSHOT_NOTIFY_BODY + "$fn$")
    conn.execute(SNAPSHOT_TRIGGERS_SQL)


#: The counter bumps (R3 RLS part 2): the only way a session under the tenant role moves these counters, by one.
BUMP_FUNCTIONS = {
    "cc_bump_version": "UPDATE cc_catalog_meta SET version = version + 1 WHERE id = 1 RETURNING version",
    "cc_bump_epoch": "UPDATE cc_auth_meta SET epoch = epoch + 1 WHERE id = 1 RETURNING epoch",
}


def ensure_bump_functions(conn: Any) -> None:
    """BUMP_FUNCTIONS as SECURITY DEFINER SQL functions with a pinned search_path, EXECUTE revoked from PUBLIC (the
    owner keeps it; rls.ensure_roles grants it to cc_tenant). Replaced only when they differ. The caller commits."""
    from context_compiler import rls
    path = rls.search_path_of(conn.execute("SELECT current_schema()").fetchone()[0])
    for name, body in BUMP_FUNCTIONS.items():
        row = conn.execute("SELECT prosrc, prosecdef, proconfig FROM pg_proc WHERE oid = to_regprocedure(%s)",
                           (name + "()",)).fetchone()
        if row is None or row[0] != body or row[1] is not True or row[2] != ["search_path=" + path]:
            conn.execute(f"CREATE OR REPLACE FUNCTION {name}() RETURNS bigint LANGUAGE sql VOLATILE SECURITY DEFINER "
                         f"SET search_path = {path} AS $fn${body}$fn$")
            conn.execute(f"REVOKE ALL ON FUNCTION {name}() FROM PUBLIC")


#: Accountable owners (Admin scope audit, change 2): the person answerable for a service principal, an agent principal and a
#: registry agent. A plain nullable id (no foreign key: Rust decides who may be named, `ownership.assign_decide`); the
#: free-text `cc_agents.owner` stays as the display fallback. Guarded so a current install takes no ACCESS EXCLUSIVE lock.
OWNER_COLUMNS_SQL = """
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_principals' AND column_name = 'owner_principal_id') THEN
        ALTER TABLE cc_principals ADD COLUMN owner_principal_id VARCHAR(255);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()
                   AND table_name = 'cc_agents' AND column_name = 'owner_principal_id') THEN
        ALTER TABLE cc_agents ADD COLUMN owner_principal_id VARCHAR(255);
    END IF;
END $$;
"""

#: The one-time owner backfill (own marker; owner-run like the governance migration, NOT part of ensure_schema): a registry
#: agent whose free-text owner equals exactly one active user's id or display name gets that user's id; the rest stay
#: null and the pages say Unowned (or show the old text).
OWNERS_MIGRATION = "owners_o1"


def apply_owner_migration(conn: Any) -> int:
    """Backfill `cc_agents.owner_principal_id` from the free-text owner once, in the caller's transaction (the caller
    commits). Returns the number of agents assigned (0 when the marker was already there). Apply ensure_schema first."""
    import json
    from context_compiler import _core
    row = conn.execute("INSERT INTO cc_schema_migrations (name) VALUES (%s) ON CONFLICT (name) DO NOTHING RETURNING name",
                       (OWNERS_MIGRATION,)).fetchone()
    if row is None:
        return 0
    agents = conn.execute("SELECT workspace_id, name, owner FROM cc_agents WHERE owner_principal_id IS NULL "
                          "AND owner IS NOT NULL").fetchall()
    people = [{"id": i, "display_name": n} for i, n in conn.execute(
        "SELECT principal_id, display_name FROM cc_principals WHERE kind = 'user' AND status = 'active'").fetchall()]
    plan = json.loads(_core.ownership_json("backfill", json.dumps(
        {"rows": [{"key": [w, n], "owner": o} for w, n, o in agents], "principals": people})))
    for a in plan.get("assignments", []):
        w, n = a["key"]
        conn.execute("UPDATE cc_agents SET owner_principal_id = %s WHERE workspace_id = %s AND name = %s",
                     (a["owner_principal_id"], w, n))
    return len(plan.get("assignments", []))


def ensure_schema(conn: Any) -> None:
    """Apply CATALOG_SCHEMA_SQL, GATEWAY_INDEX_SQL, PHASE_MIGRATION_SQL, SINGLE_USE_KIND_SQL, CHECKPOINT_FK_SQL, the
    counter bumps (ensure_bump_functions) and the snapshot notification triggers (ensure_snapshot_notify), all
    idempotent. The caller commits."""
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    conn.execute(CATALOG_SCHEMA_SQL)
    from context_compiler.application_store import SCHEMA as APPLICATION_SCHEMA
    conn.execute(APPLICATION_SCHEMA)
    from context_compiler.dashboard_store import SCHEMA as DASHBOARD_SCHEMA
    conn.execute(DASHBOARD_SCHEMA)  # widget dashboards (workspace-scoped, after cc_workspaces)
    from context_compiler.use_list_store import SCHEMA as USE_LIST_SCHEMA
    conn.execute(USE_LIST_SCHEMA)
    from context_compiler.department_store import ensure_schema as ensure_departments
    ensure_departments(conn)
    from context_compiler.delegation_store import ensure_schema as ensure_delegations
    ensure_delegations(conn)  # delegated administration (D-E1): after departments and applications (its FKs)
    from context_compiler.sample_org import ensure_schema as ensure_sample_org
    ensure_sample_org(conn)  # the sample organization's registry of its own rows (exact removal)
    from context_compiler.identity_sync_store import ensure_schema as ensure_identity_sync
    ensure_identity_sync(conn)  # automatic identity (directory sync): after organizations and principals (its FKs)
    from context_compiler.custom_role_store import ensure_schema as ensure_custom_roles
    ensure_custom_roles(conn)  # custom roles and their assignments (access plan C): after principals (its FK)
    from context_compiler.access_review_store import ensure_schema as ensure_access_reviews
    ensure_access_reviews(conn)  # access review campaigns and their items (access plan E): after organizations (its FK)
    from context_compiler.alert_jobs import ensure_schema as ensure_alert_jobs
    ensure_alert_jobs(conn)  # stored alert states and their outbox (alert_jobs)
    from context_compiler.capmesh_sync import SCHEMA as CAPMESH_SCHEMA  # after departments (organization FKs)
    conn.execute(CAPMESH_SCHEMA)
    from context_compiler.agent_presence import SCHEMA as AGENT_PRESENCE_SCHEMA
    conn.execute(AGENT_PRESENCE_SCHEMA)
    from context_compiler.embedded_content import SCHEMA_SQL as EMBEDDED_CONTENT_SCHEMA
    conn.execute(EMBEDDED_CONTENT_SCHEMA)  # opt-in embedded content: the link to cc_content (workspace-scoped)
    conn.execute(GATEWAY_INDEX_SQL)
    conn.execute(OWNER_COLUMNS_SQL)  # owner_principal_id on cc_principals and cc_agents (after the application schema)
    conn.execute(PHASE_MIGRATION_SQL)
    conn.execute(SINGLE_USE_KIND_SQL)
    conn.execute(WS_ROLE_MIGRATION_SQL)
    conn.execute(CHECKPOINT_FK_SQL)
    # capgov G2: the (empty) bindings table exists on every install so the RLS role setup can grant SELECT on it;
    # nothing reads it until the `capgov_g2_bindings` marker is set by the owner-run apply_governance_migration
    conn.execute(GOVERNANCE_G2_SQL)
    from context_compiler.policy_store import SCHEMA as POLICY_SCHEMA
    conn.execute(POLICY_SCHEMA)  # policy locks and exceptions (Context catalog Policy tab)
    from context_compiler.prompt_registry import SCHEMA as PROMPT_SCHEMA
    conn.execute(PROMPT_SCHEMA)  # prompt registry: state per prompt asset and its append-only events (after cc_assets)
    ensure_bump_functions(conn)
    ensure_snapshot_notify(conn)


#: Capability governance G1 (plan 2026-11-08-capability-governance.md, spec 6.5): every asset gets a governance status
#: and an environment label; principals and workspace tokens (credentials) get the caller's environment. Existing
#: assets are backfilled `legacy_allowed` (never `approved`: no fake reviewer approvals); assets made afterwards default
#: to `pending`. Every environment column starts NULL (asset: unset; caller: unknown). Run once by
#: apply_governance_migration under its own marker; NOT part of ensure_schema (deploy-gated: the owner runs it).
GOVERNANCE_MIGRATION = "capgov_g1_rollout"
#: The caller environment labels (cc_catalog::governance::ENVIRONMENTS); assets may also carry '*'.
GOVERNANCE_LABELS = ("dev", "staging", "prod")
GOVERNANCE_MIGRATION_SQL = """
SET LOCAL lock_timeout = '5s';
ALTER TABLE cc_assets ADD COLUMN IF NOT EXISTS governance_status VARCHAR(16);
ALTER TABLE cc_assets ADD COLUMN IF NOT EXISTS environment VARCHAR(16);
UPDATE cc_assets SET governance_status = 'legacy_allowed' WHERE governance_status IS NULL;
ALTER TABLE cc_assets ALTER COLUMN governance_status SET DEFAULT 'pending';
ALTER TABLE cc_assets ALTER COLUMN governance_status SET NOT NULL;
ALTER TABLE cc_principals ADD COLUMN IF NOT EXISTS environment VARCHAR(16);
ALTER TABLE cc_workspace_tokens ADD COLUMN IF NOT EXISTS environment VARCHAR(16);
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'cc_assets_governance_status_check') THEN
        ALTER TABLE cc_assets ADD CONSTRAINT cc_assets_governance_status_check
            CHECK (governance_status IN ('pending', 'approved', 'quarantined', 'legacy_allowed'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'cc_assets_environment_check') THEN
        ALTER TABLE cc_assets ADD CONSTRAINT cc_assets_environment_check
            CHECK (environment IN ('dev', 'staging', 'prod', '*'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'cc_principals_environment_check') THEN
        ALTER TABLE cc_principals ADD CONSTRAINT cc_principals_environment_check
            CHECK (environment IN ('dev', 'staging', 'prod'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'cc_workspace_tokens_environment_check') THEN
        ALTER TABLE cc_workspace_tokens ADD CONSTRAINT cc_workspace_tokens_environment_check
            CHECK (environment IN ('dev', 'staging', 'prod'));
    END IF;
END $$;
"""


#: G1 wiring, step 2 (own marker, so an install that already ran step 1 still gets it): cc_tool_access_decisions.outcome
#: also takes `would_deny` (observe-mode records). Widened NOT VALID then validated, 5 s lock timeout, like
#: PHASE_MIGRATION_SQL.
GOVERNANCE_OBSERVE_MIGRATION = "capgov_g1_observe"
GOVERNANCE_OBSERVE_SQL = """
SET LOCAL lock_timeout = '5s';
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'cc_tool_access_decisions'::regclass
                   AND conname = 'cc_tool_access_decisions_outcome_check'
                   AND pg_get_constraintdef(oid) LIKE '%would_deny%') THEN
        ALTER TABLE cc_tool_access_decisions DROP CONSTRAINT IF EXISTS cc_tool_access_decisions_outcome_check;
        ALTER TABLE cc_tool_access_decisions ADD CONSTRAINT cc_tool_access_decisions_outcome_check
            CHECK (outcome IN ('withheld', 'refused', 'would_deny')) NOT VALID;
        ALTER TABLE cc_tool_access_decisions VALIDATE CONSTRAINT cc_tool_access_decisions_outcome_check;
    END IF;
END $$;
"""


#: Capability governance E1: owner, risk class (NULL = unknown, treated as high), discovery visibility on cc_assets, and
#: the audit table every governance edit writes before it changes the asset. Own marker; owner-run (deploy-gated).
GOVERNANCE_E1_MIGRATION = "capgov_e1_metadata"
GOVERNANCE_E1_SQL = """
SET LOCAL lock_timeout = '5s';
ALTER TABLE cc_assets ADD COLUMN IF NOT EXISTS owner VARCHAR(255);
ALTER TABLE cc_assets ADD COLUMN IF NOT EXISTS risk_class VARCHAR(8);
ALTER TABLE cc_assets ADD COLUMN IF NOT EXISTS visibility VARCHAR(8) NOT NULL DEFAULT 'listed';
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'cc_assets_risk_class_check') THEN
        ALTER TABLE cc_assets ADD CONSTRAINT cc_assets_risk_class_check CHECK (risk_class IN ('low', 'medium', 'high'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'cc_assets_visibility_check') THEN
        ALTER TABLE cc_assets ADD CONSTRAINT cc_assets_visibility_check CHECK (visibility IN ('listed', 'hidden'));
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS cc_asset_governance_events (
    id         BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    asset_id   VARCHAR(48) NOT NULL,
    actor      VARCHAR(255) NOT NULL,
    field      VARCHAR(24) NOT NULL,
    old_value  VARCHAR(255),
    new_value  VARCHAR(255),
    reason     VARCHAR(200) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_asset_gov_events_asset ON cc_asset_governance_events(asset_id, created_at DESC);
"""

#: The columns an E1 edit may change (Rust `Change.field` values), and nothing else.
GOVERNANCE_FIELDS = ("governance_status", "environment", "risk_class", "visibility", "owner")


def governance_e1_ready(conn: Any) -> bool:
    """Whether the G1 and E1 migrations ran (the E1 columns and audit table exist). The marker table is install-wide (the
    tenant role has no grant on it), so it is read as the login role, like the shared snapshot rebuild."""
    from context_compiler import rls
    with rls.unscoped(conn):
        row = conn.execute("SELECT count(*) FROM cc_schema_migrations WHERE name = ANY(%s)",
                           ([GOVERNANCE_MIGRATION, GOVERNANCE_E1_MIGRATION],)).fetchone()
    return row is not None and int(row[0]) == 2


def asset_governance(conn: Any, asset_id: str, *, lock: bool = False) -> Optional[dict]:
    """`{status, environment, risk_class, visibility, owner}` of one asset (Rust `AssetMeta`), or None. Needs E1."""
    row = conn.execute("SELECT governance_status, environment, risk_class, visibility, owner FROM cc_assets "
                       "WHERE asset_id = %s" + (" FOR UPDATE" if lock else ""), (asset_id,)).fetchone()
    if row is None:
        return None
    s, e, r, v, o = row
    return {"status": s, "environment": e, "risk_class": r, "visibility": v, "owner": o}


def hidden_assets(conn: Any, asset_ids: list) -> set:
    """The ids among `asset_ids` whose visibility is `hidden`; empty before the E1 migration (all listed)."""
    if not asset_ids or not governance_e1_ready(conn):
        return set()
    rows = conn.execute("SELECT asset_id FROM cc_assets WHERE asset_id = ANY(%s) AND visibility = 'hidden'",
                        (list(asset_ids),)).fetchall()
    return {r[0] for r in rows}


class GovernanceEditRefused(CatalogWriteError):
    """Rust refused the edit; the message is its stable reason code."""


def edit_asset_governance(conn: Any, asset_id: str, change: dict, actor: str) -> list:
    """Apply one governance edit in the caller's transaction (the caller commits): lock the row, ask Rust which
    changes the edit makes (`governance.edit`), write one audit row per change FIRST, then update the asset and bump
    the catalog version (so every policy snapshot rebuilds). Returns the changes. Raises GovernanceEditRefused with
    Rust's reason (`reason_required`, `status_not_settable`, `invalid_environment`, `invalid_owner`, `unchanged`,
    `governance_not_migrated`, `no_such_asset`)."""
    from context_compiler import governance
    if not governance_e1_ready(conn):
        raise GovernanceEditRefused("governance_not_migrated")
    cur = asset_governance(conn, asset_id, lock=True)
    if cur is None:
        raise GovernanceEditRefused("no_such_asset")
    out = governance.edit(cur, change)
    if out.get("allowed") is not True:
        raise GovernanceEditRefused(str(out.get("reason") or "engine_error"))
    changes = [c for c in out.get("changes") or () if c.get("field") in GOVERNANCE_FIELDS]
    from context_compiler import policy_store
    try:  # a locked setting may not change here unless an approved exception covers it (Rust lock_check)
        policy_store.enforce_edit(conn, asset_id, [c["field"] for c in changes])
    except policy_store.PolicyRefused as e:
        raise GovernanceEditRefused(e.code) from None
    reason = str(change.get("reason") or "").strip()[:200]
    for c in changes:
        conn.execute("INSERT INTO cc_asset_governance_events (asset_id, actor, field, old_value, new_value, reason) "
                     "VALUES (%s, %s, %s, %s, %s, %s)", (asset_id, str(actor)[:255], c["field"], c.get("old"),
                                                         c.get("new"), reason))
    for c in changes:  # field names come from the fixed GOVERNANCE_FIELDS list, never from the request
        conn.execute(f"UPDATE cc_assets SET {c['field']} = %s WHERE asset_id = %s", (c.get("new"), asset_id))
    _bump(conn)
    return changes


def withhold_shadow(conn: Any, namespace_id: str, kind: str, name: str, actor: str, reason: str) -> str:
    """Withhold one unregistered tool or MCP server by name: register it in `namespace_id` and quarantine it in the same
    transaction (so the gate refuses it; the registry shows it as withheld). Returns the asset id. The caller commits.
    Raises CatalogWriteError (a bad name, a duplicate) or GovernanceEditRefused (the governance migration has not run)."""
    from context_compiler import rls
    aid = add_asset(conn, namespace_id, kind, name, "Withheld from traffic the proxy saw", actor)
    with rls.unscoped(conn):  # the governance audit table is written as the login role (the admin gate and Rust's manage check came first)
        edit_asset_governance(conn, aid, {"status": "quarantined", "reason": reason or "Withheld: unregistered name seen in traffic"}, actor)
    return aid


def unwithhold(conn: Any, asset_id: str, actor: str) -> bool:
    """Release a withheld name back to shadow: delete a quarantined tool / MCP server registration (Rust decided it may be).
    False when there is no such asset. The caller commits."""
    from context_compiler import tool_access_store
    return tool_access_store.unregister_tool(conn, asset_id, actor)


def retire_agent_asset(conn: Any, asset_id: str, actor: str) -> bool:
    """Retire a registered agent: delete its `agent` asset and the grants on it, and bump the catalog version. False when
    there is no such agent asset. Re-registering it is the way back; the audit row records who retired it. The caller commits."""
    del actor  # recorded by the caller's audit row
    refuse_connector_owned(conn, asset_id)
    row = conn.execute("DELETE FROM cc_assets WHERE asset_id = %s AND kind = 'agent' RETURNING asset_id", (asset_id,)).fetchone()
    if row is None:
        return False
    conn.execute("DELETE FROM cc_catalog_grants WHERE scope_id = %s", (asset_id,))
    _bump(conn)
    return True


#: Capability governance G2: which registration a duplicated tool / MCP server name resolves to. Key `<kind>:<name>`.
GOVERNANCE_G2_MIGRATION = "capgov_g2_bindings"
GOVERNANCE_G2_SQL = """
SET LOCAL lock_timeout = '5s';
CREATE TABLE IF NOT EXISTS cc_tool_bindings (
    binding_key VARCHAR(160) PRIMARY KEY,
    asset_id    VARCHAR(48) NOT NULL,
    bound_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    bound_by    VARCHAR(255) NOT NULL
);
"""


def _g2_ready(conn: Any) -> bool:
    row = conn.execute("SELECT 1 FROM cc_schema_migrations WHERE name = %s", (GOVERNANCE_G2_MIGRATION,)).fetchone()
    return row is not None


def read_bindings(conn: Any) -> dict:
    """`{binding_key: asset_id}`; {} before the G2 migration (every duplicated name is then ambiguous)."""
    if not _g2_ready(conn):
        return {}
    return dict(conn.execute("SELECT binding_key, asset_id FROM cc_tool_bindings").fetchall())


def bind_tool(conn: Any, kind: Any, name: Any, asset_id: Any, reason: Any, actor: str) -> dict:
    """Bind a duplicated tool / MCP server name to one of its registrations, in the caller's transaction: Rust
    validates (`governance.bind`), the audit row is written first (cc_asset_governance_events, field `binding`), then
    the binding, then the catalog version moves. Raises GovernanceEditRefused (`governance_not_migrated`,
    `invalid_kind`, `not_ambiguous`, `not_a_candidate`, `reason_required`)."""
    from context_compiler import governance
    if not governance_e1_ready(conn) or not _g2_ready(conn):
        raise GovernanceEditRefused("governance_not_migrated")
    if not isinstance(name, str) or not isinstance(asset_id, str) or not isinstance(kind, str):
        raise GovernanceEditRefused("invalid_body")
    # single-org installs only: a binding is install-wide, so with more than one organization it could disable
    # another org's registration; refused before any lookup (no existence confirmation across orgs)
    orgs = conn.execute("SELECT count(*) FROM cc_organizations").fetchone()
    if orgs is None or int(orgs[0]) != 1:
        raise GovernanceEditRefused("multi_org_not_supported")
    if kind not in ("tool", "mcp_server"):
        raise GovernanceEditRefused("invalid_kind")
    cands = [r[0] for r in conn.execute("SELECT asset_id FROM cc_assets WHERE kind = %s AND name = %s "
                                        "ORDER BY asset_id FOR UPDATE", (kind, name)).fetchall()]
    out = governance.bind(cands, asset_id, reason if isinstance(reason, str) else "")
    if out.get("allowed") is not True:
        raise GovernanceEditRefused(str(out.get("reason") or "engine_error"))
    key = f"{kind}:{name}"
    old = conn.execute("SELECT asset_id FROM cc_tool_bindings WHERE binding_key = %s", (key,)).fetchone()
    old = old[0] if old else None
    if old == asset_id:
        raise GovernanceEditRefused("unchanged")
    conn.execute("INSERT INTO cc_asset_governance_events (asset_id, actor, field, old_value, new_value, reason) "
                 "VALUES (%s, %s, 'binding', %s, %s, %s)", (asset_id, str(actor)[:255], old, key[:255],
                                                            reason.strip()[:200]))
    conn.execute("""INSERT INTO cc_tool_bindings (binding_key, asset_id, bound_by) VALUES (%s, %s, %s)
                    ON CONFLICT (binding_key) DO UPDATE SET asset_id = EXCLUDED.asset_id, bound_at = NOW(),
                    bound_by = EXCLUDED.bound_by""", (key, asset_id, str(actor)[:255]))
    _bump(conn)
    return {"binding_key": key, "asset_id": asset_id, "previous": old, "candidates": cands}


def apply_governance_migration(conn: Any) -> bool:
    """Run GOVERNANCE_MIGRATION_SQL and GOVERNANCE_OBSERVE_SQL, each once under its own marker, in the caller's
    transaction (the caller commits). True when either ran, False when both markers were already there (nothing
    changes). Apply ensure_schema first."""
    ran = False
    for marker, sql in ((GOVERNANCE_MIGRATION, GOVERNANCE_MIGRATION_SQL),
                        (GOVERNANCE_OBSERVE_MIGRATION, GOVERNANCE_OBSERVE_SQL),
                        (GOVERNANCE_E1_MIGRATION, GOVERNANCE_E1_SQL),
                        (GOVERNANCE_G2_MIGRATION, GOVERNANCE_G2_SQL)):
        row = conn.execute("INSERT INTO cc_schema_migrations (name) VALUES (%s) ON CONFLICT (name) DO NOTHING "
                           "RETURNING name", (marker,)).fetchone()
        if row is not None:
            conn.execute(sql)
            ran = True
    return ran


def read_governance(conn: Any, mode: str) -> Optional[dict]:
    """The governance table for a policy snapshot (`cc_catalog::governance::GovTable` JSON) in the caller's
    transaction, or None when the G1 migration (both markers) has not run: the gates then decide exactly as before
    G1. Assets: every asset's status and environment; callers: the non-NULL labels of principals and of credentials
    that are not revoked."""
    have = conn.execute("SELECT count(*) FROM cc_schema_migrations WHERE name = ANY(%s)",
                        ([GOVERNANCE_MIGRATION, GOVERNANCE_OBSERVE_MIGRATION],)).fetchone()
    if have is None or int(have[0]) != 2:
        return None
    # labels outside the vocabulary are left out here (asset: unset, caller: unknown); the core refuses them too
    labels = list(GOVERNANCE_LABELS)
    assets = [{"id": a, "status": s, "environment": e if e in labels or e == "*" else None}
              for a, s, e in conn.execute(
                  "SELECT asset_id, governance_status, environment FROM cc_assets ORDER BY asset_id").fetchall()]
    principals = dict(conn.execute("SELECT principal_id, environment FROM cc_principals "
                                   "WHERE environment = ANY(%s)", (labels,)).fetchall())
    credentials = dict(conn.execute("SELECT token_id, environment FROM cc_workspace_tokens "
                                    "WHERE environment = ANY(%s) AND revoked_at IS NULL", (labels,)).fetchall())
    return {"mode": mode, "assets": assets, "principals": principals, "credentials": credentials,
            "bindings": read_bindings(conn)}


def apply_r2_migration(conn: Any, users: list) -> bool:
    """The one-time migration of spec 4.4 in the caller's transaction (the caller commits): when the
    `c3_r2s1_seed` marker is new, create `ws_default`, bind it to every existing catalog, mirror `users`
    (`[(username, role, active)]` from the dashboard user store) and make each a member of `ws_default`. True when it
    ran, False when it had already run (then nothing changes). Apply CATALOG_SCHEMA_SQL first."""
    from context_compiler import workspace_store
    ran = conn.execute("INSERT INTO cc_schema_migrations (name) VALUES (%s) ON CONFLICT (name) DO NOTHING "
                       "RETURNING name", (R2_MIGRATION,)).fetchone()
    if ran is None:
        return False
    conn.execute(R2_MIGRATION_SQL)
    names = workspace_store.mirror_users(conn, users)
    conn.execute("""INSERT INTO cc_workspace_members (workspace_id, principal_id, ws_role, added_by)
                    SELECT 'ws_default', principal_id, 'operator', 'system' FROM cc_principals
                    WHERE kind = 'user' AND principal_id = ANY(%s)
                    ON CONFLICT (workspace_id, principal_id) DO NOTHING""", (names,))
    return True


def new_id(kind: str) -> str:
    """A fresh immutable id: `cat_<16 hex>`, `ns_<16 hex>` or `asset_<16 hex>` (assets are not hierarchy nodes)."""
    prefix = {"catalog": "cat_", "namespace": "ns_", "asset": "asset_"}[kind]
    return prefix + secrets.token_hex(8)


def read_nodes(conn: Any) -> tuple[int, list]:
    """(version, nodes) for a snapshot: every organization, catalog and namespace as `{"id", "parent", "name"}`."""
    version = conn.execute("SELECT version FROM cc_catalog_meta WHERE id = 1").fetchone()
    rows = conn.execute("""SELECT org_id, NULL, name FROM cc_organizations
                           UNION ALL SELECT catalog_id, org_id, name FROM cc_catalogs
                           UNION ALL SELECT namespace_id, catalog_id, name FROM cc_namespaces""").fetchall()
    return int(version[0]) if version else 0, [{"id": i, "parent": p, "name": n} for i, p, n in rows]


def read_assets(conn: Any, nodes: list) -> list:
    """The snapshot's assets part (contract 5): every asset `{"id", "namespace"}` whose namespace is among `nodes`
    (read_nodes' rows). An asset whose namespace a concurrent write added after `nodes` were read is left out: an
    asset the snapshot does not know is denied (`unknown_scope`), never decided on its namespace's grants. A row whose id is not an ASSET_ID is dropped, so one malformed
    row cannot make the core reject (and deny) the whole catalog."""
    known = {n["id"] for n in nodes}
    rows = conn.execute("SELECT asset_id, namespace_id FROM cc_assets ORDER BY asset_id").fetchall()
    return [{"id": a, "namespace": ns} for a, ns in rows if ns in known and ASSET_ID.match(a)]


def asset_namespace(conn: Any, asset_id: Any) -> Optional[str]:
    """The namespace of an asset, or None (also for an id that does not match ASSET_ID: no query is sent)."""
    if not isinstance(asset_id, str) or not ASSET_ID.match(asset_id):
        return None
    row = conn.execute("SELECT namespace_id FROM cc_assets WHERE asset_id = %s", (asset_id,)).fetchone()
    return None if row is None else row[0]


def assets_namespaces(conn: Any, asset_ids: Any) -> dict:
    """`{asset_id: namespace_id}` for those of `asset_ids` that are assets (well-formed ids only)."""
    ids = [a for a in dict.fromkeys(asset_ids) if isinstance(a, str) and ASSET_ID.match(a)]
    if not ids:
        return {}
    return dict(conn.execute("SELECT asset_id, namespace_id FROM cc_assets WHERE asset_id = ANY(%s)",
                             (ids,)).fetchall())


def hierarchy_version(conn: Any) -> int:
    row = conn.execute("SELECT version FROM cc_catalog_meta WHERE id = 1").fetchone()
    return int(row[0]) if row else 0


def grants_for(conn: Any, sub: str) -> list:
    """The principal's grants `[{"scope", "privilege"}]`."""
    rows = conn.execute("SELECT scope_id, privilege FROM cc_catalog_grants WHERE principal = %s ORDER BY scope_id",
                        (sub,)).fetchall()
    return [{"scope": s, "privilege": p} for s, p in rows]


def namespace_of_run(conn: Any, run_id: str) -> str:
    row = conn.execute(RUN_NAMESPACE_SQL, {"id": run_id}).fetchone()
    return row[0] if row else catalog.NS_UNASSIGNED


def workspace_of_run(conn: Any, run_id: str) -> str:
    """The run's workspace (RUN_WORKSPACE_SQL); ws_default for a run with no attributed ancestor, or no such run."""
    row = conn.execute(RUN_WORKSPACE_SQL, {"id": run_id}).fetchone()
    return row[0] if row else "ws_default"


def _bump(conn: Any) -> None:
    conn.execute("SELECT cc_bump_version()")  # BUMP_FUNCTIONS: also under the tenant role


def _name(name: Any) -> str:
    if not isinstance(name, str) or not NAME_RE.match(name) or not name.strip():
        raise CatalogWriteError("name must be 1-128 printable characters")
    return name.strip()


def create_catalog(conn: Any, name: str, actor: str, org_id: str = catalog.ORG_DEFAULT, *,
                   catalog_id: Optional[str] = None, bump: bool = True) -> str:
    """Create a catalog. `catalog_id` (a connector's `cat_src_<id>`) replaces the generated id; `bump=False` leaves the
    version bump to a caller that makes many writes and bumps once."""
    import psycopg
    cid = catalog_id or new_id("catalog")
    try:
        conn.execute("INSERT INTO cc_catalogs (catalog_id, org_id, name, created_by) VALUES (%s, %s, %s, %s)",
                     (cid, org_id, _name(name), actor))
    except psycopg.errors.UniqueViolation:
        raise CatalogWriteError("a catalog with this name exists") from None
    except psycopg.errors.ForeignKeyViolation:
        raise CatalogWriteError("unknown organization") from None
    except psycopg.errors.InsufficientPrivilege as e:  # the tenant policy: a parent outside the caller's org
        if not scope_refused(e):
            raise
        raise CatalogWriteError("unknown organization") from None
    if bump:
        _bump(conn)
    return cid


def create_namespace(conn: Any, catalog_id: str, name: str, actor: str, *, bump: bool = True,
                     connector: Optional[str] = None) -> str:
    """Create a namespace. In a connector's catalog only that connector may (`connector` = its id)."""
    import psycopg
    refuse_connector_owned(conn, catalog_id, connector)
    nid = new_id("namespace")
    try:
        conn.execute("INSERT INTO cc_namespaces (namespace_id, catalog_id, name, created_by) VALUES (%s, %s, %s, %s)",
                     (nid, catalog_id, _name(name), actor))
    except psycopg.errors.UniqueViolation:
        raise CatalogWriteError("a namespace with this name exists in the catalog") from None
    except psycopg.errors.ForeignKeyViolation:
        raise CatalogWriteError("unknown catalog") from None
    except psycopg.errors.InsufficientPrivilege as e:  # the tenant policy: a parent outside the caller's org
        if not scope_refused(e):
            raise
        raise CatalogWriteError("unknown catalog") from None
    if bump:
        _bump(conn)
    return nid


def rename(conn: Any, node_id: str, name: str, *, connector: Optional[str] = None) -> bool:
    """Rename a node (its id never changes). False when no such node. A connector's catalog and namespaces only by
    that connector (`connector` = its id)."""
    kind = {"org_": ("cc_organizations", "org_id"), "cat_": ("cc_catalogs", "catalog_id"),
            "ns_": ("cc_namespaces", "namespace_id")}
    hit = next((v for p, v in kind.items() if node_id.startswith(p)), None)
    if hit is None:
        return False
    refuse_connector_owned(conn, node_id, connector)
    import psycopg
    try:
        n = conn.execute(f"UPDATE {hit[0]} SET name = %s WHERE {hit[1]} = %s", (_name(name), node_id)).rowcount
    except psycopg.errors.UniqueViolation:
        raise CatalogWriteError("a sibling with this name exists") from None
    if n:
        _bump(conn)
    return bool(n)


#: Nodes the install itself relies on (default and legacy homes of every run): never deleted.
SYSTEM_NODES = frozenset({"ns_default", "ns_unassigned", "cat_default", "cat_legacy"})


def node_created(conn: Any, node_id: str) -> Optional[dict]:
    """Who created a catalog or namespace and when: `{"by", "at"}`; None for the organization or an unknown id."""
    table = {"cat_": ("cc_catalogs", "catalog_id"), "ns_": ("cc_namespaces", "namespace_id")}
    hit = next((v for p, v in table.items() if node_id.startswith(p)), None)
    if hit is None:
        return None
    row = conn.execute(f"SELECT created_by, created_at FROM {hit[0]} WHERE {hit[1]} = %s", (node_id,)).fetchone()
    return None if row is None else {"by": row[0], "at": row[1].isoformat()}


def node_usage(conn: Any, node_id: str) -> Optional[dict]:
    """What a catalog or namespace still holds: `{"kind", "name", "counts"}` with counts of runs, assets, grants, child
    namespaces and bindings (workspace / project / connector bindings of a catalog, workspaces whose runs home is the
    namespace). The node row is locked. None for no such node (or another kind of id)."""
    def one(sql: str) -> int:
        return conn.execute(sql, {"i": node_id}).fetchone()[0]

    if node_id.startswith("ns_"):
        row = conn.execute("SELECT name FROM cc_namespaces WHERE namespace_id = %s FOR UPDATE", (node_id,)).fetchone()
        if row is None:
            return None
        return {"kind": "namespace", "name": row[0], "counts": {
            "runs": one("SELECT COUNT(*) FROM cc_run_namespaces WHERE namespace_id = %(i)s"),
            "assets": one("SELECT COUNT(*) FROM cc_assets WHERE namespace_id = %(i)s"),
            "grants": one("SELECT COUNT(*) FROM cc_catalog_grants WHERE scope_id = %(i)s"),
            "child_namespaces": 0,
            "bindings": one("SELECT COUNT(*) FROM cc_workspaces WHERE runs_schema_id = %(i)s")}}
    if node_id.startswith("cat_"):
        row = conn.execute("SELECT name FROM cc_catalogs WHERE catalog_id = %s FOR UPDATE", (node_id,)).fetchone()
        if row is None:
            return None
        return {"kind": "catalog", "name": row[0], "counts": {
            "runs": 0, "assets": 0,
            "grants": one("SELECT COUNT(*) FROM cc_catalog_grants WHERE scope_id = %(i)s"),
            "child_namespaces": one("SELECT COUNT(*) FROM cc_namespaces WHERE catalog_id = %(i)s"),
            "bindings": one("SELECT (SELECT COUNT(*) FROM cc_workspace_bindings WHERE catalog_id = %(i)s)"
                            " + (SELECT COUNT(*) FROM cc_project_bindings WHERE catalog_id = %(i)s)"
                            " + (SELECT COUNT(*) FROM cc_connectors WHERE catalog_id = %(i)s)")}}
    return None


def delete_node(conn: Any, node_id: str, confirm: Any, actor: str) -> dict:
    """Delete an empty catalog or namespace. Answers `{"deleted": id, "kind", "name"}` or `{"refused": code, ...}`:
    `not_found`, `system_node` (the default and legacy homes), `confirm_mismatch` (`confirm` must be the exact name),
    `not_empty` (with `counts`). A namespace's budget goes with it; a connector's catalog is refused (ConnectorOwned).
    The node row stays locked, so a run assigned meanwhile waits for the outcome."""
    if node_id in SYSTEM_NODES:
        return {"refused": "system_node"}
    refuse_connector_owned(conn, node_id)
    use = node_usage(conn, node_id)
    if use is None:
        return {"refused": "not_found"}
    if not isinstance(confirm, str) or confirm != use["name"]:
        return {"refused": "confirm_mismatch"}
    if any(use["counts"].values()):
        return {"refused": "not_empty", "counts": use["counts"]}
    if use["kind"] == "namespace":
        conn.execute("DELETE FROM cc_namespace_budgets WHERE namespace_id = %s", (node_id,))
        conn.execute("DELETE FROM cc_namespaces WHERE namespace_id = %s", (node_id,))
    else:
        conn.execute("DELETE FROM cc_catalogs WHERE catalog_id = %s", (node_id,))
    _bump(conn)
    return {"deleted": node_id, "kind": use["kind"], "name": use["name"]}


def set_grant(conn: Any, principal: str, scope_id: str, privilege: str, actor: str) -> bool:
    """Grant (or replace) a privilege; bumps the version. When it lowers an existing grant it also withdraws access
    (epoch bump + NOTIFY cc_auth, slice 2 spec 6.4). True when the write withdrew. `scope_id` is a node or (contract 5)
    an asset, which must exist (else CatalogWriteError "unknown asset"; it is share-locked until the write commits).
    Refused (ConnectorOwned) on a node or asset of a connector's catalog: its grants are the connector's mirror."""
    if privilege not in catalog.PRIVILEGES:
        raise CatalogWriteError("privilege must be one of: " + ", ".join(catalog.PRIVILEGES))
    refuse_connector_owned(conn, scope_id)
    if isinstance(scope_id, str) and scope_id.startswith("asset_") and (not ASSET_ID.match(scope_id) or conn.execute(
            "SELECT 1 FROM cc_assets WHERE asset_id = %s FOR SHARE", (scope_id,)).fetchone() is None):
        raise CatalogWriteError("unknown asset")
    row = conn.execute("""SELECT privilege FROM cc_catalog_grants WHERE principal = %s AND scope_id = %s
                          FOR UPDATE""", (principal, scope_id)).fetchone()
    conn.execute("""INSERT INTO cc_catalog_grants (principal, scope_id, privilege, granted_by) VALUES (%s, %s, %s, %s)
                    ON CONFLICT (principal, scope_id) DO UPDATE SET privilege = EXCLUDED.privilege,
                    granted_by = EXCLUDED.granted_by, granted_at = NOW()""", (principal, scope_id, privilege, actor))
    _bump(conn)
    rank = catalog.PRIVILEGES.index
    if row is not None and row[0] in catalog.PRIVILEGES and rank(privilege) < rank(row[0]):
        from context_compiler import workspace_store
        workspace_store.withdraw(conn)
        return True
    return False


def revoke_grant(conn: Any, principal: str, scope_id: str) -> bool:
    """Delete a grant; when one was deleted, bump the version and withdraw access. True when a grant was deleted.
    Refused (ConnectorOwned) on a node or asset of a connector's catalog."""
    refuse_connector_owned(conn, scope_id)
    n = conn.execute("DELETE FROM cc_catalog_grants WHERE principal = %s AND scope_id = %s",
                     (principal, scope_id)).rowcount
    if n:
        from context_compiler import workspace_store
        _bump(conn)
        workspace_store.withdraw(conn)
    return bool(n)


def list_grants(conn: Any, scope_id: Optional[str] = None) -> list:
    rows = conn.execute("""SELECT principal, scope_id, privilege, granted_at, granted_by FROM cc_catalog_grants
                           WHERE (%(s)s::text IS NULL OR scope_id = %(s)s::text) ORDER BY scope_id, principal""",
                        {"s": scope_id}).fetchall()
    return [{"principal": a, "scope": b, "privilege": c, "granted_at": d.isoformat(), "granted_by": e}
            for a, b, c, d, e in rows]


def assign_runs(conn: Any, namespace_id: str, run_ids: list, actor: str) -> int:
    """Put runs (and so their subagents) in a namespace; an earlier assignment is replaced. Returns rows written.
    Refused (ConnectorOwned) for a namespace of a connector's catalog: it mirrors Databricks, nothing else."""
    import psycopg
    refuse_connector_owned(conn, namespace_id)
    try:
        with conn.cursor() as cur:
            cur.executemany("""INSERT INTO cc_run_namespaces (run_id, namespace_id, assigned_by) VALUES (%s, %s, %s)
                               ON CONFLICT (run_id) DO UPDATE SET namespace_id = EXCLUDED.namespace_id,
                               assigned_by = EXCLUDED.assigned_by, assigned_at = NOW()""",
                            [(r, namespace_id, actor) for r in run_ids])
    except psycopg.errors.ForeignKeyViolation:
        raise CatalogWriteError("unknown namespace") from None
    except psycopg.errors.InsufficientPrivilege as e:  # the tenant policy: a parent outside the caller's org
        if not scope_refused(e):
            raise
        raise CatalogWriteError("unknown namespace") from None
    return len(run_ids)


def scope_refused(e: Exception) -> bool:
    """A write refused by a tenant row-level-security check (a parent node outside the caller's scope or org), not by
    a missing grant: the caller answers it like an unknown parent, never revealing whether it exists."""
    return "row-level security" in str(e)


def add_asset(conn: Any, namespace_id: str, kind: str, name: str, description: str, actor: str, *,
              bump: bool = True, connector: Optional[str] = None) -> str:
    """Record an asset; bumps the version. A `tool` or `mcp_server` asset registers a governed tool: its name must
    follow TOOL_NAME_RE and the write withdraws access (slice 2 spec 4.1). In a connector's catalog only that
    connector may (`connector` = its id)."""
    import psycopg
    refuse_connector_owned(conn, namespace_id, connector)
    if kind not in ASSET_KINDS:
        raise CatalogWriteError("kind must be one of: " + ", ".join(ASSET_KINDS))
    if kind in TOOL_KINDS and not (isinstance(name, str) and TOOL_NAME_RE[kind].fullmatch(name)):
        raise CatalogWriteError("a tool name must be 1-128 of A-Z a-z 0-9 _ . : -" if kind == "tool" else
                                "an MCP server name must be 1-64 of A-Z a-z 0-9 _ -")
    if kind == "mcp_server":  # C3 R3: never the name of (or a name shadowing) an MCP gateway server, in any schema
        from context_compiler import mcp_store
        mcp_store.refuse_gateway_shadow(conn, name)
    aid = new_id("asset")
    try:
        conn.execute("""INSERT INTO cc_assets (asset_id, namespace_id, kind, name, description, created_by)
                        VALUES (%s, %s, %s, %s, %s, %s)""",
                     (aid, namespace_id, kind, _name(name), (description or "")[:500], actor))
    except psycopg.errors.UniqueViolation:
        raise CatalogWriteError("an asset of this kind and name exists in the namespace") from None
    except psycopg.errors.ForeignKeyViolation:
        raise CatalogWriteError("unknown namespace") from None
    except psycopg.errors.InsufficientPrivilege as e:
        # Under the tenant role (R3 RLS part 2) the restrictive policy's WITH CHECK runs before the foreign key: a
        # namespace that does not exist, or is outside the session's orgs, is refused by RLS. Both answer the same
        # "unknown namespace" (no existence leak); any other privilege error (a missing GRANT) is not masked.
        if not scope_refused(e):
            raise
        raise CatalogWriteError("unknown namespace") from None
    if bump:
        _bump(conn)
    if kind in TOOL_KINDS:
        from context_compiler import workspace_store
        workspace_store.withdraw(conn)
    return aid


def namespace_summary(conn: Any, namespace_ids: list, workspace: Optional[str] = None) -> dict:
    """Per namespace: assets by kind, assigned root runs, month-to-date spend of those runs, and the budget.
    Unassigned counts root runs with no assignment. With `workspace` (shared mode, a read inside a workspace) the
    runs and spend are only that workspace's root runs (RUN_WORKSPACE_FILTER: no cc_run_workspaces row is
    ws_default), so two workspaces sharing a schema do not see each other's totals."""
    out = {n: {"assets": {}, "runs": 0, "month_usd": 0.0, "budget_usd": None} for n in namespace_ids}
    if not namespace_ids:
        return out
    for ns, kind, n in conn.execute("""SELECT namespace_id, kind, COUNT(*) FROM cc_assets
                                       WHERE namespace_id = ANY(%s) GROUP BY 1, 2""", (namespace_ids,)).fetchall():
        out[ns]["assets"][kind] = int(n)
    for ns, runs, usd in conn.execute(
            """SELECT COALESCE(rn.namespace_id, 'ns_unassigned') AS ns, COUNT(*),
                      COALESCE(SUM(r.cost_usd) FILTER (WHERE r.started_at >= date_trunc('month', NOW())), 0)
               FROM cc_runs r LEFT JOIN cc_run_namespaces rn ON rn.run_id = r.run_id
               WHERE r.parent_run_id IS NULL
                 AND COALESCE(rn.namespace_id, 'ns_unassigned') = ANY(%(scope_namespaces)s)"""
            + (RUN_WORKSPACE_FILTER if workspace is not None else "") + "\nGROUP BY 1",
            {"scope_namespaces": namespace_ids, "scope_workspaces": [workspace], "scope_owner": ""}).fetchall():
        out[ns]["runs"], out[ns]["month_usd"] = int(runs), round(float(usd), 6)
    for ns, usd in conn.execute("SELECT namespace_id, monthly_usd FROM cc_namespace_budgets WHERE namespace_id = ANY(%s)",
                                (namespace_ids,)).fetchall():
        out[ns]["budget_usd"] = float(usd)
    return out


def spend_series(conn: Any, namespace_ids: list, workspace: Optional[str] = None, days: int = 14) -> list:
    """Daily spend (USD) of the root runs assigned to these namespaces (runs with no assignment count under
    ns_unassigned), the last `days` days oldest first, zero-filled: `[{"day": "YYYY-MM-DD", "usd": float}]`. Same
    run set and workspace filter as namespace_summary. Empty for no namespaces."""
    days = max(1, min(int(days), 90))
    if not namespace_ids:
        return []
    got = {}
    for day, usd in conn.execute(
            """SELECT (r.started_at AT TIME ZONE 'UTC')::date AS d, COALESCE(SUM(r.cost_usd), 0)
               FROM cc_runs r LEFT JOIN cc_run_namespaces rn ON rn.run_id = r.run_id
               WHERE r.parent_run_id IS NULL
                 AND r.started_at >= (NOW() AT TIME ZONE 'UTC')::date - (%(days)s - 1) * INTERVAL '1 day'
                 AND COALESCE(rn.namespace_id, 'ns_unassigned') = ANY(%(scope_namespaces)s)"""
            + (RUN_WORKSPACE_FILTER if workspace is not None else "") + "\nGROUP BY 1",
            {"scope_namespaces": namespace_ids, "scope_workspaces": [workspace], "scope_owner": "", "days": days}).fetchall():
        got[str(day)] = round(float(usd), 6)
    from datetime import datetime, timedelta, timezone
    today = datetime.now(timezone.utc).date()
    out = []
    for i in range(days - 1, -1, -1):
        d = (today - timedelta(days=i)).isoformat()
        out.append({"day": d, "usd": got.get(d, 0.0)})
    return out


def guard_rollup(conn: Any, namespace_ids: list, workspace: Optional[str] = None, days: int = 7) -> dict:
    """The guard's warnings and blocks of the last `days` days on the root runs assigned to these namespaces (the run
    set of spend_series), counted by rule and action from the same event view the Guard page reads (enforced rule
    firings, plus older cc_guard_events rows). Every count names the runs behind it. Events with no run are not in any
    level. Shape: {"days", "warnings", "blocks", "runs": n runs with an event, "run_ids": [<=50],
    "by_rule": [{"kind", "action", "count", "runs": n, "run_ids": [<=20]}]}, rules by count descending."""
    from datetime import datetime, timedelta, timezone
    import psycopg
    from context_compiler import guard_store as gs
    days = max(1, min(int(days), 30))
    empty = {"days": days, "warnings": 0, "blocks": 0, "runs": 0, "run_ids": [], "by_rule": []}
    if not namespace_ids:
        return empty
    run_set = ("SELECT r.run_id FROM cc_runs r LEFT JOIN cc_run_namespaces rn ON rn.run_id = r.run_id "
               "WHERE r.parent_run_id IS NULL AND COALESCE(rn.namespace_id, 'ns_unassigned') = ANY(%(scope_namespaces)s)"
               + (RUN_WORKSPACE_FILTER if workspace is not None else ""))
    where = f"created_at >= %(since)s AND COALESCE(root_run_id, run_id) IN ({run_set})"
    group = ("SELECT kind, action, COUNT(*), COUNT(DISTINCT COALESCE(root_run_id, run_id)), "
             "(array_agg(DISTINCT COALESCE(root_run_id, run_id)))[1:20] "
             f"FROM ({gs._alias(where)}) e GROUP BY kind, action")
    legacy = ("SELECT kind, action, COUNT(*), COUNT(DISTINCT COALESCE(root_run_id, run_id)), "
              "(array_agg(DISTINCT COALESCE(root_run_id, run_id)))[1:20] FROM cc_guard_events "
              f"WHERE {where} GROUP BY kind, action")
    every = (f"SELECT DISTINCT COALESCE(root_run_id, run_id) FROM ({gs._alias(where)}) e LIMIT 50")
    every_legacy = f"SELECT DISTINCT COALESCE(root_run_id, run_id) FROM cc_guard_events WHERE {where} LIMIT 50"
    params = {"scope_namespaces": list(namespace_ids), "scope_workspaces": [workspace], "scope_owner": "",
              "since": datetime.now(timezone.utc) - timedelta(days=days)}
    try:
        first = conn.execute(gs.FIRST_FIRING_SQL).fetchone()
        rows = conn.execute(group, {**params, "firings_since": first[0] if first else None}).fetchall()
        ids = conn.execute(every, {**params, "firings_since": first[0] if first else None}).fetchall()
    except psycopg.errors.UndefinedTable:  # a database from before the rule engine: cc_guard_events alone
        conn.rollback()
        try:
            rows = conn.execute(legacy, params).fetchall()
            ids = conn.execute(every_legacy, params).fetchall()
        except psycopg.errors.UndefinedTable:
            conn.rollback()
            return empty
    merged: dict = {}
    for kind, action, n, runs, rids in rows:
        key = (gs.event_kind(str(kind)), action)
        m = merged.setdefault(key, {"kind": key[0], "action": action, "count": 0, "runs": 0, "run_ids": []})
        m["count"] += int(n)
        m["runs"] += int(runs)
        m["run_ids"] = sorted({*m["run_ids"], *[str(x) for x in rids or []]})[:20]
    by_rule = sorted(merged.values(), key=lambda m: (-m["count"], m["kind"], m["action"]))
    return {"days": days, "warnings": sum(m["count"] for m in by_rule if m["action"] == "warn"),
            "blocks": sum(m["count"] for m in by_rule if m["action"] == "block"),
            "runs": len(ids), "run_ids": sorted(str(r[0]) for r in ids), "by_rule": by_rule}


def budgets_of(conn: Any, namespace_ids: list) -> dict:
    """`{namespace_id: monthly_usd}` for the namespaces that have a budget."""
    if not namespace_ids:
        return {}
    return {ns: float(usd) for ns, usd in conn.execute(
        "SELECT namespace_id, monthly_usd FROM cc_namespace_budgets WHERE namespace_id = ANY(%s)", (namespace_ids,))}


def assets_in(conn: Any, namespace_id: str) -> list:
    rows = conn.execute("""SELECT asset_id, kind, name, description, created_at, created_by FROM cc_assets
                           WHERE namespace_id = %s ORDER BY kind, name""", (namespace_id,)).fetchall()
    return [{"id": a, "kind": k, "name": n, "description": d, "created_at": c.isoformat(), "created_by": b}
            for a, k, n, d, c, b in rows]


def mirror_info(conn: Any, node_ids: list) -> dict:
    """What the Databricks mirror says about these catalog nodes or assets: `{id: {source_full_name, source_type,
    owner, comment, mirrored_at, labels}}` (owner and comment as Unity Catalog gives them, '' when absent) for the ones a connector owns (a connector catalog adds `status`, and its `mirrored_at` is
    the last good sync). Read-only; no connector name, host or secret. Whether the caller may see the ids is the
    API's question."""
    ids = [i for i in dict.fromkeys(node_ids) if isinstance(i, str)][:2000]
    if not ids:
        return {}
    labels: dict = {}
    for nid, label in conn.execute("SELECT node_id, label FROM cc_node_labels WHERE node_id = ANY(%s) ORDER BY label",
                                   (ids,)):
        labels.setdefault(nid, []).append(label)
    out = {}
    for nid, full, typ, owner, comment, at in conn.execute(
            """SELECT node_id, source_full_name, source_type, owner, comment, mirrored_at
               FROM cc_connector_nodes WHERE node_id = ANY(%s)""", (ids,)):
        out[nid] = {"source_full_name": full, "source_type": typ, "owner": owner, "comment": comment,
                    "mirrored_at": at.isoformat(), "labels": labels.get(nid, [])}
    for cid, at, status in conn.execute("SELECT catalog_id, last_sync_at, status FROM cc_connectors "
                                        "WHERE catalog_id = ANY(%s)", (ids,)):
        out[cid] = {"source_full_name": "", "source_type": "catalog", "owner": "", "comment": "",
                    "mirrored_at": at.isoformat() if at else None, "status": status, "labels": labels.get(cid, [])}
    return out


def asset_get(conn: Any, asset_id: str) -> Optional[dict]:
    """One asset `{id, kind, name, description, namespace_id, created_at, created_by}`, or None (also for an id that
    does not match ASSET_ID: no query is sent). Whether the caller may see it is the API's question (Rust decides)."""
    if not isinstance(asset_id, str) or not ASSET_ID.match(asset_id):
        return None
    row = conn.execute("""SELECT asset_id, kind, name, description, namespace_id, created_at, created_by FROM cc_assets
                          WHERE asset_id = %s""", (asset_id,)).fetchone()
    if row is None:
        return None
    a, k, n, d, ns, c, b = row
    return {"id": a, "kind": k, "name": n, "description": d, "namespace_id": ns, "created_at": c.isoformat(),
            "created_by": b}


def _like(q: str) -> str:
    """`%q%` for ILIKE ... ESCAPE '\\' with the metacharacters of q matched literally."""
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def search_assets(conn: Any, namespace_ids: list, q: str, kind: Optional[str], limit: int,
                  asset_ids: Any = ()) -> tuple[list, bool]:
    """Assets whose name or description contains `q` (case-insensitive, literal), only in `namespace_ids` (the
    schemas Rust answered readable) or among `asset_ids` (the assets Rust answered readable on a grant on the asset
    itself), and of `kind` when given; exact name first, then name, then id. Returns `(rows, truncated)` with at most
    `limit` rows `{id, kind, name, namespace_id}`. Neither: no query is sent; nor for a NUL in `q` (Postgres text
    cannot hold one, so nothing matches, and psycopg would raise instead)."""
    asset_ids = list(asset_ids or ())
    if (not namespace_ids and not asset_ids) or limit < 1 or "\x00" in q:
        return [], False
    rows = conn.execute("""SELECT asset_id, kind, name, namespace_id FROM cc_assets
                           WHERE (namespace_id = ANY(%(ns)s) OR asset_id = ANY(%(ids)s))
                             AND (name ILIKE %(like)s ESCAPE '\\' OR description ILIKE %(like)s ESCAPE '\\')
                             AND (%(kind)s::text IS NULL OR kind = %(kind)s::text)
                           ORDER BY (lower(name) = lower(%(q)s)) DESC, name, asset_id
                           LIMIT %(lim)s""",
                        {"ns": list(namespace_ids), "ids": asset_ids, "like": _like(q), "kind": kind, "q": q,
                         "lim": limit + 1}).fetchall()
    out = [{"id": a, "kind": k, "name": n, "namespace_id": ns} for a, k, n, ns in rows[:limit]]
    return out, len(rows) > limit


def grants_on(conn: Any, scope_ids: list) -> list:
    """The grants held on any of `scope_ids` (a node and its ancestors), as list_grants rows plus `principal_kind`
    from cc_principals (`user` when the principal has no row, R1 style)."""
    if not scope_ids:
        return []
    rows = conn.execute("""SELECT g.principal, g.scope_id, g.privilege, g.granted_at, g.granted_by,
                                  COALESCE(p.kind, 'user')
                           FROM cc_catalog_grants g LEFT JOIN cc_principals p ON p.principal_id = g.principal
                           WHERE g.scope_id = ANY(%s) ORDER BY g.scope_id, g.principal""",
                        (list(scope_ids),)).fetchall()
    return [{"principal": a, "scope": b, "privilege": c, "granted_at": d.isoformat(), "granted_by": e,
             "principal_kind": f} for a, b, c, d, e, f in rows]


def set_budget(conn: Any, namespace_id: str, monthly_usd: float, actor: str) -> None:
    """Set a namespace's monthly budget. Refused (ConnectorOwned) for a namespace of a connector's catalog."""
    import psycopg
    refuse_connector_owned(conn, namespace_id)
    if not isinstance(monthly_usd, (int, float)) or monthly_usd < 0 or monthly_usd != monthly_usd:
        raise CatalogWriteError("monthly_usd must be a number >= 0")
    try:
        conn.execute("""INSERT INTO cc_namespace_budgets (namespace_id, monthly_usd, updated_by) VALUES (%s, %s, %s)
                        ON CONFLICT (namespace_id) DO UPDATE SET monthly_usd = EXCLUDED.monthly_usd,
                        updated_by = EXCLUDED.updated_by, updated_at = NOW()""",
                     (namespace_id, float(monthly_usd), actor))
    except psycopg.errors.ForeignKeyViolation:
        raise CatalogWriteError("unknown namespace") from None
    except psycopg.errors.InsufficientPrivilege as e:  # the tenant policy: a parent outside the caller's org
        if not scope_refused(e):
            raise
        raise CatalogWriteError("unknown namespace") from None


class SnapshotCache:
    """One `_core.CatalogSnapshot` per hierarchy version, rebuilt when cc_catalog_meta.version moves. The snapshot
    carries the workspaces and bindings too (contract 2; every workspace, binding, membership and group write bumps
    the version) and, in shared mode, the projects (contract 4) and the assets (contract 5; every asset write bumps
    the version too). Thread safe; a failed rebuild keeps nothing (the caller denies)."""

    def __init__(self, mode: str):
        self.mode = mode
        self._lock = threading.Lock()
        self._snap: Any = None

    def invalidate(self) -> None:
        """Drop the snapshot (a `catalog` move from the replica's `scale.SnapshotHub`). `get` already checks the
        version on every call, so this only frees the memory sooner."""
        with self._lock:
            self._snap = None

    def register(self, hub: Any) -> None:
        """Register with the replica's `scale.SnapshotHub` (kind `catalog`)."""
        hub.register("catalog", self.invalidate)

    def get(self, conn: Any) -> Any:
        version = hierarchy_version(conn)
        with self._lock:
            if self._snap is not None and self._snap.version == version:
                return self._snap
        from context_compiler import project_store, rls, workspace_store
        # The snapshot is authorization input shared by every caller: never build it under a restricted RLS scope
        # (it would cache a partial view for everyone). Bypass for the rebuild reads, then put back exactly the
        # scope the session had (an untouched session, prev None, is already unrestricted, so BYPASS is equivalent).
        # Under the tenant role (R3 RLS part 2) the GUC alone would not bypass: rls.unscoped also does RESET ROLE.
        with rls.unscoped(conn):
            version, nodes = read_nodes(conn)
            workspaces, bindings = workspace_store.read_workspaces(conn)
            projects = project_store.read_projects(conn) if self.mode == "shared" else None
            assets = read_assets(conn, nodes) if self.mode == "shared" and catalog.core_supports_assets() else None
        snap = catalog.snapshot(self.mode, nodes, version, workspaces, bindings, projects=projects, assets=assets)
        with self._lock:
            self._snap = snap
        return snap
