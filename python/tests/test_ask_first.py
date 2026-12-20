import json

from context_compiler.prompt_scoring.ask_first import (AskFirst, json_reply, reply_text, sse_reply, strip_override)
from context_compiler.prompt_scoring.config import PromptScoringConfig
from context_compiler.prompt_scoring.judges import JudgeUnavailable


class Gate:
    def __init__(self, p=None, fail=False):
        self.p, self.fail, self.calls = p, fail, []

    def p_ambiguous(self, user, prev, timeout=1.0):
        self.calls.append((user, prev, timeout))
        if self.fail:
            raise JudgeUnavailable("down")
        return self.p


class Judge:
    def __init__(self, clarity=10, questions=("Which page?",), fail=False):
        self.clarity, self.qs, self.fail, self.calls = clarity, list(questions), fail, []

    def questions(self, user, prev, timeout=4.0):
        self.calls.append((user, prev, timeout))
        if self.fail:
            raise JudgeUnavailable("down")
        return {"clarity": self.clarity, "missing": [], "questions": self.qs}


CFG = PromptScoringConfig(ask_first="block", ask_first_gate_threshold=0.8, ask_first_threshold=25)


def test_inline_clear_request_only_uses_the_fast_gate():
    gate, judge = Gate(0.2), Judge()
    v = AskFirst(CFG, gate, judge).judge("fix it", "I can fix the model field.", inline=True)
    assert v.action == "passed" and judge.calls == []
    assert gate.calls[0] == ("fix it", "I can fix the model field.", 1.0)


def test_inline_flagged_and_unclear_is_asked():
    judge = Judge(clarity=10)
    v = AskFirst(CFG, Gate(0.95), judge).judge("make it better", "prev", inline=True)
    assert v.action == "asked" and v.questions == ["Which page?"] and v.clarity == 10
    assert judge.calls[0] == ("make it better", "prev", 4.0)


def test_inline_flagged_but_ollama_says_clear_passes():
    v = AskFirst(CFG, Gate(0.95), Judge(clarity=80)).judge("x", "", inline=True)
    assert v.action == "passed"


def test_flagged_without_questions_passes():
    v = AskFirst(CFG, Gate(0.95), Judge(clarity=5, questions=())).judge("x", "", inline=True)
    assert v.action == "passed"


def test_shadow_runs_both_stages_even_when_not_flagged_and_never_asks():
    judge = Judge(clarity=10)
    v = AskFirst(CFG, Gate(0.1), judge).judge("x", "", inline=False)
    assert v.action == "passed" and len(judge.calls) == 1 and v.clarity == 10 and v.p_ambiguous == 0.1
    v2 = AskFirst(CFG, Gate(0.95), Judge(clarity=10)).judge("x", "", inline=False)
    assert v2.action == "would_ask"


def test_fail_open_on_judge_errors():
    assert AskFirst(CFG, Gate(fail=True), Judge()).judge("x", "", True).action == "error"
    v = AskFirst(CFG, Gate(0.95), Judge(fail=True)).judge("x", "", True)
    assert v.action == "error" and v.p_ambiguous == 0.95


def test_override_by_bang_or_resending_the_blocked_message():
    af = AskFirst(CFG, Gate(0.9), Judge())
    assert af.is_override("c", "h1", "!just do it")
    assert not af.is_override("c", "h1", "just do it")
    af.remember_asked("c", "h1")
    assert af.is_override("c", "h1", "just do it")
    assert not af.is_override("other-conv", "h1", "just do it")


def test_strip_override_is_identical_every_turn():
    def u1():
        return {"role": "user", "content": "!go"}

    def a1():
        return {"role": "assistant", "content": "ok"}

    def u2():
        return {"role": "user", "content": [{"type": "text", "text": "<system-reminder>x</system-reminder>"},
                                            {"type": "text", "text": "  !again"}]}
    turn1, turn2 = [u1()], [u1(), a1(), u2()]
    assert strip_override(turn1) is True
    assert strip_override(turn2) is True
    assert json.dumps(turn1[0]) == json.dumps(turn2[0])
    assert turn2[0]["content"] == "go" and turn2[2]["content"][1]["text"] == "  again"
    assert strip_override([{"role": "user", "content": "no bang"}]) is False


def test_bare_bang_is_left_alone_and_is_not_an_override():
    for text in ("!", "  !", "!  ", " ! \n"):
        s = [{"role": "user", "content": text}]
        assert strip_override(s) is False and s[0]["content"] == text
        b = [{"role": "user", "content": [{"type": "text", "text": text}]}]
        assert strip_override(b) is False and b[0]["content"][0]["text"] == text
        assert not AskFirst(CFG, Gate(0.9), Judge()).is_override("c", "h", text)


def test_resend_override_is_consumed():
    af = AskFirst(CFG, Gate(0.9), Judge())
    af.remember_asked("c", "h1")
    assert af.is_override("c", "h1", "just do it")
    assert not af.is_override("c", "h1", "just do it")


def test_synthetic_replies_are_valid_messages():
    text = reply_text(["Which page?", "What should happen when empty?"])
    assert "1. Which page?" in text and "start your message with !" in text
    j = json_reply("claude-opus-5-5", text)
    assert j["role"] == "assistant" and j["content"][0]["text"] == text and j["stop_reason"] == "end_turn"
    events = [e for e in sse_reply("claude-opus-5-5", text).decode().split("\n\n") if e]
    names = [e.split("\n")[0].removeprefix("event: ") for e in events]
    assert names == ["message_start", "content_block_start", "content_block_delta", "content_block_stop",
                     "message_delta", "message_stop"]
    delta = json.loads(events[2].split("\n")[1].removeprefix("data: "))
    assert delta["delta"]["text"] == text
