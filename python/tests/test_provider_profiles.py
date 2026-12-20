"""Provider profile registry through the Python binding: the shared conformance fixture (also run by Rust and Node),
the operator file at load, the previous-good-set rule, and the host check the proxy and the embedded wrappers carry.
The decisions are Rust's (`cc-policy::providers`); these tests only check that the binding carries them."""
import json
from pathlib import Path

import pytest

from context_compiler import _core

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "provider_profiles.json").read_text(encoding="utf-8"))
ROW_KEYS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens", "output_tokens")


@pytest.fixture(autouse=True)
def _builtin_table():
    _core.providers_reset()
    yield
    _core.providers_reset()


@pytest.mark.parametrize("case", FIXTURE["detect"], ids=lambda c: c["target"] or "empty")
def test_host_detection_matches_the_fixture(case):
    got = json.loads(_core.providers_detect(case["target"]))
    assert got["status"] == case["status"]
    for key in ("profile", "family", "wire_api"):
        if key in case:
            assert got[key] == case[key]
    refused = _core.providers_check(case["target"])
    assert refused == (None if case["status"] in ("profile", "local") else
                       "provider_disabled" if case["status"] == "disabled" else "unsupported_provider")


@pytest.mark.parametrize("case", FIXTURE["load"], ids=lambda c: c["name"])
def test_operator_tables_match_the_fixture(case):
    audit = json.loads(_core.providers_load(json.dumps(case["text"])))
    assert audit["ok"] is case["ok"]
    if case["ok"]:
        assert audit["added"] == case["added"] and audit["overridden"] == case["overridden"]
        d = case["then_detect"]
        got = json.loads(_core.providers_detect(d["target"]))
        assert got["status"] == d["status"] and got["profile"] == d["profile"]
    else:
        assert {i["code"] for i in audit["issues"]} >= set(case["codes"])
        assert json.loads(_core.providers_detect("https://llm.acme.corp"))["status"] == "unknown"  # table unchanged


@pytest.mark.parametrize("case", FIXTURE["usage"], ids=lambda c: c["name"])
def test_usage_rows_match_the_fixture(case):
    row = json.loads(_core.usage_row_profile(case["profile"], "m", json.dumps(case["usage"])))
    assert {k: row[k] for k in ROW_KEYS} == case["row"]


def test_usage_errors_are_fixed_codes():
    with pytest.raises(ValueError, match="bad_profile"):
        _core.usage_row_profile("sk-secret", "m", "{}")
    with pytest.raises(ValueError, match="bad_usage"):
        _core.usage_row_profile("openai", "m", "sk-secret")


def test_a_refused_load_keeps_the_previous_good_table_and_audits_without_content():
    good = {"schema": "cc.providers/1", "profiles": [FIXTURE["load"][0]["text"]["profiles"][0]]}
    assert json.loads(_core.providers_load(json.dumps(good)))["ok"] is True
    bad = {"profiles": [{"id": "x", "family": "sk-ant-api03-LEAK", "hosts": ["x.corp"]}]}
    audit = _core.providers_load(json.dumps(bad))
    assert json.loads(audit)["ok"] is False and "LEAK" not in audit
    assert json.loads(_core.providers_detect("https://llm.acme.corp"))["profile"] == "acme"
    assert _core.providers_audit() == audit
    sources = {p["id"]: p["source"] for p in json.loads(_core.providers_effective())["profiles"]}
    assert sources["acme"] == "operator" and sources["openai"] == "builtin"


def test_the_operator_file_loads_from_a_path_in_json_and_yaml(tmp_path):
    row = FIXTURE["load"][0]["text"]["profiles"][0]
    j = tmp_path / "p.json"
    j.write_text(json.dumps({"schema": "cc.providers/1", "profiles": [row]}), encoding="utf-8")
    assert json.loads(_core.providers_load_file(str(j)))["added"] == ["acme"]
    _core.providers_reset()
    y = tmp_path / "p.yaml"
    y.write_text("profiles:\n  - id: acme\n    family: openai_chat\n    hosts: [llm.acme.corp]\n"
                 "    auth: {kind: bearer}\n    usage: {input: [prompt_tokens], output: [completion_tokens]}\n",
                 encoding="utf-8")
    assert json.loads(_core.providers_load_file(str(y)))["added"] == ["acme"]
    assert json.loads(_core.providers_load_file(str(tmp_path / "missing.json")))["issues"][0]["code"] == "file_unreadable"
    assert json.loads(_core.providers_detect("https://llm.acme.corp"))["profile"] == "acme"


def test_a_profile_cannot_disable_a_control():
    for control in ("scan", "redact", "pii", "moderation", "guard", "tool_gate", "budget", "secrets", "compression"):
        row = dict(FIXTURE["load"][0]["text"]["profiles"][0], **{control: False})
        audit = json.loads(_core.providers_load(json.dumps({"profiles": [row]})))
        assert audit["ok"] is False and audit["issues"][0]["code"] == "control_disable_attempt", control


def test_adding_a_compatible_provider_needs_no_code_change():
    assert _core.providers_check("https://llm.acme.corp/v1") == "unsupported_provider"
    _core.providers_load(json.dumps(FIXTURE["load"][0]["text"]))
    assert _core.providers_check("https://llm.acme.corp/v1") is None
    row = json.loads(_core.usage_row_profile("acme", "m", json.dumps({"prompt_tokens": 9, "completion_tokens": 2})))
    assert (row["input_tokens"], row["output_tokens"]) == (9, 2)
