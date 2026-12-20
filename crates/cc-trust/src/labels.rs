//! The trust label of a number: how much a reader may lean on it, decided from where the run came in and what the
//! metric is. The dashboard shows the label; it never computes one.
//!
//! | label | meaning |
//! |---|---|
//! | `proxy_observed` | the proxy saw the provider's own usage figures on the wire |
//! | `client_reported` | an embedded client uploaded it and the batch carried a valid signature |
//! | `client_reported_unsigned` | an embedded client uploaded it, unsigned (a legacy client, or no proof): it can be forged |
//! | `estimated` | not measured: a compressor's counterfactual, a proxy estimate of a stream that ended without usage, or a cost the price table could not price |
//! | `shadow_measured` | measured by re-sending a sampled request uncompressed |

use serde_json::{json, Value};

/// The labels, strongest first: `(id, short, tooltip)`.
pub const LABELS: [(&str, &str, &str); 5] = [
    ("proxy_observed", "Observed", "The proxy read these usage figures from the provider's own reply."),
    ("shadow_measured", "Measured", "Measured by re-sending a sampled request uncompressed: the saving is real, not an estimate."),
    ("client_reported", "Reported (signed)", "Uploaded by an embedded client with a valid signature: unaltered since the client wrote it, but the client is trusted."),
    ("client_reported_unsigned", "Reported (unsigned)", "Uploaded by an embedded client without a signature: it can be forged or altered, so treat it as a claim."),
    ("estimated", "Estimated", "Not measured: a counterfactual saving, a proxy estimate, or a cost the price table could not price."),
];

/// The metric kinds a label is asked for.
pub const METRICS: [&str; 4] = ["tokens", "cost", "savings_tokens", "savings_usd"];

/// The catalog (ids, short names, tooltips, metrics) for the shared badge.
pub fn catalog() -> Value {
    json!({
        "labels": LABELS.iter().map(|(id, short, tip)| json!({"id": id, "short": short, "tooltip": tip})).collect::<Vec<_>>(),
        "metrics": METRICS,
    })
}

fn flag(v: &Value, k: &str) -> bool {
    v.get(k).and_then(Value::as_bool) == Some(true)
}

/// `{path?, metric, estimated?, unpriced?, signed?, shadow_measured?}` -> `{label, flags: [..], reason}`.
///
/// `path` is the run's source (`proxy`, `gateway`, `embedded`, `hybrid`; absent is a run recorded before sources were
/// tagged, which only the proxy could write). Savings are estimates unless a shadow run measured them. Usage and cost
/// take the source's label; a usage row the proxy had to estimate, and a cost for a model the price table does not
/// know, are `estimated` and say why in `flags`.
pub fn label_op(v: &Value) -> Result<Value, String> {
    let metric = v.get("metric").and_then(Value::as_str).ok_or("'metric' is required")?;
    if !METRICS.contains(&metric) {
        return Err("unknown metric".into());
    }
    if let Some(paths) = v.get("paths").and_then(Value::as_array) {
        return mix(v, metric, paths);
    }
    let path = v.get("path").and_then(Value::as_str).unwrap_or("proxy");
    let mut flags: Vec<&str> = Vec::new();
    let label = if metric.starts_with("savings") {
        if flag(v, "shadow_measured") {
            "shadow_measured"
        } else {
            flags.push("counterfactual");
            "estimated"
        }
    } else if flag(v, "estimated") {
        flags.push("usage_estimated");
        "estimated"
    } else if metric == "cost" && flag(v, "unpriced") {
        flags.push("unpriced");
        "estimated"
    } else {
        match path {
            "embedded" | "hybrid" => {
                if flag(v, "signed") {
                    "client_reported"
                } else {
                    "client_reported_unsigned"
                }
            }
            "gateway" => "client_reported_unsigned",
            _ => "proxy_observed",
        }
    };
    if metric == "cost" && label != "estimated" {
        flags.push("price_table");
    }
    Ok(answer(label, flags))
}

fn answer(label: &str, flags: Vec<&str>) -> Value {
    let (short, tip) = LABELS.iter().find(|l| l.0 == label).map(|l| (l.1, l.2)).unwrap_or(("", ""));
    json!({"label": label, "short": short, "flags": flags, "reason": tip})
}

/// How weak a label is (higher is weaker): a total over several paths is as strong as its weakest part.
fn weakness(label: &str) -> u8 {
    match label {
        "estimated" => 3,
        "client_reported_unsigned" => 2,
        "client_reported" => 1,
        _ => 0,
    }
}

/// The label of a figure that adds up runs of several paths: the weakest of the paths' labels (a path whose runs cannot be
/// told signed from unsigned here counts as unsigned), with every flag any of them raised.
fn mix(v: &Value, metric: &str, paths: &[Value]) -> Result<Value, String> {
    let mut best = "proxy_observed".to_string();
    let mut flags: Vec<String> = Vec::new();
    for p in paths {
        let mut one = json!({"metric": metric, "path": p.as_str().unwrap_or("proxy")});
        for k in ["estimated", "unpriced", "shadow_measured"] {
            if let Some(x) = v.get(k) {
                one[k] = x.clone();
            }
        }
        let r = label_op(&one)?;
        let l = r["label"].as_str().unwrap_or("estimated").to_string();
        for f in r["flags"].as_array().into_iter().flatten().filter_map(Value::as_str) {
            if !flags.iter().any(|x| x == f) {
                flags.push(f.to_string());
            }
        }
        if weakness(&l) > weakness(&best) {
            best = l;
        }
    }
    let mut out = answer(&best, Vec::new());
    out["flags"] = json!(flags);
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn l(v: Value) -> String {
        label_op(&v).unwrap()["label"].as_str().unwrap().to_string()
    }

    #[test]
    fn source_decides_usage_labels() {
        assert_eq!(l(json!({"metric": "tokens", "path": "proxy"})), "proxy_observed");
        assert_eq!(l(json!({"metric": "tokens"})), "proxy_observed");
        assert_eq!(l(json!({"metric": "tokens", "path": "embedded", "signed": true})), "client_reported");
        assert_eq!(l(json!({"metric": "tokens", "path": "embedded"})), "client_reported_unsigned");
        assert_eq!(l(json!({"metric": "tokens", "path": "hybrid", "signed": false})), "client_reported_unsigned");
        assert_eq!(l(json!({"metric": "tokens", "path": "gateway"})), "client_reported_unsigned");
    }

    #[test]
    fn estimates_and_unpriced_are_flagged() {
        let r = label_op(&json!({"metric": "tokens", "path": "proxy", "estimated": true})).unwrap();
        assert_eq!(r["label"], "estimated");
        assert_eq!(r["flags"], json!(["usage_estimated"]));
        let r = label_op(&json!({"metric": "cost", "path": "proxy", "unpriced": true})).unwrap();
        assert_eq!((r["label"].as_str(), r["flags"].clone()), (Some("estimated"), json!(["unpriced"])));
        // an unpriced model does not make its TOKENS an estimate
        assert_eq!(l(json!({"metric": "tokens", "path": "proxy", "unpriced": true})), "proxy_observed");
        assert_eq!(label_op(&json!({"metric": "cost"})).unwrap()["flags"], json!(["price_table"]));
    }

    #[test]
    fn savings_are_estimates_unless_shadow_measured() {
        assert_eq!(l(json!({"metric": "savings_tokens", "path": "proxy"})), "estimated");
        assert_eq!(l(json!({"metric": "savings_usd", "path": "embedded", "signed": true})), "estimated");
        assert_eq!(l(json!({"metric": "savings_tokens", "shadow_measured": true})), "shadow_measured");
    }

    #[test]
    fn a_total_over_paths_is_as_weak_as_its_weakest_path() {
        let m = |paths: Value, metric: &str| label_op(&json!({"metric": metric, "paths": paths})).unwrap()["label"].as_str().unwrap().to_string();
        assert_eq!(m(json!(["proxy"]), "tokens"), "proxy_observed");
        assert_eq!(m(json!([]), "tokens"), "proxy_observed");
        assert_eq!(m(json!(["proxy", "embedded"]), "tokens"), "client_reported_unsigned");
        assert_eq!(m(json!(["proxy", "gateway"]), "cost"), "client_reported_unsigned");
        assert_eq!(m(json!(["proxy"]), "savings_usd"), "estimated");
        let r = label_op(&json!({"metric": "cost", "paths": ["proxy"], "unpriced": true})).unwrap();
        assert_eq!((r["label"].as_str(), r["flags"].clone()), (Some("estimated"), json!(["unpriced"])));
        assert_eq!(label_op(&json!({"metric": "tokens", "path": "proxy"})).unwrap()["short"], "Observed");
    }

    #[test]
    fn bad_input_is_an_error() {
        assert!(label_op(&json!({"metric": "nope"})).is_err());
        assert!(label_op(&json!({})).is_err());
    }
}
