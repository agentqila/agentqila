use cc_compiler::ContextCompiler;
use cc_types::{CompilerConfig, OptLevel};

#[test]
fn o0_passthrough_preserves_content() {
    let config = CompilerConfig { level: OptLevel::O0, ..Default::default() };
    let compiler = ContextCompiler::new(config, 100_000);

    let input = "def hello():\n    print('hello world')\n\nclass Foo:\n    pass\n";
    let result = compiler.compile(input).unwrap();

    let output_text = result.output.to_text();
    // Content must be present (not necessarily identical formatting)
    assert!(output_text.contains("hello"));
    assert!(result.stats.input_tokens > 0);
    assert!(result.stats.output_tokens > 0);
    assert!(result.stats.passes_run.is_empty());
}

#[test]
fn o0_empty_input() {
    let config = CompilerConfig { level: OptLevel::O0, ..Default::default() };
    let compiler = ContextCompiler::new(config, 100_000);

    let result = compiler.compile("").unwrap();
    assert_eq!(result.stats.input_tokens, 0);
    assert_eq!(result.stats.output_tokens, 0);
    assert_eq!(result.output.to_text(), "");
}

#[test]
fn o0_respects_budget_by_truncation() {
    let config = CompilerConfig { level: OptLevel::O0, ..Default::default() };
    let compiler = ContextCompiler::new(config, 10);

    let input = "This is a very long piece of text that contains many words and should \
                 definitely exceed ten tokens when estimated by our token counter so that \
                 the budget enforcement kicks in and truncates the output.";

    let result = compiler.compile(input).unwrap();
    assert!(result.stats.output_tokens <= 10,
        "output_tokens={} should be <= 10", result.stats.output_tokens);
}

#[test]
fn o0_markdown_document() {
    let config = CompilerConfig { level: OptLevel::O0, ..Default::default() };
    let compiler = ContextCompiler::new(config, 100_000);

    let input = "# Getting Started\n\nInstall the package:\n\n```bash\npip install foo\n```\n\n## Configuration\n\nSet the API key in your environment.\n";
    let result = compiler.compile(input).unwrap();
    assert!(result.stats.output_tokens > 0);
}

#[test]
fn o0_conversation() {
    let config = CompilerConfig { level: OptLevel::O0, ..Default::default() };
    let compiler = ContextCompiler::new(config, 100_000);

    let input = "user: How do I install Rust?\nassistant: You can install Rust using rustup. Run: curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh\nuser: Thanks!\n";
    let result = compiler.compile(input).unwrap();
    assert!(result.stats.output_tokens > 0);
}

#[test]
fn o0_latency_under_100ms() {
    let config = CompilerConfig { level: OptLevel::O0, ..Default::default() };
    // The budget is per compile, not process start-up: the first compile in a process also builds the shared
    // default SafetyScanner and the built-in moderation lexicon (Moderator::builtin), once per process (70-200 ms
    // in a test build). Pay that here, on a different input so the measured compile is not a result-cache hit.
    ContextCompiler::new(config.clone(), 100_000).compile("def warm_up():\n    return 0\n").unwrap();
    let compiler = ContextCompiler::new(config, 100_000);

    // Generate a moderately large input
    let input: String = (0..500).map(|i| format!("def func_{i}():\n    return {i}\n\n")).collect();
    let result = compiler.compile(&input).unwrap();

    assert!(result.stats.latency_ms < 100.0,
        "latency={}ms should be < 100ms", result.stats.latency_ms);
}

#[test]
fn zero_budget_produces_empty_output() {
    let config = CompilerConfig { level: OptLevel::O1, ..Default::default() };
    let compiler = ContextCompiler::new(config, 0);
    let result = compiler.compile("some content here").unwrap();
    assert_eq!(result.stats.output_tokens, 0);
    assert!(result.output.chunks.is_empty());
}

#[test]
fn mixed_content_does_not_panic() {
    let config = CompilerConfig { level: OptLevel::O1, ..Default::default() };
    let compiler = ContextCompiler::new(config, 100_000);
    let input = "# README\n\ndef foo():\n    pass\n\nuser: hello\nassistant: hi\n";
    let result = compiler.compile(input).unwrap();
    assert!(result.stats.output_tokens > 0);
}
