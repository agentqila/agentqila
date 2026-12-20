"""process() reports what each pass did, for the execution trace."""
from context_compiler._core import process

LOG = "\n".join(f'INFO:     localhost:{5000 + i} - "GET /api/spans?limit=20 HTTP/1.1" 200 OK' for i in range(50))


def _big_log(n=1200):
    lines = [f"line {i}: unrelated log entry about something else entirely, nothing to do with it." for i in range(n)]
    lines.insert(n // 2, "CRITICAL: the authentication bug is in login.py where the token check is missing.")
    return "\n".join(lines)


def test_log_collapse_reports_line_counts():
    r = process(LOG, "tool", "Bash", "O2", redact_pii=False, dict_compress_enabled=False, shorthand_enabled=False)
    assert r["extract_applied"] == "log_collapse"
    assert r["extract_lines_before"] == 50
    assert 0 < r["extract_lines_after"] < 50
    assert r["tokens_before_extract"] == r["input_tokens"]


def test_select_skip_reasons():
    small = "some tool output line\n" * 5
    assert process(small, "tool", "Read", "O2", task="find x")["select_skip"] == "under 6000 tokens"
    assert process(small, "tool", "Read", "O2")["select_skip"] == "no task"
    assert process(small, "llm_call", "user_message", "O2", task="x")["select_skip"] == "not tool output"
    assert process(small, "tool", "Read", "O1", task="x")["select_skip"] == "under 6000 tokens"  # O1 and above
    # O0 keeps tool output whole (the level contract, docs/compression.md)
    assert process(small, "tool", "Read", "O0", task="x")["select_skip"] == "the level keeps the whole output"
    r = process(small, "tool", "Read", "O2", task="x")
    assert r["select_applied"] is False and r["select_ms"] >= 0


def test_select_applied_has_empty_skip():
    r = process(_big_log(), "tool", "grep_results", "O2", redact_pii=False, task="find the authentication bug")
    assert r["select_applied"] is True and r["select_skip"] == "" and r["tokens_saved_by_select"] > 0


def test_never_grow_flag_false_when_output_not_larger():
    # An input the pipeline gains nothing on comes back as the exact input bytes (db07a09eb): that is a revert, flagged.
    r = process("ok", "llm_call", "user_message", "O2")
    assert r["never_grow_reverted"] is True and r["output"] == "ok" and r["compile_method"] == "passthrough"
    # An input it does shrink is kept, and the flag stays false.
    r = process(_big_log(), "tool", "grep_results", "O2", redact_pii=False, task="find the authentication bug")
    assert r["never_grow_reverted"] is False and r["output_tokens"] < r["input_tokens"]


def test_never_grow_revert_path_returns_input_unchanged():
    # Short inputs are where compiler framing adds tokens; find one that grows.
    candidates = ["a", "ok", "x = 1", "hi there", "def f(): pass", "1", "yes", "a b", "# t", "{}"]
    for src in ("rag", "llm_call"):
        for text in candidates:
            r = process(text, src, "chunk", "O3")
            if r["never_grow_reverted"]:
                assert r["output"] == text
                assert r["compile_method"] == "passthrough"
                return
    raise AssertionError("no candidate forced the never-grow revert; extend candidates")
