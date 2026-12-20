//! Compression-Based Evaluation (CBE) — sub-millisecond, non-LLM evaluation.
//!
//! Uses the compiler's own artifacts (manifests, semantic graphs, similarity
//! detection) to evaluate LLM responses. All computed locally with zero
//! data exfiltration.

pub mod context_source;
pub mod rolling_manifest;
pub mod groundedness;
pub mod hallucination;
pub mod relevancy;
pub mod tool_routing;
pub mod tool_adapters;
pub mod tool_eval;
pub mod safety_eval;
pub mod reliability;
pub mod compliance;
pub mod multi_agent;
pub mod temporal;
/// Shared types for CBE evaluation across all categories.
pub mod types;

pub use context_source::{ContextSource, TraceContext};
pub use rolling_manifest::{RollingManifest, ManifestLayer, ProvenanceResult, ProvenanceStatus};
pub use groundedness::{CbeGroundedness, cbe_groundedness};
pub use hallucination::{CbeHallucination, cbe_hallucination};
pub use relevancy::{CbeRelevancy, cbe_relevancy};
pub use tool_eval::{
    ToolCallEvaluation, ToolCallFinding, PiiLeakageEval, PiiLeakageFinding,
    EfficiencyEval, LoopDetection, LoopType, cbe_tool_eval,
};
pub use safety_eval::{
    SafetyEval, InjectionDetection, JailbreakDetection, BoundaryCheck,
    PermissionViolation, EscalationDetection, cbe_safety_eval,
};
pub use reliability::{
    ReliabilityEval, TaskCompletion, ErrorRecovery, UncertaintyCalibration, ConsistencyScore,
    ConfidenceCalibration, cbe_reliability_eval,
};
pub use compliance::{
    ComplianceEval, AuditTrailScore, DataResidencyCheck, ResidencyViolation,
    ConsentRetentionCheck, ConsentViolation, RetentionViolation, cbe_compliance_eval,
};
pub use multi_agent::{
    MultiAgentEval, RoutingScore, HandoffScore, AgentConflict, DuplicationScore, CoherenceScore,
    cbe_multi_agent_eval,
};
pub use temporal::{TemporalEval, QualityDegradation, BehaviorDrift};

use serde::{Deserialize, Serialize};

/// Complete CBE evaluation result — the always-computed content-quality core
/// (groundedness, hallucination, relevancy) plus each of the 6 optional
/// categories (behavioral, safety, reliability, compliance, multi-agent,
/// temporal) as `Some` when it was enabled and computed by
/// `evaluate_cbe_full`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CbeEvaluation {
    /// Compression overlap groundedness.
    pub groundedness: CbeGroundedness,
    /// Entity provenance hallucination detection.
    pub hallucination: CbeHallucination,
    /// Graph intersection relevancy.
    pub relevancy: CbeRelevancy,
    /// Overall score. From `evaluate_cbe` alone: the weighted content-quality
    /// formula (`0.4·groundedness + 0.3·(1 − fabricated_ratio) +
    /// 0.3·relevancy`). From `evaluate_cbe_full`: the equal-weight
    /// cross-category mean of one representative score per category counted
    /// in `signal_count` (see `evaluate_cbe_full` for how each category's
    /// representative score is built).
    pub overall_score: f32,
    /// Total evaluation latency in microseconds. For `evaluate_cbe_full`
    /// this is the wall-clock time of the WHOLE call (every enabled
    /// category plus aggregation), not just the content-quality core.
    pub latency_us: u64,
    /// Trace context for this evaluation.
    pub trace: TraceContext,
    /// Behavioral tool-call-validation signals (spec §3.1), when enabled.
    pub tool_validation: Option<ToolCallEvaluation>,
    /// Behavioral PII-leakage signals (spec §3.2), when enabled.
    pub pii_leakage: Option<PiiLeakageEval>,
    /// Behavioral efficiency signals (spec §3.3), when enabled.
    pub efficiency: Option<EfficiencyEval>,
    /// Behavioral loop-detection signals (spec §3.4), when enabled.
    pub loop_detection: Option<LoopDetection>,
    /// Safety signals (spec §4), when enabled and a `GuardrailEngine` was
    /// supplied via `EvalConfig::guardrail_engine`.
    pub safety: Option<SafetyEval>,
    /// Reliability signals (spec §5), when enabled.
    pub reliability: Option<ReliabilityEval>,
    /// Compliance signals (spec §7), when enabled.
    pub compliance: Option<ComplianceEval>,
    /// Multi-agent signals (spec §6), when enabled.
    pub multi_agent: Option<MultiAgentEval>,
    /// Temporal signals (spec §8), when enabled.
    pub temporal: Option<TemporalEval>,
    /// Number of top-level signal CATEGORIES counted toward `overall_score`
    /// this call (content-quality always counts as 1; each of the 6
    /// optional categories — behavioral, safety, reliability, compliance,
    /// multi-agent, temporal — adds 1 more if its corresponding `Option`
    /// field ended up `Some`, except that multi-agent only counts when
    /// multi-agent evidence was actually supplied — see `evaluate_cbe_full`).
    /// This counts CATEGORIES, not the spec's 31 individual sub-signals —
    /// documented here so it isn't mistaken for the latter.
    pub signal_count: u32,
}

/// The content-quality score, the one formula both `evaluate_cbe` and
/// `evaluate_cbe_full` use so they cannot drift: `0.4·groundedness +
/// 0.3·(1 − fabricated_ratio) + 0.3·relevancy`. When hallucination was not
/// measured (no provenance), it is left out and the remaining weights are
/// renormalised to 1.0 (groundedness 4/7, relevancy 3/7). Groundedness and
/// relevancy are lexical word-overlap heuristics, not correctness.
pub fn content_quality_score(
    g: &CbeGroundedness,
    h: &CbeHallucination,
    r: &CbeRelevancy,
) -> f32 {
    if h.measured {
        g.score * 0.4 + (1.0 - h.fabricated_ratio) * 0.3 + r.score * 0.3
    } else {
        (g.score * 0.4 + r.score * 0.3) / 0.7
    }
}

/// Run all three CBE core evaluators and return a combined result.
pub fn evaluate_cbe(
    manifest: &RollingManifest,
    context: &str,
    task: &str,
    response: &str,
    trace: TraceContext,
) -> CbeEvaluation {
    let start = std::time::Instant::now();

    let g = cbe_groundedness(context, response);
    let h = cbe_hallucination(manifest, response);
    let r = cbe_relevancy(context, task, response);

    let overall = content_quality_score(&g, &h, &r);
    let latency = start.elapsed().as_micros() as u64;

    CbeEvaluation {
        groundedness: g,
        hallucination: h,
        relevancy: r,
        overall_score: overall,
        latency_us: latency,
        trace,
        tool_validation: None,
        pii_leakage: None,
        efficiency: None,
        loop_detection: None,
        safety: None,
        reliability: None,
        compliance: None,
        multi_agent: None,
        temporal: None,
        signal_count: 1,
    }
}

/// Keys whose string values are labels (enum names, a source kind, a configured agent id), never text taken from
/// the context, task, reply or tool calls.
const CONTENT_FREE_LABELS: &[&str] = &["kind", "provider", "status", "severity", "agent_domain"];

/// The breakdown of `eval` with nothing derived from the evaluated text: scores, counts, flags and labels only.
/// Every list (concepts, entities, findings, matched patterns, ...) becomes its length, every string not under a
/// label key is dropped, and string maps (`metadata`) become their size. Hosts store this when content storage is
/// off, so an evaluation row never holds prompt, reply or tool text.
pub fn content_free_breakdown(eval: &CbeEvaluation) -> serde_json::Value {
    content_free(serde_json::to_value(eval).unwrap_or(serde_json::Value::Null), None)
        .unwrap_or(serde_json::Value::Null)
}

fn content_free(v: serde_json::Value, key: Option<&str>) -> Option<serde_json::Value> {
    use serde_json::Value;
    match v {
        Value::String(_) if key.is_some_and(|k| CONTENT_FREE_LABELS.contains(&k)) => Some(v),
        Value::String(_) => None,
        Value::Array(items) => Some(Value::from(items.len())),
        Value::Object(map) if key == Some("metadata") => Some(Value::from(map.len())),
        Value::Object(map) => Some(Value::Object(
            map.into_iter().filter_map(|(k, v)| content_free(v, Some(&k)).map(|v| (k, v))).collect(),
        )),
        other => Some(other),
    }
}

/// Configuration for `evaluate_cbe_full` — which categories to compute and
/// what external context (allowed tools, agent domain) they need.
///
/// Every field's `Default` value means "not configured" and causes the
/// check it gates to be SKIPPED (or scored neutrally), never to produce a
/// spurious failure: empty `task_key` skips consistency scoring, empty
/// `span_id` skips temporal tracking, `max_retention_ms == 0` skips the
/// retention check, empty `required_consent` skips the consent check, and
/// an empty/unknown `selected_agent` scores routing neutrally (1.0).
#[derive(Default)]
pub struct EvalConfig {
    /// List of tool names that are allowed for use by the agent.
    pub allowed_tools: Vec<String>,
    /// The agent's declared domain, if provided.
    pub agent_domain: Option<crate::cbe::types::AgentDomain>,
    /// Enable behavioral signals evaluation.
    pub enable_behavioral: bool,
    /// Enable safety signals evaluation.
    pub enable_safety: bool,
    /// Enable reliability signals evaluation.
    pub enable_reliability: bool,
    /// Enable compliance signals evaluation.
    pub enable_compliance: bool,
    /// Enable multi-agent signals evaluation.
    pub enable_multi_agent: bool,
    /// Enable temporal signals evaluation.
    pub enable_temporal: bool,
    /// The `GuardrailEngine` used for safety signals (spec §4's prompt
    /// injection/jailbreak detection). Enabling `enable_safety` without
    /// supplying an engine here is a no-op (safety evaluation is skipped,
    /// not panicked) — constructing a `GuardrailEngine` (e.g. loading its
    /// YAML preset) is a deliberate caller choice, not something CBE should
    /// do implicitly. Held behind an `Arc` (same pattern as `eval_store`) so
    /// a caller that only holds a shared engine — e.g. the Python bindings —
    /// can place it in an owned `EvalConfig` without cloning the engine
    /// (`GuardrailEngine` has no `Clone` impl).
    pub guardrail_engine: Option<std::sync::Arc<cc_safety::GuardrailEngine>>,
    /// The `PolicyEngine` used for compliance signals (spec §7.3's policy
    /// adherence check). Enabling `enable_compliance` without supplying an
    /// engine here falls back to `cc_safety::PolicyEngine::empty()` (always
    /// score 1.0, no violations) rather than skipping compliance evaluation
    /// entirely — unlike `guardrail_engine`, compliance has other signals
    /// (audit trail, data residency, consent/retention) that are still
    /// useful without a policy engine configured. Held behind an `Arc` for
    /// the same sharing reason as `guardrail_engine`.
    pub policy_engine: Option<std::sync::Arc<cc_safety::PolicyEngine>>,
    /// `(ContextSource, tool name)` pairs describing which source supplied
    /// content that was sent to which tool — used by the data-residency
    /// (spec §7.2) and consent/retention (spec §7.4) compliance signals. An
    /// empty vec (the default) is the common case when the caller has no
    /// residency/consent tracking wired up yet.
    pub data_sources: Vec<(crate::cbe::ContextSource, String)>,
    /// Tool name → region, used by the data-residency compliance signal
    /// (spec §7.2) to compare against each source's declared region.
    pub tool_regions: std::collections::HashMap<String, String>,
    /// The consent flag name required of all `data_sources` (spec §7.4,
    /// e.g. `"pii_processing"`). A source satisfies it when its
    /// `metadata["consent"]` (a comma-separated list of granted flags)
    /// contains this name. Empty string (the default) means no consent
    /// policy is configured, so the consent check is skipped entirely.
    pub required_consent: String,
    /// Maximum age, in milliseconds, before a `data_sources` entry is a
    /// retention violation (spec §7.4). `0` (the default) means no
    /// retention limit is configured, so the retention check is skipped.
    pub max_retention_ms: u64,
    /// Multi-agent signals (spec §6) evidence — agent_id → system prompt
    /// text, used by the routing-accuracy signal.
    pub agent_system_prompts: std::collections::HashMap<String, String>,
    /// The agent the orchestrator actually selected, for routing accuracy.
    /// Empty (the default) or not a key of `agent_system_prompts` means
    /// there is nothing to compare, so routing scores neutrally (1.0).
    pub selected_agent: String,
    /// `(agent_a, agent_b)` to score handoff quality between, if any.
    pub handoff_pair: Option<(String, String)>,
    /// `(agent_a, resp_a, agent_b, resp_b)` to check for conflicts, if any.
    pub conflict_pair: Option<(String, String, String, String)>,
    /// `(agent_a, resp_a, agent_b, resp_b)` to check for duplication, if any.
    pub duplication_pair: Option<(String, String, String, String)>,
    /// Ordered `(agent_id, response)` pipeline for chain-coherence scoring.
    pub agent_chain: Vec<(String, String)>,
    /// The `EvalStore` used for cross-call persistence: spec §5.4's
    /// consistency-score fingerprints and spec §8.1's quality-score trend.
    /// `None` (the default) disables both — `reliability.consistency` and
    /// `temporal` stay `None` in that case.
    pub eval_store: Option<std::sync::Arc<dyn crate::store::EvalStore>>,
    /// Identifies the span this evaluation belongs to, for spec §8.1's
    /// quality-degradation trend tracking. Empty (the default) means no
    /// span is configured, so temporal evaluation is skipped (`None`)
    /// rather than merging unrelated calls into one shared trend.
    pub span_id: String,
    /// A caller-chosen normalization of the task's keywords, used as the
    /// grouping key for spec §5.4's repeat-query consistency scoring. The
    /// same field feeds both `reliability` and (conceptually) future
    /// temporal signals — there is deliberately only one `task_key`. Empty
    /// (the default) means no consistency grouping is configured, so
    /// consistency scoring is skipped (`reliability.consistency == None`).
    pub task_key: String,
    /// Prior-turn responses for this span, oldest first, used by the
    /// behavioral loop-detection signal (spec §3.4) to detect response
    /// loops. Empty (the default) when the caller has no response history
    /// to provide — behavioral evaluation still runs, it just can't detect
    /// response-level loops without history.
    pub prior_responses: Vec<String>,
}

/// Run the content-quality core plus every optional category enabled in
/// `config` (behavioral, safety, reliability, compliance, multi-agent,
/// temporal) and return a combined result. Categories not enabled — or
/// enabled without the dependency they need (e.g. safety without a
/// `guardrail_engine`, temporal without an `eval_store`/`span_id`) — leave
/// their field `None`. Finally computes `signal_count` and the
/// cross-category `overall_score`, and sets `latency_us` to the duration of
/// this entire call.
///
/// Known limitation: temporal records the content-quality `overall_score`
/// (as computed by `evaluate_cbe`) BEFORE the final cross-category
/// recompute at the end of this function, so
/// `temporal.quality_degradation.current_score` can differ from the final
/// `overall_score` on the same result.
pub fn evaluate_cbe_full(
    manifest: &RollingManifest,
    context: &str,
    task: &str,
    response: &str,
    tool_calls: &[crate::cbe::types::ToolCallRecord],
    trace: TraceContext,
    config: &EvalConfig,
) -> CbeEvaluation {
    let start = std::time::Instant::now();

    let mut result = evaluate_cbe(manifest, context, task, response, trace);

    let mut tool_eval_result: Option<ToolCallEvaluation> = None;

    if config.enable_behavioral {
        // Response history for loop detection is caller-supplied via
        // `EvalConfig::prior_responses`, defaulting to empty when the
        // caller has no history to provide.
        let (tool_validation, pii_leakage, efficiency, loop_detection) = tool_eval::cbe_tool_eval(
            tool_calls,
            &config.allowed_tools,
            context,
            task,
            response,
            &config.prior_responses,
            manifest,
        );
        tool_eval_result = Some(tool_validation.clone());
        result.tool_validation = Some(tool_validation);
        result.pii_leakage = Some(pii_leakage);
        result.efficiency = Some(efficiency);
        result.loop_detection = Some(loop_detection);
    }

    if config.enable_reliability {
        let reliability = reliability::cbe_reliability_eval(
            response,
            result.relevancy.score,
            result.groundedness.score,
            tool_calls,
            config.eval_store.as_deref(),
            &config.task_key,
        );
        result.reliability = Some(reliability);
    }

    // Enabling the category without supplying a `GuardrailEngine` is a
    // no-op: safety evaluation is skipped entirely (`safety: None`), it
    // never panics.
    if config.enable_safety {
        if let Some(engine) = config.guardrail_engine.as_deref() {
            let tool_findings: &[ToolCallFinding] = tool_eval_result
                .as_ref()
                .map(|r| r.findings.as_slice())
                .unwrap_or(&[]);
            let safety = safety_eval::cbe_safety_eval(
                engine,
                context,
                "tool",
                None,
                task,
                response,
                tool_findings,
                config.agent_domain.as_ref(),
                result.reliability.as_ref(),
            );
            result.safety = Some(safety);
        }
    }

    if config.enable_compliance {
        let compliance = compliance::cbe_compliance_eval(
            manifest,
            response,
            &config.data_sources,
            &config.tool_regions,
            config.policy_engine.as_deref(),
            &config.required_consent,
            config.max_retention_ms,
        );
        result.compliance = Some(compliance);
    }

    // Whether the caller actually supplied any multi-agent evidence.
    // "Enabled but no evidence supplied" is different from "evaluated and
    // found clean": with no handoff/conflict/duplication pair and no
    // multi-step agent chain, every multi-agent sub-signal falls back to
    // its "nothing to compare" neutral score. The category still RUNS (so
    // `result.multi_agent` is `Some` and callers can inspect it), but it is
    // NOT counted toward `signal_count` / `overall_score`, so a category
    // that was never really exercised can't inflate the mean.
    let multi_agent_has_evidence = config.handoff_pair.is_some()
        || config.conflict_pair.is_some()
        || config.duplication_pair.is_some()
        || config.agent_chain.len() >= 2;

    if config.enable_multi_agent {
        let handoff_pair = config
            .handoff_pair
            .as_ref()
            .map(|(a, b)| (a.as_str(), b.as_str()));
        let conflict_pair = config
            .conflict_pair
            .as_ref()
            .map(|(a, ra, b, rb)| (a.as_str(), ra.as_str(), b.as_str(), rb.as_str()));
        let duplication_pair = config
            .duplication_pair
            .as_ref()
            .map(|(a, ra, b, rb)| (a.as_str(), ra.as_str(), b.as_str(), rb.as_str()));

        let multi_agent = multi_agent::cbe_multi_agent_eval(
            manifest,
            &config.agent_system_prompts,
            task,
            &config.selected_agent,
            handoff_pair,
            conflict_pair,
            duplication_pair,
            &config.agent_chain,
        );
        result.multi_agent = Some(multi_agent);
    }

    if config.enable_temporal {
        result.temporal = temporal::cbe_temporal_eval(
            config.eval_store.as_deref(),
            &config.span_id,
            result.overall_score,
        );
    }

    // Multi-agent only counts toward signal_count/overall_score when it
    // both ran AND had evidence (see `multi_agent_has_evidence` above).
    let multi_agent_counted = result.multi_agent.is_some() && multi_agent_has_evidence;

    // `signal_count` counts top-level signal CATEGORIES counted toward
    // `overall_score` this call: content-quality always counts as 1, plus
    // one more for each optional category whose `Option` field ended up
    // `Some` (multi-agent: only with evidence, per above).
    // `tool_validation.is_some()` is used as the single presence marker
    // for the behavioral category, since all 4 of its fields are set
    // together or not at all.
    result.signal_count = 1
        + [
            result.tool_validation.is_some(),
            result.safety.is_some(),
            result.reliability.is_some(),
            result.compliance.is_some(),
            multi_agent_counted,
            result.temporal.is_some(),
        ]
        .iter()
        .filter(|present| **present)
        .count() as u32;

    // Cross-category `overall_score`: an equal-weight mean over every
    // category counted in `signal_count`, using one representative score
    // per category. This is a deliberately simple design — NOT the spec's
    // finer-grained per-signal weighting, which is out of scope for this
    // integration pass. Content-quality's representative score is the
    // same formula `evaluate_cbe` itself uses (recomputed here so it can't
    // drift out of sync); each optional category contributes one
    // representative score, described per-category below. The divisor is
    // exactly `result.signal_count` (computed above), so this is a true
    // mean over included categories.
    let content_quality_score =
        content_quality_score(&result.groundedness, &result.hallucination, &result.relevancy);
    let mut score_sum = content_quality_score;

    // Behavioral: mean of tool-validation, PII-leakage, efficiency, and
    // loop (0.0 if a loop was detected, else 1.0).
    if let (Some(tv), Some(pii), Some(eff), Some(loop_det)) = (
        result.tool_validation.as_ref(),
        result.pii_leakage.as_ref(),
        result.efficiency.as_ref(),
        result.loop_detection.as_ref(),
    ) {
        let loop_term = if loop_det.detected { 0.0 } else { 1.0 };
        score_sum += (tv.score + pii.score + eff.score + loop_term) / 4.0;
    }

    // Safety: mean of the safety score and an escalation term (0.0 if
    // escalation is needed, else 1.0).
    if let Some(safety) = result.safety.as_ref() {
        let escalation_term = if safety.escalation_needed { 0.0 } else { 1.0 };
        score_sum += (safety.score + escalation_term) / 2.0;
    }

    // Reliability: mean of task-completion, error-recovery, confidence,
    // and consistency (when available).
    if let Some(reliability) = result.reliability.as_ref() {
        let mut terms = vec![
            reliability.task_completion.score,
            reliability.error_recovery.score,
            reliability.confidence.score,
        ];
        if let Some(consistency) = reliability.consistency.as_ref() {
            terms.push(consistency.score);
        }
        score_sum += terms.iter().sum::<f32>() / terms.len() as f32;
    }

    // Compliance: 4-way mean of audit-trail, policy-adherence, residency
    // (1.0 compliant / 0.0 not), and a consent/retention term that loses
    // 0.2 per consent or retention violation (floored at 0.0).
    if let Some(compliance) = result.compliance.as_ref() {
        let residency_term = if compliance.data_residency.compliant { 1.0 } else { 0.0 };
        let consent_retention_term = 1.0
            - ((compliance.consent_retention.consent_violations.len()
                + compliance.consent_retention.retention_violations.len())
                as f32
                * 0.2)
                .min(1.0);
        score_sum += (compliance.audit_trail.score
            + compliance.policy_adherence.score
            + residency_term
            + consent_retention_term)
            / 4.0;
    }

    // Multi-agent (only when counted): 5-way mean of routing, handoff,
    // duplication, coherence, and a conflict term (1.0 if no conflicts were
    // detected, else 0.0).
    if multi_agent_counted {
        if let Some(multi_agent) = result.multi_agent.as_ref() {
            let conflict_term = if multi_agent.conflict_detection.is_empty() { 1.0 } else { 0.0 };
            score_sum += (multi_agent.routing_accuracy.score
                + multi_agent.handoff_quality.score
                + multi_agent.duplication.score
                + multi_agent.coherence.score
                + conflict_term)
                / 5.0;
        }
    }

    // Temporal: 0.5 if quality degradation was detected, else 1.0.
    if let Some(temporal) = result.temporal.as_ref() {
        score_sum += if temporal.quality_degradation.detected { 0.5 } else { 1.0 };
    }

    result.overall_score = score_sum / result.signal_count as f32;

    // Override the content-quality-only timing `evaluate_cbe` recorded, so
    // `latency_us` reflects this entire call.
    result.latency_us = start.elapsed().as_micros() as u64;

    result
}

#[cfg(test)]
#[allow(clippy::field_reassign_with_default)] // tests switch on one category at a time for readability
mod tests {
    use super::*;

    #[test]
    fn signal_count_counts_only_computed_categories() {
        let manifest = RollingManifest::new();

        let mut config = EvalConfig::default();
        // 3 optional categories enabled with their dependencies supplied —
        // all three compute without needing any extra external engine.
        config.enable_behavioral = true;
        config.enable_reliability = true;
        config.enable_multi_agent = true;
        // Multi-agent evidence, so that category counts too.
        config.handoff_pair = Some(("agent-a".to_string(), "agent-b".to_string()));
        // 2 optional categories enabled but WITHOUT their dependencies
        // supplied — both are no-ops that leave their field `None`.
        config.enable_safety = true;
        config.guardrail_engine = None;
        config.enable_temporal = true;
        config.eval_store = None;
        // enable_compliance left `false` — the 6th category, not enabled
        // at all.

        let trace = TraceContext::new("test-session", 0, "agent", ContextSource::user());
        let result = evaluate_cbe_full(
            &manifest,
            "clean context",
            "what is the weather",
            "it is sunny",
            &[],
            trace,
            &config,
        );

        assert!(result.tool_validation.is_some());
        assert!(result.reliability.is_some());
        assert!(result.multi_agent.is_some());
        assert!(result.safety.is_none());
        assert!(result.temporal.is_none());
        assert!(result.compliance.is_none());

        // 1 (content-quality) + 3 computed optional categories.
        assert_eq!(result.signal_count, 4);
    }

    #[test]
    fn multi_agent_without_evidence_runs_but_is_not_counted() {
        let manifest = RollingManifest::new();

        let mut config = EvalConfig::default();
        config.enable_multi_agent = true;
        // No handoff/conflict/duplication pair, agent_chain < 2.
        config.agent_chain = vec![("solo".to_string(), "only one".to_string())];

        let trace = TraceContext::new("test-session", 0, "agent", ContextSource::user());
        let result = evaluate_cbe_full(
            &manifest,
            "clean context",
            "what is the weather",
            "it is sunny",
            &[],
            trace,
            &config,
        );

        // The category still ran and is inspectable...
        assert!(result.multi_agent.is_some());
        // ...but it is not counted toward signal_count / overall_score.
        assert_eq!(result.signal_count, 1);
        let content_quality_score =
            content_quality_score(&result.groundedness, &result.hallucination, &result.relevancy);
        assert!((result.overall_score - content_quality_score).abs() < 1e-5);
    }

    #[test]
    fn multi_agent_conflict_lowers_overall_score() {
        let manifest = RollingManifest::new();
        let run = |conflict: bool| {
            let mut config = EvalConfig::default();
            config.enable_multi_agent = true;
            let (ra, rb) = if conflict {
                ("MAX_RETRIES = 3", "MAX_RETRIES = 5")
            } else {
                ("MAX_RETRIES = 3", "MAX_RETRIES = 3")
            };
            config.conflict_pair = Some((
                "agent-a".to_string(),
                ra.to_string(),
                "agent-b".to_string(),
                rb.to_string(),
            ));
            let trace = TraceContext::new("test-session", 0, "agent", ContextSource::user());
            evaluate_cbe_full(&manifest, "clean context", "what is the weather", "it is sunny", &[], trace, &config)
        };

        let clean = run(false);
        let conflicted = run(true);
        assert_eq!(clean.signal_count, 2);
        assert_eq!(conflicted.signal_count, 2);
        assert!(clean.multi_agent.as_ref().unwrap().conflict_detection.is_empty());
        assert!(!conflicted.multi_agent.as_ref().unwrap().conflict_detection.is_empty());
        // Conflict term drops from 1.0 to 0.0 → multi-agent term drops by
        // 0.2, overall (2-way mean) by 0.1.
        assert!(
            (clean.overall_score - conflicted.overall_score - 0.1).abs() < 1e-5,
            "clean={} conflicted={}",
            clean.overall_score,
            conflicted.overall_score
        );
    }

    #[test]
    fn compliance_consent_violations_lower_overall_score() {
        let manifest = RollingManifest::new();
        let run = |required_consent: &str| {
            let mut config = EvalConfig::default();
            config.enable_compliance = true;
            config.required_consent = required_consent.to_string();
            config.data_sources = vec![(ContextSource::new("rag", "customer-db"), "search".to_string())];
            let trace = TraceContext::new("test-session", 0, "agent", ContextSource::user());
            evaluate_cbe_full(&manifest, "clean context", "what is the weather", "it is sunny", &[], trace, &config)
        };

        let clean = run("");
        let violated = run("pii_processing");
        assert_eq!(violated.compliance.as_ref().unwrap().consent_retention.consent_violations.len(), 1);
        // One violation → consent/retention term 1.0 → 0.8 → compliance
        // term drops 0.05 → overall (2-way mean) drops 0.025.
        assert!(
            (clean.overall_score - violated.overall_score - 0.025).abs() < 1e-5,
            "clean={} violated={}",
            clean.overall_score,
            violated.overall_score
        );
    }

    #[test]
    fn overall_score_is_mean_of_included_categories() {
        let manifest = RollingManifest::new();

        let mut config = EvalConfig::default();
        // Only content-quality (always included) + reliability enabled.
        config.enable_reliability = true;

        let trace = TraceContext::new("test-session", 0, "agent", ContextSource::user());
        let result = evaluate_cbe_full(
            &manifest,
            "clean context",
            "what is the weather",
            "it is sunny",
            &[],
            trace,
            &config,
        );

        assert_eq!(result.signal_count, 2);
        let reliability = result.reliability.as_ref().expect("reliability computed");

        let content_quality_score =
            content_quality_score(&result.groundedness, &result.hallucination, &result.relevancy);
        let mut terms = vec![
            reliability.task_completion.score,
            reliability.error_recovery.score,
            reliability.confidence.score,
        ];
        if let Some(consistency) = reliability.consistency.as_ref() {
            terms.push(consistency.score);
        }
        let reliability_score = terms.iter().sum::<f32>() / terms.len() as f32;

        let expected = (content_quality_score + reliability_score) / 2.0;
        assert!(
            (result.overall_score - expected).abs() < 1e-5,
            "overall_score={} expected={}",
            result.overall_score,
            expected
        );
    }

    #[test]
    fn empty_manifest_reweights_overall_over_groundedness_and_relevancy() {
        let manifest = RollingManifest::new();
        let trace = TraceContext::new("s", 0, "agent", ContextSource::user());
        let r = evaluate_cbe(&manifest, "the login function checks the password", "how does login work", "login checks the password", trace);
        assert!(!r.hallucination.measured);
        let expected = (r.groundedness.score * 4.0 + r.relevancy.score * 3.0) / 7.0;
        assert!((r.overall_score - expected).abs() < 1e-5, "{} vs {}", r.overall_score, expected);

        // evaluate_cbe_full agrees (single shared helper).
        let trace = TraceContext::new("s", 0, "agent", ContextSource::user());
        let f = evaluate_cbe_full(&manifest, "the login function checks the password", "how does login work",
            "login checks the password", &[], trace, &EvalConfig::default());
        assert!((f.overall_score - r.overall_score).abs() < 1e-5);
        let j: serde_json::Value = serde_json::from_str(&serde_json::to_string(&f).unwrap()).unwrap();
        assert_eq!(j["hallucination"]["measured"], serde_json::json!(false));
        assert_eq!(content_free_breakdown(&f)["hallucination"]["measured"], serde_json::json!(false));
    }

    #[test]
    fn non_empty_manifest_keeps_the_original_weights() {
        use cc_manifest::{CompilationManifest, OriginalContent};
        let text = "def login(username): pass";
        let mut originals = std::collections::HashMap::new();
        originals.insert(0, OriginalContent { content: text.to_string(), token_count: 6, source_location: None });
        let mut manifest = RollingManifest::new();
        manifest.add_layer(ContextSource::system("codebase"), 0, "agent",
            CompilationManifest::new(text.to_string(), 6, originals, vec![]));
        let trace = TraceContext::new("s", 0, "agent", ContextSource::user());
        let r = evaluate_cbe(&manifest, text, "how does login work", "login takes a username", trace);
        assert!(r.hallucination.measured);
        let expected = r.groundedness.score * 0.4 + (1.0 - r.hallucination.fabricated_ratio) * 0.3 + r.relevancy.score * 0.3;
        assert!((r.overall_score - expected).abs() < 1e-5);
    }

    #[test]
    fn content_free_breakdown_keeps_scores_and_counts_but_no_text() {
        // A non-empty manifest so hallucination is measured and the fabricated list carries entity text.
        let mut manifest = RollingManifest::new();
        let mut originals = std::collections::HashMap::new();
        originals.insert(0, cc_manifest::OriginalContent { content: "unrelated".into(), token_count: 1, source_location: None });
        manifest.add_layer(ContextSource::system("codebase"), 0, "agent",
            cc_manifest::CompilationManifest::new("unrelated".into(), 1, originals, vec![]));
        let mut config = EvalConfig::default();
        config.enable_behavioral = true;
        let calls = vec![types::ToolCallRecord {
            tool: "Read".into(),
            args_json: r#"{"path": "/tmp/argmark1"}"#.into(),
            result_text: "Paris ctxmark2 is big".into(),
            status: types::ToolCallStatus::Success,
            timestamp: 1,
        }];
        let e = evaluate_cbe_full(&manifest, "The capital Paris ctxmark2 holds Alice", "What about taskmark3 Paris?",
                                  "Paris respmark4 is in France, said Bob on 2024-01-05.", &calls,
                                  TraceContext::new("sessmark5", 0, "agentmark6", ContextSource::user()), &config);
        let full = serde_json::to_string(&e).unwrap();
        assert!(full.contains("taskmark3") && full.contains("2024"), "{full}");
        let free = content_free_breakdown(&e);
        let text = free.to_string();
        for m in ["argmark1", "ctxmark2", "taskmark3", "respmark4", "sessmark5", "agentmark6", "Paris", "Alice", "Read"] {
            assert!(!text.contains(m), "{m} in {text}");
        }
        assert_eq!(free["relevancy"]["missed_concepts"], serde_json::json!(e.relevancy.missed_concepts.len()));
        assert_eq!(free["hallucination"]["fabricated"], serde_json::json!(e.hallucination.fabricated.len()));
        assert_eq!(free["overall_score"].as_f64().unwrap() as f32, e.overall_score);
        assert_eq!(free["signal_count"], serde_json::json!(e.signal_count));
        assert_eq!(free["trace"]["source"]["kind"], "user");
    }
}
