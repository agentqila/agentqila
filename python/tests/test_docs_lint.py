"""The public documentation lint (scripts/check_docs.py): the docs pass it, and it catches what it promises to."""
from __future__ import annotations

import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("check_docs", REPO / "scripts" / "check_docs.py")
check_docs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_docs)


def test_public_docs_pass_the_lint():
    assert check_docs.run() == []


def test_a_broken_link_and_a_missing_heading_are_reported(tmp_path, monkeypatch):
    (tmp_path / "other.md").write_text("# Real heading\n", encoding="utf-8")
    page = tmp_path / "page.md"
    page.write_text("[ok](other.md#real-heading) [gone](nope.md) [bad](other.md#missing) [web](https://x.y/z)\n"
                    "```text\n[inside](fence-is-ignored.md)\n```\n", encoding="utf-8")
    monkeypatch.setattr(check_docs, "ROOT", tmp_path)
    errors: list = []
    check_docs.check_links(page, errors, {})
    assert len(errors) == 2
    assert any("nope.md" in e for e in errors) and any("#missing" in e for e in errors)


def test_commands_naming_missing_things_are_reported():
    scripts, subs = check_docs.pyproject_scripts(), check_docs.cli_subcommands()
    root = check_docs.ROOT
    bad = [
        ["python", "demo/no_such_proxy.py"],
        ["context-compiler", "no-such-subcommand"],
        ["cc-missing", "init"],
        ["docker", "compose", "-f", "no-such-compose.yml", "up"],
        ["docker", "compose", "up", "no-such-service"],
        ["sh", "deploy/prod/no-such.sh"],
        ["cd", "no-such-dir"],
    ]
    for tokens in bad:
        errors: list = []
        check_docs.check_command(tokens, root, "t:1", errors, scripts, subs)
        assert errors, tokens
    good = [
        ["python", "proxy/cc_proxy.py"],
        ["context-compiler", "doctor", "--json"],
        ["cc-dashboard", "--port", "8741"],
        ["docker", "compose", "up", "postgres", "dashboard"],
        ["sh", "deploy/prod/init-secrets.sh"],
    ]
    for tokens in good:
        errors = []
        check_docs.check_command(tokens, root, "t:1", errors, scripts, subs)
        assert errors == [], (tokens, errors)


def test_planned_blocks_are_allowed_only_on_the_quick_start_page(tmp_path, monkeypatch):
    scripts, subs = check_docs.pyproject_scripts(), check_docs.cli_subcommands()
    monkeypatch.setattr(check_docs, "ROOT", tmp_path)
    page = tmp_path / "other.md"
    page.write_text("```bash planned\ncc init\n```\n", encoding="utf-8")
    errors: list = []
    check_docs.check_blocks(page, errors, scripts, subs)
    assert errors and "planned" in errors[0]
