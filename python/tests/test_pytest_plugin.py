"""The agentqila pytest plugin (Confident AI parity, slice 2). Offline: a stub judge, no network, no database."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from context_compiler import pytest_plugin as pp

pytest_plugins = ["pytester"]
PKG_ROOT = str(Path(__file__).resolve().parents[1])


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    monkeypatch.delenv("AQ_EVAL_JUDGE", raising=False)
    monkeypatch.setenv("PYTHONPATH", PKG_ROOT + os.pathsep + os.environ.get("PYTHONPATH", ""))


CASE = {"input": "capital of France?", "output": "Paris", "expected_output": "Paris"}


def test_assert_eval_passes_exact_match():
    res = pp.assert_eval(CASE, ["exact_match"])
    assert res["scores"]["exact_match"] == 1.0
    assert res["passed"] is True


def test_assert_eval_fail_message_lists_metric_and_threshold():
    with pytest.raises(pp.EvalAssertionError) as e:
        pp.assert_eval({**CASE, "output": "Lyon"}, ["exact_match"], {"exact_match": 1.0})
    assert "exact_match 0.00 < 1.00" in str(e.value)
    assert isinstance(e.value, AssertionError)


def test_assert_eval_without_judge_fails_judge_unavailable():
    with pytest.raises(pp.EvalAssertionError) as e:
        pp.assert_eval(CASE, ["answer_correctness"])
    assert "judge_unavailable" in str(e.value)


def test_stub_judge_scores_a_judged_metric():
    res = pp.assert_eval(CASE, ["answer_correctness"], judge="stub")
    assert res["scores"]["answer_correctness"] == 1.0


def test_unknown_metric_fails_not_crashes():
    with pytest.raises(pp.EvalAssertionError) as e:
        pp.assert_eval(CASE, ["no_such_metric"], judge="stub")
    assert "no_such_metric" in str(e.value)


@pytest.mark.parametrize("output", [None, 42, ["a"], {"k": 1}, ""])
def test_odd_outputs_never_crash(output):
    res = pp.assert_eval({**CASE, "output": output}, ["exact_match"], {"exact_match": 0.0})
    assert res["scores"]["exact_match"] == 0.0


def test_huge_outputs_sharing_a_prefix_fail_named_not_false_pass():
    big = "x" * 1_000_000
    with pytest.raises(pp.EvalAssertionError) as e:
        pp.assert_eval({"input": "q", "output": big + "A", "expected_output": big + "B"}, ["exact_match"])
    assert "output_too_large" in str(e.value)


@pytest.mark.parametrize("field,code", [("input", "input_too_large"), ("expected_output", "expected_too_large")])
def test_huge_input_and_expected_fail_named(field, code):
    with pytest.raises(pp.EvalAssertionError) as e:
        pp.assert_eval({**CASE, field: "x" * 1_000_001}, ["exact_match"])
    assert code in str(e.value)


def test_exactly_at_the_cap_is_scored():
    big = "x" * 1_000_000
    assert pp.assert_eval({"input": "q", "output": big, "expected_output": big}, ["exact_match"])["passed"]


def test_empty_expected_is_an_expectation_not_absent():
    assert pp.assert_eval({"input": "q", "output": "", "expected_output": ""}, ["exact_match"])["scores"]["exact_match"] == 1.0
    with pytest.raises(pp.EvalAssertionError) as e:
        pp.assert_eval({"input": "q", "output": "a", "expected_output": ""}, ["exact_match"])
    assert "exact_match 0.00 < 1.00" in str(e.value)


def test_unknown_metric_without_judge_is_invalid_metrics_not_judge_unavailable():
    with pytest.raises(pp.EvalAssertionError) as e:
        pp.assert_eval(CASE, ["no_such_metric"])
    assert "invalid_metrics" in str(e.value) and "judge_unavailable" not in str(e.value)


def test_judge_not_configured_error_has_a_structured_code():
    from context_compiler import eval_runner as er
    assert er.JudgeNotConfigured("x").code == "judge_unavailable"


def test_non_string_output_is_compared_as_json():
    res = pp.assert_eval({"input": "q", "output": {"a": 1}, "expected_output": '{"a":1}'}, ["exact_match"])
    assert res["scores"]["exact_match"] == 1.0


def test_missing_expected_is_a_failure_with_reason():
    with pytest.raises(pp.EvalAssertionError) as e:
        pp.assert_eval({"input": "q", "output": "a"}, ["exact_match"])
    assert "exact_match" in str(e.value) and "unscored" in str(e.value)


def test_empty_metrics_is_an_error():
    with pytest.raises(pp.EvalAssertionError):
        pp.assert_eval(CASE, [])


def test_non_dict_case_is_an_error():
    with pytest.raises(pp.EvalAssertionError):
        pp.assert_eval("nope", ["exact_match"])  # type: ignore[arg-type]


def test_nan_threshold_fails():
    with pytest.raises(pp.EvalAssertionError):
        pp.assert_eval(CASE, ["exact_match"], {"exact_match": float("nan")})


def test_broken_judge_spec_fails_judge_unavailable():
    with pytest.raises(pp.EvalAssertionError) as e:
        pp.assert_eval(CASE, ["answer_correctness"], judge="openai:gpt-x")  # no base url configured
    assert "[judge_unavailable]" in str(e.value) and "--judge-base-url" in str(e.value)


def test_judge_raising_is_a_failure(monkeypatch):
    class Boom:
        name, provider, live = "boom", "boom", False

        def score(self, *a, **k):
            raise RuntimeError("judge exploded")
    monkeypatch.setattr(pp, "_make_judge", lambda spec: Boom())
    with pytest.raises(pp.EvalAssertionError) as e:
        pp.assert_eval(CASE, ["answer_correctness"], judge="stub")
    assert "judge exploded" in str(e.value) or "RuntimeError" in str(e.value)


def test_eval_dataset_loads_cases(tmp_path):
    f = tmp_path / "d.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in [
        {"input": "q1", "actual_output": "a", "expected_output": "a"},
        {"input": "q2", "actual_output": "b", "expected_output": "c"}]), encoding="utf-8")
    cases = pp.eval_dataset(str(f))
    assert len(cases) == 2
    by_input = {c["input"]: c for c in cases}  # a dataset is a set: no file order
    assert by_input["q1"]["expected_output"] == "a" and by_input["q1"]["output"] == "a"


def test_eval_dataset_empty_file_gives_no_cases(tmp_path):
    f = tmp_path / "e.jsonl"
    f.write_text("", encoding="utf-8")
    assert pp.eval_dataset(str(f)) == []


def test_eval_dataset_missing_file_raises(tmp_path):
    from context_compiler import eval_datasets as ed
    with pytest.raises(ed.DatasetError):
        pp.eval_dataset(str(tmp_path / "nope.jsonl"))


# ----------------------------------------------------------------------- through pytest itself

def test_plugin_inert_without_usage(pytester):
    pytester.makepyfile("def test_plain():\n    assert 1 + 1 == 2\n")
    res = pytester.runpytest_subprocess("-p", "agentqila_pytest")
    res.assert_outcomes(passed=1)
    assert "agentqila" not in res.stdout.str().lower()
    assert "aq_eval" not in res.stdout.str()


def test_plugin_import_has_no_side_effects(tmp_path):
    import subprocess, sys
    code = ("import sys; import agentqila_pytest; "
            "bad = [m for m in sys.modules if m.split('.')[0] in ('context_compiler', 'env_aliases')]; "
            "assert not bad, bad")
    env = {**os.environ, "AQ_EVAL_JUDGE_PRICE_IN": "7"}
    env.pop("CC_EVAL_JUDGE_PRICE_IN", None)
    r = subprocess.run([sys.executable, "-c", code + "; import os; assert 'CC_EVAL_JUDGE_PRICE_IN' not in os.environ"],
                       capture_output=True, text=True, env=env, cwd=str(tmp_path))
    assert r.returncode == 0, r.stderr


def test_unrelated_run_identical_with_and_without_plugin(pytester):
    pytester.makepyfile("import pytest\n"
                        "def test_a(): assert True\n"
                        "def test_b(): assert False\n"
                        "@pytest.mark.skip\ndef test_c(): pass\n")
    on = pytester.runpytest_subprocess("-p", "agentqila_pytest")
    off = pytester.runpytest_subprocess()
    on.assert_outcomes(passed=1, failed=1, skipped=1)
    off.assert_outcomes(passed=1, failed=1, skipped=1)
    assert on.ret == off.ret == 1
    strip = lambda r: [l for l in r.outlines if "passed" not in l and " in " not in l]
    assert strip(on) == strip(off)


def test_without_the_plugin_the_fixture_and_hooks_are_absent(pytester):
    pytester.makepyfile("def test_x(aq_eval):\n    pass\n")
    off = pytester.runpytest_subprocess()
    off.assert_outcomes(errors=1)
    assert "fixture 'aq_eval' not found" in off.stdout.str()
    on = pytester.runpytest_subprocess("-p", "agentqila_pytest", "--fixtures")
    assert "aq_eval" in on.stdout.str()
    pytester.makepyfile(test_y="def test_y():\n    pass\n")
    plain = pytester.runpytest_subprocess("test_y.py", "--fixtures")
    assert "aq_eval" not in plain.stdout.str()


def test_failing_assert_eval_in_a_run_is_failed_not_skipped(pytester):
    pytester.makepyfile(
        "from context_compiler.pytest_plugin import assert_eval\n"
        "def test_needs_judge():\n"
        "    assert_eval({'input': 'q', 'output': 'a', 'expected_output': 'a'}, ['answer_correctness'])\n")
    res = pytester.runpytest_subprocess("-p", "agentqila_pytest")
    res.assert_outcomes(failed=1)
    assert "judge_unavailable" in res.stdout.str()


def test_fixture_and_parametrized_dataset_in_a_run(pytester):
    ds = pytester.path / "d.jsonl"
    ds.write_text("\n".join(json.dumps(r) for r in [
        {"input": "q1", "actual_output": "a", "expected_output": "a"},
        {"input": "q2", "actual_output": "b", "expected_output": "b"}]), encoding="utf-8")
    pytester.makepyfile(
        "import pytest\n"
        "from context_compiler.pytest_plugin import assert_eval, eval_dataset\n"
        "@pytest.mark.parametrize('case', eval_dataset('d.jsonl'))\n"
        "def test_cases(case, aq_eval):\n"
        "    assert_eval(case, ['exact_match'])\n"
        "def test_recorder(aq_eval):\n"
        "    assert aq_eval.results is not None\n")
    res = pytester.runpytest_subprocess("-p", "agentqila_pytest")
    res.assert_outcomes(passed=3)
    assert "agentqila eval" in res.stdout.str()


def test_entry_point_declared_in_pyproject():
    text = (Path(PKG_ROOT) / "pyproject.toml").read_text(encoding="utf-8")
    assert '[project.entry-points.pytest11]' in text


def _poison(tmp_path):
    """A `context_compiler` that cannot be imported (a missing / incompatible native core), first on the path."""
    bad = tmp_path / "poison" / "context_compiler"
    bad.mkdir(parents=True)
    (bad / "__init__.py").write_text("raise ImportError('native core incompatible (simulated)')\n", encoding="utf-8")
    return str(tmp_path / "poison")


def test_broken_core_does_not_abort_an_unrelated_run(pytester, tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([_poison(tmp_path), PKG_ROOT]))
    pytester.makepyfile("def test_plain():\n    assert True\n")
    res = pytester.runpytest_subprocess("-p", "agentqila_pytest")
    res.assert_outcomes(passed=1)
    assert res.ret == 0


def test_broken_core_fails_the_using_test_with_a_named_code(pytester, tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([_poison(tmp_path), PKG_ROOT]))
    pytester.makepyfile(
        "import agentqila_pytest\n"
        "def test_fixture(aq_eval):\n    pass\n"
        "def test_call():\n    agentqila_pytest.assert_eval({'input': 'q'}, ['exact_match'])\n"
        "def test_plain():\n    pass\n")
    res = pytester.runpytest_subprocess("-p", "agentqila_pytest")
    res.assert_outcomes(passed=1, failed=1, errors=1)
    assert res.stdout.str().count("aq_eval_unavailable") >= 2
    assert "simulated" in res.stdout.str()


def test_shim_works_end_to_end_when_core_is_fine(pytester):
    pytester.makepyfile(
        "import agentqila_pytest\n"
        "def test_ok(aq_eval):\n"
        "    r = agentqila_pytest.assert_eval({'input': 'q', 'output': 'a', 'expected_output': 'a'}, ['exact_match'])\n"
        "    assert r['passed']\n")
    res = pytester.runpytest_subprocess("-p", "agentqila_pytest")
    res.assert_outcomes(passed=1)
    assert "agentqila eval: 1 case(s)" in res.stdout.str()


def test_records_reset_per_session():
    pp.assert_eval(CASE, ["exact_match"])
    assert pp._RECORDS
    import agentqila_pytest
    agentqila_pytest.pytest_sessionstart(None)
    assert not pp._RECORDS


def test_entry_point_targets_the_shim():
    text = (Path(PKG_ROOT) / "pyproject.toml").read_text(encoding="utf-8")
    assert 'agentqila = "agentqila_pytest"' in text
    assert '"agentqila_pytest.py"' in text  # shipped in the wheel, it is a top-level module


# ----------------------------------------------------------------------- session gate, report, xdist (Task 4)

def _mk_tests(pytester, n=3, output="Paris", thresholds="{'exact_match': 0.0}", ids=None, judge_metric=False):
    ids = ids or [f"c{i}" for i in range(n)]
    pytester.makepyfile(test_gate=(
        "import pytest\nimport agentqila_pytest\n"
        f"@pytest.mark.parametrize('cid', {ids!r})\n"
        "def test_case(cid):\n"
        f"    agentqila_pytest.assert_eval({{'input': cid, 'output': {output!r}, 'expected_output': 'Paris'}}, "
        f"['exact_match'], {thresholds})\n"))


def _baseline_file(path, scores, metric="exact_match", status="complete", judge=""):
    """A report file (the --aq-report shape) whose item ids are the pytester nodeids of test_gate.py::test_case[<id>]."""
    ids = [f"test_gate.py::test_case[{k}]" for k in scores]
    rows = [{"item_id": i, "metric": metric, "value": v, "code": None, "pass": (v >= 0.5) if v is not None else None,
             "judge_model": judge, "rubric_id": "", "rubric_version": 0} for i, v in zip(ids, scores.values())]
    run = {"run_id": "base", "dataset_name": "pytest", "dataset_version": "", "dataset_hash": pp.dataset_hash(ids),
           "target_label": "pytest", "git_sha": "", "judge_model": judge, "status": status}
    Path(path).write_text(json.dumps({"run": run, "scores": rows}), encoding="utf-8")
    return str(path)


def _run(pytester, *args):
    return pytester.runpytest_subprocess("-p", "agentqila_pytest", "-p", "no:cacheprovider", *args)


def test_session_gate_regression_sets_exit_1(pytester):
    _mk_tests(pytester, 3, output="Lyon")  # scored 0.0, passes its 0.0 threshold
    base = _baseline_file(pytester.path / "base.json", {"c0": 0.9, "c1": 0.9, "c2": 0.9})
    res = _run(pytester, "--aq-gate", "default", "--aq-baseline", base)
    res.assert_outcomes(passed=3)
    assert res.ret == 1
    assert "agentqila gate: REGRESSED (exit 1)" in res.outlines


def test_session_gate_no_regression_passes(pytester):
    _mk_tests(pytester, 3, output="Paris")
    base = _baseline_file(pytester.path / "base.json", {"c0": 1.0, "c1": 1.0, "c2": 1.0})
    res = _run(pytester, "--aq-gate", "default", "--aq-baseline", base)
    assert res.ret == 0
    assert "agentqila gate: PASS (exit 0)" in res.outlines


def test_session_gate_no_baseline_passes_with_notice(pytester):
    _mk_tests(pytester, 2)
    res = _run(pytester, "--aq-gate", "default")  # no --aq-baseline at all: the first run
    assert res.ret == 0
    assert any(l.startswith("agentqila gate: no baseline given; gate skipped") for l in res.outlines)


def test_explicit_baseline_that_is_missing_fails_named(pytester):
    _mk_tests(pytester, 2)
    res = _run(pytester, "--aq-gate", "default", "--aq-baseline", str(pytester.path / "missing.json"))
    assert res.ret == 1
    assert any(l.startswith("agentqila gate: baseline_missing:") for l in res.outlines)


def test_baseline_directory_fails_named(pytester):
    _mk_tests(pytester, 2)
    (pytester.path / "adir").mkdir()
    res = _run(pytester, "--aq-gate", "default", "--aq-baseline", str(pytester.path / "adir"))
    assert res.ret == 1
    assert any(l.startswith("agentqila gate: baseline_not_file:") for l in res.outlines)


def test_pin_file_baseline_is_used_and_a_missing_pin_fails_named(pytester):
    from context_compiler import eval_gate as eg
    _mk_tests(pytester, 3, output="Lyon")
    rep = json.loads(Path(_baseline_file(pytester.path / "r.json", {"c0": 0.9, "c1": 0.9, "c2": 0.9})).read_text(encoding="utf-8"))
    pins = str(pytester.path / "pins.json")
    eg.pin_file_set(pins, "pytest", rep)
    res = _run(pytester, "--aq-gate", "default", "--aq-baseline", pins)
    assert res.ret == 1 and "agentqila gate: REGRESSED (exit 1)" in res.outlines
    eg.pin_file_set(str(pytester.path / "other.json"), "pytest", rep, target="other")
    res = _run(pytester, "--aq-gate", "default", "--aq-baseline", str(pytester.path / "other.json"))
    assert res.ret == 1 and any(l.startswith("agentqila gate: baseline_pin_missing:") for l in res.outlines)


def test_require_baseline_fails_when_none_given(pytester):
    _mk_tests(pytester, 2)
    res = _run(pytester, "--aq-gate", "default", "--aq-require-baseline")
    assert res.ret == 1
    assert any(l.startswith("agentqila gate: baseline_required:") for l in res.outlines)


def test_oversized_baseline_fails_named(pytester):
    _mk_tests(pytester, 2)
    big = pytester.path / "big.json"
    with open(big, "wb") as f:
        f.truncate(33 << 20)
    res = _run(pytester, "--aq-gate", "default", "--aq-baseline", str(big))
    assert res.ret == 1 and any(l.startswith("agentqila gate: baseline_too_large:") for l in res.outlines)


def test_session_gate_corrupt_baseline_fails_named(pytester):
    _mk_tests(pytester, 2)
    (pytester.path / "bad.json").write_text("{not json", encoding="utf-8")
    res = _run(pytester, "--aq-gate", "default", "--aq-baseline", str(pytester.path / "bad.json"))
    assert res.ret == 1
    assert any(l.startswith("agentqila gate: invalid_baseline:") for l in res.outlines)


def test_session_gate_bad_policy_fails_named(pytester):
    _mk_tests(pytester, 2)
    (pytester.path / "pol.json").write_text('{"min_itemz": 3}', encoding="utf-8")
    res = _run(pytester, "--aq-gate", str(pytester.path / "pol.json"), "--aq-baseline", _baseline_file(pytester.path / "b.json", {"c0": 1.0, "c1": 1.0}))
    assert res.ret == 1
    assert any(l.startswith("agentqila gate: invalid_policy:") for l in res.outlines)


def test_session_gate_different_test_set_is_not_comparable(pytester):
    _mk_tests(pytester, 3)
    base = _baseline_file(pytester.path / "base.json", {"c0": 1.0, "c1": 1.0, "other": 1.0})
    res = _run(pytester, "--aq-gate", "default", "--aq-baseline", base)
    assert res.ret == 1
    assert "agentqila gate: NOT COMPARABLE (exit 2)" in res.outlines
    assert any(l.startswith("agentqila gate: dataset_differs: the baseline scored 3 test id(s), this session 3; 1 added, 1 removed") for l in res.outlines)
    assert "  added:   test_gate.py::test_case[c2]" in res.outlines and "  removed: test_gate.py::test_case[other]" in res.outlines
    assert any("refresh the baseline" in l for l in res.outlines)


def test_session_gate_empty_session_with_baseline_fails_named(pytester):
    pytester.makepyfile("def test_plain():\n    assert True\n")
    base = _baseline_file(pytester.path / "base.json", {"c0": 1.0, "c1": 1.0})
    res = _run(pytester, "--aq-gate", "default", "--aq-baseline", base)
    assert res.ret == 1
    assert any(l.startswith("agentqila gate: no_eval_results:") for l in res.outlines)


def test_session_gate_empty_session_without_baseline_passes(pytester):
    pytester.makepyfile("def test_plain():\n    assert True\n")
    res = _run(pytester, "--aq-gate", "default")
    assert res.ret == 0


def test_session_gate_does_not_mask_a_failing_session(pytester):
    _mk_tests(pytester, 2, output="Lyon", thresholds="{}")
    res = _run(pytester, "--aq-gate", "default")
    assert res.ret == 1
    res.assert_outcomes(failed=2)


def test_session_gate_unicode_ids_and_many_cases(pytester):
    ids = [f"çase-日本-{i}" for i in range(40)]
    _mk_tests(pytester, ids=ids, output="Lyon")
    base = pytester.path / "base.json"
    rep = pytester.path / "r.json"
    first = _run(pytester, "--aq-report", str(rep))
    assert first.ret == 0
    d = json.loads(rep.read_text(encoding="utf-8"))
    assert len(d["scores"]) == 40 and len({r["item_id"] for r in d["scores"]}) == 40  # pytest escapes non-ASCII ids itself
    for r in d["scores"]:
        r["value"], r["pass"] = 0.9, True
    base.write_text(json.dumps(d), encoding="utf-8")
    res = _run(pytester, "--aq-gate", "default", "--aq-baseline", str(base))
    assert res.ret == 1 and "agentqila gate: REGRESSED (exit 1)" in res.outlines


def test_report_json_is_a_baseline_for_the_next_run(pytester):
    _mk_tests(pytester, 3, output="Paris")
    rep = pytester.path / "out" / "report.json"
    assert _run(pytester, "--aq-report", str(rep)).ret == 0
    d = json.loads(rep.read_text(encoding="utf-8"))
    assert d["run"]["status"] == "complete" and d["run"]["dataset_name"] == "pytest" and len(d["scores"]) == 3
    assert all(r["metric"] == "exact_match" and r["value"] == 1.0 and r["pass"] is True for r in d["scores"])
    res = _run(pytester, "--aq-gate", "default", "--aq-baseline", str(rep))
    assert res.ret == 0 and "agentqila gate: PASS (exit 0)" in res.outlines


def test_report_junit_xml(pytester):
    import xml.etree.ElementTree as ET
    _mk_tests(pytester, 3, output="Lyon", thresholds="{'exact_match': 0.5}")
    x = pytester.path / "junit.xml"
    res = _run(pytester, "--aq-report", str(x))
    res.assert_outcomes(failed=3)
    suite = ET.parse(x).getroot()
    assert suite.tag == "testsuite" and suite.get("tests") == "3" and suite.get("failures") == "3"


def test_report_with_gate_is_the_gate_junit(pytester):
    import xml.etree.ElementTree as ET
    _mk_tests(pytester, 3, output="Lyon")
    base = _baseline_file(pytester.path / "base.json", {"c0": 0.9, "c1": 0.9, "c2": 0.9})
    x = pytester.path / "gate.xml"
    res = _run(pytester, "--aq-gate", "default", "--aq-baseline", base, "--aq-report", str(x))
    assert res.ret == 1
    suite = ET.parse(x).getroot()
    assert suite.get("name") == "eval-gate" and int(suite.get("failures")) >= 1


def test_none_scores_are_unscored_rows_not_crashes(pytester):
    pytester.makepyfile(test_none=(
        "import agentqila_pytest\n"
        "def test_no_expected():\n"
        "    agentqila_pytest.assert_eval({'input': 'q', 'output': 'a'}, ['exact_match'])\n"))
    rep = pytester.path / "r.json"
    res = _run(pytester, "--aq-report", str(rep))
    res.assert_outcomes(failed=1)
    d = json.loads(rep.read_text(encoding="utf-8"))
    assert d["scores"][0]["value"] is None and d["scores"][0]["code"]


def test_no_judge_and_raising_judge_still_report(pytester):
    pytester.makepyfile(test_j=(
        "import agentqila_pytest\n"
        "def test_no_judge():\n"
        "    agentqila_pytest.assert_eval({'input': 'q', 'output': 'a', 'expected_output': 'a'}, ['answer_correctness'])\n"))
    rep = pytester.path / "r.json"
    res = _run(pytester, "--aq-gate", "default", "--aq-report", str(rep))
    res.assert_outcomes(failed=1)
    assert res.ret == 1
    assert json.loads(rep.read_text(encoding="utf-8"))["scores"][0]["value"] is None


def test_gate_failure_in_the_gate_itself_fails_closed(pytester):
    _mk_tests(pytester, 2)
    rep = pytester.path / "nodir" / "x" / "r.json"
    blocker = pytester.path / "nodir"
    blocker.write_text("a file where a directory is needed", encoding="utf-8")
    res = _run(pytester, "--aq-report", str(rep))
    assert res.ret == 1
    assert "aq_report_unwritable" in res.stdout.str()


def test_item_id_duplicates_in_one_test_are_disambiguated():
    pp._RECORDS.clear()
    pp._RECORDS.extend([{"item_id": "t::a", "metrics": {"exact_match": 1.0}, "thresholds": {"exact_match": 1.0}, "passed": True, "judge": "", "reasons": {"exact_match": ""}},
                        {"item_id": "t::a", "metrics": {"exact_match": 0.0}, "thresholds": {"exact_match": 1.0}, "passed": False, "judge": "", "reasons": {"exact_match": ""}}])
    rep = pp.build_report(list(pp._RECORDS))
    assert sorted(r["item_id"] for r in rep["scores"]) == ["t::a", "t::a#2"]
    pp._RECORDS.clear()


def test_non_finite_and_none_scores_become_unscored_rows():
    rec = {"item_id": "t::b", "metrics": {"m1": float("nan"), "m2": None, "m3": float("inf")}, "thresholds": {}, "passed": False,
           "judge": "", "reasons": {"m1": "", "m2": "x", "m3": ""}}
    rep = pp.build_report([rec])
    assert all(r["value"] is None and r["code"] for r in rep["scores"]) and len(rep["scores"]) == 3
    json.dumps(rep, allow_nan=False)


def test_control_characters_in_ids_keep_the_junit_valid():
    import xml.etree.ElementTree as ET
    rep = pp.build_report([{"item_id": "t::a\x00\x1b[x]", "metrics": {"exact_match": 0.0}, "thresholds": {"exact_match": 1.0}, "passed": False,
                            "judge": "", "reasons": {"exact_match": ""}}])
    ET.fromstring(pp.junit_text(rep, None).split("\n", 1)[1])


def test_xdist_workers_hand_records_to_the_controller_and_do_not_gate(tmp_path):
    """No xdist install needed: drive the shim hooks with fake worker/controller objects."""
    import types
    import agentqila_pytest as shim
    rec = {"item_id": "t::w", "metrics": {"exact_match": 1.0}, "thresholds": {"exact_match": 1.0}, "passed": True, "judge": "", "reasons": {"exact_match": ""}}
    pp._RECORDS[:] = [rec]
    rep = tmp_path / "r.json"
    cfg = types.SimpleNamespace(workeroutput={}, getoption=lambda k, d=None: str(rep) if k == "aq_report" else None)
    sess = types.SimpleNamespace(config=cfg, exitstatus=0)
    shim.pytest_sessionfinish(sess, 0)
    assert cfg.workeroutput["aq_records"] == [rec] and not rep.exists()  # a worker writes nothing
    pp._RECORDS.clear()
    shim.pytest_sessionstart(None)
    shim.pytest_testnodedown(types.SimpleNamespace(workeroutput=cfg.workeroutput), None)
    shim.pytest_testnodedown(types.SimpleNamespace(workeroutput={"aq_records": [{**rec, "item_id": "t::x"}]}), None)
    assert not shim._STATE["lost"]
    shim.pytest_testnodedown(types.SimpleNamespace(), None)  # a node that died before reporting
    assert shim._STATE["lost"]
    shim._STATE["lost"] = False
    ccfg = types.SimpleNamespace(getoption=lambda k, d=None: str(rep) if k == "aq_report" else None)
    shim.pytest_sessionfinish(types.SimpleNamespace(config=ccfg, exitstatus=0), 0)
    assert sorted(r["item_id"] for r in json.loads(rep.read_text(encoding="utf-8"))["scores"]) == ["t::w", "t::x"]


def test_concurrent_report_writes_never_leave_a_torn_file(tmp_path):
    import threading
    f = tmp_path / "r.json"
    big = {"run": {}, "scores": [{"item_id": f"i{i}", "metric": "m", "value": 1.0} for i in range(3000)]}

    def w(n):
        for _ in range(15):
            pp.write_atomic(str(f), json.dumps({**big, "writer": n}))
    ts = [threading.Thread(target=w, args=(n,)) for n in range(4)]
    [t.start() for t in ts]
    while any(t.is_alive() for t in ts):
        try:
            json.loads(f.read_text(encoding="utf-8"))
        except (FileNotFoundError, PermissionError):  # Windows: a reader can collide with the replace; a torn file is a JSON error
            pass
    [t.join() for t in ts]
    assert json.loads(f.read_text(encoding="utf-8"))["writer"] in range(4)
    assert [p.name for p in tmp_path.iterdir()] == ["r.json"]  # no temp files left behind


def test_gate_not_requested_writes_nothing_and_adds_no_summary(pytester):
    _mk_tests(pytester, 2)
    res = _run(pytester)
    assert res.ret == 0 and "agentqila gate" not in res.stdout.str()


def test_unicode_ids_survive_report_and_junit():
    import xml.etree.ElementTree as ET
    rep = pp.build_report([{"item_id": "t::日本語[çase]", "metrics": {"exact_match": 0.0}, "thresholds": {"exact_match": 1.0}, "passed": False,
                            "judge": "", "reasons": {"exact_match": ""}}])
    xml = pp.junit_text(rep, None)
    assert "日本語" in ET.fromstring(xml.split("\n", 1)[1]).find("testcase").get("name")


# ---- fix round 1

def _opts(**kw):
    return {"aq_gate": None, "aq_baseline": None, "aq_report": None, "aq_require_baseline": False, "aq_dist": None, "aq_reruns": 0,
            "aq_collect_only": False, **kw}


def _rec(i, v, thr=0.0):
    return {"item_id": f"t::{i}", "metrics": {"exact_match": v}, "thresholds": {"exact_match": thr}, "passed": True, "judge": "", "reasons": {"exact_match": ""}}


@pytest.mark.parametrize("n", [1, 2, 3, 5, 6])
def test_pytest_gate_and_cli_gate_agree_on_the_same_data(tmp_path, n):
    """Same rows, same policy: the CLI gate (policy file with the flag) and the pytest gate give one verdict; without the flag
    the CLI gate cannot flag fewer than six cases."""
    from context_compiler import eval_gate as eg
    recs = [_rec(i, 0.0) for i in range(n)]
    report = pp.build_report(recs)
    base = {"run": {**report["run"], "run_id": "b"}, "scores": [{**r, "value": 1.0, "pass": True} for r in report["scores"]]}
    bf = tmp_path / "base.json"
    bf.write_text(json.dumps({"run": base["run"], "scores": base["scores"]}), encoding="utf-8")
    lines, code = pp.session_finish(_opts(aq_gate="default", aq_baseline=str(bf)), recs, 0)
    pol = tmp_path / "pol.json"
    pol.write_text(json.dumps(pp.DEFAULT_POLICY), encoding="utf-8")
    cli = eg.evaluate(eg.side_from_report(json.loads(bf.read_text())), eg.side_from_report(report), eg.load_policy(str(pol)))
    assert code == (1 if cli["exit_code"] else 0)
    assert cli["exit_code"] == (1 if n >= 2 else 4)  # n=1 is below min_items 2 and required: exit 4, pytest 1
    assert code == 1
    off = tmp_path / "off.json"
    off.write_text(json.dumps({"min_items": 2}), encoding="utf-8")
    cli_off = eg.evaluate(eg.side_from_report(json.loads(bf.read_text())), eg.side_from_report(report), eg.load_policy(str(off)))
    assert cli_off["exit_code"] == (1 if n >= 6 else 0)  # flag off: unchanged CLI behaviour


def test_policy_min_items_override_is_respected(tmp_path):
    recs = [_rec(i, 0.0) for i in range(3)]
    report = pp.build_report(recs)
    bf = tmp_path / "base.json"
    bf.write_text(json.dumps({"run": report["run"], "scores": [{**r, "value": 1.0, "pass": True} for r in report["scores"]]}), encoding="utf-8")
    pol = tmp_path / "pol.json"
    pol.write_text(json.dumps({"min_items": 4, "small_sample_guard": True}), encoding="utf-8")
    lines, code = pp.session_finish(_opts(aq_gate=str(pol), aq_baseline=str(bf)), recs, 0)
    assert code == 0 and "agentqila gate: PASS (exit 0)" in lines  # 3 pairs < min_items 4: not enough data, as the policy says


def test_report_is_written_when_the_gate_fails_early(tmp_path):
    out = tmp_path / "r.json"
    lines, code = pp.session_finish(_opts(aq_gate="default", aq_baseline=str(tmp_path / "nope.json"), aq_report=str(out)), [_rec(0, 1.0)], 0)
    d = json.loads(out.read_text(encoding="utf-8"))
    assert code == 1 and d["complete"] is False and d["failure"] == "baseline_missing" and len(d["scores"]) == 1
    xml = tmp_path / "r.xml"
    pp.session_finish(_opts(aq_gate="default", aq_baseline=str(tmp_path / "nope.json"), aq_report=str(xml)), [_rec(0, 1.0)], 0)
    import xml.etree.ElementTree as ET
    assert ET.parse(xml).getroot().find("testcase/error").get("type") == "baseline_missing"
    # an incomplete report is not a usable baseline
    lines, code = pp.session_finish(_opts(aq_gate="default", aq_baseline=str(out)), [_rec(0, 1.0)], 0)
    assert code == 1 and any(l.startswith("agentqila gate: invalid_baseline:") and "incomplete" in l for l in lines)


def test_lost_worker_is_a_named_failure_and_an_unusable_report(tmp_path):
    out = tmp_path / "r.json"
    lines, code = pp.session_finish(_opts(aq_report=str(out)), [_rec(0, 1.0)], 0, lost=True)
    d = json.loads(out.read_text(encoding="utf-8"))
    assert code == 1 and d["complete"] is False and d["failure"] == "aq_worker_lost"
    assert any(l.startswith("agentqila gate: aq_worker_lost:") for l in lines)


def test_dist_each_and_reruns_warn_by_name():
    lines, code = pp.session_finish(_opts(aq_report="", aq_gate="default", aq_dist="each", aq_reruns=2), [_rec(0, 1.0)], 0)
    assert any("warning aq_dist_each_unsupported" in l for l in lines) and any("warning aq_reruns_unsupported" in l for l in lines)


def test_collect_only_with_a_baseline_is_no_eval_results(pytester):
    _mk_tests(pytester, 2)
    base = _baseline_file(pytester.path / "base.json", {"c0": 1.0, "c1": 1.0})
    res = _run(pytester, "--collect-only", "--aq-gate", "default", "--aq-baseline", base)
    assert res.ret == 1 and any(l.startswith("agentqila gate: no_eval_results:") for l in res.outlines)


def test_single_case_drop_fails_not_passes(pytester):
    _mk_tests(pytester, 1, output="Lyon")
    base = _baseline_file(pytester.path / "base.json", {"c0": 0.9})
    res = _run(pytester, "--aq-gate", "default", "--aq-baseline", base)
    assert res.ret == 1 and "agentqila gate: NOT ENOUGH DATA (exit 4)" in res.outlines


def test_long_and_odd_ids_are_clipped_and_cleaned_in_every_output(pytester):
    secret = "SECRET-PROMPT-" + "x" * 300
    pytester.makepyfile(test_odd=(
        "import pytest, agentqila_pytest\n"
        f"@pytest.mark.parametrize('p', [{secret!r} + 'A', {secret!r} + 'B', 'a\\x1b[31mred\\x00'])\n"
        "def test_x(p):\n"
        "    agentqila_pytest.assert_eval({'input': p, 'output': 'a', 'expected_output': 'a'}, ['exact_match'])\n"))
    rep, x = pytester.path / "r.json", pytester.path / "r.xml"
    assert _run(pytester, "--aq-report", str(rep)).ret == 0
    assert _run(pytester, "--aq-report", str(x)).ret == 0
    d = json.loads(rep.read_text(encoding="utf-8"))
    ids = [r["item_id"] for r in d["scores"]]
    assert len(ids) == 3 and len(set(ids)) == 3 and all(len(i) <= 80 for i in ids)
    assert not any("\x1b" in i or "\x00" in i for i in ids)
    import xml.etree.ElementTree as ET
    ET.parse(x)


def test_surrogate_in_an_id_is_sanitised_not_unwritable(tmp_path):
    out = tmp_path / "r.json"
    rec = {**_rec(0, 1.0), "item_id": "t::bad\ud800id"}
    lines, code = pp.session_finish(_opts(aq_report=str(out)), [rec], 0)
    assert code == 0 and json.loads(out.read_text(encoding="utf-8"))["scores"][0]["item_id"].startswith("t::bad")


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_write_atomic_keeps_an_existing_files_mode(tmp_path):
    f = tmp_path / "r.json"
    f.write_text("{}", encoding="utf-8")
    os.chmod(f, 0o644)
    pp.write_atomic(str(f), "{\"a\": 1}")
    assert (f.stat().st_mode & 0o777) == 0o644


def test_a_policy_file_named_default_needs_a_path_prefix(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "default").write_text(json.dumps({"min_items": 5}), encoding="utf-8")
    assert pp._policy("default")["min_items"] == 2
    assert pp._policy("./default")["min_items"] == 5


def test_real_xdist_run_gates_on_the_controller(pytester):
    pytest.importorskip("xdist")
    _mk_tests(pytester, 6, output="Paris")
    rep = pytester.path / "r.json"
    assert _run(pytester, "-n", "2", "--aq-report", str(rep)).ret == 0
    d = json.loads(rep.read_text(encoding="utf-8"))
    assert d["complete"] is True and len(d["scores"]) == 6
