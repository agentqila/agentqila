"""Tool outputs under per-tool budgets and the grant check (C3 R3 CT25 / CT27): selection fires at the item's
budget (embedded `compress_body` and the proxy's interceptor agree), the kind and ungranted facts reach the rule
engine in the proxy, and a Guard rule on a fact blocks (400)."""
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
HDR = {"x-claude-code-session-id": "6a1b9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c10"}
MODEL = "claude-opus-5-5"
REPLY = {"id": "msg_1", "type": "message", "role": "assistant", "model": MODEL,
         "content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn",
         "usage": {"input_tokens": 12, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
                   "output_tokens": 5}}
WORDS = ["queue", "lease", "shard", "cache", "token", "route", "audit", "batch"]


def lines(tag, n=700):
    out = []
    for i in range(n):
        hit = "the worker retry policy changed" if i % 25 == 0 else "unrelated housekeeping noted"
        out.append(f"{tag} event {i} {WORDS[i % 8]} {WORDS[(i * 3 + 1) % 8]} {hit} for "
                   f"{WORDS[(i * 5 + 2) % 8]} number {i * 7919 % 1013}.\n")
    return "".join(out)


def tokens(text):
    """cc_hir::estimate_tokens: bytes / 4, rounded up."""
    return (len(text.encode()) + 3) // 4


def body(bash, read):
    return {"model": MODEL, "max_tokens": 64, "system": "You are Claude Code.",
            "tools": [{"name": "Bash", "input_schema": {"type": "object"}},
                      {"name": "Read", "input_schema": {"type": "object"}}],
            "messages": [
                {"role": "user", "content": "which worker retry policy changed"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}},
                                                  {"type": "tool_use", "id": "t2", "name": "Read", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": bash},
                                             {"type": "tool_result", "tool_use_id": "t2", "content": read}]}]}


def results(b):
    return [c["content"] for c in b["messages"][2]["content"]]


BUDGETS = {"tool": {"*": 200000, "Bash": 2000}}


# -- embedded: compress_body (the Rust walker) --

def test_embedded_per_tool_budget_trims_only_that_tool():
    bash, read = lines("b"), lines("r")
    assert tokens(bash) > 9000
    out = json.loads(_core.compress_body("anthropic", json.dumps(body(bash, read)),
                                         json.dumps({"level": "O1", "workspace": "w-budget", "budgets": BUDGETS})))
    got = results(json.loads(out["body"]))
    assert tokens(got[0]) <= 2000 + 100
    assert got[1] == read
    assert out["budget_hits"] == 1


def test_embedded_without_budgets_keeps_the_default_trigger():
    bash, read = lines("b"), lines("r")
    plain = json.loads(_core.compress_body("anthropic", json.dumps(body(bash, read)), json.dumps({"level": "O1", "workspace": "w-plain"})))
    empty = json.loads(_core.compress_body("anthropic", json.dumps(body(bash, read)),
                                           json.dumps({"level": "O1", "workspace": "w-plain", "budgets": {}})))
    assert plain["body"] == empty["body"]
    got = results(json.loads(plain["body"]))
    assert 4000 < tokens(got[0]) <= 6100  # the 6,000-token trigger


# -- the context facts (one function for both hosts) --

def _mixed():
    return {"model": MODEL, "max_tokens": 64, "messages": [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}},
                                          {"type": "tool_use", "id": "t2", "name": "Read", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "one"},
                                     {"type": "tool_result", "tool_use_id": "t2", "content": "two"},
                                     {"type": "tool_result", "tool_use_id": "t9", "content": "three"}]}]}


def test_context_facts_count_ungranted_once_per_slot_and_fail_closed():
    b = json.dumps(_mixed())
    f = json.loads(_core.context_facts("anthropic", b, json.dumps(["Bash"])))
    assert f["tool_outputs_ungranted"] == 2 and f["ungranted_tools"] == {"Bash": 1, "-": 1}
    assert json.loads(_core.context_facts("anthropic", b, "[]"))["tool_outputs_ungranted"] == 1
    assert json.loads(_core.context_facts("anthropic", b))["tool_outputs_ungranted"] == 0  # no gate in force
    assert f["kinds"]["text"]["items"] == 4
    with pytest.raises(ValueError):
        _core.context_facts("anthropic", b, "{}")


# -- the proxy --

@pytest.fixture(scope="module")
def proxy():
    if str(_DEMO) not in sys.path:
        sys.path.insert(0, str(_DEMO))
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location("cc_proxy_tool_budgets_test", _DEMO / "cc_proxy.py")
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

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _Up.bodies.append(raw)
        out = json.dumps(REPLY).encode()
        self.send_response(200)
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

    def make(budgets=None):
        cc = ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=True, guardrails=True,
                                redact_pii=True, on_secrets="block", agent_id="claude-code",
                                metrics_sink=InMemorySink(), context_window=0, context_budgets=budgets)
        monkeypatch.setattr(proxy, "cc", cc)
        monkeypatch.setattr(proxy, "tracker", proxy.RunTracker(cc))
    make()
    sink, pg = TraceSink(), FakePg()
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
    monkeypatch.setattr(proxy, "guard", RunawayGuard())
    srv = ThreadingHTTPServer(("localhost", 0), proxy.CCProxyHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _Up.bodies.clear()
    yield proxy, srv.server_address[:2], sink, make
    srv.shutdown()
    up.shutdown()


def _post(addr, payload):
    c = http.client.HTTPConnection(*addr, timeout=60)
    c.request("POST", "/v1/messages", body=json.dumps(payload).encode(), headers={
        "Content-Type": "application/json", "anthropic-version": "2023-06-01",
        "User-Agent": "claude-cli/2.1.291 (external, cli)", **HDR})
    r = c.getresponse()
    return r.status, r.read()


def _rule(metric, op, value, rid="ctx.rule"):
    return {"id": rid, "name": "Context rule", "on": "before_request", "scope": "request", "enabled": True,
            "when": {"metric": metric, "op": op, "value": value}, "then": [{"action": "block"}]}


def test_proxy_per_tool_budget_trims_only_that_tool(live):
    proxy, addr, sink, make = live
    make(BUDGETS)
    bash, read = lines("b"), lines("r")
    assert _post(addr, body(bash, read))[0] == 200
    got = results(json.loads(_Up.bodies[-1]))
    assert tokens(got[0]) <= 2000 + 100
    assert tokens(got[1]) > 12000  # Read is over the default but under its own budget: untouched


class _Snapshot:
    """Stands in for workspace_store.ContextBudgetCache: the policy snapshot's budgets of one workspace."""

    def __init__(self, ws, budgets):
        self.ws, self.budgets = ws, budgets

    def get(self, workspace):
        return self.budgets if workspace == self.ws else None


def _as_workspace(proxy, monkeypatch, ws, snapshot):
    monkeypatch.setattr(proxy, "CONTEXT_BUDGETS", snapshot)
    monkeypatch.setattr(proxy.CCProxyHandler, "_identify", lambda self, trace, path: (
        {"org": "org_default", "workspace": ws, "principal": None, "role": None, "credential_id": None,
         "chain": [], "unattributed": True, "project": None, "conversation": ""}, None))


def test_proxy_reads_the_workspace_budgets_from_its_snapshot_and_matches_embedded(live, monkeypatch):
    """Task 14: both placements apply the same budget (Task 10's Bash case): the proxy takes it from the policy
    snapshot per request, embedded from the bundle's facts through `_BodyCompressor`; same bytes out."""
    from context_compiler.embedded import _BodyCompressor
    proxy, addr, sink, make = live
    bash, read = lines("b"), lines("r")
    _as_workspace(proxy, monkeypatch, "ws_budget", _Snapshot("ws_budget", BUDGETS))
    assert _post(addr, body(bash, read))[0] == 200
    prx = results(json.loads(_Up.bodies[-1]))
    facts = {"context_budgets": BUDGETS}  # what the bundle's facts carry (cc-embed `facts_value`)
    emb_body = _BodyCompressor(2)(json.dumps(body(bash, read)).encode(), family="anthropic", workspace="ws_budget",
                                  budgets=facts["context_budgets"])
    emb = results(json.loads(emb_body))
    for got in (prx, emb):
        assert tokens(got[0]) <= 2000 + 100
        assert got[1] == read
    assert emb[0] == prx[0]


def test_a_workspace_without_budgets_keeps_the_defaults_in_the_proxy(live, monkeypatch):
    proxy, addr, sink, make = live
    _as_workspace(proxy, monkeypatch, "ws_budget", _Snapshot("ws_other", BUDGETS))  # another workspace has them
    assert _post(addr, body(lines("b"), lines("r")))[0] == 200
    got = results(json.loads(_Up.bodies[-1]))
    assert all(4000 < tokens(g) <= 6100 for g in got)


def test_proxy_without_budgets_selects_at_the_default_trigger(live):
    proxy, addr, sink, make = live
    assert _post(addr, body(lines("b"), lines("r")))[0] == 200
    got = results(json.loads(_Up.bodies[-1]))
    assert all(4000 < tokens(g) <= 6100 for g in got)


def test_a_rule_on_context_tokens_blocks_in_the_proxy(live):
    proxy, addr, sink, make = live
    proxy._apply_config_rules([_rule("request.context_tokens_text", ">", 100000)])
    small = body("short", "short")
    assert _post(addr, small)[0] == 200  # under the limit: forwarded
    proxy._apply_config_rules([_rule("request.context_tokens_text", ">", 1)])
    status, out = _post(addr, small)
    assert status == 400 and b"AgentQila guard" in out


def test_ungranted_tool_outputs_block_and_are_recorded_once_per_slot(live, monkeypatch):
    proxy, addr, sink, make = live
    proxy._apply_config_rules([_rule("request.tool_outputs_ungranted", ">=", 1)])
    withheld = {"v": None}
    real = proxy._context_facts

    def facts(trace, data, family):
        trace.ctx_withheld = withheld["v"]  # what _tool_filter sets when a gate is in force
        return real(trace, data, family)
    monkeypatch.setattr(proxy, "_context_facts", facts)
    b = _mixed()
    assert _post(addr, b)[0] == 200  # no gate in force: nothing is ungranted
    withheld["v"] = ["Bash"]
    assert _post(addr, b)[0] == 400
    def blocked_rows():
        return [r for r in sink.rows if r.get("component") == "runaway_guard" and r.get("action") == "blocked"]
    for _ in range(200):  # the trace writer is asynchronous
        if blocked_rows():
            break
        time.sleep(0.02)
    rows = blocked_rows()
    detail = rows[-1]["detail"]
    detail = json.loads(detail) if isinstance(detail, str) else detail
    assert detail["tool_output_ungranted"] == {"count": 2, "tools": {"Bash": 1, "-": 1}}
    assert detail["context"]["text"]["items"] == 4
    withheld["v"] = []
    assert _post(addr, b)[0] == 400  # a tool whose call is not in the request is never granted
