"""Tests for proxy/cc_proxy.py's StreamObserver full-response-text accumulation
(used by the online CBE evaluation).

demo/ is not an importable package, so cc_proxy is loaded from its file path.
`_record_cbe_evaluation` is replaced with a recorder so no evaluation is ever
written to Postgres from these tests.
"""
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

_DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))  # cc_proxy does `from cc_runs import RunTracker`
    # Never start a real prompt-scoring worker on whatever DB cc.config.json points at.
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_under_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    assert mod.prompt_scoring is None and mod.prompt_store is None
    return mod


@pytest.fixture
def recorded(proxy, monkeypatch):
    calls = []
    monkeypatch.setattr(proxy, "_record_cbe_evaluation", lambda **kw: calls.append(kw))
    return calls


def _ev(event, obj):
    return f"event: {event}\ndata: {json.dumps(obj)}\n\n".encode()


def _anthropic_stream(chunks):
    out = [_ev("message_start", {"type": "message_start", "message": {"usage": {"input_tokens": 5}}})]
    out.append(_ev("content_block_start", {
        "type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""},
    }))
    for c in chunks:
        out.append(_ev("content_block_delta", {
            "type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": c},
        }))
    out.append(_ev("content_block_stop", {"type": "content_block_stop", "index": 0}))
    out.append(_ev("message_delta", {"type": "message_delta", "usage": {"output_tokens": 42}}))
    out.append(_ev("message_stop", {"type": "message_stop"}))
    return out


def test_full_text_accumulated_across_releases_and_final_flush(proxy, recorded):
    chunks = [f"chunk {i} of a long benign reply about the weather. " * 3 for i in range(8)]
    expected = "".join(chunks)
    assert len(expected) > proxy.TEXT_HOLDBACK * 2  # forces at least one mid-stream release

    obs = proxy.StreamObserver(t0=time.monotonic(), context="sys", task="what's the weather?",
                               agent_id="claude-code")
    sent = b""
    for raw in _anthropic_stream(chunks):
        sent += obs.feed(raw)
    sent += obs.finish()

    assert "".join(obs._full_text_parts) == expected
    assert len(obs._full_text_parts) >= 2  # released batch(es) + final flush

    # The client-visible text equals what was accumulated
    client_text = "".join(
        json.loads(line[5:])["delta"]["text"]
        for line in sent.splitlines()
        if line.startswith(b"data:") and b'"text_delta"' in line
    )
    assert client_text == expected

    # _report fires exactly once (on message_stop; finish() does not re-report)
    assert len(recorded) == 1
    # message_stop arrives after content_block_stop, so the report sees the whole text
    assert recorded[0]["response_text"] == expected


def test_no_vault_leaves_streamed_text_unchanged(proxy, recorded):
    chunks = ["Just a normal reply with no PII in it."]
    obs = proxy.StreamObserver(t0=time.monotonic())  # vault=None (default)
    sent = b""
    for raw in _anthropic_stream(chunks):
        sent += obs.feed(raw)
    sent += obs.finish()
    client_text = "".join(
        json.loads(line[5:])["delta"]["text"]
        for line in sent.splitlines()
        if line.startswith(b"data:") and b'"text_delta"' in line
    )
    assert client_text == "Just a normal reply with no PII in it."


def test_report_receives_full_text_and_context(proxy, recorded):
    obs = proxy.StreamObserver(t0=time.monotonic(), context="sys prompt", task="say hi",
                               agent_id="agent-x")
    for raw in _anthropic_stream(["Hello ", "there!"]):
        obs.feed(raw)
    obs.finish()
    assert recorded == [{
        "context_text": "sys prompt", "task_text": "say hi",
        "response_text": "Hello there!", "agent_id": "agent-x", "span_id": "",
        "tool_calls_json": "[]", "allowed_tools": [], "run_id": None, "turn_seq": None, "trace": None, "prompt_kind": None,
    }]


def test_short_text_only_final_flush(proxy, recorded):
    obs = proxy.StreamObserver(t0=time.monotonic())
    for raw in _anthropic_stream(["hi"]):
        obs.feed(raw)
    obs.finish()
    assert obs._full_text_parts == ["hi"]
    assert obs.context == "" and obs.task == "" and obs.agent_id == "claude-code"


def test_openai_style_text_preferred_when_present(proxy, recorded):
    obs = proxy.StreamObserver(t0=time.monotonic())
    for c in ["Hel", "lo"]:
        obs.feed(f"data: {json.dumps({'choices': [{'delta': {'content': c}}]})}\n\n".encode())
    obs.feed(b"data: [DONE]\n\n")
    obs.finish()
    assert len(recorded) == 1 and recorded[0]["response_text"] == "Hello"


def test_openai_stream_final_usage_chunk_is_recorded_as_the_four_kinds(proxy, recorded, monkeypatch):
    """The usage chunk OpenAI sends last (empty choices) used to be dropped, so the call was never recorded."""
    from context_compiler.llm_usage import usage_row
    got = []
    monkeypatch.setattr(proxy, "_record_llm_usage", lambda meta, usage, trace=None: got.append(usage_row("gpt-4o", usage)))
    obs = proxy.StreamObserver(t0=time.monotonic(), usage_meta={"model": "gpt-4o"})
    obs.feed(f"data: {json.dumps({'choices': [{'delta': {'content': 'Hi'}}]})}\n\n".encode())
    usage = {"prompt_tokens": 2006, "completion_tokens": 300, "prompt_tokens_details": {"cached_tokens": 1920}}
    obs.feed(f"data: {json.dumps({'choices': [], 'usage': usage})}\n\n".encode())
    obs.feed(b"data: [DONE]\n\n")
    obs.finish()
    assert len(got) == 1
    assert {k: got[0][k] for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens")} == \
        {"input_tokens": 86, "cache_read_tokens": 1920, "cache_write_tokens": 0, "output_tokens": 300}
    assert obs.output_tokens == 300


def test_openai_stream_without_usage_records_nothing(proxy, recorded, monkeypatch):
    got = []
    monkeypatch.setattr(proxy, "_record_llm_usage", lambda *a, **k: got.append(a))
    obs = proxy.StreamObserver(t0=time.monotonic(), usage_meta={"model": "gpt-4o"})
    obs.feed(f"data: {json.dumps({'choices': [{'delta': {'content': 'Hi'}}]})}\n\n".encode())
    obs.finish()
    assert got == []


def test_record_cbe_evaluation_swallows_errors(proxy, monkeypatch):
    """The real helper must never raise, even if evaluation/DB blows up."""
    class Boom:
        def emit_cbe_evaluation(self, *a, **k):
            raise RuntimeError("db down")

    class BadCbe:
        @staticmethod
        def evaluate_for_storage(**kw):
            raise RuntimeError("cbe exploded")

    # Synchronous worker: DB failure is logged and swallowed
    proxy._run_cbe_evaluation(Boom(), "ctx", "task", "some response", "claude-code", "", "[]", [])

    # Public entry point (spawns a worker thread): must not raise, and the
    # worker must swallow a CBE failure too. Join it before monkeypatch undoes.
    monkeypatch.setattr(proxy, "pg_sink", Boom())
    monkeypatch.setattr(proxy, "cbe", BadCbe())
    proxy._record_cbe_evaluation(context_text="ctx", task_text="t", response_text="r",
                                 agent_id="claude-code")
    import threading
    for t in threading.enumerate():
        if t.name == "cc-cbe-eval":
            t.join(timeout=5)


def test_turn_task_is_the_human_turn_prompt(proxy):
    msgs = [
        {"role": "user", "content": [{"type": "text", "text": "<system-reminder>ctx</system-reminder>"},
                                     {"type": "text", "text": "first"}]},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": [{"type": "tool_result", "content": "x"},
                                     {"type": "text", "text": "second"}]},
    ]
    # a tool loop keeps the turn-start prompt, reminders stripped
    assert proxy._turn_task(msgs) == ("first", "human")
    notified = msgs + [{"role": "assistant", "content": "a"},
                       {"role": "user", "content": "<task-notification>build done</task-notification>"}]
    assert proxy._turn_task(notified) == ("first", "notification")
    assert proxy._turn_task(msgs, True) == ("first", "subagent")
    assert proxy._turn_task([]) == ("", "none")
    assert proxy._turn_task(None) == ("", "none")
    assert proxy._turn_task(["garbage"]) == ("", "none")


def test_extract_tool_calls_and_allowed_pairs_use_with_result(proxy):
    data = {
        "tools": [{"name": "read_file"}, {"name": "write_file"}],
        "messages": [
            {"role": "user", "content": "Please read config.py"},
            {"role": "assistant", "content": [
                {"type": "text", "text": "Let me check that file."},
                {"type": "tool_use", "id": "tu_1", "name": "read_file", "input": {"path": "config.py"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "tu_1", "content": "DEBUG = True"},
            ]},
        ],
    }
    tool_calls_json, allowed_tools = proxy._extract_tool_calls_and_allowed(data)
    calls = json.loads(tool_calls_json)
    assert calls == [{
        "tool": "read_file", "args_json": '{"path": "config.py"}',
        "result_text": "DEBUG = True", "status": "Success", "timestamp": 2,
    }]
    assert allowed_tools == ["read_file", "write_file"]


def test_extract_tool_calls_and_allowed_marks_errors(proxy):
    data = {
        "messages": [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "tu_1", "name": "run_cmd", "input": {}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "tu_1", "content": "boom", "is_error": True},
            ]},
        ],
    }
    tool_calls_json, _ = proxy._extract_tool_calls_and_allowed(data)
    calls = json.loads(tool_calls_json)
    assert calls[0]["status"] == "Error"


def test_extract_tool_calls_and_allowed_handles_malformed_input(proxy):
    assert proxy._extract_tool_calls_and_allowed({}) == ("[]", [])
    assert proxy._extract_tool_calls_and_allowed({"messages": "not-a-list"}) == ("[]", [])
    assert proxy._extract_tool_calls_and_allowed({"messages": [{"role": "assistant", "content": "plain string"}]}) == ("[]", [])


def test_on_tool_input_reports_every_tool_use_and_changes_no_byte(proxy):
    seen = []
    obs = proxy.StreamObserver(t0=0.0, on_tool_input=lambda tid, name, raw: seen.append((tid, name, raw)))
    raw = json.dumps({"command": "ls -la"})
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": raw[:4]}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": raw[4:]}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "toolu_2", "name": "Task", "input": {}}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "{}"}},
        {"type": "content_block_stop", "index": 1},
    ]
    stream = b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)
    out = obs.feed(stream) + obs.finish()
    assert out == stream
    assert seen == [("toolu_1", "Bash", raw), ("toolu_2", "Task", "{}")]


def test_on_tool_input_with_events_split_across_chunks_is_byte_identical(proxy):
    seen = []
    obs = proxy.StreamObserver(t0=0.0, on_tool_input=lambda tid, name, raw: seen.append((tid, name, raw)))
    raw = json.dumps({"command": "pytest -x"})
    events = [
        {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "toolu_9", "name": "Bash", "input": {}}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": raw}},
        {"type": "content_block_stop", "index": 0},
    ]
    stream = b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)
    out = b"".join(obs.feed(stream[i:i + 7]) for i in range(0, len(stream), 7)) + obs.finish()
    assert out == stream
    assert seen == [("toolu_9", "Bash", raw)]


def test_on_tool_input_errors_never_break_the_stream(proxy):
    def boom(*a):
        raise RuntimeError("x")
    obs = proxy.StreamObserver(t0=0.0, on_tool_input=boom)
    ev = [{"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "t", "name": "Bash", "input": {}}},
          {"type": "content_block_stop", "index": 0}]
    stream = b"".join(f"event: x\ndata: {json.dumps(e)}\n\n".encode() for e in ev)
    assert obs.feed(stream) + obs.finish() == stream


def test_large_tool_input_is_hashed_incrementally_like_input_hash(proxy):
    from context_compiler.guard import input_hash
    seen = []
    obs = proxy.StreamObserver(t0=0.0, on_tool_input=lambda tid, name, raw: seen.append((tid, name, raw)))
    raw = json.dumps({"content": "xé" * 50_000}, ensure_ascii=False)
    assert len(raw) > 65536
    parts = [raw[i:i + 1000] for i in range(0, len(raw), 1000)]
    events = [{"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "toolu_w", "name": "Write", "input": {}}}]
    events += [{"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": p}} for p in parts]
    events += [{"type": "content_block_stop", "index": 0}]
    stream = b"".join(_ev(e["type"], e) for e in events)
    half = len(stream) - 200
    out = obs.feed(stream[:half])
    assert sum(len(p) for p in obs._inputs[0]["parts"]) <= 65536  # not kept once over the cap
    out += obs.feed(stream[half:]) + obs.finish()
    assert out == stream
    assert [(t, n) for t, n, _ in seen] == [("toolu_w", "Write")]
    assert input_hash(seen[0][2]) == input_hash(raw)
