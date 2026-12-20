"""Tests for Context Time Travel."""
from __future__ import annotations

import pytest
from context_compiler.time_travel import TimeTraveler, ContextSnapshot
from context_compiler.interceptor import ContextInterceptor


SAMPLE = "The quick brown fox jumps over the lazy dog. " * 10


class TestTimeTraveler:
    def test_record_and_rewind(self):
        tt = TimeTraveler()
        tt.record("pkt-1", "tool", "search", "original one", "compressed one", 100, 60)
        tt.record("pkt-2", "rag", "chunk", "original two", "compressed two", 200, 80)
        tt.record("pkt-3", "tool", "fetch", "original three", "compressed three", 150, 70)

        # Rewind to step 1 should give steps 0 and 1
        snaps = tt.rewind(1)
        assert len(snaps) == 2
        assert snaps[0].packet_id == "pkt-1"
        assert snaps[1].packet_id == "pkt-2"

        # Rewind to step 0 gives just the first
        snaps0 = tt.rewind(0)
        assert len(snaps0) == 1
        assert snaps0[0].step == 0

        # Rewind beyond last step gives all
        snaps_all = tt.rewind(99)
        assert len(snaps_all) == 3

    def test_expand_returns_original(self):
        tt = TimeTraveler()
        tt.record("pkt-a", "tool", "fn", "full original text here", "compressed", 50, 20)

        assert tt.expand("pkt-a") == "full original text here"
        # Missing packet returns empty
        assert tt.expand("missing") == ""

    def test_replay_returns_timeline(self):
        tt = TimeTraveler()
        tt.record("pkt-1", "tool", "a", "orig1", "comp1", 100, 50)
        tt.record("pkt-2", "rag", "b", "orig2", "comp2", 200, 80)

        timeline = tt.replay()
        assert len(timeline) == 2
        assert timeline[0]["step"] == 0
        assert timeline[0]["original"] == "orig1"
        assert timeline[0]["compressed"] == "comp1"
        assert timeline[1]["step"] == 1
        assert timeline[1]["source_type"] == "rag"

    def test_diff_shows_changes(self):
        tt = TimeTraveler()
        original = "one two three four five six seven eight nine ten"
        compressed = "one two three summary"
        tt.record("pkt-d", "tool", "fn", original, compressed, 100, 40)

        d = tt.diff("pkt-d")
        assert d["original"] == original
        assert d["compressed"] == compressed
        assert d["pruned_tokens"] > 0
        assert 0 < d["kept_ratio"] < 1.0

        # Missing packet returns empty diff
        d2 = tt.diff("missing")
        assert d2["original"] == ""
        assert d2["pruned_tokens"] == 0

    def test_empty_when_disabled(self):
        """When time_travel=False (default), rewind/replay/diff should not exist on interceptor."""
        cc = ContextInterceptor(level="O2", safety=True, time_travel=False)
        assert cc._time_travel is None

    def test_timeline_property(self):
        tt = TimeTraveler()
        assert tt.timeline == []
        tt.record("pkt-1", "tool", "fn", "orig", "comp", 50, 30)
        assert len(tt.timeline) == 1
        assert isinstance(tt.timeline[0], ContextSnapshot)

    def test_snapshot_fields(self):
        tt = TimeTraveler()
        tt.record("pkt-s", "mcp", "read", "hello world", "hello", 10, 5)
        snap = tt.timeline[0]
        assert snap.step == 0
        assert snap.packet_id == "pkt-s"
        assert snap.source_type == "mcp"
        assert snap.source_name == "read"
        assert snap.input_tokens == 10
        assert snap.output_tokens == 5
        assert snap.compression_ratio == 0.5
        assert snap.has_original is True
        assert snap.timestamp > 0


class TestInterceptorTimeTravelIntegration:
    def test_interceptor_has_time_travel_methods(self):
        cc = ContextInterceptor(level="O2", safety=True, time_travel=True)
        assert cc._time_travel is not None
        # Methods should exist
        assert hasattr(cc, "rewind")
        assert hasattr(cc, "replay")
        assert hasattr(cc, "diff")

    def test_expand_fallback_to_time_travel(self):
        """expand() should use time_travel store as fallback when progressive is off."""
        cc = ContextInterceptor(level="O2", safety=True, time_travel=True, progressive=False)
        # Manually record something
        cc._time_travel.record("pkt-tt", "tool", "fn", "original content", "compressed", 50, 30)
        # expand should find it via time_travel
        assert cc.expand("pkt-tt") == "original content"

    def test_features_includes_time_travel(self):
        cc = ContextInterceptor(level="O2", safety=True, time_travel=True)
        assert cc.features["time_travel"] is True

        cc2 = ContextInterceptor(level="O2", safety=True, time_travel=False)
        assert cc2.features["time_travel"] is False
