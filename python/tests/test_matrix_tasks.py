"""The compression matrix, offline: spec as data, seeded input generators, the Rust sub-kind detector on them, the matrix-v1
task set (hash pinning, determinism, difficulty knobs) and the positive control with the stub model.

SYNTHETIC and stub-model only: this proves the harness can see harm (a deleted needed span is detected, every family) and sees none
where a lossless technique keeps the information. It says nothing about a real model."""
import gzip
import json

import pytest

from context_compiler import _core
from context_compiler import matrix_inputs as mi
from context_compiler import matrix_tasks as mt
from context_compiler import matrix_techniques as tx
from context_compiler import quality_ab as qa


@pytest.fixture(scope="module")
def loaded():
    return mt.load()


# ------------------------------------------------------------------ spec as data

def test_spec_cells_match_the_plan_table():
    s = tx.spec()
    assert set(s["cells"]) == set(s["types"]) and all(set(row) == set(s["technique_order"]) for row in s["cells"].values())
    assert (len(tx.cells("F")), len(tx.cells("c"))) == (41, 12)
    assert s["n_full"] == 60 and s["n_cheap"] == 20
    assert s["cells"]["K1"]["S1"] == "F" and s["cells"]["P1"]["R1"] == "L"
    for t, row in s["cells"].items():
        for tech in row:
            assert tech in s["techniques"]
    assert s["techniques"]["X1"]["needs_query"] and s["techniques"]["Z1"]["lossless"] and not s["techniques"]["X3"]["lossless"]


def test_every_type_has_two_families_a_builder_and_a_detector_label():
    s = tx.spec()
    for t, info in s["types"].items():
        assert len(info["families"]) == 2
        if t != "K1":
            assert info["detects"]
            for fam in info["families"]:
                assert (t, fam) in mt.BUILDERS


# ------------------------------------------------------------------ generators and the Rust detector

@pytest.mark.parametrize("t", [t for t in tx.spec()["types"] if t != "K1"])
@pytest.mark.parametrize("size", ["1k", "4k", "16k"])
def test_generator_is_deterministic_sized_and_detected(t, size):
    a, b = mi.generate(t, size, 7), mi.generate(t, size, 7)
    assert a == b and a != mi.generate(t, size, 8)
    target = mi.SIZE_TAGS[size] * mi.CHARS_PER_TOKEN
    assert 0.9 * target <= len(a) <= 1.6 * target
    assert _core.content_sub_kind(a) in tx.spec()["types"][t]["detects"]


def test_sub_kind_and_filler_ratio_bindings():
    assert _core.content_sub_kind(mi.generate("P2", "1k", 1)) == "filler_prose"
    assert _core.content_filler_ratio(mi.generate("P2", "4k", 1)) > 0.08 > _core.content_filler_ratio(mi.generate("P1", "4k", 1))


# ------------------------------------------------------------------ the set

def test_set_shape_labels_and_counts(loaded):
    goldens, meta = loaded
    assert len(goldens) == 13 * 60
    doc = json.loads(gzip.decompress(mt.GOLDEN_FILE.read_bytes()))
    assert doc["synthetic"] is True and "SYNTHETIC" in doc["label"] and doc["name"] == "matrix-v1" and doc["version"] == 1
    for g in goldens:
        assert g.verify() and g.source == "synthetic" and g.check["type"] == "regex"
        sess = qa.parse_session(g.prompt)
        assert sess and sess[1][-1]["role"] == "user" and "Reply with the value only." in sess[1][-1]["content"]
    for t in tx.spec()["types"]:
        fams = [meta[g.task_id].family for g in goldens if g.kind == t]
        assert len(fams) == 60 and set(fams) == set(tx.spec()["types"][t]["families"])
        assert [meta[g.task_id].family for g in goldens if g.kind == t][:4] == [tx.spec()["types"][t]["families"][i % 2] for i in range(4)]


def test_committed_file_equals_the_generator_and_is_deterministic():
    assert mt.GOLDEN_FILE.read_bytes() == mt.encode(mt.build_document())
    assert mt.build(mt.make_params()[3]) == mt.build(mt.make_params()[3])


def test_tampered_files_are_refused(tmp_path):
    doc = json.loads(gzip.decompress(mt.GOLDEN_FILE.read_bytes()))
    bad = json.loads(json.dumps(doc))
    bad["tasks"][0]["reference"] = "tampered"
    p = tmp_path / "set.json.gz"
    p.write_bytes(gzip.compress(json.dumps(bad).encode()))
    with pytest.raises(mt.MatrixFileError, match="set hash"):
        mt.load(p)
    # a consistent edit of the parameters (set hash recomputed) still fails the per-prompt pin
    bad = json.loads(json.dumps(doc))
    bad["tasks"][0]["distractors"] += 1
    bad["set_hash"] = qa.rust("pin", {"prompt": mt._canonical(bad["tasks"])})["hash"]
    p.write_bytes(gzip.compress(json.dumps(bad).encode()))
    with pytest.raises(mt.MatrixFileError, match="pinned prompt"):
        mt.load(p)
    # not declared synthetic
    bad = json.loads(json.dumps(doc))
    bad["synthetic"] = False
    p.write_bytes(gzip.compress(json.dumps(bad).encode()))
    with pytest.raises(mt.MatrixFileError, match="synthetic"):
        mt.load(p)


def test_difficulty_knobs_change_the_prompts_and_a_new_version_verifies(tmp_path):
    base = mt.make_params()
    harder = mt.make_params({"J1": {"distractors": 9, "sizes": [2000, 8000]}})
    j = [p for p in harder if p["type"] == "J1"]
    assert {p["distractors"] for p in j} == {9} and {p["size_tokens"] for p in j} == {2000, 8000}
    assert [p for p in base if p["type"] == "L1"] == [p for p in harder if p["type"] == "L1"]
    assert mt.build(base[0]).messages != mt.build(j[0]).messages
    # a different needle position moves the needed span (answer position knob)
    early = mt.build({**base[0], "position": 0.1})
    late = mt.build({**base[0], "position": 0.9})
    t_early, t_late = mt.tool_text(qa.session_prompt(mi.SYSTEM, early.messages)), mt.tool_text(qa.session_prompt(mi.SYSTEM, late.messages))
    assert t_early.index(early.spans[0]) < len(t_early) * 0.4 < len(t_late) * 0.6 < t_late.index(late.spans[0])
    out = tmp_path / "v2.json.gz"
    mt.write(out, {"P1": {"distractors": 6}}, version=2, name="matrix-v1-test")
    goldens, _ = mt.load(out, types=("P1",), per_type=5)
    assert len(goldens) == 5


def test_first_line_check_accepts_extra_text_and_rejects_wrong_values():
    chk = mt._check("amber-48213")
    ok = lambda a: qa.rust("check", {"check": chk, "answer": a})["score"] == 1.0  # noqa: E731
    assert ok("amber-48213") and ok("amber-48213\nbecause the record says so") and ok("  `amber-48213` (the code)") and ok("**amber-48213**")
    assert not ok("amber-482139") and not ok("The code is amber-48213") and not ok("unknown") and not ok("")
    num = mt._check("42")
    assert qa.rust("check", {"check": num, "answer": "42 days"})["score"] == 1.0
    assert qa.rust("check", {"check": num, "answer": "42.5"})["score"] == 0.0
    assert qa.rust("check", {"check": num, "answer": "142"})["score"] == 0.0
    assert qa.rust("check", {"check": num, "answer": "42."})["score"] == 1.0


# ------------------------------------------------------------------ stub model, positive control, safe cells

@pytest.fixture(scope="module")
def stub_world(loaded):
    goldens, meta = loaded
    return goldens, meta, mt.MatrixStub(meta, {g.task_id: g.reference for g in goldens}), mt.make_compress(meta)


def _score(world, g, prompt):
    return qa.rust("check", {"check": g.check, "answer": world[2].complete(prompt).text})["score"]


def test_stub_solves_every_original_task(stub_world):
    for g in stub_world[0]:
        assert _score(stub_world, g, g.prompt) == 1.0, g.task_id


def test_positive_control_loses_at_least_80_points_in_every_family(stub_world):
    goldens, meta, _, comp = stub_world
    loss = {}
    for g in goldens:
        new, passes = comp(g.prompt, mt.CONTROL)
        assert new != g.prompt and passes.split(":")[1] == "1", g.task_id
        k = (g.kind, meta[g.task_id].family)
        loss.setdefault(k, []).append(1 - _score(stub_world, g, new))
    assert len(loss) == 26
    for k, v in loss.items():
        assert sum(v) / len(v) * 100 >= 80, k


def test_the_control_removes_only_the_needed_span(stub_world):
    goldens, meta, _, comp = stub_world
    g = goldens[0]
    new, _ = comp(g.prompt, mt.CONTROL)
    before, after = mt.tool_text(g.prompt), mt.tool_text(new)
    span = meta[g.task_id].spans[0]
    assert span in before and span not in after and len(before) - len(after) == len(span)


@pytest.mark.parametrize("t,tech", [("J1", "Z1"), ("J2", "Z1"), ("H1", "Z4"), ("L1", "Z3"), ("L1", "Z2"), ("T1", "Z2"), ("C1", "Z0"),
                                    ("G1", "Z2"), ("D1", "Z0"), ("B1", "Z1"), ("P1", "Z0"), ("L2", "Z3")])
def test_lossless_cells_show_no_loss_with_the_stub(stub_world, t, tech):
    goldens = [g for g in stub_world[0] if g.kind == t][:30]
    for g in goldens:
        new, _ = stub_world[3](g.prompt, tech)
        assert _score(stub_world, g, new) == 1.0, (g.task_id, tech)


def test_head_and_tail_cut_is_seen_as_a_loss_and_recent_history_is_kept(stub_world):
    goldens, meta, _, comp = stub_world
    cut = [g for g in goldens if g.kind == "J1"][:20]
    assert sum(_score(stub_world, g, comp(g.prompt, "X3")[0]) for g in cut) / 20 <= 0.1
    hist = {f: [g for g in goldens if g.kind == "K1" and meta[g.task_id].family == f][:15] for f in ("history_old", "history_recent")}
    old = sum(_score(stub_world, g, comp(g.prompt, "S1")[0]) for g in hist["history_old"]) / 15
    recent = sum(_score(stub_world, g, comp(g.prompt, "S1")[0]) for g in hist["history_recent"]) / 15
    assert old <= 0.1 and recent == 1.0


def test_the_question_is_never_compressed(stub_world):
    g = stub_world[0][0]
    for tech in ("Z1", "X1", "X3", "N0"):
        new, _ = stub_world[3](g.prompt, tech)
        assert qa.parse_session(new)[1][-1] == qa.parse_session(g.prompt)[1][-1]


# ------------------------------------------------------------------ M1 savings measurement

def test_savings_measurement_is_counts_only_and_deterministic():
    a = tx.measure_savings(seeds=(1,), sizes=("1k", "4k"), only=["J1", "L2"])
    assert a == tx.measure_savings(seeds=(1,), sizes=("1k", "4k"), only=["J1", "L2"])
    by = {(r["type"], r["technique"]): r for r in a["cells"]}
    assert by[("J1", "Z1")]["tokens_saved_pct"] > 50 and by[("L2", "Z3")]["tokens_saved_pct"] == 0.0
    assert by[("L2", "Z3")]["cost_saved_pct_cached_prefix"] == 0.0     # unchanged block: no cache break
    assert by[("J1", "X3")]["tokens_saved_pct"] > 90
    assert a["detector_agreement"]["J1"] == {"inputs": 2, "agree": 2, "expected": ["json"]}
    text = json.dumps(a)
    assert "Reply with" not in text and "def " not in text

