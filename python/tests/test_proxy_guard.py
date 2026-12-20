"""Runaway guard in the proxy (fake upstream): warnings never change bytes, events, trace steps, fail open,
cache check, restart guard, loops, no progress, blocks."""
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
from context_compiler.guard import Limit, RunawayGuard
from context_compiler.metrics.memory import InMemorySink
from context_compiler.trace import TraceWriter

_DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"
SESSION = "3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c01"
HDR = {"x-claude-code-session-id": SESSION}
OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"
REPLY = {"id": "msg_1", "type": "message", "role": "assistant", "model": OPUS,
         "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn",
         "usage": {"input_tokens": 12, "cache_read_input_tokens": 3000, "cache_creation_input_tokens": 0,
                   "output_tokens": 5}}


def tool_reply(tid, command="pytest -x", name="Bash"):
    return {**REPLY, "content": [{"type": "tool_use", "id": tid, "name": name, "input": {"command": command}}],
            "stop_reason": "tool_use"}


def _sse(reply):
    ev = [("message_start", {"type": "message_start", "message": {**reply, "content": [],
                                                                  "usage": reply["usage"]}})]
    for i, b in enumerate(reply["content"]):
        if b["type"] == "text":
            ev += [("content_block_start", {"type": "content_block_start", "index": i,
                                            "content_block": {"type": "text", "text": ""}}),
                   ("content_block_delta", {"type": "content_block_delta", "index": i,
                                            "delta": {"type": "text_delta", "text": b["text"]}})]
        else:
            raw = json.dumps(b["input"])
            ev += [("content_block_start", {"type": "content_block_start", "index": i, "content_block": {
                        "type": "tool_use", "id": b["id"], "name": b["name"], "input": {}}}),
                   ("content_block_delta", {"type": "content_block_delta", "index": i, "delta": {
                       "type": "input_json_delta", "partial_json": raw[:5]}}),
                   ("content_block_delta", {"type": "content_block_delta", "index": i, "delta": {
                       "type": "input_json_delta", "partial_json": raw[5:]}})]
        ev.append(("content_block_stop", {"type": "content_block_stop", "index": i}))
    ev += [("message_delta", {"type": "message_delta", "delta": {"stop_reason": reply["stop_reason"]},
                              "usage": {"output_tokens": 5}}), ("message_stop", {"type": "message_stop"})]
    return "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in ev).encode()


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_guard_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


class _Up(BaseHTTPRequestHandler):
    bodies: list = []
    replies: list = []  # queued reply dicts; REPLY when empty

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _Up.bodies.append(raw)
        reply = _Up.replies.pop(0) if _Up.replies else REPLY
        stream = bool(json.loads(raw).get("stream"))
        out = _sse(reply) if stream else json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


class TraceSink:
    def __init__(self):
        self.rows, self.runs = [], []

    def emit_run(self, delta):
        self.runs.append(delta)

    def emit_trace_steps(self, rows):
        self.rows.extend(rows)


class FakePg:
    def __init__(self):
        self.usage, self.guard_events = [], []

    def emit_llm_usage(self, row):
        self.usage.append(row)

    def emit_guard_event(self, row):
        self.guard_events.append(row)


class FakePusher:
    def __init__(self):
        self.events = []

    def push_event(self, ev):
        self.events.append(ev)


class Clock:
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t


@pytest.fixture
def live(proxy, monkeypatch):
    up = ThreadingHTTPServer(("localhost", 0), _Up)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    cc = ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=True, guardrails=True,
                            redact_pii=True, on_secrets="block", agent_id="claude-code", metrics_sink=InMemorySink(),
                            context_window=0)
    sink, pg, push, clock = TraceSink(), FakePg(), FakePusher(), Clock()
    monkeypatch.setattr(proxy, "cc", cc)
    monkeypatch.setattr(proxy, "tracker", proxy.RunTracker(cc))
    monkeypatch.setattr(proxy, "run_identity", proxy.RunIdentity())
    monkeypatch.setattr(proxy, "ANTHROPIC_API", "%s:%d" % up.server_address[:2])
    monkeypatch.setattr(proxy, "UPSTREAM_SCHEME", "http")
    monkeypatch.setattr(proxy, "trace_writer", TraceWriter(sink))
    monkeypatch.setattr(proxy, "pg_sink", pg)
    monkeypatch.setattr(proxy, "cbe", None)
    monkeypatch.setattr(proxy, "_config_rules_error", None)
    monkeypatch.setattr(proxy, "VAULT_ENABLED", False)
    monkeypatch.setattr(proxy, "TRACE_ENABLED", True)
    monkeypatch.setattr(proxy, "GUARD_ENABLED", True)
    monkeypatch.setattr(proxy, "pusher", push)
    monkeypatch.setattr(proxy, "guard", RunawayGuard(clock=clock))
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
    _Up.replies.clear()
    proxy._test_handled = handled
    proxy._test_clock = clock
    yield proxy, srv.server_address[:2], sink, pg, push
    srv.shutdown()
    up.shutdown()


def _post(addr, payload, headers=None, path="/v1/messages"):
    c = http.client.HTTPConnection(*addr, timeout=30)
    c.request("POST", path, body=json.dumps(payload).encode(), headers={
        "Content-Type": "application/json", "anthropic-version": "2023-06-01",
        "User-Agent": "claude-cli/2.1.291 (external, cli)", **(headers or {})})
    r = c.getresponse()
    return r.status, r.read()


def _get(addr, path):
    c = http.client.HTTPConnection(*addr, timeout=30)
    c.request("GET", path)
    r = c.getresponse()
    return r.status, r.read()


def _req(messages=None, model=OPUS, stream=False, first="run the server tests"):
    return {"model": model, "max_tokens": 64, "stream": stream,
            "system": "You are Claude Code, Anthropic's official CLI for Claude.",
            "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
            "messages": messages or [{"role": "user", "content": first}]}


def _wait(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while not pred() and time.monotonic() < end:
        time.sleep(0.01)
    return pred()


@pytest.mark.parametrize("family,data", [
    ("anthropic", {"messages":[{"role":"user","content":[{"type":"tool_result","tool_use_id":"private_call_123","content":"PRIVATE OUTPUT CANARY"}]}]}),
    ("openai_chat", {"messages":[{"role":"tool","tool_call_id":"private_call_123","content":"PRIVATE OUTPUT CANARY"}]}),
    ("openai_responses", {"input":[{"type":"function_call_output","call_id":"private_call_123","output":"PRIVATE OUTPUT CANARY"}]})])
def test_flight_observations_survive_guard_disabled_for_each_family(proxy, monkeypatch, family, data):
    import uuid
    from types import SimpleNamespace
    from context_compiler.trace import TraceRecorder
    monkeypatch.setenv("CC_WORKFLOW_VERSION_KEY", "11"*32)
    monkeypatch.setattr(proxy,"GUARD_ENABLED",False)
    run = str(uuid.uuid4())
    trace = TraceRecorder()
    trace.identity = {"workspace":"ws_flight"}
    context = SimpleNamespace(run_id=run,parent_run_id=None,counted=True)
    proxy._guard_step(trace,context,None,data,{},family=family)
    proxy._guard_tool(run,"private_call_123","PRIVATE TOOL NAME",{"private":"PRIVATE ARGUMENT CANARY"},request_id=trace.request_id,trace=trace)
    events = trace.flight_events
    assert {e["payload"]["kind"] for e in events} == {"request","proposal","result"}
    assert next(e for e in events if e["payload"]["kind"]=="result")["payload"]["evidence"] == "client_reported"
    assert "PRIVATE" not in json.dumps(events) and "private_call_123" not in json.dumps(events)


def _settled(proxy, n):
    return _wait(lambda: len(proxy._test_handled) >= n and proxy.trace_writer.drain(0))


def _steps(sink, component):
    """This component's rows, one per request, in request order."""
    seen, out = [], []
    for r in sink.rows:
        if r["request_id"] not in seen:
            seen.append(r["request_id"])
    for rid in seen:
        out.append(next((r for r in sink.rows if r["request_id"] == rid and r["component"] == component), None))
    return out


def test_warning_forwards_byte_identical_and_is_recorded(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    s1, b1 = _post(addr, _req(), HDR)  # defaults: passes, records spend
    proxy.guard.apply_snapshot(settings={"session_usd": Limit(0.0001, None)})
    s2, b2 = _post(addr, _req(), HDR)
    assert s1 == s2 == 200 and b1 == b2 == json.dumps(REPLY).encode()
    monkeypatch.setattr(proxy, "GUARD_ENABLED", False)
    s3, b3 = _post(addr, _req(), HDR)
    assert s3 == 200 and b3 == b1
    assert _settled(proxy, 3) and len(_Up.bodies) == 3 and _Up.bodies[1] == _Up.bodies[2]
    guard_rows = _steps(sink, "runaway_guard")
    assert [r["action"] for r in guard_rows] == ["passed", "warned", "skipped"]
    assert "session spend" in guard_rows[1]["decision"] and guard_rows[2]["decision"].startswith("guard off")
    assert [(e["kind"], e["action"], e["root_run_id"]) for e in pg.guard_events] == [("session_usd", "warn", SESSION)]
    assert push.events[0]["type"] == "guard_event" and push.events[0]["message"].startswith("AgentQila guard: ")
    assert _steps(sink, "cache_check")[0]["action"] == "skipped"


def test_guard_error_fails_open(live, monkeypatch):
    proxy, addr, sink, pg, push = live

    def boom(req):
        raise RuntimeError("broken " "postgresql://" "u:hunter2@h")
    monkeypatch.setattr(proxy.guard, "check", boom)
    status, body = _post(addr, _req(), HDR)
    assert status == 200 and json.loads(body)["content"][0]["text"] == "Done." and len(_Up.bodies) == 1
    assert _settled(proxy, 1)
    row = _steps(sink, "runaway_guard")[0]
    assert row["action"] == "error" and "hunter2" not in row["decision"] and "forwarded normally" in row["decision"]


def test_an_engine_panic_fails_open_and_the_engine_keeps_working(live, monkeypatch):
    """A Rust panic in the engine is a RuntimeError (not pyo3's BaseException PanicException): the request is
    forwarded unchanged with an error step, and the next request is checked normally. Moderation is off here: it
    would be the request's first engine call and take the armed panic (its own fail-open test is in
    test_proxy_moderation.py)."""
    proxy, addr, sink, pg, push = live
    monkeypatch.setattr(proxy, "MODERATION_ENABLED", False)
    panic = "cc-rules: panic on the next engine call (tests only)"
    proxy.guard.engine._arm_test_panic(panic)
    s1, b1 = _post(addr, _req(), HDR)
    s2, b2 = _post(addr, _req(), HDR)
    assert s1 == s2 == 200 and b1 == b2 and _settled(proxy, 2)
    assert len(_Up.bodies) == 2 and _Up.bodies[0] == _Up.bodies[1]
    rows = _steps(sink, "runaway_guard")
    assert rows[0]["action"] == "error" and "forwarded normally" in rows[0]["decision"]
    assert rows[1]["action"] == "passed"
    for call in (lambda: proxy._guard_usage({"run_id": SESSION, "model": OPUS}, {"input_tokens": 5}),
                 lambda: proxy._guard_tool(SESSION, "toolu_p", "Bash", {"command": "ls"}),
                 lambda: proxy._guard_result(SESSION, "toolu_p", False)):
        proxy.guard.engine._arm_test_panic(panic)
        call()  # swallowed (fail open)
    assert proxy.guard.status(SESSION)["session"] is not None


def test_unlinked_and_count_tokens_requests_are_skipped(live):
    proxy, addr, sink, pg, push = live
    _post(addr, _req(), HDR, path="/v1/messages/count_tokens")
    assert _settled(proxy, 1)
    assert _steps(sink, "runaway_guard")[0]["action"] == "skipped"


def test_usage_feeds_the_session_counter(live):
    proxy, addr, sink, pg, push = live
    _post(addr, _req(), HDR)
    assert _settled(proxy, 1)
    st = proxy.guard.status(SESSION)
    assert st["session"]["cost_usd"] > 0 and st["session"]["turns"] == 1


def test_streamed_warning_is_byte_identical_to_guard_off(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    proxy.guard.apply_snapshot(settings={"session_usd": Limit(0.0001, None, True, "every_request")})
    _post(addr, _req(stream=True), HDR)  # records spend
    s1, b1 = _post(addr, _req(stream=True), HDR)  # warned
    monkeypatch.setattr(proxy, "GUARD_ENABLED", False)
    s2, b2 = _post(addr, _req(stream=True), HDR)
    assert s1 == s2 == 200 and b1 == b2 == _sse(REPLY)
    assert _settled(proxy, 3) and _Up.bodies[1] == _Up.bodies[2]
    assert [r["action"] for r in _steps(sink, "runaway_guard")][1:] == ["warned", "skipped"]


def test_cache_check_passes_then_warns_on_a_model_switch(live):
    proxy, addr, sink, pg, push = live
    proxy.guard.apply_snapshot(settings={"cache_loss_usd": Limit(0.001, None)})
    _post(addr, _req(), HDR)
    _post(addr, _req(), HDR)
    _post(addr, _req(model=SONNET), HDR)
    assert _settled(proxy, 3)
    rows = _steps(sink, "cache_check")
    assert [r["action"] for r in rows] == ["skipped", "passed", "warned"]
    assert rows[2]["decision"].startswith("AgentQila guard: model changed: claude-opus-5-5 → claude-sonnet-5-5")
    assert json.loads(rows[2]["detail"])["prefix_tokens"] == 3000
    assert [e["kind"] for e in pg.guard_events] == ["cache_loss_usd"] and len(_Up.bodies) == 3


def test_idle_gap_predicts_expiry(live):
    proxy, addr, sink, pg, push = live
    proxy.guard.apply_snapshot(settings={"cache_loss_usd": Limit(0.001, None)})
    five = {**REPLY, "usage": {**REPLY["usage"], "cache_creation_input_tokens": 100,
                               "cache_creation": {"ephemeral_5m_input_tokens": 100, "ephemeral_1h_input_tokens": 0}}}
    _Up.replies.append(five)
    _post(addr, _req(), HDR)
    proxy._test_clock.t += 400  # the reply recorded 5-minute cache writes only: 5-minute TTL
    _post(addr, _req(), HDR)
    assert _settled(proxy, 2)
    assert "cache expired: 7 min idle (cache lasts 5 min)" in _steps(sink, "cache_check")[1]["decision"]


def test_claude_code_without_ttl_evidence_assumes_one_hour(live):
    proxy, addr, sink, pg, push = live
    proxy.guard.apply_snapshot(settings={"cache_loss_usd": Limit(0.001, None)})
    _post(addr, _req(), HDR)  # REPLY carries no cache_creation split: no TTL evidence
    proxy._test_clock.t += 400
    _post(addr, _req(), HDR)
    assert _settled(proxy, 2)
    row = _steps(sink, "cache_check")[1]
    assert row["action"] == "passed" and "cache lasts 60 min" in row["decision"]


def test_side_call_is_its_own_conversation_in_the_proxy(live):
    proxy, addr, sink, pg, push = live
    proxy.guard.apply_snapshot(settings={"cache_loss_usd": Limit(0.001, None)})
    _post(addr, _req(), HDR)
    _post(addr, _req(model="claude-haiku-4-5", first="Write a 5-word title for this chat"), HDR)
    assert _settled(proxy, 2)
    assert [r["action"] for r in _steps(sink, "cache_check")] == ["skipped", "skipped"] and pg.guard_events == []


class FakeServer:
    def __init__(self):
        self.down = threading.Event()

    def shutdown(self):
        self.down.set()


def test_restart_guard_refuses_while_warm_then_force(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    fake = FakeServer()
    monkeypatch.setattr(proxy, "_server", fake)
    _post(addr, _req(), HDR)
    assert _settled(proxy, 1)
    status, body = _get(addr, "/__cc_shutdown")
    d = json.loads(body)
    assert status == 409 and d["refused"] is True and d["active_sessions"] == 1 and d["recache_usd"] > 0
    assert "?force=1" in d["message"] and d["active"][0]["root_run_id"] == SESSION and not fake.down.is_set()
    status, body = _get(addr, "/__cc_shutdown?force=1")
    assert status == 200 and body == b"shutting down" and fake.down.wait(5)


def test_restart_allowed_when_nothing_is_warm_or_guard_fails(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    fake = FakeServer()
    monkeypatch.setattr(proxy, "_server", fake)
    assert _get(addr, "/__cc_shutdown")[0] == 200 and fake.down.wait(5)
    fake2 = FakeServer()
    monkeypatch.setattr(proxy, "_server", fake2)

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(proxy.guard, "active_conversations", boom)
    assert _get(addr, "/__cc_shutdown")[0] == 200 and fake2.down.wait(5)  # fail open


def test_status_endpoint(live):
    proxy, addr, sink, pg, push = live
    _post(addr, _req(), HDR)
    assert _settled(proxy, 1)
    status, body = _get(addr, f"/__cc_status?session={SESSION.upper()}")
    d = json.loads(body)
    assert status == 200 and d["safe_to_restart"] is False and d["session"]["run_id"] == SESSION
    assert d["session"]["cost_usd"] > 0 and 300 < d["session"]["cache_warm_s"] <= 3600  # Claude Code, no TTL split: 1 h
    assert "session" not in json.loads(_get(addr, "/__cc_status")[1])
    assert json.loads(_get(addr, "/__cc_status?session=nope")[1])["session"] is None


def _realistic_body():
    """A ~400 KB Claude Code-shaped request: 60 tools, a 30 KB system prompt, 300 tool-use turns."""
    tools = [{"name": f"tool_{i}", "description": f"Tool {i}. " + "Describes what the tool does. " * 50,
              "input_schema": {"type": "object", "properties": {
                  "a": {"type": "string", "description": f"arg of tool {i} " * 12}}}} for i in range(60)]
    system = [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude.\n"},
              {"type": "text", "text": "".join(f"Instruction {i}: follow the repository conventions.\n"
                                               for i in range(600))}]
    messages = [{"role": "user", "content": "run the server tests and fix what fails"}]
    for i in range(300):
        messages.append({"role": "assistant", "content": [
            {"type": "text", "text": f"Step {i}: running the next check to narrow the failure down."},
            {"type": "tool_use", "id": f"toolu_{i:05d}", "name": "Bash", "input": {"command": f"pytest -x -k case_{i}"}}]})
        messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"toolu_{i:05d}",
             "content": "".join(f"tests/test_case_{i}.py::test_{k} PASSED [{k}%]\n" for k in range(14))}]})
    return json.dumps({"model": OPUS, "max_tokens": 32000, "stream": True, "system": system, "tools": tools,
                       "messages": messages}, separators=(",", ":"))


def test_history_digests_cover_the_same_pieces_as_history_pieces(proxy):
    """guard.history_digests (the proxy's fingerprint) walks the same pieces as _history_pieces, minus the string
    system prompt (fingerprinted on its own)."""
    from context_compiler.guard import history_digests
    data = json.loads(_realistic_body())
    data["messages"].append({"role": "user", "content": "plain string turn"})
    data["messages"].append({"role": "user", "content": [{"type": "image", "source": {}}, "junk",
                                                         {"type": "tool_result", "tool_use_id": "t", "content": [{"x": 1}]}]})
    assert len(history_digests(data)) == len(proxy._history_pieces(data)) == 602
    data["system"] = "a string system prompt"
    assert len(proxy._history_pieces(data)) == len(history_digests(data)) + 1


@pytest.mark.perf
def test_guard_overhead_p50_under_2ms(proxy):
    """The request-path work the guard adds — _history_pieces + fingerprint + check — on a ~400 KB request parsed
    fresh each time (new str objects, so no cached string hashes), as the proxy sees it."""
    import statistics
    from context_compiler.guard import GuardRequest, fingerprint
    text = _realistic_body()
    assert 350_000 < len(text) < 600_000, len(text)
    g = RunawayGuard(clock=Clock())

    def req(data, rid):
        fp = fingerprint(data)  # as the proxy takes it
        return GuardRequest(run_id=SESSION, root_run_id=SESSION, turn_seq=1, conv="c1", model=data["model"],
                            body_bytes=len(text), request_id=rid, fingerprint=fp), fp

    r, fp = req(json.loads(text), "warm")
    g.check(r)
    g.record_usage({"run_id": SESSION, "root_run_id": SESSION, "conv": "c1", "model": OPUS,
                    "request_bytes_sent": len(text), "guard_fp": fp},
                   {"input_tokens": 10, "output_tokens": 50, "cache_read_input_tokens": 90_000})
    import gc

    def one(i):
        data = json.loads(text)  # fresh strings every request, like the proxy (parsing is not timed)
        t = time.perf_counter()
        proxy._guard_results(SESSION, data)
        r, _ = req(data, f"r{i}")
        d = g.check(r)
        ms = (time.perf_counter() - t) * 1000
        assert d.cache["action"] == "passed"
        return ms
    for i in range(5):  # untimed warm-ups
        one(f"w{i}")
    medians = []
    gc_was_enabled = gc.isenabled()
    gc.disable()  # a collection pause inside one sample is noise, not guard work
    try:
        for b in range(5):
            medians.append(statistics.median([one(f"b{b}-{i}") for i in range(40)]))
    finally:
        if gc_was_enabled:  # restore the prior state, never turn gc on for a caller that had it off
            gc.enable()
    print("guard overhead batch p50s (ms): " + ", ".join(f"{m:.2f}" for m in medians))
    assert min(medians) < 2.0, medians
    assert statistics.median(medians) < 3.0, medians


def _guard_step_ab(proxy, monkeypatch, batches=5, per_batch=40):
    """Interleaved A/B of the proxy's real guard step (`_guard_step`) with the guard on vs off (CC_PROXY_GUARD=0),
    in this process, on the ~400 KB request parsed fresh for every call. Each sample is a pair (on, off) timed
    back to back in alternating order (on-off, off-on, ...), so machine load that slows one slows the other too and
    the paired difference is what the guard adds. -> (per-batch p50 of on-off deltas, per-batch p50 of on alone)."""
    import gc
    import statistics
    from context_compiler.runs import RunContext
    from context_compiler.trace import TraceRecorder
    text = _realistic_body()
    g = RunawayGuard(clock=Clock())
    monkeypatch.setattr(proxy, "guard", g)
    monkeypatch.setattr(proxy, "pg_sink", None)
    monkeypatch.setattr(proxy, "pusher", None)
    ctx = RunContext(run_id=SESSION, parent_run_id=None, tool_use_id="", session_id=SESSION, turn_seq=1,
                     new_turn=False, first_request=False, title="")

    def step(on):
        monkeypatch.setattr(proxy, "GUARD_ENABLED", on)
        data = json.loads(text)  # fresh strings, like the proxy (parsing is not timed)
        trace = TraceRecorder()
        meta = {"run_id": SESSION, "model": OPUS, "request_bytes_sent": len(text)}
        t = time.perf_counter()
        d = proxy._guard_step(trace, ctx, "c1", data, meta)
        ms = (time.perf_counter() - t) * 1000
        return ms, d, meta

    _, d, meta = step(True)  # warm: the next requests find the conversation's cache warm
    g.record_usage(meta, {"input_tokens": 10, "output_tokens": 50, "cache_read_input_tokens": 90_000})
    for _ in range(5):
        step(True), step(False)
    deltas, on_medians = [], []
    gc_was_enabled = gc.isenabled()
    gc.disable()  # a collection pause inside one sample is noise, not guard work
    try:
        for b in range(batches):
            pairs = []
            for i in range(per_batch):
                if i % 2:
                    off, (on, d, _) = step(False)[0], step(True)
                else:
                    (on, d, _), off = step(True), step(False)[0]
                assert d is not None and d.cache["action"] == "passed"
                pairs.append((on, off))
            deltas.append(statistics.median(a - b for a, b in pairs))
            on_medians.append(statistics.median(a for a, _ in pairs))
    finally:
        if gc_was_enabled:
            gc.enable()
        monkeypatch.setattr(proxy, "GUARD_ENABLED", True)
    return deltas, on_medians


@pytest.mark.perf
def test_guard_step_ab_added_p50_under_2ms(proxy, monkeypatch):
    """Global constraint: the guard adds < 2 ms p50 per request. Measured as the paired on-minus-off difference of the
    proxy's guard step, interleaved in one process, so load on the machine (other test files, a busy laptop) moves
    both arms together and does not loosen or fake the budget. The budget stays 2 ms for both checks below.
    Residual flakiness (if any): the pairs share load only on average — a burst landing inside one arm of most pairs
    of a whole batch still inflates that batch; min-of-batches absorbs one bad batch, not a sustained full-CPU
    neighbour, and timings on a machine pinned at 100% CPU are not meaningful for a 2 ms budget."""
    deltas, on_medians = _guard_step_ab(proxy, monkeypatch)
    print("guard A/B added p50 per batch (ms): " + ", ".join(f"{m:.2f}" for m in deltas)
          + " | guard-on step p50 per batch (ms): " + ", ".join(f"{m:.2f}" for m in on_medians))
    import statistics
    assert statistics.median(deltas) < 2.0, deltas
    assert min(on_medians) < 2.0, on_medians  # absolute: the whole guard step, min of batch medians


@pytest.mark.perf
def test_overhead_benchmark_restores_the_prior_gc_state(proxy):
    import gc
    gc.disable()
    try:
        try:
            test_guard_overhead_p50_under_2ms(proxy)
        except AssertionError:
            pass  # timing is the benchmark's own test; here only the gc state matters
        assert not gc.isenabled()
    finally:
        gc.enable()


def test_failed_compression_takes_no_fingerprint_and_next_request_is_cold(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    proxy.guard.apply_snapshot(settings={"cache_loss_usd": Limit(0.001, None)})
    real, fail = proxy.cc.intercept_value, []

    def flaky(*a, **k):
        if fail:
            raise RuntimeError("x")
        return real(*a, **k)
    monkeypatch.setattr(proxy.cc, "intercept_value", flaky)
    _post(addr, _req(), HDR)
    fail.append(1)
    _post(addr, _req(), HDR)  # forwarded as received: no fingerprint
    fail.clear()
    _post(addr, _req(), HDR)
    assert _settled(proxy, 3)
    rows = _steps(sink, "cache_check")
    assert [r["action"] for r in rows] == ["skipped", "skipped", "skipped"] and pg.guard_events == []
    assert rows[1]["decision"] == "no request fingerprint" and "since the proxy started" in rows[2]["decision"]
    assert len(_Up.bodies) == 3


def test_status_fallback_and_host_check(live, monkeypatch):
    proxy, addr, sink, pg, push = live

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(proxy.guard, "status", boom)
    d = json.loads(_get(addr, f"/__cc_status?session={SESSION}")[1])
    assert d["session"] is None and d["error"] is True and d["safe_to_restart"] is True
    assert "session" not in json.loads(_get(addr, "/__cc_status")[1])
    fake = FakeServer()
    monkeypatch.setattr(proxy, "_server", fake)
    for path in ("/__cc_status", "/__cc_shutdown?force=1"):
        c = http.client.HTTPConnection(*addr, timeout=30)
        c.putrequest("GET", path, skip_host=True)
        c.putheader("Host", "rebind.example:8760")
        c.endheaders()
        assert c.getresponse().status == 403, path
    assert not fake.down.is_set()


def _turns(n_calls, stream, errors=False, commands=None):
    """Requests for a run whose model issues tool calls toolu_0..n-1; each later request returns the previous
    call's result (is_error=errors)."""
    msgs = [{"role": "user", "content": "fix the failing build"}]
    out = [_req(messages=list(msgs), stream=stream)]
    for i in range(n_calls):
        cmd = commands[i] if commands else "pytest -x"
        msgs = msgs + [{"role": "assistant", "content": [{"type": "tool_use", "id": f"toolu_{i}", "name": "Bash",
                                                          "input": {"command": cmd}}]},
                       {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"toolu_{i}",
                                                     "content": "FAILED" if errors else "ok", "is_error": errors}]}]
        out.append(_req(messages=list(msgs), stream=stream))
    return out


@pytest.mark.parametrize("stream", [False, True])
def test_identical_tool_calls_warn_as_a_loop(live, stream):
    proxy, addr, sink, pg, push = live
    _Up.replies.extend(tool_reply(f"toolu_{i}") for i in range(3))
    for body in _turns(3, stream):
        assert _post(addr, body, HDR)[0] == 200
    assert _settled(proxy, 4)
    rows = _steps(sink, "runaway_guard")
    assert [r["action"] for r in rows] == ["passed", "passed", "passed", "warned"]
    assert "Bash was called 3 times with identical input" in rows[3]["decision"]
    assert [e["kind"] for e in pg.guard_events] == ["loop"]


def test_failed_tool_calls_in_a_row_warn_as_no_progress(live):
    proxy, addr, sink, pg, push = live
    cmds = [f"make target{i}" for i in range(5)]
    _Up.replies.extend(tool_reply(f"toolu_{i}", command=cmds[i]) for i in range(5))
    for body in _turns(5, False, errors=True, commands=cmds):
        _post(addr, body, HDR)
    assert _settled(proxy, 6)
    rows = _steps(sink, "runaway_guard")
    assert [r["action"] for r in rows] == ["passed"] * 5 + ["warned"]
    assert "5 tool calls in a row failed" in rows[-1]["decision"]
    assert [e["kind"] for e in pg.guard_events] == ["no_progress"]


def _turns_with_errors(errors, commands):
    """Like _turns, with one is_error flag per call."""
    msgs = [{"role": "user", "content": "fix the failing build"}]
    out = [_req(messages=list(msgs))]
    for i, err in enumerate(errors):
        msgs = msgs + [{"role": "assistant", "content": [{"type": "tool_use", "id": f"toolu_{i}", "name": "Bash",
                                                          "input": {"command": commands[i]}}]},
                       {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"toolu_{i}",
                                                     "content": "FAILED" if err else "ok", "is_error": err}]}]
        out.append(_req(messages=list(msgs)))
    return out


def test_a_success_resets_the_failure_streak(live):
    proxy, addr, sink, pg, push = live
    errors = [True, True, True, True, False, True, True, True, True]
    cmds = [f"make target{i}" for i in range(len(errors))]
    _Up.replies.extend(tool_reply(f"toolu_{i}", command=cmds[i]) for i in range(len(errors)))
    for body in _turns_with_errors(errors, cmds):
        _post(addr, body, HDR)
    assert _settled(proxy, len(errors) + 1)
    rows = _steps(sink, "runaway_guard")
    assert [r["action"] for r in rows] == ["passed"] * (len(errors) + 1)
    assert pg.guard_events == []


def test_only_true_is_error_counts_as_a_failure(live):
    proxy, addr, sink, pg, push = live
    errors = ["yes"] * 5  # truthy but not True: not a failure
    cmds = [f"make target{i}" for i in range(5)]
    _Up.replies.extend(tool_reply(f"toolu_{i}", command=cmds[i]) for i in range(5))
    for body in _turns_with_errors(errors, cmds):
        _post(addr, body, HDR)
    assert _settled(proxy, 6)
    assert [r["action"] for r in _steps(sink, "runaway_guard")] == ["passed"] * 6


def test_no_progress_fires_when_compression_fails(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    real, fail = proxy.cc.intercept_value, []

    def flaky(*a, **k):
        if fail:
            raise RuntimeError("x")
        return real(*a, **k)
    monkeypatch.setattr(proxy.cc, "intercept_value", flaky)
    cmds = [f"make target{i}" for i in range(5)]
    _Up.replies.extend(tool_reply(f"toolu_{i}", command=cmds[i]) for i in range(5))
    for n, body in enumerate(_turns(5, False, errors=True, commands=cmds)):
        if n == 3:
            fail.append(1)  # from here on tool_result compression raises: requests are forwarded as received
        _post(addr, body, HDR)
    assert _settled(proxy, 6)
    rows = _steps(sink, "runaway_guard")
    assert [r["action"] for r in rows] == ["passed"] * 5 + ["warned"]
    assert [e["kind"] for e in pg.guard_events] == ["no_progress"]


def _err(body):
    d = json.loads(body)
    assert d["type"] == "error" and d["error"]["type"] == "invalid_request_error"
    return d["error"]["message"]


@pytest.mark.parametrize("stream", [False, True])
def test_stop_blocks_then_resume_forwards(live, stream):
    proxy, addr, sink, pg, push = live
    proxy.guard.apply_snapshot(stops={SESSION})
    status, body = _post(addr, _req(stream=stream), HDR)
    assert status == 400 and _err(body).startswith("AgentQila guard: this run was stopped from the dashboard — ")
    assert _Up.bodies == []
    proxy.guard.apply_snapshot(stops=set())
    assert _post(addr, _req(stream=stream), HDR)[0] == 200 and len(_Up.bodies) == 1
    assert _settled(proxy, 2)
    assert [r["action"] for r in _steps(sink, "runaway_guard")] == ["blocked", "passed"]
    assert [(e["kind"], e["action"]) for e in pg.guard_events] == [("stopped", "block")]


def test_a_guard_block_marks_the_run_blocked_once(live):
    """G5 (tm-frameworks report): a guard block sets the run's `blocked` (cc_runs.blocked, which the dashboard reads),
    not only the trace step; a passing request after it adds nothing, and warnings from the guard stay out."""
    proxy, addr, sink, pg, push = live
    proxy.guard.apply_snapshot(stops={SESSION})
    assert _post(addr, _req(), HDR)[0] == 400
    proxy.guard.apply_snapshot(stops=set())
    assert _post(addr, _req(), HDR)[0] == 200
    assert _settled(proxy, 2)
    assert _wait(lambda: len(sink.runs) >= 2)
    assert [r["run_id"] for r in sink.runs] == [SESSION, SESSION]
    assert [r["blocked"] for r in sink.runs] == [1, 0]
    assert [r["requests"] for r in sink.runs] == [0, 1]
    assert [r["warned"] for r in sink.runs] == [0, 0]


def test_block_response_tells_the_sdk_not_to_retry(live):
    proxy, addr, sink, pg, push = live
    proxy.guard.apply_snapshot(stops={SESSION})
    c = http.client.HTTPConnection(*addr, timeout=30)
    c.request("POST", "/v1/messages", body=json.dumps(_req()).encode(), headers={
        "Content-Type": "application/json", "anthropic-version": "2023-06-01",
        "User-Agent": "claude-cli/2.1.291 (external, cli)", **HDR})
    r = c.getresponse()
    body = r.read()
    assert r.status == 400 and r.getheader("x-should-retry") == "false" and _err(body).startswith("AgentQila")
    assert _Up.bodies == []


def test_status_reports_the_loader(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    from context_compiler.guard_store import GuardLoader
    assert json.loads(_get(addr, "/__cc_status")[1])["loader"] is None  # no database: no loader

    def down():
        raise OSError("db down")
    loader = GuardLoader(proxy.guard, down, boot=time.time())
    loader.load_once()
    monkeypatch.setattr(proxy, "_guard_loader", loader)
    d = json.loads(_get(addr, "/__cc_status")[1])
    assert d["loader"] == {"failures": 1, "last_error": "OSError", "loaded_at": None, "spend_loaded_at": None,
                           "rules_error": None, "migration": None,
                           "rule_history": "key_unconfigured" if proxy.guard._revision_key is None else "pending"}
    actions = d["rules"].pop("actions")  # the rule action runner's queue counters
    assert set(actions) == {"queued", "dropped", "export_dropped", "write_failures"}
    assert d["rules"] == {"count": len(proxy.guard.rules()), "error": None} and d["rules"]["count"] > 0

    def boom():
        raise RuntimeError("x")
    monkeypatch.setattr(loader, "status", boom)
    monkeypatch.setattr(proxy.guard, "status", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("y")))
    status, body = _get(addr, "/__cc_status")
    assert status == 200 and json.loads(body)["loader"] == {"error": True}


def test_spend_block_persists_until_the_limit_changes(live):
    proxy, addr, sink, pg, push = live
    _post(addr, _req(), HDR)
    proxy.guard.apply_snapshot(settings={"session_usd": Limit(None, 0.0001)})
    assert _post(addr, _req(), HDR)[0] == 400 and _post(addr, _req(), HDR)[0] == 400
    proxy.guard.apply_snapshot(settings={})
    assert _post(addr, _req(), HDR)[0] == 200 and len(_Up.bodies) == 2


def test_loop_block_is_one_shot(live):
    proxy, addr, sink, pg, push = live
    proxy.guard.apply_snapshot(settings={"loop": Limit(3, 3)})
    _Up.replies.extend(tool_reply(f"toolu_{i}") for i in range(3))
    bodies = _turns(3, False)
    for body in bodies[:-1]:
        assert _post(addr, body, HDR)[0] == 200
    status, body = _post(addr, bodies[-1], HDR)  # carries the 3rd identical call's result: the loop is seen now
    assert status == 400 and "identical input" in _err(body)
    assert _post(addr, bodies[-1], HDR)[0] == 200  # the user continued: the same loop no longer blocks


def test_resolve_dsn(proxy):
    cfg = "postgresql://" "u:hunter2@h/db"
    assert proxy._resolve_dsn({"CC_PROXY_NO_DB": "1", "CC_PROXY_DSN": "x"}, cfg) == ""
    assert proxy._resolve_dsn({"CC_PROXY_DSN": " other "}, cfg) == "other"
    assert proxy._resolve_dsn({}, cfg) == cfg and proxy._resolve_dsn({}, None) == ""


# ── final fix wave ──
CHILD_RUN = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def _ctx(run_id=SESSION, parent=None, tool_use_id=""):
    from context_compiler.runs import RunContext
    return RunContext(run_id=run_id, parent_run_id=parent, tool_use_id=tool_use_id, session_id=SESSION, turn_seq=1,
                      new_turn=False, first_request=False, title="")


def _step(proxy, ctx, conv, data, usage=None):
    from context_compiler.trace import TraceRecorder
    trace = TraceRecorder()
    trace.policy = {"client": "claude_code", "provider": "anthropic"}
    meta = {"run_id": ctx.run_id, "model": data.get("model", OPUS), "request_bytes_sent": 1000}
    d = proxy._guard_step(trace, ctx, conv, data, meta)
    if usage is not None:
        proxy.guard.record_usage(meta, usage)
    return d, meta, trace


def test_restart_guard_counts_only_main_conversations_and_running_subagents(proxy, monkeypatch):
    """Side calls and subagents whose result already went back to the parent don't hold a restart."""
    monkeypatch.setattr(proxy, "guard", RunawayGuard(clock=Clock()))
    monkeypatch.setattr(proxy, "GUARD_ENABLED", True)
    monkeypatch.setattr(proxy, "pg_sink", None)
    monkeypatch.setattr(proxy, "pusher", None)
    big = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 0,
           "cache_creation_input_tokens": 90_000}
    small = {**big, "cache_creation_input_tokens": 2_000}
    task = [{"role": "user", "content": "go"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_task", "name": "Task", "input": {}}]}]
    _step(proxy, _ctx(), "main", _req(messages=task[:1]), big)
    proxy.guard.note_tool_call(SESSION, "toolu_task", "Task", "h")
    _step(proxy, _ctx(), "side", _req(model="claude-haiku-4-5", first="title"), small)
    child = _ctx(CHILD_RUN, SESSION, "toolu_task")
    _step(proxy, child, "sub", _req(first="subtask"), big)
    act = proxy.guard.active_conversations()
    assert sorted(a["conversation"] for a in act) == ["main", "sub"]
    done = task + [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_task",
                                                 "content": "report"}]}]
    _step(proxy, _ctx(), "main", _req(messages=done))  # the subagent's result reaches the parent
    st = proxy.guard.status()
    assert [a["conversation"] for a in st["active"]] == ["main"] and st["active_sessions"] == 1


def test_guard_step_passes_the_client_and_check_failure_leaves_no_conversation(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "guard", RunawayGuard(clock=Clock()))
    monkeypatch.setattr(proxy, "GUARD_ENABLED", True)
    monkeypatch.setattr(proxy, "pg_sink", None)
    monkeypatch.setattr(proxy, "pusher", None)
    proxy.guard._clock.t = 1_790_000_123.5
    _, meta, _ = _step(proxy, _ctx(), "c1", _req())
    assert meta["client"] == "claude_code" and meta["conv"] == "c1" and meta["guard_at"] == 1_790_000_123.5

    def boom(req):
        raise RuntimeError("x")
    monkeypatch.setattr(proxy.guard, "check", boom)
    d, meta, trace = _step(proxy, _ctx(), "c2", _req(), {"input_tokens": 10, "output_tokens": 1,
                                                         "cache_creation_input_tokens": 50_000})
    assert d is None and "conv" not in meta and "guard_fp" not in meta
    assert proxy.guard.table_sizes()["convs"] == 0  # spend recorded, but no (run_id, "") or c2 cache state
    assert proxy.guard.status(SESSION)["session"]["cost_usd"] > 0


def test_guard_step_passes_client_turn_start_subagent_type_and_the_body(proxy, monkeypatch):
    """The engine gets the client, whether the request starts a turn, the subagent type and the body (read in place
    for request metrics), so user rules can filter and read them."""
    import dataclasses
    from context_compiler.runs import RunContext
    g = RunawayGuard(clock=Clock())
    monkeypatch.setattr(proxy, "guard", g)
    monkeypatch.setattr(proxy, "GUARD_ENABLED", True)
    monkeypatch.setattr(proxy, "pg_sink", None)
    monkeypatch.setattr(proxy, "pusher", None)
    seen = []
    real = g.check
    monkeypatch.setattr(g, "check", lambda req: seen.append(req) or real(req))
    ctx = dataclasses.replace(_ctx(), new_turn=True)
    data = _req()
    _step(proxy, ctx, "c1", data)
    child = RunContext(run_id=CHILD_RUN, parent_run_id=SESSION, tool_use_id="toolu_x", session_id=SESSION,
                       turn_seq=1, new_turn=False, first_request=False, title="", agent_type="Explore")
    _step(proxy, child, "sub", _req(first="subtask"))
    assert (seen[0].client, seen[0].starts_turn, seen[0].subagent_type, seen[0].body is data) == (
        "claude_code", True, "", True)
    assert (seen[1].starts_turn, seen[1].subagent_type, seen[1].tool_use_id) == (False, "Explore", "toolu_x")
    rule = {"id": "big-max-tokens", "on": "before_request", "scope": "request",
            "filters": {"client": ["claude_code"]},
            "when": {"metric": "request.max_tokens", "op": ">=", "value": 64}, "then": [{"action": "warn"}]}
    g.apply_snapshot(rules=[rule])
    d, _, _ = _step(proxy, _ctx(), "c1", _req())
    assert [f.kind for f in d.findings] == ["big-max-tokens"] and d.block is None
    assert [f["rule_id"] for f in d.firings] == ["big-max-tokens"] and d.edits == []
    assert d.actions == []  # the warn is a Finding; Decision.actions only carries other host work


def test_guard_skip_path_trace_failure_is_contained(proxy, monkeypatch):
    from context_compiler.trace import TraceRecorder
    monkeypatch.setattr(proxy, "GUARD_ENABLED", True)
    trace = TraceRecorder()
    real = trace.step

    def flaky(component, action, *a, **k):
        if action == "skipped":
            raise RuntimeError("trace broke")
        return real(component, action, *a, **k)
    trace.step = flaky
    assert proxy._guard_step(trace, None, "c", {"model": OPUS}, {}) is None
    assert {r["component"]: r["action"] for r in trace.rows()} == {"cache_check": "error", "runaway_guard": "error"}


def test_turn_block_message_over_http(live):
    proxy, addr, sink, pg, push = live
    proxy.guard.apply_snapshot(settings={"session_turns": Limit(None, 1)})
    status, body = _post(addr, _req(), HDR)
    assert status == 400 and "/compact" not in _err(body) and _err(body).endswith("or start a new session")


def _config_rule(rid, value=1.0, action="block", metric="session.turns"):
    return {"id": rid, "name": "Config rule", "on": "before_request", "scope": "session", "enabled": True,
            "when": {"metric": metric, "op": ">=", "value": value}, "then": [{"action": action}]}


def test_config_rules_are_enforced_without_a_database(live):
    proxy, addr, sink, pg, push = live
    assert _post(addr, _req(), HDR)[0] == 200
    proxy._apply_config_rules([_config_rule("cfg.stop")])
    assert proxy._config_rules_error is None
    d = json.loads(_get(addr, "/__cc_status")[1])
    assert d["loader"] is None and d["rules"]["error"] is None
    assert d["rules"]["count"] == len(proxy.guard.rules()) and any(r["id"] == "cfg.stop" for r in proxy.guard.rules())
    assert _post(addr, _req(), HDR)[0] == 400


def test_invalid_config_rule_is_reported_and_the_rest_still_applies(live):
    proxy, addr, sink, pg, push = live
    before = len(proxy.guard.rules())
    proxy._apply_config_rules([_config_rule("cfg.bad", metric="no.such.metric"), _config_rule("cfg.ok", 1000.0),
                               {"id": "builtin.invented"}])
    d = json.loads(_get(addr, "/__cc_status")[1])
    err = d["rules"]["error"]
    assert "cfg.bad" in err and "builtin.invented" in err
    ids = {r["id"] for r in proxy.guard.rules()}
    assert "cfg.ok" in ids and "cfg.bad" not in ids and "builtin.session_usd" in ids
    assert len(ids) == before + 1
    assert _post(addr, _req(), HDR)[0] == 200  # defaults kept: nothing blocks


# ── restart guard with the compile checkpoint (C3 R3 cache recovery, CR17) ──


class FakeCheckpoint:
    """The proxy's CHECKPOINT as the restart guard sees it: flush, status."""

    def __init__(self, flush_ok=True, off_reason="", flush_error="", flush_s=0.0):
        self.enabled, self.store = True, "file"
        self.flush_ok, self.off_reason, self.flush_error, self.flush_s = flush_ok, off_reason, flush_error, flush_s
        self.flushes = 0

    def flush(self, timeout=5.0):
        self.flushes += 1
        time.sleep(self.flush_s)
        return self.flush_ok

    def status(self):
        st = {"enabled": True, "store": "file", "off_reason": self.off_reason,
              "last_flush_age_s": 0.05 if self.flush_ok else 30.0}
        if self.flush_error:
            st["last_flush_error"] = self.flush_error
        return st

    def begin(self, workspace, conv):
        return ""

    def scope(self, workspace, conv):
        return ""


def _warm(proxy, addr):
    _post(addr, _req(), HDR)
    assert _settled(proxy, 1)


def test_restart_proceeds_when_the_checkpoint_is_healthy_and_flushed(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    fake, cp = FakeServer(), FakeCheckpoint()
    monkeypatch.setattr(proxy, "_server", fake)
    monkeypatch.setattr(proxy, "CHECKPOINT", cp)
    _warm(proxy, addr)
    st = json.loads(_get(addr, "/__cc_status")[1])
    assert st["safe_to_restart"] is True and st["checkpoint"]["restart"]["state"] == "recoverable"
    status, body = _get(addr, "/__cc_shutdown")
    d = json.loads(body)
    assert status == 200 and d["checkpoint"] == "recoverable" and d["active_sessions"] == 1
    assert cp.flushes == 1 and fake.down.wait(5)  # flushed first, then shut down


@pytest.mark.parametrize("cp", [FakeCheckpoint(flush_ok=False), FakeCheckpoint(off_reason="io"),
                                FakeCheckpoint(flush_error="full"), FakeCheckpoint(flush_s=0.2)],
                         ids=["flush_failed", "unhealthy", "flush_error", "flush_too_slow"])
def test_restart_is_refused_as_before_when_the_checkpoint_cannot_recover(live, monkeypatch, cp):
    proxy, addr, sink, pg, push = live
    fake = FakeServer()
    monkeypatch.setattr(proxy, "_server", fake)
    monkeypatch.setattr(proxy, "CHECKPOINT", cp)
    monkeypatch.setattr(proxy, "CHECKPOINT_SHUTDOWN_FLUSH_S", 0.1)
    _warm(proxy, addr)
    status, body = _get(addr, "/__cc_shutdown")
    d = json.loads(body)
    assert status == 409 and d["refused"] is True and d["active_sessions"] == 1 and not fake.down.is_set()


def test_restart_with_the_checkpoint_off_is_todays_rule(live, monkeypatch):
    proxy, addr, sink, pg, push = live
    fake = FakeServer()
    monkeypatch.setattr(proxy, "_server", fake)
    assert proxy.CHECKPOINT.enabled is False
    _warm(proxy, addr)
    st = json.loads(_get(addr, "/__cc_status")[1])
    assert st["safe_to_restart"] is False and "restart" not in (st.get("checkpoint") or {})
    assert _get(addr, "/__cc_shutdown")[0] == 409


# --- C3 R3 SO9 / SO14: the shared counters' request-path glue (shared mode only; local mode: the books are None) ---

class _Quotas:
    def __init__(self, q):
        self.q = q

    def get(self, workspace):
        return self.q.get(workspace)

    def status(self):
        return {"workspaces": len(self.q)}


def test_local_mode_has_no_counters_and_no_quota_input(proxy):
    assert proxy.SCALE_WINDOWS is None and proxy.QUOTAS is None
    assert proxy._quota_input("ws_default", True) is None
    assert proxy._scale_enter("ws_default", True, "root") == []
    proxy._scale_leave([])
    proxy._remote_slots("root")  # no book: nothing to tell the guard


def test_quota_429_body_and_retry_after_shapes(proxy):
    a = proxy._refusal_body("anthropic", "workspace_quota", 429, "over")
    assert a == {"type": "error", "error": {"type": "rate_limit_error", "message": "over"}}
    o = proxy._refusal_body("openai", "workspace_quota", 429, "over")
    assert o == {"error": {"message": "over", "type": "rate_limit_error", "code": "workspace_quota"}}
    u = proxy._refusal_body("anthropic", "workspace_quota_unavailable", 503)
    assert u["error"]["type"] == "api_error"
    assert proxy._refusal_body("openai", "workspace_quota_unavailable", 503)["error"]["type"] == "server_error"


def test_quota_input_counts_and_levels_through_the_books(proxy, monkeypatch):
    from context_compiler import scale
    w, g = scale.window_book(), scale.gauge_book()
    monkeypatch.setattr(proxy, "SCALE_WINDOWS", w)
    monkeypatch.setattr(proxy, "SCALE_GAUGES", g)
    monkeypatch.setattr(proxy, "QUOTAS", _Quotas({"ws_a": {"rpm": 2, "streams": 1}}))
    assert proxy._quota_input("ws_b", False) is None  # no quota for that workspace
    q = proxy._quota_input("ws_a", True)
    assert q == {"workspace": "ws_a", "facts": {"workspace_requests_per_min": 0, "workspace_active_streams": 0},
                 "limits": {"rpm": 2, "streams": 1}, "streaming": True}
    held = proxy._scale_enter("ws_a", True, "root-1")
    assert sorted(held) == [("guard_subagents", "root-1"), ("ws_streams", "ws_a")]
    assert proxy._SUBAGENT_OWN == {"root-1": 1}
    q = proxy._quota_input("ws_a", True)
    assert q["facts"] == {"workspace_requests_per_min": 1, "workspace_active_streams": 1}
    # the guard refuses the second stream (429, retry after 1 s) ...
    guard = RunawayGuard()
    d = guard.check(proxy.GuardRequest(run_id="r", root_run_id="r", turn_seq=1, conv="c", model=OPUS,
                                       body_bytes=10, request_id="q1", quota=q))
    assert d.block is not None and d.block.kind == "workspace_quota" and d.quota["retry_after"] == 1
    # ... and the levels are released when the request ends
    proxy._scale_leave(held)
    assert proxy._SUBAGENT_OWN == {}
    assert proxy._quota_input("ws_a", True)["facts"]["workspace_active_streams"] == 0
    # a single replica: no other replica's subagents
    monkeypatch.setattr(proxy, "guard", guard)
    proxy._remote_slots("root-1")
    assert proxy._multi_replica() is False


@pytest.mark.parametrize("case", ["guard_off", "unlinked"])
def test_quotas_refuse_requests_the_guard_does_not_check(live, monkeypatch, case):
    """C3 R3 SO9 ruling: every counted request with a workspace is checked against its quotas, with the guard off
    (CC_PROXY_GUARD=0) or without a linked run: the quota rule runs alone (RunawayGuard.quota_only)."""
    proxy, addr, sink, pg, push = live
    from context_compiler import scale
    monkeypatch.setattr(proxy, "SCALE_WINDOWS", scale.window_book())
    monkeypatch.setattr(proxy, "SCALE_GAUGES", scale.gauge_book())
    monkeypatch.setattr(proxy, "QUOTAS", _Quotas({"ws_a": {"rpm": 2, "streams": None}}))
    ident = {"org": "org_a", "workspace": "ws_a", "principal": "p", "role": "member", "credential_id": "t1",
             "chain": [], "unattributed": False}
    monkeypatch.setattr(proxy.CCProxyHandler, "_identify", lambda self, trace, path: (dict(ident), None))
    if case == "guard_off":
        monkeypatch.setattr(proxy, "GUARD_ENABLED", False)
    else:
        monkeypatch.setattr(proxy, "_resolve_run", lambda *a, **k: None)
    out = [_post(addr, _req(first=f"quota {case} {i}"), HDR) for i in range(3)]
    assert [s for s, _ in out] == [200, 200, 429]
    body = json.loads(out[2][1])
    assert body["error"]["type"] == "rate_limit_error" and "its quota is 2 per minute" in body["error"]["message"]
    assert len(_Up.bodies) == 2  # the refused request never reached the provider
    # count_tokens is never counted nor refused
    assert _post(addr, _req(first="tokens"), HDR, path="/v1/messages/count_tokens")[0] == 200
    # a workspace without a quota is not refused
    monkeypatch.setattr(proxy, "QUOTAS", _Quotas({}))
    assert _post(addr, _req(first=f"quota {case} free"), HDR)[0] == 200


def test_local_mode_is_always_ready_and_builds_no_readiness(live):
    """C3 R3 SO28: local mode has no Readiness (SIGTERM stops at once, as before); /__cc_ready answers 200."""
    proxy, addr, sink, pg, push = live
    assert proxy.READY is None and proxy.KEY_FPS == {} and proxy.POOL_BUDGET is None
    status, body = _get(addr, "/__cc_ready")
    assert status == 200 and json.loads(body) == {"ready": True, "checks": []}
    # Task-readiness reporting also uses this status key. Local mode must not
    # expose the shared-replica infrastructure readiness fields.
    readiness = json.loads(_get(addr, "/__cc_status")[1]).get("readiness") or {}
    assert "key_fps" not in readiness and "pool_budget" not in readiness
    assert _wait(lambda: proxy.INFLIGHT.count == 0)  # every earlier request left (its handler finished)


# ── C3 R3 CT17 / CT18: OpenAI chat calls are runs, and the guard acts on them like on Anthropic ──
OAI = "/v1/chat/completions"


def _oai_call(i, command="pytest -x"):
    return {"id": f"call_{i}", "type": "function",
            "function": {"name": "Bash", "arguments": json.dumps({"command": command})}}


def _oai_turns(n_calls, stream):
    """OpenAI chat requests for a run whose model issues call_0..n-1; each later request returns the previous
    call's result in a `tool` message."""
    msgs = [{"role": "system", "content": "You are a build bot."}, {"role": "user", "content": "fix the failing build"}]
    out = [{"model": "gpt-5", "stream": stream, "messages": list(msgs)}]
    for i in range(n_calls):
        msgs = msgs + [{"role": "assistant", "content": None, "tool_calls": [_oai_call(i)]},
                       {"role": "tool", "tool_call_id": f"call_{i}", "content": "ok"}]
        out.append({"model": "gpt-5", "stream": stream, "messages": list(msgs)})
    return out


def _oai_tool_reply(i, stream):
    usage = {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}
    if not stream:
        return {"id": f"chatcmpl-{i}", "object": "chat.completion", "model": "gpt-5", "usage": usage,
                "choices": [{"index": 0, "finish_reason": "tool_calls",
                             "message": {"role": "assistant", "content": None, "tool_calls": [_oai_call(i)]}}]}
    args = _oai_call(i)["function"]["arguments"]
    head = {"index": 0, "id": f"call_{i}", "type": "function", "function": {"name": "Bash", "arguments": ""}}
    chunk = lambda choices, **kw: {"id": f"chatcmpl-{i}", "object": "chat.completion.chunk", "model": "gpt-5",  # noqa: E731
                                   "choices": choices, **kw}
    frames = [chunk([{"index": 0, "delta": {"role": "assistant", "tool_calls": [head]}, "finish_reason": None}]),
              chunk([{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": args[:7]}}]},
                      "finish_reason": None}]),
              chunk([{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": args[7:]}}]},
                      "finish_reason": None}]),
              chunk([{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]),
              chunk([], usage=usage)]
    return b"".join(f"data: {json.dumps(f)}\n\n".encode() for f in frames) + b"data: [DONE]\n\n"


@pytest.mark.parametrize("stream", [False, True])
def test_an_openai_tool_loop_warns_and_blocks_like_the_anthropic_one(live, monkeypatch, stream):
    proxy, addr, sink, pg, push = live
    orig = _sse
    monkeypatch.setitem(globals(), "_sse", lambda r: r if isinstance(r, bytes) else orig(r))
    proxy.guard.apply_snapshot(settings={"loop": Limit(3, 3)})
    _Up.replies.extend(tool_reply(f"toolu_{i}") for i in range(3))
    for body in _turns(3, stream):
        _post(addr, body, HDR)
    assert _settled(proxy, 4)
    anthropic = [r["action"] for r in _steps(sink, "runaway_guard")]
    sink.rows.clear()
    _Up.replies.extend(_oai_tool_reply(i, stream) for i in range(3))
    got = [_post(addr, body, path=OAI) for body in _oai_turns(3, stream)]
    assert _settled(proxy, 8)
    assert [s for s, _ in got] == [200, 200, 200, 400]
    assert anthropic == [r["action"] for r in _steps(sink, "runaway_guard")] == ["passed"] * 3 + ["blocked"]
    err = json.loads(got[-1][1])["error"]  # the OpenAI error object, its code the component that blocked
    assert "Bash was called 3 times with identical input" in err["message"] and err["code"] == "runaway_guard"
    assert err["type"] == "invalid_request_error"
    assert [e["kind"] for e in pg.guard_events] == ["loop", "loop"]
    # every forwarded OpenAI call is in one run (the conversation's), its turn the prompt's
    assert len({u["run_id"] for u in pg.usage[-3:]}) == 1 and pg.usage[-1]["run_id"], pg.usage[-3:]
    assert [u["turn_seq"] for u in pg.usage[-3:]] == [1, 1, 1]


# ── C3 R4 RA36-RA38: OpenAI Responses creates are runs, and the guard acts on them like on chat ──
RESP = "/v1/responses"
RESP_USAGE = {"input_tokens": 12, "output_tokens": 5, "total_tokens": 17,
              "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}


def _resp_call(i, command="pytest -x"):
    return {"type": "function_call", "id": f"fc_{i}", "call_id": f"call_{i}", "name": "Bash",
            "arguments": json.dumps({"command": command}), "status": "completed"}


def _resp_turns(n_calls, stream):
    """Responses creates for a run whose model issues call_0..n-1, history resent statelessly in `input`."""
    items = [{"type": "message", "role": "user", "content": "repair the broken pipeline"}]
    out = [{"model": "gpt-5", "stream": stream, "input": list(items)}]
    for i in range(n_calls):
        items = items + [_resp_call(i), {"type": "function_call_output", "call_id": f"call_{i}", "output": "ok"}]
        out.append({"model": "gpt-5", "stream": stream, "input": list(items)})
    return out


def _resp_reply(output, stream, rid):
    """A Responses reply holding `output` (a dict, or the SSE bytes of a stream)."""
    base = {"id": rid, "object": "response", "created_at": 1, "model": "gpt-5", "parallel_tool_calls": True,
            "previous_response_id": None, "store": True, "tool_choice": "auto", "tools": [], "error": None,
            "incomplete_details": None, "metadata": {}}
    done = dict(base, status="completed", output=output, usage=RESP_USAGE)
    if not stream:
        return done
    ev, seq = [], iter(range(1_000_000))

    def add(name, **data):
        ev.append((name, {"type": name, "sequence_number": next(seq), **data}))

    add("response.created", response=dict(base, status="in_progress", usage=None, output=[]))
    for i, item in enumerate(output):
        if item["type"] == "function_call":
            add("response.output_item.added", output_index=i, item=dict(item, arguments="", status="in_progress"))
            args = item["arguments"]
            for part in (args[:7], args[7:]):
                add("response.function_call_arguments.delta", item_id=item["id"], output_index=i, delta=part,
                    obfuscation="x")
            add("response.function_call_arguments.done", item_id=item["id"], output_index=i, arguments=args)
        else:
            add("response.output_item.added", output_index=i, item=dict(item, status="in_progress"))
        add("response.output_item.done", output_index=i, item=item)
    add("response.completed", response=done)
    return "".join("event: %s\ndata: %s\n\n" % (n, json.dumps(d)) for n, d in ev).encode()


@pytest.mark.parametrize("stream", [False, True])
def test_a_responses_function_call_loop_trips_the_same_builtin_as_chat(live, monkeypatch, stream):
    proxy, addr, sink, pg, push = live
    orig = _sse
    monkeypatch.setitem(globals(), "_sse", lambda r: r if isinstance(r, bytes) else orig(r))
    proxy.guard.apply_snapshot(settings={"loop": Limit(3, 3)})
    _Up.replies.extend(_oai_tool_reply(i, stream) for i in range(3))
    chat = [_post(addr, body, path=OAI)[0] for body in _oai_turns(3, stream)]
    assert _settled(proxy, 4)
    chat_steps = [r["action"] for r in _steps(sink, "runaway_guard")]
    sink.rows.clear()
    pg.guard_events.clear()
    pg.usage.clear()
    proxy._test_handled.clear()
    proxy.guard.apply_snapshot(settings={"loop": Limit(3, 3)})
    _Up.replies.extend(_resp_reply([_resp_call(i)], stream, f"resp_loop_{stream}_{i}") for i in range(3))
    got = [_post(addr, body, path=RESP) for body in _resp_turns(3, stream)]
    assert _settled(proxy, 4)
    assert [s for s, _ in got] == chat == [200, 200, 200, 400]
    steps = [r["action"] for r in _steps(sink, "runaway_guard")]
    assert steps == chat_steps == ["passed"] * 3 + ["blocked"]
    err = json.loads(got[-1][1])["error"]  # the OpenAI error object, its code the component that blocked
    assert "Bash was called 3 times with identical input" in err["message"] and err["code"] == "runaway_guard"
    assert err["type"] == "invalid_request_error"
    assert [e["kind"] for e in pg.guard_events] == ["loop"]
    # the statelessly resent history is one run, one turn (tool outputs continue it)
    assert len({u["run_id"] for u in pg.usage}) == 1 and pg.usage[-1]["run_id"], pg.usage
    assert [u["turn_seq"] for u in pg.usage] == [1, 1, 1]


@pytest.mark.parametrize("stream", [False, True])
def test_a_reply_of_thirty_web_searches_trips_the_loop_builtin(live, monkeypatch, stream):
    """RA38: a provider-executed call in a reply is one start and one result, so thirty identical searches inside ONE
    response trip the loop built-in, and the chained follow-up (only `previous_response_id`: the chain map joins it to
    the same run) is blocked."""
    proxy, addr, sink, pg, push = live
    orig = _sse
    monkeypatch.setitem(globals(), "_sse", lambda r: r if isinstance(r, bytes) else orig(r))
    proxy.guard.apply_snapshot(settings={"loop": Limit(3, 3)})
    searches = [{"type": "web_search_call", "id": f"ws_{i}", "status": "completed",
                 "action": {"type": "search", "query": "release notes"}} for i in range(30)]
    rid = f"resp_search_{stream}"
    _Up.replies.append(_resp_reply(searches, stream, rid))
    first = _post(addr, {"model": "gpt-5", "stream": stream, "input": "find the release notes"}, path=RESP)
    assert first[0] == 200
    assert _settled(proxy, 1)
    follow = _post(addr, {"model": "gpt-5", "stream": stream, "input": "and summarise", "previous_response_id": rid},
                   path=RESP)
    assert _settled(proxy, 2)
    assert follow[0] == 400, follow[1][:300]
    err = json.loads(follow[1])["error"]
    assert err["code"] == "runaway_guard" and "web_search_call was called" in err["message"], err
    assert len(_Up.bodies) == 1  # the follow-up was never forwarded
    assert [r["action"] for r in _steps(sink, "runaway_guard")] == ["passed", "blocked"]
    assert len({u["run_id"] for u in pg.usage}) == 1


def test_the_guard_caps_max_output_tokens_on_a_responses_create(live):
    proxy, addr, sink, pg, push = live
    proxy.guard.apply_snapshot(settings={}, rules=[
        {"id": "cap", "on": "before_request", "scope": "session",
         "when": {"all": [{"metric": "request.max_tokens", "op": ">", "value": 1000}]},
         "then": [{"action": "cap_max_tokens", "max": 500}]}])
    try:
        status, _ = _post(addr, {"model": "gpt-5", "input": "hi", "max_output_tokens": 4096}, path=RESP)
    finally:
        proxy.guard.apply_snapshot(settings={}, rules=[])
    assert status == 200 and _settled(proxy, 1)
    sent = json.loads(_Up.bodies[0])
    assert sent["max_output_tokens"] == 500 and "max_tokens" not in sent
