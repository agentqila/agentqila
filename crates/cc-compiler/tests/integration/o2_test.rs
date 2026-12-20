use cc_compiler::ContextCompiler;
use cc_types::{CompilerConfig, OptLevel};

#[test]
fn o2_compresses_more_than_o1() {
    let input: String = (0..20)
        .map(|i| format!("def func_{i}(x):\n    result = x + {i}\n    return result\n\n"))
        .collect();

    let o1 = CompilerConfig {
        level: OptLevel::O1,
        ..Default::default()
    };
    let o2 = CompilerConfig {
        level: OptLevel::O2,
        ..Default::default()
    };

    let result_o1 = ContextCompiler::new(o1, 100_000).compile(&input).unwrap();
    let result_o2 = ContextCompiler::new(o2, 100_000).compile(&input).unwrap();

    assert!(
        result_o2.stats.output_tokens <= result_o1.stats.output_tokens,
        "O2={} should be <= O1={}",
        result_o2.stats.output_tokens,
        result_o1.stats.output_tokens
    );
}

#[test]
fn o2_runs_near_dedup_and_relevance_passes() {
    let config = CompilerConfig {
        level: OptLevel::O2,
        ..Default::default()
    };
    let compiler = ContextCompiler::new(config, 100_000);
    let input = "def foo():\n    pass\n";
    let result = compiler.compile(input).unwrap();
    assert!(result.stats.passes_run.contains(&"near_dedup".to_string()));
    assert!(result
        .stats
        .passes_run
        .contains(&"relevance_scorer".to_string()));
    assert!(result.output.to_text().contains("pass")); // Destructive summaries roll back by default.
}

#[test]
fn o2_with_task_improves_relevance() {
    let input =
        "def login(user): validate(user)\n\ndef calculate_tax(amount): return amount * 0.1\n";
    let config = CompilerConfig {
        level: OptLevel::O2,
        ..Default::default()
    };
    let compiler = ContextCompiler::new(config, 100_000);

    let result = compiler
        .compile_with_task(input, Some("login authentication"))
        .unwrap();
    let text = result.output.to_text();
    // Login should survive, tax might be summarized
    assert!(text.contains("login") || text.contains("validate"));
}

#[test]
fn o2_respects_budget() {
    let config = CompilerConfig {
        level: OptLevel::O2,
        ..Default::default()
    };
    let compiler = ContextCompiler::new(config, 15);
    let input: String = (0..50)
        .map(|i| format!("def f{i}(): return {i}\n"))
        .collect();
    let result = compiler.compile(&input).unwrap();
    assert!(result.stats.output_tokens <= 15);
}

#[test]
fn o2_latency_under_50ms() {
    let config = CompilerConfig {
        level: OptLevel::O2,
        ..Default::default()
    };
    let compiler = ContextCompiler::new(config, 100_000);
    let input: String = (0..200)
        .map(|i| format!("def func_{i}():\n    return {i}\n\n"))
        .collect();
    let result = compiler.compile(&input).unwrap();
    // 50ms target applies to release builds; debug builds get 10x headroom
    let limit = if cfg!(debug_assertions) { 500.0 } else { 50.0 };
    assert!(
        result.stats.latency_ms < limit,
        "latency={}ms (limit={}ms)",
        result.stats.latency_ms,
        limit
    );
}
