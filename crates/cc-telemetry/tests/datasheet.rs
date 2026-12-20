//! The data sheet lists every exportable field and metric, what never leaves, its scope, and the notification
//! channel that is outside the catalog.
use cc_telemetry::catalog::{Catalog, Facts, NEVER_LEAVES, NOTIFY_CHANNEL, SCOPE};
use cc_telemetry::datasheet::{render_json, render_md};

fn cat() -> Catalog {
    Catalog::new(&Facts { components: vec!["forward".into()], actions: vec!["passed".into()] })
}

#[test]
fn markdown_emits_delivery_accounting_before_what_never_leaves() {
    let md = render_md(&cat());
    let at = md.find("\n## Delivery accounting\n").expect("delivery accounting section");
    assert!(at < md.find("\n## What never leaves\n").unwrap());
    for l in cc_telemetry::datasheet::DELIVERY_ACCOUNTING.iter() {
        assert!(md.contains(l), "{l}");
    }
    assert!(md.contains("`exported`, `failed` and `dropped`") && md.contains("`dropped_fields`"));
    assert_eq!(md, render_md(&cat()));
}

#[test]
fn markdown_covers_fields_metrics_scope_and_both_channels() {
    let cat = cat();
    let md = render_md(&cat);
    for f in &cat.fields {
        assert!(md.contains(&format!("`{}`", f.name)), "{}", f.name);
    }
    for m in &cat.metrics {
        assert!(md.contains(&format!("`{}`", m.name)), "{}", m.name);
    }
    for line in NEVER_LEAVES.iter().chain(NOTIFY_CHANNEL.iter()) {
        assert!(md.contains(line), "{line}");
    }
    assert!(md.contains(SCOPE) && md.contains("## Notification channels (configured by you, outside this catalog)"));
    assert!(md.ends_with('\n') && !md.contains('\r'));
    let j: serde_json::Value = serde_json::from_str(&render_json(&cat)).unwrap();
    assert_eq!(j["fields"].as_array().unwrap().len(), cat.fields.len());
    assert_eq!(j["notification_channels"].as_array().unwrap().len(), NOTIFY_CHANNEL.len());
}

#[test]
fn rendered_sheet_has_no_runs_of_spaces() {
    // a missing `\` continuation in a renderer string literal leaves indentation mid-sentence
    for line in render_md(&cat()).lines() {
        assert!(!line.contains("  "), "runs of spaces: {line:?}");
    }
}
