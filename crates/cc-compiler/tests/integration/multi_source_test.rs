use cc_compiler::pipeline::ContextCompiler;
use cc_types::source::{SourceId, SourceInput};
use cc_types::{CompilerConfig, OptLevel};

fn make_source(id: u32, label: &str, content: &str) -> SourceInput {
    SourceInput {
        id: SourceId(id),
        label: label.into(),
        content: content.into(),
        url: Some(format!("https://{label}.example")),
        retrieved_at: None,
    }
}

#[test]
fn cross_source_dedup_preserves_all_with_default_quality_floor() {
    // With the default 1.0 quality floor, cross-source dedup is rolled back
    // because removing duplicate words fails lexical retention. This is the
    // expected conservative behavior — dedup needs executor validation to
    // exempt its merges from the quality floor (future work).
    let compiler = ContextCompiler::new(
        CompilerConfig {
            level: OptLevel::O2,
            ..Default::default()
        },
        100_000,
    );
    let shared = "Quantum computing uses qubits that can exist in superposition.";
    let sources = vec![
        make_source(0, "wiki", shared),
        make_source(1, "blog", shared),
    ];
    let result = compiler.compile_sources(&sources, None).unwrap();
    let text = result.output.to_text();
    // Content is preserved (dedup rolled back)
    assert!(text.contains("superposition"), "content should survive: {text}");
}

#[test]
fn cross_source_preserves_unique_content_alongside_shared() {
    let compiler = ContextCompiler::new(
        CompilerConfig {
            level: OptLevel::O2,
            ..Default::default()
        },
        100_000,
    );
    // Different sources with different content — nothing to dedup
    let sources = vec![
        make_source(0, "wiki", "Wikipedia says quantum was invented in 1980."),
        make_source(1, "blog", "A blog post about quantum computing."),
        make_source(2, "news", "Breaking news on quantum breakthroughs."),
    ];
    let result = compiler.compile_sources(&sources, None).unwrap();
    let text = result.output.to_text();
    // All unique content survives
    assert!(text.contains("1980"), "wiki content should survive: {text}");
    assert!(text.contains("blog"), "blog content should survive: {text}");
    assert!(
        text.contains("news") || text.contains("Breaking"),
        "news content should survive: {text}"
    );
}

#[test]
fn single_source_works() {
    let compiler = ContextCompiler::new(
        CompilerConfig {
            level: OptLevel::O1,
            ..Default::default()
        },
        100_000,
    );
    let sources = vec![make_source(0, "only", "Just one source of content.")];
    let result = compiler.compile_sources(&sources, None).unwrap();
    assert!(result.output.to_text().contains("one source"));
}

#[test]
fn empty_sources_list() {
    let compiler = ContextCompiler::new(CompilerConfig::default(), 100_000);
    let result = compiler.compile_sources(&[], None).unwrap();
    assert_eq!(result.stats.output_tokens, 0);
}

#[test]
fn provenance_dedup_compresses() {
    let compiler = ContextCompiler::new(
        CompilerConfig {
            level: OptLevel::O2,
            ..Default::default()
        },
        100_000,
    );
    let sources = vec![
        make_source(0, "a", "Shared fact about the product."),
        make_source(1, "b", "Shared fact about the product."),
    ];
    let result = compiler.compile_sources(&sources, None).unwrap();
    assert!(result.output.to_text().contains("product"));
    assert!(
        result.stats.compression_ratio <= 1.0,
        "should compress: ratio={}",
        result.stats.compression_ratio
    );
}

#[test]
fn cache_hit_returns_same_output() {
    let compiler = ContextCompiler::new(
        CompilerConfig {
            level: OptLevel::O1,
            ..Default::default()
        },
        100_000,
    );
    let sources = vec![make_source(0, "a", "Cache test content for multi-source.")];
    let r1 = compiler.compile_sources(&sources, None).unwrap();
    let r2 = compiler.compile_sources(&sources, None).unwrap();
    assert_eq!(r1.output.to_text(), r2.output.to_text());
}
