"""Run identity: session ids, run ids, turns and subagent linking (no proxy, no DB)."""
import json
import uuid

import pytest

from context_compiler import runs
from context_compiler.runs import (SESSION_HEADERS, RunIdentity, child_run_id, fallback_run_id, is_user_text,
                                   prompt_key, session_id_from_request)

SESSION_A = "3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c01"
SESSION_B = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
ACCOUNT = "0e6f3a2b-1c4d-4e5f-8a9b-0c1d2e3f4a5b"
USER_HASH = "ab" * 32
TOOLS = [{"name": "Bash", "input_schema": {"type": "object"}}]


def _md(session):
    return {"user_id": f"user_{USER_HASH}_account_{ACCOUNT}_session_{session}"}


def _req(messages, session=None, tools=True):
    d = {"model": "claude-opus-5-5", "messages": messages}
    if tools:
        d["tools"] = TOOLS
    if session:
        d["metadata"] = _md(session)
    return d


def _user(text):
    return {"role": "user", "content": text}


def _task(tid, prompt):
    return {"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": "Task",
                                              "input": {"prompt": prompt, "description": "d",
                                                        "subagent_type": "general-purpose"}}]}


def _result(tid, text="ok"):
    return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": text}]}


def test_session_from_metadata_user_id():
    assert session_id_from_request([], {"metadata": _md(SESSION_A)}) == SESSION_A


def test_session_from_json_user_id_is_lower_cased():
    uid = json.dumps({"device_id": USER_HASH, "account_uuid": ACCOUNT, "session_id": SESSION_A.upper()})
    assert session_id_from_request([], {"metadata": {"user_id": uid}}) == SESSION_A


def test_session_from_observed_claude_code_shape():
    # Shape captured from claude-cli 2.1.292: compact JSON, device_id hex, account_uuid, session_id.
    uid = '{"device_id":"' + USER_HASH + '","account_uuid":"' + ACCOUNT + '","session_id":"' + SESSION_B + '"}'
    assert session_id_from_request([], {"metadata": {"user_id": uid}}) == SESSION_B


@pytest.mark.skipif(not SESSION_HEADERS, reason="Claude Code sends no session header")
def test_session_header_wins_over_metadata():
    headers = [(SESSION_HEADERS[0].title(), SESSION_B)]
    assert session_id_from_request(headers, {"metadata": _md(SESSION_A)}) == SESSION_B


@pytest.mark.parametrize("data", [None, [], {"metadata": []}, {"metadata": {"user_id": 42}},
                                  {"metadata": {"user_id": "{not json"}},
                                  {"metadata": {"user_id": "user_x_session_not-a-uuid"}},
                                  {"metadata": {"user_id": json.dumps(["a"])}}])
def test_malformed_session_ids_fall_back(data):
    headers = [("x-claude-code-session-id", "nope"), ("x-other", SESSION_A)]
    assert session_id_from_request(headers, data) is None
    ctx = RunIdentity().resolve(headers, data, "conv-1")
    assert ctx.run_id == fallback_run_id("conv-1") and ctx.session_id == ""


def test_fallback_and_child_ids_are_deterministic():
    assert fallback_run_id("c1") == fallback_run_id("c1") != fallback_run_id("c2")
    uuid.UUID(fallback_run_id("c1"))
    assert child_run_id(SESSION_A, "toolu_1") == child_run_id(SESSION_A, "toolu_1") != child_run_id(SESSION_A, "toolu_2")


def test_sessions_with_the_same_first_message_are_separate_runs():
    ri = RunIdentity()
    a = ri.resolve([], _req([_user("hi")], SESSION_A), "same-conv")
    b = ri.resolve([], _req([_user("hi")], SESSION_B), "same-conv")
    assert (a.run_id, b.run_id) == (SESSION_A, SESSION_B)


def test_restart_keeps_the_session_run_id():
    first = RunIdentity().resolve([], _req([_user("hi")], SESSION_A), "c")
    again = RunIdentity().resolve([], _req([_user("hi"), {"role": "assistant", "content": "x"}, _user("more")],
                                           SESSION_A), "c")
    assert first.run_id == again.run_id == SESSION_A
    # No turn_seed and no database: the numbering is placed from the history (two prompts), not restarted at 1.
    assert again.turn_seq == 2 and again.first_request


def test_restart_continues_turns_from_the_seed():
    asked = []
    ri = RunIdentity(turn_seed=lambda rid: asked.append(rid) or 12)
    m = [_user("hi"), {"role": "assistant", "content": "x"}, _user("more")]
    c1 = ri.resolve([], _req(m, SESSION_A), "c")
    c2 = ri.resolve([], _req(m + [{"role": "assistant", "content": "y"}, _user("next")], SESSION_A), "c")
    assert (c1.turn_seq, c2.turn_seq) == (13, 14)
    # after a restart the first new turn offers a title (the database keeps an existing one); later turns do not
    assert c1.title == "more" and c2.title == ""
    assert asked == [SESSION_A]  # asked once per run


def test_subagent_turns_and_seed_calls():
    asked = []
    ri = RunIdentity(turn_seed=lambda rid: asked.append(rid) or 5)
    root = ri.resolve([], _req([_user("go"), _task("t1", "do the thing")], SESSION_A), "root")
    child = ri.resolve([], _req([_user("do the thing")], SESSION_A), "child")
    # The root's request ends with its Task call (no new prompt): it stays on the recorded turn 5.
    assert root.turn_seq == 5 and child.parent_run_id == SESSION_A and child.turn_seq == 5
    assert asked == [SESSION_A]  # the subagent's first request does not ask again


def test_the_stored_last_prompt_sent_again_after_a_restart_is_a_new_turn():
    """Ruling FW-6: no retry across a restart (a gap is harmless, a merge is not)."""
    m = [_user("hi"), {"role": "assistant", "content": "x"}, _user("more")]
    ri = RunIdentity(turn_seed=lambda rid: 2)
    c = ri.resolve([], _req(m, SESSION_A), "c")
    assert (c.turn_seq, c.new_turn, c.retry) == (3, True, False)
    again = ri.resolve([], _req(m, SESSION_A), "c")
    assert (again.turn_seq, again.new_turn, again.retry) == (3, False, True)  # a retry within the process


@pytest.mark.parametrize("seed", [None, 7])
def test_a_running_subagent_after_a_restart_does_not_place_the_root(seed):
    """The subagent's mid-loop request (no spawn to link it) is filed under the root with one prompt; the root's
    own mid-loop request then raises the turn to its history's five prompts; its next prompt continues after it."""
    ri = RunIdentity(turn_seed=(lambda rid: seed))
    loop = [_task("t9", "x"), {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t9", "content": "ok"}]}]
    sub = ri.resolve([], _req([_user("look at it")] + loop, SESSION_A), "sub")
    hist = []
    for i in range(5):
        hist += [_user(f"p{i}"), {"role": "assistant", "content": "r"}]
    root = ri.resolve([], _req(hist[:-1] + loop, SESSION_A), "root")
    nxt = ri.resolve([], _req(hist[:-1] + loop + [{"role": "assistant", "content": "done"}, _user("next")],
                              SESSION_A), "root")
    base = seed or 0
    assert sub.run_id == root.run_id == SESSION_A
    assert (sub.turn_seq, root.turn_seq) == (max(base, 1), max(base, 5))
    assert (nxt.turn_seq, nxt.new_turn) == (max(base, 5) + 1, True)


@pytest.mark.parametrize("seed", [None, -3, True, "7", 10**9])
def test_bad_seed_values_start_from_zero(seed):
    c = RunIdentity(turn_seed=lambda rid: seed).resolve([], _req([_user("hi")], SESSION_A), "c")
    assert c.turn_seq == 1


def test_failing_seed_fails_open():
    def boom(rid):
        raise RuntimeError("db down")
    ri = RunIdentity(turn_seed=boom)
    assert ri.resolve([], _req([_user("hi")], SESSION_A), "c").turn_seq == 1


def test_db_turn_seed_query_and_non_uuid():
    from context_compiler.runs import TURN_BASE_SQL, db_turn_seed
    calls = []

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            calls.append((sql, params))
            return self

        def fetchone(self):
            return (9,)

        def rollback(self):
            calls.append(("rollback", None))

    seed = db_turn_seed(lambda: Conn())
    assert seed("not-a-uuid") is None and calls == []
    assert seed(SESSION_A) == 9
    assert (TURN_BASE_SQL, {"r": SESSION_A}) in calls and calls[-1][0] == "rollback"


def test_turns_count_human_prompts_only():
    ri = RunIdentity()
    m1 = [_user("fix the test")]
    c1 = ri.resolve([], _req(m1, SESSION_A), "c")
    assert (c1.turn_seq, c1.new_turn, c1.first_request, c1.title) == (1, True, True, "fix the test")
    m2 = m1 + [_task("toolu_x", "look"), _result("toolu_x")]
    c2 = ri.resolve([], _req(m2, SESSION_A), "c")
    assert (c2.turn_seq, c2.new_turn, c2.title) == (1, False, "")
    retry = ri.resolve([], _req(m1, SESSION_A), "c")
    assert (retry.turn_seq, retry.new_turn) == (1, False)
    side = ri.resolve([], _req([_user("title for: fix the test")], SESSION_A, tools=False), "side")
    assert (side.run_id, side.turn_seq, side.new_turn) == (SESSION_A, 1, False)
    m3 = m2 + [{"role": "assistant", "content": "done"},
               {"role": "user", "content": [{"type": "text", "text": "<system-reminder>r</system-reminder>"},
                                            {"type": "text", "text": "now ship it"}]}]
    c3 = ri.resolve([], _req(m3, SESSION_A), "c")
    assert (c3.turn_seq, c3.new_turn, c3.title) == (2, True, "")


def test_compacted_history_with_new_prompt_starts_a_turn():
    # A different prompt starts a turn even when the history got shorter (/compact).
    ri = RunIdentity()
    long_history = [_user("first ask"), {"role": "assistant", "content": "a"}, _user("second ask"),
                    {"role": "assistant", "content": "b"}, _user("third ask")]
    ri.resolve([], _req(long_history[:1], SESSION_A), "c")
    ri.resolve([], _req(long_history[:3], SESSION_A), "c")
    c = ri.resolve([], _req(long_history, SESSION_A), "c")
    assert c.turn_seq == 3
    compacted = [_user("<system-reminder>summary of earlier work</system-reminder>Continue."),
                 {"role": "assistant", "content": "ok"}, _user("next ask after compact")]
    after = ri.resolve([], _req(compacted, SESSION_A), "c")
    assert (after.turn_seq, after.new_turn) == (4, True)
    retry = ri.resolve([], _req(compacted, SESSION_A), "c")
    assert (retry.turn_seq, retry.new_turn) == (4, False)


def test_first_request_mid_turn_is_placed_at_the_history_prompt_count():
    # A session first seen mid-turn (e.g. after a proxy restart) takes its turn from the history: one prompt.
    c = RunIdentity().resolve([], _req([_user("x"), _task("t", "p"), _result("t")], SESSION_A), "c")
    assert c.turn_seq == 1 and not c.new_turn


def test_is_user_text():
    assert is_user_text(_user("hi")) and not is_user_text(_result("t"))
    assert not is_user_text({"role": "user", "content": [{"type": "text", "text": "<system-reminder>x</system-reminder>"}]})
    assert not is_user_text({"role": "assistant", "content": "hi"}) and not is_user_text(None)


def test_subagent_linked_from_parent_history():
    ri = RunIdentity()
    ri.resolve([], _req([_user("plan it")], SESSION_A), "parent")
    ri.resolve([], _req([_user("plan it"), _task("toolu_1", "Investigate X")], SESSION_A), "parent")
    sub = ri.resolve([], _req([_user("Investigate X")], SESSION_A), "sub")
    assert sub.run_id == child_run_id(SESSION_A, "toolu_1")
    assert (sub.parent_run_id, sub.tool_use_id, sub.turn_seq) == (SESSION_A, "toolu_1", 1)
    assert sub.new_turn and sub.first_request and sub.title == "Investigate X"
    again = ri.resolve([], _req([_user("Investigate X"), {"role": "assistant", "content": "a"}, _user("b")],
                                SESSION_A), "sub")
    assert again.run_id == sub.run_id and not again.new_turn and again.turn_seq == 1


def test_subagent_linked_from_streamed_spawn_with_reminders():
    ri = RunIdentity()
    parent = ri.resolve([], _req([_user("plan it")], SESSION_A), "parent")
    ri.note_spawns(parent.run_id, [{"type": "tool_use", "id": "toolu_9", "name": "Agent",
                                     "input": {"prompt": "<system-reminder>ctx</system-reminder>Review the report"}}])
    first = {"role": "user", "content": [{"type": "text", "text": "<system-reminder>CLAUDE.md</system-reminder>"},
                                         {"type": "text", "text": "Review the report"}]}
    sub = ri.resolve([], _req([first], SESSION_A), "sub")
    assert sub.run_id == child_run_id(SESSION_A, "toolu_9") and sub.parent_run_id == SESSION_A


def test_unmatched_subagent_stays_in_session_and_without_session_is_its_own_run():
    ri = RunIdentity()
    assert ri.resolve([], _req([_user("orphan prompt")], SESSION_A), "o").run_id == SESSION_A
    assert ri.resolve([], _req([_user("orphan prompt")]), "o2").run_id == fallback_run_id("o2")


def test_count_false_links_without_counting():
    ri = RunIdentity()
    peek = ri.resolve([], _req([_user("hi")], SESSION_A), "c", count=False)
    assert peek.run_id == SESSION_A and not peek.counted and peek.turn_seq == 0 and not peek.first_request
    real = ri.resolve([], _req([_user("hi")], SESSION_A), "c")
    assert real.counted and real.first_request and real.new_turn and real.turn_seq == 1


def test_note_spawns_ignores_bad_blocks():
    ri = RunIdentity()
    ri.note_spawns(SESSION_A, [None, {"type": "tool_use"}, {"type": "tool_use", "id": "t", "name": "Task", "input": "x"},
                               {"type": "tool_use", "id": "t2", "name": "Task", "input": {"prompt": "  "}},
                               {"type": "tool_use", "id": "t3", "name": "Bash", "input": {"prompt": "p"}}])
    ri.note_spawns(SESSION_A, None)
    assert ri.resolve([], _req([_user("p")], SESSION_A), "x").run_id == SESSION_A


def test_state_is_bounded():
    ri = RunIdentity(max_tracked=3)
    for i in range(50):
        ri.resolve([], _req([_user(f"m{i}")]), f"c{i}")
        ri.note_spawns(fallback_run_id(f"c{i}"), [_task(f"t{i}", f"p{i}")["content"][0]])
    # Bounded: the earliest conversations were forgotten (their runs start over), the latest are still known.
    assert ri.resolve([], _req([_user("m49")]), "c49").first_request is False
    assert ri.resolve([], _req([_user("m0")]), "c0").first_request is True


def test_prompt_key_ignores_reminders_and_whitespace():
    assert prompt_key("<system-reminder>a</system-reminder>\n Do X ") == prompt_key("Do X")


def test_concurrent_sessions_with_the_same_spawn_prompt_link_to_their_own_session():
    ri = RunIdentity()
    for s, tid in ((SESSION_A, "toolu_a"), (SESSION_B, "toolu_b")):
        ri.resolve([], _req([_user("plan it"), _task(tid, "Review it")], s), "parent")
    sub_b = ri.resolve([], _req([_user("Review it")], SESSION_B), "sub")
    sub_a = ri.resolve([], _req([_user("Review it")], SESSION_A), "sub")
    assert (sub_b.run_id, sub_b.parent_run_id) == (child_run_id(SESSION_B, "toolu_b"), SESSION_B)
    assert (sub_a.run_id, sub_a.parent_run_id) == (child_run_id(SESSION_A, "toolu_a"), SESSION_A)


def test_no_session_request_never_links_to_a_session_spawn():
    ri = RunIdentity()
    ri.resolve([], _req([_user("plan it"), _task("toolu_s", "Review it")], SESSION_A), "parent")
    orphan = ri.resolve([], _req([_user("Review it")]), "other")
    assert orphan.run_id == fallback_run_id("other") and orphan.parent_run_id is None
    # The session's own subagent still finds its spawn afterwards.
    sub = ri.resolve([], _req([_user("Review it")], SESSION_A), "sub")
    assert sub.run_id == child_run_id(SESSION_A, "toolu_s")


def test_no_session_subagent_links_among_no_session_roots():
    ri = RunIdentity()
    parent = ri.resolve([], _req([_user("plan it"), _task("toolu_n", "Review it")]), "p")
    sub = ri.resolve([], _req([_user("Review it")]), "s")
    assert (sub.run_id, sub.parent_run_id) == (child_run_id(parent.run_id, "toolu_n"), parent.run_id)
    assert ri.resolve([], _req([_user("Review it")], SESSION_A), "s2").run_id == SESSION_A


def test_strip_reminders_is_linear_on_unclosed_tags():
    import time
    from context_compiler.runs import strip_reminders
    assert strip_reminders("a<system-reminder>x</system-reminder>b<system-reminder>y") == "ab<system-reminder>y"
    assert strip_reminders("<system-reminder>a<system-reminder>b</system-reminder>c") == "c"
    blob = "<system-reminder>" * (1_000_000 // len("<system-reminder>"))
    t0 = time.perf_counter()
    assert strip_reminders(blob) == blob
    ri = RunIdentity()
    ri.resolve([], _req([_user(blob)], SESSION_A), "big")
    ri.note_spawns(SESSION_A, [_task("toolu_big", blob)["content"][0]])
    assert time.perf_counter() - t0 < 1.0


def test_title_is_redacted_before_truncation():
    key = "AKIA" "ABCDEFGHIJKLMNOP"
    c = RunIdentity().resolve([], _req([_user("x" * 395 + " " + key)], SESSION_A), "c")
    assert c.new_turn and len(c.title) <= 400 and "AKIA" not in c.title


def test_spawn_queues_and_tool_use_ids_are_capped():
    ri = RunIdentity()
    ri.note_spawns(SESSION_A, [_task(f"toolu_{i}", "same prompt")["content"][0] for i in range(100)])
    # Only the newest 32 spawns of the same prompt are kept (oldest dropped first).
    kids = [ri.resolve([], _req([_user("same prompt")], SESSION_A), f"k{i}").run_id for i in range(33)]
    assert kids[0] == child_run_id(SESSION_A, "toolu_68") and kids[31] == child_run_id(SESSION_A, "toolu_99")
    assert kids[32] == SESSION_A  # the queue is empty: no more links
    ri2 = RunIdentity()
    ri2.note_spawns(SESSION_A, [_task("t" * 129, "long id")["content"][0]])
    assert ri2.resolve([], _req([_user("long id")], SESSION_A), "x").run_id == SESSION_A  # over-long id: not linked


def test_bytes_session_header_is_decoded():
    assert session_id_from_request([(b"X-Claude-Code-Session-Id", SESSION_B.encode())], {}) == SESSION_B


def test_first_request_per_model_is_tracked_per_run():
    """A side call on another model first, then the main model's first call: both are cold starts."""
    ri = RunIdentity()
    side = {"model": "claude-haiku-4-5", "messages": [_user("title please")], "metadata": _md(SESSION_A)}
    peek = ri.resolve([], _req([_user("hi")], SESSION_A), "c", count=False)
    assert not peek.first_for_model  # count_tokens neither is nor uses up a cold start
    assert ri.resolve([], side, "side").first_for_model
    main = ri.resolve([], _req([_user("hi")], SESSION_A), "c")
    assert main.run_id == SESSION_A and main.first_for_model and not main.first_request
    assert not ri.resolve([], _req([_user("hi"), {"role": "assistant", "content": "x"}, _user("more")],
                                   SESSION_A), "c").first_for_model
    assert not ri.resolve([], side, "side").first_for_model
    other = ri.resolve([], _req([_user("hi")], SESSION_B), "c")
    assert other.first_for_model  # per run


def test_note_spawns_registers_a_resent_tool_use_id_once():
    ri = RunIdentity()
    blocks = [_task("toolu_1", "investigate X")["content"][0], _task("toolu_2", "investigate Y")["content"][0]]
    ri.note_spawns(SESSION_A, blocks)
    ri.note_spawns(SESSION_A, blocks)  # history resends every spawn on every request
    child = ri.resolve([], _req([_user("investigate Y")], SESSION_A), "y")
    assert child.run_id == child_run_id(SESSION_A, "toolu_2")
    again = ri.resolve([], _req([_user("investigate Y")], SESSION_A), "y2")
    assert again.run_id == SESSION_A  # the resend did not queue a second spawn


# --- Claude Code 2.1.x: `messages` ends with a role "system" message (shape captured live) ---

def _cc21_user(prompt):
    return {"role": "user", "content": [
        {"type": "text", "text": "<system-reminder>skills</system-reminder>"},
        {"type": "text", "text": "<system-reminder>CLAUDE.md</system-reminder>"},
        {"type": "text", "text": "<system-reminder>context</system-reminder>"},
        {"type": "text", "text": prompt}]}


_CC21_SYSTEM = {"role": "system", "content": [{"type": "text", "text": "x" * 2000,
                                               "cache_control": {"type": "ephemeral"}}]}


def test_trailing_system_message_still_starts_a_turn_with_a_title():
    ri = RunIdentity()
    c1 = ri.resolve([], _req([_cc21_user("fix the test"), _CC21_SYSTEM], SESSION_A), "c")
    assert (c1.turn_seq, c1.new_turn, c1.title) == (1, True, "fix the test")
    retry = ri.resolve([], _req([_cc21_user("fix the test"), _CC21_SYSTEM], SESSION_A), "c")
    assert (retry.turn_seq, retry.new_turn, retry.title) == (1, False, "")
    mid = [_cc21_user("fix the test"), _task("toolu_x", "look"), _result("toolu_x"), _CC21_SYSTEM]
    c2 = ri.resolve([], _req(mid, SESSION_A), "c")
    assert (c2.turn_seq, c2.new_turn) == (1, False)
    side = ri.resolve([], _req([_cc21_user("title for: fix"), _CC21_SYSTEM], SESSION_A, tools=False), "side")
    assert (side.run_id, side.turn_seq, side.new_turn) == (SESSION_A, 1, False)
    nxt = mid + [{"role": "assistant", "content": "done"}, _cc21_user("now ship it"), _CC21_SYSTEM]
    c3 = ri.resolve([], _req(nxt, SESSION_A), "c")
    assert (c3.turn_seq, c3.new_turn, c3.title) == (2, True, "")


def test_trailing_non_chat_roles_are_skipped():
    ri = RunIdentity()
    msgs = [_user("deploy it"), {"role": "system", "content": "s"}, {"role": "developer", "content": "d"}]
    c = ri.resolve([], _req(msgs, SESSION_A), "c")
    assert (c.turn_seq, c.new_turn, c.title) == (1, True, "deploy it")
    only_system = RunIdentity().resolve([], _req([{"role": "system", "content": "s"}], SESSION_B), "c")
    assert (only_system.turn_seq, only_system.new_turn, only_system.title) == (0, False, "")
    prefill = RunIdentity().resolve([], _req([_user("q"), {"role": "assistant", "content": "a"}, _CC21_SYSTEM],
                                             SESSION_B), "c")
    # Seen first with one earlier prompt in its history: placed at that count, but no new turn starts here.
    assert (prefill.turn_seq, prefill.new_turn) == (1, False)


def test_subagent_with_trailing_system_message_carries_the_parent_turn():
    ri = RunIdentity()
    ri.resolve([], _req([_cc21_user("plan it"), _CC21_SYSTEM], SESSION_A), "parent")
    ri.resolve([], _req([_cc21_user("plan it"), _task("toolu_1", "Investigate X"), _CC21_SYSTEM], SESSION_A),
               "parent")
    sub = ri.resolve([], _req([_cc21_user("Investigate X"), _CC21_SYSTEM], SESSION_A), "sub")
    assert sub.run_id == child_run_id(SESSION_A, "toolu_1")
    assert (sub.parent_run_id, sub.turn_seq, sub.new_turn, sub.title) == (SESSION_A, 1, True, "Investigate X")
    turn2 = [_cc21_user("plan it"), _task("toolu_1", "Investigate X"), _result("toolu_1"),
             {"role": "assistant", "content": "ok"}, _cc21_user("second")]
    assert ri.resolve([], _req(turn2 + [_CC21_SYSTEM], SESSION_A), "parent").turn_seq == 2
    ri.resolve([], _req(turn2 + [_task("toolu_2", "Investigate Y"), _CC21_SYSTEM], SESSION_A), "parent")
    sub2 = ri.resolve([], _req([_cc21_user("Investigate Y"), _CC21_SYSTEM], SESSION_A), "sub2")
    assert (sub2.parent_run_id, sub2.turn_seq) == (SESSION_A, 2)
    more = ri.resolve([], _req([_cc21_user("Investigate Y"), _task("toolu_9", "z"), _result("toolu_9"),
                                _CC21_SYSTEM], SESSION_A), "sub2")
    assert (more.run_id, more.turn_seq, more.new_turn) == (sub2.run_id, 2, False)


def test_a_resent_turn_prompt_is_flagged_as_a_retry():
    ri = RunIdentity()
    m1 = [_user("fix the test")]
    first = ri.resolve([], _req(m1, SESSION_A), "c")
    assert first.new_turn and not first.retry
    mid = ri.resolve([], _req(m1 + [_task("toolu_r", "look"), _result("toolu_r")], SESSION_A), "c")
    assert not mid.retry  # tool_result requests are never retries
    again = ri.resolve([], _req(m1, SESSION_A), "c")
    assert again.retry and not again.new_turn and again.turn_seq == 1
    peek = ri.resolve([], _req(m1, SESSION_A), "c", count=False)
    assert not peek.retry  # count_tokens is not a retry
    no_tools = ri.resolve([], _req(m1, SESSION_A, tools=False), "c")
    assert not no_tools.retry
    nxt = ri.resolve([], _req(m1 + [{"role": "assistant", "content": "ok"}, _user("next")], SESSION_A), "c")
    assert nxt.new_turn and not nxt.retry


def _reply(text):
    return {"role": "assistant", "content": [{"type": "text", "text": text}]}


def test_the_same_text_typed_again_after_a_reply_is_a_new_turn_not_a_retry():
    """Claude Code 2.1 shape: the user answers "ok" twice in a row, each after an assistant reply. Only
    the same request sent again (no reply in between, same message count) is a retry."""
    ri = RunIdentity()
    t1 = [_cc21_user("fix the test")]
    assert ri.resolve([], _req(t1 + [_CC21_SYSTEM], SESSION_A), "c").turn_seq == 1
    t2 = t1 + [_reply("Fixed. Ship it?"), _cc21_user("ok")]
    c2 = ri.resolve([], _req(t2 + [_CC21_SYSTEM], SESSION_A), "c")
    assert (c2.turn_seq, c2.new_turn, c2.retry) == (2, True, False)
    t3 = t2 + [_reply("Shipped. Tag it too?"), _cc21_user("ok")]
    c3 = ri.resolve([], _req(t3 + [_CC21_SYSTEM], SESSION_A), "c")
    assert (c3.turn_seq, c3.new_turn, c3.retry) == (3, True, False)
    again = ri.resolve([], _req(t3 + [_CC21_SYSTEM], SESSION_A), "c")  # Claude Code retrying the request
    assert (again.turn_seq, again.new_turn, again.retry) == (3, False, True)
    mid = t3 + [_task("toolu_t", "tag"), _result("toolu_t")]
    assert not ri.resolve([], _req(mid + [_CC21_SYSTEM], SESSION_A), "c").retry
    t4 = mid + [_reply("Tagged."), _cc21_user("ok")]
    c4 = ri.resolve([], _req(t4 + [_CC21_SYSTEM], SESSION_A), "c")
    assert (c4.turn_seq, c4.new_turn, c4.retry) == (4, True, False)


def test_same_prompt_after_compact_starts_a_turn_and_its_resend_is_a_retry():
    ri = RunIdentity()
    long = [_user("a"), _reply("1"), _user("b"), _reply("2"), _user("go on")]
    assert ri.resolve([], _req(long, SESSION_A), "c").turn_seq == 3  # first seen: placed at its 3 prompts
    compacted = [_user("<system-reminder>summary</system-reminder>Continue."), _reply("ok"), _user("go on")]
    c = ri.resolve([], _req(compacted, SESSION_A), "c")
    assert (c.turn_seq, c.new_turn, c.retry) == (4, True, False)  # shorter history: not the same request
    again = ri.resolve([], _req(compacted, SESSION_A), "c")
    assert (again.turn_seq, again.new_turn, again.retry) == (4, False, True)


def test_subagent_requests_are_never_retries():
    ri = RunIdentity()
    ri.resolve([], _req([_user("go"), _task("toolu_s", "Investigate X")], SESSION_A), "c")
    sub = ri.resolve([], _req([_user("Investigate X")], SESSION_A), "sub")
    again = ri.resolve([], _req([_user("Investigate X")], SESSION_A), "sub")
    assert sub.parent_run_id == SESSION_A and not sub.retry and not again.retry


def _spawn(tid, prompt, **inp):
    return {"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": "Task",
                                              "input": {"prompt": prompt, **inp}}]}


def test_subagent_carries_the_task_description_and_type():
    ri = RunIdentity()
    root = ri.resolve([], _req([_user("plan it")], SESSION_A), "parent")
    assert (root.agent_name, root.agent_type) == ("", "")
    ri.resolve([], _req([_user("plan it"), _task("toolu_1", "Investigate X")], SESSION_A), "parent")
    sub = ri.resolve([], _req([_user("Investigate X")], SESSION_A), "sub")
    assert (sub.agent_name, sub.agent_type) == ("d", "general-purpose")
    again = ri.resolve([], _req([_user("Investigate X"), {"role": "assistant", "content": "a"}, _user("b")],
                                SESSION_A), "sub")
    assert (again.agent_name, again.agent_type) == ("d", "general-purpose")


def test_streamed_spawn_carries_its_description():
    ri = RunIdentity()
    parent = ri.resolve([], _req([_user("plan it")], SESSION_A), "parent")
    ri.note_spawns(parent.run_id, [{"type": "tool_use", "id": "toolu_9", "name": "Agent",
                                     "input": {"prompt": "Review the report", "description": "  Review   report ",
                                               "subagent_type": "code-reviewer"}}])
    sub = ri.resolve([], _req([_user("Review the report")], SESSION_A), "sub")
    assert (sub.agent_name, sub.agent_type) == ("Review report", "code-reviewer")


def test_agent_name_is_redacted_clipped_and_missing_values_are_empty():
    ri = RunIdentity()
    ri.resolve([], _req([_user("plan it")], SESSION_A), "parent")
    secret = "AKIA" "ABCDEFGHIJKLMNOP"
    ri.resolve([], _req([_user("plan it"), _spawn("toolu_a", "P one", description="use " + secret + " " + "x" * 300,
                                                   subagent_type="t" * 100),
                         _spawn("toolu_b", "P two", description=42, subagent_type=None)], SESSION_A), "parent")
    a = ri.resolve([], _req([_user("P one")], SESSION_A), "a")
    b = ri.resolve([], _req([_user("P two")], SESSION_A), "b")
    assert secret not in a.agent_name and len(a.agent_name) <= 200 and a.agent_name.startswith("use ")
    assert len(a.agent_type) == 64
    assert (b.agent_name, b.agent_type) == ("", "")


def test_agent_label_caps_long_descriptions_before_redaction():
    # The 800-char redaction window itself is pinned in crates/cc-runs (text.rs); here only the behaviour.
    name, _ = runs.agent_label({"description": "x" * 5_000_000})
    assert len(name) == 200
    secret = "AKIA" "ABCDEFGHIJKLMNOP"
    name, _ = runs.agent_label({"description": "x" * 190 + " " + secret})
    assert "AKIA" not in name and len(name) <= 200


def test_workspace_scopes_the_run_and_ws_default_keeps_the_id():
    ri = RunIdentity()
    data = _req([_user("hi")], SESSION_A)
    plain = ri.resolve([], data, "c")
    assert plain.run_id == SESSION_A
    assert ri.resolve([], data, "c", workspace="ws_default").run_id == SESSION_A
    a = ri.resolve([], data, "c", workspace="ws_a")
    b = ri.resolve([], data, "c", workspace="ws_b")
    assert a.run_id == str(uuid.uuid5(runs.RUN_NAMESPACE, f"workspace:ws_a:session:{SESSION_A}"))
    assert a.run_id != b.run_id
    assert a.session_id == b.session_id == SESSION_A
