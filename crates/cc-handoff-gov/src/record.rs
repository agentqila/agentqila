//! The decision record: what was decided for one import, why, under which rule versions. It never holds content,
//! detected values or unkeyed hashes of content: items are named by id and keyed digest, findings by type and count.
use crate::precedence::{Deployment, Effect, Setting};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// The record schema name and version.
pub const RECORD_SCHEMA: &str = "cc.handoff.decision/1";
/// Every built-in reason code, exactly. [`Reason::builtin`] records any other code as `engine_error`.
pub const BUILTIN_CODES: [&str; 11] = [
    "malformed_package",
    "unsupported_version",
    "integrity_failed",
    "expired",
    "wrong_project",
    "recipient_not_listed",
    "original_not_permitted",
    "replayed",
    "previously_blocked",
    "verify_failed",
    "engine_error",
];
/// Version of the built-in checks (`builtin.*`) and client defaults (`client_default.*`); bump on any change.
pub const BUILTIN_VERSION: u32 = 1;

/// The outcome of one import.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Verdict {
    /// Released unchanged.
    Allow,
    /// Released with content removed, tokenized or withheld.
    Redact,
    /// Nothing released.
    Block,
}

/// What one reason did.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ReasonEffect {
    /// Released, but worth knowing (an unverified package on a local install).
    Warn,
    /// Content was redacted or withheld.
    Redact,
    /// The import was blocked.
    Block,
}

/// Why the verdict is what it is.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Reason {
    /// `integrity_failed`, `expired`, ... for built-in checks; `control.<name>` for a policy control.
    pub code: String,
    /// What it did.
    pub effect: ReasonEffect,
    /// The control, for `control.*` reasons.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub control: Option<String>,
    /// `builtin.<code>`, `client_default.<control>`, or a policy rule id.
    pub rule_id: String,
    /// That rule's version.
    pub rule_version: u32,
    /// `builtin`, `org`, `project` or `client`.
    pub tier: String,
}

impl Reason {
    /// A built-in check that blocked. `code` must be one of [`BUILTIN_CODES`]; any other code (a caller bug) is
    /// recorded as `engine_error` so the record never carries an unlisted or caller-chosen code.
    pub fn builtin(code: &str) -> Reason {
        let code = if BUILTIN_CODES.contains(&code) { code } else { "engine_error" };
        Reason {
            code: code.to_string(),
            effect: ReasonEffect::Block,
            control: None,
            rule_id: format!("builtin.{code}"),
            rule_version: BUILTIN_VERSION,
            tier: "builtin".into(),
        }
    }

    /// A control decided by `setting`.
    pub fn control(control: &str, setting: &Setting, effect: ReasonEffect) -> Reason {
        Reason {
            code: format!("control.{control}"),
            effect,
            control: Some(control.to_string()),
            rule_id: setting.rule_id.clone(),
            rule_version: setting.rule_version,
            tier: setting.tier.as_str().into(),
        }
    }
}

/// A shadow-mode rule whose condition held: what it would have set.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ShadowFiring {
    /// Rule id.
    pub rule_id: String,
    /// Rule version.
    pub rule_version: u32,
    /// The control.
    pub control: String,
    /// The effect it would have set.
    pub would: Effect,
}

/// A detection: its type and count, never its value.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Finding {
    /// `pii.<type>` or `secret.<type>`.
    pub kind: String,
    /// Matches in the item.
    pub count: usize,
    /// The item.
    pub item_id: String,
}

/// What happened to one item.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ItemAction {
    /// Released unchanged.
    Kept,
    /// Released with PII or secrets removed or tokenized.
    Redacted,
    /// Released as a `[WITHHELD label=...]` placeholder.
    Withheld,
    /// Not released.
    Blocked,
}

/// One item's outcome.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ItemOutcome {
    /// Item id.
    pub id: String,
    /// Keyed digest of the content received.
    pub digest_in: String,
    /// Keyed digest of the content released (absent when blocked).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub digest_out: Option<String>,
    /// What happened.
    pub action: ItemAction,
    /// Its labels.
    pub labels: Vec<String>,
    /// Its ancestors.
    pub parent_ids: Vec<String>,
}

/// The policy a decision was made under.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PolicyRef {
    /// Policy id.
    pub id: String,
    /// Policy version.
    pub version: u32,
    /// Policy digest.
    pub digest: String,
}

/// The auditable record of one import (schema [`RECORD_SCHEMA`]).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DecisionRecord {
    /// [`RECORD_SCHEMA`].
    pub schema: String,
    /// Unique id (32 hex).
    pub decision_id: String,
    /// Unix seconds.
    pub at: u64,
    /// When the package expires, unix seconds (`now + MAX_TTL_S` for a legacy or unverified package). A host that
    /// restores replay state from stored records needs it to know how long each package id stays consumed.
    pub expires_at: u64,
    /// `cc-handoff-gov` version.
    pub engine_version: String,
    /// The governor's project.
    pub project: String,
    /// The deployment.
    pub deployment: Deployment,
    /// Package id (empty when the package could not be parsed).
    pub package_id: String,
    /// Keyed digest of the canonical package (empty when it could not be parsed).
    pub package_digest: String,
    /// Sending agent (empty when unknown).
    pub sender: String,
    /// Receiving agent (empty when the given id was invalid).
    pub recipient: String,
    /// The MAC verified.
    pub verified: bool,
    /// The verdict.
    pub verdict: Verdict,
    /// Why, in order: built-in checks first, then controls.
    pub reasons: Vec<Reason>,
    /// Every control's resolved effect (empty when a built-in check blocked first).
    pub controls: BTreeMap<String, Effect>,
    /// Shadow-mode rules that would have fired.
    pub shadow: Vec<ShadowFiring>,
    /// Detections by type and count.
    pub findings: Vec<Finding>,
    /// Per-item outcomes.
    pub items: Vec<ItemOutcome>,
    /// The policy.
    pub policy: PolicyRef,
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::precedence::Tier;

    #[test]
    fn a_record_carries_the_package_expiry_and_round_trips() {
        let r = DecisionRecord {
            schema: RECORD_SCHEMA.into(),
            decision_id: "0".repeat(32),
            at: 10,
            expires_at: 99,
            engine_version: "x".into(),
            project: "p".into(),
            deployment: Deployment::Local,
            package_id: String::new(),
            package_digest: String::new(),
            sender: String::new(),
            recipient: String::new(),
            verified: false,
            verdict: Verdict::Block,
            reasons: vec![Reason::builtin("expired")],
            controls: BTreeMap::new(),
            shadow: vec![],
            findings: vec![],
            items: vec![],
            policy: PolicyRef { id: "default".into(), version: 1, digest: "d".into() },
        };
        let v = serde_json::to_value(&r).unwrap();
        assert_eq!(v["expires_at"], 99);
        assert_eq!(v["schema"], "cc.handoff.decision/1");
        assert_eq!(serde_json::from_value::<DecisionRecord>(v).unwrap(), r);
    }

    #[test]
    fn builtin_codes_are_exactly_the_listed_ones() {
        assert_eq!(
            BUILTIN_CODES,
            [
                "malformed_package", "unsupported_version", "integrity_failed", "expired", "wrong_project",
                "recipient_not_listed", "original_not_permitted", "replayed", "previously_blocked", "verify_failed",
                "engine_error",
            ]
        );
        for c in BUILTIN_CODES {
            assert_eq!(Reason::builtin(c).code, c);
        }
        let r = Reason::builtin("made_up");
        assert_eq!((r.code.as_str(), r.rule_id.as_str()), ("engine_error", "builtin.engine_error"), "an unlisted code is an engine error");
    }

    #[test]
    fn reasons_name_their_rule_and_tier() {
        let b = Reason::builtin("integrity_failed");
        assert_eq!((b.rule_id.as_str(), b.tier.as_str(), b.effect), ("builtin.integrity_failed", "builtin", ReasonEffect::Block));
        let s = Setting { effect: Effect::Redact, rule_id: "org.x".into(), rule_version: 3, tier: Tier::Org };
        let c = Reason::control("pii", &s, ReasonEffect::Redact);
        assert_eq!((c.code.as_str(), c.rule_version, c.tier.as_str()), ("control.pii", 3, "org"));
    }
}
