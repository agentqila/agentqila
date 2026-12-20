"""Blind human labelling queue and labels for judged scores (plan 2026-11-07, Task 16)."""
from __future__ import annotations

import json

import pytest

from context_compiler import eval_datasets as ed
from context_compiler import eval_judge as ej
from context_compiler import eval_runner as er

ALLOWED = {"pair_id", "item_id", "metric", "kind", "input", "output", "expected_output", "context", "rubric_id", "rubric_version"}


def make_run(n=12, extra=("i02", "i05"), store=None, **cfg_kw):
    """12 items with a reference check and a judged metric. Outputs for `extra` items contain the expected answer plus
    more: the exact reference check fails them while the stub judge still passes them (a disagreement)."""
    ds = ed.from_items("g", [{"item_id": f"i{i:02d}", "input": f"question {i}", "expected_output": f"answer {i}",
                              "check": {"type": "exact", "expected": f"answer {i}"}} for i in range(n)])
    outputs = {i["item_id"]: (i["expected_output"] + " and more" if i["item_id"] in extra else i["expected_output"]) for i in ds.items}
    store = store or er.MemoryStore()
    cfg = er.EvalConfig(dataset=ds, target=er.CallableTarget(lambda x: outputs[next(i["item_id"] for i in ds.items if i["input"] == x)]),
                        judge=ej.StubRubricJudge(), metrics=["reference_check", "answer_correctness"], env={}, git_sha="", run_id="r1", **cfg_kw)
    er.run(store, er.start_run(store, cfg), cfg)
    return store, ds


def test_disagreements_with_the_reference_check_come_first():
    store, _ = make_run()
    q = er.review_queue(store, "r1", min_pairs=3, fraction=0.0)["queue"]
    assert len(q) == 3
    assert {e["item_id"] for e in q[:2]} == {"i02", "i05"}, "check-versus-judge disagreements first"
    assert all(e["metric"] == "answer_correctness" for e in q), "only judged cells are labelled, never reference checks"


def test_the_queue_is_blind_and_carries_only_content_the_labeller_needs():
    store, _ = make_run()
    q = er.review_queue(store, "r1", min_pairs=12, fraction=1.0)["queue"]
    assert len(q) == 12
    for e in q:
        assert set(e) == ALLOWED, set(e) ^ ALLOWED
        assert e["rubric_id"] == "answer_correctness" and e["rubric_version"] == 1
    blob = json.dumps(q)
    for judge_trace in ('"score"', '"pass"', '"reason"', "stub", '"judge', "disagree", "0.5", "0.75"):
        assert judge_trace not in blob, judge_trace
    e = next(e for e in q if e["item_id"] == "i02")
    assert e["input"] == "question 2" and e["output"] == "answer 2 and more" and e["expected_output"] == "answer 2"


def test_the_queue_is_deterministic_and_excludes_what_a_labeller_already_labelled():
    store, _ = make_run()
    a = er.review_queue(store, "r1", min_pairs=6, fraction=0.0)["queue"]
    assert a == er.review_queue(store, "r1", min_pairs=6, fraction=0.0)["queue"]
    first = a[0]
    er.add_label(store, "r1", first["item_id"], first["metric"], 1, "alice")
    mine = er.review_queue(store, "r1", min_pairs=6, fraction=0.0, labeller="alice")["queue"]
    assert first["pair_id"] not in {e["pair_id"] for e in mine}
    assert first["pair_id"] in {e["pair_id"] for e in er.review_queue(store, "r1", min_pairs=6, fraction=0.0, labeller="bob")["queue"]}


def test_a_label_stores_labeller_metric_rubric_version_and_the_judge_label_but_returns_neither_score_nor_label():
    store, _ = make_run()
    r = er.add_label(store, "r1", "i02", "answer_correctness", 0, "alice")
    assert r == {"ok": True}, "the reply does not reveal what the judge said"
    (row,) = store.list_labels()
    assert (row["labeller"], row["metric"], row["rubric_id"], row["rubric_version"], row["judge_model"], row["kind"]) == \
        ("alice", "answer_correctness", "answer_correctness", 1, "stub", "binary")
    assert (row["human_label"], row["judge_label"], row["item_id"], row["run_id"]) == (0, 1, "i02", "r1"), "stub passed it, the human failed it"
    er.add_label(store, "r1", "i02", "answer_correctness", 1, "alice")  # relabel: one row
    assert [l["human_label"] for l in store.list_labels()] == [1]


def test_labels_are_refused_for_unknown_unscored_or_malformed_cells():
    store, _ = make_run()
    with pytest.raises(KeyError):
        er.add_label(store, "r1", "nope", "answer_correctness", 1, "alice")
    with pytest.raises(KeyError):
        er.add_label(store, "no-run", "i02", "answer_correctness", 1, "alice")
    with pytest.raises(ValueError):
        er.add_label(store, "r1", "i02", "answer_correctness", 1, "")
    with pytest.raises(ValueError):
        er.add_label(store, "r1", "i02", "answer_correctness", 7, "alice")
    with pytest.raises(ValueError):
        er.add_label(store, "r1", "i02", "reference_check", 1, "alice")  # a mechanical check is not labelled
    unscored = {"item_id": "x", "metric": "answer_correctness", "score": None, "pass": None, "unscored": True, "unscored_code": "no_json_score",
                "reason": None, "judge_model": "stub", "judge_provider": "stub", "rubric_id": "answer_correctness", "rubric_version": 1,
                "dataset_id": "g", "dataset_version": "v", "cost_usd": 0.0}
    store.add_score("r1", unscored)
    with pytest.raises(ValueError):
        er.add_label(store, "r1", "x", "answer_correctness", 1, "alice")
    assert store.list_labels() == []


def test_sealed_and_content_off_workspaces_have_no_queue():
    store, _ = make_run()
    sealed = er.review_queue(store, "r1", privacy_mode="sealed")
    assert sealed["queue"] == [] and sealed["reason"] == "sealed"
    off, _ = make_run(client_limits={"store_content": False})  # outputs were never stored
    q = er.review_queue(off, "r1", min_pairs=12, fraction=1.0)
    assert q["queue"] == [] and q["skipped_no_content"] == 12 and q["reason"] == "no_stored_content"
    sealed_run, _ = make_run(privacy_mode="sealed", metrics=None) if False else (None, None)


def test_other_workspaces_runs_have_no_queue_and_cannot_be_labelled():
    store, _ = make_run()
    other = er.MemoryStore("ws_other")
    with pytest.raises(KeyError):
        er.review_queue(other, "r1")
    with pytest.raises(KeyError):
        er.add_label(other, "r1", "i02", "answer_correctness", 1, "alice")


def test_thirty_labels_through_add_label_calibrate_the_judge_end_to_end():
    store, ds = make_run(n=40, extra=())
    for i in ds.items:
        h = 1 if i["item_id"] < "i35" else 0  # the stub judge passes every one: humans agree on 35 of 40
        er.add_label(store, "r1", i["item_id"], "answer_correctness", h, "alice")
    g = er.calibration(store)["groups"][0]
    assert g["n"] == 40 and g["status"] in ("needs_human_review", "judge_ok") and g["raw_agreement"] == pytest.approx(35 / 40)
    assert g["kappa"] is None or g["kappa"] < 0.6, "a judge that passes everything has no chance-corrected agreement"
