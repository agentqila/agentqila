"""Tests for Layer 1: Core Rust bindings."""
import context_compiler as cc


def test_version():
    assert cc.__version__


def test_compile_basic():
    compiler = cc.ContextCompiler(level="O2")
    result = compiler.compile("def hello():\n    return 'world'\n")
    assert result.output
    assert result.stats.input_tokens > 0
    assert result.stats.output_tokens > 0
    assert result.stats.compression_ratio <= 1.0
    assert result.stats.latency_ms >= 0


def test_compile_empty():
    compiler = cc.ContextCompiler()
    result = compiler.compile("")
    assert result.output == ""
    assert result.stats.input_tokens == 0


def test_compile_with_task():
    compiler = cc.ContextCompiler()
    result = compiler.compile(
        "def login(user): pass\ndef logout(): pass\n",
        task="login authentication"
    )
    assert result.output


def test_compile_auto():
    compiler = cc.ContextCompiler()
    result = compiler.compile_auto(
        "def foo():\n    return 1\n",
        min_quality=0.98
    )
    assert result.stats.quality_score >= 0.98


def test_compile_auto_min_quality_zero():
    compiler = cc.ContextCompiler()
    result = compiler.compile_auto("def foo(): return 1\n", min_quality=0.0)
    assert result.stats.quality_score >= 0.0


def test_compile_with_manifest():
    compiler = cc.ContextCompiler()
    result, manifest = compiler.compile_with_manifest("original content here")
    assert manifest.restore() == "original content here"
    summary = manifest.summary()
    assert summary.tokens_before >= 0


def test_budget_mode():
    compiler = cc.ContextCompiler(level="O2", budget=10)
    big_input = "\n".join(f"def func_{i}(): return {i}" for i in range(50))
    result = compiler.compile(big_input)
    assert result.stats.output_tokens <= 10


def test_safety_detection():
    compiler = cc.ContextCompiler(safety=True)
    result = compiler.compile("Contact alice@example.com for help")
    assert result.safety.pii_count >= 1
    assert not result.safety.is_clean


def test_safety_redaction():
    compiler = cc.ContextCompiler(safety=True, redact_pii=True)
    result = compiler.compile("Contact alice@example.com")
    assert "alice@example.com" not in result.output


def test_safety_disabled():
    compiler = cc.ContextCompiler(safety=False)
    result = compiler.compile("Contact alice@example.com")
    assert result.safety.is_clean  # no scan ran


def test_hotlist():
    hl = cc.HotList()
    hl.add_block("classified", keywords=["top_secret"])
    compiler = cc.ContextCompiler(hotlist=hl)
    try:
        compiler.compile("This is top_secret data")
        assert False, "Should have raised"
    except RuntimeError:
        pass  # blocked content raises RuntimeError


def test_hotlist_from_yaml():
    yaml = """
block:
  - name: classified
    keywords: ["top_secret"]
"""
    hl = cc.HotList.from_yaml(yaml)
    compiler = cc.ContextCompiler(hotlist=hl)
    try:
        compiler.compile("top_secret material")
        assert False, "Should have raised"
    except RuntimeError:
        pass


def test_invalid_level():
    try:
        cc.ContextCompiler(level="O9")
        assert False, "Should have raised"
    except ValueError:
        pass
