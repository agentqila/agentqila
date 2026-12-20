"""Tests for progressive summarization with multi-resolution content levels."""
from __future__ import annotations

import pytest
from context_compiler.progressive import (
    ProgressiveSummarizer,
    ContentLevels,
    _estimate_tokens,
)
from context_compiler.interceptor import ContextInterceptor


SAMPLE_TEXT = (
    "The quick brown fox jumps over the lazy dog. "
    "This sentence provides additional context about the fox and the dog. "
    "Furthermore, we can observe that the relationship between these two "
    "animals is a classic example used in typography and testing. "
    "The fox is known for its agility while the dog prefers a more "
    "relaxed approach to life in the countryside."
)


class TestSummarize:
    def test_summarize_creates_all_levels(self):
        ps = ProgressiveSummarizer()
        levels = ps.summarize(SAMPLE_TEXT, "pkt-1")

        assert isinstance(levels, ContentLevels)
        assert levels.full == SAMPLE_TEXT
        assert isinstance(levels.sections, str)
        assert isinstance(levels.bullets, str)
        assert isinstance(levels.headline, str)
        assert len(levels.token_counts) == 4
        # Full text token count should be the largest
        assert levels.token_counts[0] >= levels.token_counts[3]

    def test_get_level_returns_correct_resolution(self):
        ps = ProgressiveSummarizer()
        ps.summarize(SAMPLE_TEXT, "pkt-2")

        assert ps.get_level("pkt-2", 0) == SAMPLE_TEXT  # full
        assert ps.get_level("pkt-2", 1) != ""  # sections (O1)
        assert ps.get_level("pkt-2", 2) != ""  # bullets (O2)
        assert ps.get_level("pkt-2", 3) != ""  # headline
        # Level > 3 clamps to headline
        assert ps.get_level("pkt-2", 99) == ps.get_level("pkt-2", 3)

    def test_headline_includes_token_count(self):
        ps = ProgressiveSummarizer()
        levels = ps.summarize(SAMPLE_TEXT, "pkt-3")

        token_est = _estimate_tokens(SAMPLE_TEXT)
        assert f"[{token_est} tokens]" in levels.headline

    def test_select_level_for_age(self):
        ps = ProgressiveSummarizer()

        assert ps.select_level_for_age(0) == 0  # current turn -> full
        assert ps.select_level_for_age(1) == 0
        assert ps.select_level_for_age(2) == 1  # recent -> sections
        assert ps.select_level_for_age(3) == 1
        assert ps.select_level_for_age(4) == 2  # older -> bullets
        assert ps.select_level_for_age(8) == 2
        assert ps.select_level_for_age(9) == 3  # old -> headline
        assert ps.select_level_for_age(100) == 3

    def test_missing_packet_returns_empty(self):
        ps = ProgressiveSummarizer()

        assert ps.get_level("nonexistent", 0) == ""
        assert ps.get_level("nonexistent", 3) == ""
        assert not ps.has("nonexistent")

    def test_has_returns_true_after_summarize(self):
        ps = ProgressiveSummarizer()
        ps.summarize(SAMPLE_TEXT, "pkt-4")

        assert ps.has("pkt-4")
        assert not ps.has("pkt-other")

    def test_expand_via_interceptor(self):
        cc = ContextInterceptor(level="O2", safety=True, progressive=True)

        # Directly use the internal progressive summarizer to store content
        cc._progressive.summarize(SAMPLE_TEXT, "pkt-5")

        assert cc.expand("pkt-5", 0) == SAMPLE_TEXT
        assert cc.expand("pkt-5", 3) != ""
        assert "tokens]" in cc.expand("pkt-5", 3)

    def test_expand_returns_empty_when_progressive_disabled(self):
        cc = ContextInterceptor(level="O2", safety=True, progressive=False)

        assert cc.expand("any-id", 0) == ""

    def test_estimate_tokens_empty(self):
        assert _estimate_tokens("") == 0
        assert _estimate_tokens("hello world") > 0
