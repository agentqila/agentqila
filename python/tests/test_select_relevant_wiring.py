"""Tests for process()'s query-focused selection safety valve
(select_relevant, wired in for oversized "tool" content only).

Not a default compressor — it drops whole sentences that don't match the
task query, which is real information loss. It only fires when content is
already so large that some loss is the realistic alternative anyway, and
never for content_type == "code".
"""
from context_compiler._core import process


def _big_log_with_one_relevant_line(relevant_line: str, filler_count: int = 1200) -> str:
    lines = [
        f"line {i}: unrelated log entry about something else entirely, nothing to do with it."
        for i in range(filler_count)
    ]
    lines.insert(len(lines) // 2, relevant_line)
    return "\n".join(lines)


def test_select_applied_on_oversized_tool_content_with_task():
    text = _big_log_with_one_relevant_line(
        "CRITICAL: the authentication bug is in login.py where the token validation check is missing."
    )
    r = process(text, "tool", "grep_results", "O2", redact_pii=False, task="find the authentication bug")
    assert r["select_applied"] is True
    assert r["tokens_saved_by_select"] > 0
    assert len(r["output"]) < len(text)


def test_relevant_content_survives_selection():
    text = _big_log_with_one_relevant_line(
        "CRITICAL: the authentication bug is in login.py where the token validation check is missing.",
    )
    # dict/shorthand off so the surviving sentence isn't reworded ("authentication" -> "auth"),
    # isolating exactly what select_relevant kept.
    r = process(
        text, "tool", "grep_results", "O2", redact_pii=False,
        task="find the authentication bug", dict_compress_enabled=False, shorthand_enabled=False,
    )
    assert "authentication bug is in login.py" in r["output"]


def test_no_select_without_task():
    text = _big_log_with_one_relevant_line("CRITICAL: the authentication bug is in login.py.")
    r = process(text, "tool", "grep_results", "O2", redact_pii=False)  # no task
    assert r["select_applied"] is False


def test_no_select_for_small_content():
    small = "line 1: ok\nline 2: also ok\n"
    r = process(small, "tool", "grep_results", "O2", redact_pii=False, task="find the bug")
    assert r["select_applied"] is False


def test_no_select_for_non_tool_source():
    text = _big_log_with_one_relevant_line("CRITICAL: the authentication bug is in login.py.")
    r = process(text, "llm_call", "assistant_response", "O2", redact_pii=False, task="find the authentication bug")
    assert r["select_applied"] is False


def test_select_runs_from_o1_and_never_at_o0():
    # Oversized tool output is selected at O1 and above; O0 keeps tool output whole (docs/compression.md).
    text = _big_log_with_one_relevant_line("CRITICAL: the authentication bug is in login.py.")
    o0 = process(text, "tool", "grep_results", "O0", redact_pii=False, task="find the authentication bug")
    assert o0["select_applied"] is False and o0["select_skip"] == "the level keeps the whole output"
    r = process(text, "tool", "grep_results", "O1", redact_pii=False, task="find the authentication bug")
    assert r["select_applied"] is True
    o2 = process(text, "tool", "grep_results", "O2", redact_pii=False, task="find the authentication bug")
    assert r["tokens_saved_by_select"] == o2["tokens_saved_by_select"] > 0  # the same selection at any level


def test_code_content_never_gets_selected_even_with_oversized_task():
    # Large, valid Python-looking content classified as "code" must never
    # go through sentence-dropping selection, no matter how large.
    lines = [f"def func_{i}():\n    return {i}\n" for i in range(600)]
    text = "import os\nclass Placeholder:\n    pass\n" + "\n".join(lines)
    r = process(
        text, "tool", "read_file", "O2", redact_pii=False,
        task="find the authentication function", dict_compress_enabled=False, shorthand_enabled=False,
    )
    assert r["content_type"] == "code"
    assert r["select_applied"] is False
    assert r["output"].strip() == text.strip()
