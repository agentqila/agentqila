"""Tests for prompt cache alignment."""
from context_compiler.cache_align import CacheAligner


def test_align_preserves_short_messages():
    """Messages with <= 2 entries should pass through unchanged."""
    aligner = CacheAligner()
    msgs = [{"role": "user", "content": "hello"}]
    result = aligner.align(msgs)
    assert result == msgs
    assert aligner.cache_hit_tokens == 0

    msgs2 = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
    ]
    result2 = aligner.align(msgs2)
    assert result2 == msgs2
    assert aligner.cache_hit_tokens == 0


def test_align_tracks_frozen_prefix():
    """First call freezes the prefix; second call with same prefix reuses it."""
    aligner = CacheAligner()
    msgs = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply1"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "reply2"},
    ]
    result = aligner.align(msgs)
    assert result == msgs
    # Should have frozen first 2 messages (len - 2 = 2)
    assert len(aligner._frozen_prefix) == 2
    assert aligner.prefix_hash != ""
    first_hash = aligner.prefix_hash

    # Second call with same prefix + new tail
    msgs2 = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply1"},
        {"role": "user", "content": "third"},
        {"role": "assistant", "content": "reply3"},
    ]
    result2 = aligner.align(msgs2)
    assert result2 == msgs2
    # Prefix hash should stay the same since first 2 messages match
    assert aligner.cache_hit_tokens > 0


def test_cache_hit_tokens_after_align():
    """cache_hit_tokens should reflect the frozen prefix size."""
    aligner = CacheAligner()
    msgs = [
        {"role": "user", "content": "a" * 100},
        {"role": "assistant", "content": "b" * 200},
        {"role": "user", "content": "c" * 50},
    ]
    aligner.align(msgs)
    # Frozen prefix is first message (len-2 = 1)
    # Token estimate: len("a"*100) // 4 = 25
    assert aligner.cache_hit_tokens == 25
    assert aligner.prefix_hash != ""
