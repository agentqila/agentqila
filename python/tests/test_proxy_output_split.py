"""The proxy measures thinking / tool / text output bytes per call and records the output split and the harness.

No network and no database: streams are fed to StreamObserver directly and the row is captured by a fake sink.
"""
from __future__ import annotations

import json
import threading
import time

from test_cc_proxy_stream_observer import proxy, recorded  # noqa: F401  (fixtures that load cc_proxy)

UA = "claude-cli/2.0.1 (external, cli)"


def _ev(obj):
    return f"event: {obj['type']}\ndata: {json.dumps(obj)}\n\n".encode()


def _anthropic_events(think="", text="", tool_json="", redacted=False, final_usage=True, out=100):
    ev = [{"type": "message_start", "message": {"usage": {"input_tokens": 5, "output_tokens": 1}}}]
    i = 0
    if redacted:
        ev.append({"type": "content_block_start", "index": i, "content_block": {"type": "redacted_thinking", "data": "x"}})
        ev.append({"type": "content_block_stop", "index": i})
        i += 1
    if think:
        ev.append({"type": "content_block_start", "index": i, "content_block": {"type": "thinking", "thinking": ""}})
        for k in range(0, len(think), 7):
            ev.append({"type": "content_block_delta", "index": i,
                       "delta": {"type": "thinking_delta", "thinking": think[k:k + 7]}})
        ev.append({"type": "content_block_delta", "index": i, "delta": {"type": "signature_delta", "signature": "sig"}})
        ev.append({"type": "content_block_stop", "index": i})
        i += 1
    if text:
        ev.append({"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}})
        for k in range(0, len(text), 5):
            ev.append({"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": text[k:k + 5]}})
        ev.append({"type": "content_block_stop", "index": i})
        i += 1
    if tool_json:
        ev.append({"type": "content_block_start", "index": i,
                   "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}})
        for k in range(0, len(tool_json), 6):
            ev.append({"type": "content_block_delta", "index": i,
                       "delta": {"type": "input_json_delta", "partial_json": tool_json[k:k + 6]}})
        ev.append({"type": "content_block_stop", "index": i})
    if final_usage:
        ev.append({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": out}})
        ev.append({"type": "message_stop"})
    return [_ev(e) for e in ev]


def _run(proxy, chunks, family="anthropic", model="claude-sonnet-5-5", ua=UA, monkeypatch=None, finish=True):
    """Feed the chunks, return (bytes sent to the client, the usage row the sink received or None)."""
    rows, got = [], threading.Event()

    class Sink:
        def emit_llm_usage(self, row):
            rows.append(dict(row))
            got.set()

    monkeypatch.setattr(proxy, "pg_sink", Sink())
    meta = {"route": "messages", "model": model, "family": family, "user_agent": ua}
    obs = proxy.StreamObserver(t0=time.monotonic(), usage_meta=meta, openai_chat=family == "openai_chat",
                               responses=family == "openai_responses")
    sent = b"".join(obs.feed(c) for c in chunks)
    if finish:
        sent += obs.finish()
    got.wait(0.5)
    time.sleep(0.05)
    return sent, (rows[0] if rows else None), obs


THINK = "Let me think about this carefully. " * 6
TEXT = "Here is the answer you asked for, with some detail. " * 3
TOOL = json.dumps({"command": "ls -la /tmp", "description": "list the temp folder"}, separators=(",", ":"))


def test_anthropic_stream_thinking_text_tool(proxy, recorded, monkeypatch):
    chunks = _anthropic_events(THINK, TEXT, TOOL, out=400)
    sent, row, obs = _run(proxy, chunks, monkeypatch=monkeypatch)
    assert obs._blocks == {"thinking": len(THINK.encode()), "text": len(TEXT.encode()),
                           "tool": len(TOOL.encode()), "thinking_seen": True}
    assert row["output_split_basis"] == "estimated"
    assert row["thinking_tokens"] > 0 and row["text_tokens"] > 0 and row["tool_tokens"] > 0
    assert row["thinking_tokens"] + row["text_tokens"] + row["tool_tokens"] == row["output_tokens"] == 400
    assert row["harness"] == "claude-code"
    with monkeypatch.context() as m:  # what the client gets is what it got before measuring existed
        m.setattr(proxy.StreamObserver, "_measure", lambda self, obj: None)
        base, _r, _o = _run(proxy, chunks, monkeypatch=m)
    assert sent == base


def test_redacted_thinking_sets_seen(proxy, recorded, monkeypatch):
    chunks = _anthropic_events(text=TEXT, redacted=True, out=300)
    _sent, row, obs = _run(proxy, chunks, monkeypatch=monkeypatch)
    assert obs._blocks["thinking_seen"] is True and obs._blocks["thinking"] == 0
    assert row["thinking_tokens"] > 0  # the residual of the billed output is thinking


def test_json_reply_matches_stream(proxy, recorded, monkeypatch):
    chunks = _anthropic_events(THINK, TEXT, TOOL, redacted=True, out=400)
    _s, streamed, obs = _run(proxy, chunks, monkeypatch=monkeypatch)
    body = {"content": [
        {"type": "redacted_thinking", "data": "x"},
        {"type": "thinking", "thinking": THINK, "signature": "sig"},
        {"type": "text", "text": TEXT},
        {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": json.loads(TOOL)},
    ], "usage": {"input_tokens": 5, "output_tokens": 400}}
    blocks = proxy._blocks_of_json_reply(body)
    assert blocks == obs._blocks
    rows = []

    class Sink:
        def emit_llm_usage(self, row):
            rows.append(dict(row))

    monkeypatch.setattr(proxy, "pg_sink", Sink())
    proxy._record_llm_usage({"route": "messages", "model": "claude-sonnet-5-5", "family": "anthropic",
                             "user_agent": UA, "output_blocks": blocks}, body["usage"])
    time.sleep(0.2)
    keys = ("thinking_tokens", "text_tokens", "tool_tokens", "output_split_basis", "harness")
    assert {k: rows[0][k] for k in keys} == {k: streamed[k] for k in keys}
    # an empty tool input streams as no partial_json: the same zero bytes
    assert proxy._blocks_of_json_reply({"content": [{"type": "tool_use", "id": "t", "name": "X", "input": {}}]})["tool"] == 0


def test_cut_stream_has_no_split(proxy, recorded, monkeypatch):
    chunks = _anthropic_events(THINK, TEXT, final_usage=False)
    _s, row, obs = _run(proxy, chunks, monkeypatch=monkeypatch)
    assert row is not None  # the call is still recorded, from the usage seen so far
    for k in ("thinking_tokens", "text_tokens", "tool_tokens", "output_split_basis"):
        assert k not in row
    # an estimated Responses row (interrupted stream) carries no split either
    rows = []

    class Sink:
        def emit_llm_usage(self, r):
            rows.append(dict(r))

    monkeypatch.setattr(proxy, "pg_sink", Sink())
    proxy._record_llm_usage({"route": "create", "model": "gpt-5", "family": "openai_responses",
                             "output_blocks": proxy._new_blocks()}, {"input_tokens": 1, "output_tokens": 2},
                            estimated=True)
    time.sleep(0.2)
    assert rows[0]["estimated"] is True and "output_split_basis" not in rows[0] and "harness" not in rows[0]


def test_openai_chat_reasoning_exact(proxy, recorded, monkeypatch):
    chunks = [f"data: {json.dumps(o)}\n\n".encode() for o in (
        {"choices": [{"delta": {"content": "Hello"}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "f", "arguments": "{\"a\":"}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]}}]},
        {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 200,
                                  "completion_tokens_details": {"reasoning_tokens": 120}}},
    )] + [b"data: [DONE]\n\n"]
    sent, row, obs = _run(proxy, chunks, family="openai_chat", model="o4-mini", monkeypatch=monkeypatch)
    assert obs._blocks == {"thinking": 0, "text": 5, "tool": 7, "thinking_seen": False}
    assert row["output_split_basis"] == "reported" and row["thinking_tokens"] == 120
    assert row["text_tokens"] + row["tool_tokens"] == 80
    assert row["harness"] == "claude-code"


def test_responses_reasoning_exact(proxy, recorded, monkeypatch):
    done = {"type": "response.completed", "response": {"id": "resp_1", "usage": {
        "input_tokens": 10, "output_tokens": 300, "output_tokens_details": {"reasoning_tokens": 250}}}}
    ev = [{"type": "response.output_text.delta", "delta": "Hi there"},
          {"type": "response.function_call_arguments.delta", "delta": "{\"x\":1}"},
          {"type": "response.reasoning_summary_text.delta", "delta": "ignored"}, done]
    _s, row, obs = _run(proxy, [_ev(e) for e in ev], family="openai_responses", model="gpt-5", monkeypatch=monkeypatch)
    assert obs._blocks["text"] == 8 and obs._blocks["tool"] == 7
    assert row["output_split_basis"] == "reported" and row["thinking_tokens"] == 250
    assert row["thinking_tokens"] + row["text_tokens"] + row["tool_tokens"] == 300


def test_split_error_fails_open(proxy, recorded, monkeypatch):
    import context_compiler.llm_usage as lu

    def boom(*a, **k):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(lu, "output_split", boom)
    chunks = _anthropic_events(THINK, TEXT, out=100)
    sent, row, _obs = _run(proxy, chunks, monkeypatch=monkeypatch)
    assert row["output_tokens"] == 100 and row["input_tokens"] == 5  # the usage row is intact
    for k in ("thinking_tokens", "text_tokens", "tool_tokens", "output_split_basis"):
        assert k not in row
    # a measuring error costs the split only
    monkeypatch.undo()
    monkeypatch.setattr(proxy, "_nbytes", boom)
    _s, row, _o = _run(proxy, chunks, monkeypatch=monkeypatch)
    assert row["output_tokens"] == 100


def test_oversized_basis_truncated():
    from context_compiler.metrics.postgres import PostgresSink

    seen = {}

    class Conn:
        def execute(self, sql, row):
            seen.update(row)

        def commit(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Pool:
        def connection(self):
            return Conn()

    sink = PostgresSink.__new__(PostgresSink)
    sink._pool = Pool()
    sink.emit_llm_usage({"model": "m", "input_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0,
                         "output_tokens": 1, "output_split_basis": "x" * 40, "harness": "h" * 99})
    assert seen["output_split_basis"] == "x" * 12 and seen["harness"] == "h" * 16


def test_gate_withheld_stream_has_no_split(proxy, recorded, monkeypatch):
    chunks = _anthropic_events(THINK, TEXT, TOOL, out=400)
    rows, got = [], threading.Event()

    class Sink:
        def emit_llm_usage(self, row):
            rows.append(dict(row))
            got.set()

    monkeypatch.setattr(proxy, "pg_sink", Sink())
    meta = {"route": "messages", "model": "claude-sonnet-5-5", "family": "anthropic", "user_agent": UA}
    obs = proxy.StreamObserver(t0=time.monotonic(), usage_meta=meta)
    obs._gate_withheld = ["Bash"]  # the gate withheld a call this stream carried
    for c in chunks:
        obs.feed(c)
    obs.finish()
    got.wait(1)
    assert rows and rows[0]["output_tokens"] == 400
    assert "output_split_basis" not in rows[0] and "thinking_tokens" not in rows[0]
    assert "output_blocks" not in meta


def test_gate_withheld_json_has_no_split(proxy):
    body = {"content": [{"type": "text", "text": "hi"}], "usage": {"output_tokens": 5}}
    assert proxy._reply_blocks(body, True) is None
    assert proxy._reply_blocks(body, False)["text"] == 2


# --- Task 11 (time analytics): measured thinking / answer / tool-request time from streamed block timestamps ---

def _clock(monkeypatch, proxy, times):
    """Inject the block clock: each timed delta reads the next time."""
    it = iter(times)
    monkeypatch.setattr(proxy, "_now", lambda: next(it))


def _timed_anthropic(cut=False):
    ev = [{"type": "message_start", "message": {"usage": {"input_tokens": 5, "output_tokens": 1}}},
          {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
          {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hmm "}},
          {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "ok"}},
          {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "s"}},
          {"type": "content_block_stop", "index": 0}]
    if not cut:
        ev += [{"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
               {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hel"}},
               {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "lo"}},
               {"type": "content_block_stop", "index": 1},
               {"type": "content_block_start", "index": 2,
                "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}},
               {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": "{\"a\""}},
               {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": ":1}"}},
               {"type": "content_block_stop", "index": 2},
               {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 50}},
               {"type": "message_stop"}]
    return [_ev(e) for e in ev]


T4 = ("thinking_ms", "answer_ms", "tool_request_ms", "output_timing_basis")


def test_stream_block_timing(proxy, recorded, monkeypatch):
    _clock(monkeypatch, proxy, [0.1, 1.1, 1.2, 1.5, 1.6, 1.7])
    sent, row, _o = _run(proxy, _timed_anthropic(), monkeypatch=monkeypatch)
    assert {k: row.get(k) for k in T4} == {"thinking_ms": 1000, "answer_ms": 300, "tool_request_ms": 100,
                                           "output_timing_basis": "measured"}
    with monkeypatch.context() as m:  # bytes to the client unchanged by timing
        m.setattr(proxy.StreamObserver, "_time_event", lambda self, obj: None)
        base, _r, _x = _run(proxy, _timed_anthropic(), monkeypatch=m)
    assert sent == base


def test_stream_block_timing_sums_blocks_of_one_kind(proxy, recorded, monkeypatch):
    # two text blocks: (0.0 -> 0.2) + (1.0 -> 1.5) = 700 ms, not first-to-last 1500 ms
    ev = [{"type": "message_start", "message": {"usage": {"input_tokens": 5, "output_tokens": 1}}}]
    for i in (0, 1):
        ev += [{"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}},
               {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": "a"}},
               {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": "b"}},
               {"type": "content_block_stop", "index": i}]
    ev += [{"type": "message_delta", "delta": {}, "usage": {"output_tokens": 9}}, {"type": "message_stop"}]
    _clock(monkeypatch, proxy, [0.0, 0.2, 1.0, 1.5])
    _s, row, _o = _run(proxy, [_ev(e) for e in ev], monkeypatch=monkeypatch)
    assert (row.get("thinking_ms"), row.get("answer_ms"), row.get("tool_request_ms")) == (0, 700, 0)


def test_cut_stream_thinking_counts_what_was_seen(proxy, recorded, monkeypatch):
    _clock(monkeypatch, proxy, [0.1, 1.1])
    _s, row, _o = _run(proxy, _timed_anthropic(cut=True), monkeypatch=monkeypatch)
    assert {k: row.get(k) for k in T4} == {"thinking_ms": 1000, "answer_ms": 0, "tool_request_ms": 0,
                                           "output_timing_basis": "measured"}


def test_responses_stream_block_timing(proxy, recorded, monkeypatch):
    done = {"type": "response.completed", "response": {"id": "resp_1", "usage": {"input_tokens": 10, "output_tokens": 30}}}
    ev = [{"type": "response.output_item.added", "output_index": 0, "item": {"type": "reasoning"}},
          {"type": "response.reasoning_summary_text.delta", "output_index": 0, "delta": "think"},
          {"type": "response.reasoning_summary_text.delta", "output_index": 0, "delta": "more"},
          {"type": "response.output_item.added", "output_index": 1, "item": {"type": "message"}},
          {"type": "response.output_text.delta", "output_index": 1, "delta": "Hi"},
          {"type": "response.output_text.delta", "output_index": 1, "delta": " there"},
          {"type": "response.output_item.added", "output_index": 2, "item": {"type": "function_call"}},
          {"type": "response.function_call_arguments.delta", "output_index": 2, "delta": "{\"x\""},
          {"type": "response.function_call_arguments.delta", "output_index": 2, "delta": ":1}"}, done]
    _clock(monkeypatch, proxy, [0.0, 0.5, 0.6, 0.8, 0.9, 0.95])
    _s, row, _o = _run(proxy, [_ev(e) for e in ev], family="openai_responses", model="gpt-5", monkeypatch=monkeypatch)
    assert {k: row.get(k) for k in T4} == {"thinking_ms": 500, "answer_ms": 200, "tool_request_ms": 50,
                                           "output_timing_basis": "measured"}


def test_openai_chat_stream_records_no_timing(proxy, recorded, monkeypatch):
    chunks = [f"data: {json.dumps(o)}\n\n".encode() for o in (
        {"choices": [{"delta": {"content": "Hel"}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "f", "arguments": "{}"}}]}}]},
        {"choices": [{"delta": {"content": "lo"}}]},
        {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 20}},
    )] + [b"data: [DONE]\n\n"]
    _clock(monkeypatch, proxy, [2.0, 2.4])
    _s, row, _o = _run(proxy, chunks, family="openai_chat", model="o4-mini", monkeypatch=monkeypatch)
    # chat completions: a reasoning model's thinking hides in TTFT, so nothing is 'measured': all four NULL
    assert row["output_tokens"] == 20 and all(k not in row for k in T4)


def test_server_tool_use_blocks_are_timed_per_block(proxy, recorded, monkeypatch):
    # two server_tool_use blocks (0.0 -> 0.1) and (2.0 -> 2.3): 400 ms, the 1.9 s gap between them not counted
    ev = [{"type": "message_start", "message": {"usage": {"input_tokens": 5, "output_tokens": 1}}}]
    for i in (0, 1):
        ev += [{"type": "content_block_start", "index": i,
                "content_block": {"type": "server_tool_use", "id": f"srvtoolu_{i}", "name": "web_search", "input": {}}},
               {"type": "content_block_delta", "index": i, "delta": {"type": "input_json_delta", "partial_json": "{\"q\""}},
               {"type": "content_block_delta", "index": i, "delta": {"type": "input_json_delta", "partial_json": ":1}"}},
               {"type": "content_block_stop", "index": i}]
    ev += [{"type": "message_delta", "delta": {}, "usage": {"output_tokens": 9}}, {"type": "message_stop"}]
    _clock(monkeypatch, proxy, [0.0, 0.1, 2.0, 2.3])
    _s, row, _o = _run(proxy, [_ev(e) for e in ev], monkeypatch=monkeypatch)
    assert (row.get("tool_request_ms"), row.get("output_timing_basis")) == (400, "measured")


def test_responses_custom_tool_call_is_tool_time(proxy, recorded, monkeypatch):
    done = {"type": "response.completed", "response": {"id": "resp_2", "usage": {"input_tokens": 10, "output_tokens": 30}}}
    item = {"type": "custom_tool_call", "name": "apply_patch"}
    ev = [{"type": "response.output_item.added", "output_index": 0, "item": item},
          {"type": "response.custom_tool_call_input.delta", "output_index": 0, "delta": "*** Begin"},
          {"type": "response.custom_tool_call_input.delta", "output_index": 0, "delta": " Patch"},
          {"type": "response.output_item.added", "output_index": 1, "item": item},
          {"type": "response.custom_tool_call_input.delta", "output_index": 1, "delta": "x"},
          {"type": "response.custom_tool_call_input.delta", "output_index": 1, "delta": "y"}, done]
    _clock(monkeypatch, proxy, [0.0, 0.25, 1.0, 1.05])
    _s, row, _o = _run(proxy, [_ev(e) for e in ev], family="openai_responses", model="gpt-5", monkeypatch=monkeypatch)
    assert {k: row.get(k) for k in T4} == {"thinking_ms": 0, "answer_ms": 0, "tool_request_ms": 300,
                                           "output_timing_basis": "measured"}


def test_timing_error_leaves_columns_null_and_records(proxy, recorded, monkeypatch):
    def boom():
        raise RuntimeError("secret detail")

    monkeypatch.setattr(proxy, "_now", boom)
    _s, row, _o = _run(proxy, _timed_anthropic(), monkeypatch=monkeypatch)
    assert row["output_tokens"] == 50 and row["output_split_basis"] == "estimated"  # call and split intact
    assert all(k not in row for k in T4)
    # a failing Rust mapping also leaves them out
    import context_compiler._core as core
    monkeypatch.undo()

    def bad(_s):
        raise ValueError("x")

    monkeypatch.setattr(core, "output_timing", bad)
    _clock(monkeypatch, proxy, [0.1, 1.1, 1.2, 1.5, 1.6, 1.7])
    _s, row, _o = _run(proxy, _timed_anthropic(), monkeypatch=monkeypatch)
    assert row["output_tokens"] == 50 and all(k not in row for k in T4)


def test_json_reply_has_no_timing(proxy, recorded, monkeypatch):
    rows = []

    class Sink:
        def emit_llm_usage(self, row):
            rows.append(dict(row))

    monkeypatch.setattr(proxy, "pg_sink", Sink())
    body = {"content": [{"type": "text", "text": "hi"}], "usage": {"input_tokens": 1, "output_tokens": 5}}
    proxy._record_llm_usage({"route": "messages", "model": "claude-sonnet-5-5", "family": "anthropic",
                             "user_agent": UA, "output_blocks": proxy._reply_blocks(body, False)}, body["usage"])
    time.sleep(0.2)
    assert all(k not in rows[0] for k in T4)


def test_sink_writes_timing_only_when_measured():
    from context_compiler.metrics.postgres import PostgresSink

    seen = []

    class Conn:
        def execute(self, sql, row):
            seen.append((sql, dict(row)))

        def commit(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Pool:
        def connection(self):
            return Conn()

    sink = PostgresSink.__new__(PostgresSink)
    sink._pool = Pool()
    base = {"model": "m", "input_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 1}
    sink.emit_llm_usage(dict(base))
    sink.emit_llm_usage({**base, "thinking_ms": 1000, "answer_ms": 300, "tool_request_ms": 100,
                         "output_timing_basis": "measured"})
    assert "thinking_ms" not in seen[0][0]
    assert "output_timing_basis" in seen[1][0] and seen[1][1]["thinking_ms"] == 1000
