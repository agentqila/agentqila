//! Contract 7 (C3 R4, A2A gateway): who may call a registered agent, and an agent principal's `read` on a namespace.
//!
//! Spec: docs/superpowers/plans/2026-10-23-c3-r4-a2a-gateway.md (decisions AG6, AG7, AG25). No I/O: the host passes
//! the caller's chain (origin first, the caller last), the target agent's asset id and its gateway state.
//!
//! [`agent_decide`] checks, in this order, and answers the first failure:
//!
//! 1. the caller chain is valid ([`validate_chain`]: 1 to [`MAX_CHAIN`] links, no group) — `invalid_chain`;
//! 2. the target is not already in the chain (a link whose `sub` is the target asset id) — `delegation_cycle`;
//! 3. the chain after the call (`chain + [target]`) has at most [`MAX_CHAIN`] links and at most
//!    [`AgentState::max_depth`] `agent` links, the target included — `depth_exceeded`;
//! 4. every link of the caller chain holds `read` on the agent asset ([`asset_decide`], contract 5: asset grants
//!    count, the namespace's catalog must be bound to the workspace, role ceilings and binding caps apply) — its
//!    reason (`no_grant`, `not_bound`, `unknown_scope`, `not_member`, ...) with the failing link's index;
//! 5. the agent's gateway status is `approved` — `agent_pending`, `agent_quarantined`, `agent_disabled`.
//!
//! Access is decided before the status, so a caller without a grant never learns an agent's gateway status.
//! [`namespace_read_for`] (AG25) is one `agent` principal's [`ws_decide`] at `read` on a namespace: asset grants never
//! count (A2) and a scope that is not a namespace is `unknown_scope`.
use crate::access::{Effective, Privilege};
use crate::assets::{asset_decide, Assets};
use crate::hierarchy::Hierarchy;
use crate::mode::InstallMode;
use crate::principal::{agent_links, validate_chain, Principal2, PrincipalKind, MAX_CHAIN};
use crate::scope::Kind;
use crate::workspace::{ws_decide, Workspaces, WsDecision};
use serde::{Deserialize, Serialize};

/// The smallest `max_depth` an agent may be registered with.
pub const MIN_DEPTH: u8 = 1;
/// The largest `max_depth` an agent may be registered with (a chain of [`MAX_CHAIN`] links holds at most this many
/// agents after a user origin).
pub const MAX_DEPTH: u8 = 7;
/// The `max_depth` of an agent registered without one.
pub const DEFAULT_DEPTH: u8 = 3;

/// An agent's gateway status (AG11).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AgentStatus {
    /// Registered; its card has not been approved yet.
    Pending,
    /// Its current card is approved: calls may pass.
    Approved,
    /// Its observed card differs from the approved one.
    Quarantined,
    /// Turned off by an administrator.
    Disabled,
}

impl AgentStatus {
    /// The refusal reason for a status that refuses every call; `None` for `approved`.
    pub fn refusal(self) -> Option<&'static str> {
        match self {
            AgentStatus::Approved => None,
            AgentStatus::Pending => Some("agent_pending"),
            AgentStatus::Quarantined => Some("agent_quarantined"),
            AgentStatus::Disabled => Some("agent_disabled"),
        }
    }
}

fn default_depth() -> u8 {
    DEFAULT_DEPTH
}

/// The target agent's gateway state as the host read it from its registration.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AgentState {
    /// The gateway status.
    pub status: AgentStatus,
    /// The most `agent` links the chain may hold after the call, the target included ([`MIN_DEPTH`] to
    /// [`MAX_DEPTH`], default [`DEFAULT_DEPTH`]).
    #[serde(default = "default_depth")]
    pub max_depth: u8,
}

impl AgentState {
    /// Whether the state is well formed (`max_depth` in range). The error is `invalid_agent_state`.
    pub fn validate(&self) -> Result<(), &'static str> {
        if (MIN_DEPTH..=MAX_DEPTH).contains(&self.max_depth) {
            Ok(())
        } else {
            Err("invalid_agent_state")
        }
    }
}

/// The answer of [`agent_decide`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AgentDecision {
    /// Allowed or not.
    pub allowed: bool,
    /// When allowed, the last link's access reason (`grant`, `org_admin`, `local_mode`); when denied, the first
    /// failing check's reason (see the module docs).
    pub reason: &'static str,
    /// The index of the first link denied access to the agent asset; `None` when allowed or refused by a chain,
    /// depth or status rule.
    pub chain_failed: Option<usize>,
    /// The number of `agent` links in the chain after the call (the target included).
    pub depth: usize,
    /// The effective privilege on the agent asset of the failing link, or of the last link when allowed; `None`
    /// when access was not decided or the link was denied before grants were looked at.
    pub effective: Option<Effective>,
}

impl AgentDecision {
    fn refused(reason: &'static str, depth: usize) -> Self {
        AgentDecision {
            allowed: false,
            reason,
            chain_failed: None,
            depth,
            effective: None,
        }
    }
}

/// Decide whether `chain` (origin first, the caller last) may call the agent registered as `agent_asset` in
/// `workspace` (AG6, AG7). See the module docs for the checks and their order. Never panics; an invalid `state`
/// refuses with `invalid_agent_state`.
#[allow(clippy::too_many_arguments)]
pub fn agent_decide(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    a: &Assets,
    workspace: &str,
    agent_asset: &str,
    state: &AgentState,
    chain: &[Principal2],
) -> AgentDecision {
    let depth = agent_links(chain).saturating_add(1);
    if let Err(code) = state.validate() {
        return AgentDecision::refused(code, depth);
    }
    if let Err(code) = validate_chain(chain) {
        return AgentDecision::refused(code, depth);
    }
    if chain.iter().any(|p| p.sub == agent_asset) {
        return AgentDecision::refused("delegation_cycle", depth);
    }
    if chain.len() >= MAX_CHAIN || depth > usize::from(state.max_depth) {
        return AgentDecision::refused("depth_exceeded", depth);
    }
    let access = asset_decide(
        mode,
        h,
        w,
        a,
        workspace,
        agent_asset,
        Privilege::Read,
        chain,
    );
    if !access.allowed {
        return AgentDecision {
            allowed: false,
            reason: access.reason,
            chain_failed: access.chain_failed,
            depth,
            effective: access.effective,
        };
    }
    if let Some(reason) = state.status.refusal() {
        return AgentDecision {
            allowed: false,
            reason,
            chain_failed: None,
            depth,
            effective: access.effective,
        };
    }
    AgentDecision {
        allowed: true,
        reason: access.reason,
        chain_failed: None,
        depth,
        effective: access.effective,
    }
}

/// Whether the `agent` principal `agent` may `read` the namespace `namespace` in `workspace` (AG25: the target of a
/// governed handoff package must hold `read` on the package's source namespace). Answers as [`ws_decide`] on one
/// link; asset grants never count; a scope that is not a namespace of `h` is `unknown_scope` (after the workspace
/// checks). A principal that is not of kind `agent` is refused `not_an_agent`.
pub fn namespace_read_for(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    workspace: &str,
    agent: &Principal2,
    namespace: &str,
) -> WsDecision {
    if agent.kind != PrincipalKind::Agent {
        return WsDecision {
            allowed: false,
            reason: "not_an_agent",
            effective: None,
            chain_failed: Some(0),
        };
    }
    // "" is never a node: the link answers `unknown_scope` after its structural checks
    let scope = if h.kind(namespace) == Some(Kind::Namespace) {
        namespace
    } else {
        ""
    };
    ws_decide(
        mode,
        h,
        w,
        workspace,
        scope,
        Privilege::Read,
        std::slice::from_ref(agent),
    )
}

/// The answer of [`chain_decide`]: the decision of the first hop that fails (or of the audience's hop when every hop
/// is allowed) and `hop`, the index of the link that hop calls; `None` when the chain was refused before any hop was
/// decided (`invalid_chain`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ChainDecision {
    /// The hop's decision ([`agent_decide`]).
    #[serde(flatten)]
    pub decision: AgentDecision,
    /// The index of the link the decided hop calls.
    pub hop: Option<usize>,
}

/// Re-decide a whole delegated chain (C3 R4, AG8: a ticket's chain on the current snapshot after the auth epoch
/// moved). `chain` is the ticket's chain, origin first and the audience last (2 to [`MAX_CHAIN`] links); `agents[i]`
/// is link `i`'s gateway state when link `i` is a registered agent, `None` otherwise (the origin's is always `None`:
/// it calls, it is never called). Every hop is decided again, in order: for each link `i >= 1` of kind `agent`,
/// [`agent_decide`]`(chain[..i] -> chain[i], agents[i])` must allow. Refusals, the first that applies:
///
/// - `invalid_chain` (`hop` `None`): fewer than 2 or more than [`MAX_CHAIN`] links, `agents` not one entry per link,
///   a state for the origin or for a link that is not an agent, or an audience that is not an agent;
/// - `unknown_agent` at hop `i`: a link of kind `agent` whose registration the host did not find (no state);
/// - otherwise the failing hop's [`agent_decide`] answer (`no_grant`, `delegation_cycle`, `depth_exceeded`,
///   `agent_quarantined`, ...) with `hop` = `i`.
///
/// A link that is not an agent (a service principal acting for a person) is never a hop: it was proved by its own
/// credential and is checked only as a caller of the hops after it.
#[allow(clippy::too_many_arguments)]
pub fn chain_decide(
    mode: InstallMode,
    h: &Hierarchy,
    w: &Workspaces,
    a: &Assets,
    workspace: &str,
    chain: &[Principal2],
    agents: &[Option<AgentState>],
) -> ChainDecision {
    let invalid = || ChainDecision {
        decision: AgentDecision::refused("invalid_chain", agent_links(chain)),
        hop: None,
    };
    if chain.len() < 2
        || chain.len() > MAX_CHAIN
        || agents.len() != chain.len()
        || agents[0].is_some()
    {
        return invalid();
    }
    if chain
        .iter()
        .zip(agents)
        .any(|(p, s)| s.is_some() && p.kind != PrincipalKind::Agent)
        || chain.last().is_some_and(|p| p.kind != PrincipalKind::Agent)
    {
        return invalid();
    }
    let mut last = None;
    for (i, (link, state)) in chain.iter().zip(agents).enumerate().skip(1) {
        if link.kind != PrincipalKind::Agent {
            continue;
        }
        let Some(state) = state else {
            return ChainDecision {
                decision: AgentDecision::refused("unknown_agent", agent_links(&chain[..=i])),
                hop: Some(i),
            };
        };
        let d = agent_decide(mode, h, w, a, workspace, &link.sub, state, &chain[..i]);
        if !d.allowed {
            return ChainDecision {
                decision: d,
                hop: Some(i),
            };
        }
        last = Some((i, d));
    }
    match last {
        Some((i, d)) => ChainDecision {
            decision: d,
            hop: Some(i),
        },
        None => invalid(), // never: the audience is an agent and was decided above
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::assets::AssetRef;
    use crate::hierarchy::Node;
    use crate::principal::{GrantV2, Membership, WsRole};
    use crate::workspace::{Binding, Workspace};

    const AGENT: &str = "asset_agent_b";

    fn world() -> (Hierarchy, Workspaces, Assets) {
        let nodes: Vec<Node> = serde_json::from_value(serde_json::json!([
            {"id": "org_default", "name": "Acme"},
            {"id": "cat_ops", "parent": "org_default", "name": "Ops"},
            {"id": "ns_agents", "parent": "cat_ops", "name": "Agents"},
            {"id": "cat_hr", "parent": "org_default", "name": "HR"},
            {"id": "ns_people", "parent": "cat_hr", "name": "People"}
        ]))
        .unwrap();
        let h = Hierarchy::build(nodes).unwrap();
        let ws: Vec<Workspace> =
            serde_json::from_value(serde_json::json!([{"id": "ws_ops", "name": "Ops"}])).unwrap();
        let b: Vec<Binding> = serde_json::from_value(
            serde_json::json!([{"workspace": "ws_ops", "catalog": "cat_ops"}]),
        )
        .unwrap();
        let w = Workspaces::build(ws, b, &h).unwrap();
        let a = Assets::build(
            vec![
                AssetRef {
                    id: AGENT.into(),
                    namespace: "ns_agents".into(),
                },
                AssetRef {
                    id: "asset_agent_a".into(),
                    namespace: "ns_agents".into(),
                },
            ],
            &h,
        )
        .unwrap();
        (h, w, a)
    }

    fn who(sub: &str, kind: PrincipalKind, grants: &[&str]) -> Principal2 {
        Principal2 {
            sub: sub.into(),
            kind,
            role: "operator".into(),
            groups: vec![],
            grants: grants
                .iter()
                .map(|s| GrantV2 {
                    scope: (*s).into(),
                    privilege: Privilege::Read,
                    via: None,
                })
                .collect(),
            memberships: vec![Membership {
                workspace: "ws_ops".into(),
                ws_role: WsRole::Operator,
                via: None,
            }],
        }
    }

    fn approved(max_depth: u8) -> AgentState {
        AgentState {
            status: AgentStatus::Approved,
            max_depth,
        }
    }

    fn decide(state: &AgentState, chain: &[Principal2]) -> AgentDecision {
        let (h, w, a) = world();
        agent_decide(
            InstallMode::Shared,
            &h,
            &w,
            &a,
            "ws_ops",
            AGENT,
            state,
            chain,
        )
    }

    #[test]
    fn a_granted_user_reaches_an_approved_agent_at_depth_one() {
        let d = decide(&approved(3), &[who("alice", PrincipalKind::User, &[AGENT])]);
        assert!(d.allowed, "{d:?}");
        assert_eq!((d.reason, d.depth, d.chain_failed), ("grant", 1, None));
    }

    #[test]
    fn every_link_needs_the_grant_and_the_first_failure_is_named() {
        let d = decide(
            &approved(3),
            &[
                who("alice", PrincipalKind::User, &[]),
                who("asset_agent_a", PrincipalKind::Agent, &[AGENT]),
            ],
        );
        assert_eq!(
            (d.allowed, d.reason, d.chain_failed, d.depth),
            (false, "no_grant", Some(0), 2)
        );
    }

    #[test]
    fn status_is_decided_after_access() {
        for (status, reason) in [
            (AgentStatus::Pending, "agent_pending"),
            (AgentStatus::Quarantined, "agent_quarantined"),
            (AgentStatus::Disabled, "agent_disabled"),
        ] {
            let s = AgentState {
                status,
                max_depth: 3,
            };
            let granted = decide(&s, &[who("alice", PrincipalKind::User, &[AGENT])]);
            assert_eq!((granted.allowed, granted.reason), (false, reason));
            let stranger = decide(&s, &[who("bob", PrincipalKind::User, &[])]);
            assert_eq!(stranger.reason, "no_grant");
        }
    }

    #[test]
    fn depth_counts_agent_links_and_the_target() {
        let mut chain = vec![who("alice", PrincipalKind::User, &[AGENT])];
        for i in 0..2 {
            chain.push(who(
                &format!("asset_agent_x{i}"),
                PrincipalKind::Agent,
                &[AGENT],
            ));
        }
        let d = decide(&approved(3), &chain);
        assert_eq!((d.allowed, d.depth), (true, 3));
        chain.push(who("asset_agent_x9", PrincipalKind::Agent, &[AGENT]));
        let d = decide(&approved(3), &chain);
        assert_eq!((d.allowed, d.reason, d.depth), (false, "depth_exceeded", 4));
    }

    #[test]
    fn a_chain_of_eight_has_no_room_for_the_target() {
        let mut chain = vec![who("alice", PrincipalKind::User, &[AGENT])];
        for i in 0..6 {
            chain.push(who(
                &format!("sp_{i}"),
                PrincipalKind::ServicePrincipal,
                &[AGENT],
            ));
        }
        assert!(decide(&approved(7), &chain).allowed);
        chain.push(who("sp_7", PrincipalKind::ServicePrincipal, &[AGENT]));
        let d = decide(&approved(7), &chain);
        assert_eq!((d.allowed, d.reason), (false, "depth_exceeded"));
    }

    #[test]
    fn a_target_already_in_the_chain_is_a_cycle() {
        let d = decide(
            &approved(7),
            &[
                who("alice", PrincipalKind::User, &[AGENT]),
                who(AGENT, PrincipalKind::Agent, &[AGENT]),
                who("asset_agent_a", PrincipalKind::Agent, &[AGENT]),
            ],
        );
        assert_eq!((d.allowed, d.reason), (false, "delegation_cycle"));
    }

    #[test]
    fn groups_empty_chains_and_bad_depths_are_refused() {
        let d = decide(
            &approved(3),
            &[
                who("alice", PrincipalKind::User, &[AGENT]),
                who("grp_0123456789abcdef", PrincipalKind::Group, &[AGENT]),
            ],
        );
        assert_eq!(d.reason, "invalid_chain");
        assert_eq!(decide(&approved(3), &[]).reason, "invalid_chain");
        for bad in [0, 8, 255] {
            let d = decide(
                &approved(bad),
                &[who("alice", PrincipalKind::User, &[AGENT])],
            );
            assert_eq!((d.allowed, d.reason), (false, "invalid_agent_state"));
        }
    }

    #[test]
    fn state_parsing_is_strict_and_defaults_the_depth() {
        let s: AgentState = serde_json::from_str(r#"{"status":"approved"}"#).unwrap();
        assert_eq!(s.max_depth, DEFAULT_DEPTH);
        assert!(serde_json::from_str::<AgentState>(r#"{"status":"live"}"#).is_err());
        assert!(serde_json::from_str::<AgentState>(r#"{"status":"approved","x":1}"#).is_err());
        assert!(serde_json::from_str::<AgentState>(r#"{"max_depth":3}"#).is_err());
    }

    #[test]
    fn namespace_read_for_needs_an_agent_and_a_namespace_grant() {
        let (h, w, _) = world();
        let read = |p: &Principal2, ns: &str| {
            namespace_read_for(InstallMode::Shared, &h, &w, "ws_ops", p, ns)
        };
        let agent = who("asset_agent_a", PrincipalKind::Agent, &["ns_agents"]);
        assert!(read(&agent, "ns_agents").allowed);
        assert_eq!(read(&agent, "cat_ops").reason, "unknown_scope");
        assert_eq!(read(&agent, "ns_people").reason, "not_bound");
        let by_asset = who("asset_agent_a", PrincipalKind::Agent, &[AGENT]);
        assert_eq!(read(&by_asset, "ns_agents").reason, "no_grant");
        let user = who("alice", PrincipalKind::User, &["ns_agents"]);
        assert_eq!(read(&user, "ns_agents").reason, "not_an_agent");
    }

    fn agents_of(chain: &[Principal2], max_depth: u8) -> Vec<Option<AgentState>> {
        chain
            .iter()
            .enumerate()
            .map(|(i, p)| (i > 0 && p.kind == PrincipalKind::Agent).then(|| approved(max_depth)))
            .collect()
    }

    fn redecide(chain: &[Principal2], agents: &[Option<AgentState>]) -> ChainDecision {
        let (h, w, a) = world();
        chain_decide(InstallMode::Shared, &h, &w, &a, "ws_ops", chain, agents)
    }

    #[test]
    fn chain_decide_decides_every_hop_again() {
        let user = who("alice", PrincipalKind::User, &["ns_agents"]);
        let a = who("asset_agent_a", PrincipalKind::Agent, &["ns_agents"]);
        let b = who(AGENT, PrincipalKind::Agent, &["ns_agents"]);
        let chain = vec![user.clone(), a.clone(), b.clone()];
        let d = redecide(&chain, &agents_of(&chain, 3));
        assert!(d.decision.allowed);
        assert_eq!((d.hop, d.decision.depth), (Some(2), 2));
        // the origin lost its grant on the middle agent: the first hop fails, though the last one alone would pass
        let user_b_only = who("alice", PrincipalKind::User, &[AGENT]);
        let d = redecide(&[user_b_only, a.clone(), b.clone()], &agents_of(&chain, 3));
        assert_eq!(
            (d.decision.allowed, d.decision.reason, d.hop),
            (false, "no_grant", Some(1))
        );
        assert_eq!(d.decision.chain_failed, Some(0));
        // the middle agent lost its grant on the audience
        let a_none = who("asset_agent_a", PrincipalKind::Agent, &[]);
        let d = redecide(&[user.clone(), a_none, b.clone()], &agents_of(&chain, 3));
        assert_eq!(
            (d.decision.reason, d.hop, d.decision.chain_failed),
            ("no_grant", Some(2), Some(1))
        );
        // a narrowed depth and a quarantined middle agent
        let mut agents = agents_of(&chain, 3);
        agents[2] = Some(approved(1));
        assert_eq!(redecide(&chain, &agents).decision.reason, "depth_exceeded");
        let mut agents = agents_of(&chain, 3);
        agents[1] = Some(AgentState {
            status: AgentStatus::Quarantined,
            max_depth: 3,
        });
        let d = redecide(&chain, &agents);
        assert_eq!((d.decision.reason, d.hop), ("agent_quarantined", Some(1)));
        // a registration that is gone
        let mut agents = agents_of(&chain, 3);
        agents[1] = None;
        let d = redecide(&chain, &agents);
        assert_eq!((d.decision.reason, d.hop), ("unknown_agent", Some(1)));
    }

    #[test]
    fn chain_decide_refuses_a_malformed_chain() {
        let user = who("alice", PrincipalKind::User, &["ns_agents"]);
        let b = who(AGENT, PrincipalKind::Agent, &["ns_agents"]);
        let sp = who("sp_1", PrincipalKind::ServicePrincipal, &["ns_agents"]);
        let reason = |c: &[Principal2], s: &[Option<AgentState>]| {
            let d = redecide(c, s);
            (d.decision.reason, d.hop)
        };
        let st = Some(approved(3));
        assert_eq!(
            reason(std::slice::from_ref(&b), &[None]),
            ("invalid_chain", None)
        );
        assert_eq!(
            reason(&[user.clone(), b.clone()], &[None]),
            ("invalid_chain", None)
        );
        assert_eq!(
            reason(&[user.clone(), b.clone()], &[st, st]),
            ("invalid_chain", None)
        );
        assert_eq!(
            reason(&[user.clone(), sp.clone()], &[None, st]),
            ("invalid_chain", None)
        );
        assert_eq!(
            reason(&[user.clone(), sp.clone()], &[None, None]),
            ("invalid_chain", None)
        );
        // a service principal acting for a person is a caller, not a hop
        let d = redecide(&[user.clone(), sp, b.clone()], &[None, None, st]);
        assert!(d.decision.allowed);
        assert_eq!(d.hop, Some(2));
        // a cycle in the stored chain
        let a = who("asset_agent_a", PrincipalKind::Agent, &["ns_agents"]);
        let c = vec![user, a.clone(), b, a];
        assert_eq!(reason(&c, &agents_of(&c, 7)).0, "delegation_cycle");
    }
}
