"""Tests for compression dictionary — lossless phrase replacement."""
from __future__ import annotations
from context_compiler.compression_dict import CompressionDictionary, load_english


def test_basic_compression():
    d = CompressionDictionary({"in order to": "to", "approximately": "~"})
    result = d.compress("We need to act in order to fix approximately 500 issues.")
    assert "to fix" in result
    assert "~" in result
    assert "in order to" not in result


def test_decompression_reverses():
    d = CompressionDictionary({"in order to": "to", "approximately": "~"})
    original = "We need in order to process approximately 100 items."
    compressed = d.compress(original)
    restored = d.decompress(compressed)
    assert restored == original


def test_case_insensitive():
    d = CompressionDictionary({"In Order To": "to"})
    result = d.compress("We need IN ORDER TO do this.")
    assert "to do" in result


def test_longest_match_first():
    d = CompressionDictionary({
        "let me know": "LMK",
        "let me know if you have any questions": "LMK?",
    })
    result = d.compress("Please let me know if you have any questions about this.")
    assert "LMK?" in result


def test_no_match_passthrough():
    d = CompressionDictionary({"xyz_pattern": "XYZ"})
    text = "This text has no matching patterns."
    assert d.compress(text) == text


def test_empty_text():
    d = CompressionDictionary({"test": "t"})
    assert d.compress("") == ""
    assert d.decompress("") == ""


def test_stats():
    d = CompressionDictionary({"approximately": "~", "in order to": "to"})
    text = "We have approximately 100 items. In order to process them, approximately 50 need review."
    s = d.stats(text)
    assert s["matches"] == 2
    assert s["total_chars_saved"] > 0
    assert any(m["phrase"] == "approximately" and m["occurrences"] == 2 for m in s["details"])


def test_load_english():
    d = load_english()
    assert d.entry_count > 100
    # Test known entries
    result = d.compress("I hope this email finds you well. As soon as possible please.")
    assert "ASAP" in result


def test_entry_count():
    d = CompressionDictionary({"a": "1", "b": "2", "c": "3"})
    assert d.entry_count == 3


def test_multiple_occurrences():
    d = CompressionDictionary({"approximately": "~"})
    text = "There are approximately 100 users and approximately 50 admins."
    result = d.compress(text)
    assert result.count("~") == 2
    assert "approximately" not in result


def test_interceptor_integration():
    from context_compiler.interceptor import ContextInterceptor
    from context_compiler.metrics.memory import InMemorySink

    sink = InMemorySink()
    cc = ContextInterceptor(
        level="O2", metrics_sink=sink, context_window=0,
        compression_dict="english",
    )
    assert cc.features["compression_dict"] is True

    text = "I hope this email finds you well. We need to act as soon as possible. Best regards, John"
    # source="llm_call" (prose), not "tool": dict/shorthand compression is
    # deliberately disabled for "tool" content (file/command output an
    # agent must reproduce exactly — see interceptor.py's `_lossy_ok`), so
    # this must use a source where lossy phrase substitution is actually
    # enabled to test what it's testing.
    result = cc.intercept_value(text, source="llm_call", name="email")

    # Should have compressed filler phrases
    assert "ASAP" in result or len(result) < len(text)

    # Decompress should work
    restored = cc.decompress(result)
    assert isinstance(restored, str)
