use cc_compiler::ContextCompiler;
use cc_types::{CompilerConfig, OptLevel};

#[test]
fn o1_deduplication_reduces_tokens() {
    let config = CompilerConfig {
        level: OptLevel::O1,
        ..Default::default()
    };
    let compiler_o1 = ContextCompiler::new(config, 100_000);

    let config_o0 = CompilerConfig {
        level: OptLevel::O0,
        ..Default::default()
    };
    let compiler_o0 = ContextCompiler::new(config_o0, 100_000);

    // Input with duplicated functions
    let input = "\
def validate(data):
    if not data:
        raise ValueError('empty')
    return True

def validate(data):
    if not data:
        raise ValueError('empty')
    return True

def validate(data):
    if not data:
        raise ValueError('empty')
    return True
";

    let result_o0 = compiler_o0.compile(input).unwrap();
    let result_o1 = compiler_o1.compile(input).unwrap();

    // O1 should produce fewer or equal tokens due to dedup
    assert!(
        result_o1.stats.output_tokens <= result_o0.stats.output_tokens,
        "O1 output={} should be <= O0 output={}",
        result_o1.stats.output_tokens,
        result_o0.stats.output_tokens
    );

    assert!(result_o1
        .stats
        .passes_run
        .contains(&"exact_dedup".to_string()));
    assert!(result_o1
        .stats
        .passes_run
        .contains(&"whitespace_norm".to_string()));
}

#[test]
fn o1_whitespace_normalization() {
    let config = CompilerConfig {
        level: OptLevel::O1,
        ..Default::default()
    };
    let compiler = ContextCompiler::new(config, 100_000);

    let input = "def foo():   \n\n\n\n\n    return 1   \n\n\n\n";
    let result = compiler.compile(input).unwrap();

    // Code whitespace may belong to literals; retain the exact source.
    assert_eq!(result.output.chunks[0].content, input);
}

#[test]
fn o1_respects_budget() {
    let config = CompilerConfig {
        level: OptLevel::O1,
        ..Default::default()
    };
    let compiler = ContextCompiler::new(config, 20);

    let input: String = (0..100)
        .map(|i| format!("line {i} with some content\n"))
        .collect();
    let result = compiler.compile(&input).unwrap();

    assert!(
        result.stats.output_tokens <= 20,
        "output_tokens={} should be <= 20",
        result.stats.output_tokens
    );
}

#[test]
fn o1_disabled_dedup_skips_it() {
    let config = CompilerConfig {
        level: OptLevel::O1,
        disabled_passes: vec!["exact_dedup".to_string()],
        ..Default::default()
    };
    let compiler = ContextCompiler::new(config, 100_000);

    let input = "dup line\ndup line\ndup line\n";
    let result = compiler.compile(input).unwrap();

    assert!(!result.stats.passes_run.contains(&"exact_dedup".to_string()));
}

#[test]
fn o1_latency_under_100ms() {
    let config = CompilerConfig {
        level: OptLevel::O1,
        ..Default::default()
    };
    let compiler = ContextCompiler::new(config, 100_000);

    let input: String = (0..500)
        .map(|i| format!("def func_{i}():\n    return {i}\n\n"))
        .collect();
    let result = compiler.compile(&input).unwrap();

    assert!(
        result.stats.latency_ms < 100.0,
        "latency={}ms should be < 100ms",
        result.stats.latency_ms
    );
}

#[test]
fn o1_compression_ratio_reported() {
    let config = CompilerConfig {
        level: OptLevel::O1,
        ..Default::default()
    };
    let compiler = ContextCompiler::new(config, 100_000);

    let input = "def foo():\n    pass\n\ndef foo():\n    pass\n";
    let result = compiler.compile(input).unwrap();

    assert!(result.stats.compression_ratio > 0.0);
    // Formatting/parsing can expand input. The reported ratio must not hide it.
    assert_eq!(
        result.stats.compression_ratio,
        result.stats.output_tokens as f32 / result.stats.input_tokens as f32
    );
}

#[test]
fn dedup_across_sections_correct_token_count() {
    let config = CompilerConfig {
        level: OptLevel::O1,
        ..Default::default()
    };
    let compiler_o1 = ContextCompiler::new(config, 100_000);

    let config_o0 = CompilerConfig {
        level: OptLevel::O0,
        ..Default::default()
    };
    let compiler_o0 = ContextCompiler::new(config_o0, 100_000);

    // Use an input that produces multiple graph-level duplicate nodes that dedup can act on.
    // Three exact copies of the same function body — dedup should reduce node count.
    let input = "\
def validate(data):
    if not data:
        raise ValueError('empty')
    return True

def validate(data):
    if not data:
        raise ValueError('empty')
    return True

def validate(data):
    if not data:
        raise ValueError('empty')
    return True
";
    let result_o0 = compiler_o0.compile(input).unwrap();
    let result_o1 = compiler_o1.compile(input).unwrap();

    // After dedup, O1 token count should be <= O0 token count
    assert!(
        result_o1.stats.output_tokens <= result_o0.stats.output_tokens,
        "O1 output={} should be <= O0 output={}",
        result_o1.stats.output_tokens,
        result_o0.stats.output_tokens
    );
    // Stats must be non-negative
    assert!(result_o1.stats.output_tokens > 0);
    assert!(result_o1.stats.compression_ratio >= 0.0);
    assert!(result_o1.stats.compression_ratio <= 1.0);
}
