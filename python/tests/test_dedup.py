"""Tests for ContentDedup — semantic deduplication across turns."""
from __future__ import annotations

from context_compiler.dedup import ContentDedup


def test_dedup_detects_exact_duplicate():
    """Second identical text returns a duplicate reference string."""
    d = ContentDedup()
    # Long enough that the stub is shorter than the original (short text is kept).
    text = "The quick brown fox jumps over the lazy dog. " * 10
    assert d.check(text, "pkt-1") is None  # first time → registered
    ref = d.check(text, "pkt-2")
    assert ref is not None
    assert "Duplicate of earlier result" in ref
    assert text[:44] in ref  # summary contains beginning of original


def test_dedup_no_false_positive():
    """Different texts are not flagged as duplicates."""
    d = ContentDedup()
    assert d.check("alpha bravo charlie", "pkt-1") is None
    assert d.check("delta echo foxtrot", "pkt-2") is None
    assert d.check("golf hotel india", "pkt-3") is None


def test_dedup_reset_clears_state():
    """After reset(), previously seen content is treated as new."""
    d = ContentDedup()
    text = "Some repeated content for dedup testing. " * 10
    assert d.check(text, "pkt-1") is None
    assert d.check(text, "pkt-2") is not None  # duplicate

    d.reset()

    # After reset, same text should be treated as new
    assert d.check(text, "pkt-3") is None
