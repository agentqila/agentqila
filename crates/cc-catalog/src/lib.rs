//! C3 catalog decisions: the install mode, scope ids, the Organization > Catalog > Namespace hierarchy, grants and
//! effective privileges; since contract 2 (R2) also principals, groups, the delegation chain, workspace access and
//! workspace access tokens; since contract 3 (R2 slice 2) the tool registry and the `tool_filter` decision; since contract 4 projects; since contract 5 (R3) asset-scoped grants
//! ([`assets`]); since contract 6 (R3) the MCP gateway's decisions ([`mcp_gate`]); since contract 7 (R4) the A2A
//! gateway's agent access decision ([`agent_gate`]).
//!
//! Spec: docs/superpowers/specs/2026-10-17-c3-programme.md (section 8, hierarchy) and
//! docs/superpowers/specs/2026-10-18-c3-r2-slice1-workspaces-design.md (section 5, workspaces). No I/O anywhere: hosts read the
//! hierarchy and the principal's grants from their own store, pass them in, and act on the returned decision. Every
//! decision fails closed: an unknown scope, an invalid request or an unsupported version is a denial.
//!
//! Local mode (one person on loopback, the default) has one implicit organization, catalog and namespace, and every
//! scope check allows; the dashboard role still applies. Shared mode denies by default: a principal sees and reads
//! only what a grant (on the node or an ancestor) or the admin role gives, never more than the role's ceiling.
#![deny(missing_docs)]

pub mod access;
pub mod actions;
pub mod agent_gate;
pub mod access_reviews;
pub mod api;
pub mod assets;
pub mod attribution;
pub mod capmesh_host;
pub mod client_addr;
pub mod custom_roles;
pub mod decide;
pub mod delegated;
pub mod effective_access;
pub mod idp_preview;
pub mod level_view;
pub mod policy_model;
pub mod ws_roles;
pub mod governance;
pub mod hierarchy;
pub mod mcp_gate;
pub mod mode;
pub mod outbound;
pub mod principal;
pub mod prompts;
pub mod project;
pub mod registry;
pub mod report;
pub mod role_caps;
pub mod role_rules;
pub mod scope;
pub mod scope_view;
pub mod token;
pub mod tool_gate;
pub mod tools;
pub mod usage_registry;
pub mod use_list;
pub mod view;
pub mod workspace;

pub use access::{
    decide, effective, tree, visible_namespaces, Decision, Effective, Grant, Principal, Privilege,
    Source, TreeNode, Visible,
};
pub use agent_gate::{
    agent_decide, chain_decide, namespace_read_for, AgentDecision, AgentState, AgentStatus,
    ChainDecision, DEFAULT_DEPTH, MAX_DEPTH, MIN_DEPTH,
};
pub use api::Snapshot;
pub use assets::{
    asset_decide, assets_visible, tree_v5, visible_v5, ws_visible_v5, AssetRef, Assets,
    AssetsVisible, MAX_ASSETS,
};
pub use client_addr::TrustedProxies;
pub use hierarchy::{Hierarchy, HierarchyError, Node};
pub use mcp_gate::{mcp_diff, mcp_key, McpGate, McpSnapshot, ServerStatus};
pub use mode::{resolve_mode, workspaces_enabled, InstallMode, ModeError, ModeResolution};
pub use principal::{
    agent_links, validate_chain, GrantV2, Membership, Principal2, PrincipalKind, WsRole, MAX_CHAIN,
};
pub use project::{
    prj_decide, prj_enter, projects_of, Project, ProjectEntry, ProjectKind, ProjectStatus, Projects,
};
pub use scope::{
    is_asset_id, is_project_id, is_workspace_id, kind_of, Kind, CAT_DEFAULT, CAT_LEGACY,
    NS_DEFAULT, NS_UNASSIGNED, ORG_DEFAULT, WS_DEFAULT,
};
pub use token::{
    token_check, token_hash, token_mint, token_parse, FailureLimiter, Minted, TokenCheck,
    TokenFacts, TOKEN_PREFIX,
};
pub use tool_gate::{
    notice, MapDecider, Shape, SnapshotDecider, ToolDecider, ToolGate, ToolVerdict,
    MAX_TOOL_ENTRIES,
};
pub use tools::{
    mcp_server_of, server_filter, server_filter_v5, server_name_valid, tool_filter, tool_filter_v5,
    tool_key_valid, Registry, ToolFilter, ToolKind, ToolReg, Unregistered, Withheld,
};
pub use workspace::{
    catalog_where, workspaces_of, ws_admin, ws_decide, ws_visible, Binding, BindingAccess,
    WhereEntry, Workspace, Workspaces, WsDecision, WsEntry, WsStatus,
};
