"""`agentqila eval` (plan 2026-11-07, Task 7): exit codes, JUnit and JSON reports, baselines without a database.
Offline: stub judge, recorded targets and a local fake judge endpoint."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET

import pytest

from context_compiler import cli
from context_compiler import eval_datasets as ed
from test_eval_judge import Fake


def make_dataset(tmp_path, n=12, name="golden.jsonl"):
    ds = ed.from_items("golden", [{"item_id": f"i{i:02d}", "input": f"question {i}", "expected_output": f"answer {i}",
                                   "check": {"type": "exact", "expected": f"answer {i}"}} for i in range(n)])
    return ds, ed.save(ds, tmp_path / name)


def recorded(tmp_path, ds, wrong=(), name="out.jsonl"):
    p = tmp_path / name
    p.write_text("".join(json.dumps({"item_id": i["item_id"], "output": "nope" if i["item_id"] in wrong else i["expected_output"]}) + "\n"
                         for i in ds.items), encoding="utf-8")
    return f"recorded:{p}"


def eval_run(*argv):
    return cli.main(["eval", "run", *argv])


def test_exit_0_when_the_mean_meets_fail_under_and_1_when_below(tmp_path, capsys):
    ds, path = make_dataset(tmp_path)
    good = recorded(tmp_path, ds)
    assert eval_run("--dataset", str(path), "--target", good, "--metrics", "reference_check", "--fail-under", "0.8") == 0
    out = capsys.readouterr().out
    assert "reference_check: mean 1.000" in out and "gate: pass" in out and "reference checks only" in out
    bad = recorded(tmp_path, ds, wrong=[f"i{i:02d}" for i in range(6)], name="bad.jsonl")  # mean 0.5
    assert eval_run("--dataset", str(path), "--target", bad, "--metrics", "reference_check", "--fail-under", "0.8") == 1
    assert "gate FAIL: reference_check: mean 0.500 below 0.8" in capsys.readouterr().out


def test_no_gate_flags_means_exit_0_even_for_a_poor_run(tmp_path):
    ds, path = make_dataset(tmp_path)
    bad = recorded(tmp_path, ds, wrong=[i["item_id"] for i in ds.items])
    assert eval_run("--dataset", str(path), "--target", bad, "--metrics", "reference_check") == 0


def test_exit_2_for_configuration_errors(tmp_path, capsys):
    ds, path = make_dataset(tmp_path)
    good = recorded(tmp_path, ds)
    broken = tmp_path / "broken.jsonl"
    broken.write_text('{"schema":"cc-eval-dataset","version":1}\n{"item_id":"a","input":"SECRET-ROW"}\nnot json\n', encoding="utf-8")
    assert eval_run("--dataset", str(broken), "--target", good) == 2
    err = capsys.readouterr().err
    assert "dataset" in err and "SECRET-ROW" not in err
    assert eval_run("--dataset", str(tmp_path / "missing.jsonl"), "--target", good) == 2
    assert eval_run("--dataset", str(path), "--target", "recorded:" + str(tmp_path / "nope.jsonl")) == 2
    assert eval_run("--dataset", str(path), "--target", good, "--judge", "gemini:x") == 2
    assert eval_run("--dataset", str(path), "--target", good, "--judge", "openai:m") == 2  # no base url
    assert eval_run("--dataset", str(path), "--target", good, "--metric-threshold", "bad") == 2
    assert eval_run("--dataset", str(path), "--target", good, "--baseline", "no-such-run", "--metrics", "reference_check") == 2


def test_exit_2_when_the_judge_is_refused_by_privacy_and_no_request_is_made(tmp_path):
    ds, path = make_dataset(tmp_path)
    fake = Fake()
    try:
        base = ["--dataset", str(path), "--target", recorded(tmp_path, ds), "--judge", "openai:judge-m", "--judge-base-url", fake.url,
                "--budget-usd", "1", "--metrics", "answer_correctness", "--allow-unmetered"]
        assert eval_run(*base) == 2                                               # workspace has not opted in
        assert eval_run(*base, "--judge-content", "on", "--privacy-mode", "sealed") == 2  # Sealed never judges
        assert fake.requests == []
        assert eval_run(*base, "--judge-content", "on", "--model-under-test", "judge-m") == 2  # judge is the model under test
        assert fake.requests == []
        assert eval_run(*base, "--judge-content", "on") == 0
        assert fake.requests and fake.requests[0]["headers"]["x-cc-harness"] == "eval-judge"
    finally:
        fake.close()


def test_exit_2_for_require_calibrated_judge_until_calibration_exists(tmp_path, capsys):
    ds, path = make_dataset(tmp_path)
    assert eval_run("--dataset", str(path), "--target", recorded(tmp_path, ds), "--judge", "stub", "--require-calibrated-judge") == 2
    assert "too_few_labels" in capsys.readouterr().err


def test_exit_3_when_the_run_is_capped_before_completion(tmp_path, capsys):
    ds, path = make_dataset(tmp_path)
    fake = Fake()
    try:
        code = eval_run("--dataset", str(path), "--target", recorded(tmp_path, ds), "--judge", "openai:judge-m",
                        "--judge-base-url", fake.url, "--judge-content", "on", "--judge-price-in", "40", "--budget-usd", "0.01",
                        "--metrics", "answer_correctness", "--fail-under", "0.1")
        assert code == 3
        assert "status capped" in capsys.readouterr().out
        assert len(fake.requests) < 12
    finally:
        fake.close()


def test_junit_has_one_testcase_per_item_and_one_failure_per_failed_item(tmp_path):
    ds, path = make_dataset(tmp_path)
    wrong = ["i03", "i07"]
    junit = tmp_path / "j.xml"
    assert eval_run("--dataset", str(path), "--target", recorded(tmp_path, ds, wrong=wrong), "--metrics", "reference_check",
                    "--junit", str(junit)) == 0
    suite = ET.parse(junit).getroot()
    cases = suite.findall("testcase")
    assert len(cases) == 12 and suite.get("tests") == "12" and suite.get("failures") == "2"
    assert {c.get("classname") for c in cases} == {"reference_check"}
    failed = [c.get("name") for c in cases if c.find("failure") is not None]
    assert sorted(failed) == wrong
    assert "answer" not in junit.read_text(encoding="utf-8"), "no item content in the XML"


def test_report_json_has_the_documented_sections_and_works_as_a_baseline_without_a_database(tmp_path, capsys):
    ds, path = make_dataset(tmp_path, n=20)
    r1, r2 = tmp_path / "base.json", tmp_path / "cand.json"
    assert eval_run("--dataset", str(path), "--target", recorded(tmp_path, ds), "--judge", "stub", "--metrics",
                    "answer_correctness", "--report-json", str(r1)) == 0
    doc = json.loads(r1.read_text(encoding="utf-8"))
    for k in ("run", "aggregates", "comparisons", "gate", "cost"):
        assert k in doc
    assert doc["run"]["judge_model"] == "stub" and doc["comparisons"] is None and doc["cost"]["cap_usd"] == 0
    worse = recorded(tmp_path, ds, wrong=[i["item_id"] for i in ds.items], name="worse.jsonl")
    capsys.readouterr()
    code = eval_run("--dataset", str(path), "--target", worse, "--judge", "stub", "--metrics", "answer_correctness",
                    "--baseline", str(r1), "--max-regression", "0.05", "--report-json", str(r2))
    out = capsys.readouterr().out
    assert code == 1 and "vs baseline answer_correctness: worse" in out
    cand = json.loads(r2.read_text(encoding="utf-8"))
    assert cand["comparisons"][0]["verdict"] == "worse" and cand["comparisons"][0]["paired_n"] == 20
    # the compare command reaches the same verdict from the two files alone
    assert cli.main(["eval", "compare", "--base", str(r1), "--candidate", str(r2), "--max-regression", "0.05"]) == 1
    assert cli.main(["eval", "compare", "--base", str(r1), "--candidate", str(r1), "--max-regression", "0.05"]) == 0
    assert "within noise" in capsys.readouterr().out


def test_baseline_on_a_different_dataset_is_refused_with_exit_2(tmp_path):
    ds, path = make_dataset(tmp_path, n=12)
    r1 = tmp_path / "base.json"
    eval_run("--dataset", str(path), "--target", recorded(tmp_path, ds), "--metrics", "reference_check", "--report-json", str(r1))
    ds2, path2 = make_dataset(tmp_path, n=13, name="other.jsonl")
    assert eval_run("--dataset", str(path2), "--target", recorded(tmp_path, ds2, name="o2.jsonl"), "--metrics", "reference_check",
                    "--baseline", str(r1)) == 2
    junk = tmp_path / "junk.json"
    junk.write_text("{}", encoding="utf-8")
    assert eval_run("--dataset", str(path), "--target", recorded(tmp_path, ds), "--baseline", str(junk)) == 2


def test_metric_threshold_changes_which_items_fail(tmp_path):
    ds, path = make_dataset(tmp_path)
    junit = tmp_path / "j.xml"
    assert eval_run("--dataset", str(path), "--target", recorded(tmp_path, ds), "--judge", "stub", "--metrics", "answer_correctness",
                    "--metric-threshold", "answer_correctness=1.01", "--junit", str(junit)) == 0
    assert ET.parse(junit).getroot().get("failures") == "12"


def test_import_export_datasets_commands(tmp_path, capsys):
    fx = "tests/fixtures/eval"
    from pathlib import Path
    src = Path(__file__).parent / "fixtures" / "eval" / "ragas.jsonl"
    out = tmp_path / "c.jsonl"
    assert cli.main(["eval", "import", str(src), "--out", str(out), "--name", "rag"]) == 0
    assert cli.main(["eval", "datasets", str(out)]) == 0
    assert "rag v-" in capsys.readouterr().out
    assert cli.main(["eval", "export", str(out), "--format", "deepeval", "--out", str(tmp_path / "d.json")]) == 0
    assert len(json.loads((tmp_path / "d.json").read_text(encoding="utf-8"))["goldens"]) == 3
    assert cli.main(["eval", "import", str(tmp_path / "nope.jsonl"), "--out", str(out)]) == 2
    assert cli.main(["eval", "datasets"]) == 2  # no file and no database


def test_the_compression_gate_command_is_unchanged():
    from context_compiler import quality_ab
    with pytest.raises(SystemExit) as e:
        quality_ab.main(["gate", "--help"])
    assert e.value.code == 0


def test_flags_helper_lists_the_run_options():
    import argparse
    from context_compiler import eval_cli
    p = argparse.ArgumentParser()
    eval_cli.register(p.add_subparsers(dest="command"))
    flags = eval_cli.known_flags(p, "eval", "run")
    assert {"--dataset", "--target", "--fail-under", "--baseline", "--junit", "--report-json", "--budget-usd"} <= flags


# --- review fixes: install floor, client profile, unmetered judges, exit precedence --------------------------------

def _live(tmp_path, fake, *extra):
    ds, path = make_dataset(tmp_path)
    return ["--dataset", str(path), "--target", recorded(tmp_path, ds), "--judge", "openai:judge-m", "--judge-base-url", fake.url,
            "--judge-content", "on", "--budget-usd", "1", "--metrics", "answer_correctness", *extra]


def test_clamp_mode_never_goes_below_the_floor():
    assert cli_clamp(None, "sealed") == "sealed" and cli_clamp("standard", "sealed") == "sealed"
    assert cli_clamp("standard", "encrypted") == "encrypted" and cli_clamp("sealed", "standard") == "sealed"
    assert cli_clamp("encrypted", "standard") == "encrypted" and cli_clamp("standard", "standard") == "standard"


def cli_clamp(req, floor):
    from context_compiler import eval_cli
    return eval_cli.clamp_mode(req, floor)


def test_the_install_floor_wins_over_a_looser_privacy_mode_flag(tmp_path, monkeypatch):
    from context_compiler import privacy_mode
    monkeypatch.setenv(privacy_mode.ENV_FLOOR, "sealed")
    fake = Fake()
    try:
        assert eval_run(*_live(tmp_path, fake, "--privacy-mode", "standard", "--judge-price-in", "1")) == 2
        assert fake.requests == []
    finally:
        fake.close()


def test_the_client_profile_narrows_judging_and_an_unknown_client_is_refused(tmp_path, monkeypatch):
    from context_compiler import client_profiles
    monkeypatch.setattr(client_profiles, "effective", lambda: {"clients": {"quiet": {"content_storage": False},
                                                                           "open": {"content_storage": True}}})
    fake = Fake()
    try:
        base = _live(tmp_path, fake, "--judge-price-in", "1")
        assert eval_run(*base, "--client", "quiet") == 2 and fake.requests == []
        assert eval_run(*base, "--client", "nobody") == 2 and fake.requests == []
        assert eval_run(*base, "--client", "open") == 0 and fake.requests
    finally:
        fake.close()


def test_a_live_judge_without_prices_needs_allow_unmetered(tmp_path, capsys):
    fake = Fake()
    try:
        assert eval_run(*_live(tmp_path, fake)) == 2 and fake.requests == []
        assert "unmetered" in capsys.readouterr().err
        assert eval_run(*_live(tmp_path, fake), "--allow-unmetered") == 0
        assert "unknown" in capsys.readouterr().out
    finally:
        fake.close()


def test_a_run_refused_for_budget_before_it_starts_is_exit_2_not_3(tmp_path):
    fake = Fake()
    try:
        base = _live(tmp_path, fake, "--judge-price-in", "1")
        base[base.index("--budget-usd") + 1] = "0"
        assert eval_run(*base) == 2 and fake.requests == []
    finally:
        fake.close()


def test_a_database_error_is_exit_2(tmp_path):
    ds, path = make_dataset(tmp_path)
    bad = "postgresql://nobody:x@127.0.0.1:9/none?connect_timeout=1"
    assert eval_run("--dataset", str(path), "--target", recorded(tmp_path, ds), "--store", "postgres", "--dsn", bad) == 2
    assert cli.main(["eval", "datasets", "--dsn", bad]) == 2
