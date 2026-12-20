"""scripts/quality_nightly.py with the child processes faked: what it records, when it exits non-zero, and that a key
never reaches the history file."""
import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "quality_nightly.py"
spec = importlib.util.spec_from_file_location("quality_nightly", SCRIPT)
qn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qn)


def _runner(codes, verdict="safe"):
    calls = []

    def run(cmd, cwd, timeout):
        calls.append(cmd)
        joined = " ".join(map(str, cmd))
        if "--dry-run" in joined:
            return codes["dry"]
        if "quality_ab" in joined:
            return codes["offline"]
        out = cmd[cmd.index("--out") + 1]
        if codes.get("real", 0) == 0:
            Path(out).write_text(json.dumps({"model": "m", "run": {"status": "done", "calls": 12, "spend_usd": 0.1},
                                             "families": {"ALL": {"verdict": verdict, "delta_points": -3.0, "tasks": 4}}}))
        return codes.get("real", 0)
    run.calls = calls
    return run


def test_no_key_runs_only_the_offline_parts(tmp_path):
    h = tmp_path / "h.jsonl"
    run = _runner({"offline": 0, "dry": 0})
    line = qn.nightly(str(h), run=run, env={})
    assert line["status"] == "ok" and line["real"]["ran"] is False and len(run.calls) == 2
    assert json.loads(h.read_text().splitlines()[0])["offline_gate"] == "pass"


def test_a_failed_offline_gate_fails(tmp_path):
    line = qn.nightly(str(tmp_path / "h.jsonl"), run=_runner({"offline": 1, "dry": 0}), env={})
    assert line["status"] == "failed" and line["offline_gate"] == "fail"


def test_key_triggers_a_small_real_run_and_a_loss_is_a_loss(tmp_path):
    env = {qn.KEY_VAR: "sk-secret-value", "CC_QUALITY_NIGHTLY_CAP_USD": "0.10"}
    run = _runner({"offline": 0, "dry": 0}, verdict="loss")
    h = tmp_path / "h.jsonl"
    line = qn.nightly(str(h), run=run, env=env)
    real = run.calls[-1]
    assert "--per-family" in real and real[real.index("--per-family") + 1] == "4"
    assert real[real.index("--k") + 1] == "3" and real[real.index("--cap-usd") + 1] == "0.10"
    assert line["status"] == "loss" and line["real"]["verdict"] == "loss"
    assert "sk-secret-value" not in h.read_text()


def test_within_noise_and_safe_are_not_losses_and_a_failed_real_run_fails(tmp_path):
    env = {qn.KEY_VAR: "k"}
    assert qn.nightly(str(tmp_path / "a"), run=_runner({"offline": 0, "dry": 0}, "within_noise"), env=env)["status"] == "ok"
    assert qn.nightly(str(tmp_path / "b"), run=_runner({"offline": 0, "dry": 0, "real": 2}), env=env)["status"] == "failed"


def test_main_exit_codes(tmp_path, monkeypatch):
    monkeypatch.setattr(qn, "_run", _runner({"offline": 0, "dry": 0}))
    monkeypatch.delenv(qn.KEY_VAR, raising=False)
    monkeypatch.setattr(qn, "nightly", lambda *a, **k: {"status": "loss"})
    assert qn.main([str(tmp_path / "h")]) == 1
    monkeypatch.setattr(qn, "nightly", lambda *a, **k: {"status": "ok"})
    assert qn.main([str(tmp_path / "h")]) == 0
