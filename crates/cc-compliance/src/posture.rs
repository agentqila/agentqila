//! The agentic security posture: a criteria-based check, NOT a compliance framework.
//!
//! OWASP's Top 10 for Agentic Applications is a risk taxonomy, not a standard an install complies with. So this module does not
//! score "compliance". It lists concrete, measurable criteria (each read from evidence the install already holds, or attested by a
//! person) and says which of the ten risks those criteria support. A risk's status is COMPUTED here from its criteria, never asserted:
//! - Covered: every criterion that supports it is met or attested.
//! - Partial: some criterion is met, partly met or attested, but not all.
//! - Gap: none is met, and at least one is not met or is a manual criterion nobody has attested.
//! - Not assessed: no criterion could be assessed (evidence missing).
//! Evidence the host could not read leaves its criterion "not assessed"; it is never a pass.
use crate::engine::{check_attestation_fields, eval, latest, valid, DISCLAIMER_POSTURE};
use crate::model::{Check, Rule, Severity};
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use std::sync::OnceLock;

/// One agentic risk (ASI01 to ASI10) the criteria map to.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Risk {
    /// `ASI01` to `ASI10`.
    pub id: String,
    /// Short title.
    pub title: String,
}

/// A group of criteria in the table.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Area {
    /// Stable key.
    pub id: String,
    /// Display title.
    pub title: String,
}

/// One measurable criterion.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Criterion {
    /// Stable id, `agentic.<area>.<name>`.
    pub id: String,
    /// The area key.
    pub area: String,
    /// The concrete statement that is true or false.
    pub statement: String,
    /// Automatic (evidence) or manual (a person attests).
    pub check: Check,
    /// Evidence key (automatic).
    #[serde(default)]
    pub evidence: Option<String>,
    /// Pass rule (automatic).
    #[serde(default)]
    pub pass: Option<Rule>,
    /// Partly met when the pass rule fails but this holds.
    #[serde(default)]
    pub partial: Option<Rule>,
    /// Severity when not met.
    pub severity: Severity,
    /// Admin page key that fixes it.
    pub fix: String,
    /// The risks (ASI ids) this criterion supports.
    pub risks: Vec<String>,
    /// Why it is met.
    #[serde(default)]
    pub why_pass: String,
    /// Why it is not met, or for a manual criterion the stated gap.
    #[serde(default)]
    pub why_fail: String,
    /// Control ids of the retired OWASP framework pack whose attestations still count here.
    #[serde(default)]
    pub legacy_ids: Vec<String>,
    /// The single existing instance setting that, set to `value`, satisfies this criterion's own evidence.
    #[serde(default)]
    pub enable: Option<Enable>,
}

/// The one setting that turns a criterion on (passed through to the scan output unchanged).
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Enable {
    /// Registry setting name.
    pub setting: String,
    /// The value that satisfies the criterion.
    pub value: String,
    /// Plain-language label.
    pub label: String,
}

/// The posture definition (data, `packs/agentic_posture.json`).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Posture {
    /// `agentic_posture`.
    pub id: String,
    /// Display title.
    pub title: String,
    /// The source note shown under the title.
    pub source_note: String,
    /// The risk mapping table.
    pub risks: Vec<Risk>,
    /// Table groups, in order.
    pub areas: Vec<Area>,
    /// The criteria.
    pub criteria: Vec<Criterion>,
}

/// The embedded definition.
pub fn posture() -> &'static Posture {
    static P: OnceLock<Posture> = OnceLock::new();
    P.get_or_init(|| serde_json::from_str(include_str!("../packs/agentic_posture.json")).unwrap_or_else(|e| panic!("agentic posture: {e}")))
}

/// Criterion statuses: `met`, `partly_met`, `not_met`, `attested`, `not_attested`, `not_assessed`, `not_applicable`.
fn judge(c: &Criterion, evidence: &Map<String, Value>, atts: &[Value], now: i64) -> Value {
    let row = |status: &str, why: &str, ev: Option<&Value>, att: Option<&Value>| json!({
        "id": c.id, "area": c.area, "statement": c.statement, "check": c.check, "severity": c.severity, "fix": c.fix, "risks": c.risks, "enable": c.enable,
        "status": status, "why": why, "evidence_key": c.evidence, "evidence_value": ev.cloned().unwrap_or(Value::Null),
        "attestation": att.cloned().unwrap_or(Value::Null),
    });
    if c.check == Check::Manual {
        let att = std::iter::once(c.id.as_str()).chain(c.legacy_ids.iter().map(String::as_str)).filter_map(|id| latest(atts, id))
            .max_by_key(|a| a.get("at").and_then(Value::as_i64).unwrap_or(0));
        return match att {
            None => row("not_attested", &format!("Needs a person to attest. Nothing is recorded yet. {}", c.why_fail), None, None),
            Some(a) if !valid(a, now) => row("not_attested", "The last attestation has expired. Attest again.", None, Some(a)),
            Some(a) if a.get("outcome").and_then(Value::as_str) == Some("not_applicable") =>
                row("not_applicable", "Marked not applicable by an administrator.", None, Some(a)),
            Some(a) => row("attested", "Attested by a person. We did not check this ourselves.", None, Some(a)),
        };
    }
    let (Some(pass), Some(v)) = (c.pass.as_ref(), c.evidence.as_deref().and_then(|k| evidence.get(k))) else {
        return row("not_assessed", "No evidence was available for this check.", None, None);
    };
    if v.is_null() {
        return row("not_assessed", "No evidence was available for this check.", None, None);
    }
    match eval(pass, v) {
        None => row("not_assessed", "The evidence was not in a form this check can read.", Some(v), None),
        Some(true) => row("met", &c.why_pass, Some(v), None),
        Some(false) if c.partial.as_ref().and_then(|p| eval(p, v)) == Some(true) => row("partly_met", &format!("Partly met. {}", c.why_fail), Some(v), None),
        Some(false) => row("not_met", &c.why_fail, Some(v), None),
    }
}

/// The status of one risk from the statuses of the criteria that support it. Pure and never asserted by hand.
pub fn rollup(statuses: &[&str]) -> &'static str {
    let live: Vec<&&str> = statuses.iter().filter(|s| **s != "not_applicable").collect();
    let n = |f: &dyn Fn(&str) -> bool| live.iter().filter(|s| f(***s)).count();
    let good = n(&|s| s == "met" || s == "attested");
    let some = n(&|s| s == "partly_met");
    let bad = n(&|s| s == "not_met" || s == "not_attested");
    if live.is_empty() {
        "not_assessed"
    } else if good == live.len() {
        "covered"
    } else if good + some > 0 {
        "partial"
    } else if bad > 0 {
        "gap"
    } else {
        "not_assessed"
    }
}

/// Runs the posture check. `evidence` is the host's evidence map, `attestations` are `{control_id, by, at, note, expires_at?, outcome}`
/// (stored under the criterion id, or under a retired OWASP control id a criterion lists in `legacy_ids`).
pub fn scan(evidence: &Map<String, Value>, attestations: &[Value], now: i64) -> Value {
    let p = posture();
    let criteria: Vec<Value> = p.criteria.iter().map(|c| judge(c, evidence, attestations, now)).collect();
    let risks: Vec<Value> = p.risks.iter().map(|r| {
        let drivers: Vec<&Value> = criteria.iter().filter(|c| c["risks"].as_array().map_or(false, |a| a.iter().any(|x| x == r.id.as_str()))).collect();
        let statuses: Vec<&str> = drivers.iter().map(|c| c["status"].as_str().unwrap_or("not_assessed")).collect();
        json!({"id": r.id, "title": r.title, "status": rollup(&statuses),
            "criteria": drivers.iter().map(|c| json!({"id": c["id"], "statement": c["statement"], "status": c["status"], "fix": c["fix"], "check": c["check"], "enable": c["enable"]})).collect::<Vec<_>>()})
    }).collect();
    let count = |s: &str| criteria.iter().filter(|c| c["status"] == s).count();
    let rcount = |s: &str| risks.iter().filter(|r| r["status"] == s).count();
    json!({
        "id": p.id, "title": p.title, "source_note": p.source_note, "scanned_at": now,
        "areas": p.areas, "criteria": criteria, "risks": risks,
        "counts": {"criteria": criteria.len(), "met": count("met"), "partly_met": count("partly_met"), "not_met": count("not_met"),
            "attested": count("attested"), "not_attested": count("not_attested"), "not_assessed": count("not_assessed"),
            "risks_covered": rcount("covered"), "risks_partial": rcount("partial"), "risks_gap": rcount("gap"), "risks_not_assessed": rcount("not_assessed")},
        "disclaimer": DISCLAIMER_POSTURE,
    })
}

/// Checks an attestation of a manual criterion before the host stores it.
pub fn check_attestation(att: &Value, now: i64) -> Result<(), &'static str> {
    let cid = att.get("control_id").and_then(Value::as_str).unwrap_or("");
    let Some(c) = posture().criteria.iter().find(|c| c.id == cid) else { return Err("unknown_control") };
    if c.check != Check::Manual {
        return Err("not_attestable");
    }
    check_attestation_fields(att, now)
}
