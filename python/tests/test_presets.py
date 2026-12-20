"""Presets: the table is the core's (cc_safety::instance_settings); `aq up --preset` and `aq quickstart --preset` take their choices
from it, show what changes before anything starts, and refuse a shared preset on a loopback + embedded-database machine."""
from __future__ import annotations

import argparse

import pytest

from context_compiler import _core, local_stack as ls


def _parse(cmd, *argv):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command")
    ls.add_arguments(sub)
    return ap.parse_args([cmd, *argv])


@pytest.fixture()
def started(monkeypatch, tmp_path):
    """`up` is observed, never run."""
    seen = []

    def fake_up(o, out=print):
        seen.append(o)
        return {"home": str(tmp_path), "dashboard": {"url": "http://127.0.0.1:8741"}, "proxy": {"url": "http://127.0.0.1:8760", "upstream": "u"},
                "pg": {"where": "embedded"}, "workspace_name": "Default", "workspace": "ws_default"}

    monkeypatch.setattr(ls, "up", fake_up)
    for k in ("CC_DEPLOYMENT_MODE", "CC_GOVERNANCE_MODE", "CC_EGRESS_STRICT", "CC_COMPLIANCE_FRAMEWORKS"):
        monkeypatch.delenv(k, raising=False)
    return seen


def test_choices_come_from_the_core_and_include_the_aliases():
    names = list(_core.onboarding_preset_choices())
    assert names[:4] == ["solo", "team", "org", "regulated"]
    assert {"local-dev", "single-team", "shared-production"} <= set(names)
    for cmd in ("up", "quickstart"):
        assert _parse(cmd, "--preset", "local-dev").preset == "local-dev"
        with pytest.raises(SystemExit):
            _parse(cmd, "--preset", "enterprise")
    assert _parse("up").preset is None


def test_the_core_preset_carries_what_the_stack_needs():
    r = _core.onboarding_preset("regulated")
    assert (r["governance"], r["audit_protect"], r["egress"], r["mode"]) == ("enforce", True, "strict", "hybrid")
    assert ("CC_EGRESS_STRICT", "1") in r["env"]
    assert _core.onboarding_preset("local-dev")["id"] == "solo"
    with pytest.raises(ValueError, match="regulated"):
        _core.onboarding_preset("enterprise")


def test_up_preset_shows_the_diff_before_it_starts_anything(started, tmp_path):
    lines = []
    rc = ls.run_up(_parse("up", "--preset", "solo", "--home", str(tmp_path)), lines.append)
    text = "\n".join(lines)
    assert rc == 0 and len(started) == 1
    assert text.index("preset solo") < text.index("AgentQila is up")
    assert "CC_GOVERNANCE_MODE: (unset) -> observe" in text
    o = started[0]
    assert (o.mode, o.governance) == ("proxy", "observe")
    assert o.extra_env["CC_COMPLIANCE_FRAMEWORKS"] == "off" and o.extra_env["CC_EGRESS_STRICT"] == "0"


def test_the_diff_names_only_what_differs_from_the_current_settings(started, tmp_path, monkeypatch):
    monkeypatch.setenv("CC_GOVERNANCE_MODE", "observe")
    lines = []
    ls.run_up(_parse("up", "--preset", "solo", "--home", str(tmp_path)), lines.append)
    assert "CC_GOVERNANCE_MODE" not in "\n".join(lines)


@pytest.mark.parametrize("preset", ["team", "org", "regulated", "single-team", "shared-production"])
def test_a_shared_preset_on_loopback_with_the_embedded_database_is_refused_with_the_reason(started, tmp_path, preset):
    lines = []
    rc = ls.run_up(_parse("up", "--preset", preset, "--home", str(tmp_path)), lines.append)
    text = "\n".join(lines)
    assert rc == 1 and started == []  # nothing started
    assert "loopback" in text and "embedded database" in text and "--preset solo" in text
    assert "Nothing was started" in text


def test_a_shared_preset_is_refused_on_loopback_even_with_an_external_database(started, tmp_path):
    lines = []
    rc = ls.run_up(_parse("up", "--preset", "team", "--dsn", "postgresql://u@h/db", "--home", str(tmp_path)), lines.append)
    text = "\n".join(lines)
    assert rc == 1 and started == [] and "loopback" in text and "embedded database" not in text
    assert "postgresql://" not in text  # the DSN is never printed


def test_an_explicit_mode_wins_over_the_presets_mode(started, tmp_path):
    ls.run_up(_parse("up", "--preset", "solo", "--mode", "embedded", "--home", str(tmp_path)), lambda *_: None)
    assert started[0].mode == "embedded"


def test_up_without_a_preset_behaves_as_before(started, tmp_path):
    lines = []
    assert ls.run_up(_parse("up", "--home", str(tmp_path)), lines.append) == 0
    assert "preset" not in "\n".join(lines) and started[0].extra_env == {}
