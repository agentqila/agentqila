"""scripts/quality_matrix_experiment.py, offline (stub models, no network, no key, no spend).

SYNTHETIC: proves the runner (cells, arms, paired statistics, positive-control gate, calibration proposals, cap refusal, counts-only
output); it says nothing about a real model."""
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from context_compiler import matrix_tasks as mt
from context_compiler import quality_ab as qa

ROOT = Path(__file__).resolve().parents[2]


def _script():
    spec = importlib.util.spec_from_file_location("quality_matrix_experiment", ROOT / "scripts" / "quality_matrix_experiment.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def script():
    return _script()


@pytest.fixture(scope="module")
def world():
    goldens, meta = mt.load()
    return meta, {g.task_id: g.reference for g in goldens}


CELLS = "J1:Z1,J1:X3,L1:Z3,L1:X1,K1:S1"


def _run(script, tmp_path, *extra, model=None, env=None, name="r"):
    out = tmp_path / f"{name}.json"
    rc = script.main(["--dry-run", "--out", str(out), "--progress-every", "0", *extra], env={} if env is None else env, model=model)
    return rc, (json.loads(out.read_text(encoding="utf-8")) if out.exists() else None), out


def test_phase1_dry_run_cells_losses_controls_and_readme(script, tmp_path, capsys):
    rc, o, out = _run(script, tmp_path, "--phase", "1", "--cells", CELLS, "--n", "12", "--k", "2", "--log", str(tmp_path / "calls.log"))
    assert rc == 0 and o["run"]["status"] == "completed" and o["run"]["spend_usd"] == 0.0 and o["dry_run"] is True
    assert "stub" in o["label"] and o["set"]["name"] == "matrix-v1"
    by = {(c["type"], c["technique"]): c for c in o["cells"]}
    assert len(by) == 5
    z1 = by[("J1", "Z1")]
    assert z1["paired"]["delta_points"] == 0.0 and z1["paired"]["lost"] == 0 and z1["tokens_saved_pct"] > 50
    assert z1["paired"]["n"] == 12 and "power_note" in z1["paired"] and z1["noise"]["noise_measured"] is True and z1["noise"]["flip_rate"] == 0.0
    assert z1["verdict"] == "blind"                         # the stub passes everything: a set at 100 percent can show no harm
    assert by[("J1", "X3")]["paired"]["delta_points"] == -100.0 and by[("J1", "X3")]["verdict"] == "loss" and by[("J1", "X3")]["default"] == "never"
    assert by[("L1", "X1")]["paired"]["delta_points"] < 0
    assert by[("K1", "S1")]["paired"]["delta_points"] < 0
    assert set(o["controls"]) == {"J1/needle", "J1/structure", "L1/exact_token", "L1/order", "K1/history_old", "K1/history_recent"}
    assert all(v["ok"] and v["loss_points"] >= 80 for v in o["controls"].values())
    # the README table: one row per cell, with the named columns
    md = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert "evidence per (content type x technique)" in md and "offline stub model" in md
    assert md.count("| J1 |") >= 2 and "quality delta [95% CI]" in md and "| L1 | Z3 |" in md
    # progress / counts-only call log
    lines = [json.loads(x) for x in (tmp_path / "calls.log").read_text().splitlines()]
    assert lines and all(set(e) <= {"calls", "spend_usd", "task", "kind", "arm", "sample", "score", "tokens_in", "latency_ms"} for e in lines)


def test_output_is_counts_only_and_deterministic(script, tmp_path, world):
    _, a, fa = _run(script, tmp_path, "--phase", "1", "--cells", "J1:Z1,L1:Z3", "--n", "10", "--k", "2", name="a")
    _, b, fb = _run(script, tmp_path, "--phase", "1", "--cells", "J1:Z1,L1:Z3", "--n", "10", "--k", "2", name="b")
    assert fa.read_text() == fb.read_text()
    text = fa.read_text() + (tmp_path / "README.md").read_text()
    assert "Reply with the value only" not in text and "ref mx1" not in text and "api_key" not in text.lower()
    # none of the planted values (references of the first tasks) is in the evidence
    meta, refs = world
    for tid in [t for t in refs if t.startswith("mx1-J1-needle")][:5]:
        assert refs[tid] not in text


def test_no_op_cell_reuses_the_original_answer_and_costs_nothing_extra(script, tmp_path):
    _, o, _ = _run(script, tmp_path, "--phase", "1", "--cells", "L1:Z2", "--n", "10", "--k", "1")
    c = o["cells"][0]
    assert c["tokens_saved_pct"] == 0.0 and c["paired"]["delta_points"] == 0.0 and c["default"] == "never"
    assert o["run"]["calls_reused_identical_prompt"] >= 10


def test_phase0_calibration_proposes_but_never_changes_the_set(script, tmp_path):
    before = hashlib.sha256(mt.GOLDEN_FILE.read_bytes()).hexdigest()
    rc, o, _ = _run(script, tmp_path, "--phase", "0", "--n", "20", "--types", "J1,L1,P1")
    assert rc == 0 and [c["type"] for c in o["calibration"]] == ["J1", "L1", "P1"]
    assert all(c["status"] == "blind" and c["original_pass_rate"] == 1.0 and c["scored"] == c["tasks"] == 20 for c in o["calibration"])
    # the proposal is per family: every family of a blind type gets more look-alikes, a larger haystack and a mid-input needle
    for c in o["calibration"]:
        assert set(c["suggest"]["distractors"]) == set(c["by_family"]) and all(v == c["knobs"]["distractors"] + 16 for v in c["suggest"]["distractors"].values())
        assert set(c["suggest"]["position"].values()) == {"middle"}
    assert set(o["knobs_proposal"]) == {"J1", "L1", "P1"}
    assert hashlib.sha256(mt.GOLDEN_FILE.read_bytes()).hexdigest() == before
    assert "85 to 95" in (tmp_path / "README.md").read_text()
    # the proposal is a ready knobs file for the writer
    kf = tmp_path / "knobs.json"
    kf.write_text(json.dumps(o["knobs_proposal"]))
    out = tmp_path / "next.json.gz"
    mt.write(out, json.loads(kf.read_text()), version=2, name="matrix-v1-next")
    assert len(mt.load(out, types=("J1",), per_type=3)[0]) == 3


def test_phase0_flags_a_set_that_is_too_hard(script, tmp_path, world):
    meta, refs = world

    class Weak(mt.MatrixStub):
        _price = (0.0, 0.0)

        def complete(self, prompt, **kw):
            r = super().complete(prompt, **kw)
            import re
            tid = re.search(r"\[ref (mx1-[\w-]+)\]", qa.session_text(prompt)).group(1)
            if int(tid.rsplit("-", 1)[1]) % 4 == 0:
                r.text = "unknown"
            return r
    rc, o, _ = _run(script, tmp_path, "--phase", "0", "--n", "20", "--types", "C1", model=Weak(meta, refs))
    c = o["calibration"][0]
    assert c["original_pass_rate"] == 0.75 and c["status"] == "too_hard"
    # a too-hard family is NEVER made easier by the proposal: the cause is found first, the set is held
    assert c["by_family"] == {"code_understanding": 0.5, "exact_token": 1.0}      # the stub fails every 4th task, all of them in one family
    assert c["suggest"]["distractors"]["code_understanding"] == c["knobs"]["distractors"]
    assert c["suggest"]["sizes"]["code_understanding"] == c["knobs"]["sizes"][0::2]      # held: the very tasks it had
    assert c["suggest"]["distractors"]["exact_token"] > c["knobs"]["distractors"]        # the family that is blind is raised


def test_a_family_whose_control_shows_no_loss_is_discarded(script, tmp_path, world):
    meta, refs = world

    class Cheater(mt.MatrixStub):          # answers from the reference whatever the tool output holds
        _price = (0.0, 0.0)

        def complete(self, prompt, **kw):
            import re
            r = super().complete(prompt, **kw)
            r.text = refs[re.search(r"\[ref (mx1-[\w-]+)\]", qa.session_text(prompt)).group(1)]
            return r
    rc, o, _ = _run(script, tmp_path, "--phase", "1", "--cells", "J1:X3", "--n", "10", "--k", "1", model=Cheater(meta, refs))
    c = o["cells"][0]
    assert all(not v["ok"] and v["loss_points"] == 0 for v in o["controls"].values())
    assert c["tasks_scored"] == 0 and sorted(c["discarded_families"]) == ["needle", "structure"] and c["verdict"] == "unproven"
    assert "DISCARDED" in (tmp_path / "README.md").read_text()


def test_cost_estimate_is_printed_and_the_cap_refuses_before_any_call(script, tmp_path, world, capsys):
    meta, refs = world

    class Priced(mt.MatrixStub):
        _price = (1e-6, 5e-6)
    m = Priced(meta, refs)
    rc, o, out = _run(script, tmp_path, "--phase", "1", "--cells", "J1:Z1,J1:X3", "--n", "10", "--k", "1", "--cap-usd", "0.0001", model=m)
    cap = capsys.readouterr()
    assert rc == 2 and o is None and m.calls == 0
    assert "expected cost: $" in cap.out and "refused: expected cost" in cap.err and "exceeds the cap" in cap.err
    # a cap above the estimate runs and records a positive spend
    class Spender(Priced):
        def complete(self, prompt, **kw):
            r = super().complete(prompt, **kw)
            r.cost_usd = r.tokens_in * 1e-6
            return r
    m2 = Spender(meta, refs)
    rc, o, _ = _run(script, tmp_path, "--phase", "1", "--cells", "J1:Z1", "--n", "6", "--k", "1", "--cap-usd", "5", model=m2, name="ok")
    assert rc == 0 and o["run"]["spend_usd"] > 0 and o["run"]["spend_usd"] <= o["estimate"]["usd"] and m2.calls == o["run"]["calls"] - o["run"]["calls_reused_identical_prompt"]


def test_refusals_without_key_with_unknown_cells_and_with_a_tampered_set(script, tmp_path, capsys):
    assert script.main(["--phase", "0", "--out", str(tmp_path / "x.json")], env={}) == 2
    assert "refused" in capsys.readouterr().err
    assert _run(script, tmp_path, "--phase", "1", "--cells", "J1:Q9")[0] == 2
    assert _run(script, tmp_path, "--phase", "1", "--cells", "J1:N0")[0] == 2
    bad = json.loads(gzip.decompress(mt.GOLDEN_FILE.read_bytes()))
    bad["tasks"][0]["reference"] = "x"
    p = tmp_path / "bad.json.gz"
    p.write_bytes(gzip.compress(json.dumps(bad).encode()))
    assert _run(script, tmp_path, "--phase", "0", "--set", str(p))[0] == 2
    assert script.main(["--dry-run", "--phase", "1", "--k", "0", "--out", str(tmp_path / "y.json")], env={}) == 2


def test_the_script_carries_no_key_and_names_the_env_variables():
    src = (ROOT / "scripts" / "quality_matrix_experiment.py").read_text(encoding="utf-8")
    assert "CC_QUALITY_ANTHROPIC_KEY" in src and "CC_QUALITY_MODEL_<FAM>" in src and "CC_QUALITY_PRICE_<FAM>_IN" in src
    assert "sk-ant" not in src


def test_default_full_run_estimate_is_reported_and_the_phase_1_cut_fits_the_cap(script, world):
    """After the first real run the estimator is per type and carries a 15 percent margin. The full default plan (4,903 calls on
    matrix-v1) no longer fits 4.50 USD; the documented cut (k=2, n 40 full / 16 cheap) must."""
    goldens, meta = mt.load()
    cells = script.parse_cells("all-first")
    comp = mt.make_compress(meta)
    full = script.plan(goldens, cells, 60, 20, 0, 3, comp)
    assert full["calls"] == 4903
    assert 4.5 < script.estimate_usd(full, *script.PLAN_PRICES["haiku"], script.MARGIN) < 7.0
    cut = script.plan(goldens, cells, 40, 16, 0, 2, comp)
    assert script.estimate_usd(cut, *script.PLAN_PRICES["haiku"], script.MARGIN) <= 4.5
