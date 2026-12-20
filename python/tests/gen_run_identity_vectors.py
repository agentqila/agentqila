"""Golden vectors of the run tracker (context_compiler.runs).

The committed vectors (and the perf baseline) record the behaviour of the Python run tracker at commit ee548d9b,
before the logic moved to Rust (crates/cc-runs). The Rust crate must reproduce them byte for byte. Now that
``runs`` is Rust-backed, regenerating would record Rust's own output and turn the parity check into a tautology,
so this script refuses to write either file unless ``runs`` is the Python implementation (it has ``_RunState``)
or ``--force-rust`` is given. ``collect()`` stays importable: test_run_identity_vectors.py compares it in memory
with the committed file (a parity check of the Rust-backed module; it never writes).

    cd python && python tests/gen_run_identity_vectors.py          # writes fixtures/run_identity_vectors.json
    cd python && python tests/gen_run_identity_vectors.py --perf   # writes fixtures/run_identity_perf_baseline.json

The vectors file is deterministic (sorted keys, no timestamps). The perf file holds timings, so it is
only written on request.
"""
from __future__ import annotations

import dataclasses
import json
import platform
import random
import statistics
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PY = _HERE.parent
_ROOT = _PY.parent
for p in (str(_PY), str(_ROOT / "proxy")):
    if p not in sys.path:
        sys.path.insert(0, p)

from context_compiler import runs  # noqa: E402
from context_compiler.runs import RunIdentity  # noqa: E402
from cc_runs import RunTracker  # noqa: E402

FIXTURES = _HERE / "fixtures"
VECTORS_PATH = FIXTURES / "run_identity_vectors.json"
PERF_PATH = FIXTURES / "run_identity_perf_baseline.json"

SESSION_A = "3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c01"
SESSION_B = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
ACCOUNT = "0e6f3a2b-1c4d-4e5f-8a9b-0c1d2e3f4a5b"
USER_HASH = "ab" * 32
TOOLS = [{"name": "Bash", "input_schema": {"type": "object"}}]

# Fake credentials, split so no contiguous secret-looking literal sits in this source file.
K_ANTHROPIC = "sk-" "ant-api03-" + "x" * 40
K_OPENAI = "sk-" + "A1b2C3d4" * 5
K_OPENAI_PROJ = "sk-" "proj-" + "Zy9Xw8Vu" * 5
K_AWS = "AK" "IA" + "ABCDEFGHIJKLMNOP"
K_GITHUB = "gh" "p_" + "a1B2c3D4e5" * 4
K_GITHUB_S = "gh" "s_" + "Q" * 36
BEARER = "Bear" "er " + "tok" "en123.abc-def"


# ---------------------------------------------------------------- request builders (like test_runs_identity.py)

def _md(session):
    return {"user_id": f"user_{USER_HASH}_account_{ACCOUNT}_session_{session}"}


def _req(messages, session=None, tools=True, model="claude-opus-5-5"):
    d = {"model": model, "messages": messages}
    if tools:
        d["tools"] = TOOLS
    if session:
        d["metadata"] = _md(session)
    return d


def _user(text):
    return {"role": "user", "content": text}


def _asst(text):
    return {"role": "assistant", "content": [{"type": "text", "text": text}]}


def _task(tid, prompt, desc="d", kind="general-purpose"):
    return {"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": "Task",
                                              "input": {"prompt": prompt, "description": desc,
                                                        "subagent_type": kind}}]}


def _result(tid, text="ok"):
    return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": text}]}


def _cc21_user(prompt):
    return {"role": "user", "content": [
        {"type": "text", "text": "<system-reminder>skills</system-reminder>"},
        {"type": "text", "text": "<system-reminder>CLAUDE.md</system-reminder>"},
        {"type": "text", "text": "<system-reminder>context</system-reminder>"},
        {"type": "text", "text": prompt}]}


CC21_SYSTEM = {"role": "system", "content": [{"type": "text", "text": "x" * 2000,
                                              "cache_control": {"type": "ephemeral"}}]}


def _ck(messages):
    return RunTracker._conv_key(messages)


# ---------------------------------------------------------------- helper vectors

def _helpers() -> list:
    out: list = []

    def add(fn, args, value):
        out.append({"fn": fn, "args": args, "out": value})

    # strip_reminders
    for t in [
        "", "   ", "plain", "  padded  ", "<system-reminder>r</system-reminder>",
        "<system-reminder>r</system-reminder>keep", "a<system-reminder>x</system-reminder>b",
        "a<system-reminder>x</system-reminder>b<system-reminder>y</system-reminder>c",
        "a<system-reminder>x</system-reminder>b<system-reminder>y",
        "<system-reminder>a<system-reminder>b</system-reminder>c",
        "</system-reminder>stray close", "<system-reminder>unclosed", "x" "<system-reminder>",
        "ünïcödé <system-reminder>çontext</system-reminder> 日本語 \U0001F600 end",
        "\n\t <system-reminder>m\nulti\nline</system-reminder> \n text \n",
        "<SYSTEM-REMINDER>upper</SYSTEM-REMINDER>kept",
        "<system-reminder></system-reminder>", "<system-reminder>a</system-reminder><system-reminder>b</system-reminder>",
    ]:
        add("strip_reminders", {"text": t}, runs.strip_reminders(t))
    for t in [None, 5, ["a"], {"a": 1}, True]:
        add("strip_reminders", {"text": t}, runs.strip_reminders(t))

    # message_texts
    msgs = [
        None, "x", [], {}, {"role": "user"}, {"role": "user", "content": None},
        {"role": "user", "content": ""}, {"role": "user", "content": "   "},
        {"role": "user", "content": "hello"},
        {"role": "user", "content": "<system-reminder>only</system-reminder>"},
        {"role": "user", "content": "<system-reminder>open"},
        {"role": "user", "content": "pre <system-reminder>r</system-reminder> post"},
        {"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": " b "}]},
        {"role": "user", "content": [{"type": "text", "text": "<system-reminder>r</system-reminder>"},
                                     {"type": "text", "text": "real"}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"},
                                     {"type": "text", "text": "after result"}]},
        {"role": "user", "content": [{"type": "image", "source": {}}, {"type": "text", "text": 5},
                                     {"type": "text"}, "str", None, {"type": "text", "text": "ok"}]},
        {"role": "user", "content": [{"type": "text", "text": "日本語 \U0001F600 ünï"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "reply"}]},
        {"role": "user", "content": 42},
    ]
    for m in msgs:
        add("message_texts", {"msg": m}, runs.message_texts(m))

    # is_user_text
    for m in msgs + [
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]},
        {"role": "system", "content": "s"},
        {"role": "user", "content": [{"type": "text", "text": "<system-reminder>x</system-reminder>"}]},
        _cc21_user("fix the test"),
    ]:
        add("is_user_text", {"msg": m}, runs.is_user_text(m))

    # chat_length and last_chat_message (index)
    lists = [
        None, "x", {}, [], [None, 3, "x"],
        [_user("a")], [_user("a"), _asst("b")], [_user("a"), CC21_SYSTEM],
        [_user("a"), {"role": "system", "content": "s"}, {"role": "developer", "content": "d"}],
        [CC21_SYSTEM], [_user("a"), _asst("b"), _user("c"), CC21_SYSTEM],
        [{"role": "tool", "content": "x"}, {"content": "norole"}],
        [_user("a"), {"role": 5}, {"role": None}],
    ]
    for ml in lists:
        add("chat_length", {"messages": ml}, runs.chat_length(ml))
        last = runs.last_chat_message(ml)
        idx = None
        if isinstance(ml, list) and last is not None:
            idx = max(i for i, m in enumerate(ml) if m is last)
        add("last_chat_message", {"messages": ml}, idx)

    # prompt_key
    for t in ["", "hello", "  hello \n", "<system-reminder>r</system-reminder>hello", "hello <system-reminder>open",
              "日本語 \U0001F600", "ünï", "a" * 5000, "line1\nline2", "\ud800 lone"[:0] + "x"]:
        add("prompt_key", {"text": t}, runs.prompt_key(t))

    # canonical_uuid
    for v in [SESSION_A, SESSION_A.upper(), "  " + SESSION_A + "  ", "", "nope", SESSION_A + "x", "x" + SESSION_A,
              SESSION_A.replace("-", ""), None, 5, ["a"], SESSION_A[:-1], "3F2A9C4E-1B7D-4E8A-9C0F-5D6E7A8B9C01",
              "gggggggg-1b7d-4e8a-9c0f-5d6e7a8b9c01", SESSION_A + "\n"]:
        add("canonical_uuid", {"value": v}, runs.canonical_uuid(v))

    # session_id_from_request: headers are [name, value] string pairs
    uid_json = lambda sid: json.dumps({"device_id": USER_HASH, "account_uuid": ACCOUNT, "session_id": sid})  # noqa: E731
    cases = [
        ([], None), ([], []), ([], {}), ([], {"metadata": None}), ([], {"metadata": []}),
        ([], {"metadata": _md(SESSION_A)}),
        ([], {"metadata": {"user_id": uid_json(SESSION_A.upper())}}),
        ([], {"metadata": {"user_id": '{"device_id":"' + USER_HASH + '","account_uuid":"' + ACCOUNT +
                           '","session_id":"' + SESSION_B + '"}'}}),
        ([["X-Claude-Code-Session-Id", SESSION_B]], {"metadata": _md(SESSION_A)}),
        ([["x-claude-code-session-id", SESSION_B.upper()]], {}),
        ([["x-claude-code-session-id", "nope"], ["x-other", SESSION_A]], None),
        ([["x-claude-code-session-id", "nope"]], {"metadata": _md(SESSION_A)}),
        ([["x-claude-code-session-id", "nope"], ["X-CLAUDE-CODE-SESSION-ID", SESSION_B]], {}),
        ([["x-other", SESSION_A]], {}),
        ([["x-claude-code-session-id", " " + SESSION_B + " "]], {}),
        ([], {"metadata": {"user_id": 42}}),
        ([], {"metadata": {"user_id": "{not json"}}),
        ([], {"metadata": {"user_id": "user_x_session_not-a-uuid"}}),
        ([], {"metadata": {"user_id": json.dumps(["a"])}}),
        ([], {"metadata": {"user_id": "  " + uid_json(SESSION_A)}}),
        ([], {"metadata": {"user_id": uid_json("not-a-uuid")}}),
        ([], {"metadata": {"user_id": json.dumps({"session_id": 5})}}),
        ([], {"metadata": {"user_id": json.dumps({"x": 1})}}),
        ([], {"metadata": {"user_id": "plain user"}}),
        ([], {"metadata": {"user_id": "x_session_" + SESSION_A.upper() + "_tail"}}),
        ([], {"metadata": {"user_id": "a_session_" + SESSION_A + "_session_" + SESSION_B}}),
        ([], {"metadata": {"user_id": "{\"session_id\": \"" + SESSION_B + "\"} trailing"}}),
        ([], {"metadata": {"user_id": "_session_" + SESSION_A[:-1]}}),
        ([], {"metadata": {}}),
        ([], {"metadata": "str"}),
        ([], {"metadata": {"user_id": "{" + json.dumps("session_id")[1:]}}),
        ([["x-claude-code-session-id", SESSION_A], ["x-claude-code-session-id", SESSION_B]], {}),
    ]
    for headers, data in cases:
        add("session_id_from_request", {"headers": headers, "data": data},
            runs.session_id_from_request([tuple(h) for h in headers], data))

    # fallback_run_id / child_run_id
    for k in ["c1", "c2", "", "conv-1", "日本語 \U0001F600", "a" * 300, "0123456789abcdef"]:
        add("fallback_run_id", {"conv_key": k}, runs.fallback_run_id(k))
    for parent, tid in [(SESSION_A, "toolu_1"), (SESSION_A, "toolu_2"), (SESSION_B, "toolu_1"), (SESSION_A, ""),
                        (SESSION_A, "日本語"), (runs.fallback_run_id("c1"), "toolu_x"), (SESSION_A, "t" * 128)]:
        add("child_run_id", {"parent_run_id": parent, "tool_use_id": tid}, runs.child_run_id(parent, tid))

    # title_of
    secret_cut = "x" * 395 + " " + K_AWS
    for m in [None, _user(""), _user("fix the test"), _user("  many   spaces\n\tand  tabs  "),
              _cc21_user("fix the test"), _user("<system-reminder>only</system-reminder>"),
              _user("日本語 \U0001F600 ünï " * 40),
              _user("use " + K_ANTHROPIC + " now"), _user("key " + K_OPENAI), _user("key " + K_OPENAI_PROJ),
              _user("key " + K_AWS), _user("key " + K_GITHUB), _user("hdr Authorization: " + BEARER),
              _user("y" * 399 + "\U0001F600" + "z"),
              _user(secret_cut), _user("x" * 380 + " " + K_ANTHROPIC), _user("x" * 390 + " " + K_GITHUB),
              _user("x" * 380 + " Authorization: " + BEARER),
              _user("a" * 1000), {"role": "user", "content": [{"type": "text", "text": "p1 " + K_AWS},
                                                              {"type": "text", "text": "p2"}]}]:
        add("title_of", {"msg": m}, runs.title_of(m))

    # agent_label
    for inp in [None, "x", {}, {"description": "d", "subagent_type": "general-purpose"},
                {"description": "  Review   report ", "subagent_type": "  code   reviewer "},
                {"description": 42, "subagent_type": None}, {"description": "use " + K_AWS + " " + "x" * 300,
                                                            "subagent_type": "t" * 100},
                {"description": "x" * 790 + " " + K_ANTHROPIC, "subagent_type": "ok"},
                {"description": "x" * 190 + " " + K_AWS},
                {"description": "日本語 \U0001F600 " * 100, "subagent_type": "日本語" * 40},
                {"description": "Authorization: " + BEARER, "subagent_type": "a\nb\tc"},
                {"description": "", "subagent_type": ""}, {"description": "a b c"}]:
        name, kind = runs.agent_label(inp)
        add("agent_label", {"inp": inp}, [name, kind])

    # redact_secrets
    for t in ["", "plain", K_ANTHROPIC, K_OPENAI, K_OPENAI_PROJ, K_AWS, K_GITHUB, K_GITHUB_S,
              "a " + K_AWS + " b " + K_GITHUB, "Authorization: " + BEARER, "authorization: Basic abc123",
              "x-api-key: " + K_ANTHROPIC, "{'Authorization': '" + BEARER + "'}",
              '{"x-api-key": "secret-value", "other": 1}', "Proxy-Authorization = Bearer zzz",
              "AUTHORIZATION: shout", "short sk-abc", "sk-" + "a" * 31, "sk-" + "a" * 32,
              "xAK" "IA" + "ABCDEFGHIJKLMNOP", K_AWS + "Z", "日本語 Authorization: tok" "en ünï",
              "ünï " + K_AWS, "ÀUTHORIZATION: x", "no secret here at all \U0001F600"]:
        add("redact_secrets", {"text": t}, runs.redact_secrets(t))

    # conv_key (demo/cc_runs.RunTracker._conv_key)
    ck_cases = [
        [], [{"role": "user", "content": "hello"}], [{"role": "user", "content": ""}], [{"role": "user"}],
        [None], ["str"], [5],
        [{"role": "user", "content": [{"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}}]}],
        [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t",
                                       "content": [{"type": "text", "text": "nested", "meta": {"b": 2, "a": 1}}]}]}],
        [{"role": "user", "content": "日本語 \U0001F600 ünï"}],
        [{"role": "user", "content": [{"type": "text", "text": "\U0001F600 CJK 漢字"}]}],
        [{"role": "user", "content": [1, 2.5, True, False, None, -3, 10 ** 15, 1.0, 0.1, 1e-7, 1e22, 123456789.125]}],
        [{"role": "user", "content": {"z": None, "a": [1, {"y": 2.0, "x": False}]}}],
        [{"role": "user", "content": None}], [{"role": "user", "content": 42}], [{"role": "user", "content": 3.5}],
        [{"role": "user", "content": True}],
        [{"role": "user", "content": "quote \" backslash \\ newline \n tab \t ctl \x01"}],
        [{"role": "user", "content": "x" * 300}],
        [{"role": "user", "content": [{"type": "text", "text": "é"}, {"type": "text", "text": " "}]}],
        [{"content": "norole"}], [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}],
        [{"role": "user", "content": {}}], [{"role": "user", "content": []}],
    ]
    for ml in ck_cases:
        add("conv_key", {"messages": ml}, _ck(ml))
    return out


# ---------------------------------------------------------------- scenarios

#: RunContext fields added after the recording (the human/agent turn split); covered by test_human_turn.py and the
#: cc-runs tracker tests, not by these vectors.
LATER_FIELDS = ("human_turn", "human_turns", "agent_turns")


def _ctx(c) -> dict:
    return {k: v for k, v in dataclasses.asdict(c).items() if k not in LATER_FIELDS}


def _scenario(name, steps_spec, max_tracked=10_000) -> dict:
    """Replay `steps_spec` through a fresh RunIdentity() and record the context of every resolve step.
    A step spec is ("resolve", headers, data, conv_key, count) or ("note_spawns", run_id, blocks)."""
    ri = RunIdentity(max_tracked=max_tracked)
    steps = []
    for spec in steps_spec:
        if spec[0] == "resolve":
            _, headers, data, ck, count = spec
            ctx = ri.resolve([tuple(h) for h in headers], data, ck, count=count)
            steps.append({"op": "resolve", "headers": headers, "data": data, "conv_key": ck, "count": count,
                          "expect": _ctx(ctx)})
        else:
            _, rid, blocks = spec
            ri.note_spawns(rid, blocks)
            steps.append({"op": "note_spawns", "run_id": rid, "blocks": blocks})
    return {"name": name, "max_tracked": max_tracked, "steps": steps}


def R(data, ck, count=True, headers=None):
    return ("resolve", headers or [], data, ck, count)


def _scenarios() -> list:
    sc = []
    m1 = [_user("fix the test")]
    ck = _ck(m1)

    sc.append(_scenario("new_session_two_turns", [
        R(_req(m1, SESSION_A), ck),
        R(_req(m1 + [_task("toolu_x", "look"), _result("toolu_x")], SESSION_A), ck),
        R(_req(m1 + [_task("toolu_x", "look"), _result("toolu_x"), _asst("done"),
                     {"role": "user", "content": [{"type": "text", "text": "<system-reminder>r</system-reminder>"},
                                                  {"type": "text", "text": "now ship it"}]}], SESSION_A), ck),
    ]))

    sc.append(_scenario("retry_same_prompt_same_length", [
        R(_req(m1, SESSION_A), ck),
        R(_req(m1, SESSION_A), ck),
        R(_req(m1, SESSION_A), ck),
        R(_req(m1, SESSION_A), ck, count=False),
        R(_req(m1, SESSION_A, tools=False), ck),
        R(_req(m1 + [_asst("ok"), _user("next")], SESSION_A), ck),
    ]))

    t1 = [_cc21_user("fix the test")]
    t2 = t1 + [_asst("Fixed. Ship it?"), _cc21_user("ok")]
    t3 = t2 + [_asst("Shipped. Tag it too?"), _cc21_user("ok")]
    mid = t3 + [_task("toolu_t", "tag"), _result("toolu_t")]
    t4 = mid + [_asst("Tagged."), _cc21_user("ok")]
    ck2 = _ck(t1)
    sc.append(_scenario("same_text_typed_again_after_reply", [
        R(_req(t1 + [CC21_SYSTEM], SESSION_A), ck2),
        R(_req(t2 + [CC21_SYSTEM], SESSION_A), ck2),
        R(_req(t3 + [CC21_SYSTEM], SESSION_A), ck2),
        R(_req(t3 + [CC21_SYSTEM], SESSION_A), ck2),
        R(_req(mid + [CC21_SYSTEM], SESSION_A), ck2),
        R(_req(t4 + [CC21_SYSTEM], SESSION_A), ck2),
    ]))

    first = [_user("first ask")]
    long_history = first + [_asst("a"), _user("second ask"), _asst("b"), _user("go on")]
    compacted = [_user("<system-reminder>summary of earlier work</system-reminder>Continue."), _asst("ok"),
                 _user("go on")]
    ckc = _ck(first)
    sc.append(_scenario("compact_shorter_history", [
        R(_req(first, SESSION_A), ckc),
        R(_req(first + [_asst("a"), _user("second ask")], SESSION_A), ckc),
        R(_req(long_history, SESSION_A), ckc),
        R(_req(compacted, SESSION_A), ckc),
        R(_req(compacted, SESSION_A), ckc),
        R(_req(compacted + [_asst("fine"), _user("next ask after compact")], SESSION_A), ckc),
    ]))

    sc.append(_scenario("side_request_without_tools", [
        R(_req(m1, SESSION_A), ck),
        R(_req([_user("title for: fix the test")], SESSION_A, tools=False), "side"),
        R(_req([_user("title for: fix"), CC21_SYSTEM], SESSION_A, tools=False, model="claude-haiku-4-5"), "side2"),
        R(_req(m1 + [_task("toolu_x", "look"), _result("toolu_x")], SESSION_A), ck),
    ]))

    sc.append(_scenario("count_false_peek", [
        R(_req(m1, SESSION_A), ck),
        R(_req(m1, SESSION_A), ck, count=False),
        R(_req(m1, SESSION_A), ck, count=False),
        R(_req(m1 + [_asst("ok"), _user("more")], SESSION_A), ck, count=False),
        R(_req(m1 + [_asst("ok"), _user("more")], SESSION_A), ck),
    ]))

    pm = [_user("plan it")]
    pck = _ck(pm)
    sc.append(_scenario("subagent_spawn_via_history", [
        R(_req(pm, SESSION_A), pck),
        R(_req(pm + [_task("toolu_1", "Investigate X", "Investigate   the X ", "explorer")], SESSION_A), pck),
        R(_req([_user("Investigate X")], SESSION_A), "sub"),
        R(_req([_user("Investigate X"), _asst("a"), _user("b")], SESSION_A), "sub"),
        R(_req([_user("Investigate X"), _task("toolu_9", "z"), _result("toolu_9")], SESSION_A), "sub"),
        R(_req(pm + [_task("toolu_1", "Investigate X"), _result("toolu_1"), _asst("ok"), _user("second")],
               SESSION_A), pck),
        R(_req(pm + [_task("toolu_1", "Investigate X"), _result("toolu_1"), _asst("ok"), _user("second"),
                     _task("toolu_2", "Investigate Y", "use " + K_AWS + " " + "x" * 300, "t" * 100)], SESSION_A), pck),
        R(_req([_cc21_user("Investigate Y"), CC21_SYSTEM], SESSION_A), "sub2"),
    ]))

    sc.append(_scenario("subagent_spawn_via_note_spawns_streamed", [
        R(_req(pm, SESSION_A), pck),
        ("note_spawns", SESSION_A, [{"type": "tool_use", "id": "toolu_9", "name": "Agent",
                                     "input": {"prompt": "<system-reminder>ctx</system-reminder>Review the report",
                                               "description": "  Review   report ",
                                               "subagent_type": "code-reviewer"}},
                                    None, {"type": "tool_use"}, {"type": "tool_use", "id": "t", "name": "Task",
                                                                 "input": "x"},
                                    {"type": "tool_use", "id": "t2", "name": "Task", "input": {"prompt": "  "}},
                                    {"type": "tool_use", "id": "t3", "name": "Bash", "input": {"prompt": "p"}},
                                    {"type": "tool_use", "id": "t" * 129, "name": "Task", "input": {"prompt": "p"}}]),
        R(_req([{"role": "user", "content": [{"type": "text", "text": "<system-reminder>CLAUDE.md</system-reminder>"},
                                             {"type": "text", "text": "Review the report"}]}], SESSION_A), "sub"),
        R(_req([_user("p")], SESSION_A), "x"),
    ]))

    par = [_user("fan out")]
    pck2 = _ck(par)
    two = [{"role": "assistant", "content": [
        {"type": "tool_use", "id": "toolu_p1", "name": "Task",
         "input": {"prompt": "Same prompt", "description": "first", "subagent_type": "a"}},
        {"type": "tool_use", "id": "toolu_p2", "name": "Task",
         "input": {"prompt": "Same prompt", "description": "second", "subagent_type": "b"}}]}]
    sc.append(_scenario("two_parallel_subagents_identical_prompts", [
        R(_req(par, SESSION_A), pck2),
        R(_req(par + two, SESSION_A), pck2),
        R(_req([_user("Same prompt")], SESSION_A), "subA"),
        R(_req([_user("Same prompt")], SESSION_A), "subB"),
        R(_req([_user("Same prompt")], SESSION_A), "subC"),
        R(_req([_user("Same prompt"), _asst("x"), _user("more")], SESSION_A), "subA"),
        R(_req([_user("Same prompt"), _asst("x"), _user("more")], SESSION_A), "subB"),
    ]))

    nsp = [_user("plan it")]
    nck = _ck(nsp)
    sc.append(_scenario("subagent_of_run_without_session", [
        R(_req(nsp), nck),
        R(_req(nsp + [_task("toolu_n", "Review it")]), nck),
        R(_req([_user("Review it")], SESSION_A), "s_with_session"),
        R(_req([_user("Review it")]), "s_no_session"),
        R(_req([_user("Review it"), _asst("a"), _user("b")]), "s_no_session"),
    ]))

    sc.append(_scenario("session_spawn_not_linked_by_no_session_request", [
        R(_req(pm, SESSION_A), pck),
        R(_req(pm + [_task("toolu_s", "Review it")], SESSION_A), pck),
        R(_req([_user("Review it")]), "other"),
        R(_req([_user("Review it")], SESSION_B), "sub_b"),
        R(_req([_user("Review it")], SESSION_A), "sub"),
    ]))

    sc.append(_scenario("fallback_run_no_session", [
        R(_req(m1), ck),
        R(_req(m1 + [_task("toolu_x", "look"), _result("toolu_x")]), ck),
        R(_req(m1), ck),
        R(_req(m1 + [_asst("ok"), _user("next")]), ck),
        R(_req([_user("other chat")]), "other-conv"),
        R(_req(m1), ck, headers=[["x-claude-code-session-id", "nope"]]),
    ]))

    sc.append(_scenario("sessions_with_same_first_message_are_separate", [
        R(_req(m1, SESSION_A), "same-conv"),
        R(_req(m1, SESSION_B), "same-conv"),
        R(_req(m1, SESSION_A), "same-conv"),
    ]))

    sc.append(_scenario("session_header_and_json_user_id", [
        R(_req(m1), ck, headers=[["X-Claude-Code-Session-Id", SESSION_B]]),
        R({"model": "claude-opus-5-5", "tools": TOOLS, "messages": m1,
           "metadata": {"user_id": json.dumps({"device_id": USER_HASH, "account_uuid": ACCOUNT,
                                               "session_id": SESSION_A.upper()})}}, ck),
        R(_req(m1, SESSION_A), ck, headers=[["x-claude-code-session-id", SESSION_B]]),
    ]))

    sc.append(_scenario("first_request_per_model", [
        R(_req(m1, SESSION_A), ck),
        R(_req(m1, SESSION_A), ck, count=False),
        R({"model": "claude-haiku-4-5", "messages": [_user("title please")], "metadata": _md(SESSION_A)}, "side"),
        R({"model": "claude-haiku-4-5", "messages": [_user("title please")], "metadata": _md(SESSION_A)}, "side"),
        R(_req(m1 + [_asst("x"), _user("more")], SESSION_A), ck),
        R(_req(m1, SESSION_B), "other"),
    ]))

    # Eviction: max_tracked=3. Ten fallback conversations, then revisit the first and last.
    ev = []
    for i in range(10):
        mm = [_user(f"m{i}")]
        ev.append(R(_req(mm), f"c{i}"))
        ev.append(("note_spawns", runs.fallback_run_id(f"c{i}"), [_task(f"t{i}", f"p{i}")["content"][0]]))
    ev.append(R(_req([_user("m0")]), "c0"))
    ev.append(R(_req([_user("m9")]), "c9"))
    ev.append(R(_req([_user("p9")]), "sub9"))
    ev.append(R(_req([_user("p0")]), "sub0"))
    sc.append(_scenario("eviction_max_tracked_3", ev, max_tracked=3))

    sc.append(_scenario("malformed_requests", [
        R(_req(m1, SESSION_A), ck),
        R(None, "c"), R([], "c"), R({}, "c"), R({"messages": "x"}, "c"), R({"messages": [], "tools": TOOLS}, "c"),
        R({"messages": [None, 3, "x"], "tools": TOOLS}, "c"),
        R({"messages": [{"role": "system", "content": "s"}], "tools": TOOLS, "metadata": _md(SESSION_A)}, "c"),
        R({"messages": [_user("q"), _asst("a"), CC21_SYSTEM], "tools": TOOLS, "metadata": _md(SESSION_A)}, "c"),
        R({"model": "m" * 150, "messages": [_user("deploy it")], "tools": TOOLS, "metadata": _md(SESSION_B)}, "d"),
        R({"model": 5, "messages": [_user("日本語 \U0001F600 title " + K_GITHUB)], "tools": TOOLS,
           "metadata": _md(SESSION_B)}, "d"),
    ]))
    return sc


def collect() -> dict:
    """Everything the vectors file holds, as plain JSON-able data."""
    return {"helpers": _helpers(), "scenarios": _scenarios()}


def dumps(obj) -> str:
    return json.dumps(obj, sort_keys=True, indent=1, ensure_ascii=False) + "\n"


# ---------------------------------------------------------------- perf request

PERF_SEED = 20261012
_WORDS = ("alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau "
          "upsilon phi chi psi omega function return value config server client request response buffer "
          "token stream error retry cache index parse render commit branch merge").split()


def _filler(rng: random.Random, n: int) -> str:
    out, size = [], 0
    while size < n:
        w = rng.choice(_WORDS)
        out.append(w)
        size += len(w) + 1
    return " ".join(out)[:n]


def build_perf_request() -> dict:
    """Deterministic synthetic request: 800 messages (~3 MB), 40 human prompts with 2 KB reminders,
    60 Task spawns. The last message is the 40th human prompt, so resolve takes its full turn path."""
    rng = random.Random(PERF_SEED)
    prompts, spawns = 40, 60
    per_turn = 20
    # The 60 spawns sit on distinct (turn, pair) slots chosen up front.
    slots = [(t, p) for t in range(prompts - 1) for p in range(9)]  # pair slots 0..8 exist in every turn
    spawn_slots = set(rng.sample(slots, spawns))
    msgs: list = []
    sid = 0
    for t in range(prompts):
        reminders = [{"type": "text", "text": "<system-reminder>" + _filler(rng, 2000) + "</system-reminder>"}]
        msgs.append({"role": "user", "content": reminders + [{"type": "text", "text": f"prompt {t}: " + _filler(rng, 80)}]})
        if t == prompts - 1:
            break
        pairs = 10 if 29 <= t <= 38 else 9
        for p in range(pairs):
            tid = f"toolu_{t:02d}_{p}"
            if (t, p) in spawn_slots:
                sid += 1
                block = {"type": "tool_use", "id": tid, "name": "Task",
                         "input": {"prompt": f"subtask {sid}: " + _filler(rng, 200), "description": f"agent {sid}",
                                   "subagent_type": "general-purpose"}}
            else:
                block = {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": _filler(rng, 60)}}
            msgs.append({"role": "assistant", "content": [{"type": "text", "text": _filler(rng, 100)}, block]})
            msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid,
                                                      "content": _filler(rng, rng.randint(5000, 12000))}]})
        if t < prompts - 2 and t != 38:
            msgs.append({"role": "assistant", "content": [{"type": "text", "text": _filler(rng, 300)}]})
    # turns 0..28: 20 messages; 29..37: 22; turn 38: 21 (no closing text); turn 39: the final prompt.
    assert len(msgs) == 800 and sid == spawns, (len(msgs), sid)
    return {"model": "claude-opus-5-5", "tools": TOOLS, "messages": msgs, "metadata": _md(SESSION_A)}


def measure_perf(calls: int = 200, warmup: int = 5) -> dict:
    req = build_perf_request()
    ck = RunTracker._conv_key(req["messages"])
    ri = RunIdentity()
    for _ in range(warmup):
        ri.resolve([], req, ck)
    times = []
    for _ in range(calls):
        t0 = time.perf_counter()
        ri.resolve([], req, ck)
        times.append((time.perf_counter() - t0) * 1000.0)
    times.sort()
    return {"messages": len(req["messages"]), "bytes": len(json.dumps(req).encode("utf-8")), "prompts": 40,
            "spawns": 60, "calls": calls, "warmup": warmup, "p50_ms": round(statistics.median(times), 3),
            "p95_ms": round(times[int(len(times) * 0.95) - 1], 3), "python": platform.python_version()}


def python_backed() -> bool:
    """True when ``runs`` is the Python run tracker the committed vectors were recorded from."""
    return hasattr(runs, "_RunState")


def main(argv: list) -> int:
    print("runs module:", runs.__file__)
    if not python_backed() and "--force-rust" not in argv:
        print("refusing to write: context_compiler.runs is Rust-backed, and the committed files record the Python "
              "tracker at ee548d9b (pass --force-rust to overwrite them anyway)", file=sys.stderr)
        return 2
    FIXTURES.mkdir(parents=True, exist_ok=True)
    if "--perf" in argv:
        res = measure_perf()
        PERF_PATH.write_text(dumps(res), encoding="utf-8", newline="\n")
        print("perf:", res)
    else:
        data = collect()
        VECTORS_PATH.write_text(dumps(data), encoding="utf-8", newline="\n")
        print(f"helpers: {len(data['helpers'])}, scenarios: {len(data['scenarios'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
