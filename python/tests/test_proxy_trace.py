"""The proxy records one execution trace per request (fake upstream, in-memory interceptor)."""
import http.client
import importlib.util
import io
import json
import os
import socket
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from context_compiler import ContextInterceptor
from context_compiler.interceptor import _get_current_request
from context_compiler.metrics.memory import InMemorySink
from context_compiler.prompt_scoring.ask_first import Verdict
from context_compiler.prompt_scoring.config import PromptScoringConfig
from context_compiler.trace import COMPONENT_IDS, TraceRecorder, TraceWriter

_DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"
_LOOPBACK_IP = ".".join(("127", "0", "0", "1"))  # access-log text only; sockets use "localhost"
LOG = "\n".join(f'INFO:     {_LOOPBACK_IP}:{5000 + i} - "GET /x HTTP/1.1" 200 OK' for i in range(60))
REPLY = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
         "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn",
         "usage": {"input_tokens": 12, "cache_read_input_tokens": 3000, "cache_creation_input_tokens": 0,
                   "output_tokens": 5}}
_EVENTS = [
    ("message_start", {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant",
                       "content": [], "model": "claude-opus-5-5",
                       "usage": {"input_tokens": 12, "cache_read_input_tokens": 3000, "output_tokens": 1}}}),
    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Done."}}),
    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}}),
    ("message_stop", {"type": "message_stop"}),
]
SSE = "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in _EVENTS).encode()


def _reply_bytes(text, stream):
    """REPLY / SSE with the reply text replaced."""
    if not stream:
        return json.dumps({**REPLY, "content": [{"type": "text", "text": text}]}).encode()
    events = [(e, {**d, "delta": {"type": "text_delta", "text": text}} if e == "content_block_delta" else d)
              for e, d in _EVENTS]
    return "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in events).encode()


@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_trace_test", _DEMO / "cc_proxy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


class _Upstream(BaseHTTPRequestHandler):
    bodies: list = []
    status = 200          # HTTP status of the non-stream reply
    broken_stream = False  # send one chunk of a chunked SSE reply, then drop the connection
    reply_text = "Done."   # text of the model's reply
    delay = 0.0            # seconds before the reply's headers (time to first byte)
    stream_gap = 0.0       # seconds between the first SSE event and the rest of a streamed reply

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _Upstream.bodies.append(raw)
        try:
            stream = bool(json.loads(raw).get("stream"))
        except ValueError:
            stream = False
        if _Upstream.delay:
            time.sleep(_Upstream.delay)
        if stream and _Upstream.stream_gap and not _Upstream.broken_stream:
            out = _reply_bytes(_Upstream.reply_text, True)
            cut = out.index(b"\n\n") + 2
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out[:cut])
            self.wfile.flush()
            time.sleep(_Upstream.stream_gap)
            self.wfile.write(out[cut:])
            return
        if stream and _Upstream.broken_stream:
            first = SSE[:SSE.index(b"\n\n") + 2]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"%x\r\n%s\r\n" % (len(first), first))
            self.wfile.write(b"400\r\npartial")  # chunk cut short
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
            self.close_connection = True
            return
        out = _reply_bytes(_Upstream.reply_text, stream)
        self.send_response(200 if stream else _Upstream.status)
        self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


class TraceSink:
    def __init__(self):
        self.rows = []

    def emit_trace_steps(self, rows):
        self.rows.extend(rows)


class FakePg:
    def __init__(self):
        self.usage = []

    def emit_llm_usage(self, row):
        self.usage.append(row)


@pytest.fixture
def live(proxy, monkeypatch):
    up = ThreadingHTTPServer(("localhost", 0), _Upstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    cc = ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=True, guardrails=True,
                            redact_pii=True, on_secrets="block", agent_id="claude-code", metrics_sink=InMemorySink(),
                            context_window=0)  # fixed O2: the default adaptive level is O0 on small requests
    sink, pg = TraceSink(), FakePg()
    monkeypatch.setattr(proxy, "cc", cc)
    monkeypatch.setattr(proxy, "tracker", proxy.RunTracker(cc))
    # Connect to the bound numeric address: "localhost" tries IPv6 first on Windows (2 s stall).
    monkeypatch.setattr(proxy, "ANTHROPIC_API", "%s:%d" % up.server_address[:2])
    monkeypatch.setattr(proxy, "UPSTREAM_SCHEME", "http")
    monkeypatch.setattr(proxy, "trace_writer", TraceWriter(sink))
    monkeypatch.setattr(proxy, "pg_sink", pg)
    monkeypatch.setattr(proxy, "cbe", None)
    monkeypatch.setattr(proxy, "_config_rules_error", None)
    monkeypatch.setattr(proxy, "VAULT_ENABLED", False)
    monkeypatch.setattr(proxy, "TRACE_ENABLED", True)
    # Count finished handler calls so tests know when do_POST (incl. trace submit) has returned.
    handled = []
    real_do_post = proxy.CCProxyHandler.do_POST

    def counted(self):
        try:
            real_do_post(self)
        finally:
            handled.append(1)

    monkeypatch.setattr(proxy.CCProxyHandler, "do_POST", counted)
    srv = ThreadingHTTPServer(("localhost", 0), proxy.CCProxyHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _Upstream.bodies.clear()
    _Upstream.status = 200
    _Upstream.broken_stream = False
    _Upstream.reply_text = "Done."
    _Upstream.delay = 0.0
    _Upstream.stream_gap = 0.0
    proxy._test_handled = handled
    yield proxy, srv.server_address[:2], sink, pg
    srv.shutdown()
    up.shutdown()


def _post(addr, payload, headers=None, raw=None, path="/v1/messages"):
    c = http.client.HTTPConnection(*addr, timeout=30)
    body = raw if raw is not None else json.dumps(payload).encode()
    c.request("POST", path, body=body, headers={
        "Content-Type": "application/json", "anthropic-version": "2023-06-01",
        "User-Agent": "claude-cli/2.1.291 (external, cli)", **(headers or {})})
    r = c.getresponse()
    try:
        return r.status, r.read()
    except http.client.IncompleteRead as e:
        return r.status, e.partial


def _request(**extra):
    return {"model": "claude-opus-5-5", "max_tokens": 64,
            "system": "You are Claude Code, Anthropic's official CLI for Claude.",
            "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
            "messages": [
                {"role": "user", "content": "run the server tests"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "Bash",
                                                   "input": {"command": "pytest"}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": LOG}]}],
            **extra}


def _wait(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while not pred() and time.monotonic() < end:
        time.sleep(0.01)
    return pred()


def _settled(proxy, n=1):
    """Poll (5 s deadline) until n requests were fully handled and their traces written."""
    return _wait(lambda: len(proxy._test_handled) >= n and proxy.trace_writer.drain(0))


def _by(rows):
    return {r["component"]: r for r in rows if r["component"] != "pii_vault"} | {
        "pii_vault": [r for r in rows if r["component"] == "pii_vault"]}


def test_one_request_one_trace_with_linked_usage(live):
    proxy, port, sink, pg = live
    status, body = _post(port, _request())
    assert status == 200 and json.loads(body)["content"][0]["text"] == "Done."
    assert _settled(proxy)
    rows = sink.rows
    rid = rows[0]["request_id"]
    assert uuid.UUID(rid).version == 4
    assert {r["request_id"] for r in rows} == {rid}
    assert [r["seq"] for r in rows] == list(range(1, len(rows) + 1))
    order = [COMPONENT_IDS.index(r["component"]) for r in rows]
    assert order == sorted(order)
    by = _by(rows)
    assert rows[0]["component"] == "provider_policy"
    assert by["provider_policy"]["decision"] == "anthropic+claude_code"
    assert json.loads(by["provider_policy"]["detail"])["rules"]["model_routing"] is False
    assert by["log_collapse"]["action"] == "applied"
    assert by["dictionary"]["action"] == "skipped"
    assert by["forward"]["action"] == "passed" and by["forward"]["decision"].startswith("HTTP 200")
    assert by["response_scan"]["action"] == "passed"
    assert by["usage_record"]["action"] == "applied"
    assert by["prompt_scoring"]["action"] == "skipped" and by["ask_first"]["action"] == "skipped"
    assert len(by["pii_vault"]) == 1
    assert _wait(lambda: pg.usage) and pg.usage[0]["request_id"] == rid
    assert all(r["span_id"] for r in rows) and all(r["conversation_id"] for r in rows)


def test_streamed_request_is_traced(live):
    proxy, port, sink, pg = live
    status, body = _post(port, _request(stream=True))
    assert status == 200 and b"Done." in body
    assert _settled(proxy)
    by = _by(sink.rows)
    assert by["forward"]["decision"] == "HTTP 200 (stream)"
    assert by["response_scan"]["action"] == "passed"
    assert by["usage_record"]["action"] == "applied"
    assert _wait(lambda: pg.usage) and pg.usage[0]["request_id"] == sink.rows[0]["request_id"]


def test_interrupted_stream_records_response_scan_and_usage_as_error(live):
    proxy, port, sink, pg = live
    _Upstream.broken_stream = True
    status, _ = _post(port, _request(stream=True))
    assert status == 200
    assert _settled(proxy)
    by = _by(sink.rows)
    assert by["response_scan"]["action"] == "error" and by["response_scan"]["decision"] == "stream interrupted"
    # hardening D10 (Task 8): an incomplete stream keeps its usage row, marked incomplete and partial
    assert by["usage_record"]["action"] == "applied"
    assert _wait(lambda: pg.usage)
    row = pg.usage[0]
    assert (row["completion"], row["usage_basis"]) == ("incomplete", "partial")


def test_upstream_error_status_is_a_warned_forward(live):
    proxy, port, sink, _ = live
    _Upstream.status = 500
    status, _ = _post(port, _request())
    assert status == 500
    assert _settled(proxy)
    by = _by(sink.rows)
    assert by["forward"]["action"] == "warned" and by["forward"]["decision"] == "upstream HTTP 500"
    assert by["usage_record"]["action"] == "skipped"


@pytest.mark.parametrize("client", ["claude_code", "sdk"])
def test_trace_never_contains_secrets(live, client):
    proxy, port, sink, _ = live
    req = _request() if client == "claude_code" else _sdk_request()
    req["messages"][2]["content"][0]["content"] = LOG + "\nexport OPENAI_API_KEY=sk-" + "A7" * 20
    status, _ = _post(port, req, headers={"x-api-" "key": "sk-" "ant-api03-" + "B" * 40, **_ua(client)})
    assert status == 200
    assert _settled(proxy)
    blob = json.dumps(sink.rows)
    assert "A7" * 10 not in blob and "B" * 20 not in blob
    # Claude Code: warned and forwarded; any other client: blocked.
    assert _by(sink.rows)["secret_guard"]["action"] == ("warned" if client == "claude_code" else "blocked")


EMAIL = "alice" + "@" + "example.com"
ANT_KEY = "sk-" "ant-" "api03-" + "K" * 30 + "-" + "z_" * 8


def _ua(client):
    return {} if client == "claude_code" else {"User-Agent": "anthropic-python/1.2.0"}


def _sdk_request(**extra):
    """The same request from an application using the SDK (not Claude Code)."""
    return _request(system="You are a helpful assistant.", **extra)


def _sensitive(req):
    """A user message with an email and an IP; a tool result with an Anthropic-shaped key."""
    req["messages"][0]["content"] = f"mail {EMAIL} when {_LOOPBACK_IP} is back up"
    req["messages"][2]["content"][0]["content"] = f"ANTHROPIC_API_KEY={ANT_KEY}\nPORT=8000"
    return req


def test_claude_code_traffic_is_forwarded_unmasked_and_secrets_warned(live):
    proxy, addr, sink, _ = live
    assert _post(addr, _sensitive(_request()))[0] == 200 and _settled(proxy)
    sent = _Upstream.bodies[-1].decode()
    assert EMAIL in sent and _LOOPBACK_IP in sent and ANT_KEY in sent
    assert "[EMAIL_" not in sent and "[IPV4_" not in sent and "BLOCKED" not in sent
    by = _by(sink.rows)
    assert json.loads(by["provider_policy"]["detail"])["rules"]["secrets_block"] is False
    sg = by["secret_guard"]
    assert sg["action"] == "warned"
    assert "secret-looking string sent upstream (warn mode): 1 found (anthropic_key)" in sg["decision"]
    assert "K" * 20 not in json.dumps(sink.rows)
    assert any("PII not masked" in r["decision"] for r in by["pii_vault"])


def test_other_clients_are_masked_and_blocked_as_before(live):
    proxy, addr, sink, _ = live
    assert _post(addr, _sensitive(_sdk_request()), headers=_ua("sdk"))[0] == 200 and _settled(proxy)
    sent = _Upstream.bodies[-1].decode()
    assert EMAIL not in sent and _LOOPBACK_IP not in sent and "K" * 20 not in sent
    assert "BLOCKED by guardrail 'secrets/detected'" in sent
    by = _by(sink.rows)
    assert by["provider_policy"]["decision"] == "anthropic+sdk"
    assert by["secret_guard"]["action"] == "blocked"


def test_policy_overrides_restore_masking_for_claude_code(live, monkeypatch):
    proxy, addr, sink, _ = live
    monkeypatch.setattr(proxy, "POLICY_OVERRIDES",
                        {"anthropic+claude_code": {"pii_redaction": True, "secrets_block": True}})
    assert _post(addr, _sensitive(_request()))[0] == 200 and _settled(proxy)
    sent = _Upstream.bodies[-1].decode()
    assert EMAIL not in sent and "K" * 20 not in sent
    assert _by(sink.rows)["secret_guard"]["action"] == "blocked"


@pytest.mark.parametrize("stream", [False, True])
def test_claude_code_reply_with_a_secret_is_warned_not_blocked(live, stream):
    proxy, addr, sink, _ = live
    _Upstream.reply_text = f"Set ANTHROPIC_API_KEY={ANT_KEY} in the test env."
    status, body = _post(addr, _request(stream=stream))
    assert status == 200 and _settled(proxy)
    assert ANT_KEY.encode() in body and b"BLOCKED" not in body
    rs = _by(sink.rows)["response_scan"]
    assert rs["action"] == "warned"
    assert "secret-looking string in reply forwarded (warn mode)" in rs["decision"]
    assert "anthropic_key" in rs["decision"]
    assert "K" * 20 not in json.dumps(sink.rows)


@pytest.mark.parametrize("stream", [False, True])
def test_other_clients_reply_with_a_secret_is_blocked(live, stream):
    proxy, addr, sink, _ = live
    _Upstream.reply_text = f"Set ANTHROPIC_API_KEY={ANT_KEY} in the test env."
    status, body = _post(addr, _sdk_request(stream=stream), headers=_ua("sdk"))
    assert status == 200 and _settled(proxy)
    assert b"K" * 20 not in body and b"BLOCKED by guardrail" in body
    assert _by(sink.rows)["response_scan"]["action"] == "blocked"


def test_safety_overrides_mapping(proxy):
    """Only an explicit off relaxes a default; a missing or broken policy keeps them."""
    assert proxy._safety_overrides(None) == (None, None)
    assert proxy._safety_overrides({"rules": {}}) == (None, None)
    assert proxy._safety_overrides({"rules": "garbage"}) == (None, None)
    assert proxy._safety_overrides({"rules": {"pii_redaction": False, "secrets_block": False}}) == (False, "warn")
    assert proxy._safety_overrides({"rules": {"pii_redaction": True, "secrets_block": True}}) == (None, None)


def test_unparseable_body_forwarded_unchanged_and_traced(live):
    """An unparseable body is forwarded byte-for-byte; the policy is still resolved first
    (model unknown, so provider/client come from the path and headers)."""
    proxy, port, sink, _ = live
    raw = b'{"model": "claude-opus-5-5", "messages": [ not json'
    status, _ = _post(port, None, raw=raw)
    assert status == 200 and _Upstream.bodies[-1] == raw
    assert _settled(proxy)
    rows = sink.rows
    by = _by(rows)
    assert rows[0]["component"] == "provider_policy" and rows[0]["action"] == "applied"
    assert by["provider_policy"]["decision"] == "anthropic+claude_code"
    assert by["compiler"]["action"] == "error" and "JSONDecodeError" in by["compiler"]["decision"]
    assert by["forward"]["decision"].startswith("HTTP 200")


def test_non_messages_path_resolves_policy_first(live):
    proxy, port, sink, _ = live
    status, _ = _post(port, {"anything": 1}, path="/v1/complete")
    assert status == 200
    assert _settled(proxy)
    rows = sink.rows
    assert rows[0]["component"] == "provider_policy" and rows[0]["action"] == "applied"
    assert _by(rows)["forward"]["action"] == "passed"


def test_tracing_does_not_change_upstream_bytes(live, monkeypatch):
    proxy, port, _, _ = live
    for n, enabled in enumerate((True, False), start=1):
        monkeypatch.setattr(proxy, "TRACE_ENABLED", enabled)
        monkeypatch.setattr(proxy, "tracker", proxy.RunTracker(proxy.cc))
        assert _post(port, _request())[0] == 200
        assert _settled(proxy, n)
    assert len(_Upstream.bodies) == 2 and _Upstream.bodies[0] == _Upstream.bodies[1]


def test_broken_trace_sink_does_not_affect_request(live, monkeypatch):
    proxy, port, _, _ = live

    class Boom:
        def emit_trace_steps(self, rows):
            raise RuntimeError("db down")

    w = TraceWriter(Boom())
    monkeypatch.setattr(proxy, "trace_writer", w)
    status, body = _post(port, _request())
    assert status == 200 and json.loads(body)["content"][0]["text"] == "Done."
    assert _settled(proxy) and _wait(lambda: w.failed == 1)


def test_policy_failure_is_recorded_and_compression_still_runs(live, monkeypatch):
    proxy, port, sink, _ = live

    def boom(*a, **k):
        raise RuntimeError("policy exploded")

    monkeypatch.setattr(proxy, "resolve_policy", boom)
    status, _ = _post(port, _request())
    assert status == 200
    assert _settled(proxy)
    by = _by(sink.rows)
    assert by["provider_policy"]["action"] == "error"
    assert by["log_collapse"]["action"] == "applied"


def test_failing_trace_helpers_fail_open(live, monkeypatch):
    proxy, port, sink, _ = live

    def boom(*a, **k):
        raise RuntimeError("trace helper exploded")

    monkeypatch.setattr(proxy, "_trace_ask_first", boom)
    monkeypatch.setattr(proxy, "_trace_prompt_scoring", boom)
    status, body = _post(port, _request())
    assert status == 200 and json.loads(body)["content"][0]["text"] == "Done."
    assert _settled(proxy)
    by = _by(sink.rows)
    assert by["ask_first"]["action"] == "error" and by["prompt_scoring"]["action"] == "error"
    assert by["log_collapse"]["action"] == "applied" and by["forward"]["action"] == "passed"


def test_trace_disabled_records_nothing_but_usage_still_linked(live, monkeypatch):
    proxy, port, sink, pg = live
    monkeypatch.setattr(proxy, "TRACE_ENABLED", False)
    status, _ = _post(port, _request())
    assert status == 200
    assert _settled(proxy) and sink.rows == []
    assert _wait(lambda: pg.usage) and uuid.UUID(pg.usage[0]["request_id"])


def test_ask_first_block_is_traced_without_forward(live, monkeypatch):
    proxy, port, sink, _ = live
    monkeypatch.setattr(proxy, "PROMPT_CFG", PromptScoringConfig(enabled=True, ask_first="block"))
    monkeypatch.setattr(proxy, "prompt_scoring", None)
    monkeypatch.setattr(proxy, "_prompt_parts",
                        lambda b, a: {"user": {"text": "do it", "hash": "h"}, "human_turn": True})
    monkeypatch.setattr(proxy, "_ask_first_decision",
                        lambda *a, **k: Verdict("asked", questions=["Which file?"]))
    status, _ = _post(port, _request())
    assert status == 200 and _Upstream.bodies == []
    assert _settled(proxy)
    by = _by(sink.rows)
    assert by["ask_first"]["action"] == "blocked" and "1 clarifying" in by["ask_first"]["decision"]
    assert "forward" not in by


class RecordingSink:
    """Counts what would become cc_telemetry (emit) and cc_content (emit_content) rows."""

    def __init__(self):
        self.packets, self.contents = [], []

    def emit(self, packet):
        self.packets.append(packet)

    def emit_content(self, **kw):
        self.contents.append(kw)


def _recording_cc(proxy, monkeypatch, seen):
    rec = RecordingSink()
    cc = ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=True, guardrails=True,
                            redact_pii=True, on_secrets="block", agent_id="claude-code", metrics_sink=rec,
                            store_content=True, lineage=True, context_window=0)
    monkeypatch.setattr(proxy, "cc", cc)
    monkeypatch.setattr(proxy, "tracker", proxy.RunTracker(cc))
    monkeypatch.setattr(proxy, "seen_history", seen)
    return rec


def _two_turns():
    """Turn 2 resends turn 1's history unchanged and adds two new pieces."""
    first = _request()
    second = _request()
    second["messages"] += [
        {"role": "assistant", "content": [{"type": "text", "text": "The tests failed on the second run."},
                                          {"type": "tool_use", "id": "toolu_2", "name": "Bash",
                                           "input": {"command": "pytest -x"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_2",
                                      "content": "1 failed, 3 passed in 0.4s"}]}]
    return first, second


def _requested(rec):
    """Request pieces only (the reply scan of "Done." also goes through intercept_value)."""
    return [p for p in rec.packets if p.source_name != "assistant_response"]


def test_resent_history_is_not_re_recorded(live, monkeypatch):
    proxy, addr, sink, _ = live
    rec = _recording_cc(proxy, monkeypatch, proxy.SeenHistory())
    first, second = _two_turns()
    assert _post(addr, first)[0] == 200 and _settled(proxy, 1)
    turn1 = len(_requested(rec))
    assert turn1 == 3  # system prompt, user message, tool result
    contents1 = len(rec.contents)
    assert _post(addr, second)[0] == 200 and _settled(proxy, 2)
    new = _requested(rec)[turn1:]
    assert sorted(p.source_name for p in new) == ["Bash", "assistant"]  # only the two new pieces
    assert len(rec.contents) - contents1 == 2 + 1  # the two new pieces + the reply scan
    # The trace still sees every piece, and says how many were new vs resent.
    rid2 = sink.rows[-1]["request_id"]
    rows2 = [r for r in sink.rows if r["request_id"] == rid2]
    by2 = _by(rows2)
    assert by2["log_collapse"]["action"] == "applied"  # the resent LOG was still compressed
    usage = [r for r in rows2 if r["component"] == "usage_record"]
    assert len(usage) == 1  # the counts ride on the one usage_record row, not a step of their own
    detail = json.loads(usage[0]["detail"])
    assert detail["pieces_new"] == 2 and detail["pieces_resent"] == 3 and "input_tokens" in detail
    rid1 = sink.rows[0]["request_id"]
    usage1 = [r for r in sink.rows if r["request_id"] == rid1 and r["component"] == "usage_record"]
    assert len(usage1) == 1
    d1 = json.loads(usage1[0]["detail"])
    assert (d1["pieces_new"], d1["pieces_resent"]) == (3, 0)


def test_history_counts_ride_on_a_skipped_usage_record(live, monkeypatch):
    proxy, addr, sink, _ = live
    _recording_cc(proxy, monkeypatch, proxy.SeenHistory())
    _Upstream.status = 500
    assert _post(addr, _request())[0] == 500 and _settled(proxy)
    usage = [r for r in sink.rows if r["component"] == "usage_record"]
    assert len(usage) == 1 and usage[0]["action"] == "skipped"
    d = json.loads(usage[0]["detail"])
    assert {k: d[k] for k in ("pieces_new", "pieces_resent")} == {"pieces_new": 3, "pieces_resent": 0}
    # the request's compression totals ride on the same row; no usage → no est. $. The row's field set is the one in
    # docs/compatibility.md ("Usage-record detail"): `compression_scope` joined it with 5dcd0dab.
    assert set(d) == {"pieces_new", "pieces_resent", "compression_tokens_saved", "compression_tokens_added",
                      "compression_usd_saved", "compression_scope"} and d["compression_usd_saved"] == 0.0
    assert isinstance(d["compression_scope"], dict)
    assert "recorded" not in usage[0]["decision"]


def test_conversations_sharing_a_first_message_are_both_recorded(live, monkeypatch):
    proxy, addr, _, _ = live
    rec = _recording_cc(proxy, monkeypatch, proxy.SeenHistory())
    a = _request()
    b = _request()
    b["messages"][2]["content"][0]["content"] = "collected 0 items"  # same first message, other history
    assert _post(addr, a)[0] == 200 and _settled(proxy, 1)
    assert _post(addr, b)[0] == 200 and _settled(proxy, 2)
    assert len(_requested(rec)) == 3 + 3


def test_a_piece_that_failed_is_recorded_when_resent(live, monkeypatch):
    proxy, addr, _, _ = live
    rec = _recording_cc(proxy, monkeypatch, proxy.SeenHistory())
    real = proxy.cc.intercept_value
    calls = []

    def flaky(value, **kw):
        calls.append(kw.get("name"))
        if kw.get("name") == "Bash" and len(calls) <= 3:
            raise RuntimeError("compression failed")
        return real(value, **kw)

    monkeypatch.setattr(proxy.cc, "intercept_value", flaky)
    first, second = _two_turns()
    assert _post(addr, first)[0] == 200 and _settled(proxy, 1)
    assert [p.source_name for p in _requested(rec)] == ["system_prompt", "user_message"]
    assert _post(addr, second)[0] == 200 and _settled(proxy, 2)
    names = [p.source_name for p in _requested(rec)[2:]]
    assert sorted(names) == ["Bash", "Bash", "assistant"]  # the failed tool result, then the 2 new pieces


def test_history_skip_keeps_upstream_bytes_identical(live, monkeypatch):
    proxy, addr, _, _ = live
    bodies = {}
    for enabled in (True, False):
        _recording_cc(proxy, monkeypatch, proxy.SeenHistory(enabled=enabled))
        _Upstream.bodies.clear()
        for payload in _two_turns():
            assert _post(addr, payload)[0] == 200
        bodies[enabled] = list(_Upstream.bodies)
    assert len(bodies[True]) == 2 and bodies[True] == bodies[False]


def test_request_id_is_cleared_after_each_request(proxy, monkeypatch):
    """The request thread-local never leaks into the next request on the same thread."""
    submitted = []

    class Writer:
        def submit(self, trace):
            submitted.append(trace)

    def fail(self, trace):
        assert _get_current_request() == trace.request_id
        raise RuntimeError("handler failed")

    monkeypatch.setattr(proxy, "trace_writer", Writer())
    monkeypatch.setattr(proxy, "TRACE_ENABLED", True)
    monkeypatch.setattr(proxy.CCProxyHandler, "_do_post", fail)
    h = proxy.CCProxyHandler.__new__(proxy.CCProxyHandler)
    h.path, h.rfile, h.wfile, h.headers = "/v1/messages", io.BytesIO(b""), io.BytesIO(), {}
    with pytest.raises(RuntimeError):
        h.do_POST()
    assert _get_current_request() is None
    assert len(submitted) == 1 and uuid.UUID(submitted[0].request_id).version == 4


def test_trace_ask_first_reasons(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "PROMPT_CFG", PromptScoringConfig(enabled=True, ask_first="block"))
    t = TraceRecorder()
    proxy._trace_ask_first(t, {"user": {}}, False, None, 1.0)
    proxy._trace_ask_first(t, {"user": {}}, True, Verdict("passed"), 1.0)
    rows = t.rows()
    assert [(r["action"], r["decision"]) for r in rows] == [("skipped", "no tools (side call)"),
                                                            ("passed", "passed")]


# ── request timing (t_received, cc_pre_ms, upstream_ttfb_ms, stream_ms, total_ms) ──

def _timing(rows):
    """The request's timing block: on the forward row (or the first row when nothing was forwarded)."""
    blocks = [json.loads(r["detail"]).get("timing") for r in rows]
    blocks = [b for b in blocks if b]
    assert len(blocks) == 1, "one timing block per request"
    return blocks[0]


def _slow_compression(proxy, monkeypatch, seconds):
    real = proxy.cc.intercept_value

    def slow(value, **kw):
        time.sleep(seconds)
        return real(value, **kw)
    monkeypatch.setattr(proxy.cc, "intercept_value", slow)


def test_non_stream_request_timing(live, monkeypatch):
    proxy, addr, sink, pg = live
    _slow_compression(proxy, monkeypatch, 0.02)  # 3 pieces: >= 60 ms of AQ work
    _Upstream.delay = 0.2
    t_before = time.time()
    assert _post(addr, _request())[0] == 200 and _settled(proxy)
    by = _by(sink.rows)
    t = _timing(sink.rows)
    assert "timing" in json.loads(by["forward"]["detail"])
    from datetime import datetime
    assert abs(datetime.fromisoformat(t["t_received"]).timestamp() - t_before) < 2
    assert t["streamed"] is False and not t.get("interrupted")
    assert t["cc_pre_ms"] >= 60 and t["cc_pre_ms"] < 200 + 60  # the upstream wait is not AQ work
    assert t["upstream_ttfb_ms"] >= 195
    assert t["stream_ms"] >= 0
    assert t["total_ms"] >= t["cc_pre_ms"] + t["upstream_ttfb_ms"] + t["stream_ms"] - 1
    assert t["total_ms"] < 5000
    # the usage row carries the request's latency (arrival -> reply received)
    assert _wait(lambda: pg.usage)
    assert 255 <= pg.usage[0]["latency_ms"] <= t["total_ms"] + 1


def test_stream_request_timing(live):
    proxy, addr, sink, pg = live
    _Upstream.delay = 0.1
    _Upstream.stream_gap = 0.15
    status, body = _post(addr, _request(stream=True))
    assert status == 200 and b"Done." in body and _settled(proxy)
    t = _timing(sink.rows)
    assert t["streamed"] is True and not t.get("interrupted")
    assert t["upstream_ttfb_ms"] >= 95
    assert t["stream_ms"] >= 140  # first SSE event -> last byte
    assert t["total_ms"] >= t["cc_pre_ms"] + t["upstream_ttfb_ms"] + t["stream_ms"] - 1
    assert _wait(lambda: pg.usage) and pg.usage[0]["latency_ms"] >= 240


def test_interrupted_stream_records_partial_timing(live):
    proxy, addr, sink, _ = live
    _Upstream.broken_stream = True
    assert _post(addr, _request(stream=True))[0] == 200 and _settled(proxy)
    t = _timing(sink.rows)
    assert t["interrupted"] is True and t["streamed"] is True
    assert {"t_received", "cc_pre_ms", "upstream_ttfb_ms", "total_ms"} <= set(t)
    assert all(v >= 0 for k, v in t.items() if k.endswith("_ms"))


def test_upstream_unreachable_times_pre_and_total_only(live, monkeypatch):
    proxy, addr, sink, _ = live
    monkeypatch.setattr(proxy, "_connect", lambda: (_ for _ in ()).throw(ConnectionRefusedError()))
    assert _post(addr, _request())[0] == 502 and _settled(proxy)
    t = _timing(sink.rows)
    assert "cc_pre_ms" in t and "total_ms" in t and "upstream_ttfb_ms" not in t and "stream_ms" not in t


def test_ask_first_answer_has_total_but_no_upstream_timing(live, monkeypatch):
    proxy, addr, sink, _ = live
    monkeypatch.setattr(proxy, "PROMPT_CFG", PromptScoringConfig(enabled=True, ask_first="block"))
    monkeypatch.setattr(proxy, "prompt_scoring", None)
    monkeypatch.setattr(proxy, "_prompt_parts", lambda b, a: {"user": {"text": "do it", "hash": "h"}, "human_turn": True})
    monkeypatch.setattr(proxy, "_ask_first_decision", lambda *a, **k: Verdict("asked", questions=["Which file?"]))
    assert _post(addr, _request())[0] == 200 and _settled(proxy)
    t = _timing(sink.rows)
    assert "total_ms" in t and "upstream_ttfb_ms" not in t
    assert json.loads(sink.rows[0]["detail"]).get("timing") == t  # no forward row: rides on the first row


def test_timing_does_not_change_upstream_or_client_bytes(live, monkeypatch):
    proxy, addr, _, _ = live
    _Upstream.stream_gap = 0.05
    replies = []
    for enabled in (True, False):
        monkeypatch.setattr(proxy, "TRACE_ENABLED", enabled)
        monkeypatch.setattr(proxy, "tracker", proxy.RunTracker(proxy.cc))
        replies.append(_post(addr, _request(stream=True)))
    assert _settled(proxy, 2)
    assert _Upstream.bodies[0] == _Upstream.bodies[1] and replies[0] == replies[1]


def test_trace_recorder_timing_unit():
    t = TraceRecorder()
    assert t.timing() == {"t_received": t.timing()["t_received"]}  # nothing measured yet
    t._marks.update(send=10.0, headers=30.0, first_byte=40.0, last_byte=100.0, done=105.0)
    t.timing_flags.update(streamed=True)
    got = t.timing()
    assert (got["cc_pre_ms"], got["upstream_headers_ms"], got["upstream_ttfb_ms"], got["stream_ms"],
            got["total_ms"]) == (10.0, 20.0, 30.0, 60.0, 105.0)
    t.mark("send")  # first mark wins
    assert t.timing()["cc_pre_ms"] == 10.0
    rows = TraceRecorder()
    rows.step("provider_policy", "applied", "x")
    rows.step("forward", "passed", "HTTP 200")
    rows.mark("done")
    out = rows.rows()
    assert "timing" not in json.loads(out[0]["detail"]) and "total_ms" in json.loads(out[1]["detail"])["timing"]
    untimed = TraceRecorder()  # not timed by the proxy (SDK / interceptor use): no timing block at all
    untimed.step("forward", "passed", "HTTP 200")
    assert "timing" not in json.loads(untimed.rows()[0]["detail"])
    off = TraceRecorder(enabled=False)
    off.mark("done")
    assert off.elapsed_ms() >= 0 and off.rows() == []


# ── compile checkpoint step (C3 R3 cache recovery, Task 7) ──

class _Ckpt:
    def __init__(self, enabled=True, off_reason=""):
        self.enabled, self.off_reason = enabled, off_reason


def _checkpoint_rows(*args):
    from context_compiler import pipeline_steps
    t = TraceRecorder()
    pipeline_steps.checkpoint_step(t, *args)
    return [(r["component"], r["action"], r["decision"], json.loads(r["detail"])) for r in t.rows()]


def test_checkpoint_step_counts_the_request_and_never_content():
    rows = _checkpoint_rows(_Ckpt(), "", (10, 4, 1, 0), (13, 6, 1, 0))
    assert rows == [("checkpoint", "applied", "restored 3 / pinned 2 / mismatched 0",
                     {"restored": 3, "pinned": 2, "mismatched": 0, "errors": 0})]
    assert _checkpoint_rows(_Ckpt(), "", (0, 0, 0, 0), (0, 5, 2, 1))[0][1:3] == (
        "passed", "restored 0 / pinned 5 / mismatched 2 / errors 1")
    assert _checkpoint_rows(_Ckpt(), "", None, None)[0][2] == "restored 0 / pinned 0 / mismatched 0"


def test_checkpoint_step_says_why_a_request_was_cold():
    assert _checkpoint_rows(_Ckpt(), "no workspace", None, None) == [
        ("checkpoint", "skipped", "cold: no workspace", {"cold": "no workspace"})]
    assert _checkpoint_rows(_Ckpt(False, "no_key"), "", None, None)[0][1:3] == ("skipped", "cold: no_key")
    # Switched off (CC_PROXY_CHECKPOINT=0) or no checkpoint: no row, today's trace.
    assert _checkpoint_rows(_Ckpt(False, "disabled"), "", None, None) == []
    assert _checkpoint_rows(None, "", None, None) == []
