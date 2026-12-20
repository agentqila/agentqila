"""The proxy assigns runs: session runs, linked subagent runs, fallback runs (fake upstream)."""
import http.client
import importlib.util
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from context_compiler import ContextInterceptor
from context_compiler.metrics.memory import InMemorySink
from context_compiler.runs import SESSION_HEADERS, RunIdentity, child_run_id, fallback_run_id
from context_compiler.trace import TraceWriter

_DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"
SESSION = "3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c01"
META = {"user_id": "user_" + "ab" * 32 + "_account_0e6f3a2b-1c4d-4e5f-8a9b-0c1d2e3f4a5b_session_" + SESSION}
PROMPT = "Investigate why the release script fails"
TOOLS = [{"name": "Bash", "input_schema": {"type": "object"}}, {"name": "Task", "input_schema": {"type": "object"}}]


def _sse(events):
    return "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in events).encode()


START = ("message_start", {"type": "message_start", "message": {
    "id": "m", "type": "message", "role": "assistant", "content": [], "model": "claude-opus-5-5",
    "usage": {"input_tokens": 12, "cache_read_input_tokens": 3000, "output_tokens": 1}}})
STOP = [("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}}),
        ("message_stop", {"type": "message_stop"})]


def tool_sse(tool_id="toolu_T1", prompt=PROMPT, broken=False):
    inp = json.dumps({"description": "investigate", "prompt": prompt, "subagent_type": "general-purpose"})
    if broken:
        inp = inp[:-3]
    half = len(inp) // 2
    return _sse([START,
                 ("content_block_start", {"type": "content_block_start", "index": 0,
                                          "content_block": {"type": "tool_use", "id": tool_id, "name": "Task", "input": {}}}),
                 ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                          "delta": {"type": "input_json_delta", "partial_json": inp[:half]}}),
                 ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                          "delta": {"type": "input_json_delta", "partial_json": inp[half:]}}),
                 ("content_block_stop", {"type": "content_block_stop", "index": 0}), *STOP])


TEXT_SSE = _sse([START,
                 ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                 ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "pong"}}),
                 ("content_block_stop", {"type": "content_block_stop", "index": 0}), *STOP])
REPLY = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
         "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn",
         "usage": {"input_tokens": 12, "cache_read_input_tokens": 3000, "cache_creation_input_tokens": 0, "output_tokens": 5}}


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_runs_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


class _Up(BaseHTTPRequestHandler):
    bodies, headers_seen, next_sse = [], [], []

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _Up.bodies.append(raw)
        _Up.headers_seen.append({k.lower(): v for k, v in self.headers.items()})
        stream = bool(json.loads(raw).get("stream"))
        out = (_Up.next_sse.pop(0) if _Up.next_sse else TEXT_SSE) if stream else json.dumps(REPLY).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


class Sink:
    def __init__(self):
        self.rows, self.runs = [], []

    def emit_trace_steps(self, rows):
        self.rows.extend(rows)

    def emit_run(self, d):
        self.runs.append(d)


class FakePg:
    def __init__(self):
        self.usage = []

    def emit_llm_usage(self, row):
        self.usage.append(row)


@pytest.fixture
def live(proxy, monkeypatch):
    up = ThreadingHTTPServer(("localhost", 0), _Up)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    cc = ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=True, guardrails=True,
                            redact_pii=True, on_secrets="block", agent_id="claude-code", metrics_sink=InMemorySink(),
                            context_window=0)
    sink, pg = Sink(), FakePg()
    monkeypatch.setattr(proxy, "cc", cc)
    monkeypatch.setattr(proxy, "tracker", proxy.RunTracker(cc))
    monkeypatch.setattr(proxy, "run_identity", RunIdentity())
    monkeypatch.setattr(proxy, "ANTHROPIC_API", "%s:%d" % up.server_address[:2])
    monkeypatch.setattr(proxy, "UPSTREAM_SCHEME", "http")
    monkeypatch.setattr(proxy, "trace_writer", TraceWriter(sink))
    monkeypatch.setattr(proxy, "pg_sink", pg)
    monkeypatch.setattr(proxy, "cbe", None)
    monkeypatch.setattr(proxy, "_config_rules_error", None)
    monkeypatch.setattr(proxy, "VAULT_ENABLED", False)
    monkeypatch.setattr(proxy, "TRACE_ENABLED", True)
    handled = []
    real = proxy.CCProxyHandler.do_POST

    def counted(self):
        try:
            real(self)
        finally:
            handled.append(1)

    monkeypatch.setattr(proxy.CCProxyHandler, "do_POST", counted)
    srv = ThreadingHTTPServer(("localhost", 0), proxy.CCProxyHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _Up.bodies.clear()
    _Up.headers_seen.clear()
    _Up.next_sse.clear()
    proxy._test_handled = handled
    yield proxy, srv.server_address[:2], sink, pg
    srv.shutdown()
    up.shutdown()


def _wait(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while not pred() and time.monotonic() < end:
        time.sleep(0.01)
    return pred()


def _settled(proxy, n):
    return _wait(lambda: len(proxy._test_handled) >= n and proxy.trace_writer.drain(0))


def _post(addr, payload, session=True, path="/v1/messages"):
    hdr = {"Content-Type": "application/json", "anthropic-version": "2023-06-01",
           "User-Agent": "claude-cli/2.1.291 (external, cli)"}
    if session and SESSION_HEADERS:
        hdr[SESSION_HEADERS[0]] = SESSION
    c = http.client.HTTPConnection(*addr, timeout=30)
    c.request("POST", path, body=json.dumps(payload).encode(), headers=hdr)
    r = c.getresponse()
    return r.status, r.read()


def _req(messages, stream=True, session=True):
    d = {"model": "claude-opus-5-5", "max_tokens": 64, "stream": stream, "tools": TOOLS,
         "system": "You are Claude Code, Anthropic's official CLI for Claude.", "messages": messages}
    if session:
        d["metadata"] = META
    return d


def _rows_of(sink, run_id):
    return [r for r in sink.rows if r["run_id"] == run_id]


def test_parent_and_streamed_subagent_form_two_linked_runs(live):
    proxy, addr, sink, pg = live
    child = child_run_id(SESSION, "toolu_T1")
    _Up.next_sse.append(tool_sse())
    status, body = _post(addr, _req([{"role": "user", "content": "plan the release"}]))
    assert status == 200 and body == tool_sse()  # tool_use-only stream relayed byte for byte
    assert _post(addr, _req([{"role": "user", "content": PROMPT}]))[0] == 200
    follow = [{"role": "user", "content": "plan the release"},
              {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_T1", "name": "Task",
                                                 "input": {"prompt": PROMPT}}]},
              {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_T1", "content": "pong"}]}]
    assert _post(addr, _req(follow, stream=False))[0] == 200
    assert _settled(proxy, 3) and _wait(lambda: len(pg.usage) == 3)
    by_run = {}
    for d in sink.runs:
        by_run.setdefault(d["run_id"], []).append(d)
    assert set(by_run) == {SESSION, child}
    assert sum(d["turns"] for d in by_run[SESSION]) == 1 and len(by_run[SESSION]) == 2
    (c,) = by_run[child]
    assert (c["parent_run_id"], c["tool_use_id"], c["turns"], c["title"]) == (SESSION, "toolu_T1", 1, PROMPT)
    assert _rows_of(sink, child) and all(r["turn_seq"] == 1 for r in _rows_of(sink, child))
    assert {(u["run_id"], u["turn_seq"]) for u in pg.usage} == {(SESSION, 1), (child, 1)}
    assert all(json.loads(b)["metadata"] == META for b in _Up.bodies)


def test_request_without_session_forms_a_fallback_run(live):
    proxy, addr, sink, _ = live
    msgs = [{"role": "user", "content": "hello from an SDK client"}]
    assert _post(addr, _req(msgs, stream=False, session=False), session=False)[0] == 200
    assert _settled(proxy, 1)
    assert [d["run_id"] for d in sink.runs] == [fallback_run_id(proxy.RunTracker._conv_key(msgs))]


def test_count_tokens_is_linked_but_not_counted(live):
    proxy, addr, sink, _ = live
    assert _post(addr, _req([{"role": "user", "content": "hi"}], stream=False),
                 path="/v1/messages/count_tokens")[0] == 200
    assert _settled(proxy, 1)
    assert sink.runs == [] and sink.rows and all(r["run_id"] == SESSION for r in sink.rows)


def test_failing_run_identity_never_changes_the_request(live, monkeypatch):
    proxy, addr, sink, _ = live
    req = _req([{"role": "user", "content": "same request"}], stream=False)
    assert _post(addr, req)[0] == 200
    monkeypatch.setattr(proxy.run_identity, "resolve", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert _post(addr, req)[0] == 200
    assert _settled(proxy, 2)
    assert _Up.bodies[0] == _Up.bodies[1]
    assert len(sink.runs) == 1
    # the run / turn link rides in the provider_policy row's detail
    assert any(r["component"] == "provider_policy"
               and json.loads(r["detail"]).get("stages", {}).get("run_tracker", {}).get("state") == "error"
               for r in sink.rows)


def test_stream_observer_reports_split_task_tool_use_and_keeps_bytes(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "_record_cbe_evaluation", lambda **kw: None)
    got = []
    obs = proxy.StreamObserver(t0=time.monotonic(), on_tool_use=got.append)
    raw = tool_sse()
    out = b"".join(obs.feed(raw[i:i + 7]) for i in range(0, len(raw), 7)) + obs.finish()
    assert out == raw
    assert got == [{"type": "tool_use", "id": "toolu_T1", "name": "Task",
                    "input": {"description": "investigate", "prompt": PROMPT, "subagent_type": "general-purpose"}}]


def test_stream_observer_ignores_broken_tool_json(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "_record_cbe_evaluation", lambda **kw: None)
    got = []
    obs = proxy.StreamObserver(t0=time.monotonic(), on_tool_use=got.append)
    raw = tool_sse(broken=True)
    assert obs.feed(raw) + obs.finish() == raw and got == []


def test_run_identity_on_or_off_sends_identical_upstream_bytes(live, monkeypatch):
    proxy, addr, sink, _ = live
    req = _req([{"role": "user", "content": "plan the release"}])
    _Up.next_sse.extend([tool_sse(), tool_sse()])
    on = _post(addr, req)
    monkeypatch.setattr(proxy, "_resolve_run", lambda *a, **k: None)  # run identity off
    off = _post(addr, req)
    assert _settled(proxy, 2)
    assert on == off == (200, tool_sse())
    assert _Up.bodies[0] == _Up.bodies[1]
    assert _Up.headers_seen[0] == _Up.headers_seen[1]
    assert [d["run_id"] for d in sink.runs] == [SESSION]


def test_disabled_trace_still_records_the_run_delta_and_run_is_reset(live, monkeypatch):
    proxy, addr, sink, pg = live
    monkeypatch.setattr(proxy, "TRACE_ENABLED", False)
    calls = []
    real = proxy._set_current_run
    monkeypatch.setattr(proxy, "_set_current_run", lambda *a: (calls.append(a), real(*a))[1])
    assert _post(addr, _req([{"role": "user", "content": "hi"}], stream=False))[0] == 200
    assert _settled(proxy, 1) and _wait(lambda: len(pg.usage) == 1)
    assert sink.rows == []
    (d,) = sink.runs
    assert (d["run_id"], d["requests"], d["turns"], d["input_tokens"], d["cache_read_tokens"]) == (SESSION, 1, 1, 12, 3000)
    assert calls[0] == (SESSION, 1) and calls[-1] == (None, None)


def test_ask_first_rows_carry_the_run_captured_on_the_request_thread(proxy, monkeypatch):
    from context_compiler.prompt_scoring.ask_first import Verdict
    rows, jobs = [], []

    class Store:
        def record_ask_first(self, e):
            rows.append(e)

    class Worker:
        def submit(self, fn):
            jobs.append(fn)
            return True

    monkeypatch.setattr(proxy, "prompt_store", Store())
    monkeypatch.setattr(proxy, "prompt_scoring", Worker())
    meta = {"run_id": SESSION, "turn_seq": 3}
    proxy._record_ask_async(Verdict("overridden"), {"user": {"hash": "h"}}, "conv", None, "block", proxy._run_pair(meta))
    meta.update(run_id=None, turn_seq=None)  # later changes must not reach the queued write
    (job,) = jobs
    job()
    assert (rows[0]["run_id"], rows[0]["turn_seq"]) == (SESSION, 3)
    assert proxy._run_pair({"run_id": None}) is None and proxy._run_pair(None) is None


def test_claude_code_21_turns_open_run_spans_that_carry_the_turn(live, monkeypatch):
    """Trailing role "system" message and list content (Claude Code 2.1.x): one legacy run span per
    human turn, and every span start records the request's run and turn."""
    from context_compiler.interceptor import _get_current_run
    proxy, addr, sink, pg = live
    starts = []
    monkeypatch.setattr(proxy.cc, "_emit_span_start",
                        lambda sid, name, st, parent, kind, conv, tool_use_id="", **kw: starts.append(
                            (kind, name, tool_use_id, _get_current_run())))
    sys_tail = {"role": "system", "content": [{"type": "text", "text": "env"}]}
    u1 = {"role": "user", "content": [{"type": "text", "text": "plan the release"}]}
    t1 = [u1, {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_B1", "name": "Bash", "input": {}}]},
          {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_B1", "content": "ok"}]}]
    u2 = t1 + [{"role": "assistant", "content": [{"type": "text", "text": "done"}]},
               {"role": "user", "content": [{"type": "text", "text": "now ship it"}]}]
    for msgs in ([u1, sys_tail], t1 + [sys_tail], u2 + [sys_tail]):
        assert _post(addr, _req(msgs, stream=False))[0] == 200
    assert _settled(proxy, 3)
    runs = [s for s in starts if s[0] == "run"]
    assert [s[3] for s in runs] == [(SESSION, 1), (SESSION, 2)]
    (tool,) = [s for s in starts if s[0] == "tool"]
    assert tool[1:] == ("Bash", "toolu_B1", (SESSION, 1))


def test_tool_result_is_error_reaches_the_tool_span_end(live, monkeypatch):
    proxy, addr, sink, pg = live
    ends = []
    monkeypatch.setattr(proxy.cc, "_emit_span_summary",
                        lambda sid, name, st, el, is_error=None: ends.append((name, is_error)))
    u1 = {"role": "user", "content": "run both"}
    msgs = [u1, {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_E1", "name": "Bash", "input": {}},
                {"type": "tool_use", "id": "toolu_E2", "name": "Read", "input": {}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_E1", "content": "exit 1", "is_error": True},
                {"type": "tool_result", "tool_use_id": "toolu_E2", "content": "file body"}]}]
    assert _post(addr, _req(msgs, stream=False))[0] == 200 and _settled(proxy, 1)
    assert ("Bash", True) in ends and ("Read", False) in ends
    assert json.loads(_Up.bodies[-1])["messages"][2]["content"][0]["is_error"] is True  # forwarded as is


def test_run_identity_resolves_outside_the_proxy_lock(live, monkeypatch):
    proxy, addr, sink, pg = live
    held = []
    real = proxy.run_identity.resolve

    def spy(*a, **k):
        held.append(proxy._cc_lock.locked())
        return real(*a, **k)

    monkeypatch.setattr(proxy.run_identity, "resolve", spy)
    body = _req([{"role": "user", "content": "hello there"}], stream=False)
    assert _post(addr, body)[0] == 200 and _settled(proxy, 1)
    assert held == [False]
    assert json.loads(_Up.bodies[-1])["messages"][0]["content"]  # still forwarded
    assert [r["run_id"] for r in sink.runs] == [SESSION]


def _tool_use_sse(tool_id, name, inp, text="On it."):
    """A Claude Code 2.1-style streamed reply: a text block, then a tool_use whose input arrives in small
    input_json_delta pieces."""
    raw = json.dumps(inp)
    return _sse([START,
                 ("content_block_start", {"type": "content_block_start", "index": 0,
                                          "content_block": {"type": "text", "text": ""}}),
                 ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                          "delta": {"type": "text_delta", "text": text}}),
                 ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                 ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {
                     "type": "tool_use", "id": tool_id, "name": name, "input": {}}}),
                 *[("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {
                     "type": "input_json_delta", "partial_json": raw[i:i + 7]}}) for i in range(0, len(raw), 7)],
                 ("content_block_stop", {"type": "content_block_stop", "index": 1}), *STOP])


def test_streamed_tool_span_runs_from_issue_to_result(live, monkeypatch):
    """The tool_use is streamed; its tool_result arrives with a later request (the tool ran meanwhile).
    The span starts when the stream issued the tool_use and lasts until the result, not the ~ms the
    result's own request took."""
    proxy, addr, sink, pg = live
    starts, ends = {}, {}
    monkeypatch.setattr(proxy.cc, "_emit_span_start", lambda sid, name, st, parent, kind, conv, tool_use_id="", **kw:
                        starts.setdefault(sid, (kind, name, st, tool_use_id)))
    monkeypatch.setattr(proxy.cc, "_emit_span_summary", lambda sid, name, st, el, is_error=None:
                        ends.__setitem__(sid, (st, el)))
    sys_tail = {"role": "system", "content": [{"type": "text", "text": "env"}]}
    u1 = {"role": "user", "content": [{"type": "text", "text": "run the slow build"}]}
    cmd = {"command": "cargo build --release", "description": "Build", "timeout": 600000}
    _Up.next_sse.append(_tool_use_sse("toolu_01SlowBash", "Bash", cmd))
    assert _post(addr, _req([u1, sys_tail]))[0] == 200
    issued = time.time()
    time.sleep(1.5)  # the command runs in Claude Code
    hist = [u1, {"role": "assistant", "content": [{"type": "text", "text": "On it."},
                                                  {"type": "tool_use", "id": "toolu_01SlowBash", "name": "Bash",
                                                   "input": cmd}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_01SlowBash",
                                          "content": "Finished release"}]}, sys_tail]
    assert _post(addr, _req(hist))[0] == 200 and _settled(proxy, 2)
    (sid,) = [s for s, v in starts.items() if v[0] == "tool"]
    kind, name, st, tid = starts[sid]
    assert (name, tid) == ("Bash", "toolu_01SlowBash")
    assert abs(st - issued) < 0.3
    assert ends[sid][0] == st and ends[sid][1] >= 1.4


def test_streamed_agent_spawn_names_the_child_run(live):
    """Claude Code 2.1 Agent tool_use shape (copied from a transcript, text masked): the subagent's run
    delta carries the Agent call's description and subagent_type."""
    proxy, addr, sink, pg = live
    sys_tail = {"role": "system", "content": [{"type": "text", "text": "env"}]}
    inp = {"description": "Write the release plan", "subagent_type": "general-purpose", "model": "opus",
           "prompt": "Write an implementation plan (not code) for the approved design in repo C:\\work\\repo "
                     "(branch master). Create only the plan file and commit it."}
    tid = "toolu_014QDzMaskedAgent0001"
    _Up.next_sse.append(_tool_use_sse(tid, "Agent", inp, text="Dispatching the plan writer."))
    u1 = {"role": "user", "content": [{"type": "text", "text": "<system-reminder>ctx</system-reminder>"},
                                      {"type": "text", "text": "write the plan"}]}
    assert _post(addr, _req([u1, sys_tail]))[0] == 200
    # Background agent: the parent gets its tool_result at once and continues; then the child starts.
    hist = [u1, {"role": "assistant", "content": [{"type": "text", "text": "Dispatching the plan writer."},
                                                  {"type": "tool_use", "id": tid, "name": "Agent", "input": inp}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid,
                                          "content": "Async agent launched successfully."}]}, sys_tail]
    assert _post(addr, _req(hist))[0] == 200
    child_msgs = [{"role": "user", "content": [{"type": "text", "text": inp["prompt"]}]}, sys_tail]
    assert _post(addr, _req(child_msgs))[0] == 200
    assert _post(addr, _req(child_msgs + [{"role": "assistant", "content": [{"type": "text", "text": "Done."}]},
                                          sys_tail]))[0] == 200
    assert _settled(proxy, 4)
    child = child_run_id(SESSION, tid)
    deltas = [d for d in sink.runs if d["run_id"] == child]
    assert len(deltas) == 2 and all(d["parent_run_id"] == SESSION for d in deltas)
    assert {(d["agent_name"], d["agent_type"]) for d in deltas} == {("Write the release plan", "general-purpose")}
    assert all(d["agent_name"] == "" for d in sink.runs if d["run_id"] == SESSION)


def test_shared_mode_stores_the_keyed_conversation_id_and_local_mode_today_s(proxy, monkeypatch):
    """C3 R3 SO24 (Task 9b): spans, prompt usage, ask-first events and run projects carry
    `scale.stored_conversation` (keyed by workspace) in shared mode; the in-memory ask-first marks are workspace
    qualified there; local mode keeps today's values."""
    from context_compiler import scale
    key = "11" * 32
    assert proxy.tracker._stored_conversation is proxy._stored_conversation, "the proxy's spans carry the stored id"
    assert proxy._stored_conversation("c1", "ws_a") == "c1" and proxy._conversation_memory_key("c1", "ws_a") == "c1"
    monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
    monkeypatch.setattr(proxy, "_TRACE_CONV_KEY", [key])
    a = proxy._stored_conversation("c1", "ws_a")
    assert a == scale.stored_conversation("ws_a", "c1", key) and a != proxy._stored_conversation("c1", "ws_b")
    assert proxy._trace_conversation("c1", {"workspace": "ws_a"}) == a, "trace rows and spans: one id"
    assert proxy._conversation_memory_key("c1", "ws_a") != proxy._conversation_memory_key("c1", "ws_b")
    monkeypatch.setattr(proxy, "_TRACE_CONV_KEY", [None])
    assert proxy._stored_conversation("c1", "ws_a") == "", "no key: left out"
