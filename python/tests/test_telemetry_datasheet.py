"""The data sheet a security reviewer signs off: rendered from the Rust catalog, committed, never drifting, and
honest about the second way data leaves (notification channels the user configures)."""
import json
from pathlib import Path

from context_compiler import _core, cli
from context_compiler.telemetry_catalog import FACTS_JSON, catalog

DOC = Path(__file__).resolve().parents[2] / "docs" / "telemetry-datasheet.md"


def _render(fmt="md"):
    return _core.telemetry_datasheet(FACTS_JSON, fmt)


def test_committed_datasheet_matches_the_catalog():
    assert DOC.exists(), "generate it: python -m context_compiler.cli telemetry datasheet --output ../docs/telemetry-datasheet.md"
    assert DOC.read_text(encoding="utf-8").replace("\r\n", "\n") == _render("md")


def test_sheet_states_its_scope_and_the_notification_channel():
    md = _render("md")
    assert "## Scope" in md and "proxy only" in md and "RuntimeGuard" in md
    assert "## Notification channels (configured by you, outside this catalog)" in md
    for word in ("rule's name and id", "raw session", "matched metric values", "run's dashboard URL"):
        assert word in md, word
    for line in catalog()["never_leaves"]:
        assert line in md
    never = md.split("## What never leaves", 1)[1].split("## Notification channels", 1)[0]
    assert "session ids" in never and "Names of custom guard rules (sent as `custom`)" in never
    assert "`cc.guard.rule_name`" in never and "`cc.run.tags`" in never  # catalogued local_only, never exported


def test_json_is_complete():
    d = json.loads(_render("json"))
    assert d["catalog_version"] >= 3 and len(d["fields"]) == len(catalog()["fields"])
    assert {"name", "signal", "kind", "export_class", "level", "description", "values"} <= set(d["fields"][0])
    assert d["never_leaves"] == catalog()["never_leaves"] and d["notification_channels"]


def test_cli_prints_and_writes_utf8_with_lf(tmp_path, capsys):
    assert cli.main(["telemetry", "datasheet", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["catalog_version"] >= 3
    out = tmp_path / "ds.md"
    assert cli.main(["telemetry", "datasheet", "--output", str(out)]) == 0
    raw = out.read_bytes()
    assert raw.decode("utf-8") == _render("md") and b"\r\n" not in raw
