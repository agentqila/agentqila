"""Word-level substitution (dictionary + shorthand) must never rewrite
instructions or conversation: system prompts, user messages, skill text or
the model's own earlier replies.

Seen through the Claude Code proxy: "because" reached the model as "bc",
skill instructions arrived as "w/o" and "ref", and the model then started
writing in that shorthand itself.
"""
from context_compiler import ContextInterceptor

TEXT = "Read the documentation because something different is in the environment."


def _cc():
    return ContextInterceptor(level="O2", compression_dict="english", agent_id="t")


def _words(text):
    return set(text.replace(".", " ").split())


def test_system_prompt_is_not_reworded():
    out = str(_cc().intercept_value(TEXT, source="system", name="system_prompt"))
    assert {"documentation", "because", "something", "different", "environment"} <= _words(out)


def test_conversation_is_not_reworded():
    cc = _cc()
    for name in ("user_message", "user", "assistant", "assistant_response"):
        out = str(cc.intercept_value(TEXT, source="llm_call", name=name))
        assert {"because", "something", "environment"} <= _words(out), (name, out)


def test_mid_conversation_system_messages_are_not_reworded():
    # Claude Code sends role "system" messages inside `messages`; the proxy
    # labels them with name "system" under either source.
    cc = _cc()
    for source in ("llm_call", "tool"):
        out = str(cc.intercept_value(TEXT, source=source, name="system"))
        assert {"documentation", "because", "something", "environment"} <= _words(out), (source, out)


def test_repeated_user_messages_are_not_deduplicated():
    cc = ContextInterceptor(level="O2", dedup=True, agent_id="t")
    first = str(cc.intercept_value("yes", source="llm_call", name="user"))
    second = str(cc.intercept_value("yes", source="llm_call", name="user"))
    assert "Duplicate" not in first and "Duplicate" not in second, (first, second)


def test_bulk_data_still_compresses():
    out = str(_cc().intercept_value(TEXT, source="rag", name="chunk"))
    assert "bc" in _words(out) or "env" in _words(out), out


def test_set_llm_model_updates_span_metadata_and_pricing():
    cc = _cc()
    cc.set_llm_model("claude-opus-5-5")
    assert cc.llm_model == "claude-opus-5-5"
    assert cc._cost_tracker.model == "claude-opus-5-5"
