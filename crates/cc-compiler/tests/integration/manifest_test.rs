use cc_compiler::ContextCompiler;
use cc_types::{CompilerConfig, OptLevel};

#[test]
fn manifest_restore_returns_original() {
    let config = CompilerConfig { level: OptLevel::O2, ..Default::default() };
    let compiler = ContextCompiler::new(config, 100_000);
    let input = "def foo():\n    return 1\n\ndef bar():\n    return 2\n";
    let (_, manifest) = compiler.compile_with_manifest(input).unwrap();
    assert_eq!(manifest.restore(), input);
}

#[test]
fn manifest_o0_no_modifications() {
    let config = CompilerConfig { level: OptLevel::O0, ..Default::default() };
    let compiler = ContextCompiler::new(config, 100_000);
    let input = "some content";
    let (_, manifest) = compiler.compile_with_manifest(input).unwrap();
    assert_eq!(manifest.restore(), input);
}

#[test]
fn manifest_summary_reflects_changes() {
    let config = CompilerConfig { level: OptLevel::O2, ..Default::default() };
    let compiler = ContextCompiler::new(config, 100_000);
    let input: String = (0..10).map(|i|
        format!("def func_{i}(x):\n    result = x + {i}\n    return result\n\n")
    ).collect();
    let (_result, manifest) = compiler.compile_with_manifest(&input).unwrap();
    let summary = manifest.summary();
    assert!(summary.tokens_before > 0);
    assert!(summary.compression_ratio <= 1.0);
}

#[test]
fn manifest_empty_input() {
    let config = CompilerConfig { level: OptLevel::O2, ..Default::default() };
    let compiler = ContextCompiler::new(config, 100_000);
    let (_, manifest) = compiler.compile_with_manifest("").unwrap();
    assert_eq!(manifest.restore(), "");
    assert_eq!(manifest.summary().compression_ratio, 1.0);
}
