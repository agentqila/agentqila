//! Injection events seen from the guardrails (`cc_guardrail_events` rows), as a run-scoped summary and as
//! producer-shaped findings for the Action Center. Rows carry rule, action, source and ids, never the matched text, and
//! nothing here reads or returns any.

use crate::guardrails::{classify_source_with, SourceClass, INJECTION_RULE_PREFIXES, LOCAL_READ_TOOLS};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};

/// The newest events a summary lists.
pub const NEWEST_EVENTS: usize = 20;

/// One guardrail event row (content-free).
#[derive(Debug, Clone, Deserialize)]
pub struct EventRow {
    /// `prompt_injection/ignore_instructions`, `secrets/detected`, ...
    pub rule_name: String,
    /// `block` or `warn`.
    pub action_taken: String,
    /// `tool`, `agent`, `llm_call`, ...
    #[serde(default)]
    pub source_type: String,
    /// The tool name (or `user_message`).
    #[serde(default)]
    pub source_name: String,
    /// The run the event belongs to.
    #[serde(default)]
    pub run_id: Option<String>,
    /// The turn.
    #[serde(default)]
    pub turn_seq: Option<i64>,
    /// When (as the store gives it: a number or a string).
    #[serde(default)]
    pub timestamp: Value,
}

/// A finding in the shape the Action Center adopts.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Finding {
    /// `guard_false_positive` or `injection_external`.
    pub kind: &'static str,
    /// One line.
    pub title: String,
    /// Counts behind the title.
    pub evidence: Value,
    /// Who owns the fix (`workspace` for a rule or an allow-list).
    pub owner_scope: String,
    /// What it costs or risks.
    pub impact: String,
}

fn is_injection(rule: &str) -> bool {
    INJECTION_RULE_PREFIXES.iter().any(|p| rule.starts_with(p))
}

fn default_tools() -> Vec<String> {
    LOCAL_READ_TOOLS.iter().map(|s| s.to_string()).collect()
}

fn class_of(r: &EventRow, tools: &[String]) -> SourceClass {
    classify_source_with(&r.source_type, &r.source_name, tools)
}

/// Counts by rule, source type, source name, action and source class, and the newest events (newest first by
/// turn, then input order reversed), for one run. `rows` are in time order, oldest first.
pub fn summarize(rows: &[EventRow], local_tools: Option<&[String]>) -> Value {
    let owned;
    let tools = match local_tools {
        Some(t) => t,
        None => {
            owned = default_tools();
            &owned
        }
    };
    let inj: Vec<&EventRow> = rows.iter().filter(|r| is_injection(&r.rule_name)).collect();
    let mut by_rule: BTreeMap<&str, u64> = BTreeMap::new();
    let mut by_type: BTreeMap<&str, u64> = BTreeMap::new();
    let mut by_name: BTreeMap<&str, u64> = BTreeMap::new();
    let mut by_action: BTreeMap<&str, u64> = BTreeMap::new();
    let mut by_class: BTreeMap<&str, BTreeMap<&str, u64>> = BTreeMap::new();
    for r in &inj {
        *by_rule.entry(&r.rule_name).or_default() += 1;
        *by_type.entry(&r.source_type).or_default() += 1;
        *by_name.entry(&r.source_name).or_default() += 1;
        *by_action.entry(&r.action_taken).or_default() += 1;
        *by_class.entry(class_of(r, tools).as_str()).or_default().entry(&r.action_taken).or_default() += 1;
    }
    let newest: Vec<Value> = inj
        .iter()
        .rev()
        .take(NEWEST_EVENTS)
        .map(|r| {
            json!({
                "rule_name": r.rule_name, "action_taken": r.action_taken, "source_type": r.source_type,
                "source_name": r.source_name, "source_class": class_of(r, tools).as_str(),
                "turn_seq": r.turn_seq, "timestamp": r.timestamp,
            })
        })
        .collect();
    json!({
        "total": inj.len(),
        "by_rule": by_rule, "by_source_type": by_type, "by_source_name": by_name, "by_action": by_action,
        "by_class": by_class, "newest": newest,
    })
}

/// Findings over events from any number of runs: a rule that blocked local reads (probable false positive), and an
/// injection seen through an external tool (a real exposure, whatever was done with it).
pub fn findings(rows: &[EventRow], owner_scope: &str, local_tools: Option<&[String]>) -> Vec<Finding> {
    let owned;
    let tools = match local_tools {
        Some(t) => t,
        None => {
            owned = default_tools();
            &owned
        }
    };
    // rule -> (blocked local reads, runs)
    let mut fp: BTreeMap<&str, (u64, BTreeSet<&str>)> = BTreeMap::new();
    // tool -> (events, blocked, runs)
    let mut ext: BTreeMap<&str, (u64, u64, BTreeSet<&str>)> = BTreeMap::new();
    for r in rows.iter().filter(|r| is_injection(&r.rule_name)) {
        let run = r.run_id.as_deref().unwrap_or("");
        match class_of(r, tools) {
            SourceClass::LocalRead if r.action_taken == "block" => {
                let e = fp.entry(&r.rule_name).or_default();
                e.0 += 1;
                e.1.insert(run);
            }
            SourceClass::External if r.source_type != "llm_call" => {
                let e = ext.entry(&r.source_name).or_default();
                e.0 += 1;
                e.2.insert(run);
                if r.action_taken == "block" {
                    e.1 += 1;
                }
            }
            _ => {}
        }
    }
    let mut out = Vec::new();
    for (rule, (n, runs)) in fp {
        out.push(Finding {
            kind: "guard_false_positive",
            title: format!(
                "Rule {rule} blocked {n} local read{} in {} run{}: allow-list the source or switch the rule to warn",
                if n == 1 { "" } else { "s" }, runs.len(), if runs.len() == 1 { "" } else { "s" }
            ),
            evidence: json!({"rule_name": rule, "blocked_local_reads": n, "runs": runs.len()}),
            owner_scope: owner_scope.to_string(),
            impact: "Legitimate file reads were withheld from the model; set the rule's local_read_action to warn to record them instead.".to_string(),
        });
    }
    for (tool, (n, blocked, runs)) in ext {
        let shown = if tool.is_empty() { "an unnamed tool" } else { tool };
        out.push(Finding {
            kind: "injection_external",
            title: format!("Injection seen via external tool {shown}"),
            evidence: json!({"source_name": tool, "events": n, "blocked": blocked, "runs": runs.len()}),
            owner_scope: owner_scope.to_string(),
            impact: "Text from outside the machine matched an injection rule; check the source and keep this tool's output blocked.".to_string(),
        });
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn row(rule: &str, action: &str, st: &str, name: &str, run: &str) -> EventRow {
        EventRow {
            rule_name: rule.into(), action_taken: action.into(), source_type: st.into(), source_name: name.into(),
            run_id: Some(run.into()), turn_seq: Some(1), timestamp: Value::Null,
        }
    }

    #[test]
    fn false_positive_finding_counts_blocked_local_reads_and_runs() {
        let rows = vec![
            row("prompt_injection/a", "block", "tool", "Read", "r1"),
            row("prompt_injection/a", "block", "tool", "Grep", "r1"),
            row("prompt_injection/a", "block", "tool", "Read", "r2"),
            row("prompt_injection/a", "warn", "tool", "Read", "r3"),
        ];
        let f = findings(&rows, "workspace", None);
        assert_eq!(f.len(), 1);
        assert_eq!(f[0].kind, "guard_false_positive");
        assert_eq!(f[0].evidence["blocked_local_reads"], 3);
        assert_eq!(f[0].evidence["runs"], 2);
        assert!(f[0].title.contains("blocked 3 local reads in 2 runs"));
    }

    #[test]
    fn external_finding_and_no_finding_for_user_or_secrets() {
        let rows = vec![
            row("indirect_injection/x", "block", "tool", "WebFetch", "r1"),
            row("prompt_injection/a", "block", "llm_call", "user_message", "r1"),
            row("secrets/detected", "block", "tool", "Read", "r1"),
        ];
        let f = findings(&rows, "org", None);
        assert_eq!(f.len(), 1);
        assert_eq!(f[0].kind, "injection_external");
        assert_eq!(f[0].title, "Injection seen via external tool WebFetch");
        assert_eq!(f[0].owner_scope, "org");
    }

    #[test]
    fn summary_counts_and_never_carries_text() {
        let rows = vec![
            row("prompt_injection/a", "warn", "tool", "Read", "r1"),
            row("prompt_injection/a", "block", "tool", "WebFetch", "r1"),
            row("secrets/detected", "block", "tool", "Read", "r1"),
        ];
        let s = summarize(&rows, None);
        assert_eq!(s["total"], 2);
        assert_eq!(s["by_class"]["local_read"]["warn"], 1);
        assert_eq!(s["by_class"]["external"]["block"], 1);
        assert_eq!(s["newest"][0]["source_name"], "WebFetch");
        assert!(!s.to_string().contains("matched"));
    }
}
