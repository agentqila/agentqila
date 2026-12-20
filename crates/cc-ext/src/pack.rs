//! Declarative packs (the no-code tier): data only, no code, no network. A pack bundles
//!   connector_presets  - a connector kind plus a config (validated by the connector core; secrets as references only)
//!   dashboards         - `{page, spec}` validated by the widget registry (`cc-observe`)
//!   widgets            - `{page?, spec}` validated by the widget registry
//!   judges, rule_packs - OPTIONAL sections; shape-checked only. Their registries are rebuilt elsewhere, so a pack that
//!                        carries them is accepted and reported as `not_applied` (see `applies`).
use crate::manifest::prob;
use serde_json::{json, Value};

const SECTIONS: &[&str] = &["connector_presets", "dashboards", "widgets", "judges", "rule_packs"];
/// Sections this build applies on install (the rest are stored with the pack and reported).
pub const APPLIED: &[&str] = &["connector_presets", "dashboards", "widgets"];

fn item_id_ok(s: &str) -> bool {
    !s.is_empty() && s.len() <= 60 && s.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, '-' | '_'))
}

/// Problems of a `provides` block (empty when fine). A pack must provide at least one section.
pub fn validate_provides(p: Option<&Value>, ui_widget_granted: bool) -> Vec<Value> {
    let mut out = Vec::new();
    let Some(o) = p.and_then(Value::as_object) else {
        return vec![prob("provides", "required", "a pack provides at least one section")];
    };
    if o.is_empty() {
        out.push(prob("provides", "empty", "a pack provides at least one section"));
    }
    for (k, v) in o {
        if !SECTIONS.contains(&k.as_str()) {
            out.push(prob(&format!("provides.{k}"), "unknown_section", "not a pack section"));
            continue;
        }
        let Some(a) = v.as_array().filter(|a| a.len() <= 100) else {
            out.push(prob(&format!("provides.{k}"), "bad_type", "a list of at most 100 items"));
            continue;
        };
        let mut seen: Vec<&str> = Vec::new();
        for (n, it) in a.iter().enumerate() {
            let path = format!("provides.{k}[{n}]");
            let Some(io) = it.as_object() else {
                out.push(prob(&path, "bad_type", "an object"));
                continue;
            };
            let id = io.get("id").and_then(Value::as_str).unwrap_or("");
            if !item_id_ok(id) {
                out.push(prob(&format!("{path}.id"), "bad_id", "lower-case letters, digits, dash, underscore"));
            } else if seen.contains(&id) {
                out.push(prob(&format!("{path}.id"), "duplicate_id", "ids are unique within a section"));
            } else {
                seen.push(id);
            }
            match k.as_str() {
                "connector_presets" => preset(io, &path, &mut out),
                "dashboards" | "widgets" => {
                    if !ui_widget_granted {
                        out.push(prob(&path, "ui_widget_missing", "declare the ui.widget permission to provide dashboards or widgets"));
                    }
                    ui(k, io, &path, &mut out);
                }
                _ => {}
            }
        }
    }
    out
}

fn preset(io: &serde_json::Map<String, Value>, path: &str, out: &mut Vec<Value>) {
    for k in io.keys() {
        if !["id", "label", "kind", "config", "scope"].contains(&k.as_str()) {
            out.push(prob(&format!("{path}.{k}"), "unknown_field", "not a preset field"));
        }
    }
    let kind = io.get("kind").and_then(Value::as_str).unwrap_or("");
    let Some(k) = cc_integrations::kind::find(kind) else {
        out.push(prob(&format!("{path}.kind"), "unknown_kind", "no such connector kind"));
        return;
    };
    if io.get("label").and_then(Value::as_str).is_none_or(|l| l.is_empty() || l.len() > 80) {
        out.push(prob(&format!("{path}.label"), "required", "a short label"));
    }
    let scope = k.scopes.first().map(|s| s.id()).unwrap_or("workspace");
    let cfg = io.get("config").cloned().unwrap_or(json!({}));
    // Validated as a local install so a loopback collector preset is checkable; the host re-validates at the scope it applies to.
    for pr in cc_integrations::validate::validate(kind, &cfg, scope, false, None).problems {
        out.push(prob(&format!("{path}.config.{}", pr.field), pr.code, &pr.message));
    }
}

fn ui(section: &str, io: &serde_json::Map<String, Value>, path: &str, out: &mut Vec<Value>) {
    let spec = io.get("spec").cloned().unwrap_or(Value::Null);
    let page = io.get("page").and_then(Value::as_str);
    for k in io.keys() {
        if !["id", "page", "spec", "label"].contains(&k.as_str()) {
            out.push(prob(&format!("{path}.{k}"), "unknown_field", "not a field"));
        }
    }
    let (errors, _) = if section == "dashboards" {
        match page {
            Some(p) => cc_observe::widgets::validate_dashboard(&spec, p, false),
            None => (vec![json!({"field": "page", "message": "a dashboard names its page"})], Value::Null),
        }
    } else {
        cc_observe::widgets::validate_widget(&spec, page)
    };
    for e in errors {
        let f = e.get("field").and_then(Value::as_str).unwrap_or("");
        let m = e.get("message").and_then(Value::as_str).unwrap_or("invalid");
        out.push(prob(&format!("{path}.spec.{f}"), "invalid_spec", m));
    }
}

/// What installing a pack applies and what it only stores: `{applied: {section: n}, not_applied: {section: n}}`.
pub fn applies(manifest: &Value) -> Value {
    let mut a = serde_json::Map::new();
    let mut n = serde_json::Map::new();
    if let Some(o) = manifest.get("provides").and_then(Value::as_object) {
        for (k, v) in o {
            let c = v.as_array().map(Vec::len).unwrap_or(0);
            if APPLIED.contains(&k.as_str()) { a.insert(k.clone(), json!(c)); } else { n.insert(k.clone(), json!(c)); }
        }
    }
    json!({"applied": a, "not_applied": n})
}
