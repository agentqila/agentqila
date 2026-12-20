use cc_compliance::model::Check;
use cc_compliance::posture::{check_attestation, posture, rollup, scan};
use cc_compliance::{evidence, frameworks, pack, run_op};
use serde_json::{json, Map, Value};

const FIX_PAGES: &[&str] = &["configuration", "incident-detector", "tools", "agents", "gateways", "cost", "identity", "agentic-posture"];

fn ev(v: Value) -> Map<String, Value> {
    v.as_object().unwrap().clone()
}

fn good() -> Map<String, Value> {
    ev(json!({"guard.injection_scan": true, "guard.secret_scan": true, "tools.unregistered_policy": "withhold", "identity.agents_with_owner_pct": 100,
        "access.token_enforcement": "require_token", "gateways.quarantined_count": 0, "a2a.agents_without_credential": 0,
        "budgets.configured_levels": 3, "monitoring.anomaly_enabled": true, "egress.strict": true}))
}

fn att(id: &str) -> Value {
    json!({"control_id": id, "by": "ana", "at": 1, "note": "reviewed", "outcome": "attested"})
}

fn all_attested() -> Vec<Value> {
    posture().criteria.iter().filter(|c| c.check == Check::Manual).map(|c| att(&c.id)).collect()
}

fn status(s: &Value, list: &str, id: &str) -> String {
    s[list].as_array().unwrap().iter().find(|c| c["id"] == id).unwrap()["status"].as_str().unwrap().to_string()
}

#[test]
fn the_owasp_pack_is_not_a_compliance_framework() {
    assert!(pack("owasp_agentic_2026").is_none());
    assert!(!frameworks().to_string().contains("owasp"));
    assert_eq!(frameworks()["frameworks"].as_array().unwrap().len(), 7);
}

#[test]
fn posture_definition_is_well_formed() {
    let p = posture();
    assert_eq!(p.id, "agentic_posture");
    assert_eq!(p.title, "Agentic security posture");
    assert!(p.source_note.contains("OWASP Top 10 for Agentic Applications 2026") && p.source_note.contains("verify against the official document"));
    let keys: Vec<&str> = evidence::KEYS.iter().map(|k| k.0).collect();
    let mut ids = std::collections::BTreeSet::new();
    let risk_ids: Vec<String> = (1..=10).map(|i| format!("ASI{i:02}")).collect();
    assert_eq!(p.risks.iter().map(|r| r.id.clone()).collect::<Vec<_>>(), risk_ids);
    for c in &p.criteria {
        assert!(ids.insert(c.id.clone()), "duplicate criterion {}", c.id);
        assert!(c.id.starts_with("agentic."), "{}", c.id);
        assert!(p.areas.iter().any(|a| a.id == c.area), "{}: area", c.id);
        assert!(FIX_PAGES.contains(&c.fix.as_str()), "{}: fix {}", c.id, c.fix);
        assert!(!c.statement.is_empty() && !c.risks.is_empty() && !c.why_fail.is_empty(), "{}", c.id);
        assert!(c.risks.iter().all(|r| risk_ids.contains(r)), "{}: unknown risk", c.id);
        match c.check {
            Check::Automatic => {
                assert!(keys.contains(&c.evidence.as_deref().unwrap()), "{}: evidence key not in KEYS", c.id);
                assert!(c.pass.is_some() && !c.why_pass.is_empty(), "{}", c.id);
            }
            Check::Manual => assert!(c.evidence.is_none() && c.pass.is_none(), "{}", c.id),
            Check::NotApplicable => panic!("{}: a posture criterion is never not-applicable by design", c.id),
        }
    }
    for r in &p.risks {
        assert!(p.criteria.iter().any(|c| c.risks.contains(&r.id)), "{} has no criterion", r.id);
    }
    let manual: Vec<&str> = p.criteria.iter().filter(|c| c.check == Check::Manual).map(|c| c.id.as_str()).collect();
    assert_eq!(manual, ["agentic.oversight.high_impact_review", "agentic.code.sandboxed", "agentic.memory.write_validation"]);
}

#[test]
fn evidence_catalogue_marks_posture_keys_as_used() {
    let cat = evidence::catalog();
    let used = |k: &str| cat["keys"].as_array().unwrap().iter().find(|x| x["key"] == k).unwrap()["used"] == true;
    assert!(used("tools.unregistered_policy") && used("egress.strict") && used("access.token_enforcement"));
}

#[test]
fn rollup_semantics() {
    assert_eq!(rollup(&["met", "met"]), "covered");
    assert_eq!(rollup(&["met", "attested"]), "covered");
    assert_eq!(rollup(&["met", "not_met"]), "partial", "one failing criterion keeps a risk from Covered");
    assert_eq!(rollup(&["met", "not_attested"]), "partial");
    assert_eq!(rollup(&["partly_met"]), "partial");
    assert_eq!(rollup(&["not_met"]), "gap");
    assert_eq!(rollup(&["not_attested"]), "gap");
    assert_eq!(rollup(&["not_assessed", "not_attested"]), "gap");
    assert_eq!(rollup(&["not_assessed", "not_assessed"]), "not_assessed");
    assert_eq!(rollup(&["met", "not_assessed"]), "partial", "an unassessed criterion never lifts a risk to Covered");
    assert_eq!(rollup(&["not_applicable"]), "not_assessed");
    assert_eq!(rollup(&[]), "not_assessed");
}

#[test]
fn nothing_passes_without_evidence() {
    let s = scan(&Map::new(), &[], 1);
    for c in s["criteria"].as_array().unwrap() {
        let st = c["status"].as_str().unwrap();
        assert!(st == "not_assessed" || st == "not_attested", "{}: {st}", c["id"]);
    }
    assert_eq!(s["counts"]["met"], 0);
    for r in s["risks"].as_array().unwrap() {
        assert_ne!(r["status"], "covered", "{}", r["id"]);
    }
}

#[test]
fn all_good_with_attestations_covers_every_risk() {
    let s = scan(&good(), &all_attested(), 5);
    assert_eq!(s["counts"]["not_met"], 0);
    assert_eq!(s["counts"]["risks_covered"], 10, "{}", s["risks"]);
}

#[test]
fn unattested_manual_criteria_leave_gaps() {
    let s = scan(&good(), &[], 5);
    assert_eq!(status(&s, "risks", "ASI06"), "gap");
    assert_eq!(status(&s, "risks", "ASI09"), "gap");
    assert_eq!(status(&s, "risks", "ASI05"), "partial", "egress allowlist is met, sandbox is unattested");
    assert_eq!(status(&s, "risks", "ASI01"), "covered");
    assert_eq!(s["counts"]["risks_covered"], 7);
    assert_eq!(status(&s, "criteria", "agentic.code.sandboxed"), "not_attested");
}

#[test]
fn one_failing_criterion_makes_a_risk_partial_and_all_failing_make_it_a_gap() {
    let mut e = good();
    e.insert("budgets.configured_levels".into(), json!(1));
    let s = scan(&e, &all_attested(), 5);
    assert_eq!(status(&s, "criteria", "agentic.spend.two_levels"), "partly_met");
    assert_eq!(status(&s, "risks", "ASI08"), "partial");
    e.insert("budgets.configured_levels".into(), json!(0));
    e.insert("monitoring.anomaly_enabled".into(), json!(false));
    let s = scan(&e, &all_attested(), 5);
    assert_eq!(status(&s, "criteria", "agentic.spend.two_levels"), "not_met");
    assert_eq!(status(&s, "risks", "ASI08"), "gap", "both criteria of ASI08 fail");
    assert_eq!(status(&s, "risks", "ASI10"), "partial", "the owner criterion still holds");
}

#[test]
fn a_wrong_type_or_missing_key_is_not_assessed() {
    let mut e = good();
    e.insert("gateways.quarantined_count".into(), json!("none"));
    e.remove("tools.unregistered_policy");
    let s = scan(&e, &all_attested(), 5);
    assert_eq!(status(&s, "criteria", "agentic.supply.no_quarantine"), "not_assessed");
    assert_eq!(status(&s, "criteria", "agentic.tools.unregistered_withheld"), "not_assessed");
    assert_eq!(status(&s, "risks", "ASI04"), "not_assessed", "both ASI04 criteria are unassessable");
    assert_eq!(status(&s, "risks", "ASI02"), "partial");
}

#[test]
fn legacy_owasp_attestations_still_count() {
    let old = json!({"control_id": "owasp.asi05", "by": "ana", "at": 1, "note": "sandboxed", "outcome": "attested"});
    let s = scan(&good(), &[old], 5);
    assert_eq!(status(&s, "criteria", "agentic.code.sandboxed"), "attested");
    assert_eq!(status(&s, "risks", "ASI05"), "covered");
    let expired = json!({"control_id": "agentic.code.sandboxed", "by": "ana", "at": 1, "note": "x", "outcome": "attested", "expires_at": 3});
    assert_eq!(status(&scan(&good(), &[expired], 5), "criteria", "agentic.code.sandboxed"), "not_attested");
}

#[test]
fn attestation_checks() {
    let ok = |a: Value| check_attestation(&a, 10);
    assert!(ok(att("agentic.code.sandboxed")).is_ok());
    assert_eq!(ok(att("agentic.spend.two_levels")), Err("not_attestable"));
    assert_eq!(ok(att("nope")), Err("unknown_control"));
    assert_eq!(ok(json!({"control_id": "agentic.code.sandboxed", "by": "ana", "note": ""})), Err("note_required"));
}

#[test]
fn ops_round_trip() {
    let out: Value = serde_json::from_str(&run_op("posture_scan", &json!({"evidence": good(), "attestations": [], "now": 7}).to_string()).unwrap()).unwrap();
    assert_eq!(out["scanned_at"], 7);
    assert_eq!(out["criteria"].as_array().unwrap().len(), 13);
    let d: Value = serde_json::from_str(&run_op("posture", "{}").unwrap()).unwrap();
    assert_eq!(d["title"], "Agentic security posture");
    let c: Value = serde_json::from_str(&run_op("posture_check_attestation", &json!({"attestation": att("agentic.code.sandboxed"), "now": 2}).to_string()).unwrap()).unwrap();
    assert_eq!(c["ok"], true);
}

fn crit<'a>(s: &'a Value, id: &str) -> &'a Value {
    s["criteria"].as_array().unwrap().iter().find(|c| c["id"] == id).unwrap()
}

#[test]
fn enable_names_a_registry_setting_with_a_valid_value() {
    let mut n = 0;
    for c in &posture().criteria {
        let Some(e) = &c.enable else { continue };
        n += 1;
        assert!(cc_safety::instance_settings::registry().iter().any(|d| d.name == e.setting), "{}: {} not in registry", c.id, e.setting);
        assert!(cc_safety::instance_settings::validate(&e.setting, &e.value).is_ok(), "{}: bad value {}", c.id, e.value);
        assert!(!e.label.is_empty(), "{}", c.id);
    }
    assert_eq!(n, 1);
}

#[test]
fn criterion_flips_to_met_when_its_setting_is_enabled() {
    let (id, key) = ("agentic.monitoring.detector", "monitoring.anomaly_enabled");
    let mut e = good();
    e.insert(key.into(), json!(false));
    let s = scan(&e, &all_attested(), 5);
    assert_eq!(status(&s, "criteria", id), "not_met");
    let en = &crit(&s, id)["enable"];
    assert_eq!((en["setting"].as_str(), en["value"].as_str()), (Some("CC_ANOMALY"), Some("on")));
    e.insert(key.into(), json!(true));
    assert_eq!(status(&scan(&e, &all_attested(), 5), "criteria", id), "met");
}

#[test]
fn criteria_without_a_single_setting_have_no_enable() {
    let s = scan(&good(), &all_attested(), 5);
    for c in s["criteria"].as_array().unwrap() {
        // token_required names no enable on purpose: CC_LOCAL_TOKEN_ENFORCEMENT only enforces in local mode with workspaces
        // (and shared mode always requires a token), so a "turn on" there could report met while enforcing nothing.
        if c["id"] != "agentic.monitoring.detector" {
            assert!(c["enable"].is_null(), "{}", c["id"]);
        }
    }
}

#[test]
fn scan_output_carries_enable() {
    let s = scan(&good(), &[], 5);
    assert_eq!(crit(&s, "agentic.monitoring.detector")["enable"]["setting"], "CC_ANOMALY");
    let risk_crit = s["risks"].as_array().unwrap().iter().find(|r| r["id"] == "ASI10").unwrap()["criteria"].as_array().unwrap().iter()
        .find(|c| c["id"] == "agentic.monitoring.detector").unwrap().clone();
    assert_eq!(risk_crit["enable"]["setting"], "CC_ANOMALY");
    let out: Value = serde_json::from_str(&run_op("posture_scan", &json!({"evidence": good(), "attestations": [], "now": 7}).to_string()).unwrap()).unwrap();
    assert!(crit(&out, "agentic.identity.token_required")["enable"].is_null());
}
