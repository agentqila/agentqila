"""C3 R4 Task 9: OpenAI Responses creates are runs (RA36, RA37), on a scratch Postgres (RM5).

A shared-mode proxy takes 10 Responses calls in 3 conversations: one stateless (history resent in `input`), one
chained by `previous_response_id` (the client never resends history; one of its calls streamed), one by `conversation`
id. Each conversation is one run with the right turn count (a tool-output-only input continues the turn), every usage
row carries its run, the run is attributed to the caller's workspace (`cc_run_workspaces`) and the org cost page's
unattributed row is $0. Two proxy replicas agree on a chain through the content-free `cc_response_chain` table; an
unknown `previous_response_id` keys on its hash; `X-CC-Conversation` overrides every other key. A workspace session
cannot read another workspace's chain rows.

The provider is fake_gateways.FakeProvider (Responses routes); no real provider. Skipped without CC_TEST_POSTGRES_DSN.
"""
from __future__ import annotations

import http.client
import importlib.util
import json
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import fake_gateways as fg
from _scratch_pg import requires_postgres, scratch_dsn
from test_openai_runs_pg import _world
from test_rls_inventory_pg import ORG_OF, WS_OF, tenant, world  # noqa: F401  (the `world` fixture)

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / "proxy"
PATH = "/v1/responses"
MODEL = "gpt-4o"
USAGE = {"input": 900, "output": 280}


def _fn_call(i):
    return {"type": "function_call", "call_id": f"call_{i}", "name": "search_docs", "arguments": '{"q": "notes"}'}


def _fn_out(i):
    return {"type": "function_call_output", "call_id": f"call_{i}", "output": "the notes"}


def _msg(role, text):
    return {"type": "message", "role": role, "content": text}


def _load_proxy():
    if str(DEMO) not in sys.path:
        sys.path.insert(0, str(DEMO))
    spec = importlib.util.spec_from_file_location(f"cc_proxy_responses_runs_{uuid.uuid4().hex[:6]}",
                                                  DEMO / "cc_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _post(addr, token, body, headers=None):
    """(status, reply body bytes, the reply's response id)."""
    c = http.client.HTTPConnection(*addr, timeout=30)
    try:
        c.request("POST", PATH, body=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "User-Agent": "openai-python/2.1", "Authorization": "Bearer " + token,
            **(headers or {})})
        r = c.getresponse()
        raw = r.read()
    finally:
        c.close()
    rid = ""
    if r.status == 200:
        rid = fg.parse_usage("openai_responses", raw, bool(body.get("stream")))[2]
    return r.status, raw, rid


def _count(dsn, sql):
    import psycopg
    with psycopg.connect(dsn) as c:
        return c.execute(sql).fetchone()[0]


class _Replica:
    """One proxy over the shared scratch database (its own run identity and chain LRU)."""

    def __init__(self, dsn, upstream_url, mp):
        for k in ("CC_PROXY_STORE_CONTENT", "CC_PROXY_NO_DB", "CC_PROXY_DEBUG_LOG", "CC_PROXY_GUARD"):
            mp.delenv(k, raising=False)
        for k, v in {"CC_PROXY_DSN": dsn, "CC_INSTALL_MODE": "shared", "CC_UPSTREAM": upstream_url,
                     "OPENAI_API_KEY": "sk-openai-provider-key-runs", "ANTHROPIC_API_KEY": "sk-ant-provider-key-runs",
                     "CC_DASHBOARD_URL": "http://127.0.0.1:9", "CC_PROXY_PROMPT_SCORING": "0", "CC_PROXY_OTEL": "0",
                     "CC_VAULT": "0"}.items():
            mp.setenv(k, v)
        self.proxy = _load_proxy()
        assert self.proxy.INSTALL_MODE == "shared" and self.proxy.pg_sink is not None and self.proxy.GUARD_ENABLED
        assert self.proxy.IDENTITY.resolvers[0].listener.wait_healthy(10)
        from http.server import ThreadingHTTPServer
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), self.proxy.CCProxyHandler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addr = self.srv.server_address[:2]

    def settle(self, dsn, rows):
        end = time.monotonic() + 30
        while time.monotonic() < end:
            if self.proxy.trace_writer.drain(0) and self.proxy.pg_sink.flush(1):
                if _count(dsn, "SELECT count(*) FROM cc_llm_usage") >= rows:
                    break
            time.sleep(0.1)
        time.sleep(0.3)
        assert self.proxy.trace_writer.drain(5) and self.proxy.pg_sink.flush(5)

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()
        for obj in (getattr(self.proxy, "TOOL_ACCESS", None), getattr(self.proxy, "IDENTITY", None),
                    self.proxy.pg_sink):
            try:
                if obj is not None and hasattr(obj, "close"):
                    obj.close()
            except Exception:  # noqa: BLE001
                pass


@pytest.fixture(scope="module")
def shared():
    """Two replicas over one scratch database and one fake provider: {dsn, workspace, token, a, b, fake}."""
    import psycopg  # noqa: F401
    mp = pytest.MonkeyPatch()
    with scratch_dsn("cc_resruns") as dsn:
        token, workspace = _world(dsn)
        fake = fg.FakeProvider(corpus=[], default_usage=USAGE)
        served = fg.serve(fake)
        a = b = None
        try:
            a = _Replica(dsn, served.url, mp)
            b = _Replica(dsn, served.url, mp)
            yield {"dsn": dsn, "workspace": workspace, "token": token, "a": a, "b": b, "fake": fake}
        finally:
            for r in (a, b):
                if r is not None:
                    r.close()
            served.close()
            mp.undo()


def _conversation_a():
    """Stateless: the history is resent in `input` on every call. 4 calls, 3 turns (call 3 only adds a tool output)."""
    u1, u2, u3 = _msg("user", "[A] Summarise the release notes."), _msg("user", "[A] Shorter."), \
        _msg("user", "[A] Thanks, one more.")
    h = [u1, _msg("assistant", "Done."), u2]
    h3 = h + [_fn_call(1), _fn_out(1)]
    return [{"model": MODEL, "input": [u1]}, {"model": MODEL, "input": h}, {"model": MODEL, "input": h3},
            {"model": MODEL, "input": h3 + [_msg("assistant", "Here."), u3]}]


@pytest.fixture(scope="module")
def ran(shared):
    """The 10 calls, in order, through replica A: {runs: {name: run id}} after the usage rows were written."""
    a, token = shared["a"], shared["token"]
    got = {"A": [], "B": [], "C": []}
    for body in _conversation_a():
        s, raw, rid = _post(a.addr, token, body)
        assert s == 200, raw[:300]
        got["A"].append(rid)
    # B: chained by previous_response_id; the second call is streamed; the third carries only a tool output
    s, raw, b1 = _post(a.addr, token, {"model": MODEL, "input": "[B] Draft the changelog."})
    assert s == 200 and b1, raw[:300]
    s, raw, b2 = _post(a.addr, token, {"model": MODEL, "input": "[B] Add dates.", "previous_response_id": b1,
                                       "stream": True})
    assert s == 200 and b2, raw[:300]
    s, raw, b3 = _post(a.addr, token, {"model": MODEL, "previous_response_id": b2, "input": [_fn_out(2)]})
    assert s == 200, raw[:300]
    got["B"] = [b1, b2, b3]
    # C: the `conversation` id (string, then object) keys the run; the third call is a tool output only
    for body in ({"model": MODEL, "input": "[C] Find the failing test.", "conversation": "conv_C"},
                 {"model": MODEL, "input": "[C] Which file?", "conversation": {"id": "conv_C"}},
                 {"model": MODEL, "input": [_fn_out(3)], "conversation": "conv_C"}):
        s, raw, rid = _post(a.addr, token, body)
        assert s == 200, raw[:300]
        got["C"].append(rid)
    a.settle(shared["dsn"], 10)
    return got


@requires_postgres
def test_three_conversations_are_three_runs_with_their_turns(shared, ran):
    import psycopg
    with psycopg.connect(shared["dsn"]) as c:
        usage = c.execute("SELECT run_id::text, turn_seq FROM cc_llm_usage ORDER BY created_at, id").fetchall()
        runs = {r: (n, t) for r, n, t in c.execute("SELECT run_id::text, requests, turns FROM cc_runs")}
    assert len(usage) == 10 and all(r for r, _ in usage), usage  # every usage row carries its run
    order = [r for r, _ in usage]
    groups = [order[0:4], order[4:7], order[7:10]]
    assert [len(set(g)) for g in groups] == [1, 1, 1], groups  # one run per conversation
    run_ids = [g[0] for g in groups]
    assert len(set(run_ids)) == 3
    # A: three prompts; B: two prompts, the tool-output-only call continues the turn; C: likewise
    for rid, want in zip(run_ids, [(4, 3), (3, 2), (3, 2)]):
        assert runs.get(rid) == want, (runs.get(rid), want)
    assert [t for _, t in usage] == [1, 2, 2, 3, 1, 2, 2, 1, 2, 2]


@requires_postgres
def test_every_run_is_attributed_and_the_cost_page_has_no_unattributed_spend(shared, ran):
    import psycopg
    from context_compiler import cost_api, cost_store
    ws = shared["workspace"]
    with psycopg.connect(shared["dsn"]) as c:
        attributed = dict(c.execute(
            "SELECT w.run_id::text, w.workspace_id FROM cc_run_workspaces w "
            "JOIN (SELECT DISTINCT run_id FROM cc_llm_usage) u ON u.run_id = w.run_id").fetchall())
        since = datetime.now(timezone.utc) - timedelta(days=1)
        spend = cost_store.workspace_spend(c, since)
        page = cost_api.org_cost(c, "30d", time.time())
        unattributed_rows = c.execute("SELECT count(*) FROM cc_llm_usage WHERE run_id IS NULL").fetchone()[0]
    assert len(attributed) == 3 and set(attributed.values()) == {ws}, attributed
    assert unattributed_rows == 0
    assert int(spend[ws]["requests"]) == 10 and spend[ws]["cost_usd"] > 0, spend
    assert page["unattributed"]["spend_micros"] == 0 and page["unattributed"]["requests"] == 0, page["unattributed"]
    row = next(r for r in page["workspaces"] if r["workspace_id"] == ws)
    assert row["requests"] == 10 and row["spend_micros"] == page["totals"]["spend_micros"] > 0


@requires_postgres
def test_the_chain_table_holds_hashes_only(shared, ran):
    import psycopg
    from context_compiler.runs import response_hash
    ids = [i for conv in ran.values() for i in conv if i]
    with psycopg.connect(shared["dsn"]) as c:
        rows = c.execute("SELECT workspace_id, response_hash, conv_key, run_id::text FROM cc_response_chain").fetchall()
        cols = c.execute("SELECT column_name, data_type FROM information_schema.columns "
                         "WHERE table_name = 'cc_response_chain' ORDER BY ordinal_position").fetchall()
    assert [n for n, _ in cols] == ["workspace_id", "response_hash", "conv_key", "run_id", "created_at"]
    assert {t for n, t in cols if n in ("response_hash", "conv_key")} == {"bytea"}
    assert {bytes(r[1]) for r in rows} == {response_hash(i) for i in ids}, "every reply id, as its hash"
    blob = b"".join(bytes(r[1]) + bytes(r[2]) for r in rows) + " ".join(r[3] for r in rows).encode()
    for rid in ids:
        assert rid.encode() not in blob, "no response id is stored"
    # the chained calls joined their first call's run through the table
    runs = {r[3] for r in rows}
    assert len(runs) == 3 and {r[0] for r in rows} == {shared["workspace"]}


@requires_postgres
def test_two_replicas_agree_on_a_chain_through_the_table(shared):
    a, b, token, dsn = shared["a"], shared["b"], shared["token"], shared["dsn"]
    s, raw, d1 = _post(a.addr, token, {"model": MODEL, "input": "[D] Plan the migration."})
    assert s == 200 and d1, raw[:300]
    s, raw, d2 = _post(b.addr, token, {"model": MODEL, "input": "[D] Start with the users table.",
                                       "previous_response_id": d1})  # replica B never saw d1
    assert s == 200 and d2, raw[:300]
    s, raw, d3 = _post(a.addr, token, {"model": MODEL, "input": "[D] And the orders.", "previous_response_id": d2})
    assert s == 200, raw[:300]
    a.settle(dsn, 13)
    b.settle(dsn, 13)
    import psycopg
    with psycopg.connect(dsn) as c:
        last = c.execute("SELECT run_id::text FROM cc_llm_usage ORDER BY created_at DESC, id DESC LIMIT 3").fetchall()
    assert len({r for (r,) in last}) == 1, last
    # the other replica, asked to continue replica A's conversation, did not open a run of its own
    assert _count(dsn, "SELECT count(DISTINCT run_id) FROM cc_llm_usage") == 4


@requires_postgres
def test_an_unknown_previous_response_id_keys_on_its_hash_and_the_header_overrides_all(shared, ran):
    a, token, dsn = shared["a"], shared["token"], shared["dsn"]
    start = _count(dsn, "SELECT count(*) FROM cc_llm_usage")
    # an id no replica has seen (expired, or another install): its hash is the key, so its own follow-ups chain
    s, raw, u1 = _post(a.addr, token, {"model": MODEL, "input": "[U] hello", "previous_response_id": "resp_elsewhere"})
    assert s == 200 and u1, raw[:300]
    s, _, u2 = _post(a.addr, token, {"model": MODEL, "input": "[U] more", "previous_response_id": u1})
    s3, _, _ = _post(a.addr, token, {"model": MODEL, "input": "[U] hello", "previous_response_id": "resp_elsewhere"})
    # X-CC-Conversation overrides the conversation id, the chain and the first user text alike
    h1 = _post(a.addr, token, {"model": MODEL, "input": "[H] one", "conversation": "conv_C"},
               {"X-CC-Conversation": "team-thread"})
    h2 = _post(a.addr, token, {"model": MODEL, "input": "[H] two", "previous_response_id": u1},
               {"X-CC-Conversation": "team-thread"})
    assert s == s3 == h1[0] == h2[0] == 200
    a.settle(dsn, start + 5)
    import psycopg
    with psycopg.connect(dsn) as c:
        rows = [r for (r,) in c.execute("SELECT run_id::text FROM cc_llm_usage ORDER BY created_at, id "
                                        f"OFFSET {start}").fetchall()]
        known = {r for (r,) in c.execute("SELECT DISTINCT run_id::text FROM (SELECT run_id FROM cc_llm_usage "
                                         f"ORDER BY created_at, id LIMIT {start}) t").fetchall()}
    assert len(rows) == 5, rows
    assert rows[0] == rows[1] == rows[2], rows            # the unknown id and its follow-ups: one run
    assert rows[3] == rows[4], rows                       # the header: one run, whatever else the calls say
    assert rows[0] != rows[3] and rows[3] not in known and rows[0] not in known


# --- the chain map's own behaviour (no proxy) ---------------------------------------------------------------------

def test_the_chain_map_without_postgres_is_an_lru_and_keys_per_workspace():
    from context_compiler.runs import ResponseChain
    chain = ResponseChain(None, capacity=3)
    for i in range(5):
        chain.put("ws_a", f"resp_{i}", "k" * 16, f"run-{i}")
    assert chain.get("ws_a", "resp_0") is None and chain.get("ws_a", "resp_1") is None  # evicted, oldest first
    assert chain.get("ws_a", "resp_4") == ("k" * 16, "run-4")
    assert chain.get("ws_b", "resp_4") is None  # another workspace never sees it
    assert chain.get("ws_a", "resp_2") == ("k" * 16, "run-2")  # a read refreshes: resp_3 goes next
    chain.put("ws_a", "resp_9", "k" * 16, "run-9")
    assert chain.get("ws_a", "resp_3") is None and chain.get("ws_a", "resp_2") is not None


def test_a_database_that_fails_costs_the_chain_never_the_request():
    from context_compiler.runs import ResponseChain

    class Broken:
        def connection(self, **kw):
            raise RuntimeError("postgresql://u:hunter2@h is down")

    chain = ResponseChain(Broken())
    chain.put("ws_a", "resp_1", "k" * 16, "run-1")       # never raises; the LRU still has it
    assert chain.get("ws_a", "resp_1") == ("k" * 16, "run-1")
    assert chain.get("ws_a", "resp_unknown") is None


# --- isolation ---------------------------------------------------------------------------------------------------

@requires_postgres
def test_a_workspace_session_cannot_read_another_workspaces_chain_rows(world):  # noqa: F811
    import psycopg
    with tenant(world, WS_OF["a"], ORG_OF["a"]) as c:
        seen = {r[0] for r in c.execute("SELECT workspace_id FROM cc_response_chain").fetchall()}
        assert seen == {WS_OF["a"]}, seen
        assert c.execute("SELECT count(*) FROM cc_response_chain WHERE workspace_id = %s",
                         (WS_OF["b"],)).fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM cc_response_chain WHERE workspace_id = %s",
                         (WS_OF["c"],)).fetchone()[0] == 0
        # nor can it write a row for another workspace
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            c.execute("INSERT INTO cc_response_chain (workspace_id, response_hash, conv_key, run_id) "
                      "VALUES (%s, %s, %s, %s)", (WS_OF["b"], b"h" * 16, b"k" * 16, uuid.uuid4()))
    with tenant(world, WS_OF["c"], ORG_OF["c"]) as c:
        assert {r[0] for r in c.execute("SELECT workspace_id FROM cc_response_chain").fetchall()} == {WS_OF["c"]}
    with tenant(world, "", None) as c:  # an empty scope sees nothing
        assert c.execute("SELECT count(*) FROM cc_response_chain").fetchone()[0] == 0
