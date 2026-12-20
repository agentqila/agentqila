use cc_compiler::{CompileError, ContextCompiler};
use cc_frontend::html_extract::{extract_html, HtmlExtractConfig};
use cc_types::{CompilerConfig, OptLevel};

const HTML: &str = r#"<!doctype html><html><body><nav>Home</nav><main>
<h1>Access policy</h1><p>If authentication fails, the service must not create a session.</p>
<pre><code>if failed:
    deny_access()

    retry_after = 3.5
</code></pre>
<table><tr><th>Name</th><th>Limit</th></tr><tr><td>Retries</td><td>3</td></tr></table>
<p>Never expose credentials. Exceptions require administrator approval.</p>
</main></body></html>"#;

fn compiler(level: OptLevel, budget: u32) -> ContextCompiler {
    ContextCompiler::new(
        CompilerConfig {
            level,
            safety: false,
            ..Default::default()
        },
        budget,
    )
}

#[test]
fn all_levels_and_auto_preserve_extracted_html_in_order() {
    let expected = extract_html(HTML, &HtmlExtractConfig::default());
    for level in [OptLevel::O0, OptLevel::O1, OptLevel::O2] {
        let cc = compiler(level, 100_000);
        let normal = cc.compile(HTML).unwrap();
        let auto = cc.compile_auto(HTML, None, 1.0).unwrap();
        let (manifest, _) = cc.compile_with_manifest(HTML).unwrap();
        for result in [normal, auto, manifest] {
            assert_eq!(result.output.to_text().trim_end(), expected);
            assert_eq!(result.stats.quality_score, 1.0);
            assert!(result.stats.passes_run.is_empty());
            assert_eq!(
                result.stats.compression_ratio,
                result.stats.output_tokens as f32 / result.stats.input_tokens as f32
            );
        }
    }
}

#[test]
fn html_over_budget_is_explicit_in_all_paths() {
    let cc = compiler(OptLevel::O2, 1);
    assert!(matches!(
        cc.compile(HTML),
        Err(CompileError::BudgetExceeded(_))
    ));
    assert!(matches!(
        cc.compile_auto(HTML, None, 1.0),
        Err(CompileError::BudgetExceeded(_))
    ));
    assert!(matches!(
        cc.compile_with_manifest(HTML),
        Err(CompileError::BudgetExceeded(_))
    ));
}

#[test]
fn cached_stream_preserves_exact_output_and_metadata() {
    let cc = compiler(OptLevel::O2, 100_000);
    let first = cc.compile(HTML).unwrap();
    let second = cc.compile(HTML).unwrap();
    assert_eq!(first.output, second.output);
    assert_eq!(first.stats.output_tokens, second.stats.output_tokens);
    assert_eq!(cc.cache_stats().hits, 1);
}

#[test]
fn packer_omissions_do_not_report_perfect_retention() {
    let result = compiler(OptLevel::O0, 1)
        .compile("Important information that cannot fit.")
        .unwrap();
    assert_eq!(result.stats.quality_score, 0.0);
}

#[test]
fn uppercase_and_fragments_reach_html_extraction() {
    for input in [
        "<P>Never delete records.</P>",
        "<HTML><BODY><p>Never delete records.</p></BODY></HTML>",
    ] {
        let result = compiler(OptLevel::O2, 1000).compile(input).unwrap();
        assert_eq!(result.output.to_text().trim(), "Never delete records.");
    }
}

#[test]
fn auto_respects_disabled_passes() {
    let cc = ContextCompiler::new(
        CompilerConfig {
            level: OptLevel::O2,
            safety: false,
            disabled_passes: vec![
                "near_dedup".into(),
                "relevance_scorer".into(),
                "structural_summary".into(),
            ],
            ..Default::default()
        },
        10000,
    );
    let result = cc
        .compile_auto("A simple sentence with important details.", None, 0.0)
        .unwrap();
    assert!(!result.stats.passes_run.iter().any(|p| matches!(
        p.as_str(),
        "near_dedup" | "relevance_scorer" | "structural_summary"
    )));
}

#[test]
fn empty_extracted_html_reports_zero_output_ratio() {
    let result = compiler(OptLevel::O2, 1000)
        .compile("<html><body><script>ignored()</script></body></html>")
        .unwrap();
    assert!(result.output.to_text().trim().is_empty());
    assert_eq!(result.stats.compression_ratio, 0.0);
}
