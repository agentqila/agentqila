"""intercept_value(steps=...) records one ContentRecord per piece, return value unchanged."""
from context_compiler import ContextInterceptor
from context_compiler.interceptor import _set_current_request
from context_compiler.metrics.memory import InMemorySink
from context_compiler.trace_content import ContentRecord, item_outcomes

TEXT = "Read the documentation because something different is in the environment."
LOG = "\n".join(f'INFO:     localhost:{5000 + i} - "GET /x HTTP/1.1" 200 OK' for i in range(50))


def _cc(sink=None):
    return ContextInterceptor(level="O2", compression_dict="english", dedup=True, agent_id="t", context_window=0,
                              metrics_sink=sink or InMemorySink())


def test_return_value_unchanged_when_steps_given():
    a = str(_cc().intercept_value(TEXT, source="rag", name="chunk"))
    steps = []
    b = str(_cc().intercept_value(TEXT, source="rag", name="chunk", steps=steps))
    assert a == b and len(steps) == 1 and isinstance(steps[0], ContentRecord)


def test_record_carries_packet_protection_and_no_content():
    sink = InMemorySink()
    steps = []
    _cc(sink).intercept_value(TEXT, source="llm_call", name="user_message", steps=steps)
    rec = steps[0]
    assert rec.packet_id == sink.packets[-1].packet_id
    assert rec.protect_reason == "protected: user_message"
    assert "output" not in rec.r
    assert item_outcomes(rec)["dictionary"][:2] == ("skipped", "protected: user_message")


def test_tool_log_output_records_log_collapse():
    steps = []
    _cc().intercept_value(LOG, source="tool", name="Bash", steps=steps)
    oc = item_outcomes(steps[0])
    assert oc["log_collapse"][0] == "applied" and "50 lines" in oc["log_collapse"][1]
    assert oc["dictionary"][1] == "tool output is never reworded"
    assert oc["compiler"][0] == "skipped"


def test_dedup_recorded():
    cc, steps = _cc(), []
    body = "same tool output " * 40
    cc.intercept_value(body, source="tool", name="Read", steps=steps)
    cc.intercept_value(body, source="tool", name="Read", steps=steps)
    assert [s.dedup_action for s in steps] == ["passed", "applied"]
    assert steps[1].tokens_before_dedup > steps[1].output_tokens


def test_request_id_reaches_telemetry():
    sink = InMemorySink()
    cc = _cc(sink)
    _set_current_request("11111111-1111-1111-1111-111111111111")
    try:
        cc.intercept_value("hello there", source="rag", name="c")
    finally:
        _set_current_request(None)
    cc.intercept_value("hello again", source="rag", name="c")
    assert sink.packets[-2].request_id == "11111111-1111-1111-1111-111111111111"
    assert sink.packets[-1].request_id == ""


def test_broken_steps_list_never_breaks_interception():
    class Bad(list):
        def append(self, x):
            raise RuntimeError("boom")

    assert str(_cc().intercept_value("hello world", source="rag", name="c", steps=Bad()))
