//! The application use list: which tools, MCP servers and skills an application's agents may use.
//!
//! The use list is not ownership. It is the set of explicit grants from resources (one owner each) to an
//! application's service principal, narrowed by the workspace's bindings and policy (the existing tool gate decides
//! those first, and its denial always wins), then narrowed again per registered agent. Rules:
//!
//! - Any applicable deny wins: a key the inner decider withholds stays withheld, whatever the list says.
//! - An empty granted set is deny-all, never "inherit".
//! - An agent can only narrow: its list is intersected with the application's; entries outside it are ignored and
//!   reported, never added. An agent with an empty list may use nothing.
//! - A grant recorded for another workspace or organization never counts; a request from another workspace or
//!   organization is denied in both modes (it is a scope violation, not a use-list finding).
//! - `observe` (the default for every application) turns a use-list denial into `would_deny`: the call proceeds
//!   exactly as before and the host writes a content-free decision record. `enforce` withholds it.
//!
//! - A CapMesh-managed resource (a `capabilities` entry keyed by its grant id, written by the CapMesh sync) narrows
//!   the answer further with the vendored contract (`cc_capmesh::asset::state_verdict`): `suspended`, `withdrawn`,
//!   `rejected` and states CapMesh never reported are a hard deny in **both** modes (a kill switch is never
//!   observed); `degraded` and `pending_approval` follow the mode; `deprecated` allows with a flag. A capability
//!   whose registry is stale beyond the host's `max_stale` is `capmesh_unavailable` in `enforce` and skipped in
//!   `observe` (a hard-deny state still stands). Keys without a CapMesh entry decide exactly as before.
//!
//! Every answer carries the reason code, an explanation and the contributing versions (policy-resolution contract).
use crate::tool_gate::{ToolDecider, ToolVerdict};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};

/// The modes, in display order (the options endpoint serves this fixed set).
pub const MODES: [&str; 2] = ["observe", "enforce"];
/// The resource kinds a use list holds.
pub const KINDS: [&str; 3] = ["tool", "mcp_server", "skill"];
/// The most grants one list holds.
pub const MAX_GRANTS: usize = 2_000;
/// The most registered agents with a narrowing.
pub const MAX_AGENTS: usize = 100;

/// How a use-list denial is applied.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UseMode {
    /// Record `would_deny`, change nothing (default).
    #[default]
    Observe,
    /// Withhold.
    Enforce,
}

impl UseMode {
    /// `observe` | `enforce`; anything else is `None`.
    pub fn parse(s: &str) -> Option<UseMode> {
        match s {
            "observe" => Some(UseMode::Observe),
            "enforce" => Some(UseMode::Enforce),
            _ => None,
        }
    }

    fn as_str(self) -> &'static str {
        match self {
            UseMode::Observe => "observe",
            UseMode::Enforce => "enforce",
        }
    }
}

/// A resource kind.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UseKind {
    /// A registered tool (`kind: tool` asset); key = its name.
    Tool,
    /// A registered MCP server (`mcp_server` asset); covers `mcp__<name>__<tool>`.
    McpServer,
    /// A skill asset; decided by name.
    Skill,
}

impl UseKind {
    /// `tool` | `mcp_server` | `skill`.
    pub fn parse(s: &str) -> Option<UseKind> {
        match s {
            "tool" => Some(UseKind::Tool),
            "mcp_server" => Some(UseKind::McpServer),
            "skill" => Some(UseKind::Skill),
            _ => None,
        }
    }

    fn as_str(self) -> &'static str {
        match self {
            UseKind::Tool => "tool",
            UseKind::McpServer => "mcp_server",
            UseKind::Skill => "skill",
        }
    }
}

/// One explicit grant of a resource to the application's service principal.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct UseGrant {
    /// The resource kind.
    pub kind: UseKind,
    /// The resource name (tool name, server name, skill name).
    pub name: String,
    /// The resource's asset id.
    #[serde(default)]
    pub asset_id: Option<String>,
    /// The workspace the grant was recorded for (the application's).
    pub workspace: String,
    /// The organization the grant was recorded for.
    pub org: String,
}

impl UseGrant {
    fn id(&self) -> String {
        format!("{}:{}", self.kind.as_str(), self.name)
    }
}

/// An application's use list as the store supplies it (facts, never extra allow rules).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct UseList {
    /// The application id.
    pub application: String,
    /// The application's workspace.
    pub workspace: String,
    /// The application's organization.
    pub org: String,
    /// observe | enforce.
    #[serde(default)]
    pub mode: UseMode,
    /// The use-list version (mode and narrowing changes bump it).
    #[serde(default)]
    pub version: u64,
    /// The catalog version the grants were read at.
    #[serde(default)]
    pub grants_version: u64,
    /// The explicit grants.
    #[serde(default)]
    pub grants: Vec<UseGrant>,
    /// Per registered agent: the `kind:name` ids it keeps (absent agent = the application's list unchanged).
    #[serde(default)]
    pub agents: BTreeMap<String, Vec<String>>,
    /// The host could not read the list's facts (grants, narrowing); `mode` is the last known one. `observe` then
    /// skips the use list (outcomes unchanged, nothing recorded); `enforce` fails closed (`use_list_unavailable`).
    #[serde(default)]
    pub facts_unavailable: bool,
    /// The application has more than one registered agent and the caller is an embedded tool check: a check that
    /// names no agent is `agent_required` (withheld in `enforce`, would-deny in `observe`). The proxy and the MCP
    /// gateway never set it.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub require_agent: bool,
    /// CapMesh lifecycle facts per grant id (`kind:name`), for CapMesh-managed resources only (absent = unmanaged).
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub capabilities: BTreeMap<String, CapFact>,
}

/// The CapMesh lifecycle fact of one managed resource, as the CapMesh sync last read it.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CapFact {
    /// CapMesh lifecycle state (`active`, `deprecated`, `degraded`, `pending_approval`, `suspended`, `withdrawn`,
    /// `rejected`; anything else is `capability_unknown`).
    pub state: String,
    /// The CapMesh registry generation the state was read at.
    #[serde(default)]
    pub generation: u64,
    /// The host lets degraded versions be used (flagged).
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub allow_degraded: bool,
    /// The registry could not be read for longer than the host's `max_stale`.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub stale: bool,
}

/// The CapMesh reason codes this crate adds to the closed list (`capability_deprecated` is a flag only).
pub const CAPABILITY_REASONS: [&str; 8] = [
    "capability_suspended",
    "capability_withdrawn",
    "capability_rejected",
    "capability_unknown",
    "capability_degraded",
    "capability_not_approved",
    "capmesh_unavailable",
    "capability_deprecated",
];

fn static_reason(r: &str) -> &'static str {
    CAPABILITY_REASONS.iter().copied().find(|c| *c == r).unwrap_or("capability_unknown")
}

/// The grant ids a key could fall under (the candidates [`match_key`] tries), for the capability check.
fn candidate_ids(kind: Option<UseKind>, key: &str) -> Vec<String> {
    match kind {
        Some(UseKind::Skill) => return vec![format!("skill:{key}")],
        Some(UseKind::McpServer) => return vec![format!("mcp_server:{key}")],
        _ => {}
    }
    let mut out = vec![format!("tool:{key}")];
    if let Some(rest) = key.strip_prefix("mcp__") {
        for (i, _) in rest.match_indices("__") {
            if i > 0 {
                out.push(format!("mcp_server:{}", &rest[..i]));
            }
        }
    }
    out
}

/// What the CapMesh facts say about a key before the use-list match.
enum CapCheck {
    /// No managed candidate, or nothing to add.
    None,
    /// Denied in both modes.
    Hard(&'static str),
    /// Follows the mode once the key is otherwise allowed.
    Soft(&'static str),
    /// Allowed with a flag.
    Flag(&'static str),
}

fn cap_check(caps: &BTreeMap<String, CapFact>, mode: UseMode, kind: Option<UseKind>, key: &str) -> CapCheck {
    if caps.is_empty() {
        return CapCheck::None;
    }
    let facts: Vec<&CapFact> = candidate_ids(kind, key).iter().filter_map(|id| caps.get(id)).collect();
    let mut out = CapCheck::None;
    // hard deny first: a suspension stands even when the registry is stale (held before the outage)
    for f in &facts {
        let (v, _) = cc_capmesh::asset::state_verdict(&f.state, f.allow_degraded);
        if v.effect == "hard_deny" {
            return CapCheck::Hard(static_reason(v.reason.as_deref().unwrap_or("capability_unknown")));
        }
    }
    for f in &facts {
        if f.stale {
            return match mode {
                UseMode::Enforce => CapCheck::Hard("capmesh_unavailable"),
                UseMode::Observe => CapCheck::None,
            };
        }
        let (v, _) = cc_capmesh::asset::state_verdict(&f.state, f.allow_degraded);
        match (v.effect.as_str(), v.reason.as_deref()) {
            ("soft_deny", Some(r)) => out = CapCheck::Soft(static_reason(r)),
            ("allow", Some(r)) if matches!(out, CapCheck::None) => out = CapCheck::Flag(static_reason(r)),
            _ => {}
        }
    }
    out
}

fn name_ok(s: &str) -> bool {
    (1..=128).contains(&s.len()) && s.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'-'))
}

fn id_ok(s: &str) -> bool {
    (1..=64).contains(&s.len()) && s.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
}

impl UseList {
    /// Shape checks; errors are fixed codes and never echo input.
    pub fn validate(&self) -> Result<(), &'static str> {
        if !id_ok(&self.application) || !id_ok(&self.workspace) || !id_ok(&self.org) {
            return Err("invalid_use_list");
        }
        if self.grants.len() > MAX_GRANTS {
            return Err("use_list_too_large");
        }
        if self.agents.len() > MAX_AGENTS {
            return Err("use_list_too_large");
        }
        for g in &self.grants {
            if !name_ok(&g.name) || !id_ok(&g.workspace) || !id_ok(&g.org) {
                return Err("invalid_use_grant");
            }
            if g.asset_id.as_deref().is_some_and(|a| !id_ok(a)) {
                return Err("invalid_use_grant");
            }
        }
        if self.capabilities.len() > MAX_GRANTS {
            return Err("use_list_too_large");
        }
        for (id, c) in &self.capabilities {
            let ok = id.split_once(':').is_some_and(|(k, n)| UseKind::parse(k).is_some() && name_ok(n));
            if !ok || c.state.is_empty() || c.state.len() > 32 || !c.state.bytes().all(|b| b.is_ascii_lowercase() || b == b'_') {
                return Err("invalid_capability_fact");
            }
        }
        for (agent, keep) in &self.agents {
            if !id_ok(agent) || keep.len() > MAX_GRANTS {
                return Err("invalid_agent_narrowing");
            }
            for k in keep {
                let Some((kind, name)) = k.split_once(':') else {
                    return Err("invalid_agent_narrowing");
                };
                if UseKind::parse(kind).is_none() || !name_ok(name) {
                    return Err("invalid_agent_narrowing");
                }
            }
        }
        Ok(())
    }

    /// The grants that count: recorded for this list's own workspace and organization.
    fn counted(&self) -> impl Iterator<Item = &UseGrant> {
        self.grants.iter().filter(move |g| g.workspace == self.workspace && g.org == self.org)
    }

    /// The effective set for `agent` (None: the application): grant ids, plus the agent entries ignored because
    /// they would widen.
    pub fn effective(&self, agent: Option<&str>) -> (BTreeSet<String>, Vec<String>) {
        let app: BTreeSet<String> = self.counted().map(UseGrant::id).collect();
        let Some(keep) = agent.and_then(|a| self.agents.get(a)) else {
            return (app, Vec::new());
        };
        let mut ignored = Vec::new();
        let mut out = BTreeSet::new();
        for k in keep {
            if app.contains(k) {
                out.insert(k.clone());
            } else {
                ignored.push(k.clone());
            }
        }
        (out, ignored)
    }
}

/// A use-list verdict.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum UseVerdict {
    /// On the list.
    Allow,
    /// Withheld, with the reason.
    Deny(&'static str),
    /// `observe`: `enforce` would withhold for this reason; the call proceeds.
    WouldDeny(&'static str),
}

/// A decision with its explanation.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct UseDecision {
    /// The verdict.
    pub verdict: UseVerdict,
    /// The grant id that matched, when one did.
    pub matched: Option<String>,
    /// A human-readable explanation (no input echoed beyond the key-shaped grant id).
    pub explanation: &'static str,
    /// An allowed but flagged CapMesh state (`capability_deprecated`, or `capability_degraded` when allowed).
    pub flag: Option<&'static str>,
}

impl UseDecision {
    /// The JSON answer: `{verdict, reason, matched, explanation, mode, versions}`.
    pub fn json(&self, list: &UseList) -> Value {
        let (verdict, reason) = match self.verdict {
            UseVerdict::Allow => ("allow", None),
            UseVerdict::Deny(r) => ("deny", Some(r)),
            UseVerdict::WouldDeny(r) => ("would_deny", Some(r)),
        };
        let mut out = json!({"verdict": verdict, "reason": reason, "matched": self.matched, "explanation": self.explanation,
               "mode": list.mode.as_str(),
               "versions": {"use_list": list.version, "grants": list.grants_version}});
        if let Some(f) = self.flag {
            out["flag"] = json!(f);
        }
        out
    }
}

/// A set of grant ids (`kind:name`) a decision looks keys up in: the store's plain set, or a signed bundle's salted
/// digests (cc-embed), so the same decision runs on both sides.
pub trait GrantLookup {
    /// Whether the grant id is in the set.
    fn has(&self, id: &str) -> bool;
    /// Whether the set is empty.
    fn is_empty(&self) -> bool;
}

impl GrantLookup for BTreeSet<String> {
    fn has(&self, id: &str) -> bool {
        self.contains(id)
    }
    fn is_empty(&self) -> bool {
        BTreeSet::is_empty(self)
    }
}

/// The grant id a key falls under: an exact tool, else `mcp__<server>__<tool>`'s server (longest granted match).
fn match_key(set: &dyn GrantLookup, kind: Option<UseKind>, key: &str) -> Option<String> {
    match kind {
        Some(UseKind::Skill) => {
            let id = format!("skill:{key}");
            return set.has(&id).then_some(id);
        }
        Some(UseKind::McpServer) => {
            let id = format!("mcp_server:{key}");
            return set.has(&id).then_some(id);
        }
        _ => {}
    }
    let id = format!("tool:{key}");
    if set.has(&id) {
        return Some(id);
    }
    let rest = key.strip_prefix("mcp__")?;
    // a server name may itself hold `__`: try every split, longest server first
    let mut best: Option<String> = None;
    for (i, _) in rest.match_indices("__") {
        let id = format!("mcp_server:{}", &rest[..i]);
        if i > 0 && set.has(&id) {
            best = Some(id);
        }
    }
    best
}

/// The facts of a use list a decision needs, however they are held (plain or digested).
pub struct UseFacts<'a> {
    /// The list's workspace.
    pub workspace: &'a str,
    /// The list's organization.
    pub org: &'a str,
    /// observe | enforce.
    pub mode: UseMode,
    /// The facts could not be read.
    pub facts_unavailable: bool,
    /// The application's counted grants.
    pub app: &'a dyn GrantLookup,
    /// The requesting agent's kept grants, when the agent has a narrowing.
    pub agent_keep: Option<&'a dyn GrantLookup>,
    /// No agent was named although the application requires one (see [`UseList::require_agent`]).
    pub agent_missing: bool,
    /// CapMesh lifecycle facts per grant id (see [`UseList::capabilities`]); `None` = no managed resources.
    pub capabilities: Option<&'a BTreeMap<String, CapFact>>,
}

/// The decision over [`UseFacts`]: the single rule both the store's list ([`use_decide`]) and the embedded bundle use.
pub fn decide_facts(f: &UseFacts<'_>, workspace: &str, org: &str, kind: Option<UseKind>, key: &str) -> UseDecision {
    if workspace != f.workspace {
        return UseDecision {
            verdict: UseVerdict::Deny("cross_workspace"),
            matched: None,
            explanation: "The application belongs to another workspace; its grants never apply here.",
            flag: None,
        };
    }
    if org != f.org {
        return UseDecision {
            verdict: UseVerdict::Deny("cross_org"),
            matched: None,
            explanation: "The application belongs to another organization; its grants never apply here.",
            flag: None,
        };
    }
    let cap = f.capabilities.map_or(CapCheck::None, |c| cap_check(c, f.mode, kind, key));
    if let CapCheck::Hard(reason) = cap {
        return UseDecision {
            verdict: UseVerdict::Deny(reason),
            matched: None,
            explanation: if reason == "capmesh_unavailable" {
                "The CapMesh registry has been unreachable beyond its staleness limit; in enforce the call fails closed."
            } else {
                "CapMesh suspended, withdrew or rejected this capability (or never reported it): a kill switch is denied in observe and enforce."
            },
            flag: None,
        };
    }
    if f.facts_unavailable {
        return match f.mode {
            UseMode::Observe => UseDecision {
                verdict: UseVerdict::Allow,
                matched: None,
                explanation: "The use list could not be read; in observe it is skipped and nothing changes.",
                flag: None,
            },
            UseMode::Enforce => UseDecision {
                verdict: UseVerdict::Deny("use_list_unavailable"),
                matched: None,
                explanation: "The use list could not be read; in enforce the call fails closed.",
                flag: None,
            },
        };
    }
    let soft = |reason: &'static str, explanation: &'static str| UseDecision {
        verdict: match f.mode {
            UseMode::Observe => UseVerdict::WouldDeny(reason),
            UseMode::Enforce => UseVerdict::Deny(reason),
        },
        matched: None,
        explanation,
        flag: None,
    };
    if f.agent_missing {
        return soft("agent_required", "The application has several registered agents: the call must name its agent.");
    }
    if f.app.is_empty() {
        return soft("use_list_empty", "The application has no explicit grants: an empty use list allows nothing.");
    }
    let Some(matched) = match_key(f.app, kind, key) else {
        return soft("not_in_use_list", "The resource is not granted to the application.");
    };
    if let Some(keep) = f.agent_keep {
        if !keep.has(&matched) {
            return soft("agent_narrowed", "The application grants it, but this agent's list removes it.");
        }
    }
    match cap {
        CapCheck::Soft(reason) => UseDecision {
            matched: Some(matched),
            ..soft(reason, "Granted, but CapMesh reports the capability as degraded or not approved; it follows the use-list mode.")
        },
        CapCheck::Flag(flag) => UseDecision {
            verdict: UseVerdict::Allow,
            matched: Some(matched),
            explanation: "Granted to the application explicitly and kept by the agent; CapMesh flags the capability.",
            flag: Some(flag),
        },
        _ => UseDecision {
            verdict: UseVerdict::Allow,
            matched: Some(matched),
            explanation: "Granted to the application explicitly and kept by the agent.",
            flag: None,
        },
    }
}

/// A tool verdict narrowed by a use-list decision: a withheld verdict always stands (deny wins); `Deny` withholds;
/// `WouldDeny` keeps the verdict and sets `would_deny` (unless governance already set one).
pub fn apply_use(v: ToolVerdict, d: &UseDecision) -> ToolVerdict {
    if !v.allowed {
        return v;
    }
    match d.verdict {
        UseVerdict::Allow => v,
        UseVerdict::Deny(reason) => ToolVerdict { allowed: false, reason, chain_failed: None, would_deny: None, ..v },
        UseVerdict::WouldDeny(reason) => {
            if v.would_deny.is_some() {
                v
            } else {
                ToolVerdict { would_deny: Some(reason), ..v }
            }
        }
    }
}

/// Decide `key` for an application (and optionally one of its agents) in `workspace` / `org`.
pub fn use_decide(
    list: &UseList,
    workspace: &str,
    org: &str,
    agent: Option<&str>,
    kind: Option<UseKind>,
    key: &str,
) -> UseDecision {
    let (app, _) = list.effective(None);
    let keep = agent.filter(|a| list.agents.contains_key(*a)).map(|a| list.effective(Some(a)).0);
    let f = UseFacts {
        workspace: &list.workspace,
        org: &list.org,
        mode: list.mode,
        facts_unavailable: list.facts_unavailable,
        app: &app,
        agent_keep: keep.as_ref().map(|k| k as &dyn GrantLookup),
        agent_missing: list.require_agent && agent.is_none(),
        capabilities: Some(&list.capabilities),
    };
    decide_facts(&f, workspace, org, kind, key)
}

/// A tool decider narrowed by an application's use list: the inner decider (grants, bindings, governance) decides
/// first and its withholding always wins; an allowed key off the list is withheld (`enforce`) or keeps its verdict
/// with `would_deny` set (`observe`, unless governance already set one).
pub struct UseListDecider<D: ToolDecider> {
    inner: D,
    list: UseList,
    workspace: String,
    agent: Option<String>,
}

impl<D: ToolDecider> UseListDecider<D> {
    /// Narrow `inner` for requests in `workspace` by `list` (and `agent`'s narrowing when it has one).
    pub fn new(inner: D, list: UseList, workspace: &str, agent: Option<&str>) -> Self {
        UseListDecider { inner, list, workspace: workspace.to_owned(), agent: agent.map(str::to_owned) }
    }
}

impl<D: ToolDecider> ToolDecider for UseListDecider<D> {
    fn decide(&self, key: &str) -> ToolVerdict {
        let v = self.inner.decide(key);
        let org = self.list.org.clone();
        let d = use_decide(&self.list, &self.workspace, &org, self.agent.as_deref(), None, key);
        apply_use(v, &d)
    }

    fn decide_server(&self, server: &str) -> ToolVerdict {
        let v = self.inner.decide_server(server);
        let org = self.list.org.clone();
        let d = use_decide(&self.list, &self.workspace, &org, self.agent.as_deref(), Some(UseKind::McpServer), server);
        apply_use(v, &d)
    }
}

/// The options the UI renders as fixed sets.
pub fn options() -> Value {
    json!({"modes": MODES, "kinds": KINDS, "default_mode": "observe",
           "reasons": ["use_list_empty", "not_in_use_list", "agent_narrowed", "cross_workspace", "cross_org",
                       "use_list_unavailable", "agent_required"],
           "capability_reasons": CAPABILITY_REASONS,
           "capability_states": ["active", "deprecated", "degraded", "pending_approval", "suspended", "withdrawn", "rejected"],
           "mode_help": {
               "observe": "Calls proceed unchanged; a call outside the list writes a content-free would-deny record.",
               "enforce": "A call outside the list is withheld with a notice; calls on the list are unchanged."}})
}

/// The effective list for display: each grant with whether the agent keeps it.
pub fn resolve(list: &UseList, agent: Option<&str>) -> Value {
    let (eff, ignored) = list.effective(agent);
    let grants: Vec<Value> = list
        .grants
        .iter()
        .map(|g| {
            let counted = g.workspace == list.workspace && g.org == list.org;
            json!({"id": g.id(), "kind": g.kind.as_str(), "name": g.name, "asset_id": g.asset_id,
                   "counted": counted, "effective": eff.contains(&g.id())})
        })
        .collect();
    json!({"application": list.application, "agent": agent, "mode": list.mode.as_str(), "grants": grants,
           "effective": eff, "ignored_widening": ignored, "deny_all": eff.is_empty(),
           "versions": {"use_list": list.version, "grants": list.grants_version}})
}

/// The most skills one `use_list_skills` request decides.
pub const MAX_SKILLS: usize = 2_000;

/// The skills gate (`use_list_skills`: `{list, workspace, org, agent?, skills: [name]}`): each skill's verdict and
/// whether it is delivered. `enforce` withholds a denied skill; `observe` delivers every skill and flags the ones
/// `enforce` would withhold (`would_deny`). Answer: `{mode, versions, skills: [{name, verdict, reason, matched,
/// explanation, delivered}], delivered, withheld, would_deny}`.
fn skills(list: &UseList, input: &Value, agent: Option<&str>) -> Result<Value, &'static str> {
    let s = |k: &str| input.get(k).and_then(Value::as_str).ok_or("invalid_use_request");
    let (workspace, org) = (s("workspace")?, s("org")?);
    let names = input.get("skills").and_then(Value::as_array).ok_or("invalid_use_request")?;
    if names.len() > MAX_SKILLS {
        return Err("use_list_too_large");
    }
    let mut out = Vec::with_capacity(names.len());
    let (mut delivered, mut withheld, mut would) = (0u64, 0u64, 0u64);
    for n in names {
        let name = n.as_str().filter(|n| name_ok(n)).ok_or("invalid_use_request")?;
        let d = use_decide(list, workspace, org, agent, Some(UseKind::Skill), name);
        let give = !matches!(d.verdict, UseVerdict::Deny(_));
        match d.verdict {
            UseVerdict::Deny(_) => withheld += 1,
            UseVerdict::WouldDeny(_) => would += 1,
            UseVerdict::Allow => {}
        }
        if give {
            delivered += 1;
        }
        let mut j = d.json(list);
        j["name"] = json!(name);
        j["delivered"] = json!(give);
        if let Some(o) = j.as_object_mut() {
            o.remove("mode");
            o.remove("versions");
        }
        out.push(j);
    }
    Ok(json!({"mode": list.mode.as_str(), "versions": {"use_list": list.version, "grants": list.grants_version},
              "skills": out, "delivered": delivered, "withheld": withheld, "would_deny": would}))
}

/// The JSON actions (`application_config` op of cc-embed): `use_list_options`, `use_list_validate` (`{list}`),
/// `use_list_resolve` (`{list, agent?}`), `use_list_decide` (`{list, workspace, org, agent?, kind?, key}`) and
/// `use_list_narrow` (`{list, agent, keep}`: the agent's narrowing, refused when it would widen).
pub fn call(action: &str, input: Value) -> Result<Value, &'static str> {
    if action == "use_list_options" {
        return Ok(options());
    }
    let list: UseList = serde_json::from_value(input.get("list").cloned().ok_or("invalid_use_list")?)
        .map_err(|_| "invalid_use_list")?;
    list.validate()?;
    let agent = match input.get("agent") {
        None | Some(Value::Null) => None,
        Some(Value::String(a)) if id_ok(a) => Some(a.as_str()),
        _ => return Err("invalid_agent_id"),
    };
    match action {
        "use_list_validate" => Ok(json!({"list": list})),
        "use_list_resolve" => Ok(resolve(&list, agent)),
        "use_list_decide" => {
            let s = |k: &str| input.get(k).and_then(Value::as_str).ok_or("invalid_use_request");
            let key = s("key")?;
            if !name_ok(key) {
                return Err("invalid_use_request");
            }
            let kind = match input.get("kind") {
                None | Some(Value::Null) => None,
                Some(Value::String(k)) => Some(UseKind::parse(k).ok_or("invalid_use_kind")?),
                _ => return Err("invalid_use_kind"),
            };
            Ok(use_decide(&list, s("workspace")?, s("org")?, agent, kind, key).json(&list))
        }
        "use_list_skills" => skills(&list, &input, agent),
        "use_list_narrow" => {
            let agent = agent.ok_or("invalid_agent_id")?;
            let keep: Vec<String> = serde_json::from_value(input.get("keep").cloned().ok_or("invalid_agent_narrowing")?)
                .map_err(|_| "invalid_agent_narrowing")?;
            let mut next = list.clone();
            next.agents.insert(agent.to_owned(), keep);
            next.validate()?;
            let (_, ignored) = next.effective(Some(agent));
            if !ignored.is_empty() {
                return Err("agent_cannot_widen");
            }
            Ok(json!({"agents": next.agents}))
        }
        _ => Err("unknown_action"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tool_gate::MapDecider;
    use std::collections::HashMap;

    fn g(kind: UseKind, name: &str) -> UseGrant {
        UseGrant { kind, name: name.into(), asset_id: None, workspace: "ws_a".into(), org: "org_a".into() }
    }

    fn list(mode: UseMode, grants: Vec<UseGrant>) -> UseList {
        UseList {
            application: "app_1".into(),
            workspace: "ws_a".into(),
            org: "org_a".into(),
            mode,
            version: 2,
            grants_version: 7,
            grants,
            agents: BTreeMap::new(),
            facts_unavailable: false,
            require_agent: false,
            capabilities: BTreeMap::new(),
        }
    }

    #[test]
    fn unreadable_facts_skip_in_observe_and_fail_closed_in_enforce() {
        let inner = MapDecider::new(HashMap::new(), ToolVerdict::allow("grant"));
        let mut l = list(UseMode::Observe, vec![]);
        l.facts_unavailable = true;
        let d = UseListDecider::new(&inner, l.clone(), "ws_a", None);
        assert_eq!(d.decide("anything"), inner.decide("anything"));
        l.mode = UseMode::Enforce;
        let d = UseListDecider::new(&inner, l, "ws_a", None);
        let v = d.decide("anything");
        assert!(!v.allowed);
        assert_eq!(v.reason, "use_list_unavailable");
    }

    fn dec(l: &UseList, agent: Option<&str>, key: &str) -> UseVerdict {
        use_decide(l, "ws_a", "org_a", agent, None, key).verdict
    }

    #[test]
    fn granted_tool_and_server_allow() {
        let l = list(UseMode::Enforce, vec![g(UseKind::Tool, "search"), g(UseKind::McpServer, "github")]);
        assert_eq!(dec(&l, None, "search"), UseVerdict::Allow);
        assert_eq!(dec(&l, None, "mcp__github__create_issue"), UseVerdict::Allow);
        assert_eq!(dec(&l, None, "mcp__gitlab__x"), UseVerdict::Deny("not_in_use_list"));
        assert_eq!(dec(&l, None, "other"), UseVerdict::Deny("not_in_use_list"));
    }

    #[test]
    fn empty_set_is_deny_all() {
        let l = list(UseMode::Enforce, vec![]);
        assert_eq!(dec(&l, None, "search"), UseVerdict::Deny("use_list_empty"));
        let l = list(UseMode::Observe, vec![]);
        assert_eq!(dec(&l, None, "search"), UseVerdict::WouldDeny("use_list_empty"));
    }

    #[test]
    fn observe_produces_would_deny_not_deny() {
        let l = list(UseMode::Observe, vec![g(UseKind::Tool, "search")]);
        assert_eq!(dec(&l, None, "delete_repo"), UseVerdict::WouldDeny("not_in_use_list"));
        assert_eq!(dec(&l, None, "search"), UseVerdict::Allow);
    }

    #[test]
    fn agent_can_only_narrow() {
        let mut l = list(UseMode::Enforce, vec![g(UseKind::Tool, "search"), g(UseKind::Tool, "fetch")]);
        l.agents.insert("bot".into(), vec!["tool:search".into(), "tool:delete".into()]);
        assert_eq!(dec(&l, Some("bot"), "search"), UseVerdict::Allow);
        assert_eq!(dec(&l, Some("bot"), "fetch"), UseVerdict::Deny("agent_narrowed"));
        // the widening entry is ignored, never added
        assert_eq!(dec(&l, Some("bot"), "delete"), UseVerdict::Deny("not_in_use_list"));
        let (_, ignored) = l.effective(Some("bot"));
        assert_eq!(ignored, vec!["tool:delete".to_string()]);
        // other agents keep the application's list
        assert_eq!(dec(&l, Some("other"), "fetch"), UseVerdict::Allow);
        // an agent with an empty list may use nothing
        l.agents.insert("mute".into(), vec![]);
        assert_eq!(dec(&l, Some("mute"), "search"), UseVerdict::Deny("agent_narrowed"));
        // the narrow action refuses widening
        let input = json!({"list": l, "agent": "bot", "keep": ["tool:search", "tool:nope"]});
        assert_eq!(call("use_list_narrow", input), Err("agent_cannot_widen"));
    }

    #[test]
    fn cross_workspace_and_org_denied_in_both_modes() {
        for mode in [UseMode::Observe, UseMode::Enforce] {
            let l = list(mode, vec![g(UseKind::Tool, "search")]);
            assert_eq!(use_decide(&l, "ws_b", "org_a", None, None, "search").verdict, UseVerdict::Deny("cross_workspace"));
            assert_eq!(use_decide(&l, "ws_a", "org_b", None, None, "search").verdict, UseVerdict::Deny("cross_org"));
        }
        // a grant recorded for another workspace never counts
        let mut foreign = g(UseKind::Tool, "search");
        foreign.workspace = "ws_b".into();
        let l = list(UseMode::Enforce, vec![foreign]);
        assert_eq!(dec(&l, None, "search"), UseVerdict::Deny("use_list_empty"));
    }

    #[test]
    fn deny_wins_and_observe_keeps_verdict() {
        let mut v = HashMap::new();
        v.insert("search".to_string(), ToolVerdict::withhold("no_grant"));
        v.insert("fetch".to_string(), ToolVerdict::allow("grant"));
        v.insert("other".to_string(), ToolVerdict::allow("grant"));
        let inner = MapDecider::new(v, ToolVerdict::allow("grant"));
        // inner withholds "search" although the list grants it: deny wins
        let l = list(UseMode::Enforce, vec![g(UseKind::Tool, "search"), g(UseKind::Tool, "fetch")]);
        let d = UseListDecider::new(&inner, l.clone(), "ws_a", None);
        assert_eq!(d.decide("search").reason, "no_grant");
        assert!(d.decide("fetch").allowed);
        let o = d.decide("other");
        assert!(!o.allowed);
        assert_eq!(o.reason, "not_in_use_list");
        // observe: identical verdict except would_deny
        let mut lo = l;
        lo.mode = UseMode::Observe;
        let d = UseListDecider::new(&inner, lo, "ws_a", None);
        let o = d.decide("other");
        assert_eq!(o, ToolVerdict { would_deny: Some("not_in_use_list"), ..inner.decide("other") });
        assert_eq!(d.decide("fetch"), inner.decide("fetch"));
    }

    #[test]
    fn skills_gate_withholds_in_enforce_and_flags_in_observe() {
        let mut l = list(UseMode::Enforce, vec![g(UseKind::Skill, "summarise"), g(UseKind::Skill, "triage")]);
        l.agents.insert("bot".into(), vec!["skill:triage".into()]);
        let req = |l: &UseList, agent: Option<&str>| {
            call("use_list_skills", json!({"list": l, "workspace": "ws_a", "org": "org_a", "agent": agent,
                                           "skills": ["summarise", "triage", "deploy"]})).unwrap()
        };
        let out = req(&l, None);
        let v: Vec<(&str, bool)> = out["skills"].as_array().unwrap().iter()
            .map(|s| (s["verdict"].as_str().unwrap(), s["delivered"].as_bool().unwrap())).collect();
        assert_eq!(v, vec![("allow", true), ("allow", true), ("deny", false)]);
        assert_eq!(out["withheld"], 1);
        let out = req(&l, Some("bot"));
        assert_eq!(out["skills"][0]["reason"], "agent_narrowed");
        assert_eq!(out["delivered"], 1);
        l.mode = UseMode::Observe;
        let out = req(&l, Some("bot"));
        assert_eq!(out["delivered"], 3);
        assert_eq!(out["would_deny"], 2);
        assert_eq!(out["skills"][2]["verdict"], "would_deny");
        // a tool of the same name is not a skill
        let t = list(UseMode::Enforce, vec![g(UseKind::Tool, "summarise")]);
        assert_eq!(req(&t, None)["skills"][0]["reason"], "not_in_use_list");
        assert_eq!(call("use_list_skills", json!({"list": t, "workspace": "ws_a", "org": "org_a", "skills": ["bad name"]})),
                   Err("invalid_use_request"));
    }

    #[test]
    fn actions_validate_and_explain() {
        let l = list(UseMode::Observe, vec![g(UseKind::Skill, "summarise")]);
        let out = call("use_list_decide", json!({"list": l, "workspace": "ws_a", "org": "org_a", "kind": "skill", "key": "summarise"})).unwrap();
        assert_eq!(out["verdict"], "allow");
        assert_eq!(out["versions"]["use_list"], 2);
        assert_eq!(call("use_list_decide", json!({"list": {"application": "bad id"}})), Err("invalid_use_list"));
        assert_eq!(options()["modes"], json!(["observe", "enforce"]));
        let r = call("use_list_resolve", json!({"list": list(UseMode::Observe, vec![])})).unwrap();
        assert_eq!(r["deny_all"], true);
    }

    #[test]
    fn capmesh_states_times_modes() {
        // the 8 contract states x 2 modes, plus "deny wins" over an allowed tool verdict
        let table = [
            ("active", "allow", "allow", None),
            ("deprecated", "allow", "allow", None),
            ("degraded", "would_deny", "deny", Some("capability_degraded")),
            ("pending_approval", "would_deny", "deny", Some("capability_not_approved")),
            ("suspended", "deny", "deny", Some("capability_suspended")),
            ("withdrawn", "deny", "deny", Some("capability_withdrawn")),
            ("rejected", "deny", "deny", Some("capability_rejected")),
            ("never_seen", "deny", "deny", Some("capability_unknown")),
        ];
        for (state, observe, enforce, reason) in table {
            for (mode, want) in [(UseMode::Observe, observe), (UseMode::Enforce, enforce)] {
                let mut l = list(mode, vec![g(UseKind::Tool, "search")]);
                l.capabilities.insert("tool:search".into(), CapFact { state: state.into(), generation: 1, allow_degraded: false, stale: false });
                let out = use_decide(&l, "ws_a", "org_a", None, None, "search").json(&l);
                assert_eq!(out["verdict"], want, "{state} {mode:?}");
                assert_eq!(out["reason"], json!(reason), "{state} {mode:?}");
                let mut m = HashMap::new();
                m.insert("search".to_string(), ToolVerdict::allow("grant"));
                let d = UseListDecider::new(MapDecider::new(m, ToolVerdict::allow("grant")), l.clone(), "ws_a", None).decide("search");
                assert_eq!(d.allowed, want != "deny", "{state} {mode:?}");
            }
        }
        let l = list(UseMode::Enforce, vec![g(UseKind::Tool, "search")]);
        assert!(l.validate().is_ok());
        let mut bad = l.clone();
        bad.capabilities.insert("bogus".into(), CapFact { state: "active".into(), generation: 0, allow_degraded: false, stale: false });
        assert_eq!(bad.validate(), Err("invalid_capability_fact"));
        assert!(serde_json::to_value(&l).unwrap().get("capabilities").is_none(), "unmanaged lists serialise unchanged");
    }
}
