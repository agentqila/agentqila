"""The cc-shape conformance cases through the Python binding: the same outcomes as the Rust runner
(crates/cc-shape/tests/conformance.rs) and the Node runner (sdk/nodejs/test/shape-conformance.test.js).

Each case is {name, op, in, out}; the answer must contain every key of out (nested objects the same way; arrays and
scalars exactly). `in.raw` is sent as that exact text in place of the body; errors answer {"error": code}."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from context_compiler import _core

ROOT = Path(__file__).resolve().parents[2]
GROUPS = (
    "crates/cc-shape/tests/conformance/slots",
    "crates/cc-shape/tests/conformance/reply",
    "crates/cc-shape/tests/conformance/moderation",
    "crates/cc-shape/tests/conformance/vault",
    "crates/cc-shape/tests/conformance/guard",
    "crates/cc-shape/tests/conformance/compress",
    "crates/cc-shape/tests/conformance/notice",
    "crates/cc-shape/tests/conformance/turn",
    "crates/cc-shape/tests/conformance/tools",
    "crates/cc-shape/tests/conformance/conv",
    "crates/cc-shape/tests/conformance/responses_route",
    "crates/cc-shape/tests/conformance/responses_slots",
    "crates/cc-shape/tests/conformance/responses_reply",
    "crates/cc-shape/tests/conformance/responses_moderation",
    "crates/cc-shape/tests/conformance/responses_vault",
    "crates/cc-shape/tests/conformance/responses_guard",
    "crates/cc-shape/tests/conformance/responses_compress",
    "crates/cc-shape/tests/conformance/responses_notice",
    "crates/cc-shape/tests/conformance/responses_turn",
    "crates/cc-shape/tests/conformance/responses_tools",
    "crates/cc-shape/tests/conformance/responses_conv",
    "crates/cc-shape/tests/conformance/responses_unknown",
    "crates/cc-shape/tests/conformance/cohere_chat",
    "crates/cc-shape/tests/conformance/gemini",
)
CASES = [p for g in GROUPS for p in sorted((ROOT / g).glob("*.json"))]

# op -> (binding function, the field that carries the document)
VIEWS = {
    "slots": (_core.shape_slots, "body"),
    "compress_slots": (_core.shape_compress_slots, "body"),
    "scan_only_slots": (_core.shape_scan_only_slots, "body"),
    "guard_pieces": (_core.shape_guard_pieces, "body"),
    "moderation_pieces": (_core.shape_moderation_pieces, "body"),
    "vault_slots": (_core.shape_vault_slots, "body"),
    "reply_slots": (_core.shape_reply_slots, "reply"),
    "tool_events": (_core.shape_tool_events, "body"),
    "conversation_key_input": (_core.shape_conversation_key_input, "body"),
}


def _contains(got, want) -> bool:
    if isinstance(want, dict):
        return isinstance(got, dict) and all(k in got and _contains(got[k], v) for k, v in want.items())
    if isinstance(want, list):
        return isinstance(got, list) and len(got) == len(want) and all(_contains(a, b) for a, b in zip(got, want))
    if isinstance(want, bool) or isinstance(got, bool):
        return got is want
    return got == want


def _err(f):
    try:
        return f()
    except ValueError as e:
        return {"error": str(e)}


def _doc(i: dict, field: str) -> str:
    return i["raw"] if "raw" in i else json.dumps(i[field], ensure_ascii=False)


def _run(op: str, i: dict):
    if op in VIEWS:
        f, field = VIEWS[op]
        return _err(lambda: json.loads(f(i["family"], _doc(i, field))))
    if op == "starts_turn":
        return _err(lambda: _core.shape_starts_turn(i["family"], _doc(i, "body")))
    if op == "add_moderation_notice":
        return _err(lambda: json.loads(_core.shape_add_moderation_notice(i["family"], _doc(i, "body"), i["text"])))
    if op == "route":
        return _core.shape_route(i["method"], i["path"])
    if op == "try_slots":
        return _err(lambda: json.loads(_core.shape_try_slots(i["family"], _doc(i, "body"))))
    if op == "set_slots":
        return _err(lambda: json.loads(_core.shape_set_slots(_doc(i, "body"), json.dumps(i["edits"]))))
    raise AssertionError(f"unknown op {op}")


def test_there_are_cases():
    assert len(CASES) >= 170


@pytest.mark.parametrize("path", CASES, ids=lambda p: f"{p.parent.name}/{p.stem}")
def test_case(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    got = _run(case["op"], case["in"])
    assert _contains(got, case["out"]), f"{case['name']}: got {json.dumps(got)[:2000]}"
