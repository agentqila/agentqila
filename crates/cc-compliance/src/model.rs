//! The shapes: a framework pack is data (JSON files under `packs/`), parsed once into these.
use serde::{Deserialize, Serialize};
use serde_json::Value;

/// How a control is checked.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Check {
    /// Decided from install evidence.
    Automatic,
    /// A person attests (who, when, note, expiry).
    Manual,
    /// Not applicable to this product (always shown, never counted).
    NotApplicable,
}

/// Severity of a failing control.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Severity {
    /// Fix first.
    High,
    /// Fix soon.
    Medium,
    /// Housekeeping.
    Low,
}

/// A test on one evidence value: `op` is `true`, `false`, `eq`, `ne`, `gte`, `lte`, `in`, `not_in`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Rule {
    /// The operator.
    pub op: String,
    /// The operand (absent for `true` and `false`).
    #[serde(default)]
    pub value: Value,
}

/// One control of a framework.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Control {
    /// Stable id inside the framework, e.g. `gdpr.art32.encryption`.
    pub id: String,
    /// The article or clause reference, e.g. `Art. 32(1)(a)`.
    pub reference: String,
    /// Short title.
    pub title: String,
    /// The requirement in plain language.
    pub requirement: String,
    /// How it is checked.
    pub check: Check,
    /// Evidence key for an automatic control.
    #[serde(default)]
    pub evidence: Option<String>,
    /// The pass rule (automatic).
    #[serde(default)]
    pub pass: Option<Rule>,
    /// When the pass rule fails but this holds, the control needs attention instead of failing.
    #[serde(default)]
    pub partial: Option<Rule>,
    /// Severity when it fails.
    pub severity: Severity,
    /// The Admin page key that fixes it (a key of `ADMIN_PAGES`).
    pub fix: String,
    /// Why it passes, in plain words.
    #[serde(default)]
    pub why_pass: String,
    /// Why it fails, in plain words.
    #[serde(default)]
    pub why_fail: String,
    /// Why it is not applicable (a `not_applicable` control).
    #[serde(default)]
    pub na_reason: String,
}

/// A framework pack.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Pack {
    /// Framework id, e.g. `gdpr`.
    pub id: String,
    /// Display name.
    pub name: String,
    /// `available` or `coming`.
    pub status: String,
    /// The text of the law or standard the pack follows.
    pub version: String,
    /// One-sentence scope.
    pub summary: String,
    /// The controls (empty for a `coming` pack).
    #[serde(default)]
    pub controls: Vec<Control>,
}
