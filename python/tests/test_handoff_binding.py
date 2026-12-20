import json
from pathlib import Path

import pytest

from context_compiler import _core

FIXTURE = Path(__file__).resolve().parents[2] / "crates/cc-handoff/tests/fixtures/session/s1.jsonl"


def test_handoff_report_fixture():
    d = json.loads(_core.handoff_report(str(FIXTURE)))
    assert len(d["report"]["handoffs"]) == 2
    assert isinstance(d["session"]["agents"], list) and d["session"]["agents"]
    assert "stats" in d["session"]


def test_handoff_report_missing_file_raises_value_error():
    with pytest.raises(ValueError):
        _core.handoff_report(str(FIXTURE.parent / "nope.jsonl"))
