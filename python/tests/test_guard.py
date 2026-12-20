"""Runaway guard engine (pure): limits, estimate, dedupe, blocks, stops, cache prediction, loops, no progress."""
import json
import threading
import time

import pytest

from context_compiler import _core
from context_compiler.cost_tracker import get_pricing
from context_compiler.guard import (DEFAULT_SETTINGS, GUARD_PAGE, LOOP_WINDOW, PREFIX, Fingerprint, GuardRequest,
                                    Limit, RunawayGuard, fingerprint, input_hash, predict_cause)
from context_compiler.llm_usage import CAUSE_HISTORY_CHANGED, CAUSE_SYSTEM_CHANGED, cost_of, recache_usd

ROOT = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
CHILD = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
OPUS, SONNET, HAIKU = "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-4-5"
T0 = time.mktime((2026, 10, 12, 10, 0, 0, 0, 0, -1))  # 10:00 local


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


def _fp(model=OPUS, system=b"s", tools=b"t", history=(b"h1",)):
    return Fingerprint(model, system, tools, tuple(history))


def _req(run=ROOT, root=ROOT, turn=1, conv="c1", model=OPUS, body=4000, fp=None, rid="r1"):
    return GuardRequest(run_id=run, root_run_id=root, turn_seq=turn, conv=conv, model=model, body_bytes=body,
                        request_id=rid, fingerprint=fp)


def _usage(inp=1000, out=100, cr=0, cw=0, cw1h=0):
    u = {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw}
    if cw1h:
        u["cache_creation"] = {"ephemeral_5m_input_tokens": cw - cw1h, "ephemeral_1h_input_tokens": cw1h}
    return u


def _meta(run=ROOT, root=ROOT, conv="c1", model=OPUS, body=4000, fp=None):
    return {"run_id": run, "root_run_id": root, "conv": conv, "model": model, "request_bytes_sent": body,
            "guard_fp": fp}


def _guard(clock=None, **limits):
    return RunawayGuard(settings={k: Limit(*v) for k, v in limits.items()}, clock=clock or Clock())


def test_defaults_are_warn_only():
    assert all(lim.block is None and lim.enabled for lim in DEFAULT_SETTINGS.values())
    assert {k: v.warn for k, v in DEFAULT_SETTINGS.items()} == {
        "session_usd": 20.0, "subagent_usd": 5.0, "day_usd": 100.0, "session_turns": 200.0, "loop": 3.0,
        "no_progress": 5.0, "cache_loss_usd": 1.0}


def test_spend_is_recorded_cost_plus_this_requests_estimate():
    g = _guard()
    g.check(_req())
    g.record_usage(_meta(), _usage(inp=1000, out=100))
    d = g.check(_req(body=4000))
    spent = cost_of(OPUS, 1000, 100)["cost"]
    est = 1000 * get_pricing(OPUS)["input"] / 1e6  # previous request: 1000 input tokens for 4000 bytes
    assert abs(d.runaway["detail"]["session_usd"] - round(spent + est, 4)) < 1e-4
    assert abs(d.runaway["detail"]["est_usd"] - round(est, 4)) < 1e-4
    assert d.runaway["action"] == "passed" and d.findings == [] and d.events == []


def test_estimate_without_history_uses_bytes_over_four_at_list_price():
    d = _guard().check(_req(body=8000))
    assert abs(d.runaway["detail"]["est_usd"] - round(2000 * get_pricing(OPUS)["input"] / 1e6, 4)) < 1e-4


def test_session_warning_is_one_event_and_counts_subagents():
    g = _guard(session_usd=(0.0001, None))
    g.check(_req(body=0))  # body=0: no estimate, so nothing crosses the limit before r2
    g.check(_req(run=CHILD, body=0))
    g.record_usage(_meta(run=CHILD), _usage(inp=1000))  # child spend counts for the session
    d = g.check(_req(rid="r2"))
    assert [f.kind for f in d.findings] == ["session_usd"] and d.findings[0].action == "warn"
    assert d.events == [{"run_id": ROOT, "root_run_id": ROOT, "request_id": "r2", "kind": "session_usd",
                         "action": "warn", "message": d.findings[0].message, "usd": round(d.findings[0].usd, 6)}]
    msg = d.findings[0].message
    assert msg.startswith(PREFIX) and " — " in msg and GUARD_PAGE in msg and "reached the warn limit $" in msg
    assert "; will warn again at $" in msg  # the default repeat: crossing / double
    again = g.check(_req(rid="r3"))
    # same level: no second warning or event; the number stays in the step
    assert again.runaway["action"] == "passed" and again.findings == [] and again.events == []
    assert "next warning: session at $" in again.runaway["note"] and "session_usd" in again.runaway["detail"]["next_warn"]


def test_session_warning_with_repeat_every_request_warns_on_every_request():
    g = RunawayGuard(settings={"session_usd": Limit(0.0001, None, True, "every_request")}, clock=Clock())
    g.check(_req(body=0))
    g.record_usage(_meta(), _usage(inp=1000))
    for rid in ("r2", "r3", "r4"):
        d = g.check(_req(rid=rid))
        assert [f.kind for f in d.findings] == ["session_usd"] and d.runaway["action"] == "warned"
        assert "warn again" not in d.findings[0].message


def test_subagent_limit_applies_to_subagents_only():
    g = _guard(subagent_usd=(0.0001, None, True, "every_request"))
    g.check(_req(run=CHILD))
    g.record_usage(_meta(run=CHILD), _usage(inp=2000))
    assert [f.kind for f in g.check(_req(run=CHILD)).findings] == ["subagent_usd"]
    g.record_usage(_meta(), _usage(inp=5000))
    assert g.check(_req()).findings == []


def test_day_limit_rolls_over_at_local_midnight():
    clock = Clock()
    g = _guard(clock, day_usd=(0.0001, None, True, "every_request"))
    g.check(_req())
    g.record_usage(_meta(), _usage(inp=2000))
    assert [f.kind for f in g.check(_req()).findings] == ["day_usd"]
    clock.t = T0 + 24 * 3600
    assert g.check(_req(body=0)).findings == []


def test_turn_limit_uses_the_higher_of_base_and_live_turn_never_the_sum():
    """Turn numbers are absolute (the tracker continues the stored numbering after a restart): the base is a floor."""
    g = _guard(session_turns=(5, None))
    g.check(_req(turn=2))
    g.apply_snapshot(bases={ROOT: {"family_cost": 0.0, "turns": 5, "runs": {}}})
    d = g.check(_req(turn=2))
    assert [f.kind for f in d.findings] == ["session_turns"] and "5 turns" in d.findings[0].message
    g = _guard(session_turns=(5, None))
    g.check(_req(turn=4))
    g.apply_snapshot(bases={ROOT: {"family_cost": 0.0, "turns": 3, "runs": {}}})
    assert g.check(_req(turn=4)).findings == []  # max(3, 4) = 4, not 3 + 4
    assert g.status(ROOT)["session"]["turns"] == 4


def test_spend_block_persists():
    g = _guard(session_usd=(None, 0.0001))
    g.check(_req())
    g.record_usage(_meta(), _usage(inp=2000))
    for rid in ("r2", "r3"):
        d = g.check(_req(rid=rid))
        assert d.block is not None and d.block.kind == "session_usd" and "reached the block limit $" in d.block.message
        assert [e["action"] for e in d.events] == ["block"] and d.runaway["action"] == "blocked"


def test_stop_blocks_run_and_children_until_resumed():
    g = _guard()
    g.apply_snapshot(stops={ROOT})
    for run in (ROOT, CHILD):
        d = g.check(_req(run=run))
        assert d.block.kind == "stopped" and "stopped from the dashboard" in d.block.message
        assert "Resume" in d.block.message
    g.apply_snapshot(stops=set())
    assert g.check(_req()).block is None


def test_loop_window_counts_identical_calls_in_the_last_ten():
    g = _guard()
    g.check(_req())
    h = input_hash({"command": "pytest -x"})
    for i in range(3):
        g.note_tool_call(ROOT, f"t{i}", "Bash", h)
    d = g.check(_req())
    assert [f.kind for f in d.findings] == ["loop"]
    assert "Bash was called 3 times with identical input" in d.findings[0].message
    for i in range(LOOP_WINDOW):
        g.note_tool_call(ROOT, f"o{i}", "Read", input_hash({"file": str(i)}))
    assert g.check(_req()).findings == []


def test_one_shot_block_passes_on_continue():
    g = _guard(loop=(3, 3))
    g.check(_req())
    h = input_hash({"command": "make"})
    for i in range(3):
        g.note_tool_call(ROOT, f"t{i}", "Bash", h)
    first = g.check(_req(rid="r2"))
    assert first.block is not None and first.block.kind == "loop" and len(first.events) == 1
    second = g.check(_req(rid="r3"))
    assert second.block is None and second.events == [] and second.runaway["action"] == "warned"


def test_no_progress_streaks():
    g = _guard()
    g.check(_req())
    for i in range(5):
        g.note_tool_call(ROOT, f"t{i}", "Bash", input_hash({"n": i}))
        g.note_result(ROOT, f"t{i}", True)
    d = g.check(_req())
    assert [f.kind for f in d.findings] == ["no_progress"] and "5 tool calls in a row failed" in d.findings[0].message
    assert len(d.events) == 1
    g.note_tool_call(ROOT, "ok", "Bash", input_hash({"n": "ok"}))
    g.note_result(ROOT, "ok", False)
    assert g.check(_req()).findings == []
    for i in range(5):
        g.note_tool_call(ROOT, f"u{i}", "Bash", input_hash({"m": i}))
        g.note_result(ROOT, f"u{i}", True)
    assert len(g.check(_req()).events) == 1  # a new streak is a new occurrence


def test_results_count_only_for_issued_ids_and_once():
    g = _guard()
    g.check(_req())
    g.note_result(ROOT, "never-issued", True)
    g.note_tool_call(ROOT, "t1", "Bash", "h")
    g.note_tool_call(ROOT, "t1", "Bash", "h")  # the same call seen twice (stream + history) counts once
    for _ in range(6):
        g.note_result(ROOT, "t1", True)  # resent history repeats the result
    assert g.check(_req()).findings == []


def test_input_hash_ignores_formatting():
    assert input_hash('{"b": 1, "a": [1, 2]}') == input_hash({"a": [1, 2], "b": 1}) == input_hash('{"a":[1,2],"b":1}')
    assert input_hash({"a": 1}) != input_hash({"a": 2})
    assert input_hash("{not json") == input_hash("{not json")


def test_predict_cause_per_cause_and_ttl():
    fp = _fp(history=(b"1", b"2"))
    assert predict_cause(None, 0, False, fp, T0) is None
    assert predict_cause(fp, T0, False, _fp(history=(b"1", b"2", b"3")), T0 + 60) is None
    assert predict_cause(fp, T0, False, _fp(model=SONNET, history=(b"1", b"2")), T0 + 60).startswith(
        "model changed: claude-opus-5-5 → claude-sonnet-5-5")
    assert predict_cause(fp, T0, False, fp, T0 + 301) == "cache expired: 5 min idle (cache lasts 5 min)"
    assert predict_cause(fp, T0, True, fp, T0 + 301) is None  # the 1-hour cache is still warm
    assert predict_cause(fp, T0, True, fp, T0 + 3601).startswith("cache expired: 60 min idle (cache lasts 60 min)")
    assert predict_cause(fp, T0, False, _fp(system=b"x", history=(b"1", b"2")), T0 + 1) == CAUSE_SYSTEM_CHANGED
    assert predict_cause(fp, T0, False, _fp(tools=b"x", history=(b"1", b"2")), T0 + 1) == CAUSE_SYSTEM_CHANGED
    assert predict_cause(fp, T0, False, _fp(history=(b"1", b"X", b"3")), T0 + 1) == CAUSE_HISTORY_CHANGED
    assert predict_cause(fp, T0, False, _fp(history=(b"1",)), T0 + 1) == CAUSE_HISTORY_CHANGED  # shrank (/compact)


def _warm(g, fp, conv="c1", run=ROOT, cw=200_000, cw1h=200_000):
    g.check(_req(run=run, conv=conv, fp=fp, model=fp.model))
    g.record_usage(_meta(run=run, conv=conv, fp=fp, model=fp.model), _usage(inp=10, cw=cw, cw1h=cw1h))


def test_first_request_after_start_is_skipped():
    d = _guard().check(_req(fp=_fp()))
    assert d.cache["action"] == "skipped" and "since the proxy started" in d.cache["note"] and d.findings == []


def test_cache_check_warns_with_the_recache_estimate():
    clock = Clock()
    g = _guard(clock, cache_loss_usd=(0.01, None))
    _warm(g, _fp())
    clock.t += 30
    hit = g.check(_req(fp=_fp(history=(b"h1", b"h2"))))
    assert hit.cache["action"] == "passed" and hit.cache["note"].startswith("warm: 200,000 tokens cached")
    d = g.check(_req(fp=_fp(model=SONNET), model=SONNET, rid="r9"))
    usd = recache_usd(SONNET, 200_000, True)
    assert d.cache["action"] == "warned" and d.cache["detail"]["usd"] == round(usd, 4)
    f = d.findings[0]
    assert f.kind == "cache_loss_usd" and f.action == "warn" and "/model" in f.message and "≈200,000 tokens" in f.message
    assert d.events[0]["kind"] == "cache_loss_usd" and d.runaway["action"] == "passed"


def test_small_predicted_miss_passes_with_a_note():
    clock = Clock()
    g = _guard(clock)
    _warm(g, _fp(), cw=1000, cw1h=0)
    clock.t += 400
    d = g.check(_req(fp=_fp()))
    assert d.cache["action"] == "passed" and d.cache["note"].startswith("predicted miss (cache expired)")
    assert d.findings == []


def test_cache_block_only_for_a_model_switch():
    clock = Clock()
    off = {"session_usd": (None, None), "day_usd": (None, None)}  # the 2M-token warm-up must not trip spend limits
    g = _guard(clock, cache_loss_usd=(1.0, 1.0), **off)
    _warm(g, _fp(), cw=2_000_000, cw1h=2_000_000)
    clock.t += 4000
    expired = g.check(_req(fp=_fp()))
    assert expired.block is None and expired.cache["action"] == "warned"
    g2 = _guard(Clock(), cache_loss_usd=(1.0, 1.0), **off)
    _warm(g2, _fp(), cw=2_000_000, cw1h=2_000_000)
    d = g2.check(_req(fp=_fp(model=SONNET), model=SONNET))
    assert d.block is not None and d.block.kind == "cache_loss_usd" and d.cache["action"] == "blocked"
    assert d.runaway["action"] == "passed"


def test_side_call_on_another_model_is_not_a_model_switch():
    g = _guard(cache_loss_usd=(0.01, None))
    _warm(g, _fp())
    d = g.check(_req(conv="side", fp=_fp(model=HAIKU), model=HAIKU))
    assert d.cache["action"] == "skipped" and d.findings == []


def test_active_conversations_and_status():
    clock = Clock()
    g = _guard(clock)
    _warm(g, _fp())
    _warm(g, _fp(), conv="c2", run=CHILD)
    act = g.active_conversations()
    assert {a["run_id"] for a in act} == {ROOT, CHILD} and all(a["root_run_id"] == ROOT for a in act)
    assert act[0]["expires_in_s"] == 3600 and act[0]["recache_usd"] == round(recache_usd(OPUS, 200_000, True), 4)
    st = g.status(ROOT)
    assert st["safe_to_restart"] is False and st["active_sessions"] == 1
    assert st["session"]["cache_warm_s"] == 3600 and st["session"]["cost_usd"] > 0
    clock.t += 3601
    assert g.status()["safe_to_restart"] is True and g.status(CHILD)["session"] is not None
    assert g.status("ffffffff-ffff-4fff-8fff-ffffffffffff")["session"] is None


def test_snapshot_bases_apply_once_and_reach_children_seen_later():
    g = _guard(session_usd=(5.0, None))
    g.check(_req())
    assert g.roots_needing_base() == [ROOT]
    g.apply_snapshot(bases={ROOT: {"family_cost": 6.0, "turns": 4, "runs": {CHILD: 2.5}}})
    assert g.roots_needing_base() == []
    assert [f.kind for f in g.check(_req()).findings] == ["session_usd"]
    g.apply_snapshot(bases={ROOT: {"family_cost": 0.0, "turns": 0, "runs": {}}})  # applied once only
    assert g.check(_req()).runaway["detail"]["session_usd"] >= 6.0
    d = g.check(_req(run=CHILD))
    assert d.runaway["detail"]["subagent_usd"] >= 2.5


def test_day_base_applies_for_the_current_day_only():
    g = _guard()
    g.check(_req(body=0))
    key, start = g.day_needs_base()
    g.apply_snapshot(day=("1999-01-01", 50.0))
    assert g.day_needs_base() is not None
    g.apply_snapshot(day=(key, 50.0))
    assert g.day_needs_base() is None and g.check(_req(body=0)).runaway["detail"]["day_usd"] == 50.0


def test_concurrent_usage_records_are_not_lost():
    g = _guard()
    g.check(_req())
    g.check(_req(run=CHILD))

    def work(run):
        for _ in range(200):
            g.record_usage(_meta(run=run), _usage(inp=100, out=0))
    threads = [threading.Thread(target=work, args=(r,)) for r in (ROOT, CHILD) * 4]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    expect = 1600 * cost_of(OPUS, 100, 0)["cost"]
    assert abs(g.status(ROOT)["session"]["cost_usd"] - round(expect, 4)) < 1e-3


def test_state_is_bounded():
    g = RunawayGuard(max_tracked=5, clock=Clock())
    for i in range(20):
        rid = f"00000000-0000-4000-8000-{i:012d}"
        g.check(_req(run=rid, root=rid))
        g.record_usage(_meta(run=rid, root=rid), _usage())
    sizes = g.table_sizes()
    assert sizes["runs"] <= 5 and sizes["convs"] <= 5


def test_fingerprint_digests_what_is_sent():
    data = {"model": OPUS, "system": [{"type": "text", "text": "sys"}], "tools": [{"name": "Bash"}]}
    a = fingerprint(data, [("m0", "hello"), ("m1", "world")])
    b = fingerprint(data, [("m0", "hello"), ("m1", "world"), ("m2", "more")])
    assert a.model == OPUS and a.history == b.history[:2] and isinstance(a.history[0], int)
    assert fingerprint({**data, "tools": [{"name": "Edit"}]}, []).tools != a.tools
    assert fingerprint(data, [("m0", "hellO")]).history[0] != a.history[0]


def test_raising_a_limit_then_crossing_it_again_is_a_new_event():
    g = _guard(session_usd=(0.0001, None))
    g.check(_req(body=0))
    g.record_usage(_meta(), _usage(inp=1000))
    assert len(g.check(_req(body=0, rid="r2")).events) == 1
    assert g.check(_req(body=0, rid="r3")).events == []
    g.apply_snapshot(settings={"session_usd": Limit(1000.0, None)})
    assert g.check(_req(body=0, rid="r4")).findings == []
    g.record_usage(_meta(), _usage(inp=1000))
    g.apply_snapshot(settings={"session_usd": Limit(0.005, None)})  # raised from 0.0001, then crossed
    d = g.check(_req(body=0, rid="r5", turn=2))  # a new turn: turn 1 already warned (at most one per turn)
    assert [e["kind"] for e in d.events] == ["session_usd"]


def test_a_loop_that_re_forms_after_leaving_the_window_warns_again():
    g = _guard()
    g.check(_req())
    h = input_hash({"command": "make"})
    for i in range(3):
        g.note_tool_call(ROOT, f"t{i}", "Bash", h)
    assert len(g.check(_req()).events) == 1
    for i in range(LOOP_WINDOW):
        g.note_tool_call(ROOT, f"o{i}", "Read", input_hash({"file": str(i)}))
    assert g.check(_req()).findings == []
    for i in range(3):
        g.note_tool_call(ROOT, f"u{i}", "Bash", h)
    d = g.check(_req())
    assert [f.kind for f in d.findings] == ["loop"] and len(d.events) == 1


def test_one_shot_block_is_not_consumed_by_a_higher_priority_block():
    g = _guard(session_usd=(None, 0.0001), loop=(3, 3))
    g.check(_req(body=0))
    g.record_usage(_meta(), _usage(inp=2000))
    h = input_hash({"command": "make"})
    for i in range(3):
        g.note_tool_call(ROOT, f"t{i}", "Bash", h)
    d = g.check(_req(rid="r2"))
    assert d.block.kind == "session_usd" and [e["kind"] for e in d.events] == ["session_usd"]
    g.apply_snapshot(settings={"loop": Limit(3, 3)})  # the user lifts the spend block
    d = g.check(_req(rid="r3"))
    assert d.block is not None and d.block.kind == "loop"  # the loop block was never shown, so it still blocks
    assert g.check(_req(rid="r4")).block is None


def test_status_of_a_subagent_reports_its_own_spend():
    g = _guard()
    g.check(_req())
    g.check(_req(run=CHILD))
    g.record_usage(_meta(), _usage(inp=5000))
    g.record_usage(_meta(run=CHILD), _usage(inp=1000))
    child = cost_of(OPUS, 1000, 100)["cost"]
    assert abs(g.status(CHILD)["session"]["cost_usd"] - round(child, 4)) < 1e-4
    assert g.status(ROOT)["session"]["cost_usd"] > g.status(CHILD)["session"]["cost_usd"]


def test_same_length_system_texts_do_not_cross_talk_and_a_mid_change_is_detected():
    """Two conversations whose system prompts differ only in the middle (same length, same head and tail) keep their
    own warm cache; a same-length change in the middle of one conversation's system IS predicted as a miss."""
    def sys_text(mid):
        return "H" * 600 + mid + "T" * 600

    def fp_for(mid, conv_hist):
        data = {"model": OPUS, "system": [{"type": "text", "text": sys_text(mid)}], "tools": [{"name": "Bash"}]}
        return fingerprint(data, [("m0", conv_hist)])

    clock = Clock()
    g = _guard(clock, cache_loss_usd=(0.001, None))
    _warm(g, fp_for("a", "first chat"), conv="c1")
    _warm(g, fp_for("b", "other chat"), conv="c2")
    clock.t += 10
    for conv, mid, hist in (("c1", "a", "first chat"), ("c2", "b", "other chat"), ("c1", "a", "first chat")):
        d = g.check(_req(conv=conv, fp=fp_for(mid, hist), rid=f"r-{conv}"))
        assert d.cache["action"] == "passed" and d.findings == [], (conv, d.cache)
    changed = g.check(_req(conv="c1", fp=fp_for("z", "first chat"), rid="r-mid"))
    assert changed.cache["action"] == "warned" and changed.cache["detail"]["cause"] == CAUSE_SYSTEM_CHANGED


def test_fingerprint_is_exact_for_same_length_texts():
    base = {"model": OPUS, "tools": [{"name": "Bash", "description": "x" * 300 + "a" + "y" * 300}]}
    other = {"model": OPUS, "tools": [{"name": "Bash", "description": "x" * 300 + "b" + "y" * 300}]}
    assert fingerprint(base, []).tools != fingerprint(other, []).tools
    assert fingerprint(base, []).tools == fingerprint(json.loads(json.dumps(base)), []).tools
    assert fingerprint({"system": "x" * 50 + "1" + "x" * 50}, []).system != fingerprint(
        {"system": "x" * 50 + "2" + "x" * 50}, []).system


def test_structural_fingerprint_matches_json_equality():
    """tools/system are hashed structurally (in Rust, over the dict in place), not via json.dumps: equal exactly when
    the JSON sent is equal."""
    t = lambda tools: fingerprint({"tools": tools}, []).tools  # noqa: E731
    s = lambda system: fingerprint({"system": system}, []).system  # noqa: E731
    one = [{"name": "Bash", "input_schema": {"type": "object", "properties": {"n": {"default": 1}}}}]
    assert t(one) == t(json.loads(json.dumps(one)))
    assert t(one) != t([{"input_schema": one[0]["input_schema"], "name": "Bash"}])  # key order is sent bytes
    for other in (1.0, True, "1", None, [1], {"x": 1}):
        changed = json.loads(json.dumps(one))
        changed[0]["input_schema"]["properties"]["n"]["default"] = other
        assert t(changed) != t(one), other
    assert t([{"a": ["b"]}]) != t([{"a": "b"}]) and t([[]]) != t([{}]) and t([]) != t([[]])
    assert t(one + one) != t(one) and t([one[0], {"name": "Edit"}]) != t([{"name": "Edit"}, one[0]])
    assert s([{"type": "text", "text": "a"}]) != s([{"type": "text", "text": "b"}])
    # explicit pieces digest (position, text) only: the body's other fields don't change them
    assert fingerprint({}, [("m0", "hello")]).history == fingerprint({"model": OPUS}, [("m0", "hello")]).history
    assert fingerprint({}, [("m0", "hello")]).history != fingerprint({}, [("m1", "hello")]).history


@pytest.mark.perf
def test_fingerprint_of_a_400kb_request_is_fast():
    """Regression for the Task 8 latency A/B: json.dumps of tools + system cost ~1 ms of the 2 ms budget.
    Min of batch medians (like the proxy benchmarks): one batch slowed by machine load doesn't fail it."""
    import statistics
    tools = [{"name": f"tool_{i}", "description": "Describes what the tool does. " * 50,
              "input_schema": {"type": "object", "properties": {"a": {"type": "string", "description": "arg " * 40}}}}
             for i in range(60)]
    system = [{"type": "text", "text": "Instruction: follow the repository conventions.\n" * 600}]
    text = json.dumps({"model": OPUS, "tools": tools, "system": system})
    medians = []
    for _ in range(5):
        xs = []
        for _ in range(20):
            data = json.loads(text)  # fresh strings: no cached str hashes
            t0 = time.perf_counter()
            fingerprint(data, [])
            xs.append((time.perf_counter() - t0) * 1000)
        medians.append(statistics.median(xs))
    assert min(medians) < 0.6, medians  # was ~1.05 ms with json.dumps; ~0.25 ms structural


def test_history_digests_are_ordered_exact_and_prefix_stable():
    from context_compiler.guard import history_digests
    msgs = [{"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "text", "text": "ok"},
                                              {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"c": 1}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "out"}]}]
    h = history_digests({"messages": msgs})
    assert len(h) == 3 and fingerprint({"messages": msgs}).history == h
    longer = history_digests({"messages": msgs + [{"role": "assistant", "content": "next"}]})
    assert longer[:3] == h and len(longer) == 4  # appending keeps the prefix
    edited = json.loads(json.dumps(msgs))
    edited[2]["content"][0]["content"] = "OUT"
    assert history_digests({"messages": edited})[:2] == h[:2] and history_digests({"messages": edited})[2] != h[2]
    moved = [msgs[0], {"role": "assistant", "content": [{"type": "text", "text": ""}, msgs[1]["content"][0]]}, msgs[2]]
    assert history_digests({"messages": moved})[1] != h[1]  # same text at another block index is another piece
    tool_input = json.loads(json.dumps(msgs))
    tool_input[1]["content"][1]["input"] = {"c": 2}  # not a history piece (as in _history_pieces)
    assert history_digests({"messages": tool_input}) == h
    assert history_digests({}) == () and history_digests({"messages": "x"}) == ()


# ── final fix wave ──
def test_fingerprint_keeps_numbers_whose_python_hashes_collide_apart_and_nan_stable():
    t = lambda tools: fingerprint({"tools": tools}, []).tools  # noqa: E731
    assert hash(-1) == hash(-2) and t([-1]) != t([-2])
    assert t([0.0]) != t([-0.0])
    nan = [{"default": float("nan")}]
    assert t(nan) == t(json.loads(json.dumps(nan))) and t([float("nan")]) == t([float("nan")])
    assert t([1]) != t([1.0]) != t([True]) and t([None]) == t([None])


def test_turns_block_message_does_not_suggest_compact():
    g = _guard(session_turns=(None, 3))
    d = g.check(_req(turn=3))
    assert d.block is not None and d.block.kind == "session_turns"
    assert "/compact" not in d.block.message
    assert d.block.message.endswith(f"raise the turn limit on {GUARD_PAGE}, or start a new session")
    w = _guard(session_turns=(3, None)).check(_req(turn=3)).findings[0]
    assert w.action == "warn" and "/compact" in w.message  # a warning may still suggest it


def test_active_conversations_count_only_main_conversations_and_running_subagents():
    clock = Clock()
    g = _guard(clock)
    _warm(g, _fp(), cw=200_000)                          # main conversation
    _warm(g, _fp(model=HAIKU), conv="side", cw=5_000)    # side call (title/quota): smaller prefix
    g.note_tool_call(ROOT, "toolu_task", "Task", "h")
    g.check(GuardRequest(run_id=CHILD, root_run_id=ROOT, turn_seq=1, conv="c2", model=OPUS, body_bytes=4000,
                         fingerprint=_fp(), tool_use_id="toolu_task"))
    g.record_usage(_meta(run=CHILD, conv="c2", fp=_fp()), _usage(inp=10, cw=50_000, cw1h=50_000))
    g.record_usage(_meta(run=CHILD, conv="c2-side", fp=_fp()), _usage(inp=10, cw=1_000, cw1h=1_000))
    act = g.active_conversations()
    assert sorted((a["run_id"], a["conversation"]) for a in act) == sorted([(ROOT, "c1"), (CHILD, "c2")])
    g.note_result(ROOT, "toolu_task", False)  # the subagent's result went back to the parent: it is done
    act = g.active_conversations()
    assert [(a["run_id"], a["conversation"]) for a in act] == [(ROOT, "c1")]
    st = g.status()
    assert st["active_sessions"] == 1 and st["recache_usd"] == act[0]["recache_usd"]


def test_check_failure_leaves_no_stray_conversation():
    g = _guard()
    g.record_usage({"run_id": ROOT, "root_run_id": ROOT, "model": OPUS}, _usage(inp=10, cw=50_000, cw1h=50_000))
    assert g.active_conversations() == []  # no "conv" (the check did not run): spend only, no ("run", "") state
    assert g.status(ROOT)["session"]["cost_usd"] > 0


def _warm_ttl(g, clock, usage, client="claude_code", conv="c1"):
    g.check(_req(conv=conv, fp=_fp()))
    g.record_usage({**_meta(conv=conv, fp=_fp()), "client": client}, usage)


def _expiry_after(g, clock, gap, conv="c1"):
    clock.t += gap
    return g.check(_req(conv=conv, fp=_fp(), rid=f"r{clock.t}")).cache


def test_ttl_recorded_1h_writes_mean_one_hour():
    clock = Clock()
    g = _guard(clock)
    _warm_ttl(g, clock, _usage(inp=10, cw=100_000, cw1h=100_000), client="")
    assert _expiry_after(g, clock, 600)["action"] == "passed" and "cache lasts 60 min" in _expiry_after(g, clock, 1)["note"]


def test_ttl_recorded_5m_writes_mean_five_minutes_even_for_claude_code():
    clock = Clock()
    g = _guard(clock)
    u = _usage(inp=10, cw=100_000)
    u["cache_creation"] = {"ephemeral_5m_input_tokens": 100_000, "ephemeral_1h_input_tokens": 0}
    _warm_ttl(g, clock, u)
    c = _expiry_after(g, clock, 400)
    assert c["detail"].get("cause", "").startswith("cache expired") and "cache lasts 5 min" in c["detail"]["cause"]


def test_ttl_no_evidence_claude_code_assumes_one_hour_other_clients_five_minutes():
    clock = Clock()
    g = _guard(clock)
    _warm_ttl(g, clock, _usage(inp=10, cw=100_000))  # no cache_creation split: no TTL evidence
    assert _expiry_after(g, clock, 400)["action"] == "passed"
    assert "cache lasts 60 min" in g.check(_req(fp=_fp(), rid="x")).cache["note"]
    g2 = _guard(Clock())
    _warm_ttl(g2, None, _usage(inp=10, cw=100_000), client="sdk")
    g2._clock.t += 400
    assert g2.check(_req(fp=_fp())).cache["detail"]["cause"].startswith("cache expired")


def test_ttl_cache_hit_after_a_long_gap_is_evidence_of_one_hour():
    clock = Clock()
    g = _guard(clock)
    u = _usage(inp=10, cw=100_000)
    u["cache_creation"] = {"ephemeral_5m_input_tokens": 100_000, "ephemeral_1h_input_tokens": 0}
    _warm_ttl(g, clock, u, client="")  # recorded as 5 min ...
    clock.t += 900
    g.check(_req(fp=_fp(), rid="r2"))
    g.record_usage(_meta(fp=_fp()), _usage(inp=10, cr=100_000))  # ... but a hit 15 min later: it was the 1 h cache
    assert _expiry_after(g, clock, 1200)["action"] == "passed"
    assert g.active_conversations()[0]["expires_in_s"] == 3600 - 1200


def test_expiry_warnings_at_most_once_per_session_per_30_minutes():
    clock = Clock()
    off = {"session_usd": (None, None), "day_usd": (None, None)}
    g = _guard(clock, cache_loss_usd=(0.01, None), **off)
    u = _usage(inp=10, cw=500_000)
    u["cache_creation"] = {"ephemeral_5m_input_tokens": 500_000, "ephemeral_1h_input_tokens": 0}

    def expire_once(conv):
        g.check(_req(conv=conv, fp=_fp(), rid=f"w{clock.t}{conv}"))
        g.record_usage(_meta(conv=conv, fp=_fp()), u)
        clock.t += 400
        return g.check(_req(conv=conv, fp=_fp(), rid=f"e{clock.t}{conv}"))
    first = expire_once("c1")
    assert first.cache["action"] == "warned" and [e["kind"] for e in first.events] == ["cache_loss_usd"]
    second = expire_once("c2")  # another expiry in the same session 400 s later: not shown again
    assert second.events == [] and second.cache["action"] == "passed" and "already" in second.cache["note"]
    clock.t += 1800
    third = expire_once("c3")
    assert [e["kind"] for e in third.events] == ["cache_loss_usd"]
    g.record_usage(_meta(conv="c4", fp=_fp()), u)
    switch = g.check(_req(conv="c4", fp=_fp(model=SONNET), model=SONNET, rid="s1"))
    assert [e["kind"] for e in switch.events] == ["cache_loss_usd"]  # model switches stay per occurrence


# ── re-review fixes ──
def _five_min(cw=100_000):
    u = _usage(inp=10, cw=cw)
    u["cache_creation"] = {"ephemeral_5m_input_tokens": cw, "ephemeral_1h_input_tokens": 0}
    return u


def _ttl_of(g, conv="c1"):
    """The conversation uses the 1-hour cache (called right after its usage was recorded: expires_in_s is its TTL)."""
    act = [a for a in g.active_conversations() if a["run_id"] == ROOT and a["conversation"] == conv]
    assert len(act) == 1
    return act[0]["expires_in_s"] > 300


def test_main_conversation_is_chosen_among_warm_ones_after_compact():
    """After /compact or /clear the old, bigger conversation goes cold; the new smaller warm one must still count."""
    clock = Clock()
    g = _guard(clock)
    _warm_ttl(g, clock, _five_min(500_000), client="", conv="old")
    clock.t += 400  # old: 5-minute cache, now cold
    _warm_ttl(g, clock, _usage(inp=10, cw=50_000, cw1h=50_000), client="", conv="new")
    act = g.active_conversations()
    assert [a["conversation"] for a in act] == ["new"] and g.status()["safe_to_restart"] is False
    assert g.status(ROOT)["session"]["cache_warm_s"] == 3600


def test_main_conversation_tie_goes_to_the_most_recent():
    clock = Clock()
    g = _guard(clock)
    _warm_ttl(g, clock, _usage(inp=10, cw=50_000, cw1h=50_000), client="", conv="a")
    clock.t += 10
    _warm_ttl(g, clock, _usage(inp=10, cw=50_000, cw1h=50_000), client="", conv="b")
    assert [a["conversation"] for a in g.active_conversations()] == ["b"]


def _request_then_response(g, clock, idle, response_s, usage, conv="c1"):
    """The next request `idle` s after the last response; its response arrives `response_s` later."""
    clock.t += idle
    d = g.check(_req(conv=conv, fp=_fp(), rid=f"r{clock.t}"))
    meta = {**_meta(conv=conv, fp=_fp()), "client": "", "guard_at": d.at}
    clock.t += response_s
    g.record_usage(meta, usage)


def test_ttl_gap_is_measured_from_the_request_not_the_response():
    clock = Clock()
    g = _guard(clock)
    _warm_ttl(g, clock, _five_min(), client="")
    _request_then_response(g, clock, 240, 120, _usage(inp=10, cr=100_000))  # 4 min idle + 2 min response: a hit
    assert _ttl_of(g) is False  # the cache was 4 min idle, not 6: no 1-hour evidence


def test_ttl_hit_with_5m_writes_in_the_same_response_stays_five_minutes():
    clock = Clock()
    g = _guard(clock)
    _warm_ttl(g, clock, _five_min(), client="")
    u = _five_min(1_000)
    u["cache_read_input_tokens"] = 100_000
    _request_then_response(g, clock, 1200, 1, u)
    assert _ttl_of(g) is False


def test_ttl_partial_read_after_expiry_stays_five_minutes():
    """After a real expiry only the shared tools/system prefix may still be cached (other conversations kept it
    warm): a small read is no evidence of the 1-hour cache."""
    clock = Clock()
    g = _guard(clock)
    _warm_ttl(g, clock, _five_min(), client="")
    _request_then_response(g, clock, 1200, 1, _usage(inp=10, cr=20_000, cw=80_000))
    assert _ttl_of(g) is False


def test_ttl_full_hit_after_twenty_minutes_is_one_hour():
    clock = Clock()
    g = _guard(clock)
    _warm_ttl(g, clock, _usage(inp=10, cw=100_000), client="")
    _request_then_response(g, clock, 1200, 1, _usage(inp=10, cr=95_000))
    assert _ttl_of(g) is True


# ── the wrapper over the Rust rule engine ──
def _rule(id_, when, then=("warn",), **kw):
    return {"id": id_, "on": "before_request", "scope": "request", "when": when,
            "then": [{"action": a} for a in then], **kw}


def test_settings_view_round_trips_through_the_builtin_rules():
    g = _guard(session_usd=(3, 7), loop=(None, None, False))
    s = g.settings
    assert s["session_usd"] == Limit(3.0, 7.0, True) and s["loop"] == Limit(None, None, False)
    assert {k: v for k, v in s.items() if k not in ("session_usd", "loop")} == {
        k: v for k, v in DEFAULT_SETTINGS.items() if k not in ("session_usd", "loop")}
    assert list(s) == list(DEFAULT_SETTINGS)
    g.apply_snapshot(settings={})  # merged over the defaults, not over the previous settings
    assert g.settings == DEFAULT_SETTINGS


def test_rules_load_with_settings_and_their_builtins_win():
    g = _guard()
    stored = next(r for r in json.loads(_core.rules_from_settings(
        json.dumps({"session_turns": [2, None, True]}))) if r["id"] == "builtin.session_turns")
    user = _rule("u.turn2", {"metric": "session.turns", "op": ">=", "value": 2})
    g.apply_snapshot(settings={"session_turns": Limit(100, None)}, rules=[stored, user])
    assert g.settings["session_turns"] == Limit(2.0, None, True)  # the stored built-in beat `settings`
    d = g.check(_req(turn=2))
    assert sorted(f.kind for f in d.findings) == ["session_turns", "u.turn2"]
    assert [f["rule_id"] for f in d.firings if f["rule_id"] == "u.turn2"] == ["u.turn2"]
    g.apply_snapshot(settings={"session_turns": Limit(50, None)})  # later settings: the stored rule still wins
    assert g.settings["session_turns"] == Limit(2.0, None, True)
    g.apply_snapshot(rules=[])  # rules removed: settings apply again, the user rule is gone
    assert g.settings["session_turns"] == Limit(50.0, None, True)
    assert [r["id"] for r in g.rules() if not r["id"].startswith("builtin.")] == []


def test_an_invalid_rule_set_raises_and_the_previous_rules_stay_active():
    g = _guard()
    good = _rule("u.any", {"metric": "request.input_tokens_est", "op": ">=", "value": 0})
    g.apply_snapshot(rules=[good])
    bad = _rule("u.bad", {"metric": "request.nope", "op": ">=", "value": 1})
    with pytest.raises(ValueError) as e:
        g.apply_snapshot(stops={ROOT}, rules=[good, bad])
    errors = e.value.args[0]
    assert errors and errors[0]["rule_id"] == "u.bad" and "metric" in errors[0]["field"]
    assert g._stops == {ROOT}  # everything else was applied
    assert [r["id"] for r in g.rules() if r["id"].startswith("u.")] == ["u.any"]
    g.apply_snapshot(stops=set())
    assert [f.kind for f in g.check(_req()).findings] == ["u.any"]


def test_block_rule_outcome_reaches_the_decision():
    g = _guard()
    g.apply_snapshot(rules=[_rule("u.block", {"metric": "request.model", "op": "==", "value": OPUS}, ("block",))])
    d = g.check(_req())
    assert d.block is not None and d.block.kind == "u.block" and d.block in d.findings
    assert d.block.message.startswith(PREFIX) and d.runaway["action"] == "blocked"
    assert [e["action"] for e in d.events] == ["block"]


def test_day_offset_follows_the_local_offset_at_the_check():
    clock = Clock()
    g = _guard(clock)
    g.check(_req(body=0))
    key, start = g.day_needs_base()
    assert key == time.strftime("%Y-%m-%d", time.localtime(T0)) and start == time.mktime(
        (2026, 10, 12, 0, 0, 0, 0, 0, -1))


def test_binding_validate_describe_catalogue():
    ok = _rule("u.m", {"metric": "request.model", "op": "==", "value": OPUS})
    assert _core.rules_validate(json.dumps([ok])) == {"ok": True, "errors": [], "count": 1}
    bad = _core.rules_validate(json.dumps([ok, {**ok}]))  # duplicate id
    assert bad["ok"] is False and bad["errors"][0]["rule_id"] == "u.m"
    shape = json.loads(_core.rules_from_settings("{}"))
    shape[0]["then"] = [{"action": "block"}]  # a warn built-in turned into a block: not its canonical shape
    assert _core.rules_validate(json.dumps(shape))["ok"] is False
    assert _core.rules_describe(json.dumps(ok)).startswith("Before each request")
    with pytest.raises(ValueError):
        _core.rules_describe(json.dumps({"id": "x"}))
    cat = json.loads(_core.rules_catalogue())
    assert cat and "request.model" in json.dumps(cat)
    assert json.loads(_core.rules_to_settings(_core.rules_from_settings('{"loop": [2, 4, true]}')))["loop"] == [
        2.0, 4.0, True]


def test_fingerprint_reads_the_body_in_place_in_dict_order():
    a = {"model": OPUS, "tools": [{"name": "Bash", "input_schema": {"a": 1, "b": 2}}]}
    b = {"model": OPUS, "tools": [{"name": "Bash", "input_schema": {"b": 2, "a": 1}}]}
    assert fingerprint(a).tools != fingerprint(b).tools  # key order is part of the bytes sent
    assert fingerprint(a) == fingerprint(json.loads(json.dumps(a))) and hash(fingerprint(a)) == hash(fingerprint(a))
    assert fingerprint({"model": OPUS, "system": "s"}).system != fingerprint({"model": OPUS, "system": ["s"]}).system
    assert fingerprint({"model": 0}).model == "" and fingerprint({"model": 5}).model == "5"


# ── fix round 1: panics fail open, offset refresh, invalid settings ──
TEST_PANIC = "cc-rules: panic on the next engine call (tests only)"


def test_an_engine_panic_is_a_runtime_error_and_the_engine_keeps_working():
    g = _guard()
    with pytest.raises(ValueError):
        g.engine._arm_test_panic("wrong token")
    g.check(_req())
    g.engine._arm_test_panic(TEST_PANIC)
    with pytest.raises(RuntimeError, match="cc-rules engine panic"):  # an Exception, so fail-open handlers catch it
        g.check(_req(rid="r2"))
    d = g.check(_req(rid="r3"))  # the engine's lock recovered from the poisoning
    assert d.runaway["action"] == "passed" and g.table_sizes()["runs"] == 1
    for call in (lambda: g.record_usage(_meta(), _usage()), lambda: g.note_tool_call(ROOT, "t1", "Bash", "h"),
                 lambda: g.note_result(ROOT, "t1", False), lambda: g.apply_snapshot(stops={ROOT}),
                 lambda: g.status(ROOT), lambda: g.tick()):
        g.engine._arm_test_panic(TEST_PANIC)
        with pytest.raises(RuntimeError):
            call()


def test_day_offset_is_re_read_once_a_minute(monkeypatch):
    import calendar
    from context_compiler import guard as guard_mod
    offset = [0]
    monkeypatch.setattr(guard_mod, "_local_offset", lambda now: offset[0])
    t = float(calendar.timegm((2026, 10, 12, 15, 0, 0)))  # 15:00 UTC = 03:00 next day at UTC+12
    clock = Clock(t)
    g = RunawayGuard(clock=clock)
    g.check(_req(body=0))
    assert g.day_needs_base()[0] == "2026-10-12"
    offset[0] = 12 * 3600
    clock.t = t + 30  # same minute: not re-read yet
    g.check(_req(body=0))
    assert g.day_needs_base()[0] == "2026-10-12"
    clock.t = t + 60  # next minute: re-read, the day rolls to the local date
    g.check(_req(body=0))
    assert g.day_needs_base()[0] == "2026-10-13"


def test_invalid_settings_raise_value_error_and_dict_and_list_forms_are_accepted():
    with pytest.raises(ValueError):
        RunawayGuard(settings={"session_usd": Limit("lots", None)})
    with pytest.raises(ValueError):
        RunawayGuard(settings={"session_usd": "lots"})
    g = RunawayGuard(settings={"loop": {"warn": 2, "block": 4}, "no_progress": [7, None, False], "nope": Limit(1, 1)})
    assert g.settings["loop"] == Limit(2.0, 4.0, True) and g.settings["no_progress"] == Limit(7.0, None, False)


# ── restored after a restart (C3 R3 cache recovery, CR17) ──


def test_restore_a_checkpointed_conversation_predicts_warm_within_its_ttl():
    clock = Clock()
    g = _guard(clock)
    g.restore_conversation("c1", T0 - 90, False, OPUS)
    d = g.check(_req(fp=_fp()))
    assert d.cache["action"] == "passed" and d.cache["detail"] == {"restored": True}
    assert d.cache["note"].startswith("warm: restored from the compile checkpoint, last call 90s ago")
    other = _guard(Clock())
    other.restore_conversation("c1", T0 - 400, False, OPUS)  # the 5-minute cache is gone
    assert "since the proxy started" in other.check(_req(fp=_fp())).cache["note"]


def test_restore_is_keyed_by_workspace_and_conversation_never_the_conversation_alone():
    from dataclasses import replace
    g = _guard(Clock())
    # Workspace B already tracks a conversation with the same key: A's restore still registers.
    g.check(replace(_req(run="run-b", root="run-b", fp=_fp()), workspace="ws_b"))
    g.record_usage(dict(_meta(run="run-b", root="run-b", fp=_fp()), workspace="ws_b"), _usage(inp=10, cw=50_000))
    g.restore_conversation("c1", T0 - 60, False, OPUS, workspace="ws_a")
    # ...and never answers a run in workspace B (another conversation with the same key).
    d = g.check(replace(_req(run="run-b2", root="run-b2", fp=_fp(), rid="r2"), workspace="ws_b"))
    assert d.cache["detail"] != {"restored": True}
    d = g.check(replace(_req(run="run-a", root="run-a", fp=_fp(), rid="r3"), workspace="ws_a"))
    assert d.cache["action"] == "passed" and d.cache["detail"] == {"restored": True}


def test_restore_miss_is_reported_with_the_restart_cause_and_uses_1h_is_kept():
    g = _guard(Clock())
    g.restore_conversation("c1", T0 - 60, True, OPUS)
    g.check(_req(fp=_fp()))
    g.record_usage(_meta(fp=_fp()), _usage(inp=10, cw=50_000))
    st = g.status(checkpoint={"healthy": True, "flushed_age_s": 0.3})
    assert st["checkpoint"]["restored_misses"] == 1
    assert st["checkpoint"]["last_restored_miss"] == ("proxy restarted: the checkpoint did not restore this "
                                                      "conversation's prefix")
    assert g.conversation_uses_1h(ROOT, "c1") is True  # the restored 1-hour cache carries over
    assert g.conversation_uses_1h(ROOT, "nope") is None


def test_restore_status_relaxes_the_restart_guard_only_when_recoverable():
    g = _guard(Clock())
    g.check(_req(fp=_fp()))
    g.record_usage(_meta(fp=_fp()), _usage(inp=10, cw=50_000))
    assert g.status()["safe_to_restart"] is False and "checkpoint" not in g.status()
    ok = g.status(checkpoint={"healthy": True, "flushed_age_s": 0.4})
    assert ok["safe_to_restart"] is True and ok["checkpoint"]["state"] == "recoverable" and ok["active_sessions"] == 1
    for bad, state in (({"healthy": False, "flushed_age_s": 0.1}, "unhealthy"),
                       ({"healthy": True, "flushed_age_s": 5.0}, "stale"),
                       ({"healthy": True, "flushed_age_s": None}, "stale")):
        st = g.status(checkpoint=bad)
        assert st["safe_to_restart"] is False and st["checkpoint"]["state"] == state
