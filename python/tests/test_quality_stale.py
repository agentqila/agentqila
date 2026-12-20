"""The offline stale-result families for the quality harness (context_compiler.quality_stale).

SYNTHETIC and stub-model only: this proves the mechanism (recent content untouched, the marker keeps the first and
last 200 bytes, a re-fetch restores the fact, a fact only in the cut middle is lost and the gate catches it). It is not
evidence about a real model; a real-model run is required before CC_STALE_TRUNCATE=on."""
import json

import pytest

from context_compiler import quality_ab as qa
from context_compiler import quality_stale as qs


def test_tasks_are_deterministic_pinned_and_solved_by_the_stub_at_o0():
    a, b = qs.goldens(), qs.goldens()
    assert [g.prompt_hash for g in a] == [g.prompt_hash for g in b] and len(a) == 48
    assert all(g.verify() and g.check and g.source == "synthetic" for g in a)
    stub = qa.StubModel()
    for g in a:
        assert qa.rust("check", {"check": g.check, "answer": stub.complete(g.prompt).text})["score"] == 1.0, g.task_id


def test_render_parse_roundtrip():
    msgs, _ = qs.conversation("stale_old_head", 3)
    assert qs.render(qs.parse(qs.render(msgs))) == qs.render(msgs)


def test_the_step_cuts_old_results_only():
    g = [t for t in qs.goldens(("stale_old_needed",), 1)][0]
    out, passes = qs.stale_compress(g.prompt, qs.LEVEL)
    assert passes == "stale_truncate:applied:5" and len(out) < len(g.prompt) * 0.6
    assert out.count("[cc:truncated v1 ") == 5 and "re-run the Read tool" in out
    tail_msgs = qs.parse(out)[-8:]  # the recent rounds, the closing text and the question are untouched
    assert tail_msgs == qs.parse(g.prompt)[-8:]


@pytest.mark.parametrize("family", qs.SAFE_FAMILIES)
def test_recent_head_tail_and_refetched_facts_stay_solved(family):
    store, rid = qs.run((family,))
    g = qa.gate(store, rid, [qs.LEVEL], 2.0)
    assert g["pass"], g
    scores = [r["score"] for (t, lvl, s), r in store.results_of(rid).items() if lvl == qs.LEVEL]
    assert scores and all(x == 1.0 for x in scores)


def test_a_fact_only_in_the_cut_middle_is_a_detected_regression():
    store, rid = qs.run((qs.REGRESSION_FAMILY,))
    g = qa.gate(store, rid, [qs.LEVEL], 2.0)
    assert not g["pass"] and "beyond the 2-point tolerance" in g["failures"][0]
    answers = {r["answer"] for (t, lvl, s), r in store.results_of(rid).items() if lvl == qs.LEVEL}
    assert answers == {"unknown"}


def test_evaluate_reports_detection_and_labels_itself_synthetic():
    res = qs.evaluate()
    assert res["detected"] is True and res["safe"]["gate_pass"] and not res["regression"]["gate_pass"]
    assert "SYNTHETIC" in res["label"] and "real model" in res["label"]
    json.dumps({k: v for k, v in res.items()})
