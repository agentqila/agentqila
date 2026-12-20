"""Phase 0 calibration after the first real run (Haiku, matrix-v1): completed calls only, resume, the per-type cost estimator held to
the measured figures, the matrix-v2 set. Offline (stub models, no network, no key, no spend). SYNTHETIC."""
import gzip
import importlib.util
import json
import re
from pathlib import Path

import pytest

from context_compiler import matrix_tasks as mt
from context_compiler import quality_ab as qa

ROOT = Path(__file__).resolve().parents[2]
V2 = mt.GOLDEN_DIR / "matrix-v2.json.gz"
KNOBS_V2 = Path(__file__).resolve().parent / "data" / "matrix-v2-knobs.json"
MEASURED = json.loads((Path(__file__).parent / "fixtures" / "matrix_phase0_measured.json").read_text(encoding="utf-8"))
NL = chr(10)


@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("quality_matrix_experiment", ROOT / "scripts" / "quality_matrix_experiment.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def world():
    goldens, meta = mt.load()
    return goldens, meta, {g.task_id: g.reference for g in goldens}


def _run(script, tmp_path, *extra, model=None, name="r"):
    out = tmp_path / f"{name}.json"
    rc = script.main(["--dry-run", "--out", str(out), "--progress-every", "0", *extra], env={}, model=model)
    return rc, (json.loads(out.read_text(encoding="utf-8")) if out.exists() else None)


def _capped_model(world, per_call=0.001):
    _, meta, refs = world

    class Capped(mt.MatrixStub):
        _price = (0.0, 0.0)

        def complete(self, prompt, **kw):
            r = super().complete(prompt, **kw)
            r.cost_usd = per_call
            return r
    return Capped(meta, refs)


# ---------------------------------------------------------------- 1. completed calls only, resume

def test_a_family_the_cap_stopped_is_incomplete_not_failed(script, tmp_path, world):
    m = _capped_model(world)
    log = tmp_path / "calls.jsonl"
    rc, o = _run(script, tmp_path, "--phase", "0", "--n", "10", "--types", "J2,K1,P1", "--cap-usd", "0.014", "--log", str(log), model=m)
    assert rc == 0 and o["run"]["status"] == "capped"
    by = {c["type"]: c for c in o["calibration"]}
    assert by["J2"]["status"] == "blind" and by["J2"]["scored"] == 10
    k1 = by["K1"]
    # 14 calls fit under the cap: 10 for J2, then 4 for K1. All 4 passed: the rate is 4/4 and there is NO difficulty status
    assert k1["scored"] == 4 and k1["tasks"] == 10 and k1["original_pass_rate"] == 1.0
    assert k1["status"] == "incomplete" and k1["suggest"] == {} and "--resume-log" in k1["note"]
    # the type the cap never reached is listed as incomplete with nothing scored, never as a failure
    assert by["P1"]["status"] == "incomplete" and by["P1"]["scored"] == 0 and by["P1"]["original_pass_rate"] is None
    assert set(o["knobs_proposal"]) == {"J2"}
    md = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert "| K1 | 4 / 10 |" in md and "incomplete" in md


def test_resume_finishes_only_the_missing_family_without_paying_again(script, tmp_path, world):
    log = tmp_path / "calls.jsonl"
    m1 = _capped_model(world)
    _run(script, tmp_path, "--phase", "0", "--n", "10", "--types", "J2,K1", "--cap-usd", "0.014", "--log", str(log), model=m1)
    first = [json.loads(x) for x in log.read_text().splitlines()]
    assert len(first) == 14
    m2 = _capped_model(world)
    log2 = tmp_path / "calls2.jsonl"
    rc, o = _run(script, tmp_path, "--phase", "0", "--n", "10", "--types", "J2,K1", "--only-types", "K1", "--cap-usd", "1",
                 "--resume-log", str(log), "--log", str(log2), model=m2, name="second")
    assert rc == 0 and o["run"]["status"] == "completed"
    assert m2.calls == 6                                         # K1 had 4 of 10: only the other 6 are sent
    assert o["run"]["calls_resumed_from_log"] == 4 and abs(o["run"]["spend_usd"] - 0.006) < 1e-9
    k1 = o["calibration"][0]
    assert [c["type"] for c in o["calibration"]] == ["K1"] and k1["scored"] == 10 and k1["status"] == "blind"
    sent = {(e["task"], e["arm"], e["sample"]) for e in map(json.loads, log2.read_text().splitlines())}
    assert not sent & {(e["task"], e["arm"], e["sample"]) for e in first}      # nothing is paid for twice


def test_resume_log_failures_count_and_a_missing_log_is_ignored(script, tmp_path, world):
    goldens, meta, refs = world
    ids = [g.task_id for g in goldens if g.kind == "C1"][:10]
    log = tmp_path / "old.jsonl"
    rows = [json.dumps({"calls": i + 1, "spend_usd": 0.001, "task": t, "kind": "C1", "arm": "O0", "sample": 0,
                        "score": 0.0 if i < 3 else 1.0, "tokens_in": 100, "latency_ms": 1}) for i, t in enumerate(ids)]
    log.write_text(NL.join(rows) + NL, encoding="utf-8")
    rc, o = _run(script, tmp_path, "--phase", "0", "--n", "10", "--types", "C1", "--resume-log", f"{log},{tmp_path / 'nope.jsonl'}")
    c = o["calibration"][0]
    assert rc == 0 and o["run"]["calls"] == 0 and c["scored"] == 10 and c["original_pass_rate"] == 0.7 and c["status"] == "too_hard"
    assert o["knobs_proposal"] == {"C1": c["suggest"]}


def test_only_types_filters_both_phases_and_refuses_an_unknown_one(script, tmp_path):
    rc, o = _run(script, tmp_path, "--phase", "1", "--cells", "J1:Z1,L1:Z3", "--only-types", "L1", "--n", "6", "--k", "1")
    assert rc == 0 and [(c["type"], c["technique"]) for c in o["cells"]] == [("L1", "Z3")]
    assert _run(script, tmp_path, "--phase", "0", "--only-types", "Q9")[0] == 2


# ---------------------------------------------------------------- 2. the cost estimator against the measured run

def test_estimator_is_within_10_percent_of_the_measured_cost_per_type(script, world):
    """The first real phase 0 run: 504 calls reached 0.70 USD; the old estimate was 29 percent low (0.0011 a call, 0.0014 measured).
    Per type, the estimator's input tokens and cost for the same tasks must be within 10 percent of what was measured."""
    goldens, _, _ = world
    pin, pout = MEASURED["price_in_per_token"], MEASURED["price_out_per_token"]
    tot_est = tot_meas = 0.0
    for t, m in MEASURED["types"].items():
        tasks = [g for g in goldens if g.kind == t][: m["calls"]]
        assert len(tasks) == m["calls"]
        tok = sum(script._tokens(g.prompt, t) for g in tasks)
        assert abs(tok - m["tokens_in"]) / m["tokens_in"] < 0.10, (t, tok, m["tokens_in"])
        est = tok * pin + m["calls"] * script._out_tokens(t) * pout
        assert abs(est - m["cost_usd"]) / m["cost_usd"] < 0.10, (t, est, m["cost_usd"])
        tot_est += est
        tot_meas += m["cost_usd"]
    assert abs(tot_est - tot_meas) / tot_meas < 0.03
    assert tot_meas > 0.69      # the fixture is the run that hit the 0.70 cap


def test_old_estimate_was_low_and_the_margin_is_applied(script, world):
    goldens, _, _ = world
    old = sum(int(len(qa.session_text(g.prompt)) / 3.0) + 50 for t, m in MEASURED["types"].items() for g in [x for x in goldens if x.kind == t][: m["calls"]])
    meas = sum(m["tokens_in"] for m in MEASURED["types"].values())
    assert old < meas * 0.8                          # the 3.0 chars per token estimate was more than 20 percent low
    assert script.MARGIN == 1.15
    p = {"calls": 10, "input_tokens": 1_000_000, "out_tokens": 3000}
    assert script.estimate_usd(p, 1e-7, 5e-7, script.MARGIN) == round(script.estimate_usd(p, 1e-7, 5e-7) * 1.15, 4)


def test_runner_prints_the_estimate_with_margin_and_refuses_on_it(script, tmp_path, world, capsys):
    _, meta, refs = world

    class Priced(mt.MatrixStub):
        _price = (1e-7, 5e-7)
    rc, o = _run(script, tmp_path, "--phase", "0", "--n", "10", "--types", "J1", "--cap-usd", "0.05", model=Priced(meta, refs))
    out = capsys.readouterr().out
    assert rc == 0 and "estimate with margin (15 percent): $" in out
    bare, withm = [float(x) for x in re.findall(r"\$([0-9.]+)", out)[:2]]
    assert abs(withm - bare * 1.15) < 0.0002
    cap = round((bare + withm) / 2, 4)           # a cap between the bare and the margin figure refuses
    m = Priced(meta, refs)
    assert _run(script, tmp_path, "--phase", "0", "--n", "10", "--types", "J1", "--cap-usd", str(cap), model=m, name="tight")[0] == 2 and m.calls == 0


def test_phase_1_estimate_with_margin_on_v1(script, world):
    goldens, meta, _ = world
    cells = script.parse_cells("all-first")
    full = script.plan(goldens, cells, 60, 20, 0, 3, mt.make_compress(meta))
    est = script.estimate_usd(full, *script.PLAN_PRICES["haiku"], script.MARGIN)
    assert 5.5 < est < 6.5, est       # was about 4.4 with the 3.0 chars per token estimate: over the 4.50 cap now


# ---------------------------------------------------------------- 3. matrix-v2

@pytest.fixture(scope="module")
def v2():
    return mt.load(V2)


def test_v2_is_hash_pinned_versioned_and_leaves_v1_untouched(v2):
    doc = json.loads(gzip.decompress(V2.read_bytes()))
    assert doc["name"] == "matrix-v2" and doc["version"] == 2 and doc["synthetic"] is True and len(doc["tasks"]) == 780
    assert all(t["task_id"].startswith("mx2-") and t["gen"] == 2 for t in doc["tasks"])
    v1 = json.loads(gzip.decompress(mt.GOLDEN_FILE.read_bytes()))
    assert v1["name"] == "matrix-v1" and all("gen" not in t for t in v1["tasks"])
    assert mt.encode(mt.build_document(None, version=1, name="matrix-v1")) == mt.GOLDEN_FILE.read_bytes()


def test_v2_committed_file_equals_the_committed_knobs():
    knobs = json.loads(KNOBS_V2.read_text(encoding="utf-8"))
    assert mt.encode(mt.build_document(knobs, version=2, name="matrix-v2")) == V2.read_bytes()


def test_v2_knobs_are_the_per_type_rule_applied_to_the_measured_pass_rates(script):
    """Rebuilds the knobs from the stored phase 0 figures: blind families go up, in-band types are kept, too-hard families are held."""
    want = {}
    for t, m in MEASURED["types"].items():
        if t == "K1":       # incomplete in the real run: no status, no change
            continue
        want[t] = script.propose(t, m["reported_status"], m["original_pass_rate"], mt.knobs_for(t), m["by_family"])
    assert want == json.loads(KNOBS_V2.read_text(encoding="utf-8"))
    assert want["T1"]["distractors"] == {"exact_token": 19, "order": 19} and mt.knobs_for("T1")["distractors"] == 3     # blind: raised hard
    assert want["G1"]["distractors"] == {"needle": 3, "aggregate": 3} and want["D1"]["distractors"] == {"diff_understanding": 3, "aggregate": 3}   # in band: kept
    assert want["L1"]["distractors"]["order"] == 3 and want["J1"]["distractors"]["structure"] == 3        # too hard: not eased, the bug is fixed instead
    assert want["J1"]["distractors"]["needle"] == 19 and want["J2"]["distractors"]["needle"] == 3       # J2 needle 95 percent sits in the band
    for t, kn in want.items():          # no task grows past the real-token ceiling
        for fam, sizes in kn["sizes"].items():
            assert max(sizes) <= max(max(mt.knobs_for(t)["sizes"]), mt.REAL_TOKEN_CEILING * script.TYPE_CHARS_PER_TOKEN[t] / 4), (t, fam)


def test_v2_prompts_stay_inside_the_cost_ceiling(v2, script):
    goldens, _ = v2
    for t in script.TYPE_CHARS_PER_TOKEN:
        toks = [script._tokens(g.prompt, t) for g in goldens if g.kind == t][:40]
        assert max(toks) < 52000, (t, max(toks))     # about 0.005 USD of input at Haiku prices


def test_v2_stub_solves_every_original_and_controls_lose_at_least_80_points(v2):
    goldens, meta = v2
    refs = {g.task_id: g.reference for g in goldens}
    stub = mt.MatrixStub(meta, refs)
    compress = mt.make_compress(meta)
    by = {}
    for g in goldens:
        if int(g.task_id.rsplit("-", 1)[1]) >= 12:      # 12 tasks per type are enough for the gate; load() already regenerated all 780
            continue
        ok_o = qa.rust("check", {"check": g.check, "answer": stub.complete(g.prompt).text})["score"]
        ok_c = qa.rust("check", {"check": g.check, "answer": stub.complete(compress(g.prompt, mt.CONTROL)[0]).text})["score"]
        assert ok_o == 1.0, g.task_id
        d = by.setdefault((g.kind, meta[g.task_id].family), [0, 0, 0])
        d[0] += 1
        d[1] += ok_o
        d[2] += ok_c
    assert len(by) == 26
    for k, (n, o, c) in by.items():
        assert (o - c) / n * 100 >= 80, k


def test_l_order_bug_is_fixed_in_v2_and_present_in_v1(v2, world):
    """v1: the three failure lines carry random timestamps, so 'first in the log' and 'earliest timestamp' disagree (they agree in about
    a third of the tasks, the rate Haiku passed: 7 of 20 on L1 and on L2). v2: ascending timestamps, consistent with the position."""
    def failure_lines(goldens, g):
        return [l for l in mt.tool_text(g.prompt).split(NL) if "failed with code" in l]

    def stamp(l):
        return l.split(" ")[0]
    order_v1 = [x for x in world[0] if x.kind in ("L1", "L2") and "-order-" in x.task_id]
    agree_v1 = sum(min(failure_lines(None, g), key=stamp).find(g.reference) >= 0 for g in order_v1)
    assert len(order_v1) == 60 and agree_v1 < 0.5 * len(order_v1)
    order_v2 = [x for x in v2[0] if x.kind in ("L1", "L2") and "-order-" in x.task_id]
    assert len(order_v2) == 60
    for g in order_v2:
        lines = failure_lines(None, g)
        assert len(lines) == 3 and lines[0].find(g.reference) >= 0 and lines == sorted(lines, key=stamp)
        assert "listed first, reading the log from the top" in qa.session_text(g.prompt)


def test_j1_structure_in_v2_needs_no_counting(v2):
    structure = [g for g in v2[0] if g.kind == "J1" and "-structure-" in g.task_id]
    assert len(structure) == 30
    found = set()
    for g in structure:
        q = qa.session_text(g.prompt).split(NL)[-1]
        m = re.search(r"(FIRST|SECOND-TO-LAST|LAST) element", q)
        assert "index" not in q and m
        found.add(m.group(1))
        body = json.loads(mt.tool_text(g.prompt))["results"]
        assert body[{"FIRST": 0, "LAST": -1, "SECOND-TO-LAST": -2}[m.group(1)]]["code"] == g.reference
    assert found == {"FIRST", "LAST", "SECOND-TO-LAST"}


def test_v2_sizes_are_not_aliased_with_the_family():
    """v1 gave each family only every second size (task i has family i % 2 and size i % 4)."""
    doc = json.loads(gzip.decompress(V2.read_bytes()))
    for t in ("J1", "T1", "P1"):
        for fam, want in doc["knobs"][t]["sizes"].items():
            seen = {x["size_tokens"] for x in doc["tasks"] if x["type"] == t and x["family"] == fam}
            assert seen == set(want) and len(seen) == 2


def test_v2_phase_1_estimate_and_the_cut(script, v2):
    goldens, meta = v2
    cells = script.parse_cells("all-first")
    comp = mt.make_compress(meta)
    pin, pout = script.PLAN_PRICES["haiku"]
    full = script.estimate_usd(script.plan(goldens, cells, 60, 20, 0, 3, comp), pin, pout, script.MARGIN)
    cut = script.estimate_usd(script.plan(goldens, cells, 40, 16, 0, 2, comp), pin, pout, script.MARGIN)
    assert full > 7.0 and cut <= 4.5, (full, cut)
