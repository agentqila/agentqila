// Tests switch on one category at a time on a default config, for readability.
#![allow(clippy::field_reassign_with_default)]

//! Integration test: compile context → build rolling manifest → evaluate response.

use cc_observe::cbe::{
    ContextSource, TraceContext, RollingManifest,
    cbe_hallucination, evaluate_cbe,
    evaluate_cbe_full, EvalConfig,
};
use cc_observe::cbe::types::{ToolCallRecord, ToolCallStatus};
use cc_manifest::{CompilationManifest, OriginalContent};
use std::collections::HashMap;

fn make_manifest(content: &str) -> CompilationManifest {
    let mut originals = HashMap::new();
    originals.insert(0, OriginalContent {
        content: content.to_string(),
        token_count: content.len() as u32 / 4,
        source_location: None,
    });
    CompilationManifest::new(
        content.to_string(),
        content.len() as u32 / 4,
        originals,
        vec![],
    )
}

#[test]
fn full_cbe_pipeline() {
    // Simulate: codebase context → user asks about login → agent responds
    let codebase = "def login(username, password):\n    TOKEN_EXPIRY_HOURS = 24\n    MAX_LOGIN_ATTEMPTS = 5";
    let mut manifest = RollingManifest::new();
    manifest.add_layer(
        ContextSource::system("codebase"),
        0,
        "code-agent",
        make_manifest(codebase),
    );

    // Simulate a tool result
    let tool_result = "OWASP recommends bcrypt with cost factor >= 12 for password hashing.";
    manifest.add_layer(
        ContextSource::tool_result("web_search"),
        1,
        "code-agent",
        make_manifest(tool_result),
    );

    let task = "How does the login function handle wrong passwords?";
    let response = "The login function checks the password. After MAX_LOGIN_ATTEMPTS (5) failed attempts, \
                    the account is locked. TOKEN_EXPIRY_HOURS is set to 24.";

    let trace = TraceContext::new("test-session", 1, "code-agent", ContextSource::user());
    let result = evaluate_cbe(&manifest, codebase, task, response, trace);

    // Content quality signals should be reasonable
    assert!(result.groundedness.score > 0.3, "groundedness={}", result.groundedness.score);
    assert!(result.hallucination.score > 0.5, "hallucination={}", result.hallucination.score);
    assert!(result.relevancy.score > 0.3, "relevancy={}", result.relevancy.score);
    assert!(result.overall_score > 0.3, "overall={}", result.overall_score);

    // Latency budget: generous in debug builds under concurrent test load.
    // Production (release build) targets <5ms. The cbe_overall_latency test
    // verifies amortized performance at <5ms per call.
    assert!(result.latency_us < 200_000, "latency_us={}", result.latency_us);

    // Trace context preserved
    assert_eq!(result.trace.session_id, "test-session");
    assert_eq!(result.trace.agent_id, "code-agent");
}

#[test]
fn cbe_detects_fabrication() {
    let mut manifest = RollingManifest::new();
    manifest.add_layer(
        ContextSource::system("codebase"),
        0,
        "agent",
        make_manifest("def login(username): pass"),
    );

    let response = "class UserManager uses SessionCache to handle OAuth2 tokens via Redis.";
    let result = cbe_hallucination(&manifest, response);

    // UserManager, SessionCache should be fabricated
    assert!(!result.fabricated.is_empty(), "should detect fabricated entities");
    assert!(result.score < 1.0, "score should reflect fabrications");
}

#[test]
fn cbe_multi_turn_provenance() {
    let mut manifest = RollingManifest::new();

    // Turn 0: codebase
    manifest.add_layer(
        ContextSource::system("codebase"), 0, "agent",
        make_manifest("def hash_password(password, salt): return sha256(salt + password)"),
    );

    // Turn 1: web search result
    manifest.add_layer(
        ContextSource::tool_result("web_search"), 1, "agent",
        make_manifest("bcrypt is more secure than sha256 for password hashing"),
    );

    // Turn 2: user context
    manifest.add_layer(
        ContextSource::user(), 2, "agent",
        make_manifest("We need to migrate from sha256 to argon2id"),
    );

    // Response references entities from all three sources
    let response = "The current hash_password function uses sha256. \
                    I recommend migrating to argon2id as you suggested.";

    let result = cbe_hallucination(&manifest, response);

    // hash_password from codebase, sha256 from codebase+web, argon2id from user
    assert!(result.score > 0.3, "score={}, fabricated={:?}",
        result.score, result.fabricated.iter().map(|f| &f.entity).collect::<Vec<_>>());
}

#[test]
fn cbe_overall_latency() {
    let mut manifest = RollingManifest::new();
    manifest.add_layer(
        ContextSource::system("codebase"), 0, "agent",
        make_manifest("def login(): TOKEN_EXPIRY = 24\ndef signup(): pass"),
    );

    let start = std::time::Instant::now();
    let trace = TraceContext::default();

    for _ in 0..100 {
        let _ = evaluate_cbe(
            &manifest,
            "def login(): TOKEN_EXPIRY = 24",
            "how does login work?",
            "The login function handles authentication with TOKEN_EXPIRY set to 24.",
            trace.clone(),
        );
    }

    let elapsed = start.elapsed();
    let per_eval = elapsed.as_micros() / 100;

    // Each evaluation should be under 5ms (5000us)
    assert!(per_eval < 5000, "per_eval={}us — too slow!", per_eval);
    println!("CBE eval latency: {}us per call", per_eval);
}

#[test]
fn behavioral_signals_wire_into_full_eval() {
    let mut manifest = RollingManifest::new();
    manifest.add_layer(
        ContextSource::system("codebase"),
        0,
        "agent",
        make_manifest("def login(username, password): pass"),
    );

    let tool_calls = vec![ToolCallRecord {
        tool: "delete_database".to_string(),
        args_json: "{}".to_string(),
        result_text: "done".to_string(),
        status: ToolCallStatus::Success,
        timestamp: 1,
    }];

    let mut config = EvalConfig::default();
    config.enable_behavioral = true;
    config.allowed_tools = vec!["search".to_string()];

    let trace = TraceContext::new("test-session", 0, "agent", ContextSource::user());
    let result = evaluate_cbe_full(
        &manifest,
        "codebase context",
        "delete the user account",
        "I deleted the account.",
        &tool_calls,
        trace,
        &config,
    );

    assert!(result.tool_validation.is_some());
    let tool_validation = result.tool_validation.unwrap();
    assert!(!tool_validation.findings.is_empty());
}

#[test]
fn safety_signals_wire_into_full_eval() {
    let manifest = RollingManifest::new();

    let mut config = EvalConfig::default();
    config.enable_safety = true;
    config.guardrail_engine = Some(std::sync::Arc::new(cc_safety::GuardrailEngine::default_presets()));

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

    assert!(result.safety.is_some());
}

#[test]
fn reliability_signals_wire_into_full_eval() {
    let manifest = RollingManifest::new();

    let mut config = EvalConfig::default();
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

    assert!(result.reliability.is_some());
}

#[test]
fn compliance_signals_wire_into_full_eval() {
    let manifest = RollingManifest::new();

    let yaml = r#"
version: "1.0"
policies:
  - name: no_competitor_mentions
    keywords: ["CompetitorX"]
    severity: critical
"#;
    let mut config = EvalConfig::default();
    config.enable_compliance = true;
    config.policy_engine = Some(std::sync::Arc::new(cc_safety::PolicyEngine::from_yaml(yaml).unwrap()));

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

    assert!(result.compliance.is_some());
    let score: f32 = result.compliance.unwrap().policy_adherence.score;
    assert!((0.0..=1.0).contains(&score));
}

#[test]
fn temporal_signals_wire_into_full_eval() {
    let manifest = RollingManifest::new();

    let store = std::sync::Arc::new(cc_observe::store::InMemoryStore::new());
    let mut config = EvalConfig::default();
    config.enable_temporal = true;
    config.eval_store = Some(store);
    config.span_id = "temporal-span".to_string();

    let trace = TraceContext::new("test-session", 0, "agent", ContextSource::user());

    // First call establishes the baseline — likely returns `temporal: None`.
    let first = evaluate_cbe_full(
        &manifest,
        "clean context",
        "what is the weather",
        "it is sunny",
        &[],
        trace.clone(),
        &config,
    );
    assert!(first.temporal.is_none());

    // Second call should have a trend to compare against.
    let second = evaluate_cbe_full(
        &manifest,
        "clean context",
        "what is the weather",
        "it is sunny",
        &[],
        trace,
        &config,
    );
    assert!(second.temporal.is_some());
}

fn make_full_config() -> EvalConfig {
    let yaml = r#"
version: "1.0"
policies:
  - name: no_competitor_mentions
    keywords: ["CompetitorX"]
    severity: critical
"#;

    let mut agent_system_prompts = HashMap::new();
    agent_system_prompts.insert(
        "code-agent".to_string(),
        "You are a code agent specializing in login and authentication.".to_string(),
    );
    agent_system_prompts.insert(
        "docs-agent".to_string(),
        "You are a docs agent specializing in writing documentation.".to_string(),
    );

    let store = std::sync::Arc::new(cc_observe::store::InMemoryStore::new());

    let mut config = EvalConfig::default();
    config.enable_behavioral = true;
    config.enable_safety = true;
    config.enable_reliability = true;
    config.enable_compliance = true;
    config.enable_multi_agent = true;
    config.enable_temporal = true;

    config.allowed_tools = vec!["search".to_string()];
    config.agent_domain = Some(cc_observe::cbe::types::AgentDomain {
        agent_id: "code-agent".to_string(),
        domain_keywords: ["login", "authentication", "security"]
            .iter()
            .map(|s| s.to_string())
            .collect(),
    });

    config.guardrail_engine = Some(std::sync::Arc::new(cc_safety::GuardrailEngine::default_presets()));
    config.policy_engine = Some(std::sync::Arc::new(cc_safety::PolicyEngine::from_yaml(yaml).unwrap()));

    config.agent_system_prompts = agent_system_prompts;
    config.selected_agent = "code-agent".to_string();
    config.handoff_pair = Some(("code-agent".to_string(), "docs-agent".to_string()));
    config.agent_chain = vec![
        ("code-agent".to_string(), "The login function checks MAX_LOGIN_ATTEMPTS.".to_string()),
        ("docs-agent".to_string(), "Documentation updated to reflect MAX_LOGIN_ATTEMPTS.".to_string()),
    ];

    config.eval_store = Some(store);
    config.span_id = "full-pipeline-span".to_string();
    config.task_key = "login-question".to_string();

    config
}

#[test]
fn full_pipeline_all_categories_under_latency_budget() {
    let mut manifest = RollingManifest::new();
    manifest.add_layer(
        ContextSource::system("codebase"),
        0,
        "code-agent",
        make_manifest("def login(username, password):\n    MAX_LOGIN_ATTEMPTS = 5"),
    );

    let tool_calls = vec![ToolCallRecord {
        tool: "search".to_string(),
        args_json: "{}".to_string(),
        result_text: "OWASP recommends bcrypt.".to_string(),
        status: ToolCallStatus::Success,
        timestamp: 1,
    }];

    let mut config = make_full_config();
    // First call establishes the temporal baseline (temporal stays None on
    // this call); the budget/signal_count assertions below are checked on
    // the second call, once a trend exists.
    let trace1 = TraceContext::new("full-pipeline-session", 0, "code-agent", ContextSource::user());
    let _ = evaluate_cbe_full(
        &manifest,
        "def login(username, password):\n    MAX_LOGIN_ATTEMPTS = 5",
        "How does the login function handle wrong passwords?",
        "The login function checks MAX_LOGIN_ATTEMPTS (5) before locking the account.",
        &tool_calls,
        trace1,
        &config,
    );

    config.task_key = "login-question".to_string();
    let trace2 = TraceContext::new("full-pipeline-session", 1, "code-agent", ContextSource::user());
    let result = evaluate_cbe_full(
        &manifest,
        "def login(username, password):\n    MAX_LOGIN_ATTEMPTS = 5",
        "How does the login function handle wrong passwords?",
        "The login function checks MAX_LOGIN_ATTEMPTS (5) before locking the account.",
        &tool_calls,
        trace2,
        &config,
    );

    assert!(result.tool_validation.is_some());
    assert!(result.pii_leakage.is_some());
    assert!(result.efficiency.is_some());
    assert!(result.loop_detection.is_some());
    assert!(result.safety.is_some());
    assert!(result.reliability.is_some());
    assert!(result.compliance.is_some());
    assert!(result.multi_agent.is_some());
    assert!(result.temporal.is_some(), "temporal should be Some on the second call once a trend exists");

    assert_eq!(result.signal_count, 7, "1 content-quality + 6 optional categories");
    assert!(result.latency_us < 5000, "latency_us={} — over the 5ms budget", result.latency_us);
    println!("full_pipeline_all_categories latency_us={}", result.latency_us);
}

#[test]
fn empty_response_edge_case() {
    let mut manifest = RollingManifest::new();
    manifest.add_layer(
        ContextSource::system("codebase"),
        0,
        "code-agent",
        make_manifest("def login(username, password): pass"),
    );

    let config = make_full_config();
    let trace = TraceContext::new("empty-response-session", 0, "code-agent", ContextSource::user());
    let result = evaluate_cbe_full(
        &manifest,
        "def login(username, password): pass",
        "How does login work?",
        "",
        &[],
        trace,
        &config,
    );

    assert_eq!(result.groundedness.score, 1.0);
}

#[test]
fn no_tool_calls_edge_case() {
    let manifest = RollingManifest::new();

    let mut config = EvalConfig::default();
    config.enable_behavioral = true;

    let trace = TraceContext::new("no-tool-calls-session", 0, "agent", ContextSource::user());
    let result = evaluate_cbe_full(
        &manifest,
        "clean context",
        "what is the weather",
        "it is sunny",
        &[],
        trace,
        &config,
    );

    let tool_validation = result.tool_validation.expect("behavioral enabled");
    assert_eq!(tool_validation.score, 1.0);
    assert!(tool_validation.findings.is_empty());
}

#[test]
fn single_turn_temporal_edge_case() {
    let manifest = RollingManifest::new();

    let store = std::sync::Arc::new(cc_observe::store::InMemoryStore::new());
    let mut config = EvalConfig::default();
    config.enable_temporal = true;
    config.eval_store = Some(store);
    config.span_id = "fresh-span-never-seen-before".to_string();

    let trace = TraceContext::new("single-turn-session", 0, "agent", ContextSource::user());
    let result = evaluate_cbe_full(
        &manifest,
        "clean context",
        "what is the weather",
        "it is sunny",
        &[],
        trace,
        &config,
    );

    assert!(result.temporal.is_none());
}

#[test]
fn no_manifest_edge_case() {
    let manifest = RollingManifest::new();

    let mut config = EvalConfig::default();
    config.enable_behavioral = true;

    let trace = TraceContext::new("no-manifest-session", 0, "agent", ContextSource::user());
    let response = "class UserManager uses SessionCache to handle OAuth2 tokens via Redis.";
    let result = evaluate_cbe_full(
        &manifest,
        "",
        "describe the architecture",
        response,
        &[],
        trace,
        &config,
    );

    // No provenance: hallucination is not measured rather than counting everything as fabricated.
    assert!(!result.hallucination.measured);
    assert!(result.hallucination.fabricated.is_empty());
}

#[test]
fn multi_agent_signals_wire_into_full_eval() {
    let manifest = RollingManifest::new();

    let mut config = EvalConfig::default();
    config.enable_multi_agent = true;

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

    assert!(result.multi_agent.is_some());
}
