"""Rule actions in the proxy (fake upstream): request edits forwarded (each changes only its field), mid-loop skips,
fail open, warn-only rules keep the bytes, throttles (delay, rate limit, concurrent subagents) and slot release on
every completion path. Plus parity of the two edit appliers (Python dict in place vs JSON value)."""
import copy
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

from context_compiler import ContextInterceptor, _core
from context_compiler.guard import RunawayGuard
from context_compiler.metrics.memory import InMemorySink
from context_compiler.trace import TraceWriter

_DEMO = Path(__file__).resolve().parent.parent.parent / "proxy"
SESSION = "5e2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c02"
HDR = {"x-claude-code-session-id": SESSION}
OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"
REPLY = {"id": "msg_1", "type": "message", "role": "assistant", "model": OPUS,
         "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn",
         "usage": {"input_tokens": 12, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
                   "output_tokens": 5}}


# ── the two appliers agree ──

def _body():
    return {"model": OPUS, "max_tokens": 32000, "stream": True,
            "thinking": {"type": "enabled", "budget_tokens": 8000}, "output_config": {"effort": "high"},
            "system": [{"type": "text", "text": "You are Claude Code."}],
            "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
            "messages": [{"role": "user", "content": "first"},
                         {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
                         {"role": "user", "content": [{"type": "text", "text": "second"}]}]}


def _edits(then, body, starts_turn=True):
    """The edits the engine plans for one request under a rule with these actions."""
    eng = _core.RuleEngine()
    eng.load_rules(json.dumps([{"id": "r", "on": "before_request", "scope": "request",
                                "when": {"metric": "request.model", "op": "starts_with", "value": "claude"},
                                "then": then}]))
    out = eng.before_request(run_id="run", now=1_791_779_400.0, model=OPUS, conv="c", starts_turn=starts_turn,
                             request_id="q1", body=body)
    return out["edits"]


_STRING_LAST = {**_body(), "messages": [{"role": "user", "content": "old"}, {"role": "assistant", "content": "a"},
                                        {"role": "user", "content": "new prompt"}]}
_EMPTY_LAST = {**_body(), "messages": [{"role": "user", "content": ""}]}
_PREFILL = {**_body(), "messages": [{"role": "user", "content": "q"}, {"role": "assistant", "content": "{"}]}
_NO_FIELDS = {k: v for k, v in _body().items() if k not in ("thinking", "output_config")}

PARITY = [
    ([{"action": "switch_model", "to": SONNET}], _body()),
    ([{"action": "cap_max_tokens", "max": 16000}], _body()),
    ([{"action": "cap_max_tokens", "max": 64000}], _body()),
    ([{"action": "cap_max_tokens", "max": 100}], _body()),
    ([{"action": "set_effort", "effort": "low"}], _body()),
    ([{"action": "disable_thinking"}], _body()),
    ([{"action": "set_effort", "effort": "low"}, {"action": "disable_thinking"}], _NO_FIELDS),
    ([{"action": "add_note", "text": "keep it short"}], _body()),
    ([{"action": "add_note", "text": "keep it short"}], _STRING_LAST),
    ([{"action": "add_note", "text": "keep it short"}], _EMPTY_LAST),
    ([{"action": "add_note", "text": "keep it short"}], _PREFILL),
    ([{"action": "switch_model", "to": SONNET}, {"action": "add_note", "text": "n"},
      {"action": "cap_max_tokens", "max": 20000}, {"action": "compress_more", "level": 2}], _body()),
]


@pytest.mark.parametrize("then,body", PARITY, ids=[",".join(a["action"] for a in t) + f"-{i}"
                                                   for i, (t, _) in enumerate(PARITY)])
def test_dict_and_value_appliers_agree(then, body):
    edits = _edits(then, body)
    as_dict = copy.deepcopy(body)
    out_dict = _core.rules_apply_edits(as_dict, edits)
    text, out_json = _core.rules_apply_edits_json(json.dumps(body), edits)
    assert out_dict == [tuple(x) for x in out_json]
    assert as_dict == json.loads(text)
    # key order of what the proxy sends: an added block is {"type", "text"} like client blocks
    for m in as_dict["messages"]:
        if isinstance(m["content"], list):
            for b in m["content"]:
                assert list(b)[:2] == ["type", "text"]


def test_appliers_agree_on_skips_and_a_stale_op():
    body = _body()
    mid = _edits([{"action": "switch_model", "to": SONNET}], body, starts_turn=False)
    assert mid[0]["outcome"] == "skipped: mid-loop" and "op" not in mid[0]
    edits = _edits([{"action": "add_note", "text": "n"}], body)
    stale = {**body, "messages": [{"role": "user", "content": "q"}]}
    d = copy.deepcopy(stale)
    for e in (mid, edits):
        out_dict = _core.rules_apply_edits(d, e)
        text, out_json = _core.rules_apply_edits_json(json.dumps(stale), e)
        assert out_dict == [tuple(x) for x in out_json] and json.loads(text) == stale == d
    assert out_dict[0][1].startswith("failed: ")


def test_edits_planned_by_the_host_are_planned_like_the_engine():
    """An edit without an op (built by a host) is planned the same way by both appliers."""
    edit = {"action": "switch_model", "field": "model", "value": SONNET, "rule_id": "h", "outcome": "done"}
    d = _body()
    assert _core.rules_apply_edits(d, [edit]) == [("h", "done")] and d["model"] == SONNET
    text, out = _core.rules_apply_edits_json(json.dumps(_body()), [edit])
    assert json.loads(text) == d and out == [("h", "done")]
    with pytest.raises(ValueError):
        _core.rules_apply_edits(_body(), [{"action": "switch_model"}])


# ── the proxy ──

@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_rules_actions_test", _DEMO / "cc_proxy.py")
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
    gate = None  # a threading.Semaphore: each reply waits for one release (None: reply at once)
    reply = None  # the reply dict (None: REPLY)
    statuses: list = []  # queued HTTP statuses (a non-200 answers with an overloaded error)
    lock = threading.Lock()

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        with _Up.lock:
            _Up.bodies.append(raw)
        if _Up.gate is not None:
            _Up.gate.acquire(timeout=30)
        status = _Up.statuses.pop(0) if _Up.statuses else 200
        out = json.dumps(_Up.reply or REPLY if status == 200 else
                         {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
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
        self.usage, self.guard_events = [], []

    def emit_llm_usage(self, row):
        self.usage.append(row)

    def emit_guard_event(self, row):
        self.guard_events.append(row)


@pytest.fixture
def live(proxy, monkeypatch):
    up = ThreadingHTTPServer(("localhost", 0), _Up)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    cc = ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=True, guardrails=True,
                            redact_pii=True, on_secrets="block", agent_id="claude-code", metrics_sink=InMemorySink(),
                            context_window=0)
    sink, pg = TraceSink(), FakePg()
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
    monkeypatch.setattr(proxy, "pusher", None)
    monkeypatch.setattr(proxy, "guard", RunawayGuard())  # real clock: throttle waits are real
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
    _Up.gate = None
    _Up.reply = None
    _Up.statuses = []
    proxy._test_handled = handled
    yield proxy, srv.server_address[:2], sink, pg
    _Up.gate = None
    _Up.reply = None
    srv.shutdown()
    up.shutdown()


def _post(addr, payload, headers=None):
    c = http.client.HTTPConnection(*addr, timeout=90)
    c.request("POST", "/v1/messages", body=json.dumps(payload).encode(), headers={
        "Content-Type": "application/json", "anthropic-version": "2023-06-01",
        "User-Agent": "claude-cli/2.1.291 (external, cli)", **(headers or {})})
    r = c.getresponse()
    return r.status, r.read(), dict(r.getheaders())


def _req(messages=None, model=OPUS, first="run the server tests", **extra):
    return {"model": model, "max_tokens": 64, "stream": False,
            "system": "You are Claude Code, Anthropic's official CLI for Claude.",
            "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
            "messages": messages or [{"role": "user", "content": first}], **extra}


def _wait(pred, timeout=10.0):
    end = time.monotonic() + timeout
    while not pred() and time.monotonic() < end:
        time.sleep(0.01)
    return pred()


def _settled(proxy, n):
    return _wait(lambda: len(proxy._test_handled) >= n and proxy.trace_writer.drain(0))


def _guard_rows(sink):
    """runaway_guard and rule_actions rows per request id, in order (rule edits and throttles are rule_actions)."""
    out = {}
    for r in sink.rows:
        if r["component"] in ("runaway_guard", "rule_actions"):
            out.setdefault(r["request_id"], []).append(r)
    return list(out.values())


def _rule(rid, then, **kw):
    return {"id": rid, "on": "before_request", "scope": kw.pop("scope", "request"),
            "when": kw.pop("when", {"metric": "request.model", "op": "starts_with", "value": "claude"}),
            "then": then, **kw}


def test_switch_model_is_forwarded_and_recorded(live, monkeypatch):
    proxy, addr, sink, pg = live
    proxy.guard.apply_snapshot(rules=[_rule("to-sonnet", [{"action": "switch_model", "to": SONNET}])])
    seen = []
    real = proxy._rule_edits
    monkeypatch.setattr(proxy, "_rule_edits", lambda trace, d, *a: seen.append(d) or real(trace, d, *a))
    assert _post(addr, _req(), HDR)[0] == 200
    monkeypatch.setattr(proxy, "GUARD_ENABLED", False)
    assert _post(addr, _req(), HDR)[0] == 200
    assert _settled(proxy, 2)
    edited, plain = _Up.bodies
    assert json.loads(edited)["model"] == SONNET and json.loads(plain)["model"] == OPUS
    # only the model changed. The edit re-serialises the body, while an unedited request goes out as the exact bytes the
    # client sent (db07a09eb), so the JSON is compared, not the client's spacing.
    assert {**json.loads(edited), "model": OPUS} == json.loads(plain)
    d = seen[0]
    assert d.edits[0]["outcome"] == "done"
    assert d.firings[0]["rule_id"] == "to-sonnet" and d.firings[0]["action_outcomes"] == ["done"]
    rows = _guard_rows(sink)[0]
    applied = [r for r in rows if r["action"] == "applied"]
    assert applied and "switch_model → claude-sonnet-5-5 (rule to-sonnet)" in applied[0]["decision"]
    assert pg.usage and pg.usage[0]["model"] == SONNET  # priced as the model actually called


def test_a_loop_request_keeps_the_switch_of_its_turn_start(live):
    proxy, addr, sink, pg = live
    proxy.guard.apply_snapshot(rules=[_rule("to-sonnet", [{"action": "switch_model", "to": SONNET}])])
    loop = [{"role": "user", "content": "run the server tests"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "Bash",
                                               "input": {"command": "pytest"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}]}]
    assert _post(addr, _req(), HDR)[0] == 200  # the turn start: switched
    assert _post(addr, _req(messages=loop), HDR)[0] == 200  # a tool-loop request of that turn
    assert _settled(proxy, 2)
    # the turn start was switched, so the loop request of that turn stays on the switched model (sticky)
    assert json.loads(_Up.bodies[0])["model"] == SONNET and json.loads(_Up.bodies[1])["model"] == SONNET


def test_add_note_changes_only_the_last_user_message(live, monkeypatch):
    proxy, addr, sink, pg = live
    proxy.guard.apply_snapshot(rules=[_rule("note", [{"action": "add_note", "text": "Prefer small diffs."}])])
    msgs = [{"role": "user", "content": "first prompt"}, {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "second prompt"}]
    assert _post(addr, _req(messages=msgs), HDR)[0] == 200
    monkeypatch.setattr(proxy, "GUARD_ENABLED", False)
    assert _post(addr, _req(messages=msgs), HDR)[0] == 200
    noted, plain = (json.loads(b) for b in _Up.bodies)
    assert noted["messages"][:2] == plain["messages"][:2]  # earlier history untouched
    assert noted["messages"][2]["content"] == [{"type": "text", "text": plain["messages"][2]["content"]},
                                               {"type": "text", "text": "[AgentQila] Prefer small diffs."}]
    noted.pop("messages"), plain.pop("messages")
    assert noted == plain


def test_a_warn_only_rule_leaves_the_bytes_identical(live, monkeypatch):
    proxy, addr, sink, pg = live
    proxy.guard.apply_snapshot(rules=[_rule("heads-up", [{"action": "warn", "message": "big request"}])])
    assert _post(addr, _req(), HDR)[0] == 200
    monkeypatch.setattr(proxy, "GUARD_ENABLED", False)
    assert _post(addr, _req(), HDR)[0] == 200
    assert _settled(proxy, 2) and _Up.bodies[0] == _Up.bodies[1]
    assert _guard_rows(sink)[0][0]["action"] == "warned"


def test_block_and_edit_forward_nothing(live):
    proxy, addr, sink, pg = live
    proxy.guard.apply_snapshot(rules=[_rule("to-sonnet", [{"action": "switch_model", "to": SONNET}]),
                                      _rule("stop", [{"action": "block"}], priority=1)])
    status, body, headers = _post(addr, _req(), HDR)
    assert status == 400 and headers.get("x-should-retry") == "false" and _Up.bodies == []


def test_compress_more_is_recorded_as_skipped(live, monkeypatch):
    proxy, addr, sink, pg = live
    proxy.guard.apply_snapshot(rules=[_rule("squeeze", [{"action": "compress_more", "level": 3}])])
    seen = []
    real = proxy._rule_edits
    monkeypatch.setattr(proxy, "_rule_edits", lambda trace, d, *a: seen.append(d) or real(trace, d, *a))
    assert _post(addr, _req(), HDR)[0] == 200
    d = seen[0]
    assert d.compress_level == 3
    assert d.firings[0]["action_outcomes"] == ["skipped: compressor has no level"]
    assert _settled(proxy, 1)
    proxy.guard.apply_snapshot(rules=[])
    assert _post(addr, _req(), HDR)[0] == 200
    assert _Up.bodies[0] == _Up.bodies[1]


def test_failed_edits_forward_the_original_bytes(live, monkeypatch):
    proxy, addr, sink, pg = live
    proxy.guard.apply_snapshot(rules=[_rule("to-sonnet", [{"action": "switch_model", "to": SONNET}])])

    def boom(body, edits):
        body["model"] = "half-written"
        raise RuntimeError("broken")
    monkeypatch.setattr(proxy.guard, "apply_edits", boom)
    assert _post(addr, _req(), HDR)[0] == 200
    monkeypatch.setattr(proxy, "GUARD_ENABLED", False)
    assert _post(addr, _req(), HDR)[0] == 200  # the same request without the guard
    assert _settled(proxy, 2) and _Up.bodies[0] == _Up.bodies[1]
    rows = _guard_rows(sink)[0]
    assert any(r["action"] == "error" and "rule edits failed; forwarded unchanged" in r["decision"] for r in rows)


def test_delay_waits_before_forwarding(live):
    proxy, addr, sink, pg = live
    proxy.guard.apply_snapshot(rules=[_rule("slow", [{"action": "delay", "seconds": 1}])])
    t0 = time.monotonic()
    assert _post(addr, _req(), HDR)[0] == 200
    assert time.monotonic() - t0 >= 1.0
    assert _settled(proxy, 1)
    rows = [r for r in _guard_rows(sink)[0] if r["action"] == "applied"]
    assert rows and "delay wait 1000 ms (rule slow)" in rows[0]["decision"]


def test_rate_limit_blocks_past_max_wait(live):
    proxy, addr, sink, pg = live
    proxy.guard.apply_snapshot(rules=[_rule("three", [{"action": "rate_limit", "per_min": 3, "max_wait_s": 5,
                                                       "over": "block"}], scope="session")])
    assert [_post(addr, _req(), HDR)[0] for _ in range(3)] == [200, 200, 200]
    status, body, headers = _post(addr, _req(), HDR)
    assert status == 400 and headers.get("x-should-retry") == "false" and len(_Up.bodies) == 3
    err = json.loads(body)["error"]
    assert err["type"] == "invalid_request_error"
    assert err["message"].startswith("AgentQila guard: rule 'three' allows 3 requests per minute")


CHILDREN = ["0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4%d" % i for i in range(5)]


def _as_subagents(proxy, monkeypatch):
    """Requests with an x-test-child header resolve to that subagent run of SESSION."""
    from context_compiler.runs import RunContext
    real = proxy._resolve_run

    def resolve(trace, headers, data, messages, path, workspace=None, ident=None, run_key=None, **kw):
        child = dict((k.lower(), v) for k, v in headers).get("x-test-child")
        if child is None:
            return real(trace, headers, data, messages, path, workspace=workspace, ident=ident, run_key=run_key, **kw)
        return RunContext(run_id=CHILDREN[int(child)], parent_run_id=SESSION, tool_use_id=f"toolu_{child}",
                          session_id=SESSION, turn_seq=1, new_turn=True, first_request=True, title="")
    monkeypatch.setattr(proxy, "_resolve_run", resolve)


def test_max_concurrent_subagents_third_waits_until_one_completes(live, monkeypatch):
    proxy, addr, sink, pg = live
    _as_subagents(proxy, monkeypatch)
    proxy.guard.apply_snapshot(rules=[_rule("two", [{"action": "max_concurrent_subagents", "n": 2, "max_wait_s": 30,
                                                     "over": "block"}], scope="session",
                                            when={"metric": "request.is_subagent", "op": "==", "value": True})])
    _Up.gate = threading.Semaphore(0)
    results = {}

    def send(i):
        results[i] = _post(addr, _req(first=f"subtask {i}"), {**HDR, "x-test-child": str(i)})[0]
    threads = [threading.Thread(target=send, args=(i,)) for i in range(3)]
    for t in threads[:2]:
        t.start()
    assert _wait(lambda: len(_Up.bodies) == 2)
    threads[2].start()
    time.sleep(0.6)
    assert len(_Up.bodies) == 2  # the third is held by the proxy
    _Up.gate.release()  # one of the first two completes...
    assert _wait(lambda: len(_Up.bodies) == 3)  # ...and the third goes
    _Up.gate.release()
    _Up.gate.release()
    for t in threads:
        t.join(30)
    assert results == {0: 200, 1: 200, 2: 200}
    assert _settled(proxy, 3)
    assert proxy.guard.table_sizes()["throttle_roots"] == 0  # every slot released


def test_slots_are_released_on_upstream_errors(live, monkeypatch):
    proxy, addr, sink, pg = live
    _as_subagents(proxy, monkeypatch)
    proxy.guard.apply_snapshot(rules=[_rule("one", [{"action": "max_concurrent_subagents", "n": 1, "max_wait_s": 2,
                                                     "over": "block"}], scope="session",
                                            when={"metric": "request.is_subagent", "op": "==", "value": True})])
    upstream = proxy.ANTHROPIC_API
    monkeypatch.setattr(proxy, "ANTHROPIC_API", "127.0.0.1:9")  # nothing listens: 502
    assert _post(addr, _req(first="a"), {**HDR, "x-test-child": "0"})[0] == 502
    assert _wait(lambda: proxy.guard.table_sizes()["throttle_roots"] == 0)
    monkeypatch.setattr(proxy, "ANTHROPIC_API", upstream)

    # an exception while relaying the response also releases the slot
    real_forward = proxy._forward_step

    def broken(*a, **k):
        raise RuntimeError("relay broke")
    monkeypatch.setattr(proxy, "_forward_step", broken)
    _post(addr, _req(first="b"), {**HDR, "x-test-child": "1"})
    monkeypatch.setattr(proxy, "_forward_step", real_forward)
    assert _wait(lambda: proxy.guard.table_sizes()["throttle_roots"] == 0)
    # the next subagent request takes the (free) slot at once
    t0 = time.monotonic()
    assert _post(addr, _req(first="c"), {**HDR, "x-test-child": "2"})[0] == 200
    assert time.monotonic() - t0 < 1.5


def test_a_queued_subagent_is_blocked_past_its_wait(live, monkeypatch):
    proxy, addr, sink, pg = live
    _as_subagents(proxy, monkeypatch)
    proxy.guard.apply_snapshot(rules=[_rule("one", [{"action": "max_concurrent_subagents", "n": 1, "max_wait_s": 1,
                                                     "over": "block"}], scope="session",
                                            when={"metric": "request.is_subagent", "op": "==", "value": True})])
    _Up.gate = threading.Semaphore(0)
    first = threading.Thread(target=lambda: _post(addr, _req(first="a"), {**HDR, "x-test-child": "0"}))
    first.start()
    assert _wait(lambda: len(_Up.bodies) == 1)
    seen = []
    real = proxy._drop_edits
    monkeypatch.setattr(proxy, "_drop_edits", lambda d: seen.append(d) or real(d))
    proxy.guard.apply_snapshot(rules=proxy.guard._rules + [_rule("to-sonnet", [{"action": "switch_model",
                                                                               "to": SONNET}])])
    status, body, headers = _post(addr, _req(first="b"), {**HDR, "x-test-child": "1"})
    assert status == 400 and headers.get("x-should-retry") == "false"
    # the throttle blocked it: its switch did not happen
    assert [e["outcome"] for e in seen[0].edits] == ["overridden"]
    assert len(_Up.bodies) == 1
    assert "allows 1 subagent requests at once" in json.loads(body)["error"]["message"]
    assert [(e["kind"], e["action"]) for e in pg.guard_events][-1] == ("one", "block")
    _Up.gate.release()
    first.join(30)
    assert _wait(lambda: proxy.guard.table_sizes()["throttle_roots"] == 0)


# ── fix round 1: turn-sticky edits, cache prediction on the switched model, slot release, guard_at ──

def _loop(messages, i):
    """The conversation after tool call i and its result (a tool-loop request: no new turn)."""
    return messages + [{"role": "assistant", "content": [{"type": "tool_use", "id": f"toolu_{i}", "name": "Bash",
                                                          "input": {"command": f"step {i}"}}]},
                       {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"toolu_{i}",
                                                     "content": f"ok {i}"}]}]


def _sized(messages, max_tokens):
    return _req(messages=messages, max_tokens=max_tokens)


BIG = {"metric": "request.max_tokens", "op": ">=", "value": 1000}


def test_a_switched_turn_stays_switched_for_its_tool_loop(live):
    proxy, addr, sink, pg = live
    proxy.guard.apply_snapshot(rules=[_rule("big", [{"action": "switch_model", "to": SONNET}], when=BIG)])
    msgs = [{"role": "user", "content": "refactor the parser"}]
    assert _post(addr, _sized(msgs, 32000), HDR)[0] == 200
    for i in range(3):  # the loop; the rule only holds on some of these requests
        msgs = _loop(msgs, i)
        assert _post(addr, _sized(msgs, 64 if i == 1 else 32000), HDR)[0] == 200
    msgs = msgs + [{"role": "assistant", "content": "done"}, {"role": "user", "content": "thanks, now the docs"}]
    assert _post(addr, _sized(msgs, 64), HDR)[0] == 200  # next human prompt, rule false: the client model
    models = [json.loads(b)["model"] for b in _Up.bodies]
    assert models == [SONNET, SONNET, SONNET, SONNET, OPUS]


def test_a_rule_true_only_mid_loop_does_not_switch_until_the_next_turn(live):
    proxy, addr, sink, pg = live
    proxy.guard.apply_snapshot(rules=[_rule("big", [{"action": "switch_model", "to": SONNET},
                                                    {"action": "disable_thinking"}], when=BIG)])
    thinking = {"type": "enabled", "budget_tokens": 32}
    msgs = [{"role": "user", "content": "refactor the parser"}]
    assert _post(addr, _req(messages=msgs, max_tokens=64, thinking=thinking), HDR)[0] == 200
    msgs = _loop(msgs, 0)
    assert _post(addr, _req(messages=msgs, max_tokens=32000, thinking=thinking), HDR)[0] == 200
    msgs = msgs + [{"role": "assistant", "content": "done"}, {"role": "user", "content": "next"}]
    assert _post(addr, _req(messages=msgs, max_tokens=32000, thinking=thinking), HDR)[0] == 200
    sent = [json.loads(b) for b in _Up.bodies]
    assert [(b["model"], b["thinking"]["type"]) for b in sent] == [
        (OPUS, "enabled"), (OPUS, "enabled"), (SONNET, "disabled")]


def test_subagent_switch_sticks_for_its_run(live, monkeypatch):
    proxy, addr, sink, pg = live
    from context_compiler.runs import RunContext
    first = {"v": True}

    def resolve(trace, headers, data, messages, path, workspace=None, ident=None, run_key=None, **kw):
        ctx = RunContext(run_id=CHILDREN[0], parent_run_id=SESSION, tool_use_id="toolu_t", session_id=SESSION,
                         turn_seq=3, new_turn=first["v"], first_request=first["v"], title="")
        first["v"] = False
        return ctx
    monkeypatch.setattr(proxy, "_resolve_run", resolve)
    proxy.guard.apply_snapshot(rules=[_rule("big", [{"action": "switch_model", "to": SONNET}], when=BIG)])
    msgs = [{"role": "user", "content": "explore the repo"}]
    assert _post(addr, _sized(msgs, 32000), HDR)[0] == 200
    for i in range(3):
        msgs = _loop(msgs, i)
        assert _post(addr, _sized(msgs, 64), HDR)[0] == 200
    assert [json.loads(b)["model"] for b in _Up.bodies] == [SONNET] * 4


def test_switched_turn_loop_is_predicted_warm_and_never_blocked(live):
    """The loop request after a switched turn start is predicted on the switched model: no cache-loss finding,
    and with the cache-loss block on nothing is blocked (the rule, not the user, switched)."""
    from context_compiler.guard import Limit
    proxy, addr, sink, pg = live
    _Up.reply = {**REPLY, "usage": {"input_tokens": 12, "cache_read_input_tokens": 0,
                                    "cache_creation_input_tokens": 200_000, "output_tokens": 5}}
    proxy.guard.apply_snapshot(settings={"cache_loss_usd": Limit(0.0001, 0.0001)},
                               rules=[_rule("big", [{"action": "switch_model", "to": SONNET}], when=BIG)])
    msgs = [{"role": "user", "content": "refactor the parser"}]
    statuses = [_post(addr, _sized(msgs, 64), HDR)[0]]  # turn 1 on Opus, cached
    msgs = msgs + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "now the lexer"}]
    statuses.append(_post(addr, _sized(msgs, 32000), HDR)[0])  # turn 2, switched by the rule
    for i in range(2):
        msgs = _loop(msgs, i)
        statuses.append(_post(addr, _sized(msgs, 32000), HDR)[0])
    assert statuses == [200, 200, 200, 200]
    assert [json.loads(b)["model"] for b in _Up.bodies] == [OPUS, SONNET, SONNET, SONNET]
    assert _settled(proxy, 4)
    steps = {}
    for r in sink.rows:
        if r["component"] == "cache_check":
            steps.setdefault(r["request_id"], r)
    rows = list(steps.values())
    assert rows[1]["action"] == "warned" and "model changed" in rows[1]["decision"]
    assert [r["action"] for r in rows[2:]] == ["passed", "passed"], [r["decision"] for r in rows]
    assert all(e["action"] != "block" for e in pg.guard_events)
    assert [e["kind"] for e in pg.guard_events].count("cache_loss_usd") == 1


def test_a_slot_taken_by_the_engine_is_released_when_the_check_fails_later(live, monkeypatch):
    proxy, addr, sink, pg = live
    _as_subagents(proxy, monkeypatch)
    proxy.guard.apply_snapshot(rules=[_rule("one", [{"action": "max_concurrent_subagents", "n": 1}],
                                            scope="session", when={"metric": "request.is_subagent", "op": "==",
                                                                   "value": True})])
    real = proxy.guard.check

    def check_then_fail(req):
        real(req)  # the engine took a slot
        raise RuntimeError("decision broke")
    monkeypatch.setattr(proxy.guard, "check", check_then_fail)
    assert _post(addr, _req(first="a"), {**HDR, "x-test-child": "0"})[0] == 200
    assert _wait(lambda: proxy.guard.table_sizes()["throttle_roots"] == 0)


def test_the_guard_clock_start_moves_past_a_throttle_wait(proxy):
    from context_compiler.guard import Decision
    from context_compiler.runs import RunContext
    from context_compiler.trace import TraceRecorder
    ctx = RunContext(run_id=SESSION, parent_run_id=None, tool_use_id="", session_id=SESSION, turn_seq=1,
                     new_turn=True, first_request=True, title="")
    meta = {"guard_at": 1000.0}
    d = Decision(wait_ms=50, throttle=[{"rule_id": "d", "action": "delay", "wait_ms": 50, "outcome": "wait 50 ms"}])
    assert proxy._rule_wait(TraceRecorder(), d, ctx, "q", meta) is None
    assert meta["guard_at"] >= 1000.04  # (Windows sleeps can end a few ms early)


# ── fix round 2: retries after a failed switched turn start, side requests, failed applies ──

HAIKU = "claude-haiku-4-5"


def test_a_retry_after_a_failed_switched_turn_start_is_not_blocked(live):
    from context_compiler.guard import Limit
    proxy, addr, sink, pg = live
    _Up.reply = {**REPLY, "usage": {"input_tokens": 12, "cache_read_input_tokens": 0,
                                    "cache_creation_input_tokens": 200_000, "output_tokens": 5}}
    proxy.guard.apply_snapshot(settings={"cache_loss_usd": Limit(0.0001, 0.0001)},
                               rules=[_rule("big", [{"action": "switch_model", "to": SONNET}], when=BIG)])
    msgs = [{"role": "user", "content": "refactor the parser"}]
    assert _post(addr, _sized(msgs, 64), HDR)[0] == 200  # turn 1 on Opus, cached
    msgs = msgs + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "now the lexer"}]
    _Up.statuses = [529]
    assert _post(addr, _sized(msgs, 32000), HDR)[0] == 529  # the switched turn start fails upstream: no usage
    assert _post(addr, _sized(msgs, 32000), HDR)[0] == 200  # the client retries it: sticky switch, not blocked
    assert [json.loads(b)["model"] for b in _Up.bodies] == [OPUS, SONNET, SONNET]
    assert all(e["action"] != "block" for e in pg.guard_events)


def test_side_requests_in_a_switched_turn_are_left_alone(live):
    proxy, addr, sink, pg = live
    proxy.guard.apply_snapshot(rules=[_rule("big", [{"action": "switch_model", "to": SONNET}], when=BIG)])
    msgs = [{"role": "user", "content": "refactor the parser"}]
    assert _post(addr, _sized(msgs, 32000), HDR)[0] == 200
    # a utility call (no tools: not a main request, so filed under the run and turn without starting a turn)
    side = {"model": HAIKU, "max_tokens": 64, "stream": False,
            "messages": [{"role": "user", "content": "Write a 5-word title for this conversation"}]}
    assert _post(addr, side, HDR)[0] == 200
    msgs = _loop(msgs, 0)
    assert _post(addr, _sized(msgs, 64), HDR)[0] == 200  # the turn itself stays switched
    assert [json.loads(b)["model"] for b in _Up.bodies] == [SONNET, HAIKU, SONNET]


def test_a_failed_apply_at_the_turn_start_leaves_the_turn_unswitched(live, monkeypatch):
    proxy, addr, sink, pg = live
    proxy.guard.apply_snapshot(rules=[_rule("big", [{"action": "switch_model", "to": SONNET}], when=BIG)])
    real = proxy.guard.apply_edits

    def boom(body, edits):
        raise RuntimeError("broken")
    monkeypatch.setattr(proxy.guard, "apply_edits", boom)
    msgs = [{"role": "user", "content": "refactor the parser"}]
    assert _post(addr, _sized(msgs, 32000), HDR)[0] == 200  # the turn start goes out unchanged
    monkeypatch.setattr(proxy.guard, "apply_edits", real)
    for i in range(2):
        msgs = _loop(msgs, i)
        assert _post(addr, _sized(msgs, 32000), HDR)[0] == 200
    assert [json.loads(b)["model"] for b in _Up.bodies] == [OPUS, OPUS, OPUS]
    assert proxy.guard.table_sizes()["sticky"] == 0


def test_a_delay_plus_slot_queue_never_waits_more_than_60_seconds(proxy, monkeypatch):
    from context_compiler.guard import Decision
    from context_compiler.runs import RunContext
    from context_compiler.trace import TraceRecorder

    class FakeTime:  # virtual clock: sleeping advances it
        now = 1000.0

        def monotonic(self):
            return self.now

        def sleep(self, s):
            self.now += s

        def __getattr__(self, name):
            return getattr(time, name)
    fake = FakeTime()
    monkeypatch.setattr(proxy, "time", fake)
    monkeypatch.setattr(proxy.guard, "slot_wait", lambda *a: {"state": "wait", "wait_ms": 700})
    ctx = RunContext(run_id=SESSION, parent_run_id=None, tool_use_id="", session_id=SESSION, turn_seq=1,
                     new_turn=True, first_request=True, title="")
    d = Decision(wait_ms=60_000, slot_wait=True, throttle=[])
    assert proxy._rule_wait(TraceRecorder(), d, ctx, "q") is None
    assert fake.now - 1000.0 <= 60.0 + 1e-9
