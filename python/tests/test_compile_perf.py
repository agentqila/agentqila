"""Compiler-step performance on resent conversations, byte stability, per-request level, GIL release.

Synthetic content only: prose paragraphs from a seeded vocabulary and tool output (file listings, numbered
file reads). The benchmark mirrors the proxy loop (one intercept_value per history item, inside
begin_request/end_request) on a ~500-item conversation.
"""
from __future__ import annotations

import random
import threading
import time
import uuid

import pytest

from context_compiler import _core
from context_compiler.interceptor import ContextInterceptor
from context_compiler.trace_content import aggregate_content

WORDS = ("proxy compiler request token cache window history stream thread scan prose tool output resend "
         "conversation item level budget pass graph quality floor gate result latency model provider bytes "
         "prompt summary detail profile benchmark eviction policy scope digest entry").split()


def _prose(rnd: random.Random, lo: int, hi: int) -> str:
    sentences = []
    for _ in range(rnd.randint(lo, hi)):
        n = rnd.randint(6, 18)
        sentences.append(" ".join(rnd.choice(WORDS) for _ in range(n)).capitalize() + ".")
    paras, i = [], 0
    while i < len(sentences):
        k = rnd.randint(2, 5)
        paras.append(" ".join(sentences[i:i + k]))
        i += k
    return "\n\n".join(paras)


def _tool(rnd: random.Random) -> str:
    if rnd.random() < 0.5:
        return "\n".join(f"{rnd.choice(['M', 'A', '??'])} src/file_{rnd.randint(1, 999)}.py"
                         for _ in range(rnd.randint(3, 25)))
    return "\n".join(f"{n:>6}\t{' '.join(rnd.choice(WORDS) for _ in range(rnd.randint(2, 9)))}"
                     for n in range(1, rnd.randint(20, 120)))


def _conversation(turns: int, seed: int = 7) -> list[tuple[str, str, str]]:
    """(source, name, text) items in proxy order: a long system prompt, then assistant text, tool results, and
    a reminder every third turn."""
    rnd = random.Random(seed)
    items = [("system", "system_prompt", _prose(rnd, 60, 90)), ("llm_call", "user", _prose(rnd, 20, 40))]
    for k in range(turns):
        items += _turn(rnd, k)
    return items


def _turn(rnd: random.Random, k: int) -> list[tuple[str, str, str]]:
    out = [("llm_call", "assistant", _prose(rnd, 1, 6)), ("tool", "Bash", _tool(rnd))]
    if k % 3 == 0:
        out.append(("llm_call", "user", "<system-reminder>\n" + _prose(rnd, 2, 6) + "\n</system-reminder>"))
    return out


def _cc(**kw) -> ContextInterceptor:
    return ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=True,
                              context_window=0, stable_history=True, **kw)


def _request(cc: ContextInterceptor, items, prefetch: bool = False) -> tuple[list[str], list, float]:
    steps: list = []
    steps_prefetch[:] = [0, 0.0]
    t = time.perf_counter()
    cc.begin_request(sum(len(x[2]) for x in items) // 4)
    try:
        if cc._dedup_store:
            cc._dedup_store.reset()
        if prefetch:
            t_pre = time.perf_counter()
            n_pre = cc.prefetch([(t, s, n) for s, n, t in items])
            steps_prefetch[:] = [n_pre, (time.perf_counter() - t_pre) * 1000]
        outs = [str(cc.intercept_value(text, source=src, name=name, steps=steps, record=False))
                for src, name, text in items]
    finally:
        cc.end_request()
    return outs, steps, (time.perf_counter() - t) * 1000


steps_prefetch: list = [0, 0.0]  # (items computed, ms) of the last _request's prefetch


def _compiler_step(steps) -> dict:
    """The Compiler step as the trace records it, prefetch time included."""
    return next(s for s in aggregate_content(steps, tuple(steps_prefetch)) if s["component"] == "compiler")


def test_resent_conversation_is_byte_identical_and_served_from_the_cache():
    cc = _cc()
    items = _conversation(60)
    first, _, _ = _request(cc, items)
    again, steps, _ = _request(cc, items)
    assert again == first
    step = _compiler_step(steps)
    assert step["duration_ms"] < 5.0
    # Every item Rust ran for is a cache hit; the rest were recognised as already-compressed output.
    ran = [r for r in steps if r.r is not None]
    assert all(r.r.get("from_cache") for r in ran)  # none may be a cache miss (a resent history may not reach Rust at all)


def test_resent_history_keeps_its_bytes_when_the_level_changes():
    cc = ContextInterceptor(level="O2", safety=True, context_window=100_000, stable_history=True)
    items = _conversation(20)
    cc.begin_request(10)  # low pressure: O0
    first = [str(cc.intercept_value(t, source=s, name=n, record=False)) for s, n, t in items]
    cc.end_request()
    assert cc.effective_level == "O0"
    cc.begin_request(95_000)  # high pressure: O2
    assert cc.effective_level == "O2"
    again = [str(cc.intercept_value(t, source=s, name=n, record=False)) for s, n, t in items]
    cc.end_request()
    assert again == first


def test_effective_level_is_per_request_not_process_lifetime():
    cc = ContextInterceptor(level="O2", context_window=100_000)
    cc.begin_request(90_000)
    assert cc.effective_level == "O2"
    cc.end_request()
    for _ in range(50):  # many small requests never add up
        cc.begin_request(1_000)
        assert cc.effective_level == "O0"
        cc.end_request()
    cc.begin_request(50_000)
    assert cc.effective_level == "O1"
    cc.end_request()


def test_resent_items_are_not_added_to_memory_again():
    cc = _cc()
    items = _conversation(10)
    _request(cc, items)
    before = (cc._memory.stm.entry_count, len(cc._memory._compressed_hashes))
    _request(cc, items)
    assert (cc._memory.stm.entry_count, len(cc._memory._compressed_hashes)) == before


def test_no_gil_is_held_during_a_rust_compile():
    rnd = random.Random(3)
    text = _prose(rnd, 2500, 2600) + f"\n\n{uuid.uuid4()}"  # unique: a cache miss, a long compile
    ticks: list[float] = []
    done = threading.Event()

    def spin():
        while not done.is_set():
            ticks.append(time.perf_counter())

    th = threading.Thread(target=spin, daemon=True)
    th.start()
    time.sleep(0.02)
    t0 = time.perf_counter()
    r = _core.process(text, "llm_call", "assistant", level="O2", dict_compress_enabled=False,
                      shorthand_enabled=False, safety_enabled=True)
    t1 = time.perf_counter()
    done.set()
    th.join()
    assert not r["from_cache"]
    assert t1 - t0 > 0.03, "compile too short to tell"
    # Ticks well inside the call: impossible while the call holds the GIL.
    margin = 0.005
    inside = [t for t in ticks if t0 + margin < t < t1 - margin]
    assert len(inside) > 100, (len(inside), t1 - t0)


def test_prefetch_warms_the_cache_without_changing_results():
    items = _conversation(40, seed=21)
    plain, _, _ = _request(_cc(), items)
    cc = _cc()
    computed = cc.prefetch([(t, s, n) for s, n, t in items])
    assert computed > 0
    outs, steps, _ = _request(cc, items)
    assert outs == plain
    ran = [r for r in steps if r.r is not None]
    assert all(r.r.get("from_cache") for r in ran)  # none may be a cache miss (a resent history may not reach Rust at all)


def test_process_cache_stats_count_hits():
    text = _prose(random.Random(11), 10, 20) + f" {uuid.uuid4()}"
    before = _core.process_cache_stats()
    _core.process(text, "llm_call", "assistant")
    r = _core.process(text, "llm_call", "assistant")
    after = _core.process_cache_stats()
    assert r["from_cache"] is True
    assert after["hits"] >= before["hits"] + 1
    assert after["misses"] >= before["misses"] + 1
    assert after["max_bytes"] > 0


@pytest.mark.parametrize("turns", [215])
def test_benchmark_next_request_of_a_500_item_conversation(turns):
    """Acceptance: request N+1 (one new turn) — compiler step < 50 ms warm, pre-processing < 150 ms."""
    cc = _cc()
    rnd = random.Random(99)
    items = _conversation(turns)
    assert len(items) >= 500
    _, _, cold_ms = _request(cc, items, prefetch=True)
    items2 = items + _turn(rnd, 9001)
    _, steps, warm_ms = _request(cc, items2, prefetch=True)
    step = _compiler_step(steps)
    print(f"items {len(items2)} cold {cold_ms:.0f} ms warm {warm_ms:.0f} ms compiler step {step['duration_ms']:.1f} ms "
          f"| {step['decision']}")
    assert step["duration_ms"] < 50
    assert warm_ms < 150


def test_model_windows_come_from_the_verified_list():
    from context_compiler.middleware import model_window
    assert model_window("claude-opus-5-5") == 1_000_000
    assert model_window("claude-sonnet-5-20261001") == 1_000_000
    assert model_window("claude-opus-4-6") is None  # not verified: the configured window applies
    assert model_window("gpt-4o") == 128_000
    cc = ContextInterceptor(level="O2", context_window=100_000)
    cc.set_llm_model("claude-opus-4-6")
    cc.begin_request(90_000)
    assert cc.effective_level == "O2"  # 90k of the configured 100k
    cc.set_llm_model("claude-opus-5-5")
    assert cc.effective_level == "O0"  # 90k of 1M
    cc.end_request()


def test_new_items_still_get_memory_add_after_prefetch():
    cc = _cc()
    items = _conversation(8, seed=5)
    assert cc.prefetch([(t, s, n) for s, n, t in items]) > 0
    before = cc._memory.stm.entry_count
    for s, n, t in items:
        cc.intercept_value(t, source=s, name=n)  # record=True: new pieces
    assert cc._memory.stm.entry_count > before


def _big_tool_output() -> str:
    rnd = random.Random(17)
    topics = ["authentication token refresh failed", "database pool exhausted", "cache eviction storm",
              "render pipeline stalled", "billing export retried"]
    lines = []
    for i in range(900):
        t = topics[i % len(topics)]
        lines.append(f"Entry {i}: the service reported {t} near module_{rnd.randint(1, 50)} after step {i}.")
    return "\n".join(lines)


def test_selection_is_never_reused_across_conversations():
    cc = ContextInterceptor(level="O2", safety=True, context_window=0, stable_history=True)
    text = _big_tool_output()
    cc.begin_request(1000, conversation="conv-a")
    a = str(cc.intercept_value(text, source="tool", name="Bash", task="authentication token refresh failed"))
    cc.end_request()
    cc.begin_request(1000, conversation="conv-b")
    b = str(cc.intercept_value(text, source="tool", name="Bash", task="billing export retried"))
    cc.end_request()
    assert a != text and b != text  # both selected
    assert "authentication" in a and "billing" in b
    assert a != b
    cc.begin_request(1000, conversation="conv-a")  # resent in A: A's bytes again, whatever the task now
    again = str(cc.intercept_value(text, source="tool", name="Bash", task="something else"))
    cc.end_request()
    assert again == a


def test_redact_pii_false_then_true_on_the_same_text():
    cc = ContextInterceptor(level="O2", safety=True, context_window=0, stable_history=True, redact_pii=False)
    text = "Please mail the report to jane.doe@example.com before Friday, thanks a lot for the help."
    plain = str(cc.intercept_value(text, source="llm_call", name="user", redact_pii=False))
    assert "jane.doe@example.com" in plain
    masked = str(cc.intercept_value(text, source="llm_call", name="user", redact_pii=True))
    assert "jane.doe@example.com" not in masked
