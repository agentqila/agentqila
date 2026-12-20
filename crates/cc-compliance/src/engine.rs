//! The scan: a pure function of a pack, an evidence map, the attestations and the time it is given.
//! Nothing here reads the clock, a database or the network, so the same inputs always give the same answer.
use crate::model::{Check, Control, Pack, Rule};
use serde_json::{json, Map, Value};

/// The honest wording every report carries.
pub const DISCLAIMER: &str = "Readiness against the controls we can check from this install. It is not a certification, an audit opinion or legal advice. A control that was not assessed is never counted as compliant.";

/// The honest wording the agentic security posture carries (it is a check against criteria, not a compliance claim).
pub const DISCLAIMER_POSTURE: &str = "A posture check against concrete criteria, read from this install or attested by a person. The OWASP list is a risk taxonomy, not a standard: this is not a certification and does not mean the install is secure. A criterion that could not be assessed is never counted as met.";

/// Longest note an attestation carries.
pub const MAX_NOTE: usize = 500;
/// Longest attestation validity, in seconds (two years).
pub const MAX_VALIDITY_S: i64 = 2 * 366 * 86_400;

/// Control statuses, in the order a table sorts them.
pub const STATUSES: &[&str] = &["not_compliant", "needs_attention", "not_assessed", "attested", "compliant", "not_applicable"];

fn num(v: &Value) -> Option<f64> {
    v.as_f64()
}

/// `Some(true/false)` when the rule can be evaluated against the value, `None` when it cannot (a wrong type is not a pass).
pub(crate) fn eval(rule: &Rule, v: &Value) -> Option<bool> {
    match rule.op.as_str() {
        "true" => v.as_bool(),
        "false" => v.as_bool().map(|b| !b),
        "eq" => Some(&rule.value == v),
        "ne" => Some(&rule.value != v),
        "gte" => Some(num(v)? >= num(&rule.value)?),
        "lte" => Some(num(v)? <= num(&rule.value)?),
        "in" => rule.value.as_array().map(|a| a.contains(v)),
        "not_in" => rule.value.as_array().map(|a| !a.contains(v)),
        _ => None,
    }
}

pub(crate) fn valid(att: &Value, now: i64) -> bool {
    match att.get("expires_at").and_then(Value::as_i64) {
        Some(e) => e > now,
        None => true,
    }
}

/// The newest attestation of a control (by `at`), if any.
pub(crate) fn latest<'a>(atts: &'a [Value], control_id: &str) -> Option<&'a Value> {
    atts.iter().filter(|a| a.get("control_id").and_then(Value::as_str) == Some(control_id))
        .max_by_key(|a| a.get("at").and_then(Value::as_i64).unwrap_or(0))
}

fn result(c: &Control, status: &str, why: &str, evidence_value: Option<&Value>, att: Option<&Value>) -> Value {
    json!({
        "id": c.id, "reference": c.reference, "title": c.title, "requirement": c.requirement, "check": c.check,
        "severity": c.severity, "fix": c.fix, "status": status, "why": why,
        "evidence_key": c.evidence, "evidence_value": evidence_value.cloned().unwrap_or(Value::Null),
        "attestation": att.cloned().unwrap_or(Value::Null),
    })
}

fn judge(c: &Control, evidence: &Map<String, Value>, atts: &[Value], now: i64) -> Value {
    match c.check {
        Check::NotApplicable => result(c, "not_applicable", &c.na_reason, None, None),
        Check::Manual => match latest(atts, &c.id) {
            None if !c.why_fail.is_empty() => result(c, "not_assessed", &format!("Needs a person to attest. Nothing is recorded yet. {}", c.why_fail), None, None),
            None => result(c, "not_assessed", "Needs a person to attest. Nothing is recorded yet.", None, None),
            Some(a) if !valid(a, now) => result(c, "needs_attention", "The last attestation has expired. Attest again.", None, Some(a)),
            Some(a) if a.get("outcome").and_then(Value::as_str) == Some("not_applicable") =>
                result(c, "not_applicable", "Marked not applicable by an administrator.", None, Some(a)),
            Some(a) => result(c, "attested", "Attested by a person. We did not check this ourselves.", None, Some(a)),
        },
        Check::Automatic => {
            let key = c.evidence.as_deref().unwrap_or("");
            let (Some(pass), Some(v)) = (c.pass.as_ref(), evidence.get(key)) else {
                return result(c, "not_assessed", "No evidence was available for this check.", None, None);
            };
            if v.is_null() {
                return result(c, "not_assessed", "No evidence was available for this check.", None, None);
            }
            match eval(pass, v) {
                None => result(c, "not_assessed", "The evidence was not in a form this check can read.", Some(v), None),
                Some(true) => result(c, "compliant", &c.why_pass, Some(v), None),
                Some(false) => {
                    if c.partial.as_ref().and_then(|p| eval(p, v)) == Some(true) {
                        result(c, "needs_attention", &format!("Partly met. {}", c.why_fail), Some(v), None)
                    } else {
                        result(c, "not_compliant", &c.why_fail, Some(v), None)
                    }
                }
            }
        }
    }
}

/// Scans `pack` against `evidence` (key to value) and `attestations` (`{control_id, by, at, note, expires_at?, outcome}`).
/// `now` is seconds since the epoch and is only used to decide whether an attestation has expired and to stamp the result.
pub fn scan(pack: &Pack, evidence: &Map<String, Value>, attestations: &[Value], now: i64) -> Value {
    let controls: Vec<Value> = pack.controls.iter().map(|c| judge(c, evidence, attestations, now)).collect();
    let count = |s: &str| controls.iter().filter(|c| c["status"] == s).count();
    let total = controls.len();
    let na = count("not_applicable");
    let ready = count("compliant") + count("attested");
    let assessable = total - na;
    let assessed = assessable - count("not_assessed");
    let pct = |n: usize| if assessable == 0 { 0 } else { ((n * 100) as f64 / assessable as f64).round() as u32 };
    let high_open = controls.iter().filter(|c| c["status"] == "not_compliant" && c["severity"] == "high").count();
    let mut snapshot = Map::new();
    for c in &pack.controls {
        if let Some(k) = &c.evidence {
            snapshot.insert(k.clone(), evidence.get(k).cloned().unwrap_or(Value::Null));
        }
    }
    json!({
        "framework": pack.id, "name": pack.name, "version": pack.version, "scanned_at": now,
        "readiness_pct": pct(ready), "assessed_pct": pct(assessed),
        "counts": {
            "total": total, "applicable": assessable, "compliant": count("compliant"), "attested": count("attested"),
            "not_compliant": count("not_compliant"), "needs_attention": count("needs_attention"),
            "not_assessed": count("not_assessed"), "not_applicable": na, "high_not_compliant": high_open,
        },
        "controls": controls, "evidence_snapshot": Value::Object(snapshot), "disclaimer": DISCLAIMER,
    })
}

/// Checks an attestation before the host stores it. `Ok(())` or a fixed reason code.
pub fn check_attestation(pack: &Pack, att: &Value, now: i64) -> Result<(), &'static str> {
    let cid = att.get("control_id").and_then(Value::as_str).unwrap_or("");
    let Some(c) = pack.controls.iter().find(|c| c.id == cid) else { return Err("unknown_control") };
    if c.check != Check::Manual {
        return Err("not_attestable");
    }
    check_attestation_fields(att, now)
}

/// The field checks every attestation shares (who, outcome, note, expiry), whatever it attests to.
pub(crate) fn check_attestation_fields(att: &Value, now: i64) -> Result<(), &'static str> {
    if att.get("by").and_then(Value::as_str).map(str::trim).unwrap_or("").is_empty() {
        return Err("who_required");
    }
    let outcome = att.get("outcome").and_then(Value::as_str).unwrap_or("attested");
    if outcome != "attested" && outcome != "not_applicable" {
        return Err("bad_outcome");
    }
    let note = att.get("note").and_then(Value::as_str).unwrap_or("").trim();
    if note.is_empty() {
        return Err("note_required");
    }
    if note.chars().count() > MAX_NOTE {
        return Err("note_too_long");
    }
    match att.get("expires_at") {
        None | Some(Value::Null) => {}
        Some(e) => {
            let Some(e) = e.as_i64() else { return Err("bad_expiry") };
            if e <= now {
                return Err("expiry_in_past");
            }
            if e - now > MAX_VALIDITY_S {
                return Err("expiry_too_far");
            }
        }
    }
    Ok(())
}

/// A CSV of one scan: one row per control. Cells that start with a formula character are neutralised.
pub fn csv(scan: &Value) -> String {
    fn cell(s: &str) -> String {
        let mut t = s.replace('\n', " ");
        if t.starts_with(['=', '+', '-', '@', '\t', '\r']) {
            t.insert(0, '\'');
        }
        format!("\"{}\"", t.replace('"', "\"\""))
    }
    let mut out = String::from("framework,control,reference,title,status,severity,why,evidence_key,evidence_value,attested_by,attested_at\n");
    let fw = scan["framework"].as_str().unwrap_or("");
    for c in scan["controls"].as_array().map(|a| a.as_slice()).unwrap_or(&[]) {
        let s = |k: &str| c[k].as_str().unwrap_or("").to_string();
        let ev = match &c["evidence_value"] { Value::Null => String::new(), v => v.to_string().trim_matches('"').to_string() };
        let (by, at) = (c["attestation"]["by"].as_str().unwrap_or("").to_string(), c["attestation"]["at"].as_i64().map(|n| n.to_string()).unwrap_or_default());
        let row = [fw.to_string(), s("id"), s("reference"), s("title"), s("status"), s("severity"), s("why"), s("evidence_key"), ev, by, at];
        out.push_str(&row.iter().map(|x| cell(x)).collect::<Vec<_>>().join(","));
        out.push('\n');
    }
    out.push_str(&format!("{}\n", cell(&format!("# {} Readiness {}% of controls we can check. {}", scan["name"].as_str().unwrap_or(""), scan["readiness_pct"], DISCLAIMER))));
    out
}
