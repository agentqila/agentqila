//! Interop with other tools' run files (Confident AI parity, slice 1): a DeepEval test run is normalised into the
//! rows the gate and compare take. Metric names are mapped to catalog ids here; a null score stays unscored (never
//! a pass). Output is ids, metric names, numbers and codes; a judge `reason` is carried only in `rows[].reason` for
//! the caller to hold under its own content policy, and is dropped from the report-shaped rows Python builds.

use std::collections::BTreeSet;

use serde_json::{json, Value};

use crate::quality_ab::pin_hash;

/// Content-free code of a row with no score.
pub const UNSCORED_CODE: &str = "no_score";

/// Most test cases and most metric rows one import takes.
pub const MAX_CASES: usize = 100_000;
/// Most metric rows one import takes.
pub const MAX_ROWS: usize = 500_000;
/// Suffix of the metric id of a lower-is-better metric whose row value is `1 - score`.
pub const INVERTED_SUFFIX: &str = ":inverted";
/// Content-free reason code of a metric left unmapped because DeepEval scores it lower-is-better.
pub const LOWER_IS_BETTER: &str = "lower_is_better";
/// Content-free reason code of a metric that is not in the catalog.
pub const NOT_IN_CATALOG: &str = "not_in_catalog";

/// Catalog metric ids a DeepEval name can map to (all higher-is-better).
const KNOWN: [&str; 17] = [
    "groundedness", "faithfulness", "answer_relevancy", "factual_correctness", "context_precision", "context_recall",
    "context_relevance", "task_completion", "tool_correctness", "argument_correctness", "mcp_use", "mcp_task_completion",
    "knowledge_retention", "role_adherence", "conversation_completeness", "conversation_relevancy", "json_correctness",
];

/// DeepEval metrics where a LOWER score is better (success when score <= threshold). The catalog ids of the same names
/// are "1.0 is safe" (higher is better), so these are never mapped onto them; their rows carry `1 - score` and
/// `inverted: true` so the higher-is-better gate reads a rise as a regression.
const LOWER_BETTER: [&str; 7] = ["bias", "toxicity", "misuse", "non_advice", "role_violation", "pii_leakage", "hallucination"];

/// DeepEval names that differ from the catalog id once slugged.
const ALIASES: [(&str, &str); 3] =
    [("contextual_precision", "context_precision"), ("contextual_recall", "context_recall"), ("contextual_relevancy", "context_relevance")];

fn slug(s: &str) -> String {
    let mut out = String::new();
    for c in s.trim().chars() {
        if c.is_ascii_alphanumeric() {
            out.push(c.to_ascii_lowercase());
        } else if !out.ends_with('_') && !out.is_empty() {
            out.push('_');
        }
    }
    out.trim_end_matches('_').to_string()
}

fn geval_id(inner: &str) -> String {
    let s = slug(inner.trim_matches(|c: char| c == '(' || c == ')' || c == ':' || c.is_whitespace()));
    if s.is_empty() {
        "g_eval".into()
    } else {
        format!("g_eval:{s}")
    }
}

/// Map a DeepEval metric name to a catalog id. `None` = not mapped (not in the catalog, or lower-is-better).
/// "G-Eval (Name)", "G-Eval: Name", "Name [GEval]" and "Name (GEval)" become `g_eval:name`.
pub fn map_metric(name: &str) -> Option<String> {
    let low = name.trim().to_ascii_lowercase();
    for p in ["g-eval", "g_eval", "geval"] {
        if let Some(rest) = low.strip_prefix(p) {
            if rest.chars().next().map_or(true, |c| !c.is_ascii_alphanumeric()) {
                return Some(geval_id(rest));
            }
        }
    }
    for suf in ["[geval]", "(geval)"] {
        if let Some(inner) = low.strip_suffix(suf) {
            return Some(geval_id(inner));
        }
    }
    let s = slug(&low);
    if let Some((_, to)) = ALIASES.iter().find(|(a, _)| *a == s) {
        return Some((*to).to_string());
    }
    KNOWN.contains(&s.as_str()).then_some(s)
}

fn lower_is_better(name: &str) -> bool {
    LOWER_BETTER.contains(&slug(name).as_str())
}

/// First id of the form `base`, `base#2`, `base#3`... not yet used.
fn unique_id(base: &str, used: &mut BTreeSet<String>) -> String {
    let mut id = base.to_string();
    let mut n = 2;
    while used.contains(&id) {
        id = format!("{base}#{n}");
        n += 1;
    }
    used.insert(id.clone());
    id
}

fn unit_number(v: Option<&Value>, code: &str, what: &str) -> Result<Option<f64>, String> {
    match v {
        None | Some(Value::Null) => Ok(None),
        Some(x) => match x.as_f64().filter(|f| f.is_finite() && (0.0..=1.0).contains(f)) {
            Some(f) => Ok(Some(f)),
            None => Err(format!("{code}: a metric '{what}' must be a number from 0 to 1 or null")),
        },
    }
}

/// `deepeval_run`: normalise a DeepEval test run (`{"testRunData": {"testCases": [...]}}`, or the bare
/// `{"testCases": [...]}`) into `{"run", "rows", "unmapped", "unmapped_reasons", "skipped_conversational"}`.
/// Errors carry a named code before the first colon: `no_cases`, `no_rows`, `too_many_cases`, `too_many_rows`,
/// `invalid_score`, `invalid_threshold`, `invalid_metric`, `duplicate_metric`.
pub fn deepeval_run(v: &Value) -> Result<Value, String> {
    let data = v.get("testRunData").unwrap_or(v);
    let conversational =
        data.get("conversationalTestCases").or_else(|| data.get("conversational_test_cases")).and_then(Value::as_array).map_or(0, Vec::len);
    let cases = data.get("testCases").or_else(|| data.get("test_cases")).and_then(Value::as_array).ok_or(
        if conversational > 0 { "no_cases: only conversational test cases are present (not imported)" } else { "no_cases: a DeepEval test run needs a 'testCases' array" },
    )?;
    if cases.is_empty() {
        return Err("no_cases: the test run has no test cases".into());
    }
    if cases.len() > MAX_CASES {
        return Err(format!("too_many_cases: more than {MAX_CASES} test cases"));
    }
    let mut rows: Vec<Value> = Vec::new();
    let mut used: BTreeSet<String> = BTreeSet::new();
    let mut unmapped: BTreeSet<String> = BTreeSet::new();
    let mut reasons = serde_json::Map::new();
    let mut judges: BTreeSet<String> = BTreeSet::new();
    for (i, case) in cases.iter().enumerate() {
        let base = match case.get("name").and_then(Value::as_str).filter(|s| !s.trim().is_empty()) {
            Some(n) => n.to_string(),
            None => format!("#case-{i}"),
        };
        let item_id = unique_id(&base, &mut used);
        let mut seen: BTreeSet<String> = BTreeSet::new();
        let data = case.get("metricsData").or_else(|| case.get("metrics_data")).and_then(Value::as_array);
        for (k, m) in data.into_iter().flatten().enumerate() {
            let raw = m.get("name").and_then(Value::as_str).ok_or("invalid_metric: a metric entry needs a string 'name'")?;
            let lower = lower_is_better(raw);
            let metric = match map_metric(raw).filter(|_| !lower) {
                Some(id) => id,
                None => {
                    let code = if lower { LOWER_IS_BETTER } else { NOT_IN_CATALOG };
                    let s = slug(raw);
                    unmapped.insert(raw.to_string());
                    reasons.insert(raw.to_string(), json!(code));
                    if s.is_empty() {
                        format!("unnamed_metric_{k}")
                    } else if lower {
                        format!("{s}{INVERTED_SUFFIX}")
                    } else {
                        s
                    }
                }
            };
            if !seen.insert(metric.clone()) {
                return Err(format!("duplicate_metric: test case '{item_id}' has two metrics that map to '{metric}'"));
            }
            let value = unit_number(m.get("score"), "invalid_score", "score")?;
            // The gate reads higher as better. A lower-is-better score goes in as 1 - score (explicit: `inverted: true`,
            // reason `lower_is_better`, id `<slug>:inverted`), so a rise in toxicity is a regression and never reads as an improvement.
            let gate_value = value.map(|x| if lower { 1.0 - x } else { x });
            if m.get("threshold").map_or(false, |t| !t.is_null() && !t.is_number()) {
                return Err("invalid_threshold: a metric 'threshold' must be a number or null".into());
            }
            let threshold = m.get("threshold").and_then(Value::as_f64).filter(|f| f.is_finite());
            if m.get("threshold").map_or(false, |t| t.is_number()) && threshold.is_none() {
                return Err("invalid_threshold: a metric 'threshold' must be finite".into());
            }
            // DeepEval's own verdict wins; otherwise score against the threshold in the metric's direction.
            let pass = match (value, m.get("success").and_then(Value::as_bool), threshold) {
                (None, _, _) => None,
                (Some(_), Some(b), _) => Some(b),
                (Some(x), None, Some(t)) => Some(if lower { x <= t } else { x >= t }),
                _ => None,
            };
            let judge = m.get("evaluationModel").or_else(|| m.get("evaluation_model")).and_then(Value::as_str).unwrap_or("");
            if !judge.is_empty() {
                judges.insert(judge.to_string());
            }
            rows.push(json!({
                "item_id": item_id, "metric": metric, "value": gate_value, "pass": pass, "inverted": lower,
                "code": if gate_value.is_none() { json!(UNSCORED_CODE) } else { Value::Null },
                "threshold": threshold, "judge": judge, "reason": m.get("reason").cloned().unwrap_or(Value::Null),
            }));
            if rows.len() > MAX_ROWS {
                return Err(format!("too_many_rows: more than {MAX_ROWS} metric rows"));
            }
        }
    }
    if rows.is_empty() {
        return Err("no_rows: the test cases carry no metric scores".into());
    }
    let text: String = used.iter().map(|i| format!("{i}\n")).collect();
    let run_id = data.get("identifier").and_then(Value::as_str).filter(|s| !s.is_empty()).unwrap_or("deepeval-run");
    Ok(json!({
        "run": {
            "run_id": run_id, "dataset_name": "deepeval", "dataset_version": "", "dataset_hash": pin_hash(&text),
            "target_label": "deepeval", "git_sha": "", "judge_model": judges.iter().cloned().collect::<Vec<_>>().join(","),
            "status": "complete", "items": used.len(),
        },
        "rows": rows,
        "unmapped": unmapped.into_iter().collect::<Vec<_>>(),
        "unmapped_reasons": reasons,
        "skipped_conversational": conversational,
    }))
}

// ---------------------------------------------------------------------------------------------------------------
// Export: a canonical dataset item as another tool's row (DeepEval goldens, Confident AI test cases, Ragas, LangSmith,
// OpenAI evals). The row shapes live here; Python only writes the file.

/// Formats `export_row` takes, in the order the dropdowns list them. The first four are also import formats; the last two
/// are export-only (DeepEval conversational goldens, Confident AI's dataset upload).
pub fn export_formats() -> [&'static str; 6] {
    ["deepeval", "ragas", "langsmith", "openai_evals", "deepeval_conversational", "confident"]
}

fn text_of(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        other => other.to_string(), // serde_json keeps object keys sorted
    }
}

fn truthy(v: Option<&Value>) -> Option<&Value> {
    v.filter(|x| match x {
        Value::Null | Value::Bool(false) => false,
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
        Value::Number(n) => n.as_f64().map_or(true, |f| f != 0.0),
        _ => true,
    })
}

fn tool_shape(item: &Value, fmt: &str, id: &str) -> Value {
    let inp = text_of(&item["input"]);
    let expected = item.get("expected_output").filter(|v| !v.is_null());
    let meta = item.get("metadata");
    let skeleton = meta.and_then(|m| m.get("tier")).and_then(Value::as_str) == Some("metadata");
    let mut row = if fmt == "deepeval_conversational" {
        let mut turns = vec![json!({"role": "user", "content": inp})];
        if let Some(e) = expected {
            turns.push(json!({"role": "assistant", "content": text_of(e)}));
        }
        let mut r = json!({"name": id, "scenario": inp, "turns": turns});
        if let Some(c) = truthy(item.get("context")) {
            r["context"] = c.clone();
        }
        r
    } else {
        let actual = truthy(meta.and_then(|m| m.get("actual_output"))).map(text_of).unwrap_or_default();
        let tools: Vec<Value> = item.get("expected_tools").and_then(Value::as_array).into_iter().flatten()
            .map(|t| json!({"name": t.get("name").cloned().unwrap_or(Value::Null)})).collect();
        json!({"name": id, "input": inp, "actual_output": actual, "expected_output": expected.map(text_of),
               "retrieval_context": item.get("context").filter(|c| c.is_array()).cloned().unwrap_or_else(|| json!([])), "tools_called": tools})
    };
    if skeleton {
        row["additional_metadata"] = json!({"tier": "metadata", "text_stored": false});
    }
    row
}

/// One canonical item as a row of `fmt`. Errors: `format_invalid`, `item_invalid` (no `item_id` or `input`).
pub fn export_row(item: &Value, fmt: &str) -> Result<Value, String> {
    if !export_formats().contains(&fmt) {
        return Err(format!("format_invalid: unknown format '{fmt}'"));
    }
    let id = item.get("item_id").and_then(Value::as_str).ok_or("item_invalid: an item needs a string item_id")?;
    let input = item.get("input").ok_or("item_invalid: an item needs an input")?;
    if matches!(fmt, "confident" | "deepeval_conversational") {
        return Ok(tool_shape(item, fmt, id));
    }
    let mut row = serde_json::Map::new();
    row.insert("item_id".into(), json!(id));
    for k in ["context_ids", "relevant_context_ids", "expected_steps", "check", "tags"] {
        if let Some(v) = truthy(item.get(k)) {
            row.insert(k.into(), v.clone());
        }
    }
    let ctx = truthy(item.get("context")).cloned();
    let expected = item.get("expected_output").filter(|v| !v.is_null()).cloned();
    let tools = truthy(item.get("expected_tools")).cloned();
    let meta = truthy(item.get("metadata")).cloned();
    let (in_key, ctx_key, meta_key) = match fmt {
        "deepeval" => ("input", "retrieval_context", "additional_metadata"),
        "ragas" => ("user_input", "retrieved_contexts", "metadata"),
        "langsmith" => ("inputs", "context", "metadata"),
        _ => ("input", "context", "metadata"),
    };
    row.insert(in_key.into(), if fmt == "langsmith" { json!({"input": input}) } else { input.clone() });
    if let Some(e) = expected {
        match fmt {
            "deepeval" => row.insert("expected_output".into(), e),
            "ragas" => row.insert("reference".into(), e),
            "langsmith" => row.insert("outputs".into(), json!({"output": e})),
            _ => row.insert("ideal".into(), e),
        };
    }
    if let Some(c) = ctx {
        row.insert(ctx_key.into(), c);
    }
    if let Some(t) = tools {
        let v = if fmt == "deepeval" {
            Value::Array(t.as_array().into_iter().flatten().map(|x| {
                let mut o = json!({"name": x.get("name").cloned().unwrap_or(Value::Null)});
                if let Some(a) = x.get("args").filter(|a| !a.is_null()) {
                    o["input_parameters"] = a.clone();
                }
                o
            }).collect())
        } else {
            t
        };
        row.insert("expected_tools".into(), v);
    }
    if let Some(m) = meta {
        row.insert(meta_key.into(), m);
    }
    Ok(Value::Object(row))
}

/// `export_rows`: `{"items": [...], "format": f}` to `{"rows": [...]}`.
pub fn export_rows(v: &Value) -> Result<Value, String> {
    let fmt = v.get("format").and_then(Value::as_str).ok_or("format_invalid: a format is required")?;
    let items = v.get("items").and_then(Value::as_array).ok_or("item_invalid: items must be an array")?;
    let rows: Result<Vec<Value>, String> = items.iter().map(|i| export_row(i, fmt)).collect();
    Ok(json!({"rows": rows?}))
}

/// Content-free summary of a `deepeval_run` result for the import dialog: counts and the mean per metric. No reasons.
pub fn deepeval_summary(run: &Value) -> Value {
    let mut by: std::collections::BTreeMap<String, (u64, u64, f64, bool)> = std::collections::BTreeMap::new();
    for r in run["rows"].as_array().into_iter().flatten() {
        let e = by.entry(r["metric"].as_str().unwrap_or("").to_string()).or_insert((0, 0, 0.0, r["inverted"] == true));
        match r["value"].as_f64() {
            Some(x) => {
                e.0 += 1;
                e.2 += x;
            }
            None => e.1 += 1,
        }
    }
    let metrics: Vec<Value> = by.into_iter().map(|(m, (n, u, sum, inv))| {
        json!({"metric": m, "scored": n, "unscored": u, "mean": if n > 0 { json!(sum / n as f64) } else { Value::Null }, "inverted": inv})
    }).collect();
    json!({"run": run["run"], "cases": run["run"]["items"], "metrics": metrics, "unmapped": run["unmapped"],
           "unmapped_reasons": run["unmapped_reasons"], "skipped_conversational": run["skipped_conversational"]})
}

#[cfg(test)]
mod tests {
    use super::*;

    fn run(cases: Value) -> Result<Value, String> {
        deepeval_run(&json!({"testRunData": {"testCases": cases}}))
    }
    fn one(m: Value) -> Result<Value, String> {
        run(json!([{"name": "a", "metricsData": [m]}]))
    }

    #[test]
    fn names_map_to_catalog_ids() {
        for n in ["Answer Relevancy", "answer_relevancy", "ANSWER RELEVANCY", "answer-relevancy"] {
            assert_eq!(map_metric(n).as_deref(), Some("answer_relevancy"), "{n}");
        }
        assert_eq!(map_metric("G-Eval (Correctness)").as_deref(), Some("g_eval:correctness"));
        assert_eq!(map_metric("Correctness [GEval]").as_deref(), Some("g_eval:correctness"));
        assert_eq!(map_metric("Correctness (GEval)").as_deref(), Some("g_eval:correctness"));
        assert_eq!(map_metric("G-Evaluation Suite"), None);
        assert_eq!(map_metric("Contextual Recall").as_deref(), Some("context_recall"));
        assert_eq!(map_metric("Brand Voice"), None);
    }

    #[test]
    fn null_score_is_unscored_with_a_code() {
        let r = one(json!({"name": "Answer Relevancy", "score": null, "threshold": 0.5, "success": true})).unwrap();
        assert_eq!(r["rows"][0]["value"], Value::Null);
        assert_eq!(r["rows"][0]["pass"], Value::Null);
        assert_eq!(r["rows"][0]["code"], json!(UNSCORED_CODE));
    }

    #[test]
    fn lower_is_better_metrics_are_left_unmapped() {
        let r = one(json!({"name": "Toxicity", "score": 0.1, "threshold": 0.5})).unwrap();
        assert_eq!(r["rows"][0]["metric"], json!("toxicity:inverted"));
        assert_eq!((r["rows"][0]["value"].clone(), r["rows"][0]["inverted"].clone()), (json!(0.9), json!(true)));
        assert_eq!(r["unmapped"], json!(["Toxicity"]));
        assert_eq!(r["unmapped_reasons"]["Toxicity"], json!(LOWER_IS_BETTER));
        assert_eq!(r["rows"][0]["pass"], json!(true), "0.1 <= 0.5 passes a lower-is-better metric");
        let r = one(json!({"name": "Hallucination", "score": 0.9, "threshold": 0.5})).unwrap();
        assert_eq!(r["rows"][0]["pass"], json!(false));
        assert_eq!(r["rows"][0]["metric"], json!("hallucination:inverted"));
        assert_eq!(r["unmapped_reasons"]["Hallucination"], json!(LOWER_IS_BETTER));
    }

    #[test]
    fn deepeval_success_flag_wins_and_threshold_is_derived_otherwise() {
        let p = |m: Value| one(m).unwrap()["rows"][0]["pass"].clone();
        assert_eq!(p(json!({"name": "Bias", "score": 0.9, "threshold": 0.5, "success": true})), json!(true));
        assert_eq!(p(json!({"name": "Answer Relevancy", "score": 0.9, "threshold": 0.5, "success": false})), json!(false));
        assert_eq!(p(json!({"name": "Answer Relevancy", "score": 0.4, "threshold": 0.5})), json!(false));
        assert_eq!(p(json!({"name": "Answer Relevancy", "score": 0.5, "threshold": 0.5})), json!(true));
        assert_eq!(p(json!({"name": "Answer Relevancy", "score": 0.5})), Value::Null);
    }

    #[test]
    fn unmapped_listed_and_bad_input_refused() {
        let r = one(json!({"name": "Brand Voice", "score": 0.5})).unwrap();
        assert_eq!(r["unmapped"], json!(["Brand Voice"]));
        assert_eq!(r["unmapped_reasons"]["Brand Voice"], json!(NOT_IN_CATALOG));
        assert_eq!(r["rows"][0]["metric"], json!("brand_voice"));
        let r = one(json!({"name": "!!!", "score": 0.5})).unwrap();
        assert_eq!(r["rows"][0]["metric"], json!("unnamed_metric_0"));
    }

    #[test]
    fn hostile_values_give_named_errors() {
        let code = |m: Value| one(m).unwrap_err().split(':').next().unwrap().to_string();
        assert_eq!(code(json!({"name": "Bias", "score": -0.1})), "invalid_score");
        assert_eq!(code(json!({"name": "Bias", "score": 5.0})), "invalid_score");
        assert_eq!(code(json!({"name": "Bias", "score": "x"})), "invalid_score");
        assert_eq!(code(json!({"name": "Bias", "score": 0.5, "threshold": "high"})), "invalid_threshold");
        assert_eq!(code(json!({"score": 0.5})), "invalid_metric");
        assert!(deepeval_run(&json!({"x": 1})).unwrap_err().starts_with("no_cases"));
        assert!(deepeval_run(&json!([1])).unwrap_err().starts_with("no_cases"));
        assert!(run(json!([])).unwrap_err().starts_with("no_cases"));
        assert!(run(json!([{"name": "a", "metricsData": []}])).unwrap_err().starts_with("no_rows"));
        let only_conv = deepeval_run(&json!({"conversationalTestCases": [{}]})).unwrap_err();
        assert!(only_conv.starts_with("no_cases") && only_conv.contains("conversational"));
    }

    #[test]
    fn duplicates_are_disambiguated_or_refused() {
        let m = json!([{"name": "Bias", "score": 0.1}]);
        let r = run(json!([{"name": "a", "metricsData": m}, {"name": "a", "metricsData": m}, {"metricsData": m}, {"name": "#case-2", "metricsData": m}])).unwrap();
        let ids: Vec<&str> = r["rows"].as_array().unwrap().iter().map(|x| x["item_id"].as_str().unwrap()).collect();
        assert_eq!(ids, ["a", "a#2", "#case-2", "#case-2#2"]);
        let single = run(json!([{"name": "a", "metricsData": m}])).unwrap();
        let dup = run(json!([{"name": "a", "metricsData": m}, {"name": "a", "metricsData": m}])).unwrap();
        assert_ne!(single["run"]["dataset_hash"], dup["run"]["dataset_hash"]);
        let e = run(json!([{"name": "a", "metricsData": [{"name": "Brand Voice", "score": 0.1}, {"name": "brand-voice", "score": 0.2}]}])).unwrap_err();
        assert!(e.starts_with("duplicate_metric"), "{e}");
    }

    #[test]
    fn conversational_cases_are_counted_not_ignored() {
        let r = deepeval_run(&json!({"testRunData": {"testCases": [{"name": "a", "metricsData": [{"name": "Bias", "score": 0.1}]}],
            "conversationalTestCases": [{}, {}]}}))
        .unwrap();
        assert_eq!(r["skipped_conversational"], json!(2));
    }

    #[test]
    fn dataset_hash_depends_on_item_ids_only() {
        let a = one(json!({"name": "Bias", "score": 0.1})).unwrap();
        let b = one(json!({"name": "Bias", "score": 0.9})).unwrap();
        assert_eq!(a["run"]["dataset_hash"], b["run"]["dataset_hash"]);
    }

    #[test]
    fn id_collision_with_a_literal_suffixed_name_is_resolved() {
        let m = json!([{"name": "Bias", "score": 0.1}]);
        let r = run(json!([{"name": "a", "metricsData": m}, {"name": "a", "metricsData": m}, {"name": "a#2", "metricsData": m}])).unwrap();
        let ids: Vec<&str> = r["rows"].as_array().unwrap().iter().map(|x| x["item_id"].as_str().unwrap()).collect();
        assert_eq!(ids, ["a", "a#2", "a#2#2"]);
    }

    #[test]
    fn case_and_row_caps_are_enforced() {
        let m = json!([{"name": "Bias", "score": 0.1}]);
        let cases: Vec<Value> = (0..=MAX_CASES).map(|_| json!({"metricsData": m})).collect();
        assert!(run(Value::Array(cases)).unwrap_err().starts_with("too_many_cases"));
        let many: Vec<Value> = (0..6).map(|k| json!({"name": format!("m{k}"), "score": 0.5})).collect();
        let cases: Vec<Value> = (0..MAX_ROWS / 6 + 1).map(|_| json!({"metricsData": many})).collect();
        assert!(run(Value::Array(cases)).unwrap_err().starts_with("too_many_rows"));
    }

    fn item() -> Value {
        json!({"item_id": "a", "input": "q1", "expected_output": "a1", "context": ["c1"], "context_ids": ["k"],
               "expected_tools": [{"name": "search", "args": {"q": 1}}, {"name": "read"}], "metadata": {"actual_output": "got1"}})
    }

    #[test]
    fn export_formats_are_the_server_list() {
        assert_eq!(export_formats(), ["deepeval", "ragas", "langsmith", "openai_evals", "deepeval_conversational", "confident"]);
    }

    #[test]
    fn export_confident_shape() {
        let g = export_row(&item(), "confident").unwrap();
        let keys: BTreeSet<&str> = g.as_object().unwrap().keys().map(String::as_str).collect();
        assert_eq!(keys, BTreeSet::from(["name", "input", "actual_output", "expected_output", "retrieval_context", "tools_called"]));
        assert_eq!(g["name"], "a");
        assert_eq!(g["tools_called"], json!([{"name": "search"}, {"name": "read"}]));
        assert_eq!((g["actual_output"].as_str(), g["retrieval_context"].clone()), (Some("got1"), json!(["c1"])));
        let bare = export_row(&json!({"item_id": "b", "input": "q2"}), "confident").unwrap();
        assert_eq!((bare["tools_called"].clone(), bare["expected_output"].clone(), bare["actual_output"].clone()), (json!([]), Value::Null, json!("")));
        // an object input is text with sorted keys, never a nested object
        let o = export_row(&json!({"item_id": "o", "input": {"z": 1, "a": false}}), "confident").unwrap();
        assert_eq!(o["input"], "{\"a\":false,\"z\":1}");
    }

    #[test]
    fn export_skeleton_is_marked_text_not_stored() {
        let it = json!({"item_id": "r", "input": {"text_stored": false}, "metadata": {"tier": "metadata"}});
        for f in ["confident", "deepeval_conversational"] {
            assert_eq!(export_row(&it, f).unwrap()["additional_metadata"], json!({"tier": "metadata", "text_stored": false}), "{f}");
        }
    }

    #[test]
    fn export_conversational_turns() {
        let g = export_row(&item(), "deepeval_conversational").unwrap();
        let roles: Vec<&str> = g["turns"].as_array().unwrap().iter().map(|t| t["role"].as_str().unwrap()).collect();
        assert_eq!(roles, ["user", "assistant"]);
        assert_eq!(g["context"], json!(["c1"]));
        let only = export_row(&json!({"item_id": "b", "input": "q2"}), "deepeval_conversational").unwrap();
        assert_eq!(only["turns"].as_array().unwrap().len(), 1);
        assert!(only.get("context").is_none());
    }

    #[test]
    fn export_native_shapes_keep_canonical_fields() {
        let d = export_row(&item(), "deepeval").unwrap();
        assert_eq!((d["retrieval_context"].clone(), d["context_ids"].clone()), (json!(["c1"]), json!(["k"])));
        assert_eq!(d["expected_tools"][0], json!({"name": "search", "input_parameters": {"q": 1}}));
        assert_eq!(export_row(&item(), "ragas").unwrap()["reference"], "a1");
        assert_eq!(export_row(&item(), "langsmith").unwrap()["outputs"], json!({"output": "a1"}));
        assert_eq!(export_row(&item(), "openai_evals").unwrap()["ideal"], "a1");
        assert!(export_row(&item(), "nope").unwrap_err().starts_with("format_invalid"));
        assert!(export_row(&json!({"input": "x"}), "confident").unwrap_err().starts_with("item_invalid"));
    }

    #[test]
    fn deepeval_summary_counts_scored_and_unscored() {
        let r = run(json!([{"name": "a", "metricsData": [{"name": "Answer Relevancy", "score": 0.5, "reason": "SECRET-JUDGE-TEXT"}, {"name": "Brand", "score": null}]},
                           {"name": "b", "metricsData": [{"name": "Answer Relevancy", "score": 1.0}]}])).unwrap();
        let s = deepeval_summary(&r);
        assert_eq!(s["cases"], 2);
        let m = s["metrics"].as_array().unwrap().iter().find(|m| m["metric"] == "answer_relevancy").unwrap();
        assert_eq!((m["scored"].clone(), m["unscored"].clone(), m["mean"].clone()), (json!(2), json!(0), json!(0.75)));
        let b = s["metrics"].as_array().unwrap().iter().find(|m| m["metric"] == "brand").unwrap();
        assert_eq!((b["scored"].clone(), b["unscored"].clone(), b["mean"].clone()), (json!(0), json!(1), Value::Null));
        assert!(s.get("rows").is_none() && !s.to_string().contains("SECRET-JUDGE-TEXT"));
    }
}
