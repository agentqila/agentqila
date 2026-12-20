"""The outcome-evaluation docs and the CI example (plan 2026-11-07, Task 8): the workflow parses, every flag it and the
guide use exists in the CLI parser, and the guide keeps its honest labels."""
from __future__ import annotations

import argparse
import re
import shlex
from pathlib import Path

import pytest

from context_compiler import eval_cli

DOCS = Path(__file__).resolve().parents[2] / "docs"
WORKFLOW = DOCS / "examples" / "github-actions-eval.yml"


def _parser():
    p = argparse.ArgumentParser()
    eval_cli.register(p.add_subparsers(dest="command"))
    return p


def _eval_commands(text: str):
    """(subcommand, [flags]) for every `agentqila eval <sub> ...` in a block of shell text (folded lines joined)."""
    joined = re.sub(r"\\s*\n", " ", text)
    for line in joined.splitlines():
        line = line.strip()
        if "agentqila eval" not in line:
            continue
        toks = shlex.split(line[line.index("agentqila eval"):].replace('"${{', '"X').replace('}}"', '"'), posix=True)
        yield toks[2], [t for t in toks[3:] if t.startswith("--")]


def test_the_example_workflow_parses_and_has_the_expected_shape():
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert set(doc["jobs"]) == {"eval", "eval-judged"}
    assert "pull_request" in doc[True] or "pull_request" in doc.get("on", {})  # PyYAML reads the key `on` as True
    runs = [s["run"] for j in doc["jobs"].values() for s in j["steps"] if "run" in s]
    assert any("agentqila eval run" in r for r in runs)
    assert doc["jobs"]["eval-judged"]["if"] == "github.event_name != 'pull_request'", "a judge never runs on a pull request"


def test_every_flag_in_the_example_workflow_exists_in_the_cli():
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    parser = _parser()
    seen = 0
    for job in doc["jobs"].values():
        for step in job["steps"]:
            for sub, flags in _eval_commands(step.get("run", "")):
                known = eval_cli.known_flags(parser, "eval", sub)
                assert flags and set(flags) <= known, (sub, set(flags) - known)
                seen += len(flags)
    assert seen > 10


def test_every_flag_in_the_guide_exists_in_the_cli():
    text = (DOCS / "eval.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```bash\n(.*?)```", text, re.S)
    parser = _parser()
    cmds = [c for b in blocks for c in _eval_commands(b)]
    assert len(cmds) >= 3
    for sub, flags in cmds:
        assert set(flags) <= eval_cli.known_flags(parser, "eval", sub), (sub, flags)
    inline = set(re.findall(r"`(--[a-z][a-z-]+)", text))
    every = set().union(*(eval_cli.known_flags(parser, "eval", s) for s in ("run", "compare", "import", "export", "datasets", "gate", "baseline")))
    assert inline <= every, inline - every


def test_the_guide_states_the_privacy_rules_exit_codes_and_what_is_not_built():
    text = (DOCS / "eval.md").read_text(encoding="utf-8")
    for needle in ("eval.judge_content", "Sealed", "judge_refused_sealed", "[REDACTED_SECRET_1]", "within noise", "numbers only",
                   "CC_EVAL_RUN_CAP_USD", "No default judge", "quality_ab gate", "Not built yet", "heuristic".capitalize()):
        assert needle in text, needle
    for code in ("| 0 |", "| 1 |", "| 2 |", "| 3 |"):
        assert code in text
    assert "never as \"no\n  change\"" in text or 'never as "no change"' in text.replace("\n  ", " ")


def test_ci_doc_links_the_guide_and_the_example():
    text = (DOCS / "ci.md").read_text(encoding="utf-8")
    assert "eval.md" in text and "examples/github-actions-eval.yml" in text
