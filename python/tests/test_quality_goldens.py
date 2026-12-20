"""The versioned synthetic golden set: size, kinds, determinism, hash pinning, labelling, and that the offline stub
solves every task (so a score below 100 can only come from compression). Offline; the native extension does the hashing."""
from __future__ import annotations

import collections
import json

import pytest

from context_compiler import quality_ab as qa
from context_compiler import quality_goldens as qg


def test_set_has_150_plus_tasks_across_six_kinds():
    tasks = qg.load()
    assert len(tasks) >= 150 and len(tasks) == 180
    by = collections.Counter(t.kind for t in tasks)
    assert set(by) == {"lookup", "extract", "json_fields", "arithmetic", "multi_document", "needle"}
    assert min(by.values()) >= 25
    assert {t.size_tag for t in tasks} == {"s", "m", "l"}
    assert len({t.task_id for t in tasks}) == len(tasks) and len({t.prompt for t in tasks}) == len(tasks)
    assert all(t.check and t.source == "synthetic" and t.task_id.startswith("syn1-") for t in tasks)


def test_file_is_the_generator_output_and_labelled_synthetic():
    doc = json.loads(qg.GOLDEN_FILE.read_text(encoding="utf-8"))
    assert doc["synthetic"] is True and "SYNTHETIC" in doc["label"] and doc["version"] == 1 and doc["name"] == "synthetic-v1"
    assert doc == qg.build_document(), "the committed file differs from the generator: a changed set is a new version file"
    assert qg.generate() == qg.generate(), "deterministic"


def test_hashes_are_checked_on_load(tmp_path):
    doc = json.loads(qg.GOLDEN_FILE.read_text(encoding="utf-8"))
    edited = json.loads(json.dumps(doc))
    edited["tasks"][5]["prompt"] += " tampered"
    p = tmp_path / "x.json"
    p.write_text(json.dumps(edited), encoding="utf-8")
    with pytest.raises(qg.GoldenFileError):
        qg.load(p)  # whole-set hash
    edited["set_hash"] = qg.build_document()["set_hash"]
    # a prompt edited together with the set hash still fails its own pin
    edited["tasks"][5]["prompt_hash"] = doc["tasks"][5]["prompt_hash"]
    tasks = [{k: v for k, v in t.items() if k != "prompt_hash"} for t in edited["tasks"]]
    edited["set_hash"] = qa.rust("pin", {"prompt": qg._canonical(tasks)})["hash"]
    p.write_text(json.dumps(edited), encoding="utf-8")
    with pytest.raises(qg.GoldenFileError):
        qg.load(p)
    edited["synthetic"] = False
    p.write_text(json.dumps(edited), encoding="utf-8")
    with pytest.raises(qg.GoldenFileError):
        qg.load(p)


def test_the_offline_stub_solves_every_task_exactly():
    m = qa.StubModel()
    for t in qg.load():
        r = qa.rust("check", {"check": t.check, "answer": m.complete(t.prompt).text})
        assert r["score"] == 1.0, (t.task_id, r)


def test_losing_the_needed_fact_fails_the_check():
    """Each kind is sensitive to compression that drops its FACT lines (the stub answers 'unknown')."""
    m = qa.StubModel()
    seen = set()
    for t in qg.load():
        stripped = "\n".join(l for l in t.prompt.splitlines() if not l.startswith("FACT"))
        assert qa.rust("check", {"check": t.check, "answer": m.complete(stripped).text})["score"] < 1.0, t.task_id
        seen.add(t.kind)
    assert len(seen) == 6


def test_whole_set_runs_through_the_harness_and_a_lossy_compressor_is_caught():
    def drop_facts_at_o2(prompt, level):
        if level == "O2":
            return "\n".join(l for l in prompt.splitlines() if not l.startswith("FACT")), "drop"
        return prompt, "identity"
    s = qa.MemoryStore()
    rid = qa.run_offline(s, k=1, golden_set="file", compress=drop_facts_at_o2)
    by = {l["level"]: l for l in qa.run_report(s, rid)["summary"]["levels"]}
    assert by["O1"]["verdict"] == "safe" and by["O1"]["n"] == 180
    assert by["O2"]["verdict"] == "loss" and {b["kind"] for b in by["O2"]["by_kind"]} == set(qg.KINDS)
    assert not qa.gate(s, rid, ["O2"])["pass"]


def test_real_task_import_stays_opt_in_and_sanitised_path():
    for mode in ("off", "sealed"):
        with pytest.raises(qa.GoldenRefused):
            qa.make_golden("ws-1", "qa", "a real prompt", source="workspace", content_storage=mode)
    assert qa.make_golden("ws-2", "qa", "a real prompt", source="workspace", content_storage="on").source == "workspace"
    assert all(t.source == "synthetic" for t in qg.load())  # the file never carries workspace prompts


def test_new_version_must_use_new_ids():
    s = qa.MemoryStore()
    for t in qg.load():
        s.add_golden(t)
    t0 = qg.load()[0]
    with pytest.raises(qa.GoldenRefused):
        s.add_golden(qa.Golden(**{**t0.__dict__, "prompt": t0.prompt + "x"}).pinned())
