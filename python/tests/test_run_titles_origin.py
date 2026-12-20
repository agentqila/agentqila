"""Run titles and origin: the Rust rules through the Python wrappers, the backfill planner, the run delta."""
from types import SimpleNamespace

from context_compiler import runs
from context_compiler.runs_backfill import plan_title_fixes

CROSS = ('Another Claude session sent a message: <cross-session-message from="planner">run it'
         "</cross-session-message>")
SUMMARY = "This session is being continued from a previous conversation. Summary: x"


def test_title_of_skips_wrappers_and_names_the_sender():
    assert runs.title_of({"role": "user", "content": CROSS}) == "Message from planner: run it"
    assert runs.title_of({"role": "user", "content": SUMMARY}) == ""
    assert runs.title_of({"role": "user", "content": "<local-command-stdout>x</local-command-stdout>"}) == ""
    assert runs.title_of({"role": "user", "content": "fix the login"}) == "fix the login"


def test_classify_and_origin():
    assert runs.classify_prompt({"role": "user", "content": CROSS}) == ("agent_message", "planner")
    assert runs.classify_prompt({"role": "user", "content": SUMMARY})[0] == "continued"
    assert runs.run_origin("human", "", False, "claude_code")[0] == "human"
    assert runs.run_origin("human", "", True, "claude_code")[0] == "subagent"
    assert runs.run_origin("human", "", False, "sdk")[0] == "script"


def test_plan_title_fixes_is_idempotent_and_leaves_good_titles():
    rows = [("a", "claude_code", "", "unknown", False, 1_791_973_800),
            ("b", "claude_code", SUMMARY, "unknown", False, 1_791_973_800),
            ("c", "claude_code", CROSS, "unknown", False, 0),
            ("d", "claude_code", "fix the bug", "unknown", False, 0),
            ("e", "claude_code", "fix the bug", "human", False, 0),
            ("f", "claude_code", "x", "unknown", True, 0)]
    titles, origins = plan_title_fixes(rows)
    assert {t["run"]: t["new"] for t in titles} == {
        "a": "Claude Code session · Oct 14 10:30 UTC", "b": "Continued session", "c": "Message from planner: run it"}
    assert {o["run"]: (o["origin"], o["sender"]) for o in origins} == {
        "c": ("agent_message", "planner"), "d": ("human", ""), "f": ("subagent", "")}
    # second run, from the fixed state: nothing to do
    again = [("a", "claude_code", titles[0]["new"], "unknown", False, 0),
             ("b", "claude_code", "Continued session", "unknown", False, 0),
             ("c", "claude_code", "Message from planner: run it", "agent_message", False, 0)]
    assert plan_title_fixes(again) == ([], [])


def test_run_delta_carries_origin_without_message_text():
    ctx = runs.RunContext(run_id="r", parent_run_id=None, tool_use_id="", session_id="s", turn_seq=1, new_turn=True,
                          first_request=True, title="Message from planner: run it", prompt_kind="agent_message",
                          prompt_sender="planner")
    trace = SimpleNamespace(policy={"client": "claude_code", "provider": "anthropic"}, started_at=1.0)
    trace.run = ctx
    d = runs.run_delta(trace, [])
    assert (d["origin"], d["origin_sender"]) == ("agent_message", "planner")


def test_sender_never_carries_markup_or_control_characters_on_any_path():
    raw = 'Another Claude session sent a message: <cross-session-message from="evil\x07‮<b>bob</b>">hi</cross-session-message>'
    kind, sender = runs.classify_prompt({"role": "user", "content": raw})
    assert kind == "agent_message" and sender == "evilb"
    title = runs.title_of({"role": "user", "content": raw})
    assert "<" not in title and "\x07" not in title and "‮" not in title
    titles, origins = plan_title_fixes([("a", "claude_code", raw[:200], "unknown", False, 0)])
    assert origins[0]["sender"] == "evilb" and "<" not in titles[0]["new"]
