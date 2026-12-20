//! Contract 3 (R2 slice 2): the tool registry and the `tool_filter` decision.
//!
//! Spec: docs/superpowers/specs/2026-10-19-c3-r2-slice2-tool-filtering-design.md (sections 4.1, 5.1, 5.2). A tool is
//! governed once it is registered as an asset of kind `tool` (its exact name) or `mcp_server` (every tool named
//! `mcp__<server>__<anything>`) in a namespace. A registered tool is usable in a workspace by a delegation chain iff
//! some registration passes [`ws_decide`] with `need = read` on its namespace; an unregistered tool follows the org
//! policy ([`Unregistered`]). [`server_filter`] decides a whole MCP server attached without a tool list: allowed iff
//! every tool it could expose would be. Answers never echo anything but the keys.
use crate::access::Privilege;
use crate::hierarchy::Hierarchy;
use crate::mode::InstallMode;
use crate::principal::Principal2;
use crate::scope::{is_asset_id, Kind};
use crate::workspace::{ws_decide, Workspaces, WsDecision};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::ops::Bound;

/// The most registrations a registry holds.
pub const MAX_REGISTRATIONS: usize = 100_000;
/// The longest tool key, in bytes.
pub const MAX_TOOL_KEY: usize = 128;
/// The longest MCP server name, in bytes.
pub const MAX_SERVER_NAME: usize = 64;

/// What a registration governs.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ToolKind {
    /// The tool with exactly this name.
    Tool,
    /// Every tool named `mcp__<name>__<anything>`, unless that exact name is registered as a tool.
    McpServer,
}

/// One registration: an R1 asset of kind `tool` or `mcp_server` in a namespace.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ToolReg {
    /// The asset id (`asset_…`).
    pub asset_id: String,
    /// What it governs.
    pub kind: ToolKind,
    /// The tool name (kind `tool`) or the server name (kind `mcp_server`).
    pub name: String,
    /// The namespace the asset lives in; its grants decide who may use the tool.
    pub namespace: String,
}

/// The org policy for tools nobody registered.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Unregistered {
    /// Allowed, and listed in [`ToolFilter::unregistered`] so admins see what to register.
    #[default]
    Allow,
    /// Withheld with reason `unregistered`: the registry is an allow-list.
    Withhold,
}

/// The registrations of a snapshot, indexed by name, each list in asset-id order.
#[derive(Debug, Clone, Default)]
pub struct Registry {
    exact: BTreeMap<String, Vec<ToolReg>>,
    servers: BTreeMap<String, Vec<ToolReg>>,
    policy: Unregistered,
    skipped: Vec<String>,
    /// Every registration's asset id (skipped ones too) with its namespace.
    homes: BTreeMap<String, String>,
}

/// Whether `key` is a valid tool key: 1 to 128 bytes of `[A-Za-z0-9_.:-]`.
pub fn tool_key_valid(key: &str) -> bool {
    (1..=MAX_TOOL_KEY).contains(&key.len())
        && key
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'-'))
}

/// Whether `name` is a valid MCP server name: 1 to 64 bytes of `[A-Za-z0-9_-]`.
pub fn server_name_valid(name: &str) -> bool {
    (1..=MAX_SERVER_NAME).contains(&name.len())
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
}

/// The server of an MCP tool key `mcp__<server>__<tool>` (server up to the first `__`, tool non-empty); `None` for
/// any other key.
pub fn mcp_server_of(key: &str) -> Option<&str> {
    server_candidates(key).next()
}

/// Every way to read `key` as `mcp__<server>__<tool>`, shortest server first (a server name may itself contain
/// `__`). Every `__` position counts, overlapping ones included, so a server named `srv_` governs `mcp__srv___t`.
fn server_candidates(key: &str) -> impl Iterator<Item = &str> {
    let rest = key.strip_prefix("mcp__").unwrap_or("");
    (1..rest.len()).filter_map(move |i| {
        if !rest.as_bytes()[i..].starts_with(b"__") {
            return None;
        }
        let (server, tool) = (rest.get(..i)?, rest.get(i + 2..)?);
        (!tool.is_empty()).then_some(server)
    })
}

impl Registry {
    /// Index `regs` under `policy`. Every registration must have a well-formed unique asset id and a namespace that
    /// exists in `h`; anything else refuses the whole registry (`invalid_registry`: the snapshot fails closed). A
    /// registration whose name is not valid for its kind (an `mcp_server` asset named before the 4.1 rule, e.g.
    /// `My Server`) governs nothing: it is left out of the index and its asset id listed in [`Registry::skipped`],
    /// so one legacy row cannot refuse every tool request. Its tools are then unregistered (withheld under
    /// `withhold`); R1 never gated them.
    pub fn build(
        regs: Vec<ToolReg>,
        policy: Unregistered,
        h: &Hierarchy,
    ) -> Result<Self, &'static str> {
        const BAD: &str = "invalid_registry";
        if regs.len() > MAX_REGISTRATIONS {
            return Err(BAD);
        }
        let mut seen = std::collections::HashSet::with_capacity(regs.len());
        let mut r = Registry {
            policy,
            ..Registry::default()
        };
        for reg in regs {
            let name_ok = match reg.kind {
                ToolKind::Tool => tool_key_valid(&reg.name),
                ToolKind::McpServer => server_name_valid(&reg.name),
            };
            if !is_asset_id(&reg.asset_id)
                || h.kind(&reg.namespace) != Some(Kind::Namespace)
                || !seen.insert(reg.asset_id.clone())
            {
                return Err(BAD);
            }
            r.homes.insert(reg.asset_id.clone(), reg.namespace.clone());
            if !name_ok {
                r.skipped.push(reg.asset_id);
                continue;
            }
            let map = match reg.kind {
                ToolKind::Tool => &mut r.exact,
                ToolKind::McpServer => &mut r.servers,
            };
            map.entry(reg.name.clone()).or_default().push(reg);
        }
        for list in r.exact.values_mut().chain(r.servers.values_mut()) {
            list.sort_by(|a, b| a.asset_id.cmp(&b.asset_id));
        }
        r.skipped.sort();
        Ok(r)
    }

    /// Every registered asset id with its namespace (skipped registrations included), in asset-id order.
    pub fn homes(&self) -> impl Iterator<Item = (&str, &str)> {
        self.homes.iter().map(|(a, n)| (a.as_str(), n.as_str()))
    }

    /// The asset ids of registrations left out because their name is not valid for their kind, in asset-id order.
    pub fn skipped(&self) -> &[String] {
        &self.skipped
    }

    /// The policy for unregistered tools.
    pub fn policy(&self) -> Unregistered {
        self.policy
    }

    /// The number of registrations.
    pub fn len(&self) -> usize {
        self.exact
            .values()
            .chain(self.servers.values())
            .map(Vec::len)
            .sum()
    }

    /// Whether nothing is registered.
    pub fn is_empty(&self) -> bool {
        self.exact.is_empty() && self.servers.is_empty()
    }

    /// The registrations governing `key`: its exact `tool` registrations, else those of its MCP server, else none.
    pub fn governing(&self, key: &str) -> &[ToolReg] {
        if let Some(list) = self.exact.get(key) {
            return list;
        }
        server_candidates(key)
            .find_map(|s| self.servers.get(s))
            .map_or(&[], Vec::as_slice)
    }

    /// The entries of `map` whose name starts with `prefix`, in name order.
    fn with_prefix<'a>(
        map: &'a BTreeMap<String, Vec<ToolReg>>,
        prefix: &str,
    ) -> Vec<(&'a String, &'a Vec<ToolReg>)> {
        map.range::<str, _>((Bound::Included(prefix), Bound::Unbounded))
            .take_while(|(k, _)| k.starts_with(prefix))
            .collect()
    }

    /// Whether a registered server is a candidate of `mcp__<server>__…` strictly shorter than `server`: then that
    /// server governs every tool `server` could govern, and `server` governs nothing of its own.
    fn shadowed(&self, server: &str) -> bool {
        let probe = format!("mcp__{server}__x");
        let shadowed = server_candidates(&probe)
            .take_while(|c| c.len() < server.len())
            .any(|c| self.servers.contains_key(c));
        shadowed
    }

    /// Every registration group that governs some tool `mcp__<server>__<tool>` (each group decided as
    /// [`Registry::governing`] decides one key: any passing registration allows), and whether some such tool is
    /// governed by none (then the policy decides it).
    ///
    /// A tool of `server` is governed by its exact `tool` registration, else by the shortest registered server among
    /// its `__` splits. The splits ending inside `server` (or at its end) are the same for every tool; the longer ones
    /// are registered servers named `<server>_` or `<server>__…`, which govern the tools they can reach only when no
    /// shorter registered split shadows them.
    fn server_groups(&self, server: &str) -> (Vec<&[ToolReg]>, bool) {
        let mut groups: Vec<&[ToolReg]> = Vec::new();
        let prefix = format!("mcp__{server}__");
        for (name, list) in Self::with_prefix(&self.exact, &prefix) {
            if name.len() > prefix.len() {
                groups.push(list);
            }
        }
        let probe = format!("{prefix}x");
        let fixed = server_candidates(&probe)
            .take_while(|c| c.len() <= server.len())
            .find_map(|c| self.servers.get(c));
        if let Some(list) = fixed {
            groups.push(list);
            return (groups, false);
        }
        let longer = format!("{server}_");
        for (name, list) in Self::with_prefix(&self.servers, &longer) {
            let reaches = name.len() == longer.len() || name[longer.len()..].starts_with('_');
            if reaches && !self.shadowed(name) {
                groups.push(list);
            }
        }
        (groups, true)
    }
}

/// A key that was not allowed, and why.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Withheld {
    /// The tool key as the request named it.
    pub key: String,
    /// `invalid_tool`, `unregistered`, `no_principal`, or the [`ws_decide`] reason of the first registration.
    pub reason: &'static str,
    /// The first registration's asset id (asset-id order); `None` when unregistered or invalid.
    pub asset_id: Option<String>,
    /// The first denied link of the first registration's decision.
    pub chain_failed: Option<usize>,
}

/// The answer of [`tool_filter`]: every distinct key once, in request order of first appearance.
#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize)]
pub struct ToolFilter {
    /// The keys the chain may use.
    pub allowed: Vec<String>,
    /// The keys withheld, with reasons.
    pub withheld: Vec<Withheld>,
    /// The allowed keys nobody registered (policy `allow`).
    pub unregistered: Vec<String>,
}

/// Which contract decides a registration: up to 4 its namespace only; 5 (A5) also a grant on its asset.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Verdicts {
    /// Contracts 3 and 4: [`ws_decide`] with `need = read` on the registration's namespace.
    Namespace,
    /// Contract 5: as `Namespace`, or a grant on the registration's asset (capped as [`crate::assets::asset_decide`]).
    Asset,
}

impl Verdicts {
    /// Whether the chain may read the registration.
    fn decide(
        self,
        mode: InstallMode,
        h: &Hierarchy,
        w: &Workspaces,
        workspace: &str,
        reg: &ToolReg,
        chain: &[Principal2],
    ) -> WsDecision {
        match self {
            Verdicts::Namespace => ws_decide(
                mode,
                h,
                w,
                workspace,
                &reg.namespace,
                Privilege::Read,
                chain,
            ),
            Verdicts::Asset => crate::assets::asset_chain(
                mode,
                h,
                w,
                workspace,
                Some(&reg.asset_id),
                &reg.namespace,
                Privilege::Read,
                chain,
            ),
        }
    }
}

/// One key's verdict: `Ok(unregistered)` when allowed, `Err(withheld)` when not.
#[allow(clippy::too_many_arguments)]
pub(crate) fn tool_verdict(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    r: &Registry,
    workspace: &str,
    chain: &[Principal2],
    key: &str,
    by: Verdicts,
) -> Result<bool, Withheld> {
    if mode == InstallMode::Local {
        return Ok(false);
    }
    let withheld = |reason, asset_id: Option<&str>, chain_failed| Withheld {
        key: key.to_string(),
        reason,
        asset_id: asset_id.map(str::to_string),
        chain_failed,
    };
    if !tool_key_valid(key) {
        return Err(withheld("invalid_tool", None, None));
    }
    let regs = r.governing(key);
    let Some(first) = regs.first() else {
        return match r.policy {
            Unregistered::Allow => Ok(true),
            Unregistered::Withhold => Err(withheld("unregistered", None, None)),
        };
    };
    if chain.is_empty() {
        return Err(withheld("no_principal", Some(&first.asset_id), None));
    }
    let mut first_denial = None;
    for reg in regs {
        let d = by.decide(mode, h, w, workspace, reg, chain);
        if d.allowed {
            return Ok(false);
        }
        first_denial.get_or_insert((d.reason, d.chain_failed));
    }
    let (reason, chain_failed) = first_denial.unwrap_or(("no_grant", None));
    Err(withheld(reason, Some(&first.asset_id), chain_failed))
}

/// Which of `keys` the delegation `chain` may use in `workspace` (spec 5.2). An empty chain (an unattributed request
/// a shared install flags) passes nothing registered. Local mode allows every key and lists nothing.
pub fn tool_filter(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    r: &Registry,
    workspace: &str,
    chain: &[Principal2],
    keys: &[String],
) -> ToolFilter {
    filter_keys(keys, |key| {
        tool_verdict(mode, h, w, r, workspace, chain, key, Verdicts::Namespace)
    })
}

/// [`tool_filter`] at contract 5 (A5): a registration also passes when every link holds a grant on its asset that
/// reaches `read` (capped by the role and the binding, after the namespace's structural checks; see
/// [`crate::assets::asset_decide`]). Without asset grants the answer is [`tool_filter`]'s.
pub fn tool_filter_v5(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    r: &Registry,
    workspace: &str,
    chain: &[Principal2],
    keys: &[String],
) -> ToolFilter {
    filter_keys(keys, |key| {
        tool_verdict(mode, h, w, r, workspace, chain, key, Verdicts::Asset)
    })
}

/// Every distinct key once, in request order, through `verdict`.
fn filter_keys(keys: &[String], verdict: impl Fn(&str) -> Result<bool, Withheld>) -> ToolFilter {
    let mut out = ToolFilter::default();
    let mut seen = std::collections::HashSet::with_capacity(keys.len());
    for key in keys {
        if !seen.insert(key.as_str()) {
            continue;
        }
        match verdict(key) {
            Ok(unregistered) => {
                out.allowed.push(key.clone());
                if unregistered {
                    out.unregistered.push(key.clone());
                }
            }
            Err(x) => out.withheld.push(x),
        }
    }
    out
}

/// One server's verdict, as [`tool_verdict`] answers one key: `Ok(unregistered)` when every tool the server could
/// expose would be allowed, `Err(withheld)` (keyed by the server name) when some would not.
#[allow(clippy::too_many_arguments)]
pub(crate) fn server_verdict(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    r: &Registry,
    workspace: &str,
    chain: &[Principal2],
    server: &str,
    by: Verdicts,
) -> Result<bool, Withheld> {
    if mode == InstallMode::Local {
        return Ok(false);
    }
    let withheld = |reason, asset_id: Option<&str>, chain_failed| Withheld {
        key: server.to_string(),
        reason,
        asset_id: asset_id.map(str::to_string),
        chain_failed,
    };
    if !server_name_valid(server) {
        return Err(withheld("invalid_tool", None, None));
    }
    let (groups, ungoverned) = r.server_groups(server);
    if !groups.is_empty() && chain.is_empty() {
        let first = groups
            .iter()
            .filter_map(|g| g.first())
            .min_by(|a, b| a.asset_id.cmp(&b.asset_id));
        return Err(withheld(
            "no_principal",
            first.map(|g| g.asset_id.as_str()),
            None,
        ));
    }
    // The failing group whose first registration (asset-id order) comes first reports, as `tool_filter` would.
    let mut failure: Option<(&ToolReg, &'static str, Option<usize>)> = None;
    for regs in groups {
        let mut first_denial = None;
        let mut passed = false;
        for reg in regs {
            let d = by.decide(mode, h, w, workspace, reg, chain);
            if d.allowed {
                passed = true;
                break;
            }
            first_denial.get_or_insert((reg, d.reason, d.chain_failed));
        }
        if passed {
            continue;
        }
        if let Some(f) = first_denial {
            if failure.is_none_or(|(g, _, _)| f.0.asset_id < g.asset_id) {
                failure = Some(f);
            }
        }
    }
    if let Some((reg, reason, chain_failed)) = failure {
        return Err(withheld(reason, Some(&reg.asset_id), chain_failed));
    }
    match (ungoverned, r.policy) {
        (true, Unregistered::Withhold) => Err(withheld("unregistered", None, None)),
        (ungoverned, _) => Ok(ungoverned),
    }
}

/// Which of the MCP `servers`, attached whole (no tool list), the delegation `chain` may use in `workspace` (spec
/// 5.2): a server is allowed iff every tool `mcp__<server>__<tool>` it could expose would be allowed by
/// [`tool_filter`]. Every registration group governing some such tool must pass, and when some such tool is governed
/// by none the policy decides (`allow`: allowed and listed in `unregistered`). An invalid server name (not 1 to 64
/// bytes of `[A-Za-z0-9_-]`) is withheld `invalid_tool`. Answers keyed by server name, in request order.
pub fn server_filter(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    r: &Registry,
    workspace: &str,
    chain: &[Principal2],
    servers: &[String],
) -> ToolFilter {
    filter_keys(servers, |s| {
        server_verdict(mode, h, w, r, workspace, chain, s, Verdicts::Namespace)
    })
}

/// [`server_filter`] at contract 5: every registration group is decided as [`tool_filter_v5`] decides one key.
pub fn server_filter_v5(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    r: &Registry,
    workspace: &str,
    chain: &[Principal2],
    servers: &[String],
) -> ToolFilter {
    filter_keys(servers, |s| {
        server_verdict(mode, h, w, r, workspace, chain, s, Verdicts::Asset)
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::access::Privilege;
    use crate::hierarchy::Node;
    use crate::principal::{GrantV2, Membership, PrincipalKind, WsRole};
    use crate::workspace::{Binding, BindingAccess, Workspace, WsStatus};

    fn node(id: &str, parent: Option<&str>) -> Node {
        Node {
            id: id.into(),
            parent: parent.map(Into::into),
            name: id.into(),
        }
    }

    fn h() -> Hierarchy {
        Hierarchy::build(vec![
            node("org_default", None),
            node("cat_legacy", Some("org_default")),
            node("ns_unassigned", Some("cat_legacy")),
            node("cat_finance", Some("org_default")),
            node("ns_payroll", Some("cat_finance")),
            node("cat_support", Some("org_default")),
            node("ns_tier1", Some("cat_support")),
        ])
        .unwrap()
    }

    fn ws(id: &str, status: WsStatus) -> Workspace {
        Workspace {
            id: id.into(),
            name: id.into(),
            status,
        }
    }

    fn bind(workspace: &str, catalog: &str, access: BindingAccess) -> Binding {
        Binding {
            workspace: workspace.into(),
            catalog: catalog.into(),
            access,
        }
    }

    fn w(hh: &Hierarchy) -> Workspaces {
        Workspaces::build(
            vec![
                ws("ws_fin", WsStatus::Active),
                ws("ws_sup", WsStatus::Active),
            ],
            vec![
                bind("ws_fin", "cat_finance", BindingAccess::ReadWrite),
                bind("ws_fin", "cat_legacy", BindingAccess::ReadOnly),
                bind("ws_sup", "cat_support", BindingAccess::ReadWrite),
            ],
            hh,
        )
        .unwrap()
    }

    fn reg(asset: &str, kind: ToolKind, name: &str, ns: &str) -> ToolReg {
        ToolReg {
            asset_id: asset.into(),
            kind,
            name: name.into(),
            namespace: ns.into(),
        }
    }

    /// `asset_…01` refund_payment in payroll, `asset_…02` github server in tier1, `asset_…03` refund_payment in tier1.
    fn regs() -> Vec<ToolReg> {
        vec![
            reg("asset_01", ToolKind::Tool, "refund_payment", "ns_payroll"),
            reg("asset_02", ToolKind::McpServer, "github", "ns_tier1"),
            reg("asset_03", ToolKind::Tool, "refund_payment", "ns_tier1"),
        ]
    }

    fn registry(policy: Unregistered) -> Registry {
        Registry::build(regs(), policy, &h()).unwrap()
    }

    fn who(member: &[&str], grants: &[(&str, Privilege)]) -> Principal2 {
        Principal2 {
            sub: "u".into(),
            kind: PrincipalKind::User,
            role: "operator".into(),
            groups: vec![],
            grants: grants
                .iter()
                .map(|(s, p)| GrantV2 {
                    scope: (*s).into(),
                    privilege: *p,
                    via: None,
                })
                .collect(),
            memberships: member
                .iter()
                .map(|ws| Membership {
                    workspace: (*ws).into(),
                    ws_role: WsRole::Operator,
                    via: None,
                })
                .collect(),
        }
    }

    fn fin() -> Principal2 {
        who(&["ws_fin"], &[("cat_finance", Privilege::Read)])
    }

    fn sup() -> Principal2 {
        who(&["ws_sup"], &[("cat_support", Privilege::Read)])
    }

    fn keys(k: &[&str]) -> Vec<String> {
        k.iter().map(|s| s.to_string()).collect()
    }

    fn filter(r: &Registry, workspace: &str, chain: &[Principal2], k: &[&str]) -> ToolFilter {
        let hh = h();
        tool_filter(
            InstallMode::Shared,
            &hh,
            &w(&hh),
            r,
            workspace,
            chain,
            &keys(k),
        )
    }

    fn reasons(f: &ToolFilter) -> Vec<(&str, &str)> {
        f.withheld
            .iter()
            .map(|x| (x.key.as_str(), x.reason))
            .collect()
    }

    #[test]
    fn invalid_keys_are_withheld_invalid_tool() {
        let r = registry(Unregistered::Allow);
        let long = "a".repeat(129);
        let max = "a".repeat(128);
        let f = filter(
            &r,
            "ws_fin",
            &[fin()],
            &["", "bad name", "x/y", "é", &long, &max],
        );
        assert_eq!(f.allowed, keys(&[&max]));
        assert_eq!(f.withheld.len(), 5);
        assert!(f
            .withheld
            .iter()
            .all(|x| x.reason == "invalid_tool" && x.asset_id.is_none()));
        assert!(tool_key_valid("a.b:c-d_E9"));
    }

    #[test]
    fn exact_registration_beats_server() {
        let mut rs = regs();
        rs.push(reg(
            "asset_04",
            ToolKind::Tool,
            "mcp__github__create_issue",
            "ns_payroll",
        ));
        let r = Registry::build(rs, Unregistered::Allow, &h()).unwrap();
        let f = filter(&r, "ws_fin", &[fin()], &["mcp__github__create_issue"]);
        assert_eq!(f.allowed, keys(&["mcp__github__create_issue"]));
        let f = filter(&r, "ws_sup", &[sup()], &["mcp__github__create_issue"]);
        assert_eq!(f.withheld[0].asset_id.as_deref(), Some("asset_04"));
        assert_eq!(f.withheld[0].reason, "not_bound");
    }

    #[test]
    fn server_registration_covers_its_tools_only() {
        let r = registry(Unregistered::Allow);
        let k = [
            "mcp__github__create_issue",
            "mcp__github__list",
            "mcp__gitlab__x",
            "mcp__github__",
            "github",
        ];
        let f = filter(&r, "ws_fin", &[fin()], &k);
        assert_eq!(
            reasons(&f),
            [
                ("mcp__github__create_issue", "not_bound"),
                ("mcp__github__list", "not_bound")
            ]
        );
        assert_eq!(f.unregistered, keys(&k[2..]));
        let f = filter(&r, "ws_sup", &[sup()], &k[..2]);
        assert_eq!(f.allowed, keys(&k[..2]));
        assert!(f.unregistered.is_empty());
        assert_eq!(mcp_server_of("mcp__github__create_issue"), Some("github"));
        assert_eq!(mcp_server_of("mcp__a__b__c"), Some("a"));
        assert_eq!(mcp_server_of("mcp____x"), None);
        assert_eq!(mcp_server_of("github"), None);
        let r = Registry::build(
            vec![reg("asset_09", ToolKind::McpServer, "my__srv", "ns_tier1")],
            Unregistered::Allow,
            &h(),
        )
        .unwrap();
        assert_eq!(r.governing("mcp__my__srv__t").len(), 1);
        // Overlapping `__` splits: a server name ending or starting with `_` still governs its tools.
        for (server, key) in [
            ("srv_", "mcp__srv___t"),
            ("_srv", "mcp___srv__t"),
            ("a___b", "mcp__a___b__t"),
        ] {
            let r = Registry::build(
                vec![reg("asset_09", ToolKind::McpServer, server, "ns_tier1")],
                Unregistered::Allow,
                &h(),
            )
            .unwrap();
            assert_eq!(r.governing(key).len(), 1, "{server} {key}");
            let f = filter(&r, "ws_fin", &[fin()], &[key]);
            assert_eq!(reasons(&f), [(key, "not_bound")], "{server}");
        }
    }

    #[test]
    fn unregistered_follows_the_policy() {
        let f = filter(
            &registry(Unregistered::Allow),
            "ws_fin",
            &[fin()],
            &["get_weather"],
        );
        assert_eq!(
            (f.allowed.clone(), f.unregistered.clone()),
            (keys(&["get_weather"]), keys(&["get_weather"]))
        );
        let f = filter(
            &registry(Unregistered::Withhold),
            "ws_fin",
            &[fin()],
            &["get_weather"],
        );
        assert!(f.allowed.is_empty() && f.unregistered.is_empty());
        assert_eq!(
            f.withheld,
            [Withheld {
                key: "get_weather".into(),
                reason: "unregistered",
                asset_id: None,
                chain_failed: None
            }]
        );
    }

    #[test]
    fn any_passing_registration_allows() {
        let r = registry(Unregistered::Allow);
        // asset_01 (payroll) fails for Support, asset_03 (tier1) passes.
        let f = filter(&r, "ws_sup", &[sup()], &["refund_payment"]);
        assert_eq!(f.allowed, keys(&["refund_payment"]));
        let f = filter(&r, "ws_fin", &[fin()], &["refund_payment"]);
        assert_eq!(f.allowed, keys(&["refund_payment"]));
    }

    #[test]
    fn reasons_come_from_the_first_registration_in_asset_id_order() {
        let mut rs = regs();
        rs.reverse();
        let r = Registry::build(rs, Unregistered::Allow, &h()).unwrap();
        let nobody = who(&["ws_fin"], &[]);
        let f = filter(&r, "ws_fin", &[nobody], &["refund_payment"]);
        assert_eq!(
            f.withheld,
            [Withheld {
                key: "refund_payment".into(),
                reason: "no_grant",
                asset_id: Some("asset_01".into()),
                chain_failed: Some(0)
            }]
        );
    }

    #[test]
    fn empty_chain_withholds_registered_with_no_principal() {
        let f = filter(
            &registry(Unregistered::Allow),
            "ws_fin",
            &[],
            &["refund_payment", "get_weather"],
        );
        assert_eq!(reasons(&f), [("refund_payment", "no_principal")]);
        assert_eq!(f.withheld[0].asset_id.as_deref(), Some("asset_01"));
        assert_eq!(f.allowed, keys(&["get_weather"]));
        let f = filter(
            &registry(Unregistered::Withhold),
            "ws_fin",
            &[],
            &["get_weather"],
        );
        assert_eq!(reasons(&f), [("get_weather", "unregistered")]);
    }

    #[test]
    fn local_mode_allows_everything() {
        let hh = h();
        let k = keys(&["refund_payment", "", "get_weather", "mcp__github__x"]);
        let f = tool_filter(
            InstallMode::Local,
            &hh,
            &w(&hh),
            &registry(Unregistered::Withhold),
            "ws_default",
            &[],
            &k,
        );
        assert_eq!(f.allowed, k);
        assert!(f.withheld.is_empty() && f.unregistered.is_empty());
    }

    #[test]
    fn duplicate_keys_get_the_same_answer() {
        let r = registry(Unregistered::Allow);
        let f = filter(
            &r,
            "ws_sup",
            &[sup()],
            &[
                "get_weather",
                "mcp__github__x",
                "get_weather",
                "nope!",
                "nope!",
            ],
        );
        assert_eq!(f.allowed, keys(&["get_weather", "mcp__github__x"]));
        assert_eq!(f.unregistered, keys(&["get_weather"]));
        assert_eq!(reasons(&f), [("nope!", "invalid_tool")]);
    }

    #[test]
    fn registry_with_an_unknown_namespace_is_invalid() {
        let bad = [
            reg("asset_01", ToolKind::Tool, "t", "ns_gone"),
            reg("asset_01", ToolKind::Tool, "t", "cat_finance"),
            reg("asset_01", ToolKind::Tool, "t", "org_default"),
            reg("bad_01", ToolKind::Tool, "t", "ns_payroll"),
            reg("asset_", ToolKind::Tool, "t", "ns_payroll"),
            reg("asset_01", ToolKind::Tool, "bad name", "ns_gone"),
        ];
        for (i, b) in bad.into_iter().enumerate() {
            assert_eq!(
                Registry::build(vec![b], Unregistered::Allow, &h()).unwrap_err(),
                "invalid_registry",
                "case {i}"
            );
        }
        let dup = vec![
            reg("asset_01", ToolKind::Tool, "a", "ns_payroll"),
            reg("asset_01", ToolKind::Tool, "b", "ns_payroll"),
        ];
        assert!(Registry::build(dup, Unregistered::Allow, &h()).is_err());
        assert_eq!(registry(Unregistered::Allow).len(), 3);
        assert!(registry(Unregistered::Allow).skipped().is_empty());
    }

    #[test]
    fn a_name_invalid_for_its_kind_is_skipped_not_fatal() {
        let mut rs = regs();
        rs.extend([
            reg("asset_09", ToolKind::McpServer, "My Server", "ns_payroll"),
            reg("asset_08", ToolKind::McpServer, "a.b", "ns_payroll"),
            reg(
                "asset_07",
                ToolKind::McpServer,
                &"s".repeat(65),
                "ns_payroll",
            ),
            reg("asset_06", ToolKind::Tool, "bad name", "ns_payroll"),
        ]);
        for policy in [Unregistered::Allow, Unregistered::Withhold] {
            let r = Registry::build(rs.clone(), policy, &h()).unwrap();
            assert_eq!(r.len(), 3);
            assert_eq!(
                r.skipped(),
                ["asset_06", "asset_07", "asset_08", "asset_09"]
            );
            assert!(r.governing("mcp__a.b__x").is_empty());
            // The valid registrations still govern.
            let f = filter(&r, "ws_fin", &[], &["refund_payment", "mcp__a.b__x"]);
            assert!(f
                .withheld
                .iter()
                .any(|w| w.key == "refund_payment" && w.reason == "no_principal"));
            let skipped_tool = f.withheld.iter().find(|w| w.key == "mcp__a.b__x");
            match policy {
                Unregistered::Allow => {
                    assert!(skipped_tool.is_none());
                    assert_eq!(f.unregistered, keys(&["mcp__a.b__x"]));
                }
                Unregistered::Withhold => {
                    assert_eq!(skipped_tool.map(|w| w.reason), Some("unregistered"));
                }
            }
        }
    }

    #[test]
    fn a_withheld_tool_never_echoes_more_than_its_key() {
        let f = filter(
            &registry(Unregistered::Allow),
            "ws_fin",
            &[],
            &["refund_payment"],
        );
        let s = serde_json::to_string(&f).unwrap();
        assert_eq!(
            s,
            r#"{"allowed":[],"withheld":[{"key":"refund_payment","reason":"no_principal","asset_id":"asset_01","chain_failed":null}],"unregistered":[]}"#
        );
    }

    fn servers(r: &Registry, workspace: &str, chain: &[Principal2], k: &[&str]) -> ToolFilter {
        let hh = h();
        server_filter(
            InstallMode::Shared,
            &hh,
            &w(&hh),
            r,
            workspace,
            chain,
            &keys(k),
        )
    }

    #[test]
    fn an_unregistered_server_follows_the_policy_even_with_other_registrations() {
        let f = servers(
            &registry(Unregistered::Allow),
            "ws_fin",
            &[fin()],
            &["slack"],
        );
        assert_eq!(
            (f.allowed.clone(), f.unregistered.clone()),
            (keys(&["slack"]), keys(&["slack"]))
        );
        let f = servers(
            &registry(Unregistered::Withhold),
            "ws_fin",
            &[fin()],
            &["slack"],
        );
        assert_eq!(reasons(&f), [("slack", "unregistered")]);
        assert_eq!(f.withheld[0].asset_id, None);
    }

    #[test]
    fn a_registered_server_is_decided_by_its_registrations() {
        let r = registry(Unregistered::Withhold);
        let f = servers(&r, "ws_sup", &[sup()], &["github"]);
        assert_eq!(f.allowed, keys(&["github"]));
        assert!(f.unregistered.is_empty());
        let f = servers(&r, "ws_fin", &[fin()], &["github"]);
        assert_eq!(
            f.withheld,
            [Withheld {
                key: "github".into(),
                reason: "not_bound",
                asset_id: Some("asset_02".into()),
                chain_failed: Some(0)
            }]
        );
        let f = servers(&r, "ws_sup", &[], &["github", "slack"]);
        assert_eq!(
            reasons(&f),
            [("github", "no_principal"), ("slack", "unregistered")]
        );
        assert_eq!(f.withheld[0].asset_id.as_deref(), Some("asset_02"));
    }

    #[test]
    fn an_exact_tool_registration_of_the_server_must_pass_too() {
        let mut rs = regs();
        rs.push(reg(
            "asset_04",
            ToolKind::Tool,
            "mcp__github__delete_repo",
            "ns_payroll",
        ));
        // A passing second registration of the server does not excuse the failing exact one.
        rs.push(reg("asset_05", ToolKind::McpServer, "github", "ns_payroll"));
        let r = Registry::build(rs, Unregistered::Allow, &h()).unwrap();
        assert_eq!(
            servers(&r, "ws_fin", &[fin()], &["github"]).allowed,
            keys(&["github"])
        );
        let f = servers(&r, "ws_sup", &[sup()], &["github"]);
        assert_eq!(reasons(&f), [("github", "not_bound")]);
        assert_eq!(f.withheld[0].asset_id.as_deref(), Some("asset_04"));
        // Exact registrations only: the rest of the server's tools are unregistered (policy).
        let only = vec![reg("asset_04", ToolKind::Tool, "mcp__jira__x", "ns_tier1")];
        let r = Registry::build(only.clone(), Unregistered::Allow, &h()).unwrap();
        let f = servers(&r, "ws_sup", &[sup()], &["jira"]);
        assert_eq!(
            (f.allowed.clone(), f.unregistered.clone()),
            (keys(&["jira"]), keys(&["jira"]))
        );
        assert_eq!(
            reasons(&servers(&r, "ws_fin", &[fin()], &["jira"])),
            [("jira", "not_bound")]
        );
        let r = Registry::build(only, Unregistered::Withhold, &h()).unwrap();
        assert_eq!(
            reasons(&servers(&r, "ws_sup", &[sup()], &["jira"])),
            [("jira", "unregistered")]
        );
        // `mcp__jira__` names no tool of `jira`, and `mcp__jirax__y` is another server's.
        let r = Registry::build(
            vec![
                reg("asset_04", ToolKind::Tool, "mcp__jira__", "ns_payroll"),
                reg("asset_05", ToolKind::Tool, "mcp__jirax__y", "ns_payroll"),
            ],
            Unregistered::Allow,
            &h(),
        )
        .unwrap();
        assert_eq!(
            servers(&r, "ws_sup", &[sup()], &["jira"]).allowed,
            keys(&["jira"])
        );
    }

    #[test]
    fn server_splits_shadow_and_reach_as_tool_filter_does() {
        // `a` governs every tool of `a__b` (shortest split first), so `a__b`'s own registration governs nothing.
        let r = Registry::build(
            vec![
                reg("asset_01", ToolKind::McpServer, "a", "ns_tier1"),
                reg("asset_02", ToolKind::McpServer, "a__b", "ns_payroll"),
            ],
            Unregistered::Withhold,
            &h(),
        )
        .unwrap();
        assert_eq!(
            servers(&r, "ws_sup", &[sup()], &["a__b"]).allowed,
            keys(&["a__b"])
        );
        // A longer registered server reaches some tools of an unregistered one (`mcp__s__x__t`, `mcp__s___t`).
        for longer in ["s__x", "s_"] {
            let r = Registry::build(
                vec![reg("asset_03", ToolKind::McpServer, longer, "ns_payroll")],
                Unregistered::Allow,
                &h(),
            )
            .unwrap();
            assert_eq!(
                reasons(&servers(&r, "ws_sup", &[sup()], &["s"])),
                [("s", "not_bound")],
                "{longer}"
            );
            assert_eq!(
                servers(&r, "ws_fin", &[fin()], &["s"]).unregistered,
                keys(&["s"])
            );
        }
        // `s_x` reaches no tool of `s`.
        let r = Registry::build(
            vec![reg("asset_03", ToolKind::McpServer, "s_x", "ns_payroll")],
            Unregistered::Allow,
            &h(),
        )
        .unwrap();
        assert_eq!(
            servers(&r, "ws_sup", &[sup()], &["s"]).allowed,
            keys(&["s"])
        );
    }

    #[test]
    fn invalid_server_names_and_local_mode() {
        let r = registry(Unregistered::Allow);
        let long = "s".repeat(65);
        let f = servers(&r, "ws_fin", &[fin()], &["", "a.b", "a b", &long, "a:b"]);
        assert!(f.allowed.is_empty());
        assert!(f.withheld.iter().all(|x| x.reason == "invalid_tool"));
        assert_eq!(f.withheld.len(), 5);
        let hh = h();
        let k = keys(&["github", ""]);
        let f = server_filter(InstallMode::Local, &hh, &w(&hh), &r, "ws_default", &[], &k);
        assert_eq!(f.allowed, k);
    }

    struct Xorshift(u64);

    impl Xorshift {
        fn next(&mut self) -> u64 {
            self.0 ^= self.0 << 13;
            self.0 ^= self.0 >> 7;
            self.0 ^= self.0 << 17;
            self.0
        }
        fn below(&mut self, n: usize) -> usize {
            (self.next() % n as u64) as usize
        }
    }

    #[test]
    fn tool_filter_equals_ws_decide_per_registration() {
        const NS: [&str; 3] = ["ns_unassigned", "ns_payroll", "ns_tier1"];
        const SCOPES: [&str; 7] = [
            "org_default",
            "cat_legacy",
            "ns_unassigned",
            "cat_finance",
            "ns_payroll",
            "cat_support",
            "ns_tier1",
        ];
        const PRIVS: [Privilege; 4] = [
            Privilege::Browse,
            Privilege::Read,
            Privilege::Content,
            Privilege::Manage,
        ];
        const WS: [&str; 3] = ["ws_fin", "ws_sup", "ws_gone"];
        const NAMES: [&str; 4] = ["t0", "t1", "t2", "mcp__s0__x"];
        let hh = h();
        let ww = w(&hh);
        let mut rng = Xorshift(0x9e37_79b9_7f4a_7c15);
        for _ in 0..2_000 {
            let mut rs = Vec::new();
            for i in 0..rng.below(6) {
                let (kind, name) = if rng.below(4) == 0 {
                    (ToolKind::McpServer, "s0")
                } else {
                    (ToolKind::Tool, NAMES[rng.below(3)])
                };
                rs.push(reg(
                    &format!("asset_{:02}", 50 - i),
                    kind,
                    name,
                    NS[rng.below(3)],
                ));
            }
            let policy = if rng.below(2) == 0 {
                Unregistered::Allow
            } else {
                Unregistered::Withhold
            };
            let r = Registry::build(rs.clone(), policy, &hh).unwrap();
            let chain: Vec<Principal2> = (0..rng.below(3))
                .map(|_| {
                    let mut p = who(
                        &[WS[rng.below(2)]],
                        &(0..rng.below(3))
                            .map(|_| (SCOPES[rng.below(7)], PRIVS[rng.below(4)]))
                            .collect::<Vec<_>>(),
                    );
                    if rng.below(5) == 0 {
                        p.role = "admin".into();
                    }
                    p
                })
                .collect();
            let workspace = WS[rng.below(3)];
            let k = keys(&NAMES);
            let f = tool_filter(InstallMode::Shared, &hh, &ww, &r, workspace, &chain, &k);
            for key in &k {
                let mut governing: Vec<&ToolReg> = rs
                    .iter()
                    .filter(|g| g.kind == ToolKind::Tool && g.name == *key)
                    .collect();
                if governing.is_empty() {
                    governing = rs
                        .iter()
                        .filter(|g| {
                            g.kind == ToolKind::McpServer && mcp_server_of(key) == Some(&g.name)
                        })
                        .collect();
                }
                governing.sort_by(|a, b| a.asset_id.cmp(&b.asset_id));
                let allowed = f.allowed.contains(key);
                let withheld = f.withheld.iter().find(|x| &x.key == key);
                if governing.is_empty() {
                    assert_eq!(allowed, policy == Unregistered::Allow);
                    assert_eq!(f.unregistered.contains(key), allowed);
                    continue;
                }
                assert!(!f.unregistered.contains(key));
                if chain.is_empty() {
                    assert_eq!(withheld.unwrap().reason, "no_principal");
                    continue;
                }
                let ds: Vec<_> = governing
                    .iter()
                    .map(|g| {
                        ws_decide(
                            InstallMode::Shared,
                            &hh,
                            &ww,
                            workspace,
                            &g.namespace,
                            Privilege::Read,
                            &chain,
                        )
                    })
                    .collect();
                assert_eq!(allowed, ds.iter().any(|d| d.allowed), "{key}");
                if let Some(x) = withheld {
                    assert_eq!(x.reason, ds[0].reason);
                    assert_eq!(x.chain_failed, ds[0].chain_failed);
                    assert_eq!(x.asset_id.as_deref(), Some(governing[0].asset_id.as_str()));
                }
            }
        }
    }

    /// A server is allowed iff every tool it could expose is (checked over tool names that reach every registration
    /// the random registries can hold), and listed unregistered iff some such tool is.
    #[test]
    fn server_filter_equals_tool_filter_over_its_tools() {
        const SERVERS: [&str; 7] = ["s", "s_", "s__", "s__a", "s__a__b", "s_b", "t"];
        const EXACT: [&str; 4] = ["mcp__s__x", "mcp__s__a__y", "mcp__s_b__x", "mcp__s____zz"];
        const SUFFIXES: [&str; 16] = [
            "zz", "x", "y", "_zz", "__zz", "a__zz", "a__y", "a__b__zz", "_b__zz", "b__zz", "a__b",
            "__q", "_q", "a__q", "a__b__q", "_b__q",
        ];
        const NS: [&str; 3] = ["ns_unassigned", "ns_payroll", "ns_tier1"];
        let hh = h();
        let ww = w(&hh);
        let mut rng = Xorshift(0x2545_f491_4f6c_dd1d);
        for _ in 0..3_000 {
            let mut rs = Vec::new();
            for i in 0..rng.below(5) {
                let (kind, name) = if rng.below(2) == 0 {
                    (ToolKind::McpServer, SERVERS[rng.below(SERVERS.len())])
                } else {
                    (ToolKind::Tool, EXACT[rng.below(EXACT.len())])
                };
                rs.push(reg(
                    &format!("asset_{:02}", 40 - i),
                    kind,
                    name,
                    NS[rng.below(3)],
                ));
            }
            let policy = if rng.below(2) == 0 {
                Unregistered::Allow
            } else {
                Unregistered::Withhold
            };
            let r = Registry::build(rs, policy, &hh).unwrap();
            let chain = match rng.below(4) {
                0 => vec![],
                1 => vec![fin()],
                2 => vec![sup()],
                _ => vec![who(
                    &["ws_sup", "ws_fin"],
                    &[("org_default", Privilege::Read)],
                )],
            };
            let workspace = ["ws_fin", "ws_sup"][rng.below(2)];
            let s = keys(&SERVERS[..6]);
            let f = server_filter(InstallMode::Shared, &hh, &ww, &r, workspace, &chain, &s);
            for server in &s {
                let tools: Vec<String> = SUFFIXES
                    .iter()
                    .map(|t| format!("mcp__{server}__{t}"))
                    .collect();
                let tf = tool_filter(InstallMode::Shared, &hh, &ww, &r, workspace, &chain, &tools);
                assert_eq!(
                    f.allowed.contains(server),
                    tf.withheld.is_empty(),
                    "{server} {tf:?}"
                );
                if f.allowed.contains(server) {
                    assert_eq!(
                        f.unregistered.contains(server),
                        !tf.unregistered.is_empty(),
                        "{server}"
                    );
                }
            }
        }
    }
}
