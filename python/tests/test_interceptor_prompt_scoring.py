from context_compiler import ContextInterceptor


class Recorder:
    def __init__(self):
        self.calls, self.models = [], []

    def observe(self, prompts, span_id, conversation_id, agent_id, model="", **run):
        self.calls.append((prompts, span_id, conversation_id, agent_id))
        self.models.append(model)


def test_intercept_request_reports_three_prompts():
    rec = Recorder()
    cc = ContextInterceptor(agent_id="claims", domain_prompt="Claims domain rules", prompt_scoring=rec)
    with cc.span("run"):
        cc.intercept_request([{"role": "user", "content": "assess claim 42"}], system="You are an assistant.")
    prompts, span_id, conv, agent = rec.calls[0]
    assert prompts["system"]["text"] == "You are an assistant."
    assert prompts["domain"]["text"] == "Claims domain rules"
    assert prompts["user"]["text"] == "assess claim 42"
    assert prompts["human_turn"] is True and "prev_assistant" in prompts
    assert agent == "claims" and span_id


def test_empty_domain_prompt_is_none():
    rec = Recorder()
    cc = ContextInterceptor(agent_id="a", prompt_scoring=rec)
    cc.intercept_request([{"role": "user", "content": "x"}], system="s")
    assert rec.calls[0][0]["domain"] is None


def test_no_prompt_scoring_is_a_no_op():
    cc = ContextInterceptor(agent_id="a")
    cc.intercept_request([{"role": "user", "content": "x"}], system="s")


def test_observe_raising_does_not_break_intercept_request():
    class Boom:
        def observe(self, *a, **k):
            raise RuntimeError("boom")

    cc = ContextInterceptor(agent_id="a", prompt_scoring=Boom())
    out = cc.intercept_request([{"role": "user", "content": "x"}], system="s")
    assert out is not None


def test_non_dict_messages_do_not_break_prompt_reporting():
    # The later compression loop assumes dict messages (pre-existing); the
    # scoring hook itself must tolerate junk without raising.
    rec = Recorder()
    cc = ContextInterceptor(agent_id="a", prompt_scoring=rec)
    cc._report_prompts(["stray string", None, {"role": "user", "content": "x"}], "s")
    cc._report_prompts(None, None)


def test_observe_receives_the_llm_model():
    rec = Recorder()
    cc = ContextInterceptor(agent_id="a", llm_model="claude-sonnet-5-5", prompt_scoring=rec)
    cc.intercept_request([{"role": "user", "content": "x"}], system="s")
    assert rec.models == ["claude-sonnet-5-5"]


def test_tool_loop_and_machine_prompts_are_not_a_human_turn():
    # the Rust split: a tool_result or a task notification after the prompt is no human turn; the user prompt
    # stays the one a person typed
    rec = Recorder()
    cc = ContextInterceptor(agent_id="a", prompt_scoring=rec)
    head = [{"role": "user", "content": "assess claim 42"}, {"role": "assistant", "content": "ok"}]
    cc._report_prompts(head + [{"role": "user", "content": "<task-notification>done</task-notification>"}], "s")
    cc._report_prompts(head + [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t",
                                                             "content": "x"}]}], "s")
    for prompts, *_ in rec.calls:
        assert prompts["human_turn"] is False
        assert prompts["user"]["text"] == "assess claim 42"
