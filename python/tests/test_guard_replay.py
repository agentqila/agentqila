"""Offline replay: what the guard would have fired on recorded usage rows and transcripts."""
import json

from context_compiler.guard import Limit
from context_compiler.guard_replay import replay, transcript_tool_events

ROOT = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
T = 1_790_000_000.0


def _call(t, model="claude-opus-5-5", conv="s1", cw=0, cr=1_000_000, turn=1):
    return {"time": t, "run_id": ROOT, "root_run_id": ROOT, "conv": conv, "turn_seq": turn, "model": model,
            "body_bytes": 400_000, "request_id": f"r{t}",
            "usage": {"input_tokens": 10, "output_tokens": 50, "cache_read_input_tokens": cr,
                      "cache_creation_input_tokens": cw}}


def test_replay_predicts_expiry_and_model_switch_and_refuses_warm_restarts():
    calls = [_call(T, cw=1_000_000, cr=0), _call(T + 60), _call(T + 60 + 400), _call(T + 500, model="claude-sonnet-5-5")]
    out = replay(calls, [], restarts=[T + 30])
    kinds = [(f["kind"], f["action"]) for f in out["fired"]]
    assert ("cache_loss_usd", "warn") in kinds
    assert set(out["cache_predicted"]) == {"cache expired", "model changed"}
    assert out["restarts_refused"][0]["active_sessions"] == 1 and out["restarts_refused"][0]["recache_usd"] > 0
    assert out["limits"]


def test_replay_spend_limits_and_loops():
    calls = [_call(T + i * 10, cr=100_000, turn=i + 1) for i in range(5)]
    ev = []
    for i in range(3):
        ev.append({"time": T + i * 10 + 1, "kind": "tool_call", "run_id": ROOT, "id": f"t{i}", "name": "Bash",
                   "input_hash": "h", "is_error": None})
    out = replay(calls, ev, settings={"session_usd": Limit(0.05, None)})
    assert out["counts"].get("session_usd/warn") == 1 and out["counts"].get("loop/warn") == 1


def test_replay_counts_warnings_shown_per_request_under_each_repeat():
    """One session over $0.05 for 30 requests in 10 turns: every request warns with every_request; the default
    (crossing / double) warns once per doubling it reaches, at most once per turn."""
    calls = [_call(T + i * 10, cr=100_000, turn=i // 3 + 1) for i in range(30)]
    old = replay(calls, [], settings={"session_usd": Limit(0.05, None, True, "every_request")})
    new = replay(calls, [], settings={"session_usd": Limit(0.05, None)})
    assert old["warnings_shown"]["session_usd"] >= 28
    assert 1 <= new["warnings_shown"]["session_usd"] <= 5
    assert new["counts"]["session_usd/warn"] == new["warnings_shown"]["session_usd"]  # one event per level


def test_transcript_tool_events(tmp_path):
    p = tmp_path / "s.jsonl"
    rows = [{"type": "assistant", "timestamp": "2026-10-12T10:00:00Z", "message": {"content": [
                {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "ls"}}]}},
            {"type": "user", "timestamp": "2026-10-12T10:00:02Z", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True, "content": "x"}]}},
            {"type": "user", "timestamp": "2026-10-12T10:00:03Z", "message": {"content": "plain text"}},
            "not json"]
    p.write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows), encoding="utf-8")
    ev = transcript_tool_events(p, ROOT)
    assert [(e["kind"], e["id"], e["is_error"]) for e in ev] == [("tool_call", "toolu_1", None),
                                                                ("tool_result", "toolu_1", True)]
    assert ev[0]["run_id"] == ROOT and ev[1]["time"] - ev[0]["time"] == 2.0


def test_ttl_inference_drops_false_expiry_predictions_on_a_one_hour_session():
    """A Claude Code session on the 1-hour cache whose rows carry no TTL split: cache hits 10-12 min apart. Every
    such gap used to be predicted as an expiry (false positives: the hits prove the cache was warm)."""
    gaps = (600, 700, 720, 650)
    times = [T]
    for g in gaps:
        times.append(times[-1] + g)

    def session(client):
        calls = [_call(times[0], cw=1_000_000, cr=0)] + [_call(t) for t in times[1:]]
        return replay([{**c, "client": client} for c in calls], [])

    def predicted(out):
        return (out["cache_predicted"].get("cache expired") or {}).get("n", 0)
    no_client, claude_code = session(""), session("claude_code")
    assert predicted(no_client) == 1  # was 4: after the first hit across a > 5 min gap the 1-hour cache is known
    assert predicted(claude_code) == 0  # no evidence either way: Claude Code's 1-hour cache is assumed
    five = [{**_call(times[0], cw=1_000_000, cr=0), "client": "claude_code"}]
    five[0]["usage"]["cache_creation"] = {"ephemeral_5m_input_tokens": 1_000_000, "ephemeral_1h_input_tokens": 0}
    five.append({**_call(times[1], cw=1_000_000, cr=0), "client": "claude_code"})  # really expired: re-written
    assert predicted(replay(five, [])) == 1  # recorded 5-minute writes: still predicted
