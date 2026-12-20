"""Shared fixture python/tests/fixtures/output_split.json: Rust (crates/cc-rules/tests/output_split_fixture.rs) and
Python read the same cases through the same `_core` functions."""
import json
from pathlib import Path

import pytest

from context_compiler.llm_usage import harness_of, output_split

FX = json.loads((Path(__file__).parent / "fixtures" / "output_split.json").read_text(encoding="utf-8"))


def test_fixture_matches_rust():
    for c in FX["cases"]:
        from context_compiler import _core
        got = json.loads(_core.split_output(c["family"], c["usage_json"], json.dumps(c["blocks"])))
        assert got == c["expect"], c["name"]
        try:
            usage = json.loads(c["usage_json"])
        except ValueError:
            usage = None
        assert output_split(c["family"], usage, c["blocks"]) == c["expect"], c["name"]


def test_harness_fixture():
    for h in FX["harness"]:
        assert harness_of(h["ua"]) == h["label"], h["ua"]


def test_non_dict_usage_is_none():
    z = {"thinking_tokens": 0, "text_tokens": 0, "tool_tokens": 0, "output_split_basis": "none"}
    assert output_split("anthropic", None, {"text": 5}) == z
    assert output_split("anthropic", [1], {}) == z


def test_harness_of_non_string_and_long():
    assert harness_of(None) == "other"
    assert harness_of("claude-cli " * 100) == "other"

def test_output_timing_binding():
    from context_compiler import _core
    rows = [{"measured": {"thinking_ms": 5, "answer_ms": 6, "tool_request_ms": 7}, "split": None, "tokens_per_s": None},
            {"measured": None, "split": {"thinking": 500, "text": 125, "tool": 25}, "tokens_per_s": 50.0},
            {"measured": None, "split": None, "tokens_per_s": 50.0}]
    got = json.loads(_core.output_timing(json.dumps(rows)))
    assert got == [{"thinking_ms": 5, "answer_ms": 6, "tool_request_ms": 7, "basis": "measured"},
                   {"thinking_ms": 10000, "answer_ms": 2500, "tool_request_ms": 500, "basis": "estimated"},
                   {"thinking_ms": None, "answer_ms": None, "tool_request_ms": None, "basis": "none"}]
    # no measured speed: the model family's default (haiku 100, opus 30 tok/s), not 'other' 40
    fb = [{"split": {"thinking": 300, "text": 0, "tool": 0}, "tokens_per_s": None, "model": m}
          for m in ("claude-haiku-4-5", "claude-opus-4-1")]
    assert [r["thinking_ms"] for r in json.loads(_core.output_timing(json.dumps(fb)))] == [3000, 10000]
    assert _core.median_speed(json.dumps([[10, 1000.0], [30, 1000.0], [20, 1000.0]]), 3) == 20.0
    assert _core.median_speed("[]", 20) is None
    with pytest.raises(ValueError):
        _core.output_timing("not json")
