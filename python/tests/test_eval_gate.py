"""`agentqila eval gate` and `eval baseline` (evaluation v2, E6): verdicts decided in Rust, exit codes, policy
validation, formats and baseline pins. Offline: recorded targets, reference checks, and a local fake judge endpoint where
a judge is needed (never a real provider)."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET

import pytest

from context_compiler import cli
from context_compiler import eval_datasets as ed
from context_compiler import eval_gate as eg
from context_compiler import eval_runner as er
from test_eval_judge import Fake

N = 20


@pytest.fixture(autouse=True)
def _never_the_real_database(monkeypatch):
    """CC_METRICS_DSN in the developer's environment points at the live database: no test here may reach it."""
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)


def dataset(tmp_path, n=N):
    ds = ed.from_items("golden", [{"item_id": f"i{i:02d}", "input": f"q {i}", "expected_output": f"a {i}",
                                   "check": {"type": "exact", "expected": f"a {i}"}} for i in range(n)])
    return ds, ed.save(ds, tmp_path / "golden.jsonl")


def recorded(tmp_path, ds, wrong=(), name="out.jsonl"):
    p = tmp_path / name
    p.write_text("".join(json.dumps({"item_id": i["item_id"], "output": "nope" if i["item_id"] in wrong else i["expected_output"]}) + "\n"
                         for i in ds.items), encoding="utf-8")
    return f"recorded:{p}"


def run(tmp_path, path, target, report, *extra):
    assert cli.main(["eval", "run", "--dataset", str(path), "--target", target, "--metrics", "reference_check",
                     "--report-json", str(tmp_path / report), *extra]) == 0
    return str(tmp_path / report)


def gate(*argv):
    return cli.main(["eval", "gate", *argv])


@pytest.fixture
def reports(tmp_path):
    ds, path = dataset(tmp_path)
    base = run(tmp_path, path, recorded(tmp_path, ds), "base.json", "--target-label", "main")
    same = run(tmp_path, path, recorded(tmp_path, ds), "same.json", "--target-label", "pr-1")
    bad = run(tmp_path, path, recorded(tmp_path, ds, wrong=["i03", "i07", "i11", "i15", "i16", "i17"], name="bad.jsonl"), "bad.json", "--target-label", "pr-2")
    return ds, path, base, same, bad, tmp_path


def test_identical_runs_pass_with_exit_0(reports, capsys):
    _ds, _p, base, same, _bad, _t = reports
    assert gate("--baseline", base, "--candidate", same) == 0
    out = capsys.readouterr().out
    assert "gate PASS" in out and "[=] unchanged" in out and "seed" in out


def test_a_regression_exits_1_and_lists_exactly_the_regressed_items(reports, capsys, tmp_path):
    _ds, _p, base, _same, bad, t = reports
    assert gate("--baseline", base, "--candidate", bad, "--out-json", str(t / "g.json"), "--out-junit", str(t / "g.xml"),
                "--out-markdown", str(t / "g.md")) == 1
    out = capsys.readouterr().out
    assert "gate REGRESSED" in out and "[-] regressed" in out
    res = json.loads((t / "g.json").read_text())
    m = res["metrics"][0]
    assert sorted(i["item_id"] for i in m["regressed_items"]) == ["i03", "i07", "i11", "i15", "i16", "i17"]
    assert m["verdict"] == "regressed" and m["ci_high"] < 0 and res["exit_code"] == 1
    suite = ET.parse(t / "g.xml").getroot()
    assert suite.get("failures") == "7"  # the metric + six items
    assert {tc.get("name") for tc in suite.iter("testcase")} >= {"reference_check", "i03", "i17"}
    md = (t / "g.md").read_text()
    assert md.startswith("### Eval gate: REGRESSED") and "`i03`" in md and "| reference_check |" in md and "pass to fail" in md


def test_the_same_inputs_give_the_same_answer(reports, capsys):
    _ds, _p, base, _same, bad, _t = reports
    gate("--baseline", base, "--candidate", bad, "--format", "json")
    first = capsys.readouterr().out
    gate("--baseline", base, "--candidate", bad, "--format", "json")
    assert capsys.readouterr().out == first


def test_a_tiny_run_is_not_enough_data_and_only_exit_4_when_the_policy_requires_it(tmp_path, capsys):
    ds, path = dataset(tmp_path, n=5)
    base = run(tmp_path, path, recorded(tmp_path, ds), "b.json")
    cand = run(tmp_path, path, recorded(tmp_path, ds, wrong=["i00", "i01", "i02"]), "c.json")
    assert gate("--baseline", base, "--candidate", cand) == 0
    assert "not_enough_data" in capsys.readouterr().out
    pol = tmp_path / "policy.json"
    pol.write_text(json.dumps({"required_metrics": ["reference_check"]}))
    assert gate("--baseline", base, "--candidate", cand, "--policy", str(pol)) == 4


def test_a_different_dataset_is_not_comparable_exit_2(tmp_path, reports):
    ds, _p, base, _same, _bad, t = reports
    other = ed.from_items("golden", [{"item_id": f"i{i:02d}", "input": f"other {i}", "expected_output": f"a {i}",
                                      "check": {"type": "exact", "expected": f"a {i}"}} for i in range(N)])
    p = ed.save(other, t / "other.jsonl")
    cand = run(t, p, recorded(t, ds, name="o.jsonl"), "other.json")
    assert gate("--baseline", base, "--candidate", cand) == 2


def test_a_policy_with_an_unknown_key_or_bad_value_is_refused_exit_2(reports, tmp_path, capsys):
    _ds, _p, base, same, _bad, t = reports
    for body in ({"min_item": 3}, {"floors": {"reference_check": 7}}, {"alpha": 0}, []):
        (t / "p.json").write_text(json.dumps(body))
        assert gate("--baseline", base, "--candidate", same, "--policy", str(t / "p.json")) == 2
    (t / "p.json").write_text("{not json")
    assert gate("--baseline", base, "--candidate", same, "--policy", str(t / "p.json")) == 2
    assert gate("--baseline", base, "--candidate", same, "--policy", str(t / "missing.json")) == 2


def test_policy_floor_blocks_a_run_that_did_not_regress(reports, tmp_path):
    _ds, _p, base, _same, bad, t = reports
    (t / "p.json").write_text(json.dumps({"floors": {"reference_check": 0.99}}))
    assert gate("--baseline", bad, "--candidate", bad, "--policy", str(t / "p.json")) == 1
    (t / "p.json").write_text(json.dumps({"max_regression": {"reference_check": 0.9}}))
    assert gate("--baseline", base, "--candidate", bad, "--policy", str(t / "p.json")) == 0  # a tolerated drop


def test_yaml_policy_is_read_when_pyyaml_is_there(reports, tmp_path):
    pytest.importorskip("yaml")
    _ds, _p, base, same, _bad, t = reports
    (t / "p.yml").write_text("min_items: 5\nrequired_metrics: ['*']\n")
    assert gate("--baseline", base, "--candidate", same, "--policy", str(t / "p.yml")) == 0


def test_a_capped_run_is_exit_3_unless_the_inputs_are_invalid(reports, tmp_path):
    _ds, _p, base, same, _bad, t = reports
    d = json.loads(open(same).read())
    d["run"]["status"] = "capped"
    (t / "capped.json").write_text(json.dumps(d))
    assert gate("--baseline", base, "--candidate", str(t / "capped.json")) == 3
    d["run"]["status"] = "failed"
    (t / "failed.json").write_text(json.dumps(d))
    assert gate("--baseline", base, "--candidate", str(t / "failed.json")) == 2


def test_a_judge_scored_metric_needs_the_same_judge_and_rubric_on_both_sides(tmp_path, capsys):
    ds, path = dataset(tmp_path)
    out = recorded(tmp_path, ds)
    f1, f2 = Fake(), Fake()
    try:
        def judged(url, model, report):
            assert cli.main(["eval", "run", "--dataset", str(path), "--target", out, "--metrics", "answer_correctness", "--judge", f"openai:{model}",
                             "--judge-base-url", url, "--judge-content", "on", "--allow-unmetered", "--budget-usd", "1",
                             "--report-json", str(tmp_path / report)]) == 0
            return str(tmp_path / report)
        a, b, c = judged(f1.url, "judge-one", "a.json"), judged(f1.url, "judge-one", "b.json"), judged(f2.url, "judge-two", "c.json")
        assert gate("--baseline", a, "--candidate", b) == 0
        capsys.readouterr()
        assert gate("--baseline", a, "--candidate", c) == 2
        assert "judge_changed" in capsys.readouterr().out
        assert gate("--baseline", a, "--candidate", c, "--policy", _write(tmp_path, {"fail_on_not_comparable": False})) == 0
        # a rubric version bump on one side is the same refusal
        d = json.loads(open(b).read())
        for r in d["scores"]:
            r["rubric_version"] = r["rubric_version"] + 1
        (tmp_path / "bumped.json").write_text(json.dumps(d))
        assert gate("--baseline", a, "--candidate", str(tmp_path / "bumped.json")) == 2
        assert "judge-one" in capsys.readouterr().out
    finally:
        f1.close()
        f2.close()


def _write(t, obj):
    p = t / "pol.json"
    p.write_text(json.dumps(obj))
    return str(p)


def test_outputs_carry_ids_and_numbers_never_item_text_or_keys(reports, capsys, monkeypatch):
    ds, _p, base, _same, bad, t = reports
    monkeypatch.setenv("SECRET_JUDGE_KEY", "sk-should-never-print")
    gate("--baseline", base, "--candidate", bad, "--format", "markdown")
    md = capsys.readouterr().out
    gate("--baseline", base, "--candidate", bad, "--format", "junit")
    xml = capsys.readouterr().out
    for text in (md, xml):
        assert "sk-should-never-print" not in text and "q 3" not in text and "a 3" not in text and "nope" not in text
    # hostile ids cannot break the table or inject markdown/html
    res = {"verdict": "regressed", "exit_code": 1, "baseline": {"run_id": "b"}, "candidate": {"run_id": "c"}, "policy": {"min_items": 10, "effect_size": .05, "alpha": .05},
           "method": {"test": "t", "interval": "i", "correction": "c", "seed": 1, "dataset_hash": "h"}, "reasons": [],
           "metrics": [{"metric": "m|x`<b>", "verdict": "regressed", "paired_n": 3, "regressed_items_total": 1,
                        "regressed_items": [{"item_id": "a|b\n<script>", "delta": -1.0, "reason": "pass_to_fail"}]}]}
    text = eg.markdown(res)
    assert "<script>" not in text and "\n<b>" not in text and "a|b" not in text


def test_pin_file_round_trip_and_gate_against_the_pinned_baseline(reports, capsys):
    _ds, _p, base, same, bad, t = reports
    pins = str(t / "pins.json")
    assert cli.main(["eval", "baseline", "show", "--dataset", "golden", "--baseline-file", pins]) == 1
    assert cli.main(["eval", "baseline", "pin", "--dataset", "golden", "--report", base, "--baseline-file", pins]) == 0
    capsys.readouterr()
    assert cli.main(["eval", "baseline", "show", "--dataset", "golden", "--baseline-file", pins]) == 0
    assert "label main" in capsys.readouterr().out
    assert gate("--dataset", "golden", "--baseline", "pinned", "--baseline-file", pins, "--candidate", same) == 0
    assert gate("--dataset", "golden", "--baseline", "pinned", "--baseline-file", pins, "--candidate", bad) == 1
    assert gate("--dataset", "other", "--baseline", "pinned", "--baseline-file", pins, "--candidate", same) == 2  # nothing pinned
    assert gate("--baseline", "pinned", "--baseline-file", pins, "--candidate", same) == 2  # needs --dataset
    assert cli.main(["eval", "baseline", "clear", "--dataset", "golden", "--baseline-file", pins]) == 0
    assert cli.main(["eval", "baseline", "show", "--dataset", "golden", "--baseline-file", pins]) == 1


def test_pin_refuses_wrong_dataset_incomplete_runs_and_a_pin_with_nowhere_to_live(reports):
    _ds, _p, base, _same, _bad, t = reports
    pins = str(t / "pins.json")
    assert cli.main(["eval", "baseline", "pin", "--dataset", "nope", "--report", base, "--baseline-file", pins]) == 2
    d = json.loads(open(base).read())
    d["run"]["status"] = "capped"
    (t / "cap.json").write_text(json.dumps(d))
    assert cli.main(["eval", "baseline", "pin", "--dataset", "golden", "--report", str(t / "cap.json"), "--baseline-file", pins]) == 2
    assert cli.main(["eval", "baseline", "pin", "--dataset", "golden", "--run", "r1"]) == 2  # memory store: nowhere to keep it
    assert cli.main(["eval", "baseline", "pin", "--dataset", "golden"]) == 2  # neither --run nor --report


def test_store_pins_for_a_run_and_visibility(tmp_path):
    ds, path = dataset(tmp_path)
    store = er.MemoryStore()
    cfg = er.EvalConfig(dataset=ds, target=er.RecordedTarget(recorded(tmp_path, ds)[9:]), metrics=["reference_check"])
    rid = er.start_run(store, cfg)
    er.run(store, rid, cfg)
    pin = eg.pin_run(store, "golden", rid, "svc", actor="alice")
    assert pin["run_id"] == rid and pin["pinned_by"] == "alice"
    assert eg.get_pin(store, "golden", "other") is None
    with pytest.raises(eg.GateInputError):
        eg.pin_run(store, "wrong-dataset", rid)
    with pytest.raises(KeyError):
        eg.pin_run(store, "golden", "no-such-run")
    side = eg.side_from_store(store, rid)
    res = eg.evaluate(side, side)
    assert res["verdict"] == "pass" and res["exit_code"] == 0
    assert eg.clear_pin(store, "golden", "svc") and not eg.clear_pin(store, "golden", "svc")


def test_the_gate_flags_are_documented_and_known_to_the_cli():
    parser = __import__("argparse").ArgumentParser()
    from context_compiler import eval_cli
    eval_cli.register(parser.add_subparsers())
    flags = eval_cli.known_flags(parser, "eval", "gate")
    assert {"--baseline", "--candidate", "--policy", "--format", "--out-junit", "--out-markdown", "--out-json"} <= flags
