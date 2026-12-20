"""A2A delegation (C3 R4 Task 7): tickets issued by the gateway, admitted by the same identifier on every path (LLM proxy,
MCP gateway, A2A gateway, runtime bundle), the delegation assertion forwarded upstream.

The world is real: a scratch Postgres with alice (a user), four registered agents (planner A, support B, ops C, deep D)
enabled as callers (AG5: agent principals with client credentials and `sp_access` tokens through the OAuth adapter),
asset grants, two tool namespaces, the proxy's Identifier ([DelegationResolver, WorkspaceTokenResolver] with its
cc_auth listener) and ToolAccess, and the A2A gateway behind a small HTTP harness standing in for the proxy's `/a2a`
route (Task 9). The fake agents (tests/fake_a2a.py) log every request.

Grants: alice reads A, B, C, D and the open tools; A reads B, C and both tool namespaces; B reads C, A and both tool
namespaces; C reads D. Max depth is 3 everywhere. So the ticket chain of B is [alice, A, B], B -> C is depth 3, C -> D
is depth 4 (refused), B -> A is a cycle, and refund_payment (in the finance tools, which alice lacks) is withheld from
B's calls under the ticket while B alone may use it."""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import a2a_gateway as gw, a2a_store as a2s, catalog, catalog_store as store, identity, idp
from context_compiler import tool_access, tool_access_store as tas, workspace_store as ws
from context_compiler.trace import TraceWriter

from fake_a2a import CC_EXTENSION, FakeA2A

pytestmark = requires_postgres

H = {"A2A-Version": "1.0", "Content-Type": "application/json"}
NAMES = ("planner", "support", "ops", "deep")
UPSTREAM_SECRET = "upstream-cred-77a1"
KEYS = {"anthropic": "sk-ant-provider-key-0001", "openai": "sk-openai-provider-key-0001"}
ISSUER = "https://cc.example.test"


def _seed() -> str:
    while True:
        raw = os.urandom(32)
        if len(set(raw)) >= 16:
            return base64.b64encode(raw).decode()


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("CC_A2A_ALLOW_LOOPBACK_HTTP", "1")
    monkeypatch.delenv("CC_A2A_ALLOWED_HOSTS", raising=False)
    monkeypatch.setenv("CC_A2A_SECRET_SUPPORT", UPSTREAM_SECRET)
    monkeypatch.setenv("CC_A2A_KEY_MAIN", _seed())
    monkeypatch.setenv("CC_A2A_SIGNING_KEY", "env:CC_A2A_KEY_MAIN")
    monkeypatch.setenv("CC_A2A_ISSUER", ISSUER)
    monkeypatch.setenv("CC_A2A_PAIRWISE_KEY", base64.b64encode(os.urandom(32)).decode())


def _write(dsn, fn):
    import psycopg
    with psycopg.connect(dsn) as c:
        out = fn(c)
        c.commit()
    return out


def _dashboard_app(dsn):
    """The dashboard app over the world. Its start mirrors its own user store and disables every local user principal
    not in it (a deleted user), so alice, who lives only in the database here, is first marked as provider-managed:
    the sweep leaves her active, as it does an SSO user."""
    from context_compiler.dashboard import server
    _write(dsn, lambda c: c.execute("UPDATE cc_principals SET source = 'idp' WHERE principal_id = 'alice'"))
    return server.create_app(dsn)


def _rows(dsn, q, args=()):
    import psycopg
    with psycopg.connect(dsn) as c:
        return c.execute(q, args).fetchall()


class Trace(SimpleNamespace):
    """The gateway's trace: decision rows land in `tool_access` (ToolAccess.record)."""


class Harness:
    """Stands in for the proxy's `/a2a/<ws>/<agent>` route (Task 9): the request's identity through the Identifier
    (the same object the proxy's LLM and MCP paths use), then Gateway.handle."""

    def __init__(self, ident, gateway):
        self.ident, self.gateway, self.traces = ident, gateway, []
        harness = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                return

            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                m = re.fullmatch(r"/a2a/([^/]+)/([^/]+)", self.path)
                headers = list(self.headers.items())
                res = harness.ident.resolve(headers, "127.0.0.1")
                if isinstance(res, identity.Refusal):
                    out = json.dumps({"error": res.reason}).encode()
                    self.send_response(res.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                    return
                trace = Trace(request_id=str(uuid.uuid4()), run_id=None)
                harness.traces.append(trace)
                resp = harness.gateway.handle("POST", m.group(1), m.group(2), res, headers, body, trace=trace)
                try:
                    data = b"".join(bytes(c) for c in resp.body)
                finally:
                    resp.close()
                self.send_response(resp.status)
                for k, v in resp.headers:
                    if k.lower() != "content-length":
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}/a2a/ws_default"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _replica(dsn):
    """One replica's identity side: [DelegationResolver, WorkspaceTokenResolver] with its listener, and a ToolAccess."""
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(dsn, min_size=1, max_size=6, open=True)
    tokens = identity.WorkspaceTokenResolver(pool, mode="shared", dsn=dsn)
    assert tokens.listener.wait_healthy(10)
    ident = identity.Identifier([identity.DelegationResolver(tokens), tokens], pool)
    ta = tool_access.ToolAccess(pool, tokens.listener, mode="shared")
    return SimpleNamespace(pool=pool, tokens=tokens, ident=ident, ta=ta,
                           delegation=ident.delegation())


class World:
    def __init__(self, dsn, fakes, *, cc_jwt=("support",), gateway_kw=None):
        from context_compiler import oauth_api
        from context_compiler.metrics.postgres import SCHEMA_SQL
        self.dsn, self.fakes, self.oauth = dsn, fakes, oauth_api

        def build(c):
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "viewer", True), ("bob", "viewer", True)])
            c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_b', 'org_default', 'B')")
            c.commit()
            agents_ns = store.create_namespace(c, catalog.CAT_DEFAULT, "Agents", "alice")
            open_ns = store.create_namespace(c, catalog.CAT_DEFAULT, "Open tools", "alice")
            fin_ns = store.create_namespace(c, catalog.CAT_DEFAULT, "Finance tools", "alice")
            tas.register_tool(c, open_ns, "tool", "get_weather", "", "alice")
            tas.register_tool(c, fin_ns, "tool", "refund_payment", "", "alice")
            assets = {n: store.add_asset(c, agents_ns, "agent", n, "", "alice") for n in fakes}
            c.commit()
            return agents_ns, open_ns, fin_ns, assets
        self.agents_ns, self.open_ns, self.fin_ns, self.assets = _write(dsn, build)

        def register(c):
            out = {}
            for n, fake in fakes.items():
                out[n] = a2s.create_agent(
                    c, self.assets[n], fake.card_url, delegation=True,
                    forward_identity="cc_jwt" if n in cc_jwt else "none",
                    credential_ref="env:CC_A2A_SECRET_SUPPORT" if n == "support" else None, actor="alice")
            return out
        self.agents = _write(dsn, register)
        self.r1 = _replica(dsn)
        self.store = gw.GatewayStore(self.r1.pool)
        self.gateway = gw.Gateway(self.r1.ta, self.store, replica="r1", settings=lambda w: {"on_secrets": "redact"},
                                  tickets_ended=self.r1.ident.forget_task, **(gateway_kw or {}))
        for n in fakes:
            probe = self.gateway.prober.get(self.row(n))
            _write(dsn, lambda c, n=n, d=probe.digest: a2s.approve(c, self.agents[n], d, "alice"))
        # AG5: every agent is a caller with its own client credential and sp_access token
        self.tokens, self.creds = {}, {}
        for n in fakes:
            cred = _write(dsn, lambda c, n=n: a2s.enable_agent_principal(c, self.agents[n], ["ws_default"], "alice"))
            self.creds[n] = cred
            self.tokens[n] = self.client_token(n)
        A, B, C, D = (self.assets.get(n) for n in NAMES)

        def grant(c):
            for who, scope in [("alice", A), ("alice", B), ("alice", C), ("alice", D), ("alice", self.open_ns),
                               (A, B), (A, C), (A, self.open_ns), (A, self.fin_ns),
                               (B, C), (B, A), (B, self.open_ns), (B, self.fin_ns), (C, D), ("bob", self.open_ns)]:
                if who and scope:
                    store.set_grant(c, who, scope, "read", "alice")
            return ws.create_token(c, "ws_default", "alice", "t", 30, None, actor="alice")["token"]
        self.tokens["alice"] = _write(dsn, grant)
        self.harness = Harness(self.r1.ident, self.gateway)
        for n, fake in fakes.items():
            fake.options.setdefault("credential", self.tokens[n])
            fake.options.setdefault("gateway_url", self.harness.base)

    def client_token(self, name):
        cred = self.creds[name]
        req = SimpleNamespace(headers={})
        form = {"grant_type": "client_credentials", "client_id": cred["client_id"],
                "client_secret": cred["client_secret"], "workspace": "ws_default"}
        return _write(self.dsn, lambda c: self.oauth.grant_client_credentials(c, req, form))["body"]["access_token"]

    def row(self, name):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            return next(r for r in a2s.read_agents(c) if r["name"] == name)

    def close(self):
        self.harness.close()
        self.r1.ta.close()
        self.r1.ident.close()
        self.r1.pool.close()

    # --- calls ---
    def a2a(self, agent, text="hi", *, as_="alice", ticket=None, headers=None, task=None, metadata=None,
            rpc="SendMessage", params=None):
        """POST a JSON-RPC request to the harness as `as_` (a token name), with an optional ticket."""
        import urllib.error
        import urllib.request
        if params is None:
            message = {"messageId": "m-" + secrets.token_hex(4), "role": "ROLE_USER", "parts": [{"text": text}]}
            if task:
                message["taskId"] = task
            if metadata is not None:
                message["metadata"] = metadata
            params = {"message": message}
        h = {**H, "Authorization": "Bearer " + self.tokens[as_], **(headers or {})}
        if ticket:
            h["X-CC-Delegation"] = ticket
        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": rpc, "params": params}).encode()
        req = urllib.request.Request(f"{self.harness.base}/{agent}", data=body, method="POST", headers=h)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def ticket_of(self, name, i=-1):
        """The ticket AQ put in the extension metadata of the fake's `i`th SendMessage."""
        sends = [r for r in self.fakes[name].calls() if r.get("rpc") in ("SendMessage", "SendStreamingMessage")]
        return ((sends[i].get("metadata") or {}).get(CC_EXTENSION) or {}).get("ticket")

    def ext_of(self, name, i=-1):
        sends = [r for r in self.fakes[name].calls() if r.get("rpc") in ("SendMessage", "SendStreamingMessage")]
        return (sends[i].get("metadata") or {}).get(CC_EXTENSION)

    def resolve(self, name, ticket, ident=None, extra=None):
        h = [("Authorization", "Bearer " + self.tokens[name]), ("X-CC-Delegation", ticket), *(extra or [])]
        return (ident or self.r1.ident).resolve(h, "127.0.0.1")

    def withdraw(self, fn):
        import psycopg
        _write(self.dsn, fn)
        epoch = _write(self.dsn, ws.current_epoch)
        ack = identity.wait_for_ack(lambda: psycopg.connect(self.dsn, autocommit=True), epoch, timeout=5.0)
        assert ack["pending"] == 0, ack


def _rpc_reason(answer):
    err = (answer or {}).get("error") or {}
    data = err.get("data") or [{}]
    return data[0].get("reason")


@pytest.fixture
def world(env):
    fakes = {n: FakeA2A("working", name=n.title(), token=UPSTREAM_SECRET if n == "support" else None).start()
             for n in NAMES}
    with scratch_dsn("cc_a2a_deleg") as dsn:
        w = World(dsn, fakes)
        try:
            yield w
        finally:
            w.close()
            for f in fakes.values():
                f.stop()


def _chain_to_b(w):
    """alice -> A (open task, ticket T_A) -> B under T_A (open task, ticket T_B). -> (T_A, T_B, task at A, task at B)."""
    status, out = w.a2a("planner", "plan it")
    assert status == 200 and "result" in out, out
    t_a = w.ticket_of("planner")
    assert t_a and t_a.startswith("cca2a_")
    task_a = out["result"]["task"]["id"]
    status, out = w.a2a("support", "help", as_="planner", ticket=t_a)
    assert status == 200 and "result" in out, out
    t_b = w.ticket_of("support")
    assert t_b and t_b != t_a
    return t_a, t_b, task_a, out["result"]["task"]["id"]


# --- the chain on every path -----------------------------------------------------------------------------------

def test_a_ticket_is_issued_in_the_extension_and_resolves_to_the_chain(world):
    w = world
    t_a, t_b, task_a, task_b = _chain_to_b(w)
    assert w.ext_of("planner") == {"ticket": t_a, "task": task_a, "depth": 1}
    assert w.ext_of("support") == {"ticket": t_b, "task": task_b, "depth": 2}
    A, B = w.assets["planner"], w.assets["support"]
    res = w.resolve("support", t_b)
    assert isinstance(res, identity.Identity), res
    assert list(res.chain) == ["alice", A, B] and res.principal_id == "alice" and res.workspace == "ws_default"
    assert res.delegation["task"] == task_b and res.delegation["depth"] == 2
    assert res.delegation["task_run"] == a2s.task_run_id("ws_default", task_b)
    # the task at B is a child of the task at A (AG22 under a ticket), and B's task row records the chain
    rows = _rows(w.dsn, "SELECT caller_run_id::text, chain FROM cc_a2a_tasks WHERE task_id = %s", (task_b,))
    assert rows == [(a2s.task_run_id("ws_default", task_a), ["alice", A])]
    # only hashes are stored
    stored = _rows(w.dsn, "SELECT ticket_hash, chain, audience, depth FROM cc_a2a_tickets WHERE task_id = %s",
                   (task_b,))
    assert stored == [(idp.ticket_hash(t_b), ["alice", A, B], B, 2)]
    for (table,) in _rows(w.dsn, "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"):
        hit = _rows(w.dsn, f'SELECT count(*) FROM "{table}" x WHERE x::text LIKE %s', ("%cca2a_%",))[0][0]
        assert hit == 0, table


def test_b_llm_call_under_the_ticket_has_the_chain_and_a_tool_the_user_lacks_is_withheld(world, monkeypatch):
    import proxy_session as ps
    w = world
    _, t_b, _, task_b = _chain_to_b(w)
    proxy = ps.load_proxy("cc_proxy_a2a_delegation_test")
    monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
    monkeypatch.setattr(proxy, "PROVIDER_KEYS", dict(KEYS))
    sink = ps.Sink()
    sink._pool = w.r1.pool  # the tool access decisions (withheld tools) go to cc_tool_access_decisions on the sink's pool
    s = ps.start(proxy, monkeypatch, TraceWriter(sink), identity=w.r1.ident, tool_access=w.r1.ta)
    tools = [{"name": n, "description": "d", "input_schema": {"type": "object"}}
             for n in ("get_weather", "refund_payment")]
    body = {"model": "claude-opus-5-5", "max_tokens": 16, "messages": [{"role": "user", "content": "go"}],
            "tools": tools}
    try:
        h = {"x-api-key": w.tokens["support"], "X-CC-Delegation": t_b, "X-CC-Chain": "mallory",
             "X-CC-Origin": "mallory"}
        status, out = s.post(body, headers=h)
        assert status == 200, out
        sent = ps.Upstream.parsed[-1]
        assert [t["name"] for t in sent["tools"]] == ["get_weather"]
        up_headers = ps.Upstream.requests[-1][2]
        flat = json.dumps(up_headers).lower()
        assert "x-cc-" not in flat and "cca2a_" not in flat and "ccwt_" not in flat
        # B alone (its own credential, no ticket) may use both
        status, _ = s.post(body, headers={"x-api-key": w.tokens["support"]})
        assert status == 200
        assert [t["name"] for t in ps.Upstream.parsed[-1]["tools"]] == ["get_weather", "refund_payment"]
        assert s.settle(2)
        withheld = [{"principal_id": p, "chain": c} for p, c in _rows(
            w.dsn, "SELECT principal_id, chain FROM cc_tool_access_decisions WHERE tool = 'refund_payment' "
                   "AND outcome <> 'allowed' ORDER BY id")]
        assert withheld and withheld[0]["chain"] == ["alice", w.assets["planner"], w.assets["support"]]
        assert withheld[0]["principal_id"] == "alice"
        # a ticket alone (no credential) is never forwarded
        n = len(ps.Upstream.bodies)
        status, out = s.post(body, headers={"X-CC-Delegation": t_b})
        assert status == 401 and len(ps.Upstream.bodies) == n
    finally:
        s.close()
    # under the ticket the run's parent is the task's run (AG20, AG22)
    ctx = proxy.run_identity.resolve([], {"messages": []}, "", count=False, workspace="ws_default")
    got = proxy._delegated_parent(ctx, {"delegation": {"task_run": a2s.task_run_id("ws_default", task_b)}})
    assert got.parent_run_id == a2s.task_run_id("ws_default", task_b)
    assert proxy._delegated_parent(ctx, {"delegation": None}) is ctx


def test_b_tool_gate_for_an_mcp_shaped_call_uses_the_chain(world):
    """The MCP gateway gates with the identity's chain (`ToolAccess.principals(chain)`); under the ticket the chain
    has the user, so a tool only the agents hold is not granted."""
    w = world
    _, t_b, _, _ = _chain_to_b(w)
    res = w.resolve("support", t_b)
    snap = w.r1.ta.policy.get().snapshot
    tool = _rows(w.dsn, "SELECT asset_id FROM cc_assets WHERE name = 'refund_payment'")[0][0]
    chain = w.r1.ta.principals(list(res.chain), res.role)
    alone = w.r1.ta.principals([w.assets["support"]], "viewer")
    assert catalog.asset_decide(snap, chain, "ws_default", tool, "read")["allowed"] is False
    assert catalog.asset_decide(snap, alone, "ws_default", tool, "read")["allowed"] is True


def test_b_to_c_gets_depth_3_hop_4_is_refused_and_b_to_a_is_a_cycle(world):
    w = world
    _, t_b, _, _ = _chain_to_b(w)
    status, out = w.a2a("ops", "deeper", as_="support", ticket=t_b)
    assert status == 200 and "result" in out, out
    ext = w.ext_of("ops")
    assert ext["depth"] == 3
    t_c = ext["ticket"]
    res = w.resolve("ops", t_c)
    assert list(res.chain) == ["alice", w.assets["planner"], w.assets["support"], w.assets["ops"]]
    # hop 4: C -> D is past D's max_depth (3)
    status, out = w.a2a("deep", "deepest", as_="ops", ticket=t_c)
    assert status == 200 and _rpc_reason(out) == "depth_exceeded", out
    assert w.fakes["deep"].calls("SendMessage") == []
    # B -> A: A is already in the chain
    status, out = w.a2a("planner", "loop", as_="support", ticket=t_b)
    assert status == 200 and _rpc_reason(out) == "delegation_cycle", out
    assert len(w.fakes["planner"].calls("SendMessage")) == 1


def test_a_ticket_with_another_agents_credential_is_401_audience_mismatch(world):
    w = world
    _, t_b, _, _ = _chain_to_b(w)
    res = w.resolve("ops", t_b)
    assert res == identity.Refusal(401, "ticket_audience_mismatch")
    # a user's own token with the ticket: a ticket is only ever its agent's
    h = [("Authorization", "Bearer " + w.tokens["alice"]), ("X-CC-Delegation", t_b)]
    assert w.r1.ident.resolve(h, "127.0.0.1") == identity.Refusal(401, "ticket_audience_mismatch")
    # and through the gateway: refused before anything is forwarded
    before = len(w.fakes["ops"].calls())
    status, out = w.a2a("ops", "x", as_="ops", ticket=t_b)
    assert status == 401 and out == {"error": "ticket_audience_mismatch"}
    assert len(w.fakes["ops"].calls()) == before


def test_a_ticket_after_its_task_ended_is_refused_within_5_s(world):
    w = world
    r2 = _replica(w.dsn)  # another replica: its own cache, told nothing directly
    try:
        _, t_b, _, task_b = _chain_to_b(w)
        assert isinstance(w.resolve("support", t_b), identity.Identity)
        assert isinstance(w.resolve("support", t_b, ident=r2.ident), identity.Identity)  # now cached on r2
        # A cancels its task at B: the tickets end before the cancel is sent
        status, out = w.a2a("support", rpc="CancelTask", as_="planner", ticket=w.ticket_of("planner"),
                            params={"id": task_b})
        assert status == 200 and "result" in out, out
        assert _rows(w.dsn, "SELECT ended_at IS NOT NULL FROM cc_a2a_tickets WHERE task_id = %s",
                     (task_b,)) == [(True,)]
        assert w.resolve("support", t_b) == identity.Refusal(401, "ticket_ended")  # this replica: at once
        started = time.monotonic()
        while isinstance(w.resolve("support", t_b, ident=r2.ident), identity.Identity):
            assert time.monotonic() - started < 5.5
            time.sleep(0.1)
        assert w.resolve("support", t_b, ident=r2.ident) == identity.Refusal(401, "ticket_ended")
    finally:
        r2.ta.close()
        r2.ident.close()
        r2.pool.close()


def test_a_terminal_state_and_an_ended_parent_end_the_ticket(world):
    w = world
    t_a, t_b, task_a, task_b = _chain_to_b(w)
    # B's ticket dies with A's task (the task above it): A's task completes
    w.fakes["planner"].tasks[next(iter(w.fakes["planner"].tasks))]["status"] = {"state": "TASK_STATE_COMPLETED"}
    status, out = w.a2a("planner", rpc="GetTask", params={"id": task_a})
    assert status == 200 and out["result"]["status"]["state"] == "TASK_STATE_COMPLETED", out
    assert w.resolve("planner", t_a) == identity.Refusal(401, "ticket_ended")
    assert w.resolve("support", t_b) == identity.Refusal(401, "ticket_ended")  # its parent task ended


def test_a_budget_stop_ends_the_ticket(env):
    fakes = {n: FakeA2A("working", name=n.title()).start() for n in ("planner", "support")}
    try:
        with scratch_dsn("cc_a2a_deleg_b") as dsn:
            w = World(dsn, fakes, cc_jwt=())
            try:
                _write(dsn, lambda c: a2s.update_agent(c, w.agents["planner"],
                                                       {"task_limits": {"max_messages": 2}}))
                w.r1.ta.invalidate()
                status, out = w.a2a("planner", "one")
                task = out["result"]["task"]["id"]
                t_a = w.ticket_of("planner")
                assert w.a2a("planner", "two", task=task)[0] == 200
                status, out = w.a2a("planner", "three", task=task)
                assert _rpc_reason(out) == "task_budget_exhausted", out
                assert w.resolve("planner", t_a) == identity.Refusal(401, "ticket_ended")
                assert _rows(dsn, "SELECT count(*) FROM cc_a2a_tickets WHERE task_id = %s AND ended_at IS NULL",
                             (task,)) == [(0,)]
            finally:
                w.close()
    finally:
        for f in fakes.values():
            f.stop()


# --- the epoch rule (carried item 1) ---------------------------------------------------------------------------

def test_an_unrelated_withdrawal_reaffirms_the_ticket(world):
    w = world
    _, t_b, _, _ = _chain_to_b(w)
    before = _rows(w.dsn, "SELECT epoch FROM cc_a2a_tickets WHERE ticket_hash = %s", (idp.ticket_hash(t_b),))[0][0]
    w.withdraw(lambda c: store.revoke_grant(c, "bob", w.open_ns))  # bumps the epoch, takes nothing from the chain
    res = w.resolve("support", t_b)
    assert isinstance(res, identity.Identity), res
    after = _rows(w.dsn, "SELECT epoch FROM cc_a2a_tickets WHERE ticket_hash = %s", (idp.ticket_hash(t_b),))[0][0]
    assert after > before and after == _write(w.dsn, ws.current_epoch)
    assert w.r1.delegation.rechecks >= 1


def test_a_grant_revoke_on_the_last_hop_refuses_the_next_request(world):
    w = world
    _, t_b, _, _ = _chain_to_b(w)
    assert isinstance(w.resolve("support", t_b), identity.Identity)
    w.withdraw(lambda c: store.revoke_grant(c, w.assets["planner"], w.assets["support"]))  # A loses B
    assert w.resolve("support", t_b) == identity.Refusal(401, "ticket_revoked")


def test_a_middle_hop_that_lost_access_refuses_the_chain(world):
    """alice still reads B and A still reads B, but alice no longer reads A: the hop alice -> A is gone, so B's
    ticket (chain [alice, A, B]) is refused although the last hop alone would pass."""
    w = world
    _, t_b, _, _ = _chain_to_b(w)
    w.withdraw(lambda c: store.revoke_grant(c, "alice", w.assets["planner"]))
    assert w.resolve("support", t_b) == identity.Refusal(401, "ticket_revoked")
    snap = w.r1.ta.policy.get().snapshot
    assert catalog.agent_decide(snap, w.r1.ta.principals(["alice", w.assets["planner"]], "viewer"), "ws_default",
                                {"asset": w.assets["support"], "status": "approved", "max_depth": 3})["allowed"]


def test_a_disabled_agent_and_a_quarantined_middle_agent_revoke(world):
    w = world
    _, t_b, _, _ = _chain_to_b(w)
    w.withdraw(lambda c: c.execute("UPDATE cc_a2a_agents SET status = 'quarantined' WHERE agent_id = %s",
                                   (w.agents["planner"],)) and ws.withdraw(c))
    assert w.resolve("support", t_b) == identity.Refusal(401, "ticket_revoked")
    # disabling B disables its principal: its own credential no longer works
    w.withdraw(lambda c: a2s.set_disabled(c, w.agents["support"], True, "alice"))
    assert w.resolve("support", t_b) == identity.Refusal(401, "principal_disabled")


# --- forged identity, the assertion, what the agent sees -------------------------------------------------------

def test_forged_cc_headers_and_metadata_are_stripped_and_the_chain_is_unchanged(world):
    w = world
    forged = {CC_EXTENSION: {"ticket": "cca2a_" + "A" * 43, "task": "a2at_" + "x" * 22, "depth": 0},
              "https://contextcompiler.dev/a2a/ext/other": {"chain": ["mallory"]}, "keep": 1}
    status, out = w.a2a("planner", "plan", metadata=forged,
                        headers={"X-CC-Chain": "mallory", "X-CC-Origin": "mallory", "X-CC-Delegation-Assertion": "x"})
    assert status == 200 and "result" in out, out
    meta = w.fakes["planner"].calls("SendMessage")[-1]["metadata"]
    assert set(meta) == {CC_EXTENSION, "keep"}
    t_a = meta[CC_EXTENSION]["ticket"]
    assert t_a != forged[CC_EXTENSION]["ticket"] and meta[CC_EXTENSION]["depth"] == 1
    assert list(w.resolve("planner", t_a).chain) == ["alice", w.assets["planner"]]
    headers = w.fakes["planner"].calls("SendMessage")[-1]["headers"]
    assert not [k for k in headers if k.startswith("x-cc-")]
    # forged identity headers with a ticket never add to the chain: a forwarded user token is refused (G13)
    res = w.resolve("planner", t_a, extra=[("X-CC-Chain", "mallory"), ("X-CC-Origin", "mallory")])
    assert list(res.chain) == ["alice", w.assets["planner"]]
    res = w.resolve("planner", t_a, extra=[("X-CC-User-Token", w.tokens["alice"])])
    assert res == identity.Refusal(403, "forwarded_identity_not_permitted")
    # two tickets: ambiguous
    two = [("Authorization", "Bearer " + w.tokens["planner"]), ("X-CC-Delegation", t_a), ("x-cc-delegation", t_a)]
    assert w.r1.ident.resolve(two, "127.0.0.1") == identity.Refusal(401, "ambiguous_delegation")
    assert identity.strip_cc_credentials({"X-CC-Delegation": t_a, "X-Other": "v " + t_a, "X-CC-Chain": "m",
                                          "Accept": "*/*"}) == {"Accept": "*/*"}


def test_the_assertion_verifies_against_the_jwks_with_pairwise_ids_and_no_username(world, monkeypatch):
    jwt = pytest.importorskip("jwt")
    import proxy_session as ps
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    w = world
    _, t_b, _, task_b = _chain_to_b(w)
    sent = w.fakes["support"].calls("SendMessage")[-1]["headers"]
    assertion = sent["x-cc-delegation-assertion"]
    assert "a2a/ext/delegation/v1" in sent.get("a2a-extensions", "")
    proxy = ps.load_proxy("cc_proxy_a2a_jwks_test")
    monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
    monkeypatch.setattr(proxy, "A2A_SIGNING", a2s.load_signing_key())
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    try:
        status, raw = s.get("/.well-known/cc-a2a-jwks.json")
        assert status == 200, raw
        jwks = json.loads(raw)
        monkeypatch.setattr(proxy, "A2A_SIGNING", a2s.SigningKey("a2a_signing_unavailable"))
        assert s.get("/.well-known/cc-a2a-jwks.json")[0] == 503
        monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
        assert s.get("/.well-known/cc-a2a-jwks.json")[0] == 404
    finally:
        s.close()
    (jwk,) = jwks["keys"]
    assert set(jwk) == {"alg", "crv", "kid", "kty", "use", "x"} and "d" not in jwk
    pub = Ed25519PublicKey.from_public_bytes(base64.urlsafe_b64decode(jwk["x"] + "=" * (-len(jwk["x"]) % 4)))
    header = jwt.get_unverified_header(assertion)
    assert header == {"alg": "EdDSA", "kid": jwk["kid"], "typ": "cc-a2a-delegation+jwt"}
    claims = jwt.decode(assertion, pub, algorithms=["EdDSA"], audience=w.agents["support"], issuer=ISSUER)
    assert claims["task"] == task_b and claims["exp"] - claims["iat"] <= 60
    assert claims["sub"].startswith("ccp_") and claims["act"]["sub"].startswith("ccp_")
    assert claims["sub"] == idp.pairwise(os.environ["CC_A2A_PAIRWISE_KEY"], w.agents["support"], "alice")
    text = json.dumps(claims)
    assert "alice" not in text and w.assets["planner"] not in text
    # the same assertion through the core's verifier
    v = idp.verify_assertion(assertion, [{"kid": jwk["kid"], "public": base64.b64encode(pub.public_bytes_raw()).decode()}],
                             iss=ISSUER, aud=w.agents["support"], now=int(time.time()))
    assert v.get("ok") is True and v["chain"][-1].startswith("ccp_")


def test_the_fake_agents_never_see_a_cc_token_or_the_callers_authorization(world):
    w = world
    _, t_b, _, _ = _chain_to_b(w)
    w.a2a("ops", "deeper", as_="support", ticket=t_b)
    for name, fake in w.fakes.items():
        for r in fake.requests:
            flat = json.dumps(r["headers"])
            assert "ccwt_" not in flat, name
            assert "cca2a_" not in flat, name  # the ticket travels only in the extension metadata
            auth = r["headers"].get("authorization")
            assert auth in (None, "Bearer " + UPSTREAM_SECRET), (name, auth)
            if name != "support":
                assert auth is None
            assert "x-cc-delegation" not in r["headers"]


# --- fail closed -----------------------------------------------------------------------------------------------

def test_unknown_expired_overlong_and_other_workspace_tickets_are_refused(world):
    w = world
    _, t_b, _, task_b = _chain_to_b(w)
    B = w.assets["support"]
    fresh = idp.ticket_new()["ticket"]
    assert w.resolve("support", fresh) == identity.Refusal(401, "ticket_unknown")
    assert w.resolve("support", "cca2a_short") == identity.Refusal(401, "ticket_malformed")
    # a chain longer than the contract allows (a row only a broken writer could make): never repaired, refused
    long = idp.ticket_new()

    def forge(c):
        c.execute("""INSERT INTO cc_a2a_tickets (ticket_hash, workspace_id, task_id, agent_id, chain, depth, audience,
                     epoch, recheck, expires_at) SELECT %s, workspace_id, task_id, agent_id, %s::jsonb, 8, %s, epoch,
                     recheck, expires_at FROM cc_a2a_tickets WHERE ticket_hash = %s""",
                  (long["hash"], json.dumps([f"u{i}" for i in range(8)] + [B]), B, idp.ticket_hash(t_b)))
    _write(w.dsn, forge)
    assert w.resolve("support", long["ticket"]) == identity.Refusal(401, "ticket_invalid")
    # another workspace's ticket is a missing row (looked up within the credential's workspace)
    other = idp.ticket_new()

    def elsewhere(c):
        a2s.create_task(c, workspace_id="ws_b", task_id="a2at_" + "b" * 22, agent_id=w.agents["support"],
                        origin_principal="alice", chain=["alice"], chain_digest="0" * 64, depth=1, limits=None,
                        open_limit=8)
        a2s.issue_ticket(c, workspace_id="ws_b", task_id="a2at_" + "b" * 22, chain=["alice", B], audience=B,
                         epoch=ws.current_epoch(c), recheck={"asset_id": B, "max_depth": 3, "callers": ["alice"]},
                         ticket=other["ticket"])
    _write(w.dsn, elsewhere)
    assert w.resolve("support", other["ticket"]) == identity.Refusal(401, "ticket_unknown")
    # expired (the task's deadline passed)
    _write(w.dsn, lambda c: c.execute("UPDATE cc_a2a_tickets SET expires_at = NOW() - interval '1 second' "
                                      "WHERE ticket_hash = %s", (idp.ticket_hash(t_b),)))
    w.r1.delegation.clear_cache()
    assert w.resolve("support", t_b) == identity.Refusal(401, "ticket_expired")


def test_an_unreachable_store_refuses_and_local_mode_refuses(world, monkeypatch):
    w = world
    _, t_b, _, _ = _chain_to_b(w)
    w.r1.delegation.clear_cache()

    def boom(*a, **k):
        raise OSError("down")
    monkeypatch.setattr(a2s, "find_ticket", boom)
    assert w.resolve("support", t_b) == identity.Refusal(503, "delegation_unavailable")
    monkeypatch.undo()
    w.r1.tokens.mode = "local"
    try:
        assert w.resolve("support", t_b) == identity.Refusal(403, "delegation_shared_only")
    finally:
        w.r1.tokens.mode = "shared"


@pytest.mark.parametrize("missing", ["pairwise", "signing"])
def test_a_cc_jwt_agent_is_never_forwarded_without_the_assertion(env, missing):
    fakes = {n: FakeA2A("working", name=n.title(), token=UPSTREAM_SECRET if n == "support" else None).start()
             for n in ("planner", "support")}
    kw = {"pairwise_key": None} if missing == "pairwise" else {"signing": a2s.SigningKey("a2a_signing_unavailable")}
    try:
        with scratch_dsn("cc_a2a_deleg_c") as dsn:
            w = World(dsn, fakes, gateway_kw=kw)
            try:
                status, out = w.a2a("support", "x")
                assert status == 200 and _rpc_reason(out) == "delegation_unavailable", out
                assert fakes["support"].calls("SendMessage") == []
                assert w.a2a("planner", "x")[0] == 200  # a `none` agent is unaffected
                assert len(fakes["planner"].calls("SendMessage")) == 1
            finally:
                w.close()
    finally:
        for f in fakes.values():
            f.stop()


def test_a_cc_header_that_cannot_be_sent_refuses_the_upstream_call(env):
    up = gw.Upstream({"card_url": "http://127.0.0.1:9/.well-known/agent-card.json", "endpoint": "http://127.0.0.1:9/a2a"})
    with pytest.raises(gw.UpstreamUnavailable):
        up.rpc(b"{}", extra={"X-CC-Delegation-Assertion": "bad\nvalue"}, deadline=time.monotonic() + 1)


def test_a_missing_pairwise_key_fails_closed_in_shared_mode(monkeypatch):
    monkeypatch.delenv("CC_A2A_PAIRWISE_KEY", raising=False)
    with pytest.raises(a2s.A2aConfigError):
        a2s.pairwise_key(True)
    assert a2s.load_signing_key({"CC_A2A_ISSUER": ISSUER}).ready is False
    assert a2s.load_signing_key({"CC_A2A_SIGNING_KEY": "env:CC_A2A_KEY_NOPE", "CC_A2A_ISSUER": ISSUER}).ready is False


# --- agent principals (AG5) and the runtime bundle (AG34) -------------------------------------------------------

def test_agent_principals_get_client_credentials_and_follow_the_agent(world):
    w = world
    B = w.assets["support"]
    facts = _write(w.dsn, lambda c: ws.principal_facts(c, B))
    assert facts["kind"] == "agent" and facts["status"] == "active"
    assert [m["workspace"] for m in facts["memberships"]] == ["ws_default"]
    res = w.r1.ident.resolve([("Authorization", "Bearer " + w.tokens["support"])], "127.0.0.1")
    assert list(res.chain) == [B] and res.principal["kind"] == "agent"
    with pytest.raises(a2s.A2aStoreError):  # a workspace that does not bind the agent's catalog
        _write(w.dsn, lambda c: a2s.enable_agent_principal(c, w.agents["support"], ["ws_b"], "alice"))
    _write(w.dsn, lambda c: a2s.delete_agent(c, w.agents["deep"]))
    D = w.assets["deep"]
    assert _rows(w.dsn, "SELECT status FROM cc_principals WHERE principal_id = %s", (D,)) == [("disabled",)]
    assert _rows(w.dsn, "SELECT count(*) FROM cc_service_credentials WHERE principal_id = %s AND revoked_at IS NULL",
                 (D,)) == [(0,)]


def test_the_runtime_bundle_endpoint_accepts_the_ticket(world, monkeypatch):
    pytest.importorskip("fastapi")
    from context_compiler import embedded_core, runtime_api
    from context_compiler.dashboard import server
    from _dash import remote_client
    w = world
    _, t_b, _, _ = _chain_to_b(w)
    seed = runtime_api.new_seed()
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    monkeypatch.setenv("CC_RUNTIME_ISSUER", "inst_test")
    monkeypatch.setenv("CC_RUNTIME_KEY_MAIN", seed)
    monkeypatch.setenv("CC_RUNTIME_SIGNING_KEY", "env:CC_RUNTIME_KEY_MAIN")
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    from context_compiler import runtime_store as rs
    _write(w.dsn, lambda c: rs.set_runtime(c, "ws_default", {"placement": "proxy_or_embedded"}, "setup"))
    app = _dashboard_app(w.dsn)
    c = remote_client(app)
    try:
        h = {"Authorization": "Bearer " + w.tokens["support"], "X-CC-Delegation": t_b}
        r = c.get("/api/runtime/policy", headers=h)
        assert r.status_code == 200, r.text
        keys = c.get("/api/runtime/keys").json()
        out = embedded_core.runtime_verify(token=r.json()["bundle"],
                                           keys=[{"kid": k["kid"], "public": k["public"]} for k in keys["keys"]],
                                           expect={"kind": "bundle", "iss": keys["iss"],
                                                   "aud": [catalog.token_parse(w.tokens["support"])],
                                                   "now_server": int(time.time())})
        assert out.get("ok") is True, out
        assert out["payload"]["chain"] == ["alice", w.assets["planner"], w.assets["support"]]
        # another agent's credential with the ticket, and the ticket on another route
        r = c.get("/api/runtime/policy", headers={"Authorization": "Bearer " + w.tokens["ops"], "X-CC-Delegation": t_b})
        assert r.status_code == 401 and r.json() == {"error": "ticket_audience_mismatch"}
        r = c.get("/api/runtime/epoch", headers=h)
        assert r.status_code == 403 and r.json() == {"error": "delegation_not_permitted"}
    finally:
        identity.close_auth_events()
        res = app.state.runtime_resolver()
        if res is not None:
            res.close()


def test_status_counts_tickets(world):
    w = world
    _chain_to_b(w)
    st = w.gateway.status()
    assert st["tickets_issued"] >= 2 and st["assertions"] >= 1
    assert w.r1.ident.status()["outcomes"].get("delegation_allowed", 0) >= 1
    assert not any("cca2a_" in json.dumps(v) for v in (st, w.r1.ident.status()))


# --- fix round 1: the exact lineage (I2) and the delegated bundle's bound (I1) -----------------------------------

def test_a_ticket_lives_on_its_own_lineage_not_its_tasks_first_ticket(world):
    """Two parent tasks P1, P2 at A (same chain). A creates Q at B under P1's ticket (q1), then continues Q under P2's
    ticket (q2). B creates R at C under q2 and R1 at C under q1. Cancelling P2 kills q2 and R (whose lineage holds
    P2's ticket) and nothing of P1's line; cancelling P1 then kills q1 and R1."""
    w = world
    _, out = w.a2a("planner", "p1")
    p1_task, t_p1 = out["result"]["task"]["id"], w.ticket_of("planner")
    _, out = w.a2a("planner", "p2")
    p2_task, t_p2 = out["result"]["task"]["id"], w.ticket_of("planner")
    status, out = w.a2a("support", "q", as_="planner", ticket=t_p1)
    assert status == 200 and "result" in out, out
    q_task, q1 = out["result"]["task"]["id"], w.ticket_of("support")
    status, out = w.a2a("support", "q again", as_="planner", ticket=t_p2, task=q_task)
    assert status == 200 and "result" in out, out
    q2 = w.ticket_of("support")
    assert q2 != q1
    assert _rows(w.dsn, "SELECT recheck->'lineage' FROM cc_a2a_tickets WHERE ticket_hash = %s",
                 (idp.ticket_hash(q2),)) == [([idp.ticket_hash(t_p2)],)]
    assert w.a2a("ops", "r", as_="support", ticket=q2)[0] == 200
    r = w.ticket_of("ops")
    assert w.a2a("ops", "r1", as_="support", ticket=q1)[0] == 200
    r1 = w.ticket_of("ops")
    assert _rows(w.dsn, "SELECT recheck->'lineage' FROM cc_a2a_tickets WHERE ticket_hash = %s",
                 (idp.ticket_hash(r),)) == [([idp.ticket_hash(t_p2), idp.ticket_hash(q2)],)]
    # cancel P2: its line dies, P1's lives
    status, _ = w.a2a("planner", rpc="CancelTask", params={"id": p2_task})
    assert status == 200
    w.r1.delegation.clear_cache()
    assert w.resolve("support", q2) == identity.Refusal(401, "ticket_ended")
    assert w.resolve("ops", r) == identity.Refusal(401, "ticket_ended")
    assert isinstance(w.resolve("support", q1), identity.Identity)
    assert isinstance(w.resolve("ops", r1), identity.Identity)
    # cancel P1: now its line dies too
    assert w.a2a("planner", rpc="CancelTask", params={"id": p1_task})[0] == 200
    assert w.resolve("support", q1) == identity.Refusal(401, "ticket_ended")
    assert w.resolve("ops", r1) == identity.Refusal(401, "ticket_ended")  # forget_task dropped it at once (M2)


def test_a_lineage_ticket_that_is_gone_ends_the_ticket(world):
    w = world
    t_a, t_b, _, _ = _chain_to_b(w)
    _write(w.dsn, lambda c: c.execute("DELETE FROM cc_a2a_tickets WHERE ticket_hash = %s", (idp.ticket_hash(t_a),)))
    w.r1.delegation.clear_cache()
    assert w.resolve("support", t_b) == identity.Refusal(401, "ticket_ended")


def test_federation_install_lineage_survives_host_tickets_and_local_delegation(world):
    w=world
    _,_,_,task_b=_chain_to_b(w)
    asset=w.assets["support"]
    lineage={"chain_id":str(uuid.uuid4()),"visited":["install_origin","install_local"]}
    ticket=_write(w.dsn,lambda c:a2s.issue_ticket(c,workspace_id="ws_default",task_id=task_b,
        chain=["alice",w.assets["planner"],asset],audience=asset,epoch=ws.current_epoch(c),
        recheck={"asset_id":asset,"max_depth":3,"callers":["alice",w.assets["planner"]]},federation=lineage))
    resolved=w.resolve("support",ticket)
    assert resolved.delegation["federation"]==lineage
    assert w.a2a("ops","local follow-up",as_="support",ticket=ticket)[0]==200
    child=w.ticket_of("ops")
    found=_write(w.dsn,lambda c:a2s.find_ticket(c,child))
    assert found["federation"]==lineage


def test_issue_refuses_a_malformed_lineage(world):
    w = world
    B = w.assets["support"]
    _, _, _, task_b = _chain_to_b(w)
    base = {"asset_id": B, "max_depth": 3, "callers": ["alice", w.assets["planner"]]}
    for lineage in ([], ["x"], ["a" * 64, "a" * 64], ["a" * 64, "b" * 64]):
        with pytest.raises(a2s.A2aStoreError):
            _write(w.dsn, lambda c, l=lineage: a2s.issue_ticket(
                c, workspace_id="ws_default", task_id=task_b, chain=["alice", w.assets["planner"], B], audience=B,
                epoch=ws.current_epoch(c), recheck={**base, "lineage": l}))


def test_an_ended_task_refuses_the_next_delegated_bundle_and_the_bundle_ends_by_the_ticket(world, monkeypatch):
    pytest.importorskip("fastapi")
    from context_compiler import embedded_core, runtime_api
    from context_compiler import runtime_store as rs
    from context_compiler.dashboard import server
    from _dash import remote_client
    w = world
    _, t_b, _, task_b = _chain_to_b(w)
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    monkeypatch.setenv("CC_RUNTIME_ISSUER", "inst_test")
    monkeypatch.setenv("CC_RUNTIME_KEY_MAIN", runtime_api.new_seed())
    monkeypatch.setenv("CC_RUNTIME_SIGNING_KEY", "env:CC_RUNTIME_KEY_MAIN")
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    _write(w.dsn, lambda c: rs.set_runtime(c, "ws_default", {"placement": "proxy_or_embedded",
                                                            "bundle_ttl_s": 300}, "setup"))
    app = _dashboard_app(w.dsn)
    c = remote_client(app)
    h = {"Authorization": "Bearer " + w.tokens["support"], "X-CC-Delegation": t_b}
    try:
        keys = c.get("/api/runtime/keys").json()

        def payload(r):
            out = embedded_core.runtime_verify(
                token=r.json()["bundle"], keys=[{"kid": k["kid"], "public": k["public"]} for k in keys["keys"]],
                expect={"kind": "bundle", "iss": keys["iss"], "aud": [catalog.token_parse(w.tokens["support"])],
                        "now_server": int(time.time())})
            assert out.get("ok") is True, out
            return out["payload"]
        p = payload(c.get("/api/runtime/policy", headers=h))
        expires = _rows(w.dsn, "SELECT EXTRACT(EPOCH FROM expires_at)::bigint FROM cc_a2a_tickets "
                               "WHERE ticket_hash = %s", (idp.ticket_hash(t_b),))[0][0]
        assert p["ttl_s"] <= 5 and p["iat"] + p["ttl_s"] <= expires
        # a ticket about to expire: the bundle ends with it
        _write(w.dsn, lambda c: c.execute("UPDATE cc_a2a_tickets SET expires_at = NOW() + interval '2 seconds' "
                                          "WHERE ticket_hash = %s", (idp.ticket_hash(t_b),)))
        w.r1.delegation.clear_cache()
        p = payload(c.get("/api/runtime/policy", headers=h))
        expires = _rows(w.dsn, "SELECT EXTRACT(EPOCH FROM expires_at)::bigint FROM cc_a2a_tickets "
                               "WHERE ticket_hash = %s", (idp.ticket_hash(t_b),))[0][0]
        assert p["iat"] + p["ttl_s"] <= expires
        # the task ends: the next embedded fetch under the ticket is refused
        assert w.a2a("support", rpc="CancelTask", as_="planner", ticket=w.ticket_of("planner"),
                     params={"id": task_b})[0] == 200
        r = c.get("/api/runtime/policy", headers=h)
        assert r.status_code == 401 and r.json() == {"error": "ticket_ended"}
    finally:
        identity.close_auth_events()
        res = app.state.runtime_resolver()
        if res is not None:
            res.close()


def test_packages_and_the_delegation_check_use_valid_roles_on_the_real_tool_access(world):
    """Final review I3(a): the package check (`_one_package` with `principals([asset], "viewer")`) and the delegation
    check (`_delegates`) through a real ToolAccess and facts cache, so an invalid role (no `role_ceiling`) cannot pass
    the way it did behind a fake: B (support) reads the finance tools and gets the package, C (ops) does not."""
    ta = world.r1.ta

    class Gov:
        def import_package(self, text, recipient, annotate=None):
            return {"verdict": "allow", "items": [{"content": "ok"}]}

    host = SimpleNamespace(_access=ta, _handoff=lambda project: Gov())
    req = SimpleNamespace(workspace="ws_default")

    def one(name, project):
        asset = world.assets[name]
        target = ta.principals([asset], "viewer")
        return gw.Gateway._one_package(host, req, json.dumps({"project": project}), 0, asset, target, "t1")

    granted = one("support", world.fin_ns)
    assert granted["verdict"] == "allow" and granted["items"] == [{"content": "ok"}], granted
    refused = one("ops", world.fin_ns)
    assert refused["verdict"] == "block" and refused["reason"] == "namespace_not_granted", refused
    # an unknown role has no ceiling: the same granted read is refused (the bug the fake hid)
    bad = gw.Gateway._one_package(host, req, json.dumps({"project": world.fin_ns}), 0, world.assets["support"],
                                  ta.principals([world.assets["support"]], "user"), "t1")
    assert bad["reason"] == "namespace_not_granted", bad
    for name in ("support", "ops"):
        row = {"delegation": True, "asset_id": world.assets[name]}
        assert gw.Gateway._delegates(host, SimpleNamespace(workspace="ws_default", row=row)) is True
