use cc_compliance::model::Check;
use cc_compliance::{engine, evidence, pack, packs, run_op};
use serde_json::{json, Map, Value};

const FIX_PAGES: &[&str] = &["privacy", "custody", "access-reviews", "org-audit", "org-settings", "identity", "telemetry", "configuration",
    "incident-detector", "model-connections", "compliance-frameworks", "data-plane", "features", "tools", "agents", "gateways", "cost"];

fn ev(v: Value) -> Map<String, Value> {
    v.as_object().unwrap().clone()
}

fn status_of(scan: &Value, id: &str) -> String {
    scan["controls"].as_array().unwrap().iter().find(|c| c["id"] == id).unwrap()["status"].as_str().unwrap().to_string()
}

#[test]
fn packs_are_well_formed() {
    let keys: Vec<&str> = evidence::KEYS.iter().map(|k| k.0).collect();
    let mut ids = std::collections::BTreeSet::new();
    for p in packs() {
        for c in &p.controls {
            assert!(ids.insert(c.id.clone()), "duplicate control id {}", c.id);
            assert!(c.id.starts_with(match p.id.as_str() { "eu_ai_act" => "euai.", other => other }) || c.id.starts_with("iso27001."), "{}", c.id);
            assert!(FIX_PAGES.contains(&c.fix.as_str()), "{}: fix page {}", c.id, c.fix);
            assert!(!c.reference.is_empty() && !c.requirement.is_empty() && !c.title.is_empty(), "{}", c.id);
            match c.check {
                Check::Automatic => {
                    assert!(keys.contains(&c.evidence.as_deref().unwrap()), "{}: evidence key not in catalogue", c.id);
                    assert!(c.pass.is_some() && !c.why_pass.is_empty() && !c.why_fail.is_empty(), "{}", c.id);
                }
                Check::Manual => assert!(c.evidence.is_none() && c.pass.is_none(), "{}", c.id),
                Check::NotApplicable => assert!(!c.na_reason.is_empty(), "{}", c.id),
            }
        }
    }
}

#[test]
fn shipped_and_coming_frameworks() {
    for id in ["gdpr", "soc2", "hipaa", "iso27001", "eu_ai_act"] {
        let p = pack(id).unwrap();
        assert_eq!(p.status, "available");
        assert!(p.controls.len() >= 10, "{id}");
        assert!(p.controls.iter().any(|c| c.check == Check::Manual) && p.controls.iter().any(|c| c.check == Check::Automatic), "{id}");
    }
    for id in ["pci_dss", "ccpa"] {
        assert_eq!(pack(id).unwrap().status, "coming");
        assert!(pack(id).unwrap().controls.is_empty());
        assert!(run_op("scan", &json!({"framework": id}).to_string()).is_err(), "a coming framework is not scanned");
    }
    assert!(run_op("scan", r#"{"framework":"nope"}"#).is_err());
}

#[test]
fn no_evidence_is_never_compliant() {
    let p = pack("gdpr").unwrap();
    let s = engine::scan(p, &Map::new(), &[], 1000);
    assert_eq!(s["readiness_pct"], 0);
    assert_eq!(s["counts"]["compliant"], 0);
    assert_eq!(s["counts"]["not_assessed"], p.controls.len());
    assert!(s["disclaimer"].as_str().unwrap().contains("not a certification"));
}

#[test]
fn rules_pass_fail_and_partial() {
    let p = pack("gdpr").unwrap();
    let good = ev(json!({"privacy.mode": "sealed", "keys.health": "ok", "guard.pii_redaction": true, "access.token_enforcement": "require_token",
        "audit.rows_30d": 40, "dsr.available": true, "egress.strict": true, "telemetry.export_enabled": false, "access.reviews_closed_90d": 1}));
    let s = engine::scan(p, &good, &[], 1000);
    assert_eq!(s["counts"]["not_compliant"], 0);
    assert_eq!(s["counts"]["compliant"], 9);
    let bad = ev(json!({"privacy.mode": "standard", "keys.health": "local", "access.token_enforcement": "attribute_only", "audit.rows_30d": 0,
        "telemetry.export_enabled": true, "access.reviews_closed_90d": 0}));
    let s = engine::scan(p, &bad, &[], 1000);
    assert_eq!(status_of(&s, "gdpr.art5-1f.confidentiality"), "not_compliant");
    assert_eq!(status_of(&s, "gdpr.art32-1a.encryption"), "needs_attention");
    assert_eq!(status_of(&s, "gdpr.art32-1b.access"), "needs_attention");
    assert_eq!(status_of(&s, "gdpr.art28.telemetry"), "needs_attention");
    assert_eq!(status_of(&s, "gdpr.art5-2.accountability"), "not_compliant");
    assert_eq!(status_of(&s, "gdpr.art25.by-design"), "not_assessed");
    assert!(s["counts"]["high_not_compliant"].as_u64().unwrap() >= 1);
}

#[test]
fn a_wrong_type_is_not_assessed_not_a_pass() {
    let p = pack("gdpr").unwrap();
    let s = engine::scan(p, &ev(json!({"audit.rows_30d": "many", "dsr.available": "yes"})), &[], 0);
    assert_eq!(status_of(&s, "gdpr.art5-2.accountability"), "not_assessed");
    assert_eq!(status_of(&s, "gdpr.art15-17.rights"), "not_assessed");
}

#[test]
fn attestations_count_until_they_expire() {
    let p = pack("gdpr").unwrap();
    let id = "gdpr.art30.records";
    let att = |at: i64, exp: Value, outcome: &str| json!({"control_id": id, "by": "ana", "at": at, "note": "ROPA in the wiki", "expires_at": exp, "outcome": outcome});
    let s = engine::scan(p, &Map::new(), &[att(10, json!(5000), "attested")], 1000);
    assert_eq!(status_of(&s, id), "attested");
    assert!(s["readiness_pct"].as_u64().unwrap() > 0, "an attested control counts");
    let s = engine::scan(p, &Map::new(), &[att(10, json!(500), "attested")], 1000);
    assert_eq!(status_of(&s, id), "needs_attention");
    let s = engine::scan(p, &Map::new(), &[att(10, Value::Null, "attested")], 1000);
    assert_eq!(status_of(&s, id), "attested", "no expiry never lapses");
    // the newest attestation wins
    let s = engine::scan(p, &Map::new(), &[att(10, json!(5000), "attested"), att(20, json!(100), "attested")], 1000);
    assert_eq!(status_of(&s, id), "needs_attention");
    // not applicable leaves the denominator
    let before = engine::scan(p, &Map::new(), &[], 1000)["counts"]["applicable"].as_u64().unwrap();
    let s = engine::scan(p, &Map::new(), &[att(10, Value::Null, "not_applicable")], 1000);
    assert_eq!(status_of(&s, id), "not_applicable");
    assert_eq!(s["counts"]["applicable"].as_u64().unwrap(), before - 1);
    // an attestation for an automatic control changes nothing
    let other = json!({"control_id": "gdpr.art5-1f.confidentiality", "by": "x", "at": 1, "note": "n", "outcome": "attested"});
    let s = engine::scan(p, &Map::new(), &[other], 1000);
    assert_eq!(status_of(&s, "gdpr.art5-1f.confidentiality"), "not_assessed");
}

#[test]
fn readiness_arithmetic_and_snapshot() {
    let p = pack("soc2").unwrap();
    let all = ev(json!({"access.token_enforcement": "require_token", "privacy.mode": "sealed", "access.sso_configured": true, "access.reviews_closed_90d": 2,
        "egress.strict": true, "audit.rows_30d": 5, "monitoring.anomaly_enabled": true, "guard.secret_scan": true}));
    let s = engine::scan(p, &all, &[], 77);
    let auto = p.controls.iter().filter(|c| c.check == Check::Automatic).count();
    assert_eq!(s["counts"]["compliant"], auto);
    let expect = ((auto * 100) as f64 / p.controls.len() as f64).round() as u64;
    assert_eq!(s["readiness_pct"].as_u64().unwrap(), expect);
    assert_eq!(s["scanned_at"], 77);
    assert_eq!(s["evidence_snapshot"]["privacy.mode"], "sealed");
    assert_eq!(s["evidence_snapshot"]["keys.health"], Value::Null, "unread evidence is recorded as null");
    // deterministic
    assert_eq!(s, engine::scan(p, &all, &[], 77));
}

#[test]
fn attestation_validation() {
    let p = pack("hipaa").unwrap();
    let base = json!({"control_id": "hipaa.164-308b.baa", "by": "ana", "note": "BAAs filed", "outcome": "attested"});
    assert!(engine::check_attestation(p, &base, 100).is_ok());
    let with = |k: &str, v: Value| { let mut b = base.clone(); b[k] = v; b };
    assert_eq!(engine::check_attestation(p, &with("control_id", json!("nope")), 100), Err("unknown_control"));
    assert_eq!(engine::check_attestation(p, &with("control_id", json!("hipaa.164-312b.audit")), 100), Err("not_attestable"));
    assert_eq!(engine::check_attestation(p, &with("by", json!(" ")), 100), Err("who_required"));
    assert_eq!(engine::check_attestation(p, &with("note", json!("")), 100), Err("note_required"));
    assert_eq!(engine::check_attestation(p, &with("note", json!("x".repeat(501))), 100), Err("note_too_long"));
    assert_eq!(engine::check_attestation(p, &with("outcome", json!("maybe")), 100), Err("bad_outcome"));
    assert_eq!(engine::check_attestation(p, &with("expires_at", json!(50)), 100), Err("expiry_in_past"));
    assert_eq!(engine::check_attestation(p, &with("expires_at", json!(100 + engine::MAX_VALIDITY_S + 1)), 100), Err("expiry_too_far"));
    assert_eq!(engine::check_attestation(p, &with("expires_at", json!("soon")), 100), Err("bad_expiry"));
}

#[test]
fn csv_neutralises_formulas_and_keeps_the_disclaimer() {
    let scan = json!({"framework": "gdpr", "name": "GDPR", "readiness_pct": 10, "controls": [
        {"id": "a", "reference": "r", "title": "=HYPERLINK(\"x\")", "status": "compliant", "severity": "low", "why": "ok, \"fine\"",
         "evidence_key": null, "evidence_value": null, "attestation": null}]});
    let t = engine::csv(&scan);
    assert!(t.contains("\"'=HYPERLINK("), "{t}");
    assert!(t.contains("\"ok, \"\"fine\"\"\""));
    assert!(t.contains("not a certification"));
}

#[test]
fn run_op_surface() {
    let l: Value = serde_json::from_str(&run_op("frameworks", "{}").unwrap()).unwrap();
    assert_eq!(l["frameworks"].as_array().unwrap().len(), 7);
    let c: Value = serde_json::from_str(&run_op("evidence_catalog", "{}").unwrap()).unwrap();
    assert!(c["keys"].as_array().unwrap().iter().all(|k| k["used"] == true), "every catalogue key is read by some pack");
    assert!(run_op("bogus", "{}").is_err());
    assert!(run_op("scan", "not json").is_err());
}

#[test]
fn retention_models_and_residency_are_automatic_checks() {
    let p = pack("gdpr").unwrap();
    let st = |e: Value| { let s = engine::scan(p, &ev(e), &[], 1); (status_of(&s, "gdpr.art5-1e.retention"), status_of(&s, "gdpr.art44.model-location"), status_of(&s, "gdpr.art25.model-content")) };
    assert_eq!(st(json!({})), ("not_assessed".into(), "not_assessed".into(), "not_assessed".into()));
    assert_eq!(st(json!({"retention.days": 90, "residency.unknown_location_connections": 0, "models.third_party_content": "none"})),
               ("compliant".into(), "compliant".into(), "compliant".into()));
    assert_eq!(st(json!({"retention.days": 500, "residency.unknown_location_connections": 2, "models.third_party_content": "redacted"})),
               ("needs_attention".into(), "not_compliant".into(), "needs_attention".into()));
    assert_eq!(st(json!({"retention.days": 3000, "models.third_party_content": "full"})).0, "not_compliant");
    assert_eq!(st(json!({"models.third_party_content": "full"})).2, "not_compliant");
    for (id, key) in [("hipaa", "models.third_party_content"), ("iso27001", "retention.days")] {
        assert!(pack(id).unwrap().controls.iter().any(|c| c.evidence.as_deref() == Some(key)), "{id} reads {key}");
    }
}

#[test]
fn rescan_is_off_unless_on_and_clamps_the_interval() {
    let due = |v: Value| -> Value { serde_json::from_str(&run_op("rescan_due", &v.to_string()).unwrap()).unwrap() };
    assert_eq!(due(json!({"now": 10})) ["due"], false, "unset is off");
    assert_eq!(due(json!({"setting": "off", "now": 10}))["due"], false);
    assert_eq!(due(json!({"setting": "on", "now": 10}))["due"], true, "never scanned is due");
    assert_eq!(due(json!({"setting": "on", "now": 10}))["interval_s"], 86_400);
    assert_eq!(due(json!({"setting": "on", "interval_s": "60", "now": 10}))["interval_s"], 3_600, "min one hour");
    assert_eq!(due(json!({"setting": "on", "interval_s": 99999999, "now": 10}))["interval_s"], 30 * 86_400);
    assert_eq!(due(json!({"setting": "on", "interval_s": "junk", "now": 10}))["interval_s"], 86_400);
    assert_eq!(due(json!({"setting": "on", "interval_s": 3600, "last_scan_at": 1000, "now": 4599}))["due"], false);
    assert_eq!(due(json!({"setting": "on", "interval_s": 3600, "last_scan_at": 1000, "now": 4600}))["due"], true);
}

