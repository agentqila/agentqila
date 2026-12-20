//! Python bindings for AgentQila.
// pyo3's #[pyfunction]/#[pymethods] expansion converts PyErr into PyErr; the lint fires on generated code.
#![allow(clippy::useless_conversion)]

use pyo3::prelude::*;

/// Plain Rust values and Python containers to an owned Python object (pyo3 0.30 removed `IntoPy`). These conversions
/// do not fail for the types used here (str, numbers, bool, dicts, lists); a failure maps to `None`.
pub(crate) trait ToPyAny<'py> {
    fn to_pyany(self, py: Python<'py>) -> Py<PyAny>;
}

impl<'py, T: IntoPyObject<'py>> ToPyAny<'py> for T {
    fn to_pyany(self, py: Python<'py>) -> Py<PyAny> {
        use pyo3::BoundObject;
        match self.into_pyobject(py) {
            Ok(o) => o.into_any().unbind(),
            Err(_) => py.None(),
        }
    }
}


mod compiler;
mod context_units;
mod guardrails;
mod keys;
mod manifest;
mod monitor;
mod observe;
mod policy;
mod safety;
mod redteam;
mod types;

// ── Multi-tenant quota check ──────────────────────────────────────────────────

#[pyfunction]
fn tenant_check_quota(tokens_used: u64, max_tokens: u64, new_tokens: u32) -> PyResult<Py<PyAny>> {
    use pyo3::types::PyDict;
    Python::attach(|py| {
        let result = PyDict::new(py);
        let remaining = max_tokens.saturating_sub(tokens_used);
        let allowed = (new_tokens as u64) <= remaining;
        let usage_pct = if max_tokens > 0 { (tokens_used as f64 / max_tokens as f64 * 100.0 * 10.0).round() / 10.0 } else { 0.0 };
        result.set_item("allowed", allowed)?;
        result.set_item("remaining", remaining)?;
        result.set_item("usage_pct", usage_pct)?;
        result.set_item("over_quota", !allowed)?;
        Ok(result.into())
    })
}

// ── Data residency compliance ─────────────────────────────────────────────────

#[pyfunction]
fn validate_compliance(region: &str, required: Vec<String>) -> PyResult<Py<PyAny>> {
    use pyo3::types::PyDict;
    Python::attach(|py| {
        let result = PyDict::new(py);
        let region_compliance: Vec<&str> = match region {
            "us-east-1" => vec!["SOC2", "HIPAA"],
            "us-west-2" => vec!["SOC2"],
            "eu-west-1" => vec!["GDPR", "SOC2"],
            "eu-central-1" => vec!["GDPR", "SOC2"],
            "ap-south-1" => vec!["SOC2"],
            "ap-northeast-1" => vec!["SOC2"],
            _ => vec![],
        };
        let missing: Vec<String> = required.iter()
            .filter(|r| !region_compliance.contains(&r.as_str()))
            .cloned().collect();
        result.set_item("valid", missing.is_empty())?;
        result.set_item("region", region)?;
        result.set_item("has", region_compliance)?;
        result.set_item("missing", &missing)?;
        Ok(result.into())
    })
}

// ── Prompt optimizer ──────────────────────────────────────────────────────────

#[pyfunction]
fn optimize_prompt(text: &str) -> PyResult<Py<PyAny>> {
    use pyo3::types::{PyDict, PyList};
    use regex::Regex;

    Python::attach(|py| {
        let result = PyDict::new(py);
        let tokens = cc_hir::estimate_tokens(text);
        let recs = PyList::empty(py);

        // Check verbosity patterns
        let patterns = vec![
            (r"(?i)\b(please|kindly|would you|could you)\b", "Remove politeness markers", 3u32),
            (r"(?i)\b(make sure to|ensure that|it is important to|remember to)\b", "Simplify imperative phrases", 4),
            (r"(?i)\b(in order to|for the purpose of|with the aim of)\b", "Replace with 'to'", 3),
            (r"(?i)\b(due to the fact that|owing to the fact that)\b", "Replace with 'because'", 4),
        ];

        let mut total_potential_savings: u32 = 0;

        for (pattern, message, tokens_per_match) in &patterns {
            if let Ok(re) = Regex::new(pattern) {
                let count = re.find_iter(text).count() as u32;
                if count > 0 {
                    let savings = count * tokens_per_match;
                    total_potential_savings += savings;
                    let rec = PyDict::new(py);
                    rec.set_item("category", "verbosity")?;
                    rec.set_item("severity", "medium")?;
                    rec.set_item("message", format!("{} ({} instances)", message, count))?;
                    rec.set_item("savings_tokens", savings)?;
                    rec.set_item("savings_pct", if tokens > 0 { (savings as f64 / tokens as f64 * 100.0 * 10.0).round() / 10.0 } else { 0.0 })?;
                    recs.append(rec)?;
                }
            }
        }

        // Check for repeated sentences
        let sentences: Vec<&str> = text.split(['.', '!', '?', '\n'])
            .map(|s| s.trim()).filter(|s| !s.is_empty()).collect();
        let mut seen: std::collections::HashMap<String, u32> = std::collections::HashMap::new();
        for s in &sentences {
            *seen.entry(s.to_lowercase()).or_insert(0) += 1;
        }
        let repeats: u32 = seen.values().filter(|&&v| v > 1).map(|v| v - 1).sum();
        if repeats > 0 {
            let savings = repeats * 10;
            total_potential_savings += savings;
            let rec = PyDict::new(py);
            rec.set_item("category", "redundancy")?;
            rec.set_item("severity", "high")?;
            rec.set_item("message", format!("{} repeated instruction(s)", repeats))?;
            rec.set_item("savings_tokens", savings)?;
            rec.set_item("savings_pct", if tokens > 0 { (savings as f64 / tokens as f64 * 100.0 * 10.0).round() / 10.0 } else { 0.0 })?;
            recs.append(rec)?;
        }

        // Check shorthand potential
        let compressed = SHORTHAND.compress(&DICT.compress(text));
        let compressed_tokens = cc_hir::estimate_tokens(&compressed);
        if compressed_tokens < tokens {
            let savings = tokens - compressed_tokens;
            total_potential_savings += savings;
            let rec = PyDict::new(py);
            rec.set_item("category", "shorthand")?;
            rec.set_item("severity", "high")?;
            rec.set_item("message", format!("CC compression can save {} tokens automatically", savings))?;
            rec.set_item("savings_tokens", savings)?;
            rec.set_item("savings_pct", if tokens > 0 { (savings as f64 / tokens as f64 * 100.0 * 10.0).round() / 10.0 } else { 0.0 })?;
            rec.set_item("before", if text.len() > 80 { &text[..80] } else { text })?;
            rec.set_item("after", if compressed.len() > 80 { &compressed[..80] } else { &compressed })?;
            recs.append(rec)?;
        }

        // Caching recommendation
        if tokens > 100 {
            let rec = PyDict::new(py);
            rec.set_item("category", "caching")?;
            rec.set_item("severity", "medium")?;
            rec.set_item("message", "Place stable instructions first for prompt cache hits (up to 90% cheaper)")?;
            rec.set_item("savings_tokens", (tokens as f64 * 0.9) as u32)?;
            rec.set_item("savings_pct", 90.0f64)?;
            recs.append(rec)?;
        }

        result.set_item("tokens", tokens)?;
        result.set_item("recommendations", recs)?;
        result.set_item("total_potential_savings", total_potential_savings)?;
        result.set_item("total_potential_pct", if tokens > 0 {
            (total_potential_savings as f64 / tokens as f64 * 100.0).min(95.0).round()
        } else { 0.0 })?;

        Ok(result.into())
    })
}

// ── A/B compare ───────────────────────────────────────────────────────────────

#[pyfunction]
fn ab_compare(results_json: &str) -> PyResult<Py<PyAny>> {
    use pyo3::types::{PyDict, PyList};

    Python::attach(|py| {
        let result = PyDict::new(py);
        let data: serde_json::Value = serde_json::from_str(results_json).unwrap_or(serde_json::Value::Null);

        let strategies = PyList::empty(py);

        if let Some(obj) = data.as_object() {
            for (name, entries) in obj {
                if let Some(arr) = entries.as_array() {
                    let count = arr.len();
                    let mut total_savings = 0.0f64;
                    let mut total_quality = 0.0f64;
                    let mut total_latency = 0.0f64;
                    let mut total_in: u64 = 0;
                    let mut total_out: u64 = 0;

                    for entry in arr {
                        total_savings += entry["savings_pct"].as_f64().unwrap_or(0.0);
                        total_quality += entry["quality"].as_f64().unwrap_or(1.0);
                        total_latency += entry["latency_ms"].as_f64().unwrap_or(0.0);
                        total_in += entry["input_tokens"].as_u64().unwrap_or(0);
                        total_out += entry["output_tokens"].as_u64().unwrap_or(0);
                    }

                    let strat = PyDict::new(py);
                    strat.set_item("strategy", name.as_str())?;
                    strat.set_item("calls", count)?;
                    strat.set_item("avg_savings_pct", (total_savings / count.max(1) as f64 * 10.0).round() / 10.0)?;
                    strat.set_item("avg_quality", (total_quality / count.max(1) as f64 * 10000.0).round() / 10000.0)?;
                    strat.set_item("avg_latency_ms", (total_latency / count.max(1) as f64 * 100.0).round() / 100.0)?;
                    strat.set_item("total_in", total_in)?;
                    strat.set_item("total_out", total_out)?;
                    strat.set_item("total_saved", total_in.saturating_sub(total_out))?;
                    strategies.append(strat)?;
                }
            }
        }

        result.set_item("strategies", strategies)?;
        Ok(result.into())
    })
}

// ── Dictionary marketplace search ─────────────────────────────────────────────

#[pyfunction]
#[pyo3(signature = (domain="", query=""))]
fn marketplace_search(domain: &str, query: &str) -> PyResult<Py<PyAny>> {
    use pyo3::types::{PyDict, PyList};

    Python::attach(|py| {
        let packs = vec![
            ("devops-v1", "DevOps & Cloud", "devops", 13u32, "Infrastructure and cloud terminology"),
            ("legal-v1", "Legal & Contracts", "legal", 11, "Contract clauses and legal terminology"),
            ("medical-v1", "Medical & Healthcare", "medical", 14, "Medical terminology and clinical abbreviations"),
            ("finance-v1", "Financial & Trading", "financial", 13, "Financial markets and regulatory terms"),
        ];

        let results = PyList::empty(py);
        let q = query.to_lowercase();

        for (id, name, dom, entries, desc) in &packs {
            if !domain.is_empty() && *dom != domain { continue; }
            if !q.is_empty() && !name.to_lowercase().contains(&q) && !desc.to_lowercase().contains(&q) { continue; }

            let pack = PyDict::new(py);
            pack.set_item("pack_id", *id)?;
            pack.set_item("name", *name)?;
            pack.set_item("domain", *dom)?;
            pack.set_item("entries", *entries)?;
            pack.set_item("description", *desc)?;
            results.append(pack)?;
        }

        Ok(results.into())
    })
}

// ── Replay diff ───────────────────────────────────────────────────────────────

#[pyfunction]
fn replay_diff(step_a_json: &str, step_b_json: &str) -> PyResult<Py<PyAny>> {
    use pyo3::types::PyDict;

    Python::attach(|py| {
        let result = PyDict::new(py);

        let a: serde_json::Value = serde_json::from_str(step_a_json).unwrap_or(serde_json::Value::Null);
        let b: serde_json::Value = serde_json::from_str(step_b_json).unwrap_or(serde_json::Value::Null);

        let a_tokens = a["cumulative_tokens"].as_u64().unwrap_or(0);
        let b_tokens = b["cumulative_tokens"].as_u64().unwrap_or(0);
        let a_quality = a["quality_score"].as_f64().unwrap_or(1.0);
        let b_quality = b["quality_score"].as_f64().unwrap_or(1.0);
        let a_step = a["step_number"].as_u64().unwrap_or(0);
        let b_step = b["step_number"].as_u64().unwrap_or(0);

        result.set_item("step_a", a_step)?;
        result.set_item("step_b", b_step)?;
        result.set_item("tokens_delta", b_tokens as i64 - a_tokens as i64)?;
        result.set_item("quality_delta", ((b_quality - a_quality) * 10000.0).round() / 10000.0)?;
        result.set_item("steps_between", b_step.saturating_sub(a_step))?;

        Ok(result.into())
    })
}

/// Predictive prefetch scoring — calculate access probability from frequency data.
#[pyfunction]
fn prefetch_score(access_counts_json: &str, total_runs: u32) -> PyResult<Py<PyAny>> {
    use pyo3::types::{PyDict, PyList};

    Python::attach(|py| {
        let result = PyList::empty(py);
        let data: serde_json::Value = serde_json::from_str(access_counts_json).unwrap_or(serde_json::Value::Null);

        if let Some(obj) = data.as_object() {
            let mut scored: Vec<(&str, f64)> = obj.iter()
                .map(|(k, v)| {
                    let count = v.as_u64().unwrap_or(0) as f64;
                    let prob = if total_runs > 0 { count / total_runs as f64 } else { 0.0 };
                    (k.as_str(), prob)
                })
                .collect();
            scored.sort_by(|a, b| b.1.partial_cmp(&a.1).unwrap_or(std::cmp::Ordering::Equal));

            for (key, prob) in scored.iter().take(10) {
                let entry = PyDict::new(py);
                entry.set_item("key", *key)?;
                entry.set_item("probability", (*prob * 100.0).round() / 100.0)?;
                entry.set_item("should_prefetch", *prob >= 0.3)?;
                result.append(entry)?;
            }
        }

        Ok(result.into())
    })
}

/// Knowledge card compression — extract key facts and compute token savings.
#[pyfunction]
fn knowledge_compress(facts_json: &str, original_tokens: u32) -> PyResult<Py<PyAny>> {
    use pyo3::types::PyDict;

    Python::attach(|py| {
        let result = PyDict::new(py);
        let card_text = facts_json;
        let card_tokens = cc_hir::estimate_tokens(card_text);
        let savings = original_tokens.saturating_sub(card_tokens);
        let ratio = if original_tokens > 0 { card_tokens as f64 / original_tokens as f64 } else { 1.0 };

        result.set_item("card_tokens", card_tokens)?;
        result.set_item("original_tokens", original_tokens)?;
        result.set_item("tokens_saved", savings)?;
        result.set_item("compression_ratio", (ratio * 10000.0).round() / 10000.0)?;
        result.set_item("savings_pct", if original_tokens > 0 {
            (savings as f64 / original_tokens as f64 * 100.0 * 10.0).round() / 10.0
        } else { 0.0 })?;

        Ok(result.into())
    })
}

/// Adaptive dictionary n-gram extraction — extract frequent n-grams from text.
#[pyfunction]
fn extract_ngrams(text: &str, min_n: usize, max_n: usize, min_length: usize) -> PyResult<Py<PyAny>> {
    use pyo3::types::{PyDict, PyList};
    use std::collections::HashMap;

    Python::attach(|py| {
        let result = PyList::empty(py);
        let words: Vec<&str> = text.split_whitespace().collect();
        let mut counts: HashMap<String, u32> = HashMap::new();

        for n in min_n..=max_n.min(words.len()) {
            for i in 0..=words.len().saturating_sub(n) {
                let phrase = words[i..i+n].join(" ");
                if phrase.len() >= min_length {
                    *counts.entry(phrase).or_insert(0) += 1;
                }
            }
        }

        let mut sorted: Vec<_> = counts.into_iter().filter(|(_, c)| *c >= 2).collect();
        sorted.sort_by_key(|b| std::cmp::Reverse(b.0.len() as u64 * b.1 as u64));

        for (phrase, count) in sorted.iter().take(50) {
            let entry = PyDict::new(py);
            entry.set_item("phrase", phrase.as_str())?;
            entry.set_item("count", *count)?;
            entry.set_item("score", phrase.len() as u64 * *count as u64)?;
            result.append(entry)?;
        }

        Ok(result.into())
    })
}

mod a2a;
mod analytics;
mod eta;
mod attribution;
mod catalog;
mod outbound;
mod integrations;
mod debug;
mod identity;
mod embed;
mod attach;
mod checkpoint;
mod build_digest;
mod build_info;
mod handoff;
mod handoff_gov;
mod provider_policy;
mod runs;
mod rules;
mod stale;
mod quality;
mod scale;
mod providers;
mod clients;
mod obo;
mod upstreams;
mod capabilities;
mod shape;
mod baseline;
mod proxy_core;
mod telemetry;
mod prompt_scoring;
mod response_safety;
mod secret_guard;
mod command_head;
mod features;
mod org_tree;
mod scope_ladders;
mod view_scopes;
mod instance_settings;
mod provider_keys;
mod onboarding;
mod profile;
mod eval_coverage;
mod eval_judging;
mod runstate;
mod capmesh;
mod models;
mod trust;
mod ext;
mod compliance;

/// The context_compiler._core Python module.
#[pymodule]
fn _core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    // The commit the binary was built from (12 hex, "-dirty" when tracked files had changes); dev_build_core.py and
    // release builds set CC_BUILD_COMMIT. Cargo rebuilds this crate when the variable changes.
    m.add("BUILD_COMMIT", option_env!("CC_BUILD_COMMIT").unwrap_or("unknown"))?;
    build_info::register(m)?;
    attach::register(m)?;
    context_units::register(m)?;
    checkpoint::register(m)?;
    scale::register(m)?;
    shape::register(m)?;
    baseline::register(m)?;
    proxy_core::register(m)?;
    keys::register(m)?;
    providers::register(m)?;
    clients::register(m)?;
    upstreams::register(m)?;
    obo::register(m)?;
    capabilities::register(m)?;
    m.add_class::<compiler::PyContextCompiler>()?;
    m.add_function(wrap_pyfunction!(compiler::compress_body, m)?)?;
    m.add_function(wrap_pyfunction!(compiler::compress_items, m)?)?;
    m.add_function(wrap_pyfunction!(compiler::context_facts, m)?)?;
    m.add_class::<types::PyCompileResult>()?;
    m.add_class::<types::PyCompileStats>()?;
    m.add_class::<types::PyScanResult>()?;
    m.add_class::<manifest::PyCompilationManifest>()?;
    m.add_class::<manifest::PyManifestSummary>()?;
    m.add_class::<safety::PyHotList>()?;
    m.add_class::<guardrails::PyGuardrailEngine>()?;
    m.add_class::<guardrails::PyGuardrailCheckResult>()?;
    m.add_class::<guardrails::PyGuardrailTrigger>()?;
    m.add_function(wrap_pyfunction!(guardrails::guard_local_read_tools, m)?)?;
    m.add_function(wrap_pyfunction!(guardrails::guard_source_class, m)?)?;
    m.add_function(wrap_pyfunction!(guardrails::injection_summary, m)?)?;
    m.add_function(wrap_pyfunction!(guardrails::injection_findings, m)?)?;
    m.add_class::<compiler::PySourceInput>()?;
    m.add_class::<monitor::PyMonitorConfig>()?;
    m.add_class::<monitor::PySourcePolicy>()?;
    m.add_class::<monitor::PySpanPolicy>()?;
    m.add_function(wrap_pyfunction!(analytics::analytics_tool_stats, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::analytics_latency_series, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::analytics_lineage, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::span_placements, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::span_subtree, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::analytics_chart, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::analytics_context_report, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::model_stats, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::output_timing, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::median_speed, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::time_use, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::time_use_days, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::run_compare, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::run_signals, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::stuck_settings, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::stuck_evaluate, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::agentic_assess, m)?)?;
    m.add_function(wrap_pyfunction!(runstate::runstate_assess, m)?)?;
    m.add_function(wrap_pyfunction!(runstate::runstate_ops, m)?)?;
    m.add_function(wrap_pyfunction!(runstate::runstate_controls, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::parse_clients, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::client_rows, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::readcache_key, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::readcache_route_prefix, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::readcache_classify, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::readcache_may_serve_last_good, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::readcache_as_of, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::rollup_plan, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::rollup_pending_hours, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::rollup_chunks, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::rollup_hist_spec, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::rollup_hist_quantiles, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::page_views_normalize, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::page_views_decide, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::page_views_cutoff, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::page_views_retention_days, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::page_views_summarize, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::plan_snapshot, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::plan_titles, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::delegation_tree, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::exec_tree, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::privacy_group_floor, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::findings_op, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::actions_op, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::preview_op, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::delegation_types, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::plan_metrics, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::delegation_summary, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::prompt_segments, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::prompt_relation, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::advisor_signals, m)?)?;
    m.add_function(wrap_pyfunction!(analytics::page_views_csv, m)?)?;
    m.add_class::<eta::PyEtaModel>()?;
    m.add_function(wrap_pyfunction!(eta::eta_contract, m)?)?;
    m.add_function(wrap_pyfunction!(eta::eta_active_time, m)?)?;
    m.add_function(wrap_pyfunction!(eta::eta_calibrate, m)?)?;
    m.add_function(wrap_pyfunction!(handoff::handoff_report, m)?)?;
    m.add_function(wrap_pyfunction!(provider_policy::policy_resolve, m)?)?;
    m.add_function(wrap_pyfunction!(provider_policy::auto_cache_plan, m)?)?;
    m.add_class::<runs::PyRunIdentity>()?;
    m.add_class::<runs::PySpanBook>()?;
    m.add_function(wrap_pyfunction!(runs::runs_classify_span, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_strip_reminders, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_prompt_key, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_canonical_uuid, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_session_id, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_fallback_run_id, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_credential_conv_key, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_child_run_id, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_message_texts, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_is_user_text, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_chat_length, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_last_chat_index, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_title, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_classify_prompt, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_human_turn, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_turn_task, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_run_origin, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_run_origin_reason, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_path_merge, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_repair_title, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_fallback_title, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_agent_label, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_conversation_key, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_conversation_key_for_runtime, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_redact_secrets, m)?)?;
    m.add_function(wrap_pyfunction!(runs::runs_repair_plan, m)?)?;
    telemetry::register(m)?;
    handoff_gov::register(m)?;
    catalog::register(m)?;
    attribution::register(m)?;
    outbound::register(m)?;
    integrations::register(m)?;
    debug::register(m)?;
    a2a::register(m)?;
    identity::register(m)?;
    embed::register(m)?;
    m.add_function(wrap_pyfunction!(capmesh::capmesh_adapter, m)?)?;
    m.add_function(wrap_pyfunction!(capmesh::capmesh_contract, m)?)?;
    rules::register_budget(m)?;
    m.add_class::<rules::PyRuleEngine>()?;
    m.add_class::<rules::PyJsonEngine>()?;
    m.add_class::<rules::PyNotifyGate>()?;
    m.add_class::<stale::PyStaleTruncator>()?;
    m.add_class::<quality::PyQualityMonitor>()?;
    m.add_function(wrap_pyfunction!(quality::quality_arm, m)?)?;
    m.add_function(wrap_pyfunction!(quality::quality_effective_mode, m)?)?;
    m.add_class::<rules::PyCacheGuard>()?;
    m.add_class::<rules::PyFingerprint>()?;
    m.add_function(wrap_pyfunction!(rules::rules_fingerprint, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_history_digests, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_predict_cause, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_validate, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_revision, m)?)?;
    m.add_function(wrap_pyfunction!(rules::spend_usage_cost, m)?)?;
    m.add_function(wrap_pyfunction!(rules::spend_misses, m)?)?;
    m.add_function(wrap_pyfunction!(rules::spend_sql, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_catalogue, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_templates, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_describe, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_repeat_view, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_activity, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_from_settings, m)?)?;
    m.add_function(wrap_pyfunction!(rules::moderation_default_rules, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_to_settings, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_apply_edits, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_apply_edits_json, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_notify_message, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_reconcile_facts, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_stream_usage_needed, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_stream_usage_chunk, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_stream_usage_add, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_reconcile_parse, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_reconcile_parse_keyed, m)?)?;
    m.add_function(wrap_pyfunction!(rules::rules_reconcile_run, m)?)?;
    m.add_class::<observe::PyRollingManifest>()?;
    m.add_class::<observe::PyCbeEvaluation>()?;
    m.add_function(wrap_pyfunction!(observe::cbe_evaluate, m)?)?;
    m.add_function(wrap_pyfunction!(observe::overview_tile_states, m)?)?;
    m.add_function(wrap_pyfunction!(observe::metric_definitions, m)?)?;
    m.add_function(wrap_pyfunction!(observe::widget_schema, m)?)?;
    m.add_function(wrap_pyfunction!(observe::widget_validate, m)?)?;
    m.add_function(wrap_pyfunction!(observe::dashboard_validate, m)?)?;
    m.add_function(wrap_pyfunction!(observe::curated_dashboards, m)?)?;
    m.add_function(wrap_pyfunction!(observe::quality_ab, m)?)?;
    m.add_function(wrap_pyfunction!(observe::eval_op, m)?)?;
    m.add_function(wrap_pyfunction!(observe::judge_op, m)?)?;
    m.add_function(wrap_pyfunction!(models::models_op, m)?)?;
    m.add_function(wrap_pyfunction!(observe::coverage_op, m)?)?;
    m.add_function(wrap_pyfunction!(observe::otlp_map, m)?)?;
    m.add_function(wrap_pyfunction!(trust::trust_op, m)?)?;
    m.add_function(wrap_pyfunction!(ext::ext_op, m)?)?;
    m.add_function(wrap_pyfunction!(ext::ext_contract, m)?)?;
    m.add_function(wrap_pyfunction!(compliance::compliance_op, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_scoring::prompt_extract, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_scoring::readiness_local_checks, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_scoring::readiness_parse_reply, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_scoring::readiness_resolve_mode, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_scoring::readiness_chips, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_scoring::readiness_review_refusal, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_scoring::readiness_escape_data, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_scoring::readiness_context_fields, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_scoring::prompt_version, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_scoring::prompt_score_rules, m)?)?;
    m.add_class::<policy::PyPolicyEngine>()?;
    m.add_class::<policy::PyPolicyCheckResult>()?;
    m.add_class::<policy::PyPolicyViolation>()?;
    m.add_function(wrap_pyfunction!(select_relevant, m)?)?;
    m.add_function(wrap_pyfunction!(summarize_conversation, m)?)?;
    m.add_function(wrap_pyfunction!(to_toon, m)?)?;
    m.add_function(wrap_pyfunction!(to_tsv, m)?)?;
    m.add_function(wrap_pyfunction!(fold_and_render, m)?)?;
    m.add_function(wrap_pyfunction!(compile_v2, m)?)?;
    m.add_function(wrap_pyfunction!(compile_hybrid, m)?)?;
    m.add_function(wrap_pyfunction!(extract_knowledge_graph, m)?)?;
    m.add_function(wrap_pyfunction!(extract_triples, m)?)?;
    m.add_function(wrap_pyfunction!(dict_compress, m)?)?;
    m.add_function(wrap_pyfunction!(dict_decompress, m)?)?;
    m.add_function(wrap_pyfunction!(dict_entry_count, m)?)?;
    m.add_function(wrap_pyfunction!(shorthand_compress, m)?)?;
    m.add_function(wrap_pyfunction!(shorthand_expand, m)?)?;
    m.add_function(wrap_pyfunction!(shorthand_entry_count, m)?)?;
    m.add_function(wrap_pyfunction!(analyze_context, m)?)?;
    m.add_function(wrap_pyfunction!(memory_ops, m)?)?;
    m.add_function(wrap_pyfunction!(cost_calculate, m)?)?;
    m.add_function(wrap_pyfunction!(model_profile, m)?)?;
    m.add_function(wrap_pyfunction!(cache_check, m)?)?;
    m.add_function(wrap_pyfunction!(stream_compress, m)?)?;
    m.add_function(wrap_pyfunction!(encrypt, m)?)?;
    m.add_function(wrap_pyfunction!(decrypt, m)?)?;
    m.add_function(wrap_pyfunction!(tokenize_pii, m)?)?;
    m.add_function(wrap_pyfunction!(tokenize_pii_fpt, m)?)?;
    m.add_function(wrap_pyfunction!(scan_and_tokenize, m)?)?;
    m.add_function(wrap_pyfunction!(safety_protect_for_storage, m)?)?;
    m.add_function(wrap_pyfunction!(safety_secret_findings, m)?)?;
    m.add_function(wrap_pyfunction!(protection_resolve, m)?)?;
    m.add_function(wrap_pyfunction!(protection_levels, m)?)?;
    m.add_function(wrap_pyfunction!(workflow_capture_resolve, m)?)?;
    m.add_function(wrap_pyfunction!(privacy_resolve, m)?)?;
    m.add_function(wrap_pyfunction!(privacy_check_change, m)?)?;
    m.add_function(wrap_pyfunction!(privacy_protect, m)?)?;
    m.add_function(wrap_pyfunction!(privacy_decrypt, m)?)?;
    m.add_function(wrap_pyfunction!(privacy_is_encrypted, m)?)?;
    response_safety::register(m)?;
    redteam::register(m)?;
    secret_guard::register(m)?;
    command_head::register(m)?;
    features::register(m)?;
    view_scopes::register(m)?;
    org_tree::register(m)?;
    scope_ladders::register(m)?;
    instance_settings::register(m)?;
    provider_keys::register(m)?;
    onboarding::register(m)?;
    profile::register(m)?;
    eval_coverage::register(m)?;
    eval_judging::register(m)?;
    m.add_function(wrap_pyfunction!(process, m)?)?;
    m.add_function(wrap_pyfunction!(process_cache_stats, m)?)?;
    m.add_function(wrap_pyfunction!(process_prefetch, m)?)?;
    m.add_function(wrap_pyfunction!(process_cache_configure, m)?)?;
    m.add_function(wrap_pyfunction!(process_cache_clear, m)?)?;
    m.add_function(wrap_pyfunction!(process_gain_gate, m)?)?;
    m.add_function(wrap_pyfunction!(content_sub_kind, m)?)?;
    m.add_function(wrap_pyfunction!(content_filler_ratio, m)?)?;
    m.add_function(wrap_pyfunction!(shadow_config, m)?)?;
    m.add_function(wrap_pyfunction!(shadow_selected, m)?)?;
    m.add_function(wrap_pyfunction!(shadow_analyze, m)?)?;
    m.add_function(wrap_pyfunction!(compression_config_apply, m)?)?;
    m.add_function(wrap_pyfunction!(compression_config_parse, m)?)?;
    m.add_function(wrap_pyfunction!(compression_config_status, m)?)?;
    m.add_function(wrap_pyfunction!(compression_scope, m)?)?;
    m.add_function(wrap_pyfunction!(price_table, m)?)?;
    m.add_function(wrap_pyfunction!(compression_scope_aggregate, m)?)?;
    m.add_function(wrap_pyfunction!(dedup_check, m)?)?;
    m.add_function(wrap_pyfunction!(delta_compress, m)?)?;
    m.add_function(wrap_pyfunction!(entropy_analyze, m)?)?;
    m.add_function(wrap_pyfunction!(schema_compress, m)?)?;
    m.add_function(wrap_pyfunction!(schema_decompress, m)?)?;
    m.add_function(wrap_pyfunction!(tenant_check_quota, m)?)?;
    m.add_function(wrap_pyfunction!(validate_compliance, m)?)?;
    m.add_function(wrap_pyfunction!(optimize_prompt, m)?)?;
    m.add_function(wrap_pyfunction!(ab_compare, m)?)?;
    m.add_function(wrap_pyfunction!(marketplace_search, m)?)?;
    m.add_function(wrap_pyfunction!(replay_diff, m)?)?;
    m.add_function(wrap_pyfunction!(prefetch_score, m)?)?;
    m.add_function(wrap_pyfunction!(knowledge_compress, m)?)?;
    m.add_function(wrap_pyfunction!(extract_ngrams, m)?)?;
    Ok(())
}

/// Select the most relevant sentences from text for a given query.
///
/// Uses BM25 scoring to rank sentences by relevance to the query,
/// then fills a token budget top-down. Returns (selected_text, original_tokens, selected_tokens).
///
/// Example:
///   text, orig, selected = select_relevant(tool_result, "cricket score", 2000)
#[pyfunction]
#[pyo3(signature = (text, query, budget_tokens=2000))]
fn select_relevant(py: Python<'_>, text: &str, query: &str, budget_tokens: u32) -> PyResult<(String, u32, u32)> {
    let result = py.detach(|| {
        cc_middleend::select::select_relevant(text, query, budget_tokens)
    });
    Ok((result.text, result.original_tokens, result.selected_tokens))
}

/// Summarize conversation turns into a structured compact format.
///
/// Takes a list of (role, content) tuples, a query, and a token budget.
/// Returns (summary_text, original_tokens, summary_tokens).
///
/// Example:
///   summary, orig, compressed = summarize_conversation(
///       [("user", "What's the score?"), ("assistant", "India won by 8 wickets...")],
///       "cricket score", 500
///   )
#[pyfunction]
#[pyo3(signature = (turns, query, budget_tokens=500))]
fn summarize_conversation(
    py: Python<'_>,
    turns: Vec<(String, String)>,
    query: &str,
    budget_tokens: u32,
) -> PyResult<(String, u32, u32)> {
    let result = py.detach(|| {
        cc_middleend::summarize::summarize_conversation(
            &turns.iter().map(|(r, c)| (r.clone(), c.clone())).collect::<Vec<_>>(),
            query,
            budget_tokens,
        )
    });
    Ok((result.text, result.original_tokens, result.summary_tokens))
}

/// Convert a JSON string to TOON (Token-Oriented Object Notation) format.
///
/// Parses the input as a JSON value and encodes it in compact TOON format,
/// which uses fewer tokens than JSON for LLM consumption.
///
/// Example:
///   result = to_toon('{"name":"alice","age":30}')
///   # "name: alice\nage: 30"
#[pyfunction]
fn to_toon(py: Python<'_>, json_str: &str) -> PyResult<String> {
    let owned = json_str.to_string();
    let result = py.detach(|| -> Result<String, String> {
        let value: serde_json::Value = serde_json::from_str(&owned)
            .map_err(|e| e.to_string())?;
        Ok(cc_store::toon::to_toon(&value))
    });
    result.map_err(pyo3::exceptions::PyValueError::new_err)
}

/// Convert a JSON string (uniform array of objects) to TSV format.
///
/// Returns None if the value is not a uniform array of objects with primitive values.
///
/// Example:
///   result = to_tsv('[{"a":1,"b":2},{"a":3,"b":4}]')
///   # "a\tb\n1\t2\n3\t4"
#[pyfunction]
fn to_tsv(py: Python<'_>, json_str: &str) -> PyResult<Option<String>> {
    let owned = json_str.to_string();
    let result = py.detach(|| -> Result<Option<String>, String> {
        let value: serde_json::Value = serde_json::from_str(&owned)
            .map_err(|e| e.to_string())?;
        Ok(cc_store::tsv::to_tsv(&value))
    });
    result.map_err(pyo3::exceptions::PyValueError::new_err)
}

/// Ingest content segments, plan to budget, and render with fold/expand markers.
///
/// `contents` is a list of `(text, source_type, turn, priority)` tuples where:
/// - `text`: the raw content string
/// - `source_type`: one of `"system"`, `"user"`, `"assistant"`, `"tool:name"`, `"retrieved"`
/// - `turn`: conversation turn number (u32)
/// - `priority`: fold priority 0–10 (u8), 0 = never fold
///
/// Returns `(rendered_text, refs)` where:
/// - `rendered_text`: the context-budget-fitted text with ref markers for folded content
/// - `refs`: list of `(ref_id, original_text)` pairs for segments that can be expanded
///
/// Example:
///   text, refs = fold_and_render(
///       [("Long content...", "user", 1, 5)],
///       "test query",
///       100000
///   )
#[pyfunction]
fn fold_and_render(
    py: Python<'_>,
    contents: Vec<(String, String, u32, u8)>,
    query: &str,
    budget: u32,
) -> PyResult<(String, Vec<(u32, String)>)> {
    let query_owned = query.to_string();
    let result = py.detach(move || -> Result<(String, Vec<(u32, String)>), String> {
        use cc_store::segment::View;
        use cc_store::store::SegmentStore;
        use cc_store::window::Window;
        use cc_store::views::precompute_views;
        use cc_store::planner::plan;
        use cc_store::renderer::render;

        let mut store = SegmentStore::new();
        let mut window = Window::new();

        for (text, source_type, turn, priority) in &contents {
            let source = parse_source(source_type);
            let id = store.ingest(text, source, *turn, *priority);
            precompute_views(store.get_mut(id).unwrap(), &query_owned);
            window.add(id, View::Full);
        }

        let planned = plan(&window, &store, budget, &query_owned);
        let rendered = render(&planned, &store);

        // Collect all (ref_id, original_text) pairs for segments in the store
        let mut refs: Vec<(u32, String)> = Vec::new();
        for (id, _view) in planned.entries() {
            if let Some(seg) = store.get(*id) {
                if let Some(ref_id) = seg.ref_id {
                    refs.push((ref_id, seg.raw.to_string()));
                }
            }
        }

        Ok((rendered, refs))
    });
    result.map_err(pyo3::exceptions::PyRuntimeError::new_err)
}

/// Fold and render a JSON input with query-aware ontology detection.
///
/// Parses `json_str` as a JSON array (or object), auto-detects the domain
/// ontology, parses the `query` for intent and entities, applies the
/// appropriate fold rules, budget-optimizes, and returns the rendered output.
///
/// This is the v2 compile API backed by `cc_algebra::compile()`.
///
/// # Parameters
///
/// - `json_str` — Raw JSON string (array of objects or single object).
/// - `query` — Natural language query (e.g. "Why did TX123 fail?").
/// - `budget` — Token budget for the output (default: 4096).
///
/// # Returns
///
/// Rendered string with fold/aggregation applied.
///
/// # Example
///
///     result = compile_v2('[{"id":"TX1","status":"FAILED","amount":100}]', "why did TX1 fail?", 2000)
#[pyfunction]
#[pyo3(signature = (json_str, query, budget=4096))]
fn compile_v2(py: Python<'_>, json_str: &str, query: &str, budget: u32) -> PyResult<String> {
    let json_owned = json_str.to_string();
    let query_owned = query.to_string();
    let result = py.detach(move || {
        cc_algebra::compile(&json_owned, &query_owned, budget)
    });
    Ok(result)
}

/// Auto-detect content type and route to the best compilation pipeline.
///
/// # Parameters
///
/// - `input` — Raw input text (JSON, HTML, prose, code, log, CSV, table, or mixed).
/// - `query` — Natural language query for relevance scoring.
/// - `budget` — Target output token budget (default: 4096).
/// - `strategy` — Post-processing strategy: `"none"` | `"slm"` | `"llm"` | `"slm+llm"`.
/// - `mode` — Agent mode: `"chat"` | `"deep_task"`.
///
/// # Returns
///
/// `(output, content_type, input_tokens, output_tokens, pipeline_used)`
///
/// # Example
///
///     output, ct, in_tok, out_tok, pipeline = compile_hybrid(
///         raw_result, "cricket score", 2000, strategy="none", mode="chat"
///     )
#[pyfunction]
#[pyo3(signature = (input, query, budget=4096, strategy=None, mode=None))]
fn compile_hybrid(
    py: Python<'_>,
    input: &str,
    query: &str,
    budget: u32,
    strategy: Option<&str>,
    mode: Option<&str>,
) -> PyResult<(String, String, u32, u32, String)> {
    let input_owned = input.to_string();
    let query_owned = query.to_string();
    let strategy_owned = strategy.unwrap_or("none").to_string();
    let mode_owned = mode.unwrap_or("chat").to_string();

    let result = py.detach(move || {
        let opts = cc_algebra::CompileOptions {
            query: query_owned,
            budget,
            strategy: cc_algebra::Strategy::from_str(&strategy_owned),
            mode: cc_algebra::AgentMode::from_str(&mode_owned),
            ..Default::default()
        };
        cc_algebra::compile_hybrid(&input_owned, &opts)
    });

    Ok((
        result.output,
        result.content_type.label().to_string(),
        result.input_tokens,
        result.output_tokens,
        result.pipeline_used,
    ))
}

/// Extract a knowledge graph from natural language text.
///
/// Returns a compact string representation of entities and relationships.
///
/// Example:
///   graph = extract_knowledge_graph("Alice manages Bob. Bob works on Project X.")
#[pyfunction]
fn extract_knowledge_graph(py: Python<'_>, text: &str) -> String {
    let owned = text.to_string();
    py.detach(move || cc_middleend::knowledge_graph::text_to_knowledge_graph(&owned))
}

/// Extract semantic triples from text.
///
/// Returns a list of (subject, predicate, object, confidence) tuples.
///
/// Example:
///   triples = extract_triples("The compiler uses LLVM for optimization.")
#[pyfunction]
fn extract_triples(py: Python<'_>, text: &str) -> Vec<(String, String, String, f32)> {
    let owned = text.to_string();
    py.detach(move || {
        cc_middleend::triples::extract_triples(&owned)
            .into_iter()
            .map(|t| (t.subject, t.predicate, t.object, t.confidence))
            .collect()
    })
}

// ── Memory operations ────────────────────────────────────────────────────────

/// Rust-backed memory operations for fast content hashing, dedup, and token estimation.
/// Python passes content in, Rust does the heavy lifting and returns results.
#[pyfunction]
#[pyo3(signature = (operation, content, metadata=None))]
fn memory_ops(
    operation: &str,
    content: &str,
    metadata: Option<&str>,
) -> PyResult<Py<PyAny>> {
    let _ = metadata;
    use pyo3::types::PyDict;

    Python::attach(|py| {
        let result = PyDict::new(py);

        match operation {
            "hash" => {
                // Fast blake2b hash for dedup tracking
                use std::collections::hash_map::DefaultHasher;
                use std::hash::{Hash, Hasher};
                let mut hasher = DefaultHasher::new();
                content.hash(&mut hasher);
                let hash = hasher.finish();
                result.set_item("hash", format!("{:016x}", hash))?;
                result.set_item("tokens", cc_hir::estimate_tokens(content))?;
                result.set_item("chars", content.len())?;
            }
            "tokens" => {
                // Only the token estimate (`estimate` also counts words and their density over the whole text, which
                // the interceptor's per-item token counts never read).
                result.set_item("tokens", cc_hir::estimate_tokens(content))?;
            }
            "estimate" => {
                // Token estimation
                let tokens = cc_hir::estimate_tokens(content);
                result.set_item("tokens", tokens)?;
                result.set_item("chars", content.len())?;
                result.set_item("words", content.split_whitespace().count())?;
                // Information density: unique words / total words
                let words: Vec<&str> = content.split_whitespace().collect();
                let unique: std::collections::HashSet<&str> = words.iter().copied().collect();
                let density = if words.is_empty() { 0.0 } else { unique.len() as f64 / words.len() as f64 };
                result.set_item("density", (density * 1000.0).round() / 1000.0)?;
            }
            "quality" => {
                // Text quality metrics
                let tokens = cc_hir::estimate_tokens(content);
                let words: Vec<&str> = content.split_whitespace().collect();
                let sentences = content.matches('.').count()
                    + content.matches('!').count()
                    + content.matches('?').count();
                let avg_word_len = if words.is_empty() { 0.0 } else {
                    words.iter().map(|w| w.len() as f64).sum::<f64>() / words.len() as f64
                };
                let avg_sentence_len = if sentences > 0 {
                    words.len() as f64 / sentences as f64
                } else { words.len() as f64 };

                result.set_item("tokens", tokens)?;
                result.set_item("word_count", words.len())?;
                result.set_item("sentence_count", sentences)?;
                result.set_item("avg_word_length", (avg_word_len * 10.0).round() / 10.0)?;
                result.set_item("avg_sentence_length", (avg_sentence_len * 10.0).round() / 10.0)?;

                // Readability approximation (Flesch-Kincaid-like)
                let syllable_est = words.iter().map(|w| {
                    let vowels = w.chars().filter(|c| "aeiouAEIOU".contains(*c)).count();
                    std::cmp::max(1, vowels) as f64
                }).sum::<f64>();
                let avg_syllables = if words.is_empty() { 0.0 } else { syllable_est / words.len() as f64 };
                // Simple readability: 206.835 - 1.015 * ASL - 84.6 * ASW
                let readability = (206.835 - 1.015 * avg_sentence_len - 84.6 * avg_syllables).clamp(0.0, 100.0);
                result.set_item("readability_score", (readability * 10.0).round() / 10.0)?;

                // Compression potential: high density = less compressible
                let unique: std::collections::HashSet<&str> = words.iter().copied().collect();
                let redundancy = if words.is_empty() { 0.0 } else {
                    1.0 - (unique.len() as f64 / words.len() as f64)
                };
                result.set_item("redundancy", (redundancy * 1000.0).round() / 1000.0)?;
                result.set_item("compression_potential", if redundancy > 0.5 { "high" } else if redundancy > 0.2 { "medium" } else { "low" })?;
            }
            _ => {
                result.set_item("error", format!("Unknown operation: {}", operation))?;
            }
        }

        Ok(result.into())
    })
}

// ── Context analysis ─────────────────────────────────────────────────────────

/// Analyze context composition with system/user prompt tracking and conversation quality.
#[pyfunction]
fn analyze_context(messages: Vec<(String, String)>, window_size: u32) -> PyResult<Py<PyAny>> {
    use pyo3::types::PyDict;

    Python::attach(|py| {
        let result = PyDict::new(py);

        let mut total_tokens: u32 = 0;
        let mut system_tokens: u32 = 0;
        let mut user_tokens: u32 = 0;
        let mut assistant_tokens: u32 = 0;
        let mut tool_tokens: u32 = 0;
        let mut system_count: u32 = 0;
        let mut user_count: u32 = 0;
        let mut assistant_count: u32 = 0;
        let mut tool_count: u32 = 0;

        let mut per_step: Vec<Py<PyAny>> = Vec::new();
        let mut cumulative: u32 = 0;

        // System prompt tracking
        let mut system_prompt_text = String::new();
        let mut system_prompt_tokens: u32 = 0;

        // User conversation quality tracking
        let mut user_messages: Vec<(u32, String)> = Vec::new(); // (tokens, content)
        let mut assistant_messages: Vec<(u32, String)> = Vec::new();
        let mut turn_pairs: Vec<(u32, u32)> = Vec::new(); // (user_tokens, assistant_tokens)

        for (role, content) in &messages {
            let tokens = cc_hir::estimate_tokens(content);
            cumulative += tokens;
            total_tokens += tokens;

            match role.as_str() {
                "system" => {
                    system_tokens += tokens;
                    system_count += 1;
                    if system_prompt_text.is_empty() {
                        system_prompt_text = content.clone();
                        system_prompt_tokens = tokens;
                    }
                }
                "user" => {
                    user_tokens += tokens;
                    user_count += 1;
                    user_messages.push((tokens, content.clone()));
                }
                "assistant" => {
                    assistant_tokens += tokens;
                    assistant_count += 1;
                    assistant_messages.push((tokens, content.clone()));
                    // Pair with last user message
                    if let Some(last_user) = user_messages.last() {
                        turn_pairs.push((last_user.0, tokens));
                    }
                }
                "tool" | "function" => { tool_tokens += tokens; tool_count += 1; }
                _ => {}
            }

            let step = PyDict::new(py);
            step.set_item("role", role)?;
            step.set_item("tokens", tokens)?;
            step.set_item("cumulative", cumulative)?;
            step.set_item("pct", if window_size > 0 {
                (cumulative as f64 / window_size as f64 * 100.0).round() as u32
            } else { 0 })?;
            step.set_item("content_preview", if content.len() > 100 {
                &content[..100]
            } else {
                content.as_str()
            })?;
            per_step.push(step.into());
        }

        // Basic results
        result.set_item("total_tokens", total_tokens)?;
        result.set_item("window_size", window_size)?;
        result.set_item("utilization_pct", if window_size > 0 {
            (total_tokens as f64 / window_size as f64 * 100.0 * 10.0).round() / 10.0
        } else { 0.0 })?;
        result.set_item("available_tokens", window_size.saturating_sub(total_tokens))?;

        // Per-role breakdown
        let system_dict = PyDict::new(py);
        system_dict.set_item("tokens", system_tokens)?;
        system_dict.set_item("count", system_count)?;
        system_dict.set_item("pct", if total_tokens > 0 { (system_tokens as f64 / total_tokens as f64 * 100.0).round() as u32 } else { 0 })?;
        result.set_item("system", system_dict)?;

        let user_dict = PyDict::new(py);
        user_dict.set_item("tokens", user_tokens)?;
        user_dict.set_item("count", user_count)?;
        user_dict.set_item("pct", if total_tokens > 0 { (user_tokens as f64 / total_tokens as f64 * 100.0).round() as u32 } else { 0 })?;
        result.set_item("user", user_dict)?;

        let assistant_dict = PyDict::new(py);
        assistant_dict.set_item("tokens", assistant_tokens)?;
        assistant_dict.set_item("count", assistant_count)?;
        assistant_dict.set_item("pct", if total_tokens > 0 { (assistant_tokens as f64 / total_tokens as f64 * 100.0).round() as u32 } else { 0 })?;
        result.set_item("assistant", assistant_dict)?;

        let tool_dict = PyDict::new(py);
        tool_dict.set_item("tokens", tool_tokens)?;
        tool_dict.set_item("count", tool_count)?;
        tool_dict.set_item("pct", if total_tokens > 0 { (tool_tokens as f64 / total_tokens as f64 * 100.0).round() as u32 } else { 0 })?;
        result.set_item("tool", tool_dict)?;

        result.set_item("per_step", per_step)?;

        // ── System Prompt Analysis ──
        let sys_prompt = PyDict::new(py);
        sys_prompt.set_item("tokens", system_prompt_tokens)?;
        sys_prompt.set_item("pct_of_window", if window_size > 0 {
            (system_prompt_tokens as f64 / window_size as f64 * 100.0 * 10.0).round() / 10.0
        } else { 0.0 })?;
        sys_prompt.set_item("pct_of_context", if total_tokens > 0 {
            (system_prompt_tokens as f64 / total_tokens as f64 * 100.0 * 10.0).round() / 10.0
        } else { 0.0 })?;
        sys_prompt.set_item("char_count", system_prompt_text.len())?;
        // System prompt efficiency: shorter is better for leaving room
        let sys_efficiency = if window_size > 0 {
            let ratio = system_prompt_tokens as f64 / window_size as f64;
            if ratio < 0.05 { 1.0 }
            else if ratio < 0.15 { 0.8 }
            else if ratio < 0.30 { 0.5 }
            else { 0.2 }
        } else { 1.0 };
        sys_prompt.set_item("efficiency", sys_efficiency)?;
        sys_prompt.set_item("preview", if system_prompt_text.len() > 200 {
            format!("{}...", &system_prompt_text[..200])
        } else {
            system_prompt_text.clone()
        })?;
        result.set_item("system_prompt", sys_prompt)?;

        // ── User Prompt Analysis ──
        let user_prompt = PyDict::new(py);
        let avg_user_tokens = user_tokens.checked_div(user_count).unwrap_or(0);
        user_prompt.set_item("total_messages", user_count)?;
        user_prompt.set_item("total_tokens", user_tokens)?;
        user_prompt.set_item("avg_tokens_per_message", avg_user_tokens)?;
        // Verbosity: are user messages too long or too short?
        let verbosity = if avg_user_tokens < 5 { "terse" }
            else if avg_user_tokens < 50 { "concise" }
            else if avg_user_tokens < 200 { "normal" }
            else if avg_user_tokens < 500 { "verbose" }
            else { "very_verbose" };
        user_prompt.set_item("verbosity", verbosity)?;
        result.set_item("user_prompt", user_prompt)?;

        // ── Conversation Quality ──
        let conv_quality = PyDict::new(py);
        let total_turns = turn_pairs.len() as u32;
        conv_quality.set_item("total_turns", total_turns)?;

        // Turn efficiency: ratio of user tokens to assistant response tokens
        // Good conversations have reasonable ratios (not 1 word questions getting 1000 word answers)
        let avg_expansion = if !turn_pairs.is_empty() {
            let sum: f64 = turn_pairs.iter()
                .map(|(u, a)| if *u > 0 { *a as f64 / *u as f64 } else { 0.0 })
                .sum();
            sum / turn_pairs.len() as f64
        } else { 0.0 };
        conv_quality.set_item("avg_expansion_ratio", (avg_expansion * 100.0).round() / 100.0)?;

        // Context growth rate: how fast is context filling up per turn?
        let growth_rate = if total_turns > 0 && window_size > 0 {
            (total_tokens as f64 / total_turns as f64 / window_size as f64 * 100.0 * 10.0).round() / 10.0
        } else { 0.0 };
        conv_quality.set_item("growth_rate_pct_per_turn", growth_rate)?;

        // Estimated remaining turns before context window is full
        let remaining_tokens = window_size.saturating_sub(total_tokens);
        let tokens_per_turn = total_tokens.checked_div(total_turns).unwrap_or(1);
        let remaining_turns = remaining_tokens.checked_div(tokens_per_turn).unwrap_or(0);
        conv_quality.set_item("estimated_remaining_turns", remaining_turns)?;

        // Conversation coherence: are messages getting longer over time? (could indicate context bloat)
        let trend = if user_messages.len() >= 3 {
            let first_half: f64 = user_messages[..user_messages.len()/2].iter().map(|(t,_)| *t as f64).sum::<f64>() / (user_messages.len()/2) as f64;
            let second_half: f64 = user_messages[user_messages.len()/2..].iter().map(|(t,_)| *t as f64).sum::<f64>() / (user_messages.len() - user_messages.len()/2) as f64;
            if second_half > first_half * 1.5 { "growing" }
            else if second_half < first_half * 0.5 { "shrinking" }
            else { "stable" }
        } else { "insufficient_data" };
        conv_quality.set_item("message_length_trend", trend)?;

        // Overall quality score (0-100)
        let mut quality_score: f64 = 50.0;
        // Bonus for reasonable system prompt
        quality_score += sys_efficiency * 15.0;
        // Bonus for reasonable expansion ratio
        if avg_expansion > 1.0 && avg_expansion < 20.0 { quality_score += 15.0; }
        else if avg_expansion > 0.5 { quality_score += 5.0; }
        // Bonus for low utilization (room to grow)
        let util = if window_size > 0 { total_tokens as f64 / window_size as f64 } else { 0.0 };
        if util < 0.5 { quality_score += 15.0; }
        else if util < 0.8 { quality_score += 5.0; }
        // Penalty for very high growth rate
        if growth_rate > 10.0 { quality_score -= 10.0; }
        conv_quality.set_item("quality_score", (quality_score.clamp(0.0, 100.0) * 10.0).round() / 10.0)?;

        result.set_item("conversation_quality", conv_quality)?;

        Ok(result.into())
    })
}

// ── Dictionary compression ───────────────────────────────────────────────────

use std::sync::LazyLock;

static DICT: LazyLock<cc_middleend::DictCompressor> = LazyLock::new(cc_middleend::DictCompressor::english);
pub(crate) static SCANNER: LazyLock<cc_safety::SafetyScanner> = LazyLock::new(cc_safety::SafetyScanner::new);

static SHORTHAND: LazyLock<cc_middleend::DictCompressor> = LazyLock::new(|| {
    cc_middleend::DictCompressor::from_entries(cc_middleend::dict_shorthand::SHORTHAND_ENTRIES)
});

#[pyfunction]
fn dict_compress(text: &str) -> String {
    DICT.compress(text)
}

#[pyfunction]
fn dict_decompress(text: &str) -> String {
    DICT.decompress(text)
}

#[pyfunction]
fn dict_entry_count() -> usize {
    DICT.entry_count()
}

/// Abbreviate text using shorthand (dev, env, config, auth, etc.)
#[pyfunction]
fn shorthand_compress(text: &str) -> String {
    SHORTHAND.compress(text)
}

/// Expand shorthand abbreviations back to full words
#[pyfunction]
fn shorthand_expand(text: &str) -> String {
    SHORTHAND.decompress(text)
}

/// Number of shorthand entries
#[pyfunction]
fn shorthand_entry_count() -> usize {
    SHORTHAND.entry_count()
}

// ── Cost tracking ─────────────────────────────────────────────────────────────

/// Calculate real cost savings from compression.
/// Python passes model name + token counts, Rust returns cost breakdown.
#[pyfunction]
fn cost_calculate(model: &str, input_tokens: u32, output_tokens: u32, cached_tokens: u32) -> PyResult<Py<PyAny>> {
    use pyo3::types::PyDict;

    Python::attach(|py| {
        let result = PyDict::new(py);

        // Pricing per 1M tokens (USD)
        let (input_price, output_price, cached_price) = match model {
            "gpt-4o" => (2.50, 10.00, 1.25),
            "gpt-4o-mini" => (0.15, 0.60, 0.075),
            "gpt-4-turbo" => (10.00, 30.00, 5.00),
            "gpt-4.1" => (2.00, 8.00, 0.50),
            "gpt-4.1-mini" => (0.40, 1.60, 0.10),
            "gpt-4.1-nano" => (0.10, 0.40, 0.025),
            "o3" => (2.00, 8.00, 0.50),
            "o3-mini" => (0.40, 1.60, 0.10),
            "o4-mini" => (1.10, 4.40, 0.275),
            m if m.contains("claude") && m.contains("opus") => (15.00, 75.00, 1.50),
            m if m.contains("claude") && m.contains("sonnet") => (3.00, 15.00, 0.30),
            m if m.contains("claude") && m.contains("haiku") => (0.80, 4.00, 0.08),
            m if m.contains("gemini") && m.contains("pro") => (1.25, 10.00, 0.315),
            m if m.contains("gemini") && m.contains("flash") => (0.15, 0.60, 0.0375),
            "ollama" | "local" => (0.0, 0.0, 0.0),
            _ => (3.00, 15.00, 0.30), // default
        };

        let saved_tokens = input_tokens.saturating_sub(output_tokens);
        let cost_without = input_tokens as f64 / 1_000_000.0 * input_price;
        let cost_with = output_tokens as f64 / 1_000_000.0 * input_price;
        let cost_saved = cost_without - cost_with;

        let cache_normal = cached_tokens as f64 / 1_000_000.0 * input_price;
        let cache_discounted = cached_tokens as f64 / 1_000_000.0 * cached_price;
        let cache_savings = cache_normal - cache_discounted;

        let total_saved = cost_saved + cache_savings;
        let savings_pct = if input_tokens > 0 {
            (saved_tokens as f64 / input_tokens as f64 * 100.0 * 10.0).round() / 10.0
        } else { 0.0 };

        result.set_item("model", model)?;
        result.set_item("input_price_per_1m", input_price)?;
        result.set_item("output_price_per_1m", output_price)?;
        result.set_item("cached_price_per_1m", cached_price)?;
        result.set_item("input_tokens", input_tokens)?;
        result.set_item("output_tokens", output_tokens)?;
        result.set_item("saved_tokens", saved_tokens)?;
        result.set_item("savings_pct", savings_pct)?;
        result.set_item("cost_without_cc", (cost_without * 1_000_000.0).round() / 1_000_000.0)?;
        result.set_item("cost_with_cc", (cost_with * 1_000_000.0).round() / 1_000_000.0)?;
        result.set_item("cost_saved", (total_saved * 1_000_000.0).round() / 1_000_000.0)?;
        result.set_item("cache_savings", (cache_savings * 1_000_000.0).round() / 1_000_000.0)?;

        Ok(result.into())
    })
}

// ── Model profiles ────────────────────────────────────────────────────────────

/// Get compression profile for a model — returns recommended settings.
#[pyfunction]
fn model_profile(model: &str) -> PyResult<Py<PyAny>> {
    use pyo3::types::PyDict;

    Python::attach(|py| {
        let result = PyDict::new(py);

        // Determine tier
        let tier = if model.contains("opus") || model == "gpt-4o" || model == "gpt-4-turbo"
            || model == "gpt-4.1" || model == "o3" || model == "o4-mini"
            || (model.contains("sonnet")) || (model.contains("gemini") && model.contains("pro")) {
            "frontier"
        } else if model.contains("mini") || model.contains("haiku") || model.contains("flash") || model.contains("nano") {
            "mid"
        } else if model.contains("ollama") || model.contains("local") || model.contains("phi")
            || model.contains("gemma") || model.contains("llama") {
            "small"
        } else {
            "mid" // default
        };

        let (level, shorthand, max_ratio, min_quality, dedup, cache_align) = match tier {
            "frontier" => ("O2", "aggressive", 0.3f64, 0.85f64, true, true),
            "mid" => ("O1", "moderate", 0.5, 0.92, true, true),
            "small" => ("O1", "light", 0.7, 0.96, true, false),
            _ => ("O1", "moderate", 0.5, 0.92, true, true),
        };

        result.set_item("model", model)?;
        result.set_item("tier", tier)?;
        result.set_item("level", level)?;
        result.set_item("shorthand", shorthand)?;
        result.set_item("dict_compress", tier != "none")?;
        result.set_item("max_compression_ratio", max_ratio)?;
        result.set_item("min_quality", min_quality)?;
        result.set_item("context_reserve_pct", match tier { "frontier" => 25.0f64, "mid" => 30.0, _ => 35.0 })?;
        result.set_item("system_prompt_budget_pct", match tier { "frontier" => 15.0f64, "mid" => 10.0, _ => 8.0 })?;
        result.set_item("dedup", dedup)?;
        result.set_item("cache_alignment", cache_align)?;
        result.set_item("progressive", tier == "frontier")?;

        Ok(result.into())
    })
}

// ── Cache alignment ───────────────────────────────────────────────────────────

/// Fast cache alignment — hash content and check against known stable hashes.
/// Returns hash + cache metadata for the content.
#[pyfunction]
#[pyo3(signature = (content, known_hash=None, provider=None))]
fn cache_check(content: &str, known_hash: Option<&str>, provider: Option<&str>) -> PyResult<Py<PyAny>> {
    use pyo3::types::PyDict;
    use std::collections::hash_map::DefaultHasher;
    use std::hash::{Hash, Hasher};

    Python::attach(|py| {
        let result = PyDict::new(py);

        let mut hasher = DefaultHasher::new();
        content.hash(&mut hasher);
        let hash = format!("{:016x}", hasher.finish());

        let tokens = cc_hir::estimate_tokens(content);
        let is_hit = known_hash.is_some_and(|kh| kh == hash);

        let prov = provider.unwrap_or("anthropic");
        let discount = match prov {
            "anthropic" => 0.90f64,
            "openai" => 0.50,
            "google" => 0.75,
            _ => 0.50,
        };

        // Savings from cache hit
        let cache_savings_tokens = if is_hit { tokens } else { 0 };
        let cache_savings_pct = discount * 100.0;

        result.set_item("hash", &hash)?;
        result.set_item("tokens", tokens)?;
        result.set_item("is_cache_hit", is_hit)?;
        result.set_item("provider", prov)?;
        result.set_item("discount_rate", discount)?;
        result.set_item("cached_tokens", cache_savings_tokens)?;
        result.set_item("savings_pct_if_cached", cache_savings_pct)?;

        Ok(result.into())
    })
}

// ── Streaming compression ─────────────────────────────────────────────────────

/// Compress a streaming text chunk using dict + shorthand.
/// Designed for incremental compression of streaming LLM output.
#[pyfunction]
fn stream_compress(chunk: &str, apply_dict: bool, apply_shorthand: bool) -> PyResult<Py<PyAny>> {
    use pyo3::types::PyDict;

    Python::attach(|py| {
        let result = PyDict::new(py);

        let input_tokens = cc_hir::estimate_tokens(chunk);
        let mut compressed = chunk.to_string();

        if apply_dict {
            compressed = DICT.compress(&compressed);
        }
        if apply_shorthand {
            compressed = SHORTHAND.compress(&compressed);
        }

        let output_tokens = cc_hir::estimate_tokens(&compressed);
        let saved = input_tokens.saturating_sub(output_tokens);

        result.set_item("input", chunk)?;
        result.set_item("output", &compressed)?;
        result.set_item("input_tokens", input_tokens)?;
        result.set_item("output_tokens", output_tokens)?;
        result.set_item("saved_tokens", saved)?;
        result.set_item("savings_pct", if input_tokens > 0 {
            (saved as f64 / input_tokens as f64 * 100.0 * 10.0).round() / 10.0
        } else { 0.0 })?;

        Ok(result.into())
    })
}

// ── Encryption ─────────────────────────────────────────────────────────────────

/// Encrypt text using AES-256-GCM. Returns base64-encoded ciphertext.
/// Key must be 32 bytes (hex-encoded = 64 chars). If no key provided, uses CC_ENCRYPTION_KEY env var.
#[pyfunction]
#[pyo3(signature = (plaintext, key=None))]
fn encrypt(plaintext: &str, key: Option<&str>) -> PyResult<String> {
    use aes_gcm::{Aes256Gcm, KeyInit, aead::Aead, Nonce};
    use rand::rngs::OsRng;
    use rand::RngCore;
    use base64::Engine;
    use base64::engine::general_purpose::STANDARD;

    let key_hex = match key {
        Some(k) => k.to_string(),
        None => std::env::var("CC_ENCRYPTION_KEY").map_err(|_| {
            pyo3::exceptions::PyValueError::new_err(
                "No encryption key. Set CC_ENCRYPTION_KEY env var (64 hex chars) or pass key parameter."
            )
        })?,
    };

    if key_hex.len() != 64 || !key_hex.is_ascii() {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "Encryption key must be 64 hex characters (32 bytes)"
        ));
    }

    let key_bytes: Vec<u8> = (0..32)
        .map(|i| u8::from_str_radix(&key_hex[i*2..i*2+2], 16))
        .collect::<Result<Vec<u8>, _>>()
        .map_err(|_| pyo3::exceptions::PyValueError::new_err("Invalid hex key"))?;

    let cipher = Aes256Gcm::new_from_slice(&key_bytes)
        .map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(format!("Cipher init failed: {}", e)))?;

    let mut nonce_bytes = [0u8; 12];
    OsRng.fill_bytes(&mut nonce_bytes);
    let nonce = Nonce::from_slice(&nonce_bytes);

    let ciphertext = cipher.encrypt(nonce, plaintext.as_bytes())
        .map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(format!("Encryption failed: {}", e)))?;

    // Prepend nonce to ciphertext, then base64 encode
    let mut combined = Vec::with_capacity(12 + ciphertext.len());
    combined.extend_from_slice(&nonce_bytes);
    combined.extend_from_slice(&ciphertext);

    Ok(STANDARD.encode(&combined))
}

/// Decrypt base64-encoded AES-256-GCM ciphertext back to plaintext.
#[pyfunction]
#[pyo3(signature = (ciphertext, key=None))]
fn decrypt(ciphertext: &str, key: Option<&str>) -> PyResult<String> {
    use aes_gcm::{Aes256Gcm, KeyInit, aead::Aead, Nonce};
    use base64::Engine;
    use base64::engine::general_purpose::STANDARD;

    let key_hex = match key {
        Some(k) => k.to_string(),
        None => std::env::var("CC_ENCRYPTION_KEY").map_err(|_| {
            pyo3::exceptions::PyValueError::new_err(
                "No encryption key. Set CC_ENCRYPTION_KEY env var (64 hex chars) or pass key parameter."
            )
        })?,
    };

    if key_hex.len() != 64 || !key_hex.is_ascii() {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "Encryption key must be 64 hex characters (32 bytes)"
        ));
    }

    let key_bytes: Vec<u8> = (0..32)
        .map(|i| u8::from_str_radix(&key_hex[i*2..i*2+2], 16))
        .collect::<Result<Vec<u8>, _>>()
        .map_err(|_| pyo3::exceptions::PyValueError::new_err("Invalid hex key"))?;

    let combined = STANDARD.decode(ciphertext)
        .map_err(|e| pyo3::exceptions::PyValueError::new_err(format!("Invalid base64: {}", e)))?;

    if combined.len() < 12 {
        return Err(pyo3::exceptions::PyValueError::new_err("Ciphertext too short"));
    }

    let (nonce_bytes, ct) = combined.split_at(12);
    let nonce = Nonce::from_slice(nonce_bytes);

    let cipher = Aes256Gcm::new_from_slice(&key_bytes)
        .map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(format!("Cipher init failed: {}", e)))?;

    let plaintext = cipher.decrypt(nonce, ct)
        .map_err(|_| pyo3::exceptions::PyRuntimeError::new_err("Decryption failed — wrong key or corrupted data"))?;

    String::from_utf8(plaintext)
        .map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(format!("Invalid UTF-8: {}", e)))
}

/// Deterministically tokenize a PII value for the tokenize-send-to-LLM /
/// detokenize-before-returning-to-human flow: the same `(key, pii_type,
/// value)` always produces the same token, so an LLM can still reason about
/// identity/coreference without ever seeing the real value. This is
/// one-way (a MAC, not an encryption) — reversing a token requires a vault
/// lookup kept by the caller (see `python/context_compiler/vault.py`), not
/// inverting this function. Deliberately a separate key from
/// `encrypt`/`decrypt`'s `CC_ENCRYPTION_KEY`: tokenization determinism and
/// reversible-storage encryption are different trust boundaries.
pub(crate) fn parse_vault_key(key: Option<&str>) -> PyResult<[u8; 32]> {
    let key_hex = match key {
        Some(k) => k.to_string(),
        None => std::env::var("CC_VAULT_KEY").map_err(|_| {
            pyo3::exceptions::PyValueError::new_err(
                "No vault key. Set CC_VAULT_KEY env var (64 hex chars) or pass key parameter."
            )
        })?,
    };

    if key_hex.len() != 64 || !key_hex.is_ascii() {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "Vault key must be 64 hex characters (32 bytes)"
        ));
    }

    let mut key_bytes = [0u8; 32];
    for i in 0..32 {
        key_bytes[i] = u8::from_str_radix(&key_hex[i * 2..i * 2 + 2], 16)
            .map_err(|_| pyo3::exceptions::PyValueError::new_err("Invalid hex key"))?;
    }
    Ok(key_bytes)
}

#[pyfunction]
#[pyo3(signature = (pii_type, value, key=None))]
fn tokenize_pii(pii_type: &str, value: &str, key: Option<&str>) -> PyResult<String> {
    let key_bytes = parse_vault_key(key)?;
    Ok(cc_safety::tokenize_pii(&key_bytes, pii_type, value))
}

/// Format-preserving variant of `tokenize_pii` — see `cc_safety::vault`'s
/// doc comment for `tokenize_pii_fpt`: same length and character-class
/// shape as `value`, punctuation preserved verbatim, reversed only via a
/// vault lookup (never by inverting this function).
#[pyfunction]
#[pyo3(signature = (pii_type, value, key=None))]
fn tokenize_pii_fpt(pii_type: &str, value: &str, key: Option<&str>) -> PyResult<String> {
    let key_bytes = parse_vault_key(key)?;
    Ok(cc_safety::tokenize_pii_fpt(&key_bytes, pii_type, value))
}

/// Scan `text` for PII and replace each match with a deterministic token
/// (see `cc_safety::vault::scan_and_tokenize`). Returns
/// `(tokenized_text, [(token, original_value), ...])` — the caller is
/// responsible for storing those pairs in a vault (see
/// `python/context_compiler/vault.py`'s `PiiVault`/`PostgresVaultStore`) so
/// the tokens can be reversed later; this function never stores anything
/// itself. Secrets are left untouched (see the Rust doc comment for why).
#[pyfunction]
#[pyo3(signature = (text, key=None, format_preserving=true))]
fn scan_and_tokenize(text: &str, key: Option<&str>, format_preserving: bool) -> PyResult<(String, Vec<(String, String)>)> {
    let key_bytes = parse_vault_key(key)?;
    Ok(cc_safety::scan_and_tokenize(&SCANNER, text, &key_bytes, format_preserving))
}

/// Make `text` safe to store (stored content, debug logs) — see `cc_safety::storage::protect_for_storage`.
/// Secrets are always redacted one-way; PII is tokenized with `key` (64 hex chars) when given, else redacted
/// one-way. Returns `(text, protection, [(token, value)], secrets_redacted, restorable)`. No logic here.
#[pyfunction]
#[pyo3(signature = (text, key=None))]
#[allow(clippy::type_complexity)] // the Python return tuple
fn safety_protect_for_storage(
    text: &str,
    key: Option<&str>,
) -> PyResult<(String, &'static str, Vec<(String, String)>, usize, bool)> {
    let key_bytes = match key {
        Some(k) => Some(parse_vault_key(Some(k))?),
        None => None,
    };
    let s = cc_safety::protect_for_storage(&SCANNER, text, key_bytes.as_ref());
    let restorable = s.restorable();
    Ok((s.text, s.protection.as_str(), s.pairs, s.secrets_redacted, restorable))
}


/// Secret findings in `text` (`cc_safety::secret_findings`): `[(kind, line, via)]`, never the matched value. `via` is
/// `plain`, `split` (a key across two lines) or `base64`. At most 64. No logic here.
#[pyfunction]
fn safety_secret_findings(py: Python<'_>, text: String) -> Vec<(String, usize, &'static str)> {
    py.detach(move || {
        cc_safety::secret_findings::secret_findings(&text).into_iter().map(|f| (f.kind, f.line, f.via)).collect()
    })
}

/// Content privacy modes (cc_safety::privacy). The effective mode from the org floor and a workspace override
/// (narrow-only: a looser override never lowers the floor). Unknown names are a ValueError.
#[pyfunction]
#[pyo3(signature = (floor, workspace=None))]
fn privacy_resolve(floor: &str, workspace: Option<&str>) -> PyResult<&'static str> {
    use cc_safety::privacy::{resolve, PrivacyMode};
    let bad = || pyo3::exceptions::PyValueError::new_err("unknown privacy mode");
    let f = PrivacyMode::parse(floor).ok_or_else(bad)?;
    let w = match workspace { Some(w) if !w.is_empty() => Some(PrivacyMode::parse(w).ok_or_else(bad)?), _ => None };
    Ok(resolve(f, w).as_str())
}

/// Workspace Protection settings (cc_safety::privacy::resolve_levels): `field` is privacy_mode | content_storage |
/// debug_logs (flags as "on"/"off", off the stricter); `levels` the value each level sets, top to bottom.
/// Returns `(effective, source index or None, minimum, raised, allowed)`. Unknown field or value: ValueError.
#[pyfunction]
#[allow(clippy::type_complexity)]
fn protection_resolve(field: &str, levels: Vec<Option<String>>)
    -> PyResult<(&'static str, Option<usize>, &'static str, bool, Vec<&'static str>)> {
    if cc_safety::privacy::protection_order(field).is_none() {
        return Err(pyo3::exceptions::PyValueError::new_err("unknown protection field"));
    }
    let lv: Vec<Option<&str>> = levels.iter().map(|l| l.as_deref().filter(|s| !s.is_empty())).collect();
    let r = cc_safety::privacy::resolve_protection(field, &lv)
        .map_err(|_| pyo3::exceptions::PyValueError::new_err("unknown protection value"))?;
    Ok((r.effective, r.source, r.minimum, r.raised, r.allowed))
}

/// Automatic workflow capture for one request (cc_safety::privacy::workflow_capture_effective): `(mode, refusal code
/// or None)`. Unknown value: ValueError.
#[pyfunction]
#[pyo3(signature = (requested, above, privacy_mode, content_storage))]
fn workflow_capture_resolve(requested: Option<&str>, above: Option<&str>, privacy_mode: &str, content_storage: &str)
    -> PyResult<(&'static str, Option<&'static str>)> {
    cc_safety::privacy::workflow_capture_effective(requested.filter(|s| !s.is_empty()), above.filter(|s| !s.is_empty()),
                                                   privacy_mode, content_storage)
        .map_err(|_| pyo3::exceptions::PyValueError::new_err("unknown workflow capture value"))
}

/// The protection level names, top to bottom (the index `protection_resolve` returns as its source indexes this list;
/// three levels for a workspace, four with the client profile).
#[pyfunction]
fn protection_levels() -> Vec<&'static str> {
    cc_safety::privacy::PROTECTION_LEVELS.to_vec()
}

/// Judge a mode change: `(ok, change, code, reason)` where change is same|tighten|weaken; when refused `ok` is
/// false with a fixed code and reason.
#[pyfunction]
fn privacy_check_change(floor: &str, current: &str, requested: &str, is_floor: bool)
    -> PyResult<(bool, &'static str, &'static str, &'static str)> {
    use cc_safety::privacy::{check_change, Change, PrivacyMode};
    let bad = || pyo3::exceptions::PyValueError::new_err("unknown privacy mode");
    let (f, c, r) = (PrivacyMode::parse(floor).ok_or_else(bad)?, PrivacyMode::parse(current).ok_or_else(bad)?,
                     PrivacyMode::parse(requested).ok_or_else(bad)?);
    Ok(match check_change(f, c, r, is_floor) {
        Ok(Change::Same) => (true, "same", "", ""),
        Ok(Change::Tighten) => (true, "tighten", "", ""),
        Ok(Change::Weaken) => (true, "weaken", "", ""),
        Err(e) => (false, "", e.code, e.reason),
    })
}

/// Make a text storable under a mode: `(text, protection, [(token, value)], secrets_redacted, restorable)`.
/// Encrypted with no usable `enc_key` raises ValueError (fail closed: nothing is returned in the clear).
#[pyfunction]
#[pyo3(signature = (text, mode, enc_key=None, vault_key=None))]
#[allow(clippy::type_complexity)]
fn privacy_protect(text: &str, mode: &str, enc_key: Option<&str>, vault_key: Option<&str>)
    -> PyResult<(String, &'static str, Vec<(String, String)>, usize, bool)> {
    use cc_safety::privacy::{protect_for_mode, PrivacyMode};
    let m = PrivacyMode::parse(mode).ok_or_else(|| pyo3::exceptions::PyValueError::new_err("unknown privacy mode"))?;
    let ek = match enc_key { Some(k) if !k.is_empty() => Some(parse_vault_key(Some(k))?), _ => None };
    let vk = match vault_key { Some(k) if !k.is_empty() => Some(parse_vault_key(Some(k))?), _ => None };
    let s = protect_for_mode(&SCANNER, text, m, ek.as_ref(), vk.as_ref())
        .map_err(|_| pyo3::exceptions::PyValueError::new_err("privacy_key_unavailable"))?;
    Ok((s.text, s.protection, s.pairs, s.secrets_redacted, s.restorable))
}

/// Read a value written under Encrypted mode. ValueError with a fixed message on a wrong key or altered data.
#[pyfunction]
fn privacy_decrypt(stored: &str, enc_key: &str) -> PyResult<String> {
    let k = parse_vault_key(Some(enc_key))?;
    cc_safety::privacy::decrypt_at_rest(stored, &k)
        .map_err(|_| pyo3::exceptions::PyValueError::new_err("cannot decrypt: wrong key or altered data"))
}

/// True when `s` is an Encrypted-mode at-rest value.
#[pyfunction]
fn privacy_is_encrypted(s: &str) -> bool { cc_safety::privacy::is_encrypted(s) }

/// Unified compression pipeline — does EVERYTHING in Rust (`cc_compiler::process`).
/// Python calls this ONE function instead of orchestrating dict -> shorthand -> compile -> scan.
/// Returns a dict with compressed text + full per-technique telemetry. Repeated inputs come from the result
/// cache (`from_cache`); `reuse_scope` reuses an item's first result within that scope whatever the level or task
/// (byte-stable resent history). The GIL is released while Rust runs.
#[pyfunction]
#[pyo3(signature = (text, source_type, source_name, level="O2", dict_compress_enabled=true, shorthand_enabled=true, safety_enabled=true, model="", redact_pii=false, task=None, reuse_scope=None, budgets=None))]
#[allow(clippy::too_many_arguments)]
fn process(
    py: Python<'_>,
    text: &str,
    source_type: &str,
    source_name: &str,
    level: &str,
    dict_compress_enabled: bool,
    shorthand_enabled: bool,
    safety_enabled: bool,
    model: &str,
    redact_pii: bool,
    task: Option<&str>,
    reuse_scope: Option<&str>,
    budgets: Option<&str>,
) -> PyResult<Py<PyAny>> {
    use pyo3::types::PyDict;
    let budgets = budgets.map(cc_compiler::budget::Budgets::from_json);
    let req = cc_compiler::process::ProcessRequest {
        text,
        source_type,
        source_name,
        level,
        dict_compress_enabled,
        shorthand_enabled,
        safety_enabled,
        model,
        redact_pii,
        task,
        reuse_scope,
        budgets: budgets.as_ref(),
    };
    let r = py.detach(|| cc_compiler::process::process(&req));
    let d = PyDict::new(py);
    d.set_item("content_type", r.content_type)?;
    d.set_item("kind", r.kind)?;
    d.set_item("budget_tokens", r.budget_tokens)?;
    d.set_item("budget_hit", r.budget_hit)?;
    d.set_item("pii_redacted", r.pii_redacted)?;
    d.set_item("extract_applied", r.extract_applied)?;
    d.set_item("extract_ms", r.extract_ms)?;
    d.set_item("tokens_saved_by_extract", r.tokens_saved_by_extract)?;
    d.set_item("tokens_before_extract", r.tokens_before_extract)?;
    d.set_item("extract_lines_before", r.extract_lines_before)?;
    d.set_item("extract_lines_after", r.extract_lines_after)?;
    d.set_item("select_applied", r.select_applied)?;
    d.set_item("select_skip", r.select_skip)?;
    d.set_item("select_ms", r.select_ms)?;
    d.set_item("tokens_saved_by_select", r.tokens_saved_by_select)?;
    d.set_item("dict_ms", r.dict_ms)?;
    d.set_item("tokens_saved_by_dict", r.tokens_saved_by_dict)?;
    d.set_item("ratio_after_dict", r.ratio_after_dict)?;
    d.set_item("shorthand_ms", r.shorthand_ms)?;
    d.set_item("tokens_saved_by_shorthand", r.tokens_saved_by_shorthand)?;
    d.set_item("ratio_after_shorthand", r.ratio_after_shorthand)?;
    d.set_item("never_grow_reverted", r.never_grow_reverted)?;
    d.set_item("compile_ms", r.compile_ms)?;
    d.set_item("tokens_saved_by_compile", r.tokens_saved_by_compile)?;
    d.set_item("compile_method", &r.compile_method)?;
    d.set_item("passes_gated", &r.passes_gated)?;
    // Serialize only the static pass metadata, never manifest originals or labels.
    let receipts = pyo3::types::PyList::empty(py);
    for receipt in &r.pass_receipts {
        let item = PyDict::new(py);
        item.set_item("pass", &receipt.pass)?;
        item.set_item("before_tokens", receipt.before_tokens)?;
        item.set_item("after_tokens", receipt.after_tokens)?;
        item.set_item("changed_nodes", receipt.changed_nodes)?;
        item.set_item("removed_nodes", receipt.removed_nodes)?;
        receipts.append(item)?;
    }
    d.set_item("pass_receipts", receipts)?;
    d.set_item("output", &r.output)?;
    d.set_item("source_type", &r.source_type)?;
    d.set_item("source_name", &r.source_name)?;
    d.set_item("input_tokens", r.input_tokens)?;
    d.set_item("output_tokens", r.output_tokens)?;
    d.set_item("tokens_saved", r.tokens_saved)?;
    d.set_item("savings_pct", r.savings_pct)?;
    d.set_item("compression_ratio", r.compression_ratio)?;
    d.set_item("input_chars", r.input_chars)?;
    d.set_item("output_chars", r.output_chars)?;
    d.set_item("compression_method", &r.compression_method)?;
    d.set_item("quality_score", r.quality_score)?;
    d.set_item("pii_count", r.pii_count)?;
    d.set_item("secrets_count", r.secrets_count)?;
    d.set_item("secret_types", &r.secret_types)?;
    d.set_item("safety_score", r.safety_score)?;
    d.set_item("total_ms", r.total_ms)?;
    d.set_item("cost_without", r.cost_without)?;
    d.set_item("cost_with", r.cost_with)?;
    d.set_item("cost_saved", r.cost_saved)?;
    d.set_item("effective_level", &r.effective_level)?;
    d.set_item("from_cache", r.from_cache)?;
    d.set_item("compile_cache_hit", r.compile_cache_hit)?;
    d.set_item("from_checkpoint", r.from_checkpoint)?;
    d.set_item("checkpoint", r.checkpoint)?;
    Ok(d.into())
}

/// One `process_prefetch` item: the `process()` arguments in order.
type PrefetchItem = (String, String, String, String, bool, bool, bool, String, bool, Option<String>, Option<String>);

/// Warm the `process()` result cache for many items at once, in parallel on Rust threads (GIL released).
/// Each item is a tuple of the `process()` arguments in order: (text, source_type, source_name, level,
/// dict_compress_enabled, shorthand_enabled, safety_enabled, model, redact_pii, task, reuse_scope); `budgets` is the
/// context budgets as JSON text, as for `process()` (one setting for the whole batch). A later
/// `process()` call with the same arguments is then a cache hit; a mismatch only costs a miss. Returns how many
/// items were computed (not already cached).
#[pyfunction]
#[pyo3(signature = (items, max_threads=0, budgets=None))]
fn process_prefetch(py: Python<'_>, items: Vec<PrefetchItem>, max_threads: usize, budgets: Option<&str>) -> usize {
    let budgets = budgets.map(cc_compiler::budget::Budgets::from_json);
    let reqs: Vec<cc_compiler::process::ProcessRequest> = items
        .iter()
        .map(|i| cc_compiler::process::ProcessRequest {
            text: &i.0,
            source_type: &i.1,
            source_name: &i.2,
            level: &i.3,
            dict_compress_enabled: i.4,
            shorthand_enabled: i.5,
            safety_enabled: i.6,
            model: &i.7,
            redact_pii: i.8,
            task: i.9.as_deref(),
            reuse_scope: i.10.as_deref(),
            budgets: budgets.as_ref(),
        })
        .collect();
    py.detach(|| {
        cc_compiler::process::process_many(&reqs, max_threads)
            .iter()
            .filter(|o| !o.from_cache)
            .count()
    })
}

/// The `process()` result cache: hits, misses, evictions, entries, bytes and its limits.
#[pyfunction]
fn process_cache_stats(py: Python<'_>) -> PyResult<Py<PyAny>> {
    use pyo3::types::PyDict;
    let (s, max_entries, max_bytes) = cc_compiler::process::process_cache_stats();
    let d = PyDict::new(py);
    d.set_item("hits", s.hits)?;
    d.set_item("misses", s.misses)?;
    d.set_item("evictions", s.evictions)?;
    d.set_item("entries", s.entries)?;
    d.set_item("bytes", s.bytes)?;
    d.set_item("max_entries", max_entries)?;
    d.set_item("max_bytes", max_bytes)?;
    Ok(d.into())
}

/// Replace the `process()` result cache with an empty one bounded by `max_entries` and `max_bytes`.
#[pyfunction]
fn process_cache_configure(max_entries: usize, max_bytes: usize) {
    cc_compiler::process::configure_process_cache(max_entries, max_bytes);
}

/// Drop every cached `process()` result.
#[pyfunction]
fn process_cache_clear() {
    cc_compiler::process::clear_process_cache();
}

/// The finer content label of the compression matrix (`cc_compiler::content_type::sub_kind`); never feeds a pass.
#[pyfunction]
fn content_sub_kind(text: &str) -> &'static str { cc_compiler::content_type::sub_kind(text) }

fn shadow_cfg_of(v: &serde_json::Value) -> cc_compiler::shadow::ShadowConfig {
    use cc_compiler::shadow::{Mode, ShadowConfig};
    let d = ShadowConfig::default();
    let mode = match v.get("mode").and_then(|x| x.as_str()) {
        Some("sample") => Mode::Sample,
        Some("all") => Mode::All,
        _ => Mode::Off,
    };
    let n = |k: &str, def: u64| v.get(k).and_then(|x| x.as_u64()).unwrap_or(def);
    ShadowConfig {
        mode,
        sample_pct: n("sample_pct", d.sample_pct as u64).min(100) as u32,
        budget_ms: n("budget_ms", d.budget_ms).clamp(1, 5000),
        max_blocks: n("max_blocks", d.max_blocks as u64).clamp(1, 50) as usize,
        min_bytes: n("min_bytes", d.min_bytes as u64) as usize,
    }
}

/// The compression shadow settings from the environment (`CC_COMPRESSION_SHADOW*`) as JSON:
/// `{"mode", "sample_pct", "budget_ms", "max_blocks", "min_bytes", "warnings"}`.
#[pyfunction]
fn shadow_config(env: std::collections::HashMap<String, String>) -> String {
    let (c, warnings) = cc_compiler::shadow::ShadowConfig::parse(&|k| env.get(k).cloned());
    let mode = match c.mode {
        cc_compiler::shadow::Mode::Off => "off",
        cc_compiler::shadow::Mode::Sample => "sample",
        cc_compiler::shadow::Mode::All => "all",
    };
    serde_json::json!({"mode": mode, "sample_pct": c.sample_pct, "budget_ms": c.budget_ms, "max_blocks": c.max_blocks,
                       "min_bytes": c.min_bytes, "warnings": warnings}).to_string()
}

/// Whether the shadow looks at the request of conversation `conv` (deterministic by conversation hash).
#[pyfunction]
fn shadow_selected(cfg_json: &str, conv: &str) -> bool {
    serde_json::from_str::<serde_json::Value>(cfg_json).map(|v| shadow_cfg_of(&v).selected(conv)).unwrap_or(false)
}

/// What each technique would have saved on the blocks of one request body (counts only, JSON). Never changes the body.
/// `signal_json`: the cache guard's stale signal (or `{}`); `cfg_json`: the settings; `budget_ms` overrides the budget.
#[pyfunction]
#[pyo3(signature = (body, signal_json, cfg_json, budget_ms=None))]
fn shadow_analyze(py: Python<'_>, body: &[u8], signal_json: &str, cfg_json: &str, budget_ms: Option<u64>) -> String {
    let cfg = serde_json::from_str::<serde_json::Value>(cfg_json).map(|v| shadow_cfg_of(&v)).unwrap_or_default();
    let sig = serde_json::from_str::<serde_json::Value>(signal_json)
        .map(|v| cc_compiler::shadow::CacheSignal::from_value(&v))
        .unwrap_or_else(|_| cc_compiler::shadow::CacheSignal::unknown());
    let budget = std::time::Duration::from_millis(budget_ms.unwrap_or(cfg.budget_ms));
    let body = body.to_vec();
    py.detach(move || cc_compiler::shadow::analyze(&body, &sig, &cfg, budget).to_value().to_string())
}

/// Share of the words of `text` that are filler (0.0 to 1.0).
#[pyfunction]
fn content_filler_ratio(text: &str) -> f64 { cc_compiler::content_type::filler_ratio(text) }

/// Set the compiler's gain gate for later `process()` calls: expensive passes whose best possible saving is below
/// `min_pct` percent and below `min_tokens` tokens are skipped (`enabled=False` never skips). Returns the gate.
#[pyfunction]
#[pyo3(signature = (min_pct=None, min_tokens=None, enabled=None))]
fn process_gain_gate(min_pct: Option<f32>, min_tokens: Option<u32>, enabled: Option<bool>) -> (f32, u32, bool) {
    let mut gate = cc_compiler::process::gain_gate();
    if let Some(p) = min_pct {
        gate.min_gain_pct = p;
    }
    if let Some(t) = min_tokens {
        gate.min_gain_tokens = t;
    }
    if let Some(e) = enabled {
        gate.enabled = e;
    }
    cc_compiler::process::set_gain_gate(gate);
    (gate.min_gain_pct, gate.min_gain_tokens, gate.enabled)
}

/// Parses the compression configuration from `env` (name to value) and the JSON override file at `file_path`
/// (`None`: no file; an unreadable file is a warning), without applying it. Returns the JSON
/// `{"values": {...}, "non_default": [...], "warnings": [...]}`.
#[pyfunction]
#[pyo3(signature = (env, file_path=None))]
fn compression_config_parse(env: std::collections::HashMap<String, String>, file_path: Option<String>) -> String {
    let (cfg, warnings) = parse_compression_config(&env, file_path.as_deref());
    let mut v = cfg.to_value();
    v["warnings"] = serde_json::json!(warnings);
    v.to_string()
}

fn parse_compression_config(
    env: &std::collections::HashMap<String, String>,
    file_path: Option<&str>,
) -> (cc_compiler::config::CompressionConfig, Vec<String>) {
    let file_path = file_path.map(str::trim).filter(|p| !p.is_empty()).map(str::to_string);
    let (text, read_warning) = match file_path {
        Some(p) => match std::fs::read_to_string(&p) {
            Ok(t) => (Some(t), None),
            Err(e) => (None, Some(format!("compression config file not read ({}); defaults stay", e.kind()))),
        },
        None => (None, None),
    };
    let (cfg, mut warnings) = cc_compiler::config::parse(&|k| env.get(k).cloned(), text.as_deref());
    warnings.extend(read_warning);
    (cfg, warnings)
}

/// Parses (environment plus the `CC_COMPRESSION_CONFIG` file) and applies the compression configuration once: the
/// gain gate, the result cache size, the thresholds the steps read. Returns the same JSON as
/// `compression_config_parse`. Call before the checkpoint opens.
#[pyfunction]
fn compression_config_apply(env: std::collections::HashMap<String, String>) -> String {
    let path = env.get("CC_COMPRESSION_CONFIG").cloned();
    let (cfg, warnings) = parse_compression_config(&env, path.as_deref());
    cc_compiler::config::apply(cfg);
    let mut v = cfg.to_value();
    v["warnings"] = serde_json::json!(warnings);
    v.to_string()
}

/// The configuration the steps are reading now (read-only; values only), JSON.
#[pyfunction]
fn compression_config_status() -> String {
    cc_compiler::config::current().to_value().to_string()
}

/// The price table every cost gate reads (cc-rules `data/prices.json`), as JSON text:
/// `{"models": [[name, {input, output, cached_input[, cache_write]}], ...], "default": {...}}`, in table order.
#[pyfunction]
fn price_table() -> &'static str {
    cc_rules::cost::BUNDLED_PRICES
}

/// One request's compression scope record (JSON text, numbers and fixed names only): its body split into parts
/// (system, history, latest turn, tool results, tools, tool calls, images, other) with bytes and estimated tokens
/// before and after, the compiler-scope share and the per-step results. `steps_json` is
/// `[[name, action, tokens_before, tokens_after], ...]`. `None` when a body is not a JSON object.
#[pyfunction]
fn compression_scope(orig: &[u8], sent: &[u8], steps_json: &str) -> Option<String> {
    let steps = serde_json::from_str::<serde_json::Value>(steps_json).unwrap_or(serde_json::Value::Null);
    cc_compiler::scope::request_scope(orig, sent, &steps).map(|v| v.to_string())
}

/// Sums per-request scope records (a JSON array of them) over a window.
#[pyfunction]
fn compression_scope_aggregate(records_json: &str) -> String {
    let records = serde_json::from_str::<Vec<serde_json::Value>>(records_json).unwrap_or_default();
    cc_compiler::scope::aggregate(&records).to_string()
}

// ── Dedup check ───────────────────────────────────────────────────────────────

/// Check if content is a duplicate (hash-based). Returns reference string if duplicate.
#[pyfunction]
#[pyo3(signature = (content, seen_hashes))]
fn dedup_check(content: &str, seen_hashes: Vec<String>) -> PyResult<Py<PyAny>> {
    use pyo3::types::PyDict;
    use std::collections::hash_map::DefaultHasher;
    use std::hash::{Hash, Hasher};

    Python::attach(|py| {
        let result = PyDict::new(py);
        let mut hasher = DefaultHasher::new();
        content.hash(&mut hasher);
        let hash = format!("{:016x}", hasher.finish());

        let is_dup = seen_hashes.contains(&hash);
        let tokens = cc_hir::estimate_tokens(content);

        result.set_item("hash", &hash)?;
        result.set_item("is_duplicate", is_dup)?;
        result.set_item("tokens", tokens)?;
        result.set_item("chars", content.len())?;

        if is_dup {
            // Return short reference instead of full content
            let preview = &content[..cc_compiler::content_type::safe_byte_floor(content, 50)];
            result.set_item("reference", format!("[Duplicate: {}...]", preview))?;
            result.set_item("tokens_saved", tokens)?;
        } else {
            result.set_item("reference", "")?;
            result.set_item("tokens_saved", 0u32)?;
        }

        Ok(result.into())
    })
}

// ── Delta compression ─────────────────────────────────────────────────────────

/// Compute delta between old and new text. Returns only what's new.
#[pyfunction]
fn delta_compress(new_text: &str, old_text: &str) -> PyResult<Py<PyAny>> {
    use pyo3::types::PyDict;
    use std::collections::HashSet;

    Python::attach(|py| {
        let result = PyDict::new(py);

        let original_tokens = cc_hir::estimate_tokens(new_text);

        if old_text.is_empty() {
            // First turn — return full text
            result.set_item("delta", new_text)?;
            result.set_item("input_tokens", original_tokens)?;
            result.set_item("delta_tokens", original_tokens)?;
            result.set_item("savings_pct", 0.0f64)?;
            result.set_item("is_first", true)?;
            return Ok(result.into());
        }

        // Split both texts into sentences/lines
        let new_parts: Vec<&str> = new_text.split('\n')
            .flat_map(|line| {
                let trimmed = line.trim();
                if trimmed.len() > 100 {
                    // Split long lines by sentence boundaries
                    trimmed.split(". ").collect::<Vec<_>>()
                } else {
                    vec![trimmed]
                }
            })
            .filter(|s| !s.is_empty())
            .collect();

        let old_parts: HashSet<&str> = old_text.split('\n')
            .flat_map(|line| {
                let trimmed = line.trim();
                if trimmed.len() > 100 {
                    trimmed.split(". ").collect::<Vec<_>>()
                } else {
                    vec![trimmed]
                }
            })
            .filter(|s| !s.is_empty())
            .collect();

        // Keep only parts not in old text
        let delta_parts: Vec<&str> = new_parts.iter()
            .filter(|p| !old_parts.contains(*p))
            .copied()
            .collect();

        let delta = if delta_parts.is_empty() {
            format!("[Similar to previous, {} chars]", new_text.len())
        } else {
            delta_parts.join("\n")
        };

        // If delta is > 80% of original, just use original
        let final_delta = if delta.len() > new_text.len() * 80 / 100 {
            new_text.to_string()
        } else {
            delta
        };

        let delta_tokens = cc_hir::estimate_tokens(&final_delta);
        let savings = if original_tokens > 0 {
            ((original_tokens - delta_tokens) as f64 / original_tokens as f64 * 100.0 * 10.0).round() / 10.0
        } else { 0.0 };

        result.set_item("delta", &final_delta)?;
        result.set_item("input_tokens", original_tokens)?;
        result.set_item("delta_tokens", delta_tokens)?;
        result.set_item("savings_pct", savings)?;
        result.set_item("is_first", false)?;

        Ok(result.into())
    })
}

// ── Entropy analysis ──────────────────────────────────────────────────────────

/// Analyze text entropy and recommend compression level.
#[pyfunction]
fn entropy_analyze(text: &str) -> PyResult<Py<PyAny>> {
    use pyo3::types::PyDict;
    use std::collections::{HashMap, HashSet};

    Python::attach(|py| {
        let result = PyDict::new(py);

        if text.is_empty() {
            result.set_item("char_entropy", 0.0f64)?;
            result.set_item("word_entropy", 0.0f64)?;
            result.set_item("content_type", "empty")?;
            result.set_item("recommended_level", "O0")?;
            result.set_item("recommended_shorthand", "none")?;
            result.set_item("compressibility", "none")?;
            return Ok(result.into());
        }

        // Shannon entropy (char level)
        let total_chars = text.len() as f64;
        let mut char_counts: HashMap<u8, usize> = HashMap::new();
        for &b in text.as_bytes() {
            *char_counts.entry(b).or_insert(0) += 1;
        }
        let char_entropy: f64 = char_counts.values()
            .map(|&count| {
                let p = count as f64 / total_chars;
                if p > 0.0 { -p * p.log2() } else { 0.0 }
            })
            .sum();

        // Word entropy (using owned lowercase strings to avoid leaks)
        let words: Vec<&str> = text.split_whitespace().collect();
        let total_words = words.len() as f64;
        let lowercase_words: Vec<String> = words.iter().map(|w| w.to_lowercase()).collect();
        let mut word_counts: HashMap<&str, usize> = HashMap::new();
        for w in &lowercase_words {
            *word_counts.entry(w.as_str()).or_insert(0) += 1;
        }
        let word_entropy: f64 = if total_words > 0.0 {
            word_counts.values()
                .map(|&count| {
                    let p = count as f64 / total_words;
                    if p > 0.0 { -p * p.log2() } else { 0.0 }
                })
                .sum()
        } else { 0.0 };

        // Repetition ratio
        let lines: Vec<&str> = text.lines().map(|l| l.trim()).filter(|l| !l.is_empty()).collect();
        let unique_lines: HashSet<&str> = lines.iter().copied().collect();
        let repetition = if lines.len() > 1 { 1.0 - unique_lines.len() as f64 / lines.len() as f64 } else { 0.0 };

        // Content type
        let content_type = cc_compiler::content_type::detect_content_type(text);

        // Unique words ratio (information density)
        let unique_words: HashSet<&str> = words.iter().copied().collect();
        let density = if words.is_empty() { 0.0 } else { unique_words.len() as f64 / words.len() as f64 };

        // Classification
        let (compressibility, level, shorthand) = if char_entropy > 4.5 || content_type == "code" {
            ("low", "O1", "light")
        } else if char_entropy > 3.0 && repetition < 0.3 {
            ("medium", "O2", "moderate")
        } else {
            ("high", "O2", "aggressive")
        };

        result.set_item("char_entropy", (char_entropy * 1000.0).round() / 1000.0)?;
        result.set_item("word_entropy", (word_entropy * 1000.0).round() / 1000.0)?;
        result.set_item("repetition_ratio", (repetition * 1000.0).round() / 1000.0)?;
        result.set_item("density", (density * 1000.0).round() / 1000.0)?;
        result.set_item("content_type", content_type)?;
        result.set_item("compressibility", compressibility)?;
        result.set_item("recommended_level", level)?;
        result.set_item("recommended_shorthand", shorthand)?;
        result.set_item("unique_chars", char_counts.len())?;
        result.set_item("total_chars", text.len())?;
        result.set_item("unique_words", unique_words.len())?;
        result.set_item("total_words", words.len())?;
        result.set_item("tokens", cc_hir::estimate_tokens(text))?;

        Ok(result.into())
    })
}

// ── Schema compression ────────────────────────────────────────────────────────

/// Compress JSON by deduplicating keys into a schema header.
#[pyfunction]
fn schema_compress(text: &str) -> PyResult<String> {
    // Try to parse as JSON
    let value: serde_json::Value = match serde_json::from_str(text) {
        Ok(v) => v,
        Err(_) => return Ok(text.to_string()), // Not JSON
    };

    // Extract all keys
    let mut all_keys: Vec<String> = Vec::new();
    extract_json_keys(&value, &mut all_keys);

    // Find keys worth compressing (len >= 6 or repeated)
    let mut key_counts: std::collections::HashMap<String, usize> = std::collections::HashMap::new();
    for key in &all_keys {
        *key_counts.entry(key.clone()).or_insert(0) += 1;
    }

    let mut schema_keys: Vec<String> = Vec::new();
    let mut key_map: std::collections::HashMap<String, String> = std::collections::HashMap::new();

    // Sort by impact (length * count) descending
    let mut ranked: Vec<_> = key_counts.iter().collect();
    ranked.sort_by_key(|b| std::cmp::Reverse(b.0.len() * b.1));

    for (key, count) in ranked {
        if key.len() >= 6 || *count >= 2 {
            let ref_name = format!("${}", schema_keys.len());
            schema_keys.push(key.clone());
            key_map.insert(key.clone(), ref_name);
        }
    }

    if schema_keys.is_empty() {
        return Ok(text.to_string());
    }

    // Replace keys in the value
    let compressed = replace_json_keys(&value, &key_map);

    // Build output with schema header
    let output = serde_json::json!({
        "$s": schema_keys,
        "$d": compressed,
    });

    let compressed_str = serde_json::to_string(&output).unwrap_or_else(|_| text.to_string());

    // Only use if shorter
    if compressed_str.len() < text.len() {
        Ok(compressed_str)
    } else {
        Ok(text.to_string())
    }
}

/// Decompress schema-compressed JSON.
#[pyfunction]
fn schema_decompress(text: &str) -> PyResult<String> {
    let value: serde_json::Value = match serde_json::from_str(text) {
        Ok(v) => v,
        Err(_) => return Ok(text.to_string()),
    };

    let obj = match value.as_object() {
        Some(o) => o,
        None => return Ok(text.to_string()),
    };

    let schema = match obj.get("$s").and_then(|v| v.as_array()) {
        Some(s) => s,
        None => return Ok(text.to_string()), // Not schema-compressed
    };

    let data = match obj.get("$d") {
        Some(d) => d,
        None => return Ok(text.to_string()),
    };

    // Build reverse map
    let mut reverse_map: std::collections::HashMap<String, String> = std::collections::HashMap::new();
    for (i, key) in schema.iter().enumerate() {
        if let Some(k) = key.as_str() {
            reverse_map.insert(format!("${}", i), k.to_string());
        }
    }

    let restored = restore_json_keys(data, &reverse_map);
    Ok(serde_json::to_string_pretty(&restored).unwrap_or_else(|_| text.to_string()))
}

// Helper: extract all keys from JSON recursively
fn extract_json_keys(value: &serde_json::Value, keys: &mut Vec<String>) {
    match value {
        serde_json::Value::Object(map) => {
            for (key, val) in map {
                keys.push(key.clone());
                extract_json_keys(val, keys);
            }
        }
        serde_json::Value::Array(arr) => {
            for item in arr {
                extract_json_keys(item, keys);
            }
        }
        _ => {}
    }
}

// Helper: replace keys with references
fn replace_json_keys(value: &serde_json::Value, key_map: &std::collections::HashMap<String, String>) -> serde_json::Value {
    match value {
        serde_json::Value::Object(map) => {
            let mut new_map = serde_json::Map::new();
            for (key, val) in map {
                let new_key = key_map.get(key).unwrap_or(key).clone();
                new_map.insert(new_key, replace_json_keys(val, key_map));
            }
            serde_json::Value::Object(new_map)
        }
        serde_json::Value::Array(arr) => {
            serde_json::Value::Array(arr.iter().map(|v| replace_json_keys(v, key_map)).collect())
        }
        other => other.clone(),
    }
}

// Helper: restore keys from references
fn restore_json_keys(value: &serde_json::Value, reverse_map: &std::collections::HashMap<String, String>) -> serde_json::Value {
    match value {
        serde_json::Value::Object(map) => {
            let mut new_map = serde_json::Map::new();
            for (key, val) in map {
                let restored_key = reverse_map.get(key).unwrap_or(key).clone();
                new_map.insert(restored_key, restore_json_keys(val, reverse_map));
            }
            serde_json::Value::Object(new_map)
        }
        serde_json::Value::Array(arr) => {
            serde_json::Value::Array(arr.iter().map(|v| restore_json_keys(v, reverse_map)).collect())
        }
        other => other.clone(),
    }
}

/// Parse a source_type string into a `cc_store::segment::Source`.
fn parse_source(source_type: &str) -> cc_store::segment::Source {
    use cc_store::segment::Source;
    if source_type == "system" {
        Source::System
    } else if source_type == "user" {
        Source::User
    } else if source_type == "assistant" {
        Source::Assistant
    } else if source_type == "retrieved" {
        Source::Retrieved { url: None }
    } else if let Some(name) = source_type.strip_prefix("tool:") {
        Source::Tool { name: name.to_string() }
    } else {
        // Default to user for unknown types
        Source::User
    }
}
