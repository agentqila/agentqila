//! Framework-based compliance scanner (plan 2026-11-22 master plan, pillar "Compliance scanning").
//!
//! A framework pack is DATA (`packs/*.json`, embedded): controls with a reference, a plain-language requirement, a check type
//! (automatic, manual attestation or not applicable), an evidence key, a pass rule, a severity and a fix pointer (an Admin page key).
//! The scan is a pure function of the pack, an evidence map the host collected from modules that already exist, the stored
//! attestations and the time it is handed. Hosts (Python) collect evidence, store scans and attestations, and gate who may run them.
//! Wording rule: readiness against the controls we can check; not a certification or legal advice; "not assessed" is never compliant.
pub mod engine;
pub mod evidence;
pub mod model;
pub mod posture;
pub mod rescan;

use model::Pack;
use serde_json::{json, Map, Value};
use std::sync::OnceLock;

const RAW: &[(&str, &str)] = &[
    ("gdpr", include_str!("../packs/gdpr.json")),
    ("soc2", include_str!("../packs/soc2.json")),
    ("hipaa", include_str!("../packs/hipaa.json")),
    ("iso27001", include_str!("../packs/iso27001.json")),
    ("eu_ai_act", include_str!("../packs/eu_ai_act.json")),
    ("pci_dss", include_str!("../packs/pci_dss.json")),
    ("ccpa", include_str!("../packs/ccpa.json")),
];

/// Every pack, in display order. A malformed pack is a build error caught by the tests, never a runtime surprise.
pub fn packs() -> &'static [Pack] {
    static P: OnceLock<Vec<Pack>> = OnceLock::new();
    P.get_or_init(|| RAW.iter().map(|(id, t)| serde_json::from_str::<Pack>(t).unwrap_or_else(|e| panic!("pack {id}: {e}"))).collect())
}

/// One pack by id.
pub fn pack(id: &str) -> Option<&'static Pack> {
    packs().iter().find(|p| p.id == id)
}

/// The framework list: id, name, status (`available` or `coming`), control counts, summary.
pub fn frameworks() -> Value {
    json!({"frameworks": packs().iter().map(|p| json!({
        "id": p.id, "name": p.name, "status": p.status, "version": p.version, "summary": p.summary,
        "controls": p.controls.len(),
        "automatic": p.controls.iter().filter(|c| c.check == model::Check::Automatic).count(),
        "manual": p.controls.iter().filter(|c| c.check == model::Check::Manual).count(),
    })).collect::<Vec<_>>(), "disclaimer": engine::DISCLAIMER})
}

fn arr(v: &Value, k: &str) -> Vec<Value> {
    v.get(k).and_then(Value::as_array).cloned().unwrap_or_default()
}

/// One JSON entry point for hosts: `op` names the decision, `input` is a JSON object, the answer is JSON text.
/// Ops: `frameworks`, `pack`, `evidence_catalog`, `scan`, `check_attestation`, `csv`, `rescan_due`, `posture`, `posture_scan`, `posture_check_attestation`.
pub fn run_op(op: &str, input: &str) -> Result<String, String> {
    let v: Value = serde_json::from_str(input).map_err(|_| "input is not valid JSON".to_string())?;
    let fw = v.get("framework").and_then(Value::as_str).unwrap_or("");
    let now = v.get("now").and_then(Value::as_i64).unwrap_or(0);
    let need = || pack(fw).ok_or_else(|| "unknown framework".to_string());
    let out = match op {
        "frameworks" => frameworks(),
        "pack" => serde_json::to_value(need()?).map_err(|_| "pack could not be written".to_string())?,
        "evidence_catalog" => evidence::catalog(),
        "scan" => {
            let p = need()?;
            if p.status != "available" {
                return Err("framework is not available yet".into());
            }
            let empty = Map::new();
            engine::scan(p, v.get("evidence").and_then(Value::as_object).unwrap_or(&empty), &arr(&v, "attestations"), now)
        }
        "check_attestation" => match engine::check_attestation(need()?, v.get("attestation").unwrap_or(&Value::Null), now) {
            Ok(()) => json!({"ok": true}),
            Err(code) => json!({"ok": false, "code": code}),
        },
        "csv" => json!(engine::csv(v.get("scan").unwrap_or(&Value::Null))),
        "rescan_due" => rescan::due(&v),
        "posture" => serde_json::to_value(posture::posture()).map_err(|_| "posture could not be written".to_string())?,
        "posture_scan" => {
            let empty = Map::new();
            posture::scan(v.get("evidence").and_then(Value::as_object).unwrap_or(&empty), &arr(&v, "attestations"), now)
        }
        "posture_check_attestation" => match posture::check_attestation(v.get("attestation").unwrap_or(&Value::Null), now) {
            Ok(()) => json!({"ok": true}),
            Err(code) => json!({"ok": false, "code": code}),
        },
        other => return Err(format!("unknown compliance op: {}", other.chars().take(40).collect::<String>())),
    };
    Ok(out.to_string())
}
