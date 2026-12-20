"""The Rust run tracker (through the context_compiler.runs wrappers) reproduces the golden vectors recorded from
the old Python implementation, and the binding handles odd Python inputs without raising."""
import dataclasses
import json
from pathlib import Path

import pytest

from context_compiler import _core, runs
from context_compiler.runs import RunIdentity

VECTORS = json.loads((Path(__file__).resolve().parent / "fixtures" / "run_identity_vectors.json")
                     .read_text(encoding="utf-8"))
SESSION_A = "3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c01"
TOOLS = [{"name": "Bash", "input_schema": {"type": "object"}}]


def _call(fn, a):
    if fn == "strip_reminders":
        return runs.strip_reminders(a["text"])
    if fn == "message_texts":
        return runs.message_texts(a["msg"])
    if fn == "is_user_text":
        return runs.is_user_text(a["msg"])
    if fn == "chat_length":
        return runs.chat_length(a["messages"])
    if fn == "last_chat_message":
        ml = a["messages"]
        last = runs.last_chat_message(ml)
        if not isinstance(ml, list) or last is None:
            return None
        return max(i for i, m in enumerate(ml) if m is last)
    if fn == "prompt_key":
        return runs.prompt_key(a["text"])
    if fn == "canonical_uuid":
        return runs.canonical_uuid(a["value"])
    if fn == "session_id_from_request":
        return runs.session_id_from_request([tuple(h) for h in a["headers"]], a["data"])
    if fn == "fallback_run_id":
        return runs.fallback_run_id(a["conv_key"])
    if fn == "child_run_id":
        return runs.child_run_id(a["parent_run_id"], a["tool_use_id"])
    if fn == "title_of":
        return runs.title_of(a["msg"])
    if fn == "agent_label":
        return list(runs.agent_label(a["inp"]))
    if fn == "redact_secrets":
        return runs.redact_secrets(a["text"])
    if fn == "conv_key":
        return runs.conversation_key(a["messages"])
    raise AssertionError(f"unknown helper {fn}")


def test_every_helper_vector():
    bad = []
    for v in VECTORS["helpers"]:
        got = _call(v["fn"], v["args"])
        if got != v["out"]:
            bad.append((v["fn"], v["args"], v["out"], got))
    assert not bad, f"{len(bad)} mismatches, first: {bad[0]}"


@pytest.mark.parametrize("sc", VECTORS["scenarios"], ids=lambda s: s["name"])
def test_every_scenario(sc):
    ri = RunIdentity(max_tracked=sc["max_tracked"])
    for i, st in enumerate(sc["steps"]):
        if st["op"] == "note_spawns":
            ri.note_spawns(st["run_id"], st["blocks"])
        else:
            ctx = ri.resolve([tuple(h) for h in st["headers"]], st["data"], st["conv_key"], count=st["count"])
            got = dataclasses.asdict(ctx)
            # Fields added after the recording (human_turn, human_turns, agent_turns) are checked by
            # test_human_turn.py and the cc-runs tracker tests.
            assert {k: got[k] for k in st["expect"]} == st["expect"], f"{sc['name']} step {i}"


# ---------------------------------------------------------------- binding edge cases

def _req(messages, **kw):
    d = {"model": "m", "tools": TOOLS, "messages": messages, "metadata": {"user_id": "u_session_" + SESSION_A}}
    d.update(kw)
    return d


def _user(t):
    return {"role": "user", "content": t}


def test_bytes_headers_are_latin1_text():
    sid = SESSION_A.upper().encode()
    assert runs.session_id_from_request([(b"X-Claude-Code-Session-Id", sid)], {}) == SESSION_A
    assert runs.session_id_from_request([(b"X-Claude-Code-Session-Id", bytearray(sid))], {}) == SESSION_A
    assert runs.canonical_uuid(b" " + sid + b" ") == SESSION_A
    ctx = RunIdentity().resolve([(b"x-claude-code-session-id", SESSION_A.encode())], {"messages": [_user("a")]}, "c")
    assert ctx.run_id == SESSION_A and ctx.session_id == SESSION_A
    # Malformed header collections never raise: no session.
    assert runs.session_id_from_request(5, {}) is None
    assert runs.session_id_from_request([("only-one",)], {}) is None


def test_conversation_key_bool_before_int_and_number_forms():
    def key(content):
        return runs.conversation_key([{"role": "user", "content": content}])

    assert key([True, 1]) != key([1, 1])  # True is not 1
    assert key(True) == key(True) and key(True) != key(1)
    import hashlib
    for content in [True, 1, [True, False, None, 0, 1.5, "x"], {"k": [1, {"b": 2, "a": True}]}]:
        want = hashlib.sha256(json.dumps(content, sort_keys=True, default=str).encode()).hexdigest()[:16]
        assert key(content) == want


def test_dict_key_coercion_and_tuples_follow_json_dumps():
    def key(content):
        return runs.conversation_key([{"role": "user", "content": content}])

    assert key({True: 1, None: 2, 3: 4, 1.5: 5}) == key({"true": 1, "null": 2, "3": 4, "1.5": 5})
    assert key((1, 2, (3, 4))) == key([1, 2, [3, 4]])


def test_huge_int_and_odd_objects_do_not_raise():
    huge = 10 ** 30
    k = runs.conversation_key([{"role": "user", "content": [huge, float("nan"), float("inf"), object(), {1, 2}]}])
    assert len(k) == 16
    ctx = RunIdentity().resolve([], _req([{"role": "user", "content": [huge, {"type": "text", "text": "x"}]}]), "c")
    assert ctx.turn_seq == 1


def test_lone_surrogates_do_not_raise():
    bad = "x\ud800y"
    assert runs.strip_reminders(bad) == "x�y"
    assert runs.prompt_key(bad) == runs.prompt_key("x�y")
    msg = _user(bad)
    assert runs.message_texts(msg) == ["x�y"] and runs.is_user_text(msg)
    assert runs.title_of(msg) == "x�y"
    assert len(runs.conversation_key([msg])) == 16
    ri = RunIdentity()
    ctx = ri.resolve([], _req([msg]), "c")
    assert ctx.new_turn and ctx.title == "x�y"
    ri.note_spawns(ctx.run_id, [{"type": "tool_use", "id": "t\ud800", "name": "Task", "input": {"prompt": bad}}])


@pytest.mark.parametrize("data", [None, [], "x", 5, {"messages": "x"}, {"messages": None}, {"messages": [None, 3, "x"]},
                                  {"metadata": "m", "tools": 3}])
def test_non_dict_data_resolves(data):
    ctx = RunIdentity().resolve([], data, "c")
    assert ctx.run_id == runs.fallback_run_id("c") and ctx.session_id == "" and ctx.turn_seq == 0


@pytest.mark.parametrize("result, turn", [(RuntimeError("boom"), 2), ("7", 2), (True, 2), (None, 2), (7.0, 2),
                                          (-4, 2), (10 ** 9, 2), (12, 13)])
def test_turn_seed_failures_behave_as_no_seed(result, turn):
    def seed(rid):
        if isinstance(result, Exception):
            raise result
        return result

    ri = RunIdentity(turn_seed=seed)
    m = [_user("hi"), {"role": "assistant", "content": "x"}, _user("more")]
    assert ri.resolve([], _req(m), "c").turn_seq == turn  # two prompts in the history; 12 -> stored + 1


def test_is_main_override():
    m = [_user("one")]
    ri = RunIdentity()
    c = ri.resolve([], _req(m, tools=[]), "c")  # no tools: not a main request, no turn
    assert c.turn_seq == 0 and not c.new_turn
    c = RunIdentity().resolve([], _req(m, tools=[]), "c", is_main=True)
    assert c.turn_seq == 1 and c.new_turn
    c = RunIdentity().resolve([], _req(m), "c", is_main=False)
    assert c.turn_seq == 0 and not c.new_turn


def test_conversation_key_helper_matches_the_tracker_key():
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "proxy"))
    from cc_runs import RunTracker
    msgs = [_user("hello"), {"role": "assistant", "content": "x"}]
    assert RunTracker._conv_key(msgs) == runs.conversation_key(msgs)


def test_child_run_id_rejects_a_non_uuid_parent():
    with pytest.raises(ValueError):
        runs.child_run_id("not-a-uuid", "t1")


def test_core_module_is_the_worktree_build():
    assert hasattr(_core, "RunIdentity") and hasattr(_core, "runs_conversation_key")
