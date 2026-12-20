"""`aq profile check|show` is the client-profile command; `aq config check|show` is a deprecated alias that still works."""
from __future__ import annotations

import json

from context_compiler.cli import main


def test_profile_check_and_show_work_without_a_deprecation(tmp_path, capsys):
    f = tmp_path / "ok.json"
    f.write_text('{"clients":{"zed":{"level":"O1"}}}', encoding="utf-8")
    assert main(["profile", "check", str(f)]) == 0
    cap = capsys.readouterr()
    assert cap.out.strip() == "ok" and "deprecated" not in cap.err
    assert main(["profile", "show", "--client", "codex"]) == 0
    cap = capsys.readouterr()
    assert json.loads(cap.out)["level"] == "O1" and "deprecated" not in cap.err


def test_profile_check_refuses_like_before(tmp_path, capsys):
    f = tmp_path / "bad.json"
    f.write_text('{"clients":{"codex":{"tools":{"mode":"off"},"guard":"off"}}}', encoding="utf-8")
    assert main(["profile", "check", str(f)]) == 2
    assert "control_disable_attempt" in capsys.readouterr().out


def test_config_check_prints_the_deprecation_naming_profile_and_still_works(tmp_path, capsys):
    f = tmp_path / "ok.json"
    f.write_text('{"clients":{"zed":{"level":"O1"}}}', encoding="utf-8")
    assert main(["config", "check", str(f)]) == 0
    cap = capsys.readouterr()
    assert cap.out.strip() == "ok"  # stdout is unchanged, so scripts keep parsing it
    assert "deprecated" in cap.err and "aq profile check" in cap.err


def test_config_show_prints_the_deprecation_and_still_works(capsys):
    assert main(["config", "show", "--client", "codex"]) == 0
    cap = capsys.readouterr()
    assert json.loads(cap.out)["level"] == "O1"
    assert "aq profile show" in cap.err
