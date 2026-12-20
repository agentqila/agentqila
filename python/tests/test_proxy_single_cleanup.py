"""`_do_post` ends the run tracker's request in exactly one place (proxy hardening, goal 1).

Every exit of an admitted POST that began a tracked run (`tracker.begin`) must end it (`tracker.end_request`) once,
after the reply was sent and before the request's trace is submitted, whatever the exit: a refusal, a guard or quota
block, an upstream error, a streamed success, a client that went away, or an exception nobody expected.

HOW TO EXTEND: a new exit path in `_do_post` needs nothing; the single cleanup point in `_do_post_admitted` covers it.
To pin one, add an entry to SCENARIOS (a setup function and the status the client should see). Never add another
`tracker.end_request` call to cc_proxy.py: `test_one_end_request_call_site` fails if you do.
"""
import http.client
import importlib.util
import json
import os
import re
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from context_compiler import ContextInterceptor
from context_compiler.metrics.memory import InMemorySink
from context_compiler.runs import RunIdentity
from context_compiler.trace import TraceWriter

_DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"
REPLY = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
         "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn",
         "usage": {"input_tokens": 12, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "output_tokens": 5}}


def _sse(events):
    return "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in events).encode()


START = ("message_start", {"type": "message_start", "message": {
    "id": "m", "type": "message", "role": "assistant", "content": [], "model": "claude-opus-5-5",
    "usage": {"input_tokens": 12, "output_tokens": 1}}})
TEXT = [("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "pong"}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0})]
STOP = [("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}}),
        ("message_stop", {"type": "message_stop"})]
FULL_SSE = _sse([START, *TEXT, *STOP])


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_single_cleanup_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


class _Up(BaseHTTPRequestHandler):
    mode = "ok"  # ok | 500 | cut | slow
    hits = []  # one entry per request the fake provider received

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _Up.hits.append(self.path)
        stream = bool(json.loads(raw).get("stream"))
        if _Up.mode == "500":
            out = json.dumps({"type": "error", "error": {"type": "api_error", "message": "boom"}}).encode()
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if stream and _Up.mode in ("cut", "slow"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(_sse([START, TEXT[0]]))
            self.wfile.flush()
            if _Up.mode == "slow":  # keeps streaming until the proxy stops reading (the client went away)
                for _ in range(40):
                    time.sleep(0.05)
                    try:
                        self.wfile.write(_sse([TEXT[1]]))
                        self.wfile.flush()
                    except OSError:
                        return
            self.close_connection = True  # "cut": the stream ends before its terminal event
            return
        out = FULL_SSE if stream else json.dumps(REPLY).encode()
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
    events = []

    class CountingTracker(proxy.RunTracker):
        def begin(self, messages, workspace=""):
            out = super().begin(messages, workspace=workspace)
            events.append(("begin", out[1]))
            return out

        def end_request(self, conv, workspace=None):
            events.append(("end", conv))
            return super().end_request(conv, workspace)

    sink, pg = Sink(), FakePg()
    writer = TraceWriter(sink)
    real_submit = writer.submit

    def submit(trace):
        events.append(("submit", trace.request_id))
        return real_submit(trace)

    writer.submit = submit
    monkeypatch.setattr(proxy, "cc", cc)
    monkeypatch.setattr(proxy, "tracker", CountingTracker(cc))
    monkeypatch.setattr(proxy, "run_identity", RunIdentity())
    monkeypatch.setattr(proxy, "ANTHROPIC_API", "%s:%d" % up.server_address[:2])
    monkeypatch.setattr(proxy, "UPSTREAM_SCHEME", "http")
    monkeypatch.setattr(proxy, "trace_writer", writer)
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
    _Up.mode = "ok"
    _Up.hits.clear()
    yield SimpleNamespace(proxy=proxy, addr=srv.server_address[:2], events=events, handled=handled, pg=pg)
    srv.shutdown()
    up.shutdown()
    _Up.mode = "ok"


def _wait(pred, timeout=8.0):
    end = time.monotonic() + timeout
    while not pred() and time.monotonic() < end:
        time.sleep(0.01)
    return pred()


def _payload(stream=False):
    return {"model": "claude-opus-5-5", "max_tokens": 64, "stream": stream,
            "system": "You are a helpful assistant.",
            "messages": [{"role": "user", "content": "say pong please"}]}


LAST_BODY = []
#: Request headers a scenario adds (set with monkeypatch.setitem, so they go with the test).
EXTRA_HEADERS = {}


def _post(addr, payload, path="/v1/messages"):
    hdr = {"Content-Type": "application/json", "anthropic-version": "2023-06-01",
           "User-Agent": "claude-cli/2.1.291 (external, cli)", **EXTRA_HEADERS}
    c = http.client.HTTPConnection(*addr, timeout=30)
    try:
        c.request("POST", path, body=json.dumps(payload).encode(), headers=hdr)
        r = c.getresponse()
        LAST_BODY[:] = [r.read()]
        return r.status
    except (http.client.HTTPException, OSError):
        return None  # the proxy closed the connection without an answer
    finally:
        c.close()


def _post_and_leave(addr, payload):
    """A streaming client that reads the first bytes and goes away."""
    body = json.dumps(payload).encode()
    s = socket.create_connection(addr, timeout=10)
    s.sendall(b"POST /v1/messages HTTP/1.1\r\nHost: localhost:" + str(addr[1]).encode() + b"\r\nContent-Type: application/json\r\n"
              b"anthropic-version: 2023-06-01\r\nUser-Agent: claude-cli/2.1.291 (external, cli)\r\n"
              b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
    first = s.recv(64)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
    s.close()  # an RST: the proxy's next write fails
    return 200 if first.startswith(b"HTTP/") and b" 200 " in first else first


# ── the exit scenarios ───────────────────────────────────────────────────────────────────────────────────────────

def _decision(block=None, quota=None):
    return SimpleNamespace(block=block, quota=quota, edits=[])


def _noop(*a, **k):
    return None


def s_json_ok(mp, px):
    pass


def s_sse_ok(mp, px):
    pass


def s_upstream_500(mp, px):
    _Up.mode = "500"


def s_upstream_unreachable(mp, px):
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()  # nothing listens there now
    mp.setattr(px, "ANTHROPIC_API", f"127.0.0.1:{port}")


def s_stream_cut(mp, px):
    _Up.mode = "cut"


def s_client_disconnect(mp, px):
    _Up.mode = "slow"


def s_moderation_block(mp, px):
    mp.setattr(px, "_moderate_request", lambda *a, **k: {"block": True, "block_message": "blocked by test"})
    mp.setattr(px, "_moderation_record", _noop)


def s_secret_guard_unavailable(mp, px):
    def boom(*a, **k):
        raise px.SecretGuardUnavailable("test")
    mp.setattr(px, "_moderate_request", boom)


def s_guard_block(mp, px):
    mp.setattr(px, "_guard_step", lambda *a, **k: _decision(SimpleNamespace(kind="loop", message="stop (test)")))
    mp.setattr(px, "_decision_record", _noop)


def s_quota_block(mp, px):
    mp.setattr(px, "_guard_step", lambda *a, **k: _decision(
        SimpleNamespace(kind=px.QUOTA_KIND, message="quota (test)"), {"retry_after": 2}))
    mp.setattr(px, "_decision_record", _noop)


def s_quota_fail_closed(mp, px):
    mp.setattr(px, "_guard_step", lambda *a, **k: _decision(None, {"state": "error"}))
    mp.setattr(px, "_quota_fail_closed", lambda: True)


def s_throttle_block(mp, px):
    mp.setattr(px, "_guard_step", lambda *a, **k: _decision())
    mp.setattr(px, "_rule_wait", lambda *a, **k: "throttled (test)")
    mp.setattr(px, "_drop_edits", _noop)
    mp.setattr(px, "_decision_record", _noop)


def s_stale_block(mp, px):
    mp.setitem(px.STALE, "mode", "block")
    mp.setattr(px, "_stale_truncate", lambda trace, data, body, *a, **k: (body, True))


def s_cache_miss_block(mp, px):
    mp.setattr(px, "_cache_guard_step", lambda trace, run_ctx, conv, body, *a, **k: (
        body, {"message": "cache miss (test)", "cause": "test", "est_usd": 0.1, "prefix_tokens": 10}))


def s_reply_refused(mp, px):
    def boom(*a, **k):
        raise px.SecretGuardUnavailable("test")
    mp.setattr(px, "_scan_reply", boom)


def s_new_return_without_cleanup(mp, px):
    """A future early return that answers and returns without ending the run itself (here: the debug hold)."""
    mp.setattr(px, "DEBUG", object())
    mp.setattr(px, "_debug_sync", _noop)

    def hold(self, trace, *a, **k):
        self._send_refusal("anthropic", 403, "debug_refused")
        return False
    mp.setattr(px.CCProxyHandler, "_debug_hold", hold)


def s_ask_first_reply(mp, px):
    """Prompt scoring asks a clarifying question instead of calling the API (the ask-first branch)."""
    mp.setattr(px.PROMPT_CFG, "enabled", True)
    mp.setattr(px, "prompt_scoring", None)
    mp.setattr(px, "_prompt_parts", lambda *a, **k: {"prompt": "say pong please"})
    mp.setattr(px, "_trace_prompt_scoring", _noop)
    mp.setattr(px, "_readiness_mode", lambda *a, **k: "off")
    mp.setattr(px, "_ask_first_decision", lambda *a, **k: SimpleNamespace(action="asked", questions=["Which pong?"]))
    mp.setattr(px, "_trace_ask_first", _noop)


def s_tool_gate_refused(mp, px):
    """The tool gate cannot answer for the upstream reply: fail closed, 502 tool_gate_error."""
    ident = {"org": "o", "workspace": "", "principal": "p", "role": "viewer", "credential_id": "c", "chain": [],
             "unattributed": False, "project": None, "conversation": ""}
    mp.setattr(px.CCProxyHandler, "_identify", lambda self, trace, path: (dict(ident), None))
    mp.setattr(px, "TOOL_ACCESS", object())
    mp.setattr(px.CCProxyHandler, "_tool_filter", lambda self, trace, data, body, *a: (data, body, object()))
    mp.setattr(px.CCProxyHandler, "_tool_withhold_reply", lambda self, trace, gate, resp_body: None)
    mp.setattr(px, "_budget_counted", lambda *a, **k: False)


def s_debug_hold_rejected(mp, px):
    """The real `_debug_hold`: debug mode rejects the request (a guard block from inside the helper)."""
    mp.setattr(px, "DEBUG", SimpleNamespace(admit=lambda facts, ctx: {"decision": "reject", "message": "held (test)"}))
    mp.setattr(px, "_debug_sync", _noop)


def s_prompt_refused(mp, px):
    """The request opts in to a registry prompt (X-AQ-Prompt) and the registry cannot answer: refused 503, fail closed,
    never forwarded without its prompt. The refusal comes before compression, so before the run tracker's begin."""
    mp.setitem(EXTRA_HEADERS, "X-AQ-Prompt", "greeter@production")
    mp.setattr(px, "PROMPTS", None)


def s_unexpected_exception(mp, px):
    def boom(*a, **k):
        raise RuntimeError("an exception nobody expected")
    mp.setattr(px, "_auto_cache", boom)


#: name -> (setup, stream?, the client's status; None: the connection closed without an answer, 'error': any >= 500)
SCENARIOS = {
    "json_ok": (s_json_ok, False, 200),
    "sse_ok": (s_sse_ok, True, 200),
    "upstream_500": (s_upstream_500, False, 500),
    "upstream_unreachable": (s_upstream_unreachable, False, "error"),
    "stream_cut": (s_stream_cut, True, 200),
    "client_disconnect": (s_client_disconnect, True, "leave"),
    "moderation_block": (s_moderation_block, False, 400),
    "secret_guard_unavailable": (s_secret_guard_unavailable, False, 503),
    "guard_block": (s_guard_block, False, 400),
    "quota_block": (s_quota_block, False, 429),
    "quota_fail_closed": (s_quota_fail_closed, False, 503),
    "throttle_block": (s_throttle_block, False, 400),
    "stale_block": (s_stale_block, False, 422),
    "cache_miss_block": (s_cache_miss_block, False, 409),
    "reply_refused": (s_reply_refused, False, 503),
    "new_return_without_cleanup": (s_new_return_without_cleanup, False, 403),
    "ask_first_reply": (s_ask_first_reply, False, 200),
    "tool_gate_refused": (s_tool_gate_refused, False, 502),
    "debug_hold_rejected": (s_debug_hold_rejected, False, 400),
    "unexpected_exception": (s_unexpected_exception, False, None),
    "prompt_refused": (s_prompt_refused, False, 503),
}
#: Exits answered before `tracker.begin` (the run tracker's request never began): the single cleanup point still runs
#: (the trace is submitted once) and ends nothing.
BEFORE_RUN = {"prompt_refused"}


def _ask_first_seen(body, hits):
    assert b"Which pong?" in body, body  # the clarifying question: prompt scoring really ran
    assert b"Done." not in body, body  # not the provider's reply
    assert hits == [], "ask-first answers without calling the provider"


def _tool_gate_seen(body, hits):
    assert b"tool_gate_error" in body, body
    assert len(hits) == 1, "the provider answered; its reply was withheld"


def _debug_hold_seen(body, hits):
    assert b"held (test)" in body, body
    assert hits == [], "a debug-mode reject never reaches the provider"


#: name -> check(body, upstream hits) proving the scenario's own exit answered (not a forwarded reply)
def _prompt_refused_seen(body, hits):
    assert b"prompt_registry_unavailable" in body, body
    assert hits == [], "a request that opted in to a prompt is never forwarded without it"


DISTINCT = {"ask_first_reply": _ask_first_seen, "tool_gate_refused": _tool_gate_seen,
            "debug_hold_rejected": _debug_hold_seen, "prompt_refused": _prompt_refused_seen}


def test_ask_first_check_fails_when_prompt_scoring_stays_off(live):
    """With prompt scoring left off, the request is forwarded and the ask-first check rejects the reply."""
    status = _post(live.addr, _payload())
    assert status == 200
    with pytest.raises(AssertionError):
        _ask_first_seen(LAST_BODY[0], list(_Up.hits))


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_every_exit_ends_the_tracked_run_once_before_the_trace_is_submitted(live, monkeypatch, name):
    setup, stream, want = SCENARIOS[name]
    setup(monkeypatch, live.proxy)
    if want == "leave":
        status = _post_and_leave(live.addr, _payload(stream=True))
        assert status == 200
    else:
        status = _post(live.addr, _payload(stream=stream))
        if want == "error":
            assert status is not None and status >= 500, status
        else:
            assert status == want, (name, status)
        if name in DISTINCT:  # the exit really taken, never a normal forwarded reply with the same status
            DISTINCT[name](LAST_BODY[0] if LAST_BODY else b"", list(_Up.hits))
    assert _wait(lambda: live.handled and any(e[0] == "submit" for e in live.events)), live.events
    begins = [e for e in live.events if e[0] == "begin"]
    ends = [e for e in live.events if e[0] == "end"]
    if name in BEFORE_RUN:
        assert begins == [] and ends == [], f"{name}: refused before the run began, nothing to end: {live.events}"
        assert [e[0] for e in live.events].count("submit") == 1, live.events
        return
    assert len(begins) == 1, live.events
    assert ends == [("end", begins[0][1])], f"{name}: the run must end exactly once, got {live.events}"
    kinds = [e[0] for e in live.events]
    assert kinds.index("end") < kinds.index("submit"), f"{name}: end_request runs before the trace finally"
    if name in ("json_ok", "sse_ok"):
        assert _wait(lambda: len(live.pg.usage) == 1), "the usage record is written as before"


@pytest.mark.parametrize("name", ["json_ok", "unexpected_exception"])
def test_a_failing_run_end_is_logged_by_type_and_never_masks_the_request(live, monkeypatch, caplog, name):
    setup, stream, want = SCENARIOS[name]
    setup(monkeypatch, live.proxy)
    seen = []

    def broken_end(conv, workspace=None):
        seen.append(conv)
        raise ValueError("sk-secret-content-in-a-sink-error")

    monkeypatch.setattr(live.proxy.tracker, "end_request", broken_end)
    caplog.set_level("WARNING")
    raised = []
    real = live.proxy.CCProxyHandler._do_post

    def spy(self, trace):
        try:
            return real(self, trace)
        except BaseException as e:
            raised.append(type(e).__name__)
            raise

    monkeypatch.setattr(live.proxy.CCProxyHandler, "_do_post", spy)
    assert _post(live.addr, _payload()) == want
    assert _wait(lambda: any(e[0] == "submit" for e in live.events)), "the trace is still submitted"
    assert len(seen) == 1
    text = caplog.text
    assert "ValueError" in text and "sk-secret-content" not in text
    if name == "unexpected_exception":
        assert raised == ["RuntimeError"]  # the original exception, not the cleanup's


def test_a_request_refused_before_its_run_began_ends_nothing(live):
    status = _post(live.addr, {"model": "x", "input": "hi"}, path="/v1/responses/unknown/route")
    assert status is not None and 400 <= status < 500
    assert _wait(lambda: bool(live.handled))
    assert not [e for e in live.events if e[0] in ("begin", "end")], live.events


def test_one_end_request_call_site():
    """The run tracker's request ends in one place only (see the module docstring for how to extend)."""
    src = (_DEMO / "cc_proxy.py").read_text(encoding="utf-8")
    calls = re.findall(r"^(?!\s*#).*\btracker\.end_request\(", src, flags=re.M)
    assert len(calls) == 1, f"{len(calls)} tracker.end_request call sites; the single cleanup point is the only one"
