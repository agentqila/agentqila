"""The proxy classifies each request's newest tool results once, before compression, with gap and proposer."""
import json
import time
import uuid

import pytest

from proxy_session import Sink, load_proxy, start
from context_compiler.trace import TraceWriter

REJECT = ("The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it was a file edit, "
          "the new_string was NOT written to the file). STOP what you are doing and wait for the user to tell you "
          "how to proceed.")
SESSION = str(uuid.uuid4())
HDR = {"x-claude-code-session-id": SESSION}
FIRST = {"model": "claude-opus-5-5", "max_tokens": 64, "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
         "messages": [{"role": "user", "content": "clean the build"}]}
SECOND = {**FIRST, "messages": FIRST["messages"] + [
    {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_r1", "name": "Bash",
                                       "input": {"command": "rm -rf build"}}]},
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_r1", "is_error": True, "content": REJECT},
                                 {"type": "text", "text": "[Request interrupted by user for tool use]"}]}]}


@pytest.fixture(scope="module")
def proxy():
    return load_proxy("cc_proxy_tool_decisions_test")


@pytest.fixture
def live(proxy, monkeypatch):
    sink = Sink()
    s = start(proxy, monkeypatch, TraceWriter(sink))
    yield proxy, s, sink
    s.close()


def test_rejection_is_recorded_once_with_gap_and_proposer(live):
    proxy, s, sink = live
    assert s.post(FIRST, headers=HDR)[0] == 200
    assert s.settle(1)
    first_request = sink.rows[0]["request_id"]
    assert s.post(SECOND, headers=HDR)[0] == 200
    assert s.post(SECOND, headers=HDR)[0] == 200  # sent again: not counted twice
    assert s.settle(3)
    (d,) = sink.decisions
    assert d["outcome"] == "rejected_user" and d["interrupted"] is True and d["command_class"] == "rm"
    assert d["gap_ms"] is not None and d["gap_ms"] >= 0 and d["prev_request_id"] == first_request
    steps = [r for r in sink.rows if r["component"] == "tool_decisions"]
    assert [r["action"] for r in steps] == ["skipped", "warned", "skipped"]
    assert "rm -rf" not in json.dumps(sink.decisions)


def test_count_tokens_is_never_classified(live):
    proxy, s, sink = live
    assert s.post(SECOND, headers=HDR, path="/v1/messages/count_tokens")[0] == 200
    assert s.settle(1)
    assert sink.decisions == [] and not [r for r in sink.rows if r["component"] == "tool_decisions"]


def _spy(proxy, monkeypatch):
    calls = []
    real = proxy.tool_decisions_step

    def spy(*a, **k):
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(proxy, "tool_decisions_step", spy)
    return calls


def test_switched_off_nothing_is_classified_stored_or_traced(live, monkeypatch):
    proxy, s, sink = live
    monkeypatch.setattr(proxy, "TOOL_DECISIONS_ENABLED", False)
    calls = _spy(proxy, monkeypatch)
    assert s.post(FIRST, headers=HDR)[0] == 200 and s.post(SECOND, headers=HDR)[0] == 200
    assert s.settle(2)
    assert calls == [] and sink.decisions == []
    assert not [r for r in sink.rows if r["component"] == "tool_decisions"]
    assert {r["component"] for r in sink.rows} >= {"provider_policy", "forward"}  # the rest of the trace is kept


def test_the_switch_reads_its_environment_variable(monkeypatch):
    monkeypatch.setenv("CC_PROXY_TOOL_DECISIONS", "0")
    assert load_proxy("cc_proxy_tool_decisions_off_test").TOOL_DECISIONS_ENABLED is False
    monkeypatch.setenv("CC_PROXY_TOOL_DECISIONS", "")
    assert load_proxy("cc_proxy_tool_decisions_on_test").TOOL_DECISIONS_ENABLED is True


def test_without_a_writer_the_classifier_never_runs(live, monkeypatch):
    proxy, s, sink = live
    calls = _spy(proxy, monkeypatch)
    monkeypatch.setattr(proxy, "trace_writer", None)
    assert s.post(SECOND, headers=HDR)[0] == 200
    assert s.post(SECOND, headers=HDR)[0] == 200
    end = time.monotonic() + 5  # `handled` is appended after the response is sent: wait for it
    while len(s.handled) < 2 and time.monotonic() < end:
        time.sleep(0.01)
    assert len(s.handled) == 2 and calls == []


def test_tracing_off_and_no_run_still_writes_the_rows(live, monkeypatch):
    proxy, s, sink = live
    monkeypatch.setattr(proxy, "TRACE_ENABLED", False)
    monkeypatch.setattr(proxy, "_resolve_run", lambda *a, **k: None)
    assert s.post(FIRST, headers=HDR)[0] == 200 and s.post(SECOND, headers=HDR)[0] == 200
    assert s.settle(2)
    (d,) = sink.decisions
    assert d["outcome"] == "rejected_user" and d["run_id"] is None and d["gap_ms"] is not None
    assert sink.rows == []  # tracing off: no trace steps


def test_a_failed_response_starts_no_gap(live, monkeypatch):
    import proxy_session

    def overloaded(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        out = json.dumps({"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}).encode()
        self.send_response(529)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    proxy, s, sink = live
    with monkeypatch.context() as m:
        m.setattr(proxy_session.Upstream, "do_POST", overloaded)
        assert s.post(FIRST, headers=HDR)[0] == 529
    assert s.post(SECOND, headers=HDR)[0] == 200
    assert s.settle(2)
    (d,) = sink.decisions
    assert d["gap_ms"] is None and d["prev_request_id"] is None  # measured only from a delivered response


def test_status_reports_the_switch(live, monkeypatch):
    proxy, s, sink = live
    st = json.loads(s.get("/__cc_status")[1])
    assert st["tool_decisions"] == {"enabled": True, "recording": True, "exported": False} and "guard_enabled" in st
    monkeypatch.setattr(proxy, "TOOL_DECISIONS_ENABLED", False)
    assert json.loads(s.get("/__cc_status")[1])["tool_decisions"] == {"enabled": False, "recording": False,
                                                                           "exported": False}
