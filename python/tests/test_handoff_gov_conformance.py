"""The cc-handoff-gov conformance cases (crates/cc-handoff-gov/tests/conformance/*.json) through the Python binding:
the same outcomes as the Rust runner (crates/cc-handoff-gov/tests/conformance.rs). The step language is documented
at the top of that file."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from context_compiler import _core

CASES = sorted((Path(__file__).resolve().parents[2] / "crates" / "cc-handoff-gov" / "tests" / "conformance").glob("*.json"))


def _pointer(value, pointer: str):
    for part in [p for p in pointer.split("/") if p != ""]:
        value = value[int(part)] if isinstance(value, list) else value[part]
    return value


def _set_pointer(value, pointer: str, new) -> None:
    parts = [p for p in pointer.split("/") if p != ""]
    parent = _pointer(value, "/" + "/".join(parts[:-1])) if len(parts) > 1 else value
    last = parts[-1]
    if isinstance(parent, list):
        parent[int(last)] = new
    else:
        parent[last] = new


def _deref(variables: dict, ref: dict):
    base = variables[ref["$item"]]
    return json.loads(json.dumps(_pointer(base, ref["pointer"]) if "pointer" in ref else base))


def _run(case: dict, name: str) -> None:
    policy = None if case["policy"] is None else json.dumps(case["policy"])
    g = _core.HandoffGovernor(json.dumps(case["config"]), bytes.fromhex(case["key_hex"]), policy)
    variables: dict = {}
    sealed: list = []  # every content string the case seals: no decision record may hold one
    for i, step in enumerate(case["steps"]):
        at = f"{name} step {i}"
        now = step.get("now", 0)
        if "seal" in step:
            draft = dict(step["seal"])
            draft["items"] = [_deref(variables, it) if "$item" in it else it for it in draft["items"]]
            sealed.extend(it["content"] for it in draft["items"] if isinstance(it.get("content"), str))
            if "error" in step:
                with pytest.raises(ValueError) as e:
                    g.seal(json.dumps(draft), now)
                assert str(e.value).split(":")[0] == step["error"], at
            else:
                variables[step["as"]] = json.loads(g.seal(json.dumps(draft), now))
        elif "modify" in step:
            value = json.loads(json.dumps(variables[step["modify"]]))
            for pointer, new in step["set"].items():
                _set_pointer(value, pointer, new)
            variables[step["as"]] = value
        elif "import" in step:
            src = step["import"]
            package = json.dumps(variables[src] if isinstance(src, str) else src["raw"])
            d = json.loads(g.import_package(package, step["recipient"], now))
            e = step["expect"]
            assert d["verdict"] == e["verdict"] == d["record"]["verdict"], at
            if "verified" in e:
                assert d["record"]["verified"] is e["verified"], at
            assert [r["code"] for r in d["record"]["reasons"]] == e["reasons"], at
            if "rules" in e:
                assert [f"{r['rule_id']}@{r['rule_version']}" for r in d["record"]["reasons"]] == e["rules"], at
            released = "\n".join(it["content"] for it in d["items"])
            for s in e.get("released_contains", []):
                assert s in released, (at, s)
            for s in e.get("released_excludes", []):
                assert s not in released, (at, s)
            record = json.dumps(d["record"])
            for s in e.get("record_excludes", []):
                assert s not in record, (at, s)
            for c in sealed:
                assert c not in record, (at, "record holds sealed content", c)
            if "label_present" in e:
                assert any(e["label_present"] in o["labels"] for o in d["record"]["items"]), at
            if d["verdict"] == "block":
                assert d["items"] == [] and d["vault_entries"] == [], at
            if "as" in step:
                variables[step["as"]] = d["items"]
        elif "compress" in step:
            item = _deref(variables, step["compress"])
            variables[step["as"]] = json.loads(g.compress_item(json.dumps(item), step["level"]))
        else:
            raise AssertionError(f"{at}: unknown step")


@pytest.mark.parametrize("path", CASES, ids=lambda p: p.name)
def test_case(path):
    _run(json.loads(path.read_text(encoding="utf-8")), path.name)


def test_every_rust_case_is_replayed():
    names = {p.name for p in CASES}
    assert {"01_allowed.json", "02_redacted.json", "03_blocked.json", "04_i7_inheritance.json",
            "05_i8_no_release_after_block.json", "06_legacy_local.json", "07_legacy_shared.json",
            "08_precedence.json", "09_legacy_does_not_burn_replay.json"} <= names
