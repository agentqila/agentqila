"""The in-process guard (ContextInterceptor(rules=...)): a block raises before anything is sent, edits reach the
request, usage reported with after_response feeds later spend rules, throttles sleep, notify works without a
database, on: tick rules fire from start_tick, and an engine failure lets the request through unchanged."""
from __future__ import annotations

import json
import logging
import threading
import time
from types import SimpleNamespace

import pytest

from context_compiler import ContextInterceptor, GuardBlocked
from context_compiler.metrics.memory import InMemorySink
from context_compiler.runtime_guard import GuardedRequest, RuntimeGuard, _usage_dict, rules_from

PANIC_TOKEN = "cc-rules: panic on the next engine call (tests only)"
SESSION = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"
MSGS = [{"role": "user", "content": "Summarize the release notes."}]
T0 = 1_791_779_400.0


def rule(rid, then, when=None, **extra):
    return {"id": rid, "on": "before_request", "scope": "session",
            "when": when or {"all": [{"metric": "request.model", "op": "starts_with", "value": "claude"}]},
            "then": then, **extra}


def cc(rules=None, **kw):
    kw.setdefault("rule_channels", {})  # never the developer's cc.config.json channels
    return ContextInterceptor(level="O0", safety=False, metrics_sink=InMemorySink(), context_window=0,
                              session_id=kw.pop("session_id", SESSION), rules=rules, **kw)


def test_without_rules_the_result_is_the_old_tuple():
    c = cc()
    res = c.intercept_request(MSGS, "sys")
    assert type(res) is tuple and len(res) == 2
    assert c.after_response({"input_tokens": 1}) is None


def test_warn_leaves_the_request_unchanged():
    base_system, base_msgs = cc().intercept_request(MSGS, "sys")
    res = cc([rule("w", [{"action": "warn"}])]).intercept_request(MSGS, "sys", model=OPUS, max_tokens=1000)
    assert isinstance(res, GuardedRequest)
    system, messages = res
    assert (system, messages) == (base_system, base_msgs)
    assert (res.model, res.max_tokens) == (OPUS, 1000)
    assert res.guard.warnings and res.guard.warnings[0].startswith("AgentQila guard: ")
    assert res.guard.error is None


def test_block_raises_before_anything_is_sent():
    with pytest.raises(GuardBlocked) as e:
        cc([rule("b", [{"action": "block", "message": "not today"}])]).intercept_request(MSGS, "sys", model=OPUS)
    assert e.value.message.startswith("AgentQila guard: ")
    assert e.value.decision.outcome["block"]["rule_id"] == "b"
    assert e.value.decision.block == e.value.message


def test_switch_model_at_a_turn_start_changes_only_the_model():
    base_msgs = cc().intercept_request(MSGS, "sys")[1]
    res = cc([rule("s", [{"action": "switch_model", "to": SONNET}])]).intercept_request(MSGS, "sys", model=OPUS)
    assert res.model == SONNET
    assert res[1] == base_msgs


def test_switch_model_mid_turn_is_not_applied_without_run_tracking():
    """No interceptor run: the engine counts turns from the body; a tool-result follow-up is not a turn start."""
    g = RuntimeGuard([rule("s", [{"action": "switch_model", "to": SONNET}])], clock=lambda: T0)
    mid = {"model": OPUS, "messages": [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}]}
    d = g.before(mid, run_id="fresh-run")
    assert d.body["model"] == OPUS
    g.close()


def test_usage_from_after_response_feeds_later_spend_rules():
    c = cc([rule("spend", [{"action": "warn"}],
                 when={"all": [{"metric": "session.cost_usd", "op": ">", "value": 1}]})])
    first = c.intercept_request(MSGS, "sys", model=OPUS)
    assert not first.guard.warnings
    c.after_response(SimpleNamespace(input_tokens=1_000_000, output_tokens=0, cache_read_input_tokens=0,
                                     cache_creation_input_tokens=0))
    more = MSGS + [{"role": "assistant", "content": "Done."}, {"role": "user", "content": "Shorter please."}]
    second = c.intercept_request(more, "sys", model=OPUS)
    assert second.guard.warnings
    assert any(f["rule_id"] == "spend" for f in second.guard.firings)


def test_tool_calls_in_the_response_reach_tool_call_rules():
    g = RuntimeGuard([{"id": "no-rm", "on": "tool_call", "scope": "session",
                       "when": {"all": [{"metric": "tool.name", "op": "==", "value": "Bash"}]},
                       "then": [{"action": "audit"}]}], clock=lambda: T0)
    d = g.before({"model": OPUS, "messages": MSGS}, run_id="r1")
    out = g.after({"input_tokens": 10, "output_tokens": 1}, request_id=d.request_id, run_id="r1",
                  content=[SimpleNamespace(type="tool_use", id="t1", name="Bash", input={"cmd": "ls"})])
    assert any(f["rule_id"] == "no-rm" for t in out["tool_calls"] for f in t["firings"])
    g.close()


def test_throttle_sleeps_through_the_injected_sleep():
    slept = []
    g = RuntimeGuard([rule("d", [{"action": "delay", "seconds": 2}])], sleep=slept.append)
    d = g.before({"model": OPUS, "messages": MSGS}, run_id="r1", turn_seq=1, starts_turn=True)
    assert slept == [2.0]
    assert d.waited_s == 2.0 and d.error is None
    g.close()


def test_a_queued_subagent_waits_for_its_slot_then_goes():
    """The engine's slot policy: the queued request sleeps what slot_wait says and goes when the slot frees."""
    now = [T0]
    g = RuntimeGuard([{"id": "one-sub", "on": "before_request", "scope": "session",
                       "when": {"all": [{"metric": "request.is_subagent", "op": "==", "value": True}]},
                       "then": [{"action": "max_concurrent_subagents", "n": 1, "max_wait_s": 30, "over": "block"},
                                {"action": "switch_model", "to": SONNET}]}],
                     clock=lambda: now[0])
    first = g.before({"model": OPUS, "messages": MSGS}, run_id="sub-0", root_run_id="root")
    slept = []

    def sleep(s):
        slept.append(s)
        now[0] += s
        if len(slept) == 2:
            g.done("sub-0", "root", first.request_id)  # the first subagent finishes while the second waits

    g._sleep = sleep
    second = g.before({"model": OPUS, "messages": MSGS}, run_id="sub-1", root_run_id="root")
    assert len(slept) >= 2 and all(0 < s <= 1.0 for s in slept)
    assert second.body["model"] == SONNET  # edits applied only when the wait ends
    assert second.error is None
    g.close()


def test_a_slot_wait_that_runs_out_blocks():
    now = [T0]

    def sleep(s):
        now[0] += s

    g = RuntimeGuard([{"id": "one-sub", "on": "before_request", "scope": "session",
                       "when": {"all": [{"metric": "request.is_subagent", "op": "==", "value": True}]},
                       "then": [{"action": "max_concurrent_subagents", "n": 1, "max_wait_s": 3, "over": "block"}]}],
                     clock=lambda: now[0], sleep=sleep)
    g.before({"model": OPUS, "messages": MSGS}, run_id="sub-0", root_run_id="root")
    with pytest.raises(GuardBlocked) as e:
        g.before({"model": OPUS, "messages": MSGS}, run_id="sub-1", root_run_id="root")
    assert e.value.message
    firing = next(f for f in e.value.decision.firings if f["rule_id"] == "one-sub")
    assert firing["action_outcomes"] == ["over: block"]
    assert 3 <= now[0] - T0 <= 5
    g.close()


def test_a_slot_wait_that_runs_out_with_over_warn_sends_with_a_warning():
    now = [T0]

    def sleep(s):
        now[0] += s

    g = RuntimeGuard([{"id": "one-sub", "on": "before_request", "scope": "session",
                       "when": {"all": [{"metric": "request.is_subagent", "op": "==", "value": True}]},
                       "then": [{"action": "max_concurrent_subagents", "n": 1, "max_wait_s": 2, "over": "warn"}]}],
                     clock=lambda: now[0], sleep=sleep)
    g.before({"model": OPUS, "messages": MSGS}, run_id="sub-0", root_run_id="root")
    d = g.before({"model": OPUS, "messages": MSGS}, run_id="sub-1", root_run_id="root")
    assert d.block is None and d.error is None and d.waited_s >= 2
    assert len(d.warnings) == 1 and d.warnings[0].startswith("AgentQila guard: ")
    firing = next(f for f in d.firings if f["rule_id"] == "one-sub")
    assert firing["action_outcomes"] == ["over: warn"]
    g.close()


def test_engine_failure_fails_open():
    c = cc([rule("b", [{"action": "block"}])])
    c._rules_guard.engine._arm_test_panic(PANIC_TOKEN)
    res = c.intercept_request(MSGS, "sys", model=OPUS)
    assert "panic" in res.guard.error
    assert res[1] == cc().intercept_request(MSGS, "sys")[1]
    with pytest.raises(GuardBlocked):
        c.intercept_request(MSGS, "sys", model=OPUS)


def test_invalid_rules_are_refused_when_the_interceptor_is_made():
    bad = {"id": "bad", "on": "tick", "scope": "session",
           "when": {"all": [{"metric": "nope", "op": ">", "value": 1}]}, "then": [{"action": "warn"}]}
    with pytest.raises(ValueError):
        cc([bad])


def test_notify_reaches_a_status_line_channel_without_a_database():
    c = cc([rule("n", [{"action": "notify", "channel": "sl"}], name="Notify me")],
           rule_channels=[{"id": "sl", "kind": "statusline"}])
    c.intercept_request(MSGS, "sys", model=OPUS)
    assert c._rules_guard.runner.flush(5)
    notices = c._rules_guard.notices()
    assert notices and notices[0]["message"].startswith("AgentQila: Notify me")


def test_start_tick_fires_tick_rules_and_stops():
    now = [T0]
    g = RuntimeGuard([{"id": "idle", "name": "Idle", "on": "tick", "scope": "session",
                       "when": {"all": [{"metric": "session.idle_s", "op": ">=", "value": 3300}]},
                       "then": [{"action": "notify", "channel": "sl"}]}],
                     channels={"sl": {"id": "sl", "kind": "statusline", "config": {}}}, clock=lambda: now[0])
    d = g.before({"model": OPUS, "messages": MSGS}, run_id=SESSION)
    # the tick sees conversations whose cache is still warm: a 1-hour cache write
    g.after({"input_tokens": 10, "output_tokens": 1, "cache_creation_input_tokens": 5000,
             "cache_creation": {"ephemeral_1h_input_tokens": 5000, "ephemeral_5m_input_tokens": 0}},
            request_id=d.request_id, run_id=SESSION)
    assert not g._tick_threads  # no thread unless start_tick is called
    now[0] = T0 + 3400
    stop = g.start_tick(interval_s=0.02)
    deadline = time.monotonic() + 5
    while not g.notices() and time.monotonic() < deadline:
        g.runner.flush(0.1)
    stop()
    assert g.notices() and g.notices()[0]["message"].startswith("AgentQila: Idle")
    assert not g._tick_threads
    g.close()


def test_rules_true_reads_cc_config(tmp_path, monkeypatch):
    (tmp_path / "cc.config.json").write_text(json.dumps({"rules": [rule("w", [{"action": "warn"}])]}),
                                             encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    res = cc(True).intercept_request(MSGS, "sys", model=OPUS)
    assert res.guard.warnings


def test_rules_from_a_file(tmp_path):
    p = tmp_path / "rules.json"
    p.write_text(json.dumps({"rules": [rule("w", [{"action": "warn"}])]}), encoding="utf-8")
    assert [r["id"] for r in rules_from(str(p))] == ["w"]
    with pytest.raises(ValueError):
        rules_from({"not": "a list"})


def test_usage_objects_become_dicts():
    assert _usage_dict({"input_tokens": 1}) == {"input_tokens": 1}
    assert _usage_dict(SimpleNamespace(input_tokens=3, output_tokens=4)) == {"input_tokens": 3, "output_tokens": 4}
    assert _usage_dict(None) == {}


# ── fix round 1 ──

def test_threads_sharing_an_interceptor_each_report_their_own_request():
    c = cc([rule("w", [{"action": "warn"}])])
    reported, mine, barrier = {}, {}, threading.Barrier(2)
    real_after = c._rules_guard.after

    def after(usage, **kw):
        reported[threading.current_thread().name] = kw["request_id"]
        return real_after(usage, **kw)

    c._rules_guard.after = after

    def work(name):
        req = c.intercept_request([{"role": "user", "content": f"Question from {name}."}], "sys", model=OPUS)
        mine[name] = req.guard.request_id
        barrier.wait(5)  # both requests are in flight before either response is reported
        c.after_response({"input_tokens": 10, "output_tokens": 1})

    ts = [threading.Thread(target=work, args=(n,), name=n) for n in ("A", "B")]
    for t in ts:
        t.start()
    for t in ts:
        t.join(10)
    assert mine["A"] != mine["B"]
    assert reported == mine


def test_after_response_takes_the_request_explicitly():
    c = cc([rule("w", [{"action": "warn"}])])
    first = c.intercept_request(MSGS, "sys", model=OPUS)
    second = c.intercept_request(MSGS + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "more"}],
                                 "sys", model=OPUS)
    seen = []
    real_after = c._rules_guard.after
    c._rules_guard.after = lambda usage, **kw: seen.append(kw["request_id"]) or real_after(usage, **kw)
    c.after_response({"input_tokens": 1}, request=first)
    assert seen == [first.guard.request_id]
    assert c.last_guard is second.guard  # this thread's last request is still open
    c.after_response({"input_tokens": 1})
    assert seen == [first.guard.request_id, second.guard.request_id] and c.last_guard is None


def test_warnings_are_logged(caplog):
    with caplog.at_level(logging.WARNING, logger="context_compiler.runtime_guard"):
        res = cc([rule("w", [{"action": "warn"}])]).intercept_request(MSGS, "sys", model=OPUS)
    assert res.guard.warnings[0] in caplog.text


def test_a_failed_wait_sends_the_request_unedited_and_records_that():
    def sleep(_s):
        raise OSError("interrupted")

    g = RuntimeGuard([rule("d", [{"action": "delay", "seconds": 2}, {"action": "switch_model", "to": SONNET}])],
                     sleep=sleep, clock=lambda: T0)
    submitted = []
    g.runner.submit = lambda actions, firings, ctx=None: submitted.extend(firings)
    released = []
    real_done = g.done
    g.done = lambda *a: released.append(a[2]) or real_done(*a)
    body = {"model": OPUS, "messages": MSGS}
    d = g.before(body, run_id="r1")
    assert "interrupted" in d.error and body["model"] == OPUS and d.body is body
    firing = next(f for f in submitted if f["rule_id"] == "d")
    assert firing["action_outcomes"][1] == "failed: wait error"
    assert released == [d.request_id]  # the engine's pending check (edited body) is dropped
    g.close()


def test_a_host_failure_after_the_check_releases_the_request_and_leaves_the_body_alone(monkeypatch):
    g = RuntimeGuard([rule("s", [{"action": "switch_model", "to": SONNET}])], clock=lambda: T0)
    released = []
    real_done = g.done
    g.done = lambda *a: released.append(a[2]) or real_done(*a)

    def boom(_out):
        raise KeyError("findings")

    monkeypatch.setattr(g, "_findings", boom)
    body = {"model": OPUS, "messages": MSGS}
    d = g.before(body, run_id="r1")
    assert d.error and "findings" in d.error
    assert body == {"model": OPUS, "messages": MSGS}  # never half-replaced
    assert d.request_id.startswith("ccje-") and released == [d.request_id]
    g.close()


def test_start_tick_refuses_a_non_positive_interval():
    g = RuntimeGuard([])
    for bad in (0, -1, float("nan"), float("inf"), float("-inf"), True, False, "5"):
        with pytest.raises(ValueError):
            g.start_tick(interval_s=bad)
    assert not g._tick_threads
    g.close()


def test_without_run_tracking_the_interceptor_switches_only_at_a_turn_start():
    c = cc([rule("s", [{"action": "switch_model", "to": SONNET}])])
    c._run_identity = None  # run tracking unavailable: last_run is None, the fallback run id is used
    mid = [{"role": "user", "content": "go"},
           {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
           {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}]
    res = c.intercept_request(mid, "sys", model=OPUS)
    assert c.last_run is None and res.guard.run_id == c._fallback_run_id
    assert res.model == OPUS
    c.after_response({"input_tokens": 1})
    res = c.intercept_request(mid + [{"role": "assistant", "content": "done"}, {"role": "user", "content": "next"}],
                              "sys", model=OPUS)
    assert res.model == SONNET


def _rule_threads():
    return [t for t in threading.enumerate() if t.name.startswith(("cc-rule-actions", "cc-rule-notify"))]


def test_an_interceptor_with_rules_starts_no_thread_until_a_rule_fires_and_close_stops_them():
    before = set(_rule_threads())
    c = cc([rule("n", [{"action": "notify", "channel": "sl"}], name="Notify me",
                 when={"all": [{"metric": "request.model", "op": "==", "value": OPUS}]})],
           rule_channels=[{"id": "sl", "kind": "statusline"}])
    assert set(_rule_threads()) == before  # constructing the guard starts nothing
    c.intercept_request(MSGS, "sys", model=SONNET)  # no rule fires (built-ins quiet): still no thread
    assert set(_rule_threads()) == before
    c.intercept_request(MSGS, "sys", model=OPUS)  # the notify firing starts the worker and notifiers
    started = set(_rule_threads()) - before
    assert {t.name for t in started} == {"cc-rule-actions", "cc-rule-notify-0", "cc-rule-notify-1"}
    c.close()
    assert not any(t.is_alive() for t in started)
    assert c._rules_guard.notices()  # the queued notice was flushed before the stop
    c.close()  # idempotent


def test_the_interceptor_is_a_context_manager_that_closes_its_guard():
    with cc([rule("n", [{"action": "notify", "channel": "sl"}])],
            rule_channels=[{"id": "sl", "kind": "statusline"}]) as c:
        c.intercept_request(MSGS, "sys", model=OPUS)
        threads = list(c._rules_guard.runner._threads)
        assert threads
    assert not any(t.is_alive() for t in threads)
    with cc() as plain:  # without rules close does nothing
        assert plain._rules_guard is None



def _loop_blocks(family):
    """C3 R3 CT18: four requests of one run, each reply calling Read {"p": 1} again (the family's shape); a rule
    blocks the third identical call. The block (or None) per request."""
    loop = {"id": "repeat-stop", "on": "tool_call", "scope": "session",
            "when": {"all": [{"metric": "tool.loop_repeats", "op": ">=", "value": 3}]},
            "then": [{"action": "block", "message": "stop looping"}]}
    g = RuntimeGuard([loop], clock=lambda: T0)
    openai = family == "openai_chat"
    responses = family == "openai_responses"
    msgs, blocks = [{"type": "message", "role": "user", "content": "read p"} if responses
                    else {"role": "user", "content": "read p"}], []
    for i in range(4):
        body = ({"model": "gpt-5", "input": list(msgs), "max_output_tokens": 100} if responses
                else {"model": "gpt-5" if openai else OPUS, "messages": list(msgs)})
        try:
            d = g.before(body, run_id="r", family=family)
            blocks.append(None)
        except GuardBlocked as e:
            blocks.append(e.decision.outcome["block"]["rule_id"])
            break
        cid = f"call_{i}"
        if responses:
            call = {"type": "function_call", "call_id": cid, "name": "Read", "arguments": '{"p": 1}'}
            content = {"object": "response", "output": [call]}
            msgs += [call, {"type": "function_call_output", "call_id": cid, "output": "ok"}]
        elif openai:
            call = {"id": cid, "type": "function", "function": {"name": "Read", "arguments": '{"p": 1}'}}
            content = [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [call]}}]
            msgs += [{"role": "assistant", "content": None, "tool_calls": [call]},
                     {"role": "tool", "tool_call_id": cid, "content": "ok"}]
        else:
            content = [{"type": "tool_use", "id": cid, "name": "Read", "input": {"p": 1}}]
            msgs += [{"role": "assistant", "content": content},
                     {"role": "user", "content": [{"type": "tool_result", "tool_use_id": cid, "content": "ok"}]}]
        out = g.after({"input_tokens": 5, "output_tokens": 5}, request_id=d.request_id, run_id="r", content=content,
                      family=family)
        assert len(out["tool_calls"]) == 1, (family, out)
    g.close()
    return blocks


def test_an_openai_tool_loop_trips_the_same_rule_as_the_anthropic_one():
    anthropic = _loop_blocks("anthropic")
    assert anthropic == [None, None, None, "repeat-stop"]
    assert _loop_blocks("openai_chat") == anthropic


def test_a_responses_function_call_loop_trips_the_same_rule_as_the_anthropic_one():
    """C3 R4 RA38: the Responses `function_call` / `function_call_output` items are the loop's calls and results."""
    assert _loop_blocks("openai_responses") == _loop_blocks("anthropic") == [None, None, None, "repeat-stop"]


def test_a_reply_of_thirty_web_searches_trips_the_loop_rule():
    """RA38: a provider-executed built-in call in a reply is one start and one result, so thirty identical searches
    inside ONE response block the next request (the SDK's Response model is dumped to the dict the engine reads)."""
    loop = {"id": "repeat-stop", "on": "tool_call", "scope": "session",
            "when": {"all": [{"metric": "tool.loop_repeats", "op": ">=", "value": 3}]},
            "then": [{"action": "block", "message": "stop looping"}]}
    g = RuntimeGuard([loop], clock=lambda: T0)
    body = {"model": "gpt-5", "input": "search"}
    d = g.before(body, run_id="r", family="openai_responses")
    searches = [{"type": "web_search_call", "id": f"ws_{i}", "status": "completed",
                 "action": {"type": "search", "query": "same"}} for i in range(30)]

    class Reply:  # an SDK object: pydantic-like
        def model_dump(self, mode="python"):
            return {"object": "response", "output": searches}

    out = g.after({"input_tokens": 5, "output_tokens": 5}, request_id=d.request_id, run_id="r", content=Reply(),
                  family="openai_responses")
    assert len(out["tool_calls"]) == 30, out
    with pytest.raises(GuardBlocked) as e:
        g.before(body, run_id="r", family="openai_responses")
    assert e.value.decision.outcome["block"]["rule_id"] == "repeat-stop"
    g.close()


def test_cap_max_tokens_edits_max_output_tokens_on_a_responses_body():
    cap = {"id": "cap", "on": "before_request", "scope": "session",
           "when": {"all": [{"metric": "request.max_tokens", "op": ">", "value": 1000}]},
           "then": [{"action": "cap_max_tokens", "max": 500}]}
    g = RuntimeGuard([cap], clock=lambda: T0)
    body = {"model": "gpt-5", "input": "hi", "max_output_tokens": 4096}
    d = g.before(body, run_id="r", family="openai_responses")
    assert d.body["max_output_tokens"] == 500 and "max_tokens" not in d.body, d.body
    g.close()


def test_responses_turns_are_counted_from_user_messages_and_tool_outputs_continue_them():
    g = RuntimeGuard([], clock=lambda: T0)
    first = {"model": "gpt-5", "input": [{"type": "message", "role": "system", "content": "s"},
                                         {"type": "message", "role": "user", "content": "go"}]}
    a = g.before(first, run_id="r", family="openai_responses")
    call = {"type": "function_call", "call_id": "c1", "name": "Bash", "arguments": "{}"}
    looped = {"model": "gpt-5", "input": first["input"] + [call, {"type": "function_call_output", "call_id": "c1",
                                                                  "output": "ok"}]}
    b = g.before(looped, run_id="r", family="openai_responses")
    assert (a.outcome["turn_seq"], a.outcome["starts_turn"]) == (1, True)
    assert (b.outcome["turn_seq"], b.outcome["starts_turn"]) == (1, False)
    g.close()


def test_openai_turns_are_counted_from_user_messages():
    g = RuntimeGuard([], clock=lambda: T0)
    first = {"model": "gpt-5", "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "go"}]}
    a = g.before(first, run_id="r", family="openai_chat")
    looped = {"model": "gpt-5", "messages": first["messages"] + [
        {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function",
                                               "function": {"name": "Bash", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"}]}
    b = g.before(looped, run_id="r", family="openai_chat")
    assert (a.outcome["turn_seq"], a.outcome["starts_turn"]) == (1, True)
    assert (b.outcome["turn_seq"], b.outcome["starts_turn"]) == (1, False)
    g.close()
