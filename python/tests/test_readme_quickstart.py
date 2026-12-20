"""The README opens with one command: install, then `aq quickstart`; the three modes and the other commands come after."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _readme() -> str:
    return (ROOT / "README.md").read_text(encoding="utf-8")


def test_readme_quickstart_first_command():
    text = _readme()
    block = re.search(r"```(?:bash|sh|shell)\n(.*?)```", text, re.S)
    assert block, "README has no code block"
    commands = [ln.split("#")[0].strip() for ln in block.group(1).splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert commands == ['pip install "agentqila[local]"', "aq quickstart"], commands


def test_the_quick_start_says_to_use_a_wheel_until_the_first_pypi_release():
    text = _readme()
    quick = text[text.index("## Quick start"): text.index("That is the whole setup.")]
    assert "Until the first PyPI release" in quick and "wheel" in quick and "docs/releasing.md" in quick


def test_quick_start_comes_before_the_benchmarks_and_the_modes_come_after():
    text = _readme()
    quick = text.index("## Quick start")
    assert quick < text.index("## Before and after")
    assert quick < text.index("## Three ways to connect")


def test_one_package_name_in_the_install_line():
    text = _readme()
    first = text[: text.index("## Three ways to connect")]
    installs = re.findall(r"pip install [\"']?([A-Za-z0-9_.-]+)", first)
    assert installs and set(installs) == {"agentqila"}, installs
