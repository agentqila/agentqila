"""OpenAI chat calls are runs (C3 R3 CT17) and the runaway guard acts on them (CT18).

On a scratch database, a shared-mode proxy takes 10 OpenAI chat calls in 3 conversations (one streamed; one whose
first message gains a `cache_control` annotation, which never moves the conversation key). Each conversation is one
run with the right turn count, every usage row carries its run, the run is attributed to the caller's workspace
(`cc_run_workspaces`), the cost store's workspace totals hold every call and the org page's unattributed row is $0.
A c16-style blocking rule (`request.model matches "."`) on an OpenAI body blocks in both placements: the proxy and the
embedded runtime answer 400 in the OpenAI error shape, and nothing reaches the provider."""
from __future__ import annotations

import copy
import http.client
import importlib.util
import json
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / "proxy"
RUNTIME_DIR = ROOT / "crates" / "cc-embed" / "tests" / "runtime"
PATH = "/v1/chat/completions"
MODEL = "gpt-4o"
USERS = [("alice", "admin", True), ("fin", "viewer", True)]
SYSTEM = {"role": "system", "content": "You are a helpful release assistant."}  # shared: never part of the key
#: c16's rule (python/tests/test_gateway_corpus.py GUARD_RULE): blocks every request
BLOCK_RULE = {"id": "corpus_secret_pattern", "on": "before_request", "scope": "request",
              "when": {"all": [{"metric": "request.model", "op": "matches", "value": "."}]},
              "then": [{"action": "block"}]}


def _call(i):
    return {"id": f"call_{i}", "type": "function", "function": {"name": "search_docs", "arguments": '{"q": "notes"}'}}


def _conversations():
    """[(name, [body, ...], expected turns)]: 4 + 3 + 3 calls."""
    a1 = {"role": "user", "content": "[A] Summarise the release notes."}
    a = [[SYSTEM, a1],
         [SYSTEM, a1, {"role": "assistant", "content": "Done."}, {"role": "user", "content": "[A] Shorter."}],
         [SYSTEM, a1, {"role": "assistant", "content": "Done."}, {"role": "user", "content": "[A] Shorter."},
          {"role": "assistant", "content": None, "tool_calls": [_call(1)]},
          {"role": "tool", "tool_call_id": "call_1", "content": "the notes"}],
         [SYSTEM, a1, {"role": "assistant", "content": "Done."}, {"role": "user", "content": "[A] Shorter."},
          {"role": "assistant", "content": None, "tool_calls": [_call(1)]},
          {"role": "tool", "tool_call_id": "call_1", "content": "the notes"},
          {"role": "assistant", "content": "Here."}, {"role": "user", "content": "[A] Thanks, one more."}]]
    b1 = {"role": "user", "content": [{"type": "text", "text": "[B] Draft the changelog."}]}
    b1_cached = {"role": "user", "content": [{"type": "text", "text": "[B] Draft the changelog.",
                                              "cache_control": {"type": "ephemeral"}}]}
    b = [[SYSTEM, b1_cached],
         [SYSTEM, b1, {"role": "assistant", "content": "Draft."}, {"role": "user", "content": "[B] Add dates."}],
         [SYSTEM, b1, {"role": "assistant", "content": "Draft."}, {"role": "user", "content": "[B] Add dates."},
          {"role": "assistant", "content": "Dated."}, {"role": "user", "content": "[B] Ship it."}]]
    c1 = {"role": "user", "content": "[C] Find the failing test."}
    c = [[SYSTEM, c1],
         [SYSTEM, c1, {"role": "assistant", "content": None, "tool_calls": [_call(2)]},
          {"role": "tool", "tool_call_id": "call_2", "content": "test_a"}],
         [SYSTEM, c1, {"role": "assistant", "content": None, "tool_calls": [_call(2)]},
          {"role": "tool", "tool_call_id": "call_2", "content": "test_a"},
          {"role": "assistant", "content": None, "tool_calls": [_call(3)]},
          {"role": "tool", "tool_call_id": "call_3", "content": "test_b"}]]
    body = lambda msgs, stream=False: {"model": MODEL, "messages": msgs, **({"stream": True} if stream else {})}  # noqa: E731
    return [("A", [body(m) for m in a], 3), ("B", [body(m) for m in b], 3),
            ("C", [body(m, stream=True) for m in c], 1)]


USAGE = {"prompt_tokens": 900, "completion_tokens": 280, "total_tokens": 1180}


class _Upstream(BaseHTTPRequestHandler):
    seen: list = []

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _Upstream.seen.append(json.loads(raw))
        if json.loads(raw).get("stream"):
            chunk = lambda choices, **kw: {"id": "c1", "object": "chat.completion.chunk", "model": MODEL,  # noqa: E731
                                           "choices": choices, **kw}
            frames = [chunk([{"index": 0, "delta": {"role": "assistant", "content": "On it."}, "finish_reason": None}]),
                      chunk([{"index": 0, "delta": {}, "finish_reason": "stop"}]), chunk([], usage=USAGE)]
            out = b"".join(f"data: {json.dumps(f)}\n\n".encode() for f in frames) + b"data: [DONE]\n\n"
            ctype = "text/event-stream"
        else:
            out = json.dumps({"id": "c1", "object": "chat.completion", "model": MODEL, "usage": USAGE, "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "On it."}}]}).encode()
            ctype = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


def _world(dsn):
    """One workspace with a member and a token (shared mode): (token, workspace id)."""
    import psycopg
    from context_compiler import catalog, workspace_store as ws
    from context_compiler import catalog_store as store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        ns = store.create_namespace(c, catalog.CAT_DEFAULT, "Release tools", "alice")
        w = ws.create_workspace(c, "Release", "", [{"catalog": catalog.CAT_DEFAULT, "access": "read_write"}], ns,
                                ["fin"], [], False, "alice")
        token = ws.create_token(c, w, "fin", "t", 30, None, actor="fin")["token"]
        c.commit()
    return token, w


def _load_proxy():
    if str(DEMO) not in sys.path:
        sys.path.insert(0, str(DEMO))
    spec = importlib.util.spec_from_file_location(f"cc_proxy_openai_runs_{uuid.uuid4().hex[:6]}", DEMO / "cc_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _post(addr, token, body):
    c = http.client.HTTPConnection(*addr, timeout=30)
    try:
        c.request("POST", PATH, body=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "User-Agent": "openai-python/2.1", "Authorization": "Bearer " + token})
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()


def _count(dsn, sql):
    import psycopg
    with psycopg.connect(dsn) as c:
        return c.execute(sql).fetchone()[0]


@pytest.fixture(scope="module")
def proxied():
    """The calls through a shared-mode proxy writing to a scratch database: {dsn, workspace, convs, blocked}."""
    mp = pytest.MonkeyPatch()
    with scratch_dsn("cc_oairuns") as dsn:
        token, workspace = _world(dsn)
        up = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        for k in ("CC_PROXY_STORE_CONTENT", "CC_PROXY_NO_DB", "CC_PROXY_DEBUG_LOG", "CC_PROXY_GUARD"):
            mp.delenv(k, raising=False)
        for k, v in {"CC_PROXY_DSN": dsn, "CC_INSTALL_MODE": "shared", "CC_UPSTREAM": "http://%s:%d" % up.server_address,
                     "OPENAI_API_KEY": "sk-openai-provider-key-runs", "ANTHROPIC_API_KEY": "sk-ant-provider-key-runs",
                     "CC_DASHBOARD_URL": "http://127.0.0.1:9", "CC_PROXY_PROMPT_SCORING": "0", "CC_PROXY_OTEL": "0",
                     "CC_VAULT": "0"}.items():
            mp.setenv(k, v)
        proxy = _load_proxy()
        srv = None
        try:
            assert proxy.INSTALL_MODE == "shared" and proxy.pg_sink is not None and proxy.GUARD_ENABLED
            assert proxy.IDENTITY.resolvers[0].listener.wait_healthy(10)
            srv = ThreadingHTTPServer(("127.0.0.1", 0), proxy.CCProxyHandler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            convs = _conversations()
            calls = 0
            for _, bodies, _ in convs:
                for body in bodies:
                    status, got = _post(srv.server_address[:2], token, body)
                    assert status == 200, got[:300]
                    calls += 1
            assert calls == 10 and len(_Upstream.seen) == 10
            end = time.monotonic() + 30
            while time.monotonic() < end:
                if proxy.trace_writer.drain(0) and proxy.pg_sink.flush(1):
                    if (_count(dsn, "SELECT count(*) FROM cc_llm_usage") >= 10
                            and _count(dsn, "SELECT count(*) FROM cc_run_workspaces") >= 3):
                        break
                time.sleep(0.1)
            time.sleep(0.3)
            assert proxy.trace_writer.drain(5) and proxy.pg_sink.flush(5)
            # a c16-style blocking rule on an OpenAI body: 400 in the OpenAI shape, never forwarded
            proxy.guard.apply_snapshot(settings={}, rules=[BLOCK_RULE])
            try:
                blocked = _post(srv.server_address[:2], token, {"model": MODEL, "messages": [
                    {"role": "user", "content": "[D] Use this key AKIAIOSFODNN7EXAMPLE to list the bucket."}]})
            finally:
                proxy.guard.apply_snapshot(settings={}, rules=[])
            yield {"dsn": dsn, "workspace": workspace, "convs": convs, "blocked": blocked,
                   "upstream_calls": len(_Upstream.seen)}
        finally:
            for s in (srv, up):
                if s is not None:
                    s.shutdown()
                    s.server_close()
            for obj in (getattr(proxy, "TOOL_ACCESS", None), getattr(proxy, "IDENTITY", None), proxy.pg_sink):
                try:
                    if obj is not None and hasattr(obj, "close"):
                        obj.close()
                except Exception:  # noqa: BLE001
                    pass
            mp.undo()


@requires_postgres
def test_three_conversations_are_three_runs_with_their_turns(proxied):
    import psycopg
    with psycopg.connect(proxied["dsn"]) as c:
        usage = c.execute("SELECT run_id::text, model FROM cc_llm_usage ORDER BY created_at, id").fetchall()
        runs = {r: (n, t) for r, n, t in c.execute("SELECT run_id::text, requests, turns FROM cc_runs")}
    assert len(usage) == 10 and all(r for r, _ in usage), usage  # every usage row carries its run
    order = [r for r, _ in usage]
    per_conv = [len(b) for _, b, _ in proxied["convs"]]
    groups = [order[0:4], order[4:7], order[7:10]]
    assert [len(set(g)) for g in groups] == [1, 1, 1], groups  # one run per conversation (B: cache_control too)
    run_ids = [g[0] for g in groups]
    assert len(set(run_ids)) == 3
    for (name, _, turns), rid, n in zip(proxied["convs"], run_ids, per_conv):
        assert runs.get(rid) == (n, turns), (name, runs.get(rid), n, turns)


@requires_postgres
def test_every_run_is_attributed_and_the_cost_page_has_no_unattributed_spend(proxied):
    import psycopg
    from context_compiler import cost_api, cost_store
    ws = proxied["workspace"]
    with psycopg.connect(proxied["dsn"]) as c:
        attributed = dict(c.execute(
            "SELECT w.run_id::text, w.workspace_id FROM cc_run_workspaces w "
            "JOIN (SELECT DISTINCT run_id FROM cc_llm_usage) u ON u.run_id = w.run_id").fetchall())
        since = datetime.now(timezone.utc) - timedelta(days=1)
        spend = cost_store.workspace_spend(c, since)
        page = cost_api.org_cost(c, "30d", time.time())
    assert len(attributed) == 3 and set(attributed.values()) == {ws}, attributed
    assert int(spend[ws]["requests"]) == 10 and spend[ws]["cost_usd"] > 0, spend
    assert "" not in spend or int(spend[""]["requests"]) == 0, spend
    assert page["unattributed"]["spend_micros"] == 0 and page["unattributed"]["requests"] == 0, page["unattributed"]
    row = next(r for r in page["workspaces"] if r["workspace_id"] == ws)
    assert row["requests"] == 10 and row["spend_micros"] == page["totals"]["spend_micros"] > 0


@requires_postgres
def test_a_blocking_rule_blocks_an_openai_call_in_the_proxy(proxied):
    status, raw = proxied["blocked"]
    assert status == 400, raw
    err = json.loads(raw)["error"]
    assert err["type"] == "invalid_request_error" and err["code"] == "runaway_guard", err
    assert "corpus_secret_pattern" in err["message"]
    assert proxied["upstream_calls"] == 10  # never forwarded


def test_a_blocking_rule_blocks_an_openai_call_in_the_embedded_runtime():
    """The same rule in the embedded runtime's bundle (the goldens' world): admit refuses an OpenAI chat call 400 in
    the OpenAI shape, from the runaway guard (C3 R3 CT18)."""
    from context_compiler import embedded_core as ec
    world = json.loads((RUNTIME_DIR / "world.json").read_text(encoding="utf-8"))
    case = json.loads((RUNTIME_DIR / "c07.json").read_text(encoding="utf-8"))
    assert case["route"] == PATH
    bundle = copy.deepcopy(world["bundle"])
    bundle["body"]["guard"]["rules"] = json.dumps([BLOCK_RULE], separators=(",", ":"))  # the bundle carries text
    cfg = {"vault_key": world["config"]["vault_key"], "workspace_name": world["config"]["workspace_name"],
           "lexicon": (RUNTIME_DIR / world["config"]["lexicon"]).read_text(encoding="utf-8")}
    rt, answer = ec.runtime_from_payload(json.dumps(bundle), cfg, None)
    assert rt is not None, answer
    call = rt.call("req-oai-block", world["config"]["now"])
    body = json.dumps(case["request"], separators=(",", ":")).encode()
    pre = call.pre(PATH, case["headers"], body)
    assert pre["action"] == "forward" and pre["refuse"] is None, pre
    admit = call.admit(pre["body"] or body)
    r = admit["refuse"]
    assert r is not None and (r["status"], r["component"]) == (400, "runaway_guard"), admit
    err = (json.loads(r["body"]) if isinstance(r["body"], str) else r["body"])["error"]
    assert err["type"] == "invalid_request_error" and err["code"] == "runaway_guard", err
    closed = call.close()
    assert ["runaway_guard", "blocked"] in [[s["component"], s["action"]] for s in closed["steps"]]
