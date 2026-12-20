"""The shared `decide` fixtures (fixtures/decide/*.json) through the Python binding: the same files the Rust runner
(crates/cc-catalog/tests/decide_fixtures.rs) and the Node runner replay; the binding carries JSON, the core decides."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from context_compiler import _core

DIR = Path(__file__).resolve().parents[2] / "fixtures" / "decide"


def contains(got, want) -> bool:
    if isinstance(want, dict):
        return isinstance(got, dict) and all(k in got and contains(got[k], v) for k, v in want.items())
    return got == want


CASES = [(f.name, c) for f in sorted(DIR.glob("*.json")) for c in json.loads(f.read_text(encoding="utf-8"))["cases"]]


def test_fixtures_are_present():
    assert len({n for n, _ in CASES}) >= 5 and len(CASES) >= 90


@pytest.mark.parametrize("file,case", CASES, ids=[f"{n}:{c['name']}" for n, c in CASES])
def test_fixture(file, case):
    got = json.loads(_core.catalog_decide(json.dumps(case["request"])))
    assert contains(got, case["expect"]), got
