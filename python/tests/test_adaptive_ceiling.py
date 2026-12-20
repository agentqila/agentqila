"""Adaptive mode below 0.4 pressure runs at O0, which keeps tool output whole (diagnosis 2026-12-14, fix round 1 I1).
A hard ceiling still applies: one tool result never goes uncut past 25% of the context window."""
from __future__ import annotations

from context_compiler import ContextInterceptor


def _log(n_lines: int) -> str:
    return "\n".join(f"2026-12-14T10:00:{i % 60:02d}Z INFO [api] handled request req-{i:06d} path=/v1/items status=200"
                     for i in range(n_lines))


def _cc():
    return ContextInterceptor(level="O2", safety=False, guardrails=False, context_window=200_000,
                              compression_dict=None, dedup=False)


def test_low_pressure_keeps_a_tool_result_under_the_ceiling_whole():
    cc = _cc()
    assert cc.effective_level == "O0"
    text = _log(1500)  # ~30K tokens, under 25% of 200K
    assert str(cc.intercept_value(text, source="tool", name="Bash", task="what failed")) == text


def test_low_pressure_cuts_a_tool_result_over_25_percent_of_the_window():
    cc = _cc()
    text = _log(12_000)  # ~250K tokens, over the 50K ceiling
    out = str(cc.intercept_value(text, source="tool", name="Bash", task="what failed"))
    # round 3: the rendered text (line joins and marker included) never exceeds the ceiling
    assert -(-len(out.encode()) // 4) <= 50_000, len(out) // 4
    assert len(out) < len(text)


def test_explicit_o0_with_a_known_window_is_cut_at_that_window():
    # round 3: a hard safety ceiling at every level: min(model window, 200K); explicit O0 included
    cc = ContextInterceptor(level="O0", safety=False, guardrails=False, context_window=0, compression_dict=None,
                            dedup=False)
    cc.set_llm_model("gpt-4o")  # 128,000-token window
    text = _log(12_000)  # ~255K tokens
    out = str(cc.intercept_value(text, source="tool", name="Bash", task="what failed"))
    assert -(-len(out.encode()) // 4) <= 128_000
    assert "[AQ: safety ceiling; omitted " in out


def test_explicit_o0_below_the_window_is_unchanged():
    cc = ContextInterceptor(level="O0", safety=False, guardrails=False, context_window=0, compression_dict=None,
                            dedup=False)
    cc.set_llm_model("gpt-4o")
    text = _log(1500)
    assert str(cc.intercept_value(text, source="tool", name="Bash", task="what failed")) == text
