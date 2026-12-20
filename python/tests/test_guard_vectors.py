"""The committed golden vectors must equal what the guard produces (while it is the Python guard they are the record
of it; after the Rust port the same file is the parity check)."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gen_guard_vectors as gen  # noqa: E402


def _committed():
    return json.loads(gen.VECTORS_PATH.read_text(encoding="utf-8"))


def _need_same_offset():
    rec = _committed()["tz_offset_s"]
    if gen.local_offset_s() != rec:
        pytest.skip(f"vectors were recorded at UTC offset {rec} s; this machine's is {gen.local_offset_s()} s "
                    "(the guard's day keys use local time)")


def test_committed_vectors_match_the_guard():
    _need_same_offset()
    assert json.loads(gen.dumps(gen.collect())) == _committed()


def test_replaying_the_recorded_steps_gives_the_recorded_expectations():
    _need_same_offset()
    for scn in _committed()["scenarios"]:
        got = gen.replay(scn)
        assert got == [st["expect"] for st in scn["steps"]], scn["name"]


def test_vectors_are_deterministic_and_complete():
    assert gen.dumps(gen.collect()) == gen.dumps(gen.collect())
    data = _committed()
    assert len(data["scenarios"]) == 11
    assert set(data["prices"]) == set(data["cache_write_prices"]) == set(gen.MODELS)
    used = {st["args"].get("model") for s in data["scenarios"] for st in s["steps"] if st["op"] == "check"}
    assert used <= set(data["prices"])


def test_scenarios_exercise_what_they_claim():
    data = {s["name"]: s for s in _committed()["scenarios"]}
    checks = {n: [st["expect"] for st in s["steps"] if st["op"] == "check"] for n, s in data.items()}

    def kinds(n, action=None):
        return {(f["kind"], f["action"]) for e in checks[n] for f in e["findings"] if action in (None, f["action"])}

    assert {("session_usd", "warn"), ("session_usd", "block")} <= kinds("session_spend_warn_then_block")
    assert ("subagent_usd", "warn") in kinds("subagent_spend_warn_and_result_ends_run")
    assert {("day_usd", "warn"), ("day_usd", "block")} <= kinds("day_spend_base_and_midnight_rollover")
    assert {("session_turns", "warn"), ("session_turns", "block"), ("subagent_usd", "warn")} <= kinds(
        "turns_and_spend_with_preboot_bases")
    loop_keys = {f["key"] for e in checks["loop_three_in_ten_then_again"] for f in e["findings"]}
    assert len(loop_keys) == 2 and all(k.startswith("loop:") for k in loop_keys)
    np = [f for e in checks["no_progress_streak_block_release_reset"] for f in e["findings"]]
    assert any(f["action"] == "block" for f in np) and any(f["key"].endswith(":released") for f in np)
    notes = [e["cache"]["note"] for e in checks["cache_loss_causes_and_expiry"]]
    for text in ("model changed", "conversation history changed", "system prompt or tools changed", "cache expired",
                 "an expiry warning was already shown", "cache lasts 60 min", "under the warning threshold"):
        assert any(text in n for n in notes), text
    assert any(e["block"] == "cache_loss_usd" for e in checks["cache_loss_causes_and_expiry"])
    assert {e["block"] for e in checks["stop_requests"]} == {None, "stopped"}
    order = ["stopped", "session_usd", "subagent_usd", "day_usd", "session_turns", "loop", "no_progress",
             "cache_loss_usd"]
    walk = [e["block"] for e in checks["multiple_blocks_follow_priority"][-9:-1]]
    assert walk == order
    status = [st["expect"] for st in data["status_and_active_conversations"]["steps"] if st["op"] == "status"]
    assert any(not s["safe_to_restart"] for s in status) and status[-1]["safe_to_restart"] and status[0]["safe_to_restart"]


def test_the_generator_refuses_to_overwrite_once_the_python_guard_is_gone(monkeypatch, capsys):
    assert not gen.python_backed()  # guard.py now wraps the Rust engine: the recorded Python guard is gone
    writes = []
    monkeypatch.setattr(type(gen.VECTORS_PATH), "write_text", lambda self, *a, **k: writes.append(self))
    assert gen.main([]) == 2 and gen.main(["--perf"]) == 2
    assert writes == [] and "--force" in capsys.readouterr().err


def test_the_committed_perf_baseline_is_well_formed():
    perf = json.loads(gen.PERF_PATH.read_text(encoding="utf-8"))
    assert perf["calls"] == 500 and perf["warmup"] == 5 and 0 < perf["p50_ms"] <= perf["p95_ms"]
    assert perf["history_bytes"] >= 3_000_000
