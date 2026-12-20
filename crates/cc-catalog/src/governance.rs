//! Capability governance rollout modes (capability-governance plan G1; spec 2026-11-08 section 6.5).
//!
//! One decision, [`gov_decide`], answers whether governance refuses a use of a registered (or unregistered)
//! capability, given the rollout mode, the asset's governance status, the asset's environment label and the caller
//! chain's environments. It runs after the existing grant decisions (tool filter, MCP gate, agent gate) and can only
//! narrow them: `allowed: true` means "governance does not refuse", never "allowed regardless of grants".
//!
//! Rules, one per sentence:
//!
//! - `legacy`: nothing is refused and nothing is recorded (no behaviour change from before G1).
//! - `observe`: nothing is refused; the first rule that `enforce` would refuse on is returned as `would_deny`.
//! - `enforce`: the first failing rule refuses the use.
//! - Unregistered capability: `unregistered` (withheld in enforce; in legacy/observe the org's existing
//!   `unregistered_tools` policy still decides).
//! - Status: only `approved` passes; `pending` is `asset_not_approved`, `quarantined` is `asset_quarantined`, and
//!   `legacy_allowed` (the backfill of registrations made before G1, never a reviewer approval) is
//!   `legacy_not_approved`.
//! - Environment: asset `'*'` is intentionally unrestricted; asset NULL is unset and refused `environment_unset`;
//!   a labelled asset needs every chain link to carry a KNOWN, equal label (`environment_unknown`,
//!   `environment_mismatch`). Labels are not ordered: `prod` does not cover `staging`.
//! - Chain: two links with different known labels are refused `environment_mixed_chain` whatever the asset (a
//!   confused-deputy guard); an empty chain is `environment_unknown` unless the asset is `'*'`.
//! - A label outside the vocabulary (on either side) is `invalid_environment`.
//!
//! The caller's environment comes from the credential (or, without one, the principal row) the host read from its
//! own store: [`caller_environment`]. A request header or body never supplies it. No I/O; fails closed.
use crate::mode::InstallMode;
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::collections::HashMap;

/// The JSON contract version of [`handle`].
pub const VERSION: u32 = 1;
/// Requests larger than this are refused `too_large`.
pub const MAX_REQUEST_BYTES: usize = 64 * 1024;
/// The longest chain decided (longer: `invalid_chain`).
pub const MAX_CHAIN_LINKS: usize = 16;
/// The environment labels, unordered.
pub const ENVIRONMENTS: [&str; 3] = ["dev", "staging", "prod"];
/// The explicit "unrestricted" asset environment.
pub const ANY_ENVIRONMENT: &str = "*";

/// The rollout mode of capability governance.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum GovMode {
    /// As before G1: nothing refused, nothing recorded.
    Legacy,
    /// Nothing refused; would-deny reasons returned for the decision record.
    Observe,
    /// Refused on the first failing rule.
    Enforce,
}

/// The governance status of a registered asset.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AssetStatus {
    /// Registered, never approved.
    Pending,
    /// Approved by a reviewer.
    Approved,
    /// Changed since approval; awaits a new approval.
    Quarantined,
    /// Registered before G1 and backfilled; not a reviewer approval.
    LegacyAllowed,
}

/// Resolve `CC_GOVERNANCE_MODE` (`None` or empty when unset) for an install mode. Unset: `legacy` for a local
/// install, `observe` for a shared one (plan O1; new shared installs opt into `enforce` explicitly). An unknown value
/// is `enforce` with the warning `unknown_value_treated_as_enforce` (the stricter reading wins, like
/// [`crate::mode::resolve_mode`]).
pub fn resolve_gov_mode(value: Option<&str>, install: InstallMode) -> (GovMode, Option<&'static str>) {
    match value.unwrap_or("").trim().to_ascii_lowercase().as_str() {
        "" => match install {
            InstallMode::Local => (GovMode::Legacy, None),
            InstallMode::Shared => (GovMode::Observe, None),
        },
        "legacy" => (GovMode::Legacy, None),
        "observe" => (GovMode::Observe, None),
        "enforce" => (GovMode::Enforce, None),
        _ => (GovMode::Enforce, Some("unknown_value_treated_as_enforce")),
    }
}

/// The caller's environment: the credential's label when the request carried a credential that has one, else the
/// principal's. `None` is unknown. Both inputs are rows the host read from its own store.
pub fn caller_environment<'a>(credential: Option<&'a str>, principal: Option<&'a str>) -> Option<&'a str> {
    credential.or(principal)
}

/// Everything [`gov_decide`] reads.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GovFacts<'a> {
    /// The rollout mode.
    pub mode: GovMode,
    /// The asset's status; `None` when the capability is not registered.
    pub status: Option<AssetStatus>,
    /// The asset's environment column: `None` unset, `Some("*")` unrestricted, else a label.
    pub asset_environment: Option<&'a str>,
    /// Each chain link's environment, origin first; `None` = unknown.
    pub chain: &'a [Option<&'a str>],
}

/// The answer of [`gov_decide`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct GovVerdict {
    /// False only in `enforce`.
    pub allowed: bool,
    /// Why it was refused (enforce only).
    pub reason: Option<&'static str>,
    /// What enforce would refuse on (observe only).
    pub would_deny: Option<&'static str>,
}

fn label_valid(e: &str) -> bool {
    ENVIRONMENTS.contains(&e)
}

/// The first rule `enforce` refuses on, or `None`.
fn first_failure(f: &GovFacts<'_>) -> Option<&'static str> {
    if f.chain.len() > MAX_CHAIN_LINKS {
        return Some("invalid_chain");
    }
    if f.chain.iter().flatten().any(|e| !label_valid(e)) {
        return Some("invalid_environment");
    }
    if let Some(e) = f.asset_environment {
        if e != ANY_ENVIRONMENT && !label_valid(e) {
            return Some("invalid_environment");
        }
    }
    let status = match f.status {
        None => return Some("unregistered"),
        Some(s) => s,
    };
    match status {
        AssetStatus::Approved => {}
        AssetStatus::Pending => return Some("asset_not_approved"),
        AssetStatus::Quarantined => return Some("asset_quarantined"),
        AssetStatus::LegacyAllowed => return Some("legacy_not_approved"),
    }
    let mut known = f.chain.iter().flatten();
    if let Some(first) = known.next() {
        if known.any(|e| e != first) {
            return Some("environment_mixed_chain");
        }
    }
    match f.asset_environment {
        None => Some("environment_unset"),
        Some(ANY_ENVIRONMENT) => None,
        Some(want) => {
            if f.chain.is_empty() || f.chain.iter().any(|e| e.is_none()) {
                Some("environment_unknown")
            } else if f.chain.iter().any(|e| *e != Some(want)) {
                Some("environment_mismatch")
            } else {
                None
            }
        }
    }
}

/// Decide one use of a capability under the rollout mode.
pub fn gov_decide(f: &GovFacts<'_>) -> GovVerdict {
    match f.mode {
        GovMode::Legacy => GovVerdict { allowed: true, reason: None, would_deny: None },
        GovMode::Observe => GovVerdict { allowed: true, reason: None, would_deny: first_failure(f) },
        GovMode::Enforce => {
            let r = first_failure(f);
            GovVerdict { allowed: r.is_none(), reason: r, would_deny: None }
        }
    }
}

/// The governance facts a policy snapshot carries (G1 wiring): the mode, every asset's status and environment, and
/// the caller environments of principals and credentials. Built by the host from its store; a host whose store has
/// not had the G1 migration builds none, and a snapshot without one (or in `legacy`) decides exactly as before G1.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GovTable {
    mode: GovMode,
    assets: HashMap<String, (AssetStatus, Option<String>)>,
    principals: HashMap<String, String>,
    credentials: HashMap<String, String>,
    dropped: usize,
    /// G2: binding key (`<kind>:<name>`) -> the one registration a duplicated name resolves to.
    bindings: HashMap<String, String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct GovAssetIn {
    id: String,
    status: AssetStatus,
    #[serde(default)]
    environment: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct GovTableIn {
    mode: GovMode,
    #[serde(default)]
    assets: Vec<GovAssetIn>,
    #[serde(default)]
    principals: HashMap<String, String>,
    #[serde(default)]
    credentials: HashMap<String, String>,
    #[serde(default)]
    bindings: HashMap<String, String>,
}

/// The largest governance table accepted (bytes of JSON).
pub const MAX_TABLE_BYTES: usize = 8 * 1024 * 1024;

impl GovTable {
    /// Parse `{"mode", "assets": [{"id", "status", "environment"}], "principals": {sub: env}, "credentials":
    /// {credential id: env}}`. Malformed JSON or a repeated asset is `invalid_governance`. A label outside the
    /// vocabulary is `invalid_governance_environment` in `enforce` (the host refuses the snapshot: fail closed); in
    /// `observe` the entry is dropped and counted ([`GovTable::dropped`]): a bad caller label becomes unknown and a
    /// bad asset label unset, so observe records it and never refuses a request over it.
    pub fn from_json(raw: &str) -> Result<Self, &'static str> {
        if raw.len() > MAX_TABLE_BYTES {
            return Err("too_large");
        }
        let t: GovTableIn = serde_json::from_str(raw).map_err(|_| "invalid_governance")?;
        let strict = t.mode == GovMode::Enforce;
        let mut dropped = 0usize;
        let mut keep_callers = |m: HashMap<String, String>| -> Result<HashMap<String, String>, &'static str> {
            let n = m.len();
            let kept: HashMap<String, String> = m.into_iter().filter(|(_, e)| label_valid(e)).collect();
            if kept.len() != n && strict {
                return Err("invalid_governance_environment");
            }
            dropped += n - kept.len();
            Ok(kept)
        };
        let principals = keep_callers(t.principals)?;
        let credentials = keep_callers(t.credentials)?;
        let mut assets = HashMap::with_capacity(t.assets.len());
        for a in t.assets {
            let mut env = a.environment;
            if env.as_deref().is_some_and(|e| e != ANY_ENVIRONMENT && !label_valid(e)) {
                if strict {
                    return Err("invalid_governance_environment");
                }
                dropped += 1;
                env = None;
            }
            if assets.insert(a.id, (a.status, env)).is_some() {
                return Err("invalid_governance");
            }
        }
        Ok(GovTable { mode: t.mode, assets, principals, credentials, dropped, bindings: t.bindings })
    }

    /// Entries dropped for a label outside the vocabulary (observe only; enforce refuses instead).
    pub fn dropped(&self) -> usize {
        self.dropped
    }

    /// The rollout mode.
    pub fn mode(&self) -> GovMode {
        self.mode
    }

    /// Each chain link's environment, origin first: the origin's credential label when `credential` names one with a
    /// label, else each link's principal label; `None` unknown ([`caller_environment`]).
    pub fn chain_environments<'a>(&'a self, subs: &[&str], credential: Option<&str>) -> Vec<Option<&'a str>> {
        subs.iter()
            .enumerate()
            .map(|(i, sub)| {
                let cred = if i == 0 { credential.and_then(|c| self.credentials.get(c)) } else { None };
                caller_environment(cred.map(String::as_str), self.principals.get(*sub).map(String::as_str))
            })
            .collect()
    }

    /// Decide one use governed by `assets` (the registrations governing it; empty = unregistered) for the chain
    /// `subs` (origin first) and the origin's `credential`. Every governing registration must pass (the first failure
    /// is the reason). An asset the table does not list is `pending` with an unset environment (fail closed).
    pub fn decide(&self, assets: &[&str], subs: &[&str], credential: Option<&str>) -> GovVerdict {
        self.decide_bound(None, assets, subs, credential)
    }

    /// G2: the registrations a use is decided on. One registration: itself. Several with the same name: only the
    /// one an admin bound under `key` (`<kind>:<name>`), else `ambiguous_target` (never "any allows").
    pub fn resolve<'a>(&self, key: Option<&str>, assets: &[&'a str]) -> Result<Vec<&'a str>, &'static str> {
        if assets.len() <= 1 {
            return Ok(assets.to_vec());
        }
        match key.and_then(|k| self.bindings.get(k)) {
            Some(b) => assets.iter().find(|a| **a == b.as_str()).map(|a| vec![*a]).ok_or("ambiguous_target"),
            None => Err("ambiguous_target"),
        }
    }

    /// [`GovTable::decide`] with the binding resolved first (G2): a duplicated name without a binding is
    /// `ambiguous_target` (refused in enforce, would-deny in observe).
    pub fn decide_bound(&self, key: Option<&str>, assets: &[&str], subs: &[&str], credential: Option<&str>) -> GovVerdict {
        if self.mode == GovMode::Legacy {
            return gov_decide(&GovFacts { mode: GovMode::Legacy, status: None, asset_environment: None, chain: &[] });
        }
        let chain = self.chain_environments(subs, credential);
        if assets.is_empty() {
            return gov_decide(&GovFacts { mode: self.mode, status: None, asset_environment: None, chain: &chain });
        }
        let assets = match self.resolve(key, assets) {
            Ok(a) => a,
            Err(code) => {
                let enforce = self.mode == GovMode::Enforce;
                return GovVerdict { allowed: !enforce, reason: enforce.then_some(code), would_deny: (!enforce).then_some(code) };
            }
        };
        let mut last = None;
        for id in &assets {
            let (status, env) = match self.assets.get(*id) {
                Some((s, e)) => (*s, e.as_deref()),
                None => (AssetStatus::Pending, None),
            };
            let mut v =
                gov_decide(&GovFacts { mode: self.mode, status: Some(status), asset_environment: env, chain: &chain });
            if !v.allowed || v.would_deny.is_some() {
                // several registrations govern one name and one of them fails: say so (G2 resolves the binding)
                if assets.len() > 1 {
                    v.reason = v.reason.map(|_| "ambiguous_target");
                    v.would_deny = v.would_deny.map(|_| "ambiguous_target");
                }
                return v;
            }
            last = Some(v);
        }
        last.unwrap_or(GovVerdict { allowed: true, reason: None, would_deny: None })
    }
}


// ---------------------------------------------------------------------------------------------------------------
// E1: asset governance metadata and its edits
// ---------------------------------------------------------------------------------------------------------------

/// Admin-set risk class. An asset without one is treated as `high` ([`effective_risk`]).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RiskClass {
    /// Low risk.
    Low,
    /// Medium risk.
    Medium,
    /// High risk.
    High,
}

impl RiskClass {
    /// The column value.
    pub fn as_str(self) -> &'static str {
        match self {
            RiskClass::Low => "low",
            RiskClass::Medium => "medium",
            RiskClass::High => "high",
        }
    }
}

/// Whether an asset is listed in discovery. Discovery only: calls are decided by grants and governance.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Visibility {
    /// Listed to everyone who may browse its schema.
    #[default]
    Listed,
    /// Listed only to principals who may manage its schema.
    Hidden,
}

impl Visibility {
    /// The column value.
    pub fn as_str(self) -> &'static str {
        match self {
            Visibility::Listed => "listed",
            Visibility::Hidden => "hidden",
        }
    }
}

impl AssetStatus {
    /// The column value.
    pub fn as_str(self) -> &'static str {
        match self {
            AssetStatus::Pending => "pending",
            AssetStatus::Approved => "approved",
            AssetStatus::Quarantined => "quarantined",
            AssetStatus::LegacyAllowed => "legacy_allowed",
        }
    }
}

/// The risk an asset is treated with: unknown (unset) is `high`.
pub fn effective_risk(r: Option<RiskClass>) -> RiskClass {
    r.unwrap_or(RiskClass::High)
}

/// Whether discovery lists an asset to a principal: hidden assets only to managers of the schema.
pub fn discoverable(v: Visibility, can_manage: bool) -> bool {
    v == Visibility::Listed || can_manage
}

/// The longest edit reason.
pub const MAX_REASON: usize = 200;

/// G2: validate binding a duplicated name to `chosen` among its `candidates` (the registrations with that kind and
/// name): `not_ambiguous` (fewer than two), `not_a_candidate`, `reason_required`. Who may bind is the host's
/// `manage` check on the chosen asset's schema.
pub fn binding_decide(candidates: &[&str], chosen: &str, reason: &str) -> Result<(), &'static str> {
    if candidates.len() < 2 {
        return Err("not_ambiguous");
    }
    if !candidates.contains(&chosen) {
        return Err("not_a_candidate");
    }
    let r = reason.trim();
    if r.is_empty() || r.len() > MAX_REASON || r.chars().any(char::is_control) {
        return Err("reason_required");
    }
    Ok(())
}

/// An asset's current governance metadata.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AssetMeta {
    /// Governance status.
    pub status: AssetStatus,
    /// Environment: None unset, '*' unrestricted, else a label.
    #[serde(default)]
    pub environment: Option<String>,
    /// Admin-set risk class; None = unknown (treated as high).
    #[serde(default)]
    pub risk_class: Option<RiskClass>,
    /// Discovery visibility.
    #[serde(default)]
    pub visibility: Visibility,
    /// The owning principal id.
    #[serde(default)]
    pub owner: Option<String>,
}

/// An edit: absent fields are left alone; `environment` / `owner` may be set to null explicitly.
#[derive(Debug, Clone, PartialEq, Eq, Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AssetEdit {
    /// New status.
    #[serde(default)]
    pub status: Option<AssetStatus>,
    /// New environment (`Some(None)` = unset).
    #[serde(default, deserialize_with = "nullable")]
    pub environment: Option<Option<String>>,
    /// New risk class (cannot be cleared back to unknown).
    #[serde(default)]
    pub risk_class: Option<RiskClass>,
    /// New visibility.
    #[serde(default)]
    pub visibility: Option<Visibility>,
    /// New owner (`Some(None)` = no owner).
    #[serde(default, deserialize_with = "nullable")]
    pub owner: Option<Option<String>>,
    /// Why (required, audited).
    #[serde(default)]
    pub reason: String,
}

fn nullable<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<Option<String>>, D::Error> {
    Option::<String>::deserialize(d).map(Some)
}

/// One field change, audited before it is applied.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Change {
    /// The column.
    pub field: &'static str,
    /// The value before.
    pub old: Option<String>,
    /// The value after.
    pub new: Option<String>,
}

/// Validate an edit against the current metadata and answer the changes to audit and apply. Rules: a reason is
/// required (`reason_required`); status may be set to `approved` (a reviewer action, never by backfill) or
/// `quarantined` (withdraw), never to `pending` (registration only) or `legacy_allowed` (backfill only)
/// (`status_not_settable`); labels are checked (`invalid_environment`, `invalid_owner`); an edit that changes
/// nothing is `unchanged`. Who may edit is the host's `manage` check on the schema, not decided here.
pub fn edit_decide(cur: &AssetMeta, edit: &AssetEdit) -> Result<Vec<Change>, &'static str> {
    let mut out = Vec::new();
    if let Some(s) = edit.status {
        if s != cur.status {
            let ok = match s {
                AssetStatus::Approved => true,
                AssetStatus::Quarantined => true,
                AssetStatus::Pending | AssetStatus::LegacyAllowed => false,
            };
            if !ok {
                return Err("status_not_settable");
            }
            out.push(Change { field: "governance_status", old: Some(cur.status.as_str().to_owned()),
                              new: Some(s.as_str().to_owned()) });
        }
    }
    if let Some(env) = &edit.environment {
        if env.as_deref().is_some_and(|e| e != ANY_ENVIRONMENT && !label_valid(e)) {
            return Err("invalid_environment");
        }
        if *env != cur.environment {
            out.push(Change { field: "environment", old: cur.environment.clone(), new: env.clone() });
        }
    }
    if let Some(r) = edit.risk_class {
        if Some(r) != cur.risk_class {
            out.push(Change { field: "risk_class", old: cur.risk_class.map(|x| x.as_str().to_owned()),
                              new: Some(r.as_str().to_owned()) });
        }
    }
    if let Some(v) = edit.visibility {
        if v != cur.visibility {
            out.push(Change { field: "visibility", old: Some(cur.visibility.as_str().to_owned()),
                              new: Some(v.as_str().to_owned()) });
        }
    }
    if let Some(o) = &edit.owner {
        if o.as_deref().is_some_and(|x| x.is_empty() || x.len() > 255 || x.chars().any(char::is_control)) {
            return Err("invalid_owner");
        }
        if *o != cur.owner {
            out.push(Change { field: "owner", old: cur.owner.clone(), new: o.clone() });
        }
    }
    let reason = edit.reason.trim();
    if reason.is_empty() || reason.len() > MAX_REASON || reason.chars().any(char::is_control) {
        return Err("reason_required");
    }
    if out.is_empty() {
        return Err("unchanged");
    }
    Ok(out)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    v: u32,
    op: String,
    #[serde(default)]
    value: Option<String>,
    #[serde(default)]
    install: Option<InstallMode>,
    #[serde(default)]
    mode: Option<GovMode>,
    #[serde(default)]
    status: Option<AssetStatus>,
    #[serde(default)]
    asset_environment: Option<String>,
    #[serde(default)]
    chain: Option<Vec<Option<String>>>,
    #[serde(default)]
    credential: Option<String>,
    #[serde(default)]
    principal: Option<String>,
    #[serde(default)]
    current: Option<AssetMeta>,
    #[serde(default)]
    edit: Option<AssetEdit>,
    #[serde(default)]
    visibility: Option<Visibility>,
    #[serde(default)]
    can_manage: Option<bool>,
    #[serde(default)]
    candidates: Option<Vec<String>>,
    #[serde(default)]
    chosen: Option<String>,
    #[serde(default)]
    reason: Option<String>,
}

fn err(code: &str) -> String {
    json!({"ok": false, "error": code}).to_string()
}

/// The JSON entry point. Requests (`v` = 1):
/// `{"op": "mode", "value": str | null, "install": "local" | "shared"}` -> `{"ok", "mode", "warning"}`;
/// `{"op": "caller_environment", "credential": str | null, "principal": str | null}` -> `{"ok", "environment"}`;
/// `{"op": "decide", "mode", "status": null | status, "asset_environment": str | null, "chain": [str | null]}` ->
/// `{"ok", "allowed", "reason", "would_deny"}` (missing `mode` or `chain` is an error, which callers treat as a
/// denial). Never panics; the serde message is never returned.
pub fn handle(request: &str) -> String {
    if request.len() > MAX_REQUEST_BYTES {
        return err("too_large");
    }
    let Ok(req) = serde_json::from_str::<Request>(request) else {
        return err("invalid_request");
    };
    if req.v != VERSION {
        return err("unsupported_version");
    }
    match req.op.as_str() {
        "mode" => {
            let Some(install) = req.install else {
                return err("missing_install");
            };
            let (mode, warning) = resolve_gov_mode(req.value.as_deref(), install);
            json!({"ok": true, "mode": mode, "warning": warning}).to_string()
        }
        "caller_environment" => {
            let e = caller_environment(req.credential.as_deref(), req.principal.as_deref());
            json!({"ok": true, "environment": e}).to_string()
        }
        "decide" => {
            let Some(mode) = req.mode else {
                return err("missing_mode");
            };
            let Some(chain) = req.chain else {
                return err("missing_chain");
            };
            let links: Vec<Option<&str>> = chain.iter().map(|e| e.as_deref()).collect();
            let v = gov_decide(&GovFacts {
                mode,
                status: req.status,
                asset_environment: req.asset_environment.as_deref(),
                chain: &links,
            });
            json!({"ok": true, "allowed": v.allowed, "reason": v.reason, "would_deny": v.would_deny}).to_string()
        }
        "edit" => {
            let (Some(cur), Some(edit)) = (req.current, req.edit) else {
                return err("missing_edit");
            };
            match edit_decide(&cur, &edit) {
                Ok(ch) => json!({"ok": true, "allowed": true, "changes": ch}).to_string(),
                Err(code) => json!({"ok": true, "allowed": false, "reason": code, "changes": []}).to_string(),
            }
        }
        "bind" => {
            let (Some(c), Some(chosen)) = (req.candidates, req.chosen) else {
                return err("missing_binding");
            };
            let c: Vec<&str> = c.iter().map(String::as_str).collect();
            match binding_decide(&c, &chosen, req.reason.as_deref().unwrap_or("")) {
                Ok(()) => json!({"ok": true, "allowed": true, "reason": null}).to_string(),
                Err(code) => json!({"ok": true, "allowed": false, "reason": code}).to_string(),
            }
        }
        "discover" => {
            let v = req.visibility.unwrap_or_default();
            json!({"ok": true, "listed": discoverable(v, req.can_manage == Some(true))}).to_string()
        }
        _ => err("unknown_op"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn d(mode: GovMode, status: Option<AssetStatus>, env: Option<&str>, chain: &[Option<&str>]) -> GovVerdict {
        gov_decide(&GovFacts { mode, status, asset_environment: env, chain })
    }

    const OK: Option<AssetStatus> = Some(AssetStatus::Approved);

    #[test]
    fn default_mode_per_install() {
        assert_eq!(resolve_gov_mode(None, InstallMode::Local), (GovMode::Legacy, None));
        assert_eq!(resolve_gov_mode(Some(""), InstallMode::Shared), (GovMode::Observe, None));
        assert_eq!(resolve_gov_mode(Some(" Enforce "), InstallMode::Local), (GovMode::Enforce, None));
        assert_eq!(
            resolve_gov_mode(Some("off"), InstallMode::Local),
            (GovMode::Enforce, Some("unknown_value_treated_as_enforce"))
        );
    }

    #[test]
    fn legacy_changes_nothing_and_records_nothing() {
        for s in [None, Some(AssetStatus::Pending), Some(AssetStatus::LegacyAllowed), Some(AssetStatus::Quarantined)] {
            let v = d(GovMode::Legacy, s, None, &[None]);
            assert_eq!(v, GovVerdict { allowed: true, reason: None, would_deny: None });
        }
    }

    #[test]
    fn observe_records_would_deny_but_allows() {
        let v = d(GovMode::Observe, Some(AssetStatus::LegacyAllowed), Some("*"), &[Some("dev")]);
        assert!(v.allowed);
        assert_eq!(v.reason, None);
        assert_eq!(v.would_deny, Some("legacy_not_approved"));
        let v = d(GovMode::Observe, OK, Some("*"), &[Some("dev")]);
        assert_eq!(v.would_deny, None);
    }

    #[test]
    fn enforce_refuses_legacy_allowed_pending_quarantined_unregistered() {
        let cases = [
            (Some(AssetStatus::LegacyAllowed), "legacy_not_approved"),
            (Some(AssetStatus::Pending), "asset_not_approved"),
            (Some(AssetStatus::Quarantined), "asset_quarantined"),
            (None, "unregistered"),
        ];
        for (s, why) in cases {
            let v = d(GovMode::Enforce, s, Some("*"), &[Some("prod")]);
            assert!(!v.allowed);
            assert_eq!(v.reason, Some(why));
        }
        assert!(d(GovMode::Enforce, OK, Some("*"), &[Some("prod")]).allowed);
    }

    #[test]
    fn unknown_env_caller_vs_production_asset() {
        let v = d(GovMode::Enforce, OK, Some("prod"), &[None]);
        assert_eq!((v.allowed, v.reason), (false, Some("environment_unknown")));
        let v = d(GovMode::Enforce, OK, Some("prod"), &[]);
        assert_eq!(v.reason, Some("environment_unknown"));
        let v = d(GovMode::Enforce, OK, Some("prod"), &[Some("staging")]);
        assert_eq!(v.reason, Some("environment_mismatch"));
        assert!(d(GovMode::Enforce, OK, Some("prod"), &[Some("prod")]).allowed);
    }

    #[test]
    fn null_asset_env_is_unset_and_star_is_unrestricted() {
        assert_eq!(d(GovMode::Enforce, OK, None, &[Some("prod")]).reason, Some("environment_unset"));
        assert!(d(GovMode::Enforce, OK, Some("*"), &[None]).allowed);
        assert!(d(GovMode::Enforce, OK, Some("*"), &[]).allowed);
        let v = d(GovMode::Observe, OK, None, &[Some("prod")]);
        assert_eq!((v.allowed, v.would_deny), (true, Some("environment_unset")));
    }

    #[test]
    fn mixed_environment_delegation_refused() {
        let v = d(GovMode::Enforce, OK, Some("prod"), &[Some("prod"), Some("dev")]);
        assert_eq!(v.reason, Some("environment_mixed_chain"));
        let v = d(GovMode::Enforce, OK, Some("*"), &[Some("prod"), Some("dev")]);
        assert_eq!(v.reason, Some("environment_mixed_chain"));
        let v = d(GovMode::Enforce, OK, Some("prod"), &[Some("prod"), None]);
        assert_eq!(v.reason, Some("environment_unknown"));
        assert!(d(GovMode::Enforce, OK, Some("prod"), &[Some("prod"), Some("prod")]).allowed);
    }

    #[test]
    fn labels_are_validated() {
        assert_eq!(d(GovMode::Enforce, OK, Some("production"), &[Some("prod")]).reason, Some("invalid_environment"));
        assert_eq!(d(GovMode::Enforce, OK, Some("*"), &[Some("*")]).reason, Some("invalid_environment"));
    }

    #[test]
    fn caller_environment_comes_from_credential_then_principal() {
        assert_eq!(caller_environment(Some("dev"), Some("prod")), Some("dev"));
        assert_eq!(caller_environment(None, Some("prod")), Some("prod"));
        assert_eq!(caller_environment(None, None), None);
    }

    fn table(mode: &str) -> GovTable {
        GovTable::from_json(&format!(r#"{{"mode":"{mode}","assets":[
            {{"id":"asset_old","status":"legacy_allowed","environment":"*"}},
            {{"id":"asset_ok","status":"approved","environment":"prod"}}],
            "principals":{{"alice":"prod","bot":"dev"}},"credentials":{{"tok1":"dev"}}}}"#)).unwrap()
    }

    #[test]
    fn table_enforce_observe_legacy() {
        let e = table("enforce");
        assert_eq!(e.decide(&["asset_old"], &["alice"], None).reason, Some("legacy_not_approved"));
        assert!(e.decide(&["asset_ok"], &["alice"], None).allowed);
        assert_eq!(e.decide(&["asset_unknown"], &["alice"], None).reason, Some("asset_not_approved"));
        assert_eq!(e.decide(&[], &["alice"], None).reason, Some("unregistered"));
        let o = table("observe").decide(&["asset_old"], &["alice"], None);
        assert_eq!((o.allowed, o.would_deny), (true, Some("legacy_not_approved")));
        let l = table("legacy").decide(&["asset_old"], &["nobody"], None);
        assert_eq!(l, GovVerdict { allowed: true, reason: None, would_deny: None });
    }

    #[test]
    fn table_credential_env_beats_principal_and_mixed_chain() {
        let e = table("enforce");
        // alice is prod, but her credential is a dev credential: the credential wins
        assert_eq!(e.decide(&["asset_ok"], &["alice"], Some("tok1")).reason, Some("environment_mismatch"));
        assert_eq!(e.decide(&["asset_ok"], &["alice", "bot"], None).reason, Some("environment_mixed_chain"));
        assert_eq!(e.decide(&["asset_ok"], &["stranger"], None).reason, Some("environment_unknown"));
    }

    #[test]
    fn observe_drops_bad_labels_enforce_refuses_with_a_clear_reason() {
        let raw = |mode: &str| {
            format!(r#"{{"mode":"{mode}","assets":[{{"id":"a1","status":"approved","environment":"production"}},
                {{"id":"a2","status":"approved","environment":"prod"}}],
                "principals":{{"alice":"prod","bob":"qa"}},"credentials":{{"t1":"*"}}}}"#)
        };
        let t = GovTable::from_json(&raw("observe")).unwrap();
        assert_eq!(t.dropped(), 3);
        // the bad asset label is dropped to unset: observe records it, never refuses
        let v = t.decide(&["a1"], &["alice"], None);
        assert_eq!((v.allowed, v.would_deny), (true, Some("environment_unset")));
        assert!(t.decide(&["a2"], &["alice"], None).would_deny.is_none());
        assert_eq!(GovTable::from_json(&raw("enforce")).err(), Some("invalid_governance_environment"));
    }

    #[test]
    fn several_registrations_failing_name_the_ambiguity() {
        let e = table("enforce");
        assert_eq!(e.decide(&["asset_ok", "asset_old"], &["alice"], None).reason, Some("ambiguous_target"));
    }

    #[test]
    fn g2_duplicates_need_a_binding_and_decide_on_it_alone() {
        let raw = |mode: &str, bind: &str| {
            format!(r#"{{"mode":"{mode}","assets":[{{"id":"a_ok","status":"approved","environment":"*"}},
                {{"id":"a_old","status":"legacy_allowed","environment":"*"}}],{bind}"principals":{{"alice":"prod"}}}}"#)
        };
        let both = ["a_ok", "a_old"];
        // two approved-or-not registrations with no binding: ambiguous, even if one would pass
        let e = GovTable::from_json(&raw("enforce", "")).unwrap();
        assert_eq!(e.decide_bound(Some("tool:search"), &both, &["alice"], None).reason, Some("ambiguous_target"));
        let o = GovTable::from_json(&raw("observe", "")).unwrap();
        let v = o.decide_bound(Some("tool:search"), &both, &["alice"], None);
        assert_eq!((v.allowed, v.would_deny), (true, Some("ambiguous_target")));
        // bound to the approved one: allowed, the legacy duplicate no longer matters
        let b = GovTable::from_json(&raw("enforce", r#""bindings":{"tool:search":"a_ok"},"#)).unwrap();
        assert!(b.decide_bound(Some("tool:search"), &both, &["alice"], None).allowed);
        // bound to the legacy one: decided on it alone
        let b = GovTable::from_json(&raw("enforce", r#""bindings":{"tool:search":"a_old"},"#)).unwrap();
        assert_eq!(b.decide_bound(Some("tool:search"), &both, &["alice"], None).reason, Some("legacy_not_approved"));
        // a stale binding (asset no longer a candidate) is ambiguous, never a fallback
        let b = GovTable::from_json(&raw("enforce", r#""bindings":{"tool:search":"a_gone"},"#)).unwrap();
        assert_eq!(b.decide_bound(Some("tool:search"), &both, &["alice"], None).reason, Some("ambiguous_target"));
        // one registration needs no binding
        assert!(e.decide_bound(Some("tool:search"), &["a_ok"], &["alice"], None).allowed);
    }

    #[test]
    fn g2_binding_writes_are_validated() {
        assert_eq!(binding_decide(&["a", "b"], "a", "pick the approved one"), Ok(()));
        assert_eq!(binding_decide(&["a"], "a", "x"), Err("not_ambiguous"));
        assert_eq!(binding_decide(&["a", "b"], "c", "x"), Err("not_a_candidate"));
        assert_eq!(binding_decide(&["a", "b"], "a", " "), Err("reason_required"));
    }

    #[test]
    fn table_rejects_bad_rows() {
        assert_eq!(GovTable::from_json(r#"{"mode":"enforce","principals":{"a":"*"}}"#),
                   Err("invalid_governance_environment"));
        assert_eq!(
            GovTable::from_json(r#"{"mode":"enforce","assets":[{"id":"a","status":"approved"},{"id":"a","status":"approved"}]}"#),
            Err("invalid_governance")
        );
        assert_eq!(GovTable::from_json(r#"{"mode":"sometimes"}"#), Err("invalid_governance"));
    }

    fn meta() -> AssetMeta {
        AssetMeta { status: AssetStatus::LegacyAllowed, environment: None, risk_class: None,
                    visibility: Visibility::Listed, owner: None }
    }

    fn ed(json: &str) -> AssetEdit {
        serde_json::from_str(json).unwrap()
    }

    #[test]
    fn e1_edits_validate_and_list_changes() {
        let ch = edit_decide(&meta(), &ed(r#"{"status":"approved","environment":"prod","reason":"reviewed"}"#)).unwrap();
        assert_eq!(ch.iter().map(|c| c.field).collect::<Vec<_>>(), vec!["governance_status", "environment"]);
        assert_eq!(ch[0].old.as_deref(), Some("legacy_allowed"));
        assert_eq!(edit_decide(&meta(), &ed(r#"{"status":"approved"}"#)), Err("reason_required"));
        assert_eq!(edit_decide(&meta(), &ed(r#"{"status":"pending","reason":"x"}"#)), Err("status_not_settable"));
        assert_eq!(edit_decide(&meta(), &ed(r#"{"status":"legacy_allowed","reason":"x"}"#)), Err("unchanged"));
        assert_eq!(edit_decide(&meta(), &ed(r#"{"environment":"production","reason":"x"}"#)), Err("invalid_environment"));
        assert_eq!(edit_decide(&meta(), &ed(r#"{"owner":"","reason":"x"}"#)), Err("invalid_owner"));
        let mut m = meta();
        m.environment = Some("prod".into());
        let ch = edit_decide(&m, &ed(r#"{"environment":null,"reason":"unset it"}"#)).unwrap();
        assert_eq!((ch[0].old.as_deref(), ch[0].new.as_deref()), (Some("prod"), None));
        assert_eq!(edit_decide(&m, &ed(r#"{"reason":"nothing"}"#)), Err("unchanged"));
    }

    #[test]
    fn e1_risk_defaults_high_and_visibility_narrows_discovery_only() {
        assert_eq!(effective_risk(None), RiskClass::High);
        assert_eq!(effective_risk(Some(RiskClass::Low)), RiskClass::Low);
        assert!(discoverable(Visibility::Listed, false));
        assert!(!discoverable(Visibility::Hidden, false));
        assert!(discoverable(Visibility::Hidden, true));
        // visibility is not a governance input: gov_decide has no visibility fact, so calls are unaffected
        assert!(handle(r#"{"v":1,"op":"discover","visibility":"hidden","can_manage":false}"#).contains(r#""listed":false"#));
        let r = handle(r#"{"v":1,"op":"edit","current":{"status":"pending"},"edit":{"status":"approved","reason":"ok"}}"#);
        assert!(r.contains(r#""allowed":true"#) && r.contains("governance_status"), "{r}");
    }

    #[test]
    fn json_contract() {
        let r = handle(r#"{"v":1,"op":"decide","mode":"enforce","status":"legacy_allowed","asset_environment":"*","chain":["dev"]}"#);
        assert_eq!(r, r#"{"allowed":false,"ok":true,"reason":"legacy_not_approved","would_deny":null}"#);
        let r = handle(r#"{"v":1,"op":"mode","value":null,"install":"shared"}"#);
        assert!(r.contains(r#""mode":"observe""#));
        assert!(handle(r#"{"v":1,"op":"decide","mode":"enforce","chain":["dev"],"header_env":"prod"}"#)
            .contains("invalid_request"));
        assert!(handle(r#"{"v":1,"op":"decide","mode":"enforce"}"#).contains("missing_chain"));
        assert!(handle(r#"{"v":2,"op":"mode"}"#).contains("unsupported_version"));
        assert!(handle("not json").contains("invalid_request"));
    }
}
