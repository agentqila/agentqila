//! The versioned handoff policy: rules that set controls, with conditions in the `cc-rules` condition language
//! (`all` / `any` / `not` over `{metric, op, value}` leaves), evaluated over the [`Facts`] of one import.
//!
//! Unlike guard rules, a handoff rule may never read an unknown metric: [`HandoffPolicy::load`] refuses any metric
//! outside [`known_metric`], and [`Facts`] answers every known metric, so a condition is never "unknown" and the
//! fail-open default of `cc_rules::eval` never applies.
use crate::canonical::canonical_json;
use crate::package::{valid_id, valid_label};
use crate::precedence::{Effect, Tier};
use crate::record::PolicyRef;
use cc_rules::condition::{compile_regex, metrics_used, MetricSource};
use cc_rules::rule::{Cond, Op, Re};
use cc_rules::Mode;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeSet;

/// The shipped policy (`policy/default.json`).
pub const DEFAULT_POLICY_JSON: &str = include_str!("../policy/default.json");

/// Exact metric names a condition may read.
pub const FACTS: [&str; 8] = ["verified", "deployment", "client", "sender", "recipient", "pii.count", "secrets.count", "items.count"];

/// The largest policy document [`HandoffPolicy::load`] reads (1 MiB).
pub const MAX_POLICY_BYTES: usize = 1024 * 1024;

/// One rule: when `when` holds, set `control` to `then` in `tier`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HandoffRule {
    /// Rule id (`[A-Za-z0-9._:~@+-]`, unique in the file).
    pub id: String,
    /// Rule version, 1 or more; recorded with every reason the rule produces.
    pub version: u32,
    /// Org, project or client.
    pub tier: Tier,
    /// `enforce` (default) or `shadow` (recorded as what it would do, never applied).
    #[serde(default)]
    pub mode: Mode,
    /// `pii`, `secrets`, `unverified` or `label.<name>`.
    pub control: String,
    /// The condition.
    pub when: Cond,
    /// The effect.
    pub then: Effect,
    /// Plain-words reason, for people reading the policy.
    #[serde(default)]
    pub why: String,
}

/// The policy file.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PolicyFile {
    /// Policy id.
    pub id: String,
    /// Policy version.
    pub version: u32,
    /// Rules, in order.
    pub rules: Vec<HandoffRule>,
}

/// A validated policy and its digest.
#[derive(Debug, Clone)]
pub struct HandoffPolicy {
    /// The rules (regexes compiled).
    pub file: PolicyFile,
    /// 32 hex of blake3 over the canonical JSON of the file: any change to any rule changes it.
    pub digest: String,
}

/// Whether a condition may read `metric`.
pub fn known_metric(metric: &str) -> bool {
    FACTS.contains(&metric)
        || metric.strip_prefix("label.").is_some_and(valid_label)
        || metric.strip_prefix("recipient.role.").is_some_and(valid_label)
}

/// The JSON type a metric answers with.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Kind {
    Bool,
    Str,
    Num,
}

impl Kind {
    fn name(self) -> &'static str {
        match self {
            Kind::Bool => "boolean",
            Kind::Str => "string",
            Kind::Num => "number",
        }
    }

    fn holds(self, v: &Value) -> bool {
        match self {
            Kind::Bool => v.is_boolean(),
            Kind::Str => v.is_string(),
            Kind::Num => v.is_number(),
        }
    }
}

/// The type [`Facts`] answers `metric` with (None for an unknown metric).
fn metric_kind(metric: &str) -> Option<Kind> {
    match metric {
        "verified" => Some(Kind::Bool),
        "deployment" | "client" | "sender" | "recipient" => Some(Kind::Str),
        "pii.count" | "secrets.count" | "items.count" => Some(Kind::Num),
        _ if known_metric(metric) => Some(Kind::Bool),
        _ => None,
    }
}

/// Whether `op value` can ever hold for a metric of `kind`: a mistyped operand would make the leaf silently false.
fn operand_fits(kind: Kind, op: Op, value: &Value) -> bool {
    match op {
        Op::Gt | Op::Ge | Op::Lt | Op::Le => kind == Kind::Num && value.is_number(),
        Op::Eq | Op::Ne => kind.holds(value),
        Op::In => value.as_array().is_some_and(|a| !a.is_empty() && a.iter().all(|v| kind.holds(v))),
        Op::StartsWith | Op::Contains | Op::Matches => kind == Kind::Str && value.is_string(),
    }
}

fn check_operands(c: &Cond) -> Result<(), String> {
    match c {
        Cond::All { all: v } | Cond::Any { any: v } => v.iter().try_for_each(check_operands),
        Cond::Not { not } => check_operands(not),
        Cond::Leaf { metric, op, value, .. } => {
            let Some(kind) = metric_kind(metric) else {
                return Err(format!("unknown metric '{}'", metric.chars().take(64).collect::<String>()));
            };
            if operand_fits(kind, *op, value) {
                Ok(())
            } else {
                Err(format!("operand of '{}' {} does not fit a {} metric", metric, op.as_str(), kind.name()))
            }
        }
    }
}

fn valid_control(control: &str) -> bool {
    matches!(control, "pii" | "secrets" | "unverified") || control.strip_prefix("label.").is_some_and(valid_label)
}

fn compile(c: &mut Cond) -> Result<(), String> {
    match c {
        Cond::All { all: v } | Cond::Any { any: v } => v.iter_mut().try_for_each(compile),
        Cond::Not { not } => compile(not),
        Cond::Leaf { op, value, re, .. } => {
            if *op == Op::Matches {
                let pattern = value.as_str().ok_or_else(|| "a matches value must be a string".to_string())?;
                *re = Some(Re(compile_regex(pattern)?));
            }
            Ok(())
        }
    }
}

impl HandoffPolicy {
    /// Parse and validate policy JSON (at most [`MAX_POLICY_BYTES`]). Errors name the rule and the problem. Every
    /// condition's operand must fit its metric's type (a boolean label compared with `"true"` would never fire, so it
    /// fails to load instead).
    pub fn load(json: &str) -> Result<Self, String> {
        if json.len() > MAX_POLICY_BYTES {
            return Err(format!("policy is larger than {MAX_POLICY_BYTES} bytes"));
        }
        let mut file: PolicyFile = serde_json::from_str(json).map_err(|e| format!("policy is not valid: {e}"))?;
        if !valid_id(&file.id) || file.version == 0 {
            return Err("policy id must be a valid id and version at least 1".into());
        }
        let mut seen = BTreeSet::new();
        for r in &mut file.rules {
            if !valid_id(&r.id) || !seen.insert(r.id.clone()) {
                return Err(format!("rule id '{}' is invalid or repeated", r.id.chars().take(64).collect::<String>()));
            }
            if r.version == 0 {
                return Err(format!("rule {}: version must be at least 1", r.id));
            }
            if !valid_control(&r.control) {
                return Err(format!("rule {}: unknown control", r.id));
            }
            if r.control == "unverified" && r.then == Effect::Redact {
                return Err(format!("rule {}: unverified can only allow or block", r.id));
            }
            if let Some(m) = metrics_used(&r.when).into_iter().find(|m| !known_metric(m)) {
                return Err(format!("rule {}: unknown metric '{}'", r.id, m.chars().take(64).collect::<String>()));
            }
            check_operands(&r.when).map_err(|e| format!("rule {}: {e}", r.id))?;
            compile(&mut r.when).map_err(|e| format!("rule {}: {e}", r.id))?;
        }
        let canon = canonical_json(&serde_json::to_value(&file).map_err(|e| e.to_string())?)
            .map_err(|_| "policy conditions are nested too deeply".to_string())?;
        let digest = blake3::hash(canon.as_bytes()).to_hex().as_str()[..32].to_string();
        Ok(Self { file, digest })
    }

    /// The shipped default policy.
    pub fn default_policy() -> Self {
        Self::load(DEFAULT_POLICY_JSON).expect("the shipped policy is valid")
    }

    /// Id, version and digest, as recorded in every decision.
    pub fn reference(&self) -> PolicyRef {
        PolicyRef { id: self.file.id.clone(), version: self.file.version, digest: self.digest.clone() }
    }
}

/// Everything a condition can read about one import. Answers every [`known_metric`].
pub struct Facts<'a> {
    /// The MAC verified (false for legacy packages).
    pub verified: bool,
    /// `local` or `shared`.
    pub deployment: &'a str,
    /// The client name configured for the governor.
    pub client: &'a str,
    /// Sending agent.
    pub sender: &'a str,
    /// Receiving agent.
    pub recipient: &'a str,
    /// PII matches over all items.
    pub pii: usize,
    /// Secret matches over all items.
    pub secrets: usize,
    /// Number of items.
    pub items: usize,
    /// Union of the items' labels.
    pub labels: &'a BTreeSet<String>,
    /// The recipient's roles.
    pub roles: &'a BTreeSet<String>,
}

impl MetricSource for Facts<'_> {
    fn get(&self, metric: &str) -> Option<Value> {
        if let Some(l) = metric.strip_prefix("label.") {
            return Some(Value::Bool(self.labels.contains(l)));
        }
        if let Some(r) = metric.strip_prefix("recipient.role.") {
            return Some(Value::Bool(self.roles.contains(r)));
        }
        Some(match metric {
            "verified" => Value::Bool(self.verified),
            "deployment" => Value::from(self.deployment),
            "client" => Value::from(self.client),
            "sender" => Value::from(self.sender),
            "recipient" => Value::from(self.recipient),
            "pii.count" => Value::from(self.pii),
            "secrets.count" => Value::from(self.secrets),
            "items.count" => Value::from(self.items),
            _ => return None,
        })
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn one_rule(rule: Value) -> String {
        json!({"id": "p", "version": 1, "rules": [rule]}).to_string()
    }

    #[test]
    fn the_default_policy_loads_with_a_stable_digest() {
        let a = HandoffPolicy::default_policy();
        assert_eq!(a.file.rules.len(), 3);
        assert_eq!(a.digest.len(), 32);
        assert_eq!(a.digest, HandoffPolicy::default_policy().digest);
        assert_eq!(a.reference().id, "default");
    }

    #[test]
    fn any_rule_change_changes_the_digest() {
        let base = HandoffPolicy::default_policy();
        let mut v: Value = serde_json::from_str(DEFAULT_POLICY_JSON).unwrap();
        v["rules"][0]["version"] = json!(2);
        assert_ne!(HandoffPolicy::load(&v.to_string()).unwrap().digest, base.digest);
        let mut w: Value = serde_json::from_str(DEFAULT_POLICY_JSON).unwrap();
        w["rules"][1]["then"] = json!("redact");
        assert_ne!(HandoffPolicy::load(&w.to_string()).unwrap().digest, base.digest);
    }

    #[test]
    fn unknown_metrics_controls_and_fields_are_refused() {
        let leaf = |m: &str| json!({"id": "r", "version": 1, "tier": "org", "control": "pii",
                                    "when": {"metric": m, "op": "==", "value": true}, "then": "redact"});
        assert!(HandoffPolicy::load(&one_rule(leaf("label.finance"))).is_ok());
        assert!(HandoffPolicy::load(&one_rule(leaf("recipient.role.finance"))).is_ok());
        assert!(HandoffPolicy::load(&one_rule(leaf("request.model"))).unwrap_err().contains("unknown metric"));
        assert!(HandoffPolicy::load(&one_rule(leaf("label.Finance"))).unwrap_err().contains("unknown metric"));
        let mut bad_control = leaf("verified");
        bad_control["control"] = json!("everything");
        assert!(HandoffPolicy::load(&one_rule(bad_control)).unwrap_err().contains("unknown control"));
        let mut extra = leaf("verified");
        extra["priority"] = json!(1);
        assert!(HandoffPolicy::load(&one_rule(extra)).is_err());
        let mut unverified_redact = leaf("verified");
        unverified_redact["control"] = json!("unverified");
        assert!(HandoffPolicy::load(&one_rule(unverified_redact)).unwrap_err().contains("allow or block"));
    }

    #[test]
    fn matches_patterns_are_compiled_at_load() {
        let r = json!({"id": "r", "version": 1, "tier": "project", "control": "pii",
                       "when": {"metric": "sender", "op": "matches", "value": "^agent-(a|b)$"}, "then": "block"});
        let p = HandoffPolicy::load(&one_rule(r.clone())).unwrap();
        match &p.file.rules[0].when {
            Cond::Leaf { re, .. } => assert!(re.is_some()),
            _ => panic!(),
        }
        let mut broken = r;
        broken["when"]["value"] = json!("(");
        assert!(HandoffPolicy::load(&one_rule(broken)).is_err());
    }

    #[test]
    fn oversized_and_deeply_nested_policies_are_refused_without_panicking() {
        let pad = "x".repeat(MAX_POLICY_BYTES);
        let big = json!({"id": "p", "version": 1, "rules": [], "pad": pad}).to_string();
        assert!(HandoffPolicy::load(&big).unwrap_err().contains("larger than"));
        let leaf = r#"{"metric": "verified", "op": "==", "value": true}"#;
        for depth in [200usize, 5000] {
            let when = format!("{}{leaf}{}", r#"{"not": "#.repeat(depth), "}".repeat(depth));
            let doc = format!(r#"{{"id": "p", "version": 1, "rules": [{{"id": "r", "version": 1, "tier": "org", "control": "pii", "when": {when}, "then": "redact"}}]}}"#);
            assert!(HandoffPolicy::load(&doc).is_err(), "depth {depth}");
        }
    }

    #[test]
    fn a_mistyped_operand_fails_to_load_instead_of_never_firing() {
        let leaf = |m: &str, op: &str, v: Value| json!({"id": "r", "version": 1, "tier": "org", "control": "pii",
                                                        "when": {"all": [{"metric": m, "op": op, "value": v}]}, "then": "block"});
        for (m, op, v) in [
            ("label.finance", "==", json!("true")),
            ("recipient.role.finance", "!=", json!(0)),
            ("pii.count", ">", json!("0")),
            ("verified", ">", json!(1)),
            ("client", "==", json!(true)),
            ("client", "in", json!(["sdk", 1])),
            ("client", "in", json!("sdk")),
            ("items.count", "contains", json!("1")),
            ("pii.count", "starts_with", json!("1")),
        ] {
            let err = HandoffPolicy::load(&one_rule(leaf(m, op, v.clone()))).unwrap_err();
            assert!(err.contains("operand"), "{m} {op} {v}: {err}");
        }
        for (m, op, v) in [
            ("label.finance", "==", json!(true)),
            ("pii.count", ">=", json!(1)),
            ("items.count", "in", json!([1, 2])),
            ("client", "in", json!(["sdk", "codex"])),
            ("sender", "starts_with", json!("agent-")),
            ("deployment", "!=", json!("shared")),
        ] {
            assert!(HandoffPolicy::load(&one_rule(leaf(m, op, v.clone()))).is_ok(), "{m} {op} {v}");
        }
    }

    #[test]
    fn the_digest_does_not_depend_on_key_order_or_whitespace() {
        let a = r#"{"id":"p","version":1,"rules":[{"id":"r","version":2,"tier":"org","control":"pii","when":{"metric":"pii.count","op":">","value":0},"then":"redact","why":"w"}]}"#;
        let b = r#"{ "rules": [ { "then": "redact", "why": "w", "when": { "value": 0, "op": ">", "metric": "pii.count" },
                     "control": "pii", "tier": "org", "version": 2, "id": "r" } ], "version": 1, "id": "p" }"#;
        assert_eq!(HandoffPolicy::load(a).unwrap().digest, HandoffPolicy::load(b).unwrap().digest);
    }

    #[test]
    fn facts_answer_every_known_metric() {
        let labels: BTreeSet<String> = ["finance".to_string()].into();
        let roles = BTreeSet::new();
        let f = Facts { verified: true, deployment: "local", client: "sdk", sender: "a", recipient: "b", pii: 2,
                        secrets: 0, items: 1, labels: &labels, roles: &roles };
        for m in FACTS {
            assert!(f.get(m).is_some(), "{m}");
        }
        assert_eq!(f.get("label.finance"), Some(json!(true)));
        assert_eq!(f.get("label.other"), Some(json!(false)));
        assert_eq!(f.get("recipient.role.finance"), Some(json!(false)));
        assert_eq!(f.get("pii.count"), Some(json!(2)));
    }
}
