"""cloud_wiring: the detection table (data only; no cloud, no SDK needed)."""
import os

import pytest

from context_compiler import cloud_wiring as cw


def test_every_row_is_well_formed():
    ids = set()
    for row in cw.table():
        assert row["id"] not in ids
        ids.add(row["id"])
        assert row["wiring"] and set(row["wiring"]) <= set("abcde")
        assert set(row) >= {"id", "name", "packages", "env", "wiring", "snippet", "example", "note"}
        if row["wiring"] == ("e",):
            assert row["snippet"] == "", "a not-wireable runtime must not offer a snippet"


def test_detects_by_package():
    found = cw.detect(environ={}, has=lambda m: m in ("bedrock_agentcore", "strands"))
    assert [r["id"] for r in found] == ["agentcore-runtime", "strands"]


def test_nothing_installed_nothing_detected():
    assert cw.detect(environ={}, has=lambda m: False) == []


def test_detects_by_documented_env_and_never_reads_a_value():
    found = cw.detect(environ={"K_SERVICE": "svc-name-xyz", "AZURE_OPENAI_ENDPOINT": "x", "FOUNDRY_PROJECT_ENDPOINT": " "},
                      has=lambda m: False)
    assert [r["id"] for r in found] == ["cloud-run", "azure-openai"]  # a blank value does not count
    assert "svc-name-xyz" not in str(found)


def test_rows_without_code_are_never_detected_but_listed():
    found = {r["id"] for r in cw.detect(environ={}, has=lambda m: True)}
    assert not found & {"agentcore-gateway", "copilot-studio", "bedrock-agents"}
    assert cw.wiring_for("bedrock-agents") == ("e",)
    with pytest.raises(ValueError):
        cw.wiring_for("nope")


def test_examples_named_in_the_table_exist():
    root = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
    for row in cw.table():
        if row["example"]:
            assert os.path.isdir(os.path.join(root, row["example"])), row["example"]
            assert os.path.isfile(os.path.join(root, row["example"], "README.md")), row["example"]
