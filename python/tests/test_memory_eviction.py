"""STM/LTM eviction stays within the limits, evicts the least relevant first, and is not O(n) per add."""
import time

from context_compiler.memory import ContextMemoryManager, LongTermMemory, MemoryEntry, ShortTermMemory


def _e(i, relevance=1.0, tokens=10):
    return MemoryEntry(key=f"k{i}", content=f"content {i}", source_type="tool", source_name="t", tokens=tokens,
                       relevance_score=relevance)


def test_stm_stays_within_limits_and_evicts_the_least_relevant_first():
    stm = ShortTermMemory(max_tokens=10_000, max_entries=100)
    for i in range(100):
        stm.add(_e(i, relevance=0.1 if i % 10 == 0 else 1.0))
    evicted = stm.add(_e(100))
    assert stm.entry_count <= 100
    # Evicted down to 90% at once, least relevant first: all ten low-relevance entries go.
    assert [e.relevance_score for e in evicted[:10]] == [0.1] * 10
    assert not any(e.relevance_score == 0.1 for e in stm._entries)
    for i in range(101, 2000):
        stm.add(_e(i))
        assert stm.entry_count <= 100 and stm.total_tokens <= 10_000


def test_stm_token_limit():
    stm = ShortTermMemory(max_tokens=100, max_entries=1000)
    for i in range(50):
        stm.add(_e(i, tokens=30))
        assert stm.total_tokens <= 100


def test_ltm_stays_within_limits():
    ltm = LongTermMemory(max_entries=50, max_tokens=100_000)
    for i in range(500):
        ltm.promote(_e(i))
        assert ltm.entry_count <= 50


def test_many_adds_are_fast():
    mem = ContextMemoryManager(stm_tokens=32_000, ltm_tokens=50_000)
    t = time.perf_counter()
    for i in range(3000):
        mem.add(key=f"p{i}", content=f"item {i} " * 20, source_type="tool", source_name="Bash", tokens=40,
                is_compressed=True, relevance=1.2)
    assert time.perf_counter() - t < 1.0
