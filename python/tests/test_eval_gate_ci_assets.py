"""The CI assets of the regression gate (evaluation v2, E6): the workflows parse as YAML, every `agentqila eval ...`
command and flag they use exists in the CLI, the example policies pass the core's validation, no key is written into a
pipeline, and the workflow's step ordering keeps the verdict visible when the gate fails."""
from __future__ import annotations

import argparse
import json
import re
import shlex
from pathlib import Path

import pytest

from context_compiler import eval_cli
from context_compiler import eval_gate as eg

CI = Path(__file__).resolve().parents[2] / "docs" / "examples" / "ci"


def _parser():
    p = argparse.ArgumentParser()
    eval_cli.register(p.add_subparsers(dest="command"))
    return p


def _commands(text: str):
    """(subcommand [, sub-subcommand], [flags]) of every `agentqila eval ...` in shell text (folded lines joined)."""
    joined = re.sub(r"\\\s*\n", " ", text)
    for line in joined.splitlines():
        line = line.strip().lstrip("#").strip()
        if not line.startswith("agentqila eval "):
            continue
        toks = shlex.split(line.replace("${{", "X").replace("}}", ""), posix=True)
        yield toks[2:], [t for t in toks[3:] if t.startswith("--")]


def _check_commands(text: str) -> int:
    parser, seen = _parser(), 0
    for toks, flags in _commands(text):
        path = ("eval", toks[0]) + ((toks[1],) if toks[0] == "baseline" else ())
        known = eval_cli.known_flags(parser, *path) if toks[0] != "baseline" else _baseline_flags(parser, toks[1])
        assert set(flags) <= known, (toks[0], set(flags) - known)
        seen += 1
    return seen


def _baseline_flags(parser, sub):
    cur = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction)).choices["eval"]
    cur = next(a for a in cur._actions if isinstance(a, argparse._SubParsersAction)).choices["baseline"]
    cur = next(a for a in cur._actions if isinstance(a, argparse._SubParsersAction)).choices[sub]
    return {s for a in cur._actions for s in a.option_strings}


def test_the_github_workflow_parses_and_every_command_and_flag_exists():
    yaml = pytest.importorskip("yaml")
    text = (CI / "github-actions-eval-gate.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    assert "pull_request" in (doc.get(True) or doc.get("on"))
    steps = doc["jobs"]["gate"]["steps"]
    runs = "\n".join(s.get("run", "") for s in steps) + "\n" + text  # the comment block documents the pin command
    assert _check_commands(runs) >= 3
    names = [s.get("name", "") for s in steps]
    assert names.index("Keep the reports") < names.index("Fail the job when the gate failed")  # reports kept before the job fails
    gate = next(s for s in steps if s.get("id") == "gate")
    assert "set +e" in gate["run"] and "exit 0" in gate["run"] and 'code=$?' in gate["run"]
    fail = steps[-1]
    assert fail["if"] == "steps.gate.outputs.code != '0'" and "exit ${{ steps.gate.outputs.code }}" in fail["run"]
    comment = next(s for s in steps if s.get("uses", "").startswith("actions/github-script"))
    assert "head.repo.full_name == github.repository" in comment["if"]  # a fork's pull request gets no comment
    assert doc["permissions"] == {"contents": "read", "pull-requests": "write"}


def test_no_workflow_contains_a_key_or_prints_one():
    for p in CI.iterdir():
        text = p.read_text(encoding="utf-8")
        assert not re.search(r"sk-[A-Za-z0-9]{8,}|AKIA[0-9A-Z]{12}|Bearer\s+[A-Za-z0-9]{12,}|password\s*[:=]\s*\S", text, re.I), p.name
        assert "echo $JUDGE_API_KEY" not in text and "echo ${{ secrets" not in text
    gh = (CI / "github-actions-eval-gate.yml").read_text(encoding="utf-8")
    secrets = re.findall(r"\$\{\{\s*secrets\.(\w+)", gh)
    assert set(secrets) <= {"JUDGE_API_KEY"} and "--judge-key-env JUDGE_API_KEY" in gh  # the NAME of a variable, never a value


def test_the_gitlab_pipeline_parses_and_uses_real_commands():
    yaml = pytest.importorskip("yaml")
    text = (CI / "gitlab-ci-eval-gate.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    job = doc["eval-gate"]
    assert job["artifacts"]["reports"]["junit"] == "eval-gate-junit.xml" and job["artifacts"]["when"] == "always"
    assert _check_commands("\n".join(s for s in job["script"] if isinstance(s, str))) == 2


def test_the_shell_example_uses_real_commands_and_returns_the_gate_exit_code():
    text = (CI / "eval-gate.sh").read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env bash") and _check_commands(text) == 2
    assert 'exit "$code"' in text and "\r" not in text


def test_the_example_policies_are_valid_in_the_core_and_equal():
    j = eg.load_policy(str(CI / "eval-gate-policy.json"))
    assert j["min_items"] == 20 and j["required_metrics"] == ["tool_call_correctness", "trajectory_match"]
    pytest.importorskip("yaml")
    assert eg.load_policy(str(CI / "eval-gate-policy.yml")) == j
    with pytest.raises(eg.GateInputError, match="unknown key"):
        eg.policy_from_obj({**json.loads((CI / "eval-gate-policy.json").read_text()), "max_regresion": {}})


def test_pytest_ci_example_is_valid_yaml():
    yaml = pytest.importorskip("yaml")
    text = (CI / "github-actions-pytest-eval.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    steps = doc["jobs"]["eval"]["steps"]
    run = "\n".join(s.get("run", "") for s in steps)
    assert "--aq-gate" in run and "--aq-baseline" in run and "--aq-report" in run and "--aq-require-baseline" in run
    assert re.search(r"agentqila==\d", run)  # pinned
    assert "-n " not in run  # one process: see docs/eval-pytest.md for xdist
    upload = next(s for s in steps if s.get("uses", "").startswith("actions/upload-artifact"))
    assert upload["if"] == "always()"  # the report is kept when the gate fails the job
    assert doc["permissions"] == {"contents": "read"}
    assert not re.search(r"sk-[A-Za-z0-9]{8,}|password\s*[:=]\s*\S", text, re.I)
    assert {"--aq-gate", "--aq-baseline", "--aq-report", "--aq-require-baseline"} <= set(eval_pytest_options())  # the options the example names exist in the shim


def eval_pytest_options():
    import agentqila_pytest
    seen = []

    class G:
        def addoption(self, *names, **kw):
            seen.extend(names)

    class P:
        def getgroup(self, *a):
            return G()
    agentqila_pytest.pytest_addoption(P())
    return seen
