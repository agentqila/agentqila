"""The shared human_turn cases (fixtures/human_turn_cases.json, also replayed by crates/cc-runs/tests/human_turn.rs)
through the Python binding, and turn_task's prompt kind."""
import json
from pathlib import Path

import pytest

from context_compiler import runs

CASES = json.loads((Path(__file__).parent / "fixtures" / "human_turn_cases.json").read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_shared_human_turn_cases(case):
    got = runs.human_turn(case["messages"])
    assert (list(got) if got is not None else None) == case["expect"]
    text, _kind = runs.turn_task(case["messages"])
    assert text == (case["expect"][1] if case["expect"] else "")


def test_turn_task_kind_names_who_wrote_the_latest_prompt():
    agent = "Another Claude session sent a message: <cross-session-message from=\"p\">go</cross-session-message>"
    assert runs.turn_task([{"role": "user", "content": agent}]) == ("", "agent_message")
    assert runs.turn_task([{"role": "user", "content": "do it"}], True) == ("do it", "subagent")
    assert runs.turn_task([]) == ("", "none")
