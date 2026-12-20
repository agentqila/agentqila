"""Legacy run spans (demo/cc_runs.RunTracker): one per human turn, for old and Claude Code 2.1.x shapes."""
import json
import sys
from pathlib import Path

_DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"
if str(_DEMO) not in sys.path:
    sys.path.insert(0, str(_DEMO))

from cc_runs import RunTracker  # noqa: E402


class FakeCC:
    def __init__(self):
        self.starts, self.ends = [], []

    def _emit_span_start(self, span_id, name, start, parent, kind, conv, tool_use_id="", prompt_preview="", prompt_kind="", prompt_sender=""):
        self.starts.append({"span_id": span_id, "name": name, "parent": parent, "kind": kind, "start": start,
                            "tool_use_id": tool_use_id, "prompt": prompt_preview, "prompt_kind": prompt_kind, "prompt_sender": prompt_sender})

    def _emit_span_summary(self, span_id, name, start, elapsed, is_error=None):
        self.ends.append({"span_id": span_id, "start": start, "elapsed": elapsed, "is_error": is_error})


SYSTEM_TAIL = {"role": "system", "content": [{"type": "text", "text": "big", "cache_control": {"type": "ephemeral"}}]}


def _user_list(text):
    return {"role": "user", "content": [{"type": "text", "text": "<system-reminder>ctx</system-reminder>"},
                                        {"type": "text", "text": text}]}


def _runs(cc):
    return [s for s in cc.starts if s["kind"] == "run"]


def _tool_turn(history, tid, text):
    """history + assistant tool_use + user tool_result + trailing system message (2.1.x)."""
    return history + [{"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": "Bash", "input": {}}]},
                      {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": text}]}]


def test_claude_code_21_shape_opens_one_run_span_per_human_turn():
    cc = FakeCC()
    tr = RunTracker(cc)
    first = [_user_list("fix the bug")]
    r1, conv = tr.begin(first + [SYSTEM_TAIL])
    # tool_result follow-ups (list content, trailing system message) continue the run
    h = _tool_turn(first, "toolu_1", "ok")
    r1b, _ = tr.begin(h + [SYSTEM_TAIL])
    h2 = _tool_turn(h, "toolu_2", "ok again")
    r1c, _ = tr.begin(h2 + [SYSTEM_TAIL])
    assert r1 == r1b == r1c and len(_runs(cc)) == 1
    # a new human prompt (list content, trailing system message) opens a new run span
    h3 = h2 + [{"role": "assistant", "content": [{"type": "text", "text": "done"}]}, _user_list("now add a test")]
    r2, _ = tr.begin(h3 + [SYSTEM_TAIL])
    assert r2 != r1 and len(_runs(cc)) == 2
    # tool spans of the second turn hang under the second run span
    h4 = _tool_turn(h3, "toolu_3", "ok")
    tr.begin(h4 + [SYSTEM_TAIL])
    tool = next(s for s in cc.starts if s["kind"] == "tool" and s["tool_use_id"] == "toolu_3")
    assert tool["parent"] == r2


def test_retry_of_the_same_prompt_keeps_the_run_span():
    cc = FakeCC()
    tr = RunTracker(cc)
    msgs = [_user_list("fix the bug")]
    a, _ = tr.begin(msgs + [SYSTEM_TAIL])
    b, _ = tr.begin(msgs + [SYSTEM_TAIL])  # same request again (a retry)
    assert a == b and len(_runs(cc)) == 1
    # old shape (string content, no trailing system message): a retry keeps the run too
    cc2 = FakeCC()
    tr2 = RunTracker(cc2)
    old = [{"role": "user", "content": "hello"}]
    assert tr2.begin(old)[0] == tr2.begin(old)[0] and len(_runs(cc2)) == 1


def test_same_text_typed_again_after_a_reply_opens_a_new_run_span():
    cc = FakeCC()
    tr = RunTracker(cc)
    t1 = [_user_list("fix the bug"), {"role": "assistant", "content": [{"type": "text", "text": "Ship?"}]},
          _user_list("ok")]
    a, _ = tr.begin(t1 + [SYSTEM_TAIL])
    t2 = t1 + [{"role": "assistant", "content": [{"type": "text", "text": "Shipped. Tag?"}]}, _user_list("ok")]
    b, _ = tr.begin(t2 + [SYSTEM_TAIL])
    c, _ = tr.begin(t2 + [SYSTEM_TAIL])  # the same request again: a retry keeps the span
    assert a != b == c and len(_runs(cc)) == 2


def test_old_string_shape_still_opens_a_run_per_prompt():
    cc = FakeCC()
    tr = RunTracker(cc)
    m1 = [{"role": "user", "content": "first"}]
    r1, _ = tr.begin(m1)
    m2 = _tool_turn(m1, "toolu_a", "res")
    assert tr.begin(m2)[0] == r1
    m3 = m2 + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "second"}]
    r3, _ = tr.begin(m3)
    assert r3 != r1 and len(_runs(cc)) == 2


def test_tool_and_agent_spans_carry_their_tool_use_id():
    cc = FakeCC()
    tr = RunTracker(cc)
    msgs = [{"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_T", "name": "Task",
                                               "input": {"subagent_type": "explorer", "prompt": "x"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_T", "content": "r"}]}]
    tr.begin(msgs)
    agent = next(s for s in cc.starts if s["kind"] == "agent")
    assert (agent["name"], agent["tool_use_id"]) == ("explorer", "toolu_T")
    assert all(s["tool_use_id"] == "" for s in cc.starts if s["kind"] in ("run", "conversation"))


def test_malformed_messages_never_raise():
    cc = FakeCC()
    tr = RunTracker(cc)
    for msgs in ([], [{"role": "system", "content": "s"}], [None, 3, "x"], [{"role": "user", "content": None}]):
        tr.begin(msgs)
    json.dumps(cc.starts)


def test_tool_span_starts_when_the_model_issued_the_tool_use_and_ends_at_its_result():
    import time
    cc = FakeCC()
    tr = RunTracker(cc)
    first = [{"role": "user", "content": "go"}]
    tr.begin(first)
    tr.mark_issued([{"type": "tool_use", "id": "toolu_S", "name": "Bash", "input": {}}])
    issued = time.time()
    time.sleep(0.2)  # the tool runs; its result arrives with the next request
    msgs = _tool_turn(first, "toolu_S", "ok")
    arrived = time.time()
    tr.begin(msgs)
    tr.finish_result("toolu_S", is_error=True)
    done = time.time()
    (tool,) = [s for s in cc.starts if s["kind"] == "tool"]
    assert abs(tool["start"] - issued) < 0.05 and tool["start"] < arrived - 0.15
    end = next(e for e in cc.ends if e["span_id"] == tool["span_id"])
    assert end["start"] == tool["start"] and end["is_error"] is True
    assert arrived - 0.05 <= end["start"] + end["elapsed"] <= done + 0.05  # ends at the result, not after it


def test_tool_span_without_an_issue_time_starts_when_seen_and_errors_default_to_unknown():
    cc = FakeCC()
    tr = RunTracker(cc)
    tr.begin(_tool_turn([{"role": "user", "content": "go"}], "toolu_N", "ok"))
    tr.finish_result("toolu_N")
    assert cc.ends[-1]["is_error"] is None


def test_new_run_span_carries_a_redacted_prompt_preview():
    cc = FakeCC()
    tr = RunTracker(cc)
    tr.begin([_user_list("deploy with key " "AKIA" "ABCDEFGHIJKLMNOP " + "x" * 400)] + [SYSTEM_TAIL])
    (run,) = _runs(cc)
    assert run["prompt"].startswith("deploy with key") and "AKIA" "ABCDEFGHIJKLMNOP" not in run["prompt"]
    assert len(run["prompt"]) <= 200 and "system-reminder" not in run["prompt"]
    tr2 = RunTracker(FakeCC())
    tr2.begin(_tool_turn([{"role": "user", "content": "x"}], "t", "r"))  # first request is a tool_result
    assert tr2._cc.starts[1]["prompt"] == ""


def test_run_span_records_who_wrote_the_turn_prompt():
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "proxy"))
    from cc_runs import RunTracker
    cc = FakeCC()
    t = RunTracker(cc)
    t.begin([{"role": "user", "content": 'Another Claude session sent a message: <cross-session-message from="planner">go</cross-session-message>'}])
    s = cc.starts[-1]
    assert (s["kind"], s["prompt_kind"], s["prompt_sender"]) == ("run", "agent_message", "planner")
