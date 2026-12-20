//! Integration tests for safety scanner integration in the compilation pipeline.

use cc_compiler::{CompileError, ContextCompiler};
use cc_types::{CompilerConfig, OptLevel};

#[test]
fn detects_email_in_context() {
    let config = CompilerConfig { safety: true, ..Default::default() };
    let compiler = ContextCompiler::new(config, 100_000);
    let result = compiler.compile("Contact alice@example.com for help").unwrap();
    assert!(!result.safety.pii.is_empty());
    assert_eq!(result.safety.pii[0].pii_type, "email");
}

#[test]
fn redacts_pii_when_enabled() {
    let config = CompilerConfig {
        safety: true,
        redact_pii: true,
        ..Default::default()
    };
    let compiler = ContextCompiler::new(config, 100_000);
    let result = compiler.compile("Contact alice@example.com").unwrap();
    let text = result.output.to_text();
    assert!(!text.contains("alice@example.com"));
    assert!(text.contains("[EMAIL_1]"));
}

#[test]
fn clean_content_passes_through() {
    let config = CompilerConfig { safety: true, ..Default::default() };
    let compiler = ContextCompiler::new(config, 100_000);
    let result = compiler.compile("def hello(): pass").unwrap();
    assert!(result.safety.is_clean());
}

#[test]
fn safety_disabled_skips_scan() {
    let config = CompilerConfig { safety: false, ..Default::default() };
    let compiler = ContextCompiler::new(config, 100_000);
    let result = compiler.compile("Contact alice@example.com").unwrap();
    assert!(result.safety.is_clean()); // no scan ran
}

#[test]
fn blocked_content_returns_error() {
    use cc_safety::HotList;
    let mut hl = HotList::default();
    hl.add_block("classified", None, vec!["top_secret".to_string()]);

    let config = CompilerConfig { safety: true, ..Default::default() };
    let compiler = ContextCompiler::with_hotlist(config, 100_000, hl).unwrap();
    let err = compiler.compile("This is top_secret data").unwrap_err();
    assert!(matches!(err, CompileError::ContentBlocked(_)));
}

#[test]
fn safety_result_field_present_on_compile_result() {
    let config = CompilerConfig { safety: true, ..Default::default() };
    let compiler = ContextCompiler::new(config, 100_000);
    let result = compiler.compile("def foo(): return 42").unwrap();
    // Should have a safety field even for clean content
    let _ = result.safety;
}

#[test]
fn compile_with_task_scans_safety() {
    let config = CompilerConfig {
        level: OptLevel::O2,
        safety: true,
        ..Default::default()
    };
    let compiler = ContextCompiler::new(config, 100_000);
    let result = compiler
        .compile_with_task("Contact alice@example.com for help", Some("find contacts"))
        .unwrap();
    assert!(!result.safety.pii.is_empty());
}
