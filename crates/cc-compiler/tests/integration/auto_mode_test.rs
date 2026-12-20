use cc_compiler::ContextCompiler;
use cc_types::{CompilerConfig, OptLevel};

#[test]
fn auto_mode_compresses_without_quality_loss() {
    let config = CompilerConfig {
        level: OptLevel::O2,
        ..Default::default()
    };
    let compiler = ContextCompiler::new(config, 100_000);
    let input: String = (0..20)
        .map(|i| format!("def func_{i}(x):\n    result = x + {i}\n    return result\n\n"))
        .collect();
    let result = compiler.compile_auto(&input, None, 0.98).unwrap();
    assert!(
        result.stats.quality_score >= 0.98,
        "quality={}",
        result.stats.quality_score
    );
    assert!(
        result.stats.compression_ratio <= 1.0,
        "must not duplicate input: ratio={}",
        result.stats.compression_ratio
    );
}

#[test]
fn auto_mode_min_quality_1_0_gives_o1_only() {
    let config = CompilerConfig {
        level: OptLevel::O2,
        ..Default::default()
    };
    let compiler = ContextCompiler::new(config, 100_000);
    let input = "def foo():\n    pass\ndef bar():\n    pass\n";
    let result = compiler.compile_auto(input, None, 1.0).unwrap();
    // min_quality=1.0 means no lossy passes allowed
    assert!(
        (result.stats.quality_score - 1.0).abs() < 0.01,
        "quality should be ~1.0: {}",
        result.stats.quality_score
    );
}

#[test]
fn auto_mode_empty_input() {
    let config = CompilerConfig {
        level: OptLevel::O2,
        ..Default::default()
    };
    let compiler = ContextCompiler::new(config, 100_000);
    let result = compiler.compile_auto("", None, 0.98).unwrap();
    assert_eq!(result.stats.input_tokens, 0);
    assert_eq!(result.stats.output_tokens, 0);
    assert!((result.stats.quality_score - 1.0).abs() < 0.01);
}

#[test]
fn auto_mode_with_task() {
    let config = CompilerConfig {
        level: OptLevel::O2,
        ..Default::default()
    };
    let compiler = ContextCompiler::new(config, 100_000);
    let input = "def login(user): validate(user)\ndef calculate_tax(amount): return amount * 0.1\n";
    let result = compiler
        .compile_auto(input, Some("login authentication"), 0.98)
        .unwrap();
    assert!(result.stats.quality_score >= 0.98);
    let text = result.output.to_text();
    assert!(text.contains("login"));
}

#[test]
fn auto_mode_skips_passes_that_hurt_quality() {
    let config = CompilerConfig {
        level: OptLevel::O2,
        ..Default::default()
    };
    let compiler = ContextCompiler::new(config, 100_000);
    // With very high quality floor, some passes should be skipped
    let input: String = (0..5)
        .map(|i| format!("def func_{i}():\n    return {i}\n\n"))
        .collect();
    let high_q = compiler.compile_auto(&input, None, 0.999).unwrap();
    let low_q = compiler.compile_auto(&input, None, 0.5).unwrap();
    // High quality should have more tokens (less compression)
    assert!(
        high_q.stats.output_tokens >= low_q.stats.output_tokens,
        "high_q={} should >= low_q={}",
        high_q.stats.output_tokens,
        low_q.stats.output_tokens
    );
}
