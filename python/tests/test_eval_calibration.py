"""Judge calibration from human labels and --require-calibrated-judge (plan 2026-11-07, Task 15)."""
from __future__ import annotations

import contextlib
import json

import pytest

from context_compiler import cli
from context_compiler import eval_cli
from context_compiler import eval_datasets as ed
from context_compiler import eval_runner as er


def label(i, judge, human, *, metric="answer_correctness", ver=1, model="stub", kind="binary", run="r1", labeller="alice"):
    return {"run_id": run, "item_id": f"i{i}", "metric": metric, "rubric_id": metric, "rubric_version": ver, "judge_model": model,
            "kind": kind, "judge_label": judge, "human_label": human, "labeller": labeller}


def agreeing(n, **kw):
    return [label(i, i % 2, i % 2, **kw) for i in range(n)]


def test_29_agreeing_labels_are_too_few_and_30_make_the_judge_ok():
    s = er.MemoryStore()
    for r in agreeing(29):
        s.add_label(r)
    g = er.calibration(s)["groups"][0]
    assert (g["n"], g["status"]) == (29, "too_few_labels") and g["kappa"] == 1.0, "kappa and the count are reported with the status"
    s.add_label(label(29, 1, 1))
    assert er.calibration(s)["groups"][0]["status"] == "judge_ok"


def test_a_new_rubric_version_or_judge_model_resets_the_status():
    s = er.MemoryStore()
    for r in agreeing(40):
        s.add_label(r)
    assert er.judge_calibration_status(s, "stub", "answer_correctness", 1)["status"] == "judge_ok"
    v2 = er.judge_calibration_status(s, "stub", "answer_correctness", 2)
    assert (v2["status"], v2["n"]) == ("too_few_labels", 0)
    assert er.judge_calibration_status(s, "other-judge", "answer_correctness", 1)["n"] == 0


def test_a_weak_judge_needs_human_review_with_raw_agreement_and_kappa_both_reported():
    s = er.MemoryStore()
    pairs = [(1, 1)] * 10 + [(0, 0)] * 6 + [(1, 0)] * 8 + [(0, 1)] * 8
    for i, (j, h) in enumerate(pairs):
        s.add_label(label(i, j, h))
    g = er.calibration(s)["groups"][0]
    assert g["status"] == "needs_human_review" and g["raw_agreement"] == pytest.approx(16 / 32) and g["kappa"] < 0.6


def test_ordinal_labels_are_calibrated_with_weighted_kappa():
    s = er.MemoryStore()
    for i in range(40):
        h = i % 5 + 1
        s.add_label(label(i, h, h, kind="ordinal", metric="answer_relevancy"))
    g = er.calibration(s)["groups"][0]
    assert (g["metric"], g["status"], g["kappa"]) == ("answer_relevancy", "judge_ok", 1.0)


def test_label_rows_are_validated_at_the_door():
    s = er.MemoryStore()
    for bad in (label(1, 2, 1), label(1, 1, 6, kind="ordinal"), label(1, 0, 1, kind="ordinal"), {**label(1, 1, 1), "judge_model": ""},
                {**label(1, 1, 1), "kind": "weird"}):
        with pytest.raises(er.StoreError):
            s.add_label(bad)
    s.add_label(label(1, 1, 1))
    s.add_label(label(1, 1, 0))  # the same labeller may change their label: one row per (run, item, metric, labeller)
    assert [l["human_label"] for l in s.list_labels()] == [0]
    s.add_label(label(1, 1, 1, labeller="bob"))
    assert len(s.list_labels()) == 2


def test_other_workspaces_labels_are_not_seen():
    a, b = er.MemoryStore("ws_a"), er.MemoryStore("ws_b")
    a.add_label(label(1, 1, 1))
    assert len(a.list_labels()) == 1 and er.calibration(b)["groups"] == []


# --- the CLI flag ------------------------------------------------------------------------------------------------

def _run(tmp_path, store, *extra):
    ds = ed.from_items("g", [{"item_id": "a", "input": "q", "expected_output": "e", "check": {"type": "exact", "expected": "e"}}])
    path = ed.save(ds, tmp_path / "d.jsonl")
    out = tmp_path / "o.jsonl"
    out.write_text(json.dumps({"item_id": "a", "output": "e"}) + "\n", encoding="utf-8")

    @contextlib.contextmanager
    def fake_store(kind, dsn, workspace="default", namespace="ns_unassigned"):
        yield store
    orig = eval_cli._store
    eval_cli._store = fake_store
    try:
        return cli.main(["eval", "run", "--dataset", str(path), "--target", f"recorded:{out}", *extra])
    finally:
        eval_cli._store = orig


def test_require_calibrated_judge_passes_only_with_enough_agreeing_labels(tmp_path, capsys):
    judged = ["--judge", "stub", "--metrics", "answer_correctness", "--require-calibrated-judge"]
    s = er.MemoryStore()
    assert _run(tmp_path, s, *judged) == 2
    err = capsys.readouterr().err
    assert "judge_not_calibrated" in err and "too_few_labels" in err and "0 label" in err
    for r in agreeing(29):
        s.add_label(r)
    assert _run(tmp_path, s, *judged) == 2
    s.add_label(label(29, 1, 1))
    assert _run(tmp_path, s, *judged) == 0


def test_a_new_rubric_version_makes_the_flag_refuse_again(tmp_path, monkeypatch):
    s = er.MemoryStore()
    for r in agreeing(40):
        s.add_label(r)
    judged = ["--judge", "stub", "--metrics", "answer_correctness", "--require-calibrated-judge"]
    assert _run(tmp_path, s, *judged) == 0
    from context_compiler import eval_judge as ej
    real = ej.load_rubric
    monkeypatch.setattr(ej, "load_rubric", lambda rid, d=None: type(real(rid, d))(**{**real(rid, d).__dict__, "version": 2}))
    assert _run(tmp_path, s, *judged) == 2, "version 2 of the rubric has no labels yet"


def test_the_flag_does_not_block_a_run_with_no_judged_metric(tmp_path):
    assert _run(tmp_path, er.MemoryStore(), "--metrics", "reference_check", "--require-calibrated-judge") == 0


def test_a_judge_with_enough_labels_but_kappa_under_the_bar_is_refused_and_the_bars_come_from_rust(tmp_path, capsys):
    s = er.MemoryStore()
    pairs = [(1, 1)] * 10 + [(0, 0)] * 6 + [(1, 0)] * 8 + [(0, 1)] * 8  # 32 labels, kappa well under 0.6
    for i, (j, h) in enumerate(pairs):
        s.add_label(label(i, j, h))
    judged = ["--judge", "stub", "--metrics", "answer_correctness", "--require-calibrated-judge"]
    assert _run(tmp_path, s, *judged) == 2
    err = capsys.readouterr().err
    assert "needs_human_review" in err and "32 label" in err and "kappa >= 0.6" in err and "needs 30" in err
    assert eval_cli.er_min_labels() == er.rust("calibration", {"rows": []})["min_labels"] == 30
    assert eval_cli.er_kappa_bar() == 0.6
