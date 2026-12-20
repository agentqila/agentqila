//! Application and agent evaluation configuration validation and restrictive inheritance.
use serde_json::{json, Value};

fn identifier(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 64
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
}

fn bounded(value: &Value, max: f64) -> bool {
    value
        .as_f64()
        .is_some_and(|n| n.is_finite() && n >= 0.0 && n <= max)
}

/// Evaluation parameters a metric may carry beyond its threshold (metric library, plan 2026-11-18). Keys, types and
/// sizes are fixed here; structure of `dag` and `json_schema` is checked by the Python library before saving.
const EVALUATION_PARAMS: [&str; 5] = [
    "input",
    "response",
    "retrieval_context",
    "expected_output",
    "tool_calls",
];

fn short_text(v: &Value, max_chars: usize) -> bool {
    v.as_str()
        .is_some_and(|s| !s.is_empty() && s.chars().count() <= max_chars)
}

fn bounded_object(v: &Value) -> bool {
    v.is_object() && v.to_string().len() <= 16 * 1024
}

fn metric_param(key: &str, v: &Value) -> Result<(), &'static str> {
    let ok = match key {
        "criteria" => short_text(v, 2000),
        "role" => short_text(v, 1000),
        "allowed_domain" => short_text(v, 500),
        "dag" | "json_schema" => bounded_object(v),
        "evaluation_params" => v.as_array().is_some_and(|a| {
            !a.is_empty()
                && a.len() <= 12
                && a.iter()
                    .all(|x| x.as_str().is_some_and(|n| EVALUATION_PARAMS.contains(&n)))
        }),
        "prohibited_advice" => v
            .as_array()
            .is_some_and(|a| !a.is_empty() && a.len() <= 20 && a.iter().all(|x| short_text(x, 200))),
        _ => return Err("invalid_metric"),
    };
    if ok {
        Ok(())
    } else {
        Err("invalid_metric_param")
    }
}

fn validate_with_limit(value: &Value, max_metrics: usize) -> Result<(), &'static str> {
    let config = value.as_object().ok_or("invalid_application_config")?;
    if config.keys().any(|k| k != "evaluation") {
        return Err("invalid_application_config");
    }
    let Some(evaluation) = config.get("evaluation") else {
        return Ok(());
    };
    let ev = evaluation.as_object().ok_or("invalid_evaluation_config")?;
    if ev.keys().any(|k| {
        ![
            "enabled",
            "judge_content",
            "metrics",
            "sample_rate",
            "budget_usd",
        ]
        .contains(&k.as_str())
    }) {
        return Err("invalid_evaluation_config");
    }
    for (key, code) in [
        ("enabled", "invalid_evaluation_enabled"),
        ("judge_content", "invalid_judge_content"),
    ] {
        if ev.get(key).is_some_and(|v| !v.is_boolean()) {
            return Err(code);
        }
    }
    for (key, max, code) in [
        ("sample_rate", 1.0, "invalid_sample_rate"),
        ("budget_usd", 1_000_000.0, "invalid_budget_usd"),
    ] {
        if ev.get(key).is_some_and(|v| !bounded(v, max)) {
            return Err(code);
        }
    }
    if let Some(metrics) = ev.get("metrics") {
        let metrics = metrics
            .as_object()
            .filter(|m| m.len() <= max_metrics)
            .ok_or("invalid_metrics")?;
        for (name, settings) in metrics {
            let settings = settings.as_object().ok_or("invalid_metric")?;
            if !identifier(name) {
                return Err("invalid_metric");
            }
            for (key, v) in settings {
                if key != "threshold" {
                    metric_param(key, v)?;
                }
            }
            if settings.get("threshold").is_some_and(|v| !bounded(v, 1.0)) {
                return Err("invalid_metric_threshold");
            }
        }
    }
    Ok(())
}

fn validate(value: &Value) -> Result<(), &'static str> {
    validate_with_limit(value, 64)
}

/// Call the validation, agent-map validation or inheritance operation. Errors never echo input.
pub fn call(action: &str, input: Value) -> Result<Value, &'static str> {
    match action {
        "policy_validate" => {
            policy(&input)?;
            Ok(json!({"policy": input}))
        }
        "policy_resolve" => resolve_policy(input),
        // the application use list (cc_catalog::use_list is the decision authority)
        a if a.starts_with("use_list_") => cc_catalog::use_list::call(a, input),
        // monitoring roll-ups and alert rules (enterprise model D-E2)
        a if a.starts_with("rollup_") => crate::rollup::call(a, input),
        a if a.starts_with("agent_") || a == "pipeline_scope" => crate::agent_registry::call(a, &input),
        a if a.starts_with("autowire_") => crate::autowire::call(a, &input),
        a if a.starts_with("adopter_") => crate::adopters::call(a, &input),
        a if a.starts_with("quality_") => crate::quality::call(a, &input),
        "validate" => {
            validate(&input)?;
            Ok(json!({"config": input}))
        }
        "agents" => {
            let agents = input
                .as_object()
                .filter(|a| a.len() <= 100)
                .ok_or("invalid_agents")?;
            for (name, config) in agents {
                if !identifier(name) {
                    return Err("invalid_agent_id");
                }
                validate(config)?;
            }
            Ok(json!({"agents": input}))
        }
        "inherit" => {
            let fields = input
                .as_object()
                .filter(|m| m.len() == 2)
                .ok_or("invalid_application_config")?;
            let mut out = fields
                .get("base")
                .cloned()
                .ok_or("invalid_application_config")?;
            let child = fields.get("override").ok_or("invalid_application_config")?;
            validate_with_limit(&out, 96)?;
            validate(child)?;
            let Some(child) = child.get("evaluation").and_then(Value::as_object) else {
                return Ok(json!({"config": out}));
            };
            let ev = out
                .as_object_mut()
                .unwrap()
                .entry("evaluation")
                .or_insert(json!({}))
                .as_object_mut()
                .unwrap();
            for key in ["sample_rate", "budget_usd"] {
                if let Some(value) = child.get(key) {
                    if ev
                        .get(key)
                        .is_none_or(|parent| parent.as_f64().unwrap() > value.as_f64().unwrap())
                    {
                        ev.insert(key.into(), value.clone());
                    }
                }
            }
            for key in ["enabled", "judge_content"] {
                if let Some(value) = child.get(key) {
                    ev.insert(
                        key.into(),
                        json!(
                            ev.get(key).and_then(Value::as_bool).unwrap_or(true)
                                && value.as_bool().unwrap()
                        ),
                    );
                }
            }
            let metrics = ev
                .entry("metrics")
                .or_insert(json!({}))
                .as_object_mut()
                .unwrap();
            if let Some(child_metrics) = child.get("metrics").and_then(Value::as_object) {
                for (name, setting) in child_metrics {
                    let parent = metrics
                        .get(name)
                        .map(|s| s.get("threshold").and_then(Value::as_f64).unwrap_or(0.5))
                        .unwrap_or(0.0);
                    let threshold = setting
                        .get("threshold")
                        .and_then(Value::as_f64)
                        .unwrap_or(0.5);
                    // The child's parameters replace the parent's; the threshold can only rise.
                    let mut merged = metrics
                        .get(name)
                        .and_then(Value::as_object)
                        .cloned()
                        .unwrap_or_default();
                    if let Some(extra) = setting.as_object() {
                        for (k, v) in extra.iter().filter(|(k, _)| *k != "threshold") {
                            merged.insert(k.clone(), v.clone());
                        }
                    }
                    merged.insert("threshold".into(), json!(parent.max(threshold)));
                    metrics.insert(name.clone(), Value::Object(merged));
                }
            }
            Ok(json!({"config": out}))
        }
        _ => Err("invalid_configuration_operation"),
    }
}

// Versioned policy keeps optional defaults separate from mandatory restrictions.
// Department budgets are deliberately unsupported: aggregate caps need shared counters.
fn policy(value: &Value) -> Result<(), &'static str> {
    let p = value.as_object().ok_or("invalid_department_policy")?;
    if p.keys().any(|k| {
        !["schema_version", "defaults", "permissions", "requirements"].contains(&k.as_str())
    }) || p.get("schema_version").and_then(Value::as_u64) != Some(1)
    {
        return Err("invalid_department_policy");
    }
    for section in ["defaults", "permissions", "requirements"] {
        let Some(ev) = p.get(section) else { continue };
        let ev = ev.as_object().ok_or("invalid_department_policy")?;
        let allowed: &[&str] = match section {
            "defaults" => &["enabled", "sample_rate"],
            "permissions" => &["enabled", "judge_content", "sample_rate"],
            _ => &["metrics"],
        };
        if ev.keys().any(|k| !allowed.contains(&k.as_str())) {
            return Err("invalid_department_policy");
        }
        validate(&json!({"evaluation": ev}))?;
    }
    Ok(())
}

fn resolve_policy(input: Value) -> Result<Value, &'static str> {
    let fields = input.as_object().ok_or("invalid_department_policy")?;
    if fields.len() != 2 {
        return Err("invalid_department_policy");
    }
    let p = fields.get("policy").ok_or("invalid_department_policy")?;
    policy(p)?;
    let layers = fields
        .get("layers")
        .and_then(Value::as_array)
        .filter(|a| !a.is_empty() && a.len() <= 3)
        .ok_or("invalid_department_policy")?;
    validate(&layers[0])?;
    let mut config = layers[0].clone();
    for layer in &layers[1..] {
        config = call("inherit", json!({"base": config, "override": layer}))?["config"].take();
    }
    // Defaults fill only absent fields: an optional default off can be enabled below.
    let defaults = p.get("defaults").cloned().unwrap_or(json!({}));
    if defaults.as_object().is_some_and(|o| !o.is_empty()) {
        let ev = config
            .as_object_mut()
            .unwrap()
            .entry("evaluation")
            .or_insert(json!({}))
            .as_object_mut()
            .unwrap();
        for (key, value) in defaults.as_object().unwrap() {
            ev.entry(key.clone()).or_insert(value.clone());
        }
    }
    let mut permissions = p.get("permissions").cloned().unwrap_or(json!({}));
    for key in ["enabled", "judge_content"] {
        if permissions.get(key) == Some(&json!(true)) {
            permissions.as_object_mut().unwrap().remove(key);
        }
    }
    let requirements = p.get("requirements").cloned().unwrap_or(json!({}));
    // Reuse restrictive composition after optional defaults and all application layers.
    for restriction in [&permissions, &requirements] {
        if restriction.as_object().is_some_and(|o| !o.is_empty()) {
            config = call(
                "inherit",
                json!({"base": config, "override": {"evaluation": restriction}}),
            )?["config"]
                .take();
        }
    }
    Ok(json!({"config": config, "policy": p,
        "semantics": {"defaults":"fill_absent", "permissions":"deny_and_ceiling", "requirements":"metric_union_max_threshold", "legacy_false":"mandatory_deny"}}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn department_defaults_can_be_overridden_but_restrictions_cannot() {
        let p = json!({"schema_version":1,"defaults":{"enabled":false},
            "permissions":{"judge_content":false,"sample_rate":0.2},
            "requirements":{"metrics":{"faithfulness":{"threshold":0.9}}}});
        let out = call(
            "policy_resolve",
            json!({"policy":p,"layers":[{},
            {"evaluation":{"enabled":true,"judge_content":true,"sample_rate":1,
                "metrics":{"faithfulness":{"threshold":0.1}}}}]}),
        )
        .unwrap();
        let ev = &out["config"]["evaluation"];
        assert_eq!(ev["enabled"], true);
        assert_eq!(ev["judge_content"], false);
        assert_eq!(ev["sample_rate"], 0.2);
        assert_eq!(ev["metrics"]["faithfulness"]["threshold"], 0.9);
        let out = call(
            "policy_resolve",
            json!({"policy":{"schema_version":1,"permissions":{"enabled":true}},"layers":[{}]}),
        )
        .unwrap();
        assert!(out["config"].get("evaluation").is_none());
    }

    #[test]
    fn legacy_false_is_preserved_and_aggregate_budgets_are_rejected() {
        let out = call(
            "policy_resolve",
            json!({"policy":{"schema_version":1,"defaults":{"enabled":true}},
            "layers":[{"evaluation":{"enabled":false}},{"evaluation":{"enabled":true}}]}),
        )
        .unwrap();
        assert_eq!(out["config"]["evaluation"]["enabled"], false);
        for p in [
            json!({"schema_version":2}),
            json!({"schema_version":1,"permissions":{"budget_usd":10}}),
            json!({"schema_version":1,"defaults":{"enabled":1}}),
        ] {
            assert!(call("policy_validate", p).is_err());
        }
    }

    #[test]
    fn empty_policy_preserves_the_legacy_configuration_shape() {
        let workspace = json!({"evaluation":{"metrics":{"faithfulness":{}}}});
        let legacy = call("inherit", json!({"base":workspace,"override":{}})).unwrap();
        let resolved = call(
            "policy_resolve",
            json!({"policy":{"schema_version":1},"layers":[workspace,{}]}),
        )
        .unwrap();
        assert_eq!(legacy["config"], resolved["config"]);
    }

    #[test]
    fn binding_conformance_cases() {
        let cases: Vec<Value> =
            serde_json::from_str(include_str!("../tests/conformance/application.json")).unwrap();
        for case in cases {
            let result: Value =
                serde_json::from_str(&crate::api::handle(&case["request"].to_string())).unwrap();
            assert_eq!(result, case["response"]);
        }
    }

    #[test]
    fn children_cannot_relax_parent_requirements() {
        let out = call("inherit", json!({"base":{"evaluation":{"enabled":false,"judge_content":false,"sample_rate":0.1,"budget_usd":2,"metrics":{"faithfulness":{}}}},
            "override":{"evaluation":{"enabled":true,"judge_content":true,"sample_rate":1,"budget_usd":5,"metrics":{"faithfulness":{"threshold":0.2}}}}})).unwrap();
        let ev = &out["config"]["evaluation"];
        assert_eq!(ev["enabled"], false);
        assert_eq!(ev["judge_content"], false);
        assert_eq!(ev["sample_rate"], 0.1);
        assert_eq!(ev["budget_usd"], 2);
        assert_eq!(ev["metrics"]["faithfulness"]["threshold"], 0.5);
    }

    #[test]
    fn rejects_secrets_boolean_numeric_values_and_invalid_agents() {
        assert_eq!(
            call("validate", json!({"secret":"private"})),
            Err("invalid_application_config")
        );
        assert_eq!(
            call("validate", json!({"evaluation":{"sample_rate":true}})),
            Err("invalid_sample_rate")
        );
        assert_eq!(
            call("agents", json!({"bad agent":{}})),
            Err("invalid_agent_id")
        );
    }

    #[test]
    fn metric_parameters_are_bounded_closed_and_inherited() {
        let ok = |m: Value| call("validate", json!({"evaluation":{"metrics":{"g_eval":m}}}));
        assert!(ok(json!({"threshold":0.7,"criteria":"Be polite","evaluation_params":["input","response"],
            "role":"r","allowed_domain":"d","prohibited_advice":["legal"],"dag":{"root":"a"},"json_schema":{"type":"object"}})).is_ok());
        assert_eq!(ok(json!({"criteria":"x".repeat(2001)})), Err("invalid_metric_param"));
        assert_eq!(ok(json!({"dag":{"k":"x".repeat(17000)}})), Err("invalid_metric_param"));
        assert_eq!(ok(json!({"evaluation_params":["secrets"]})), Err("invalid_metric_param"));
        assert_eq!(ok(json!({"prohibited_advice":vec!["a"; 21]})), Err("invalid_metric_param"));
        assert_eq!(ok(json!({"unknown":1})), Err("invalid_metric"));
        let many: serde_json::Map<String, Value> = (0..64).map(|i| (format!("m{i}"), json!({}))).collect();
        assert!(call("validate", json!({"evaluation":{"metrics":many.clone()}})).is_ok());
        let mut more = many;
        more.insert("m64".into(), json!({}));
        assert_eq!(call("validate", json!({"evaluation":{"metrics":more}})), Err("invalid_metrics"));
        let out = call("inherit", json!({"base":{"evaluation":{"metrics":{"g_eval":{"threshold":0.9,"criteria":"a"}}}},
            "override":{"evaluation":{"metrics":{"g_eval":{"threshold":0.2,"criteria":"b"}}}}})).unwrap();
        assert_eq!(out["config"]["evaluation"]["metrics"]["g_eval"], json!({"threshold":0.9,"criteria":"b"}));
    }
}
