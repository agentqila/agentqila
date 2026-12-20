"""C3 R4 Task 9: the proxy's A2A gateway routes (AG1) over fake agents (tests/fake_a2a.py), with the gateway started
the way the proxy starts it (`_start_a2a_gateway`: the policy from ToolAccess, the store, the window book, the
HandoffGovernance per source namespace, the workspace settings, the signing / pairwise keys, the push relay).

`POST /a2a/<ws>/<agent>` authenticates exactly as /mcp does (AG4) and never forwards the CC credential; the card
endpoint answers the approved card republished and signed; `/a2a-push/<config id>` reaches the relay. Fault
injection: each fault refuses with its fixed code and forwards nothing. Two in-process proxies (two replicas) on one
database. Local mode answers 404, adds no `x-cc-run-id`, and sends LLM traffic byte-identical to the proxy before
this task. Scratch Postgres databases only."""
from __future__ import annotations

import base64
import contextlib
import http.client
import io
import json
import os
import secrets
import socket
import subprocess
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

import proxy_session as ps
from _scratch_pg import POSTGRES_DSN, scratch_dsn
from context_compiler import a2a_gateway as gw, a2a_store as a2s, catalog, catalog_store as store, identity, idp
from context_compiler import mcp_gateway, scale, tool_access, workspace_store as ws
from context_compiler.trace import TraceWriter

from fake_a2a import FakeA2A

BASELINE_COMMIT = "726268ae"  # demo/cc_proxy.py before the A2A routes (the Task 9 base)
UPSTREAM_SECRET = "upstream-cred-77a1"
LOCKED_SECRET = "locked-cred-5521"
ISSUER = "https://cc.example.test"
KEYS = {"anthropic": "sk-ant-provider-key-0001", "openai": "sk-openai-provider-key-0001"}
H = {"A2A-Version": "1.0", "Content-Type": "application/json"}
MARK = "ZQXA2APROXYMARKQZ"  # in message text: never in a refusal, a record, a status or a log
NAMES = ("support", "jwt", "locked")


def _seed() -> str:
    while True:
        raw = os.urandom(32)
        if len(set(raw)) >= 16:
            return base64.b64encode(raw).decode()


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_a2a_gateway_test")


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("CC_A2A_ALLOW_LOOPBACK_HTTP", "1")
    for k in ("CC_A2A_ALLOWED_HOSTS", "CC_A2A_PUBLIC_URL", "CC_A2A_PUSH_ALLOWED_HOSTS", "CC_A2A_ALLOWED_ORIGINS",
              "CC_A2A_FILE_URL_HOSTS", "CC_ENCRYPTION_KEY", "CC_A2A_SECRETS_DIR"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CC_A2A_SECRET_SUPPORT", UPSTREAM_SECRET)
    monkeypatch.setenv("CC_A2A_SECRET_LOCKED", LOCKED_SECRET)
    monkeypatch.setenv("CC_A2A_KEY_MAIN", _seed())
    monkeypatch.setenv("CC_A2A_SIGNING_KEY", "env:CC_A2A_KEY_MAIN")
    monkeypatch.setenv("CC_A2A_ISSUER", ISSUER)
    monkeypatch.setenv("CC_A2A_PAIRWISE_KEY", base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setenv("CC_SINGLE_USE_KEY", "ab" * 32)
    key = tmp_path / "handoff.key"  # never ~/.context-compiler
    key.write_text("cd" * 32, encoding="ascii")
    monkeypatch.setenv("CC_HANDOFF_KEY_PATH", str(key))
    return tmp_path


def _write(dsn, fn):
    import psycopg
    with psycopg.connect(dsn) as c:
        out = fn(c)
        c.commit()
    return out


class DownablePool:
    """A pool whose `down` makes every connection fail (the database unreachable)."""

    def __init__(self, pool):
        self._pool, self.down, self.conninfo = pool, False, pool.conninfo

    @contextlib.contextmanager
    def connection(self, timeout=None):
        import psycopg
        if self.down:
            raise psycopg.OperationalError("down")
        with self._pool.connection(timeout=timeout) as conn:
            yield conn


class DbSink(ps.Sink):
    def __init__(self, pool):
        super().__init__()
        self._pool = pool


class StubHub:
    """A snapshot hub whose listener is unhealthy and whose last version pull is `age` seconds old."""

    def __init__(self, age):
        self.age = age

    def register(self, kind, fn):
        pass

    def healthy(self):
        return False

    def confirm_age(self):
        return self.age


class Replica:
    """One proxy replica's identity side and gateway: [DelegationResolver, WorkspaceTokenResolver] with its listener,
    ToolAccess (on `tpool`, downable) and the A2A gateway as the proxy starts it (its store on `gpool`, downable)."""

    def __init__(self, proxy, dsn, *, hub=None, **gw_kw):
        from psycopg_pool import ConnectionPool
        self.pool = ConnectionPool(dsn, min_size=1, max_size=8, open=True)
        self.ipool, self.tpool, self.gpool = DownablePool(self.pool), DownablePool(self.pool), DownablePool(self.pool)
        self.tokens = identity.WorkspaceTokenResolver(self.ipool, mode="shared", dsn=dsn)
        assert self.tokens.listener.wait_healthy(10)
        self.ident = identity.Identifier([identity.DelegationResolver(self.tokens), self.tokens], self.pool)
        self.ta = tool_access.ToolAccess(self.tpool, self.tokens.listener, mode="shared", hub=hub)
        self.gateway = proxy._start_a2a_gateway(self.ta, self.ident, "shared", DbSink(self.gpool), **gw_kw)
        assert self.gateway is not None, proxy._A2A_START_ERROR
        self.gateway.set_windows(scale.window_book())

    def close(self):
        if self.gateway is not None:
            self.gateway.close()
        self.ta.close()
        self.ident.close()
        self.pool.close()


class World:
    """alice (granted support, jwt and locked), mallory (no grant); three registered, approved agents: support (the
    upstream credential CC_A2A_SECRET_SUPPORT), jwt (`forward_identity: cc_jwt`), locked (its credential
    CC_A2A_SECRET_LOCKED). support is enabled as a caller (AG5: an agent principal with an sp_access token)."""

    def __init__(self, proxy, dsn, fakes):
        from context_compiler import oauth_api
        self.proxy, self.dsn, self.fakes, self.oauth = proxy, dsn, fakes, oauth_api

        def build(c):
            from context_compiler.metrics.postgres import SCHEMA_SQL
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "viewer", True), ("mallory", "viewer", True)])
            c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_b', 'org_default', 'B')")
            c.commit()
            ns = store.create_namespace(c, catalog.CAT_DEFAULT, "Agents", "alice")
            assets = {n: store.add_asset(c, ns, "agent", n, "", "alice") for n in fakes}
            c.commit()
            return ns, assets
        self.ns, self.assets = _write(dsn, build)

        def register(c):
            refs = {"support": "env:CC_A2A_SECRET_SUPPORT", "locked": "env:CC_A2A_SECRET_LOCKED"}
            return {n: a2s.create_agent(c, self.assets[n], f.card_url, credential_ref=refs.get(n),
                                        forward_identity="cc_jwt" if n == "jwt" else "none",
                                        caller_rpm=100_000, actor="alice")
                    for n, f in fakes.items()}
        self.agents = _write(dsn, register)

        def grant(c):
            for a in self.assets.values():
                store.set_grant(c, "alice", a, "read", "alice")
            return {"alice": ws.create_token(c, "ws_default", "alice", "t", 30, None, actor="alice")["token"],
                    "mallory": ws.create_token(c, "ws_default", "mallory", "t", 30, None, actor="mallory")["token"]}
        self.tokens = _write(dsn, grant)
        self.r1 = Replica(proxy, dsn)
        for n in fakes:
            self.approve(n)
        self.creds = {"support": _write(dsn, lambda c: a2s.enable_agent_principal(
            c, self.agents["support"], ["ws_default"], "alice"))}
        self.tokens["support"] = self.client_token("support")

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

    def approve(self, name, gateway=None):
        probe = (gateway or self.r1.gateway).prober.get(self.row(name))
        _write(self.dsn, lambda c: a2s.approve(c, self.agents[name], probe.digest, "alice"))

    def decisions(self):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            cur = c.execute("SELECT * FROM cc_tool_access_decisions ORDER BY created_at")
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def close(self):
        self.r1.close()


@pytest.fixture
def fakes():
    fs = {n: FakeA2A("echo", name=n.title(), token=UPSTREAM_SECRET if n == "support" else
                     LOCKED_SECRET if n == "locked" else None).start() for n in NAMES}
    yield fs
    for f in fs.values():
        f.stop()


@pytest.fixture
def world(proxy, env, fakes):
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    with scratch_dsn("cc_pxa2a") as dsn:
        w = World(proxy, dsn, fakes)
        try:
            yield w
        finally:
            w.close()


def _session(proxy, monkeypatch, replica, sink_pool):
    monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
    monkeypatch.setattr(proxy, "PROVIDER_KEYS", dict(KEYS))
    monkeypatch.setattr(proxy, "_ATTR_OUTCOMES", {})
    s = ps.start(proxy, monkeypatch, TraceWriter(DbSink(sink_pool)), identity=replica.ident,
                 tool_access=replica.ta)
    monkeypatch.setattr(proxy, "A2A_GATEWAY", replica.gateway)
    return s


@pytest.fixture
def shared(proxy, world, monkeypatch):
    s = _session(proxy, monkeypatch, world.r1, world.r1.pool)
    for f in world.fakes.values():
        f.requests.clear()
    yield s, world
    s.close()


# ── a client ─────────────────────────────────────────────────────────────────────────────────────────────────────

def _req(s, verb, path, body=None, headers=None, timeout=30):
    c = http.client.HTTPConnection(*s.addr, timeout=timeout)
    try:
        raw = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        c.request(verb, path, body=raw, headers={**H, **(headers or {})})
        r = c.getresponse()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
    finally:
        c.close()


def _auth(w, who="alice"):
    return {"Authorization": f"Bearer {w.tokens[who]}"}


def _path(agent="support", workspace="ws_default"):
    return f"/a2a/{workspace}/{agent}"


def _msg(text, task=None):
    m = {"messageId": "m-" + secrets.token_hex(4), "role": "ROLE_USER", "parts": [{"text": text}]}
    if task:
        m["taskId"] = task
    return m


def _rpc(s, w, method, params, *, agent="support", who="alice", headers=None):
    status, h, data = _req(s, "POST", _path(agent), {"jsonrpc": "2.0", "id": 7, "method": method, "params": params},
                           {**_auth(w, who), **(headers or {})})
    if h.get("content-type", "").startswith("text/event-stream"):
        return status, [json.loads(e[1]) for e in mcp_gateway.sse_events(io.BytesIO(data).readline)], h
    return status, (json.loads(data) if data else None), h


def test_federation_proxy_keeps_capability_origin_auth_and_local_mode_boundaries(shared,proxy,monkeypatch):
    s,w=shared
    called=[]
    def send(*args):
        called.append(args)
        return {"routed":True}
    monkeypatch.setattr(proxy,"FEDERATION",SimpleNamespace(send=send,receive=lambda *args:{"received":True}))
    path="/federation-send/ws_default/"+str(uuid.uuid4())+"/asset_remote"
    assert _req(s,"POST",path,{})[0]==401
    assert _req(s,"POST",path,{}, {**_auth(w),"Origin":"https://unlisted.invalid"})[0]==403
    assert not called
    assert _req(s,"POST",path,{"chain":["mallory"]},_auth(w))[0]==200
    assert called[0][3]["chain"]==["alice"]
    with monkeypatch.context() as change:
        change.setattr(proxy._capabilities,"check_gateway",lambda *args:{"capability":"gateway:a2a"})
        assert _req(s,"POST",path,{},_auth(w))[0]==403
    with monkeypatch.context() as change:
        change.setattr(proxy,"INSTALL_MODE","local")
        assert _req(s,"POST",path,{},_auth(w))[0]==404
    assert _req(s,"GET",path,headers=_auth(w))[0]==405
    assert len(called)==1


def _send(s, w, text="hello", **kw):
    return _rpc(s, w, "SendMessage", {"message": _msg(text, kw.pop("task", None))}, **kw)


def _reason(answer):
    return ((answer or {}).get("error") or {}).get("data", [{}])[0].get("reason")


def _posts(fake, rpc=None):
    return [r for r in fake.requests if r["http"] == "POST" and (rpc is None or r.get("rpc") == rpc)]


def _refusal(resp):
    status, _, data = resp
    return status, json.loads(data)


# ── forwarding: the CC credential never upstream ─────────────────────────────────────────────────────────────────

def test_send_message_is_forwarded_and_the_cc_credential_never_reaches_the_agent(shared):
    s, w = shared
    fake = w.fakes["support"]
    status, out, h = _send(s, w, "hello there", headers={"X-CC-Delegation-Assertion": "forged", "X-Other": "kept"})
    assert status == 200, out
    task = out["result"]["task"]
    assert task["id"].startswith("a2at_") and task["artifacts"][0]["parts"][0]["text"] == "echo: hello there"
    (sent,) = _posts(fake, "SendMessage")
    assert sent["headers"].get("authorization") == f"Bearer {UPSTREAM_SECRET}"
    for r in fake.requests:
        assert not any("ccwt_" in v or "sp_" in v.split(" ")[-1][:3] for v in r["headers"].values()), r["headers"]
        assert "x-cc-delegation-assertion" not in r["headers"] and "x-other" not in r["headers"]
    # GetTask round trip with the gateway's id; ListTasks from the caller's rows
    status, out, _ = _rpc(s, w, "GetTask", {"id": task["id"]})
    assert status == 200 and out["result"]["id"] == task["id"]
    status, out, _ = _rpc(s, w, "ListTasks", {})
    assert status == 200 and [t["id"] for t in out["result"]["tasks"]] == [task["id"]]
    assert s.settle(3)


def test_a_refused_caller_is_answered_with_its_fixed_code_and_recorded_without_content(shared):
    s, w = shared
    status, out, _ = _send(s, w, MARK + " from mallory", who="mallory")
    assert status == 200 and out["error"]["code"] == -32000 and _reason(out) == "no_grant"
    assert _posts(w.fakes["support"]) == []
    end = time.monotonic() + 5
    rows = []
    while time.monotonic() < end and not rows:
        rows = [r for r in w.decisions() if r["principal_id"] == "mallory" and r["phase"] == "a2a_call"]
        time.sleep(0.05)
    assert rows and rows[0]["reason"] == "no_grant" and rows[0]["tool"] == "a2a__" + w.agents["support"]
    assert MARK not in json.dumps([{k: str(v) for k, v in r.items()} for r in w.decisions()])


# ── authentication and route statuses (AG4) ──────────────────────────────────────────────────────────────────────

def test_authentication_statuses_and_nothing_is_forwarded(shared, monkeypatch):
    s, w = shared
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ListTasks", "params": {}}
    assert _refusal(_req(s, "POST", _path(), ping)) == (401, {"error": "credential_required"})
    assert _refusal(_req(s, "POST", _path(), ping, {"Authorization": "Bearer sk-ant-not-cc"})) == \
        (401, {"error": "credential_required"})
    bad = "ccwt_0123456789abcdef_" + "x" * 43
    status, err = _refusal(_req(s, "POST", _path(), ping, {"Authorization": f"Bearer {bad}"}))
    assert status == 401 and err["error"] in ("invalid_credential", "unknown_credential")
    assert _refusal(_req(s, "GET", _path() + "/.well-known/agent-card.json", None, {"X-Other": bad})) == \
        (401, {"error": "invalid_credential"})
    # the path's workspace must be the credential's
    for verb, p in (("POST", _path(workspace="ws_b")), ("GET", _path(workspace="ws_b") +
                                                         "/.well-known/agent-card.json")):
        assert _refusal(_req(s, verb, p, ping if verb == "POST" else None, _auth(w))) == \
            (403, {"error": "workspace_mismatch"}), (verb, p)
    # Origin (AG4): none passes, an unlisted one is 403, a listed one passes
    assert _refusal(_req(s, "POST", _path(), ping, {**_auth(w), "Origin": "https://evil.example"})) == \
        (403, {"error": "origin_not_allowed"})
    monkeypatch.setenv("CC_A2A_ALLOWED_ORIGINS", "https://app.example")
    assert _req(s, "POST", _path(), ping, {**_auth(w), "Origin": "https://app.example"})[0] == 200
    # unknown agent and bad paths: 404 unknown_agent
    assert _refusal(_req(s, "POST", _path("nobody"), ping, _auth(w))) == (404, {"error": "unknown_agent"})
    for p in ("/a2a", "/a2a/", "/a2a/ws_default", "/a2a/ws_default/support/extra", "/a2a/ws_default/sup%70ort"):
        assert _refusal(_req(s, "POST", p, ping, _auth(w))) == (404, {"error": "unknown_agent"}), p
    # other verbs: 405 with Allow
    for verb, p, allow in (("GET", _path(), "POST"), ("DELETE", _path(), "POST"),
                           ("POST", _path() + "/.well-known/agent-card.json", "GET"),
                           ("DELETE", _path() + "/.well-known/agent-card.json", "GET")):
        status, h, _ = _req(s, verb, p, ping if verb == "POST" else None, _auth(w))
        assert (status, h.get("allow")) == (405, allow), (verb, p)
    status, h, _ = _req(s, "GET", "/a2a-push/a2ap_" + "A" * 22)
    assert (status, h.get("allow")) == (405, "POST")
    assert all(_posts(f) == [] for f in w.fakes.values())
    assert s.proxy._attribution_status()["outcomes"].get("credential_required", 0) >= 2


def test_a_body_over_4_mib_is_413_before_it_is_read_and_a_push_body_over_1_mib_too(shared):
    s, w = shared
    for path, limit in ((_path(), gw.MAX_CLIENT_BODY), ("/a2a-push/a2ap_" + "A" * 22, 1024 * 1024)):
        sock = socket.create_connection(s.addr, timeout=10)
        try:
            sock.sendall((f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                          f"Authorization: Bearer {w.tokens['alice']}\r\n"
                          f"Content-Length: {limit + 1}\r\n\r\n").encode() + b"{")
            r = http.client.HTTPResponse(sock)
            r.begin()
            assert r.status == 413 and json.loads(r.read()) == {"error": "body_too_large"}, path
        finally:
            sock.close()
    assert all(f.requests == [] for f in w.fakes.values())


def test_a_post_without_a_credential_is_401_before_its_body_is_read(shared):
    """Final review M1: a /a2a POST with no CC credential is refused before the body is read (it is never sent here:
    the answer arrives while the client still owes 1 MiB), with Connection: close; the push route still reads."""
    s, w = shared
    sock = socket.create_connection(s.addr, timeout=10)
    try:
        sock.sendall((f"POST {_path()} HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                      f"Content-Length: {1024 * 1024}\r\n\r\n").encode() + b"{")
        r = http.client.HTTPResponse(sock)
        r.begin()
        assert r.status == 401 and json.loads(r.read()) == {"error": "credential_required"}
        assert (r.getheader("Connection") or "").lower() == "close"
    finally:
        sock.close()
    assert all(f.requests == [] for f in w.fakes.values())


def test_gateway_busy_is_503(shared):
    s, w = shared
    slots = threading.BoundedSemaphore(1)
    w.r1.gateway._slots = slots
    assert slots.acquire(blocking=False)
    try:
        assert _refusal(_req(s, "POST", _path(), {"jsonrpc": "2.0", "id": 1, "method": "ListTasks", "params": {}},
                             _auth(w))) == (503, {"error": "gateway_busy"})
    finally:
        slots.release()
    assert _send(s, w)[0] == 200


# ── fault injection: each refuses with its fixed code and forwards nothing ───────────────────────────────────────

def test_a_policy_that_cannot_be_had_refuses_every_a2a_request(shared):
    s, w = shared
    assert _send(s, w, "warm")[0] == 200
    w.fakes["support"].requests.clear()
    w.r1.tpool.down = True
    w.r1.ta.invalidate()
    try:
        assert _refusal(_req(s, "POST", _path(), {"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                                                  "params": {"message": _msg(MARK)}}, _auth(w))) == \
            (503, {"error": "a2a_policy_unavailable"})
        assert _refusal(_req(s, "GET", _path() + "/.well-known/agent-card.json", None, _auth(w))) == \
            (503, {"error": "a2a_policy_unavailable"})
    finally:
        w.r1.tpool.down = False
    assert w.fakes["support"].requests == []


def test_shared_mode_without_a_gateway_fails_closed(shared, proxy, monkeypatch):
    s, w = shared
    monkeypatch.setattr(proxy, "A2A_GATEWAY", None)
    assert _refusal(_req(s, "POST", _path(), {"jsonrpc": "2.0", "id": 1, "method": "ListTasks", "params": {}},
                         _auth(w))) == (503, {"error": "a2a_policy_unavailable"})
    assert _refusal(_req(s, "POST", "/a2a-push/a2ap_" + "A" * 22, b"{}")) == \
        (503, {"error": "a2a_policy_unavailable"})


def test_a_snapshot_unconfirmed_for_more_than_5_s_refuses(world, proxy, monkeypatch):
    """SO13 through the A2A route: with the listener down, a snapshot whose last confirmation is under the bound is
    used; one unconfirmed for more than 5 s must be checked, and a check that cannot run refuses."""
    hub = StubHub(0.2)
    r = Replica(proxy, world.dsn, hub=hub)
    try:
        s = _session(proxy, monkeypatch, r, r.pool)
        try:
            assert _send(s, world, "warm")[0] == 200  # the snapshot is built
            fake = world.fakes["support"]
            fake.requests.clear()
            r.tpool.down = True
            status, out, _ = _send(s, world, "within the bound")
            assert status == 200 and "result" in out  # confirmed 0.2 s ago: used without a query
            hub.age = 5.5
            fake.requests.clear()
            assert _refusal(_req(s, "POST", _path(), {"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                                                      "params": {"message": _msg(MARK)}}, _auth(world))) == \
                (503, {"error": "a2a_policy_unavailable"})
            assert fake.requests == []
        finally:
            r.tpool.down = False
            s.close()
    finally:
        r.close()


def test_the_store_down_refuses_task_create_task_lookup_and_the_open_task_count(shared, monkeypatch):
    import psycopg
    s, w = shared
    fake = w.fakes["support"]
    fake.set("working")
    status, out, _ = _send(s, w, "open a task")
    task = out["result"]["task"]["id"]
    fake.requests.clear()
    w.r1.gpool.down = True
    try:
        # task create (a new SendMessage) and ticket / task lookup (GetTask, a continuation)
        assert _refusal(_req(s, "POST", _path(), {"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                                                  "params": {"message": _msg(MARK)}}, _auth(w))) == \
            (503, {"error": "a2a_store_unavailable"})
        for method, params in (("GetTask", {"id": task}), ("SendMessage", {"message": _msg(MARK, task)}),
                               ("CancelTask", {"id": task})):
            assert _refusal(_req(s, "POST", _path(), {"jsonrpc": "2.0", "id": 1, "method": method,
                                                      "params": params}, _auth(w))) == \
                (503, {"error": "a2a_store_unavailable"}), method
    finally:
        w.r1.gpool.down = False
    assert fake.requests == []
    # the open-task count's transaction failing (the count runs in the task's creating transaction, AG21)
    real = a2s.create_task

    def count_fails(conn, **kw):
        conn.execute("SELECT 1/0")  # the count query fails: the transaction aborts
        return real(conn, **kw)
    monkeypatch.setattr(a2s, "create_task", count_fails)
    assert _refusal(_req(s, "POST", _path(), {"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                                              "params": {"message": _msg(MARK)}}, _auth(w))) == \
        (503, {"error": "a2a_store_unavailable"})
    assert fake.requests == []
    monkeypatch.setattr(a2s, "create_task", real)
    # the ticket lookup (X-CC-Delegation with the agent's own credential) failing: 503, nothing forwarded
    monkeypatch.setattr(a2s, "find_ticket", lambda *a, **k: (_ for _ in ()).throw(psycopg.OperationalError("down")))
    status, err = _refusal(_req(s, "POST", _path("jwt"), {"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                                                          "params": {"message": _msg(MARK)}},
                                {**_auth(w, "support"), "X-CC-Delegation": "cca2a_" + "A" * 43}))
    assert (status, err) == (503, {"error": "delegation_unavailable"})
    assert all(_posts(f) == [] for f in w.fakes.values())


def test_a_probe_that_fails_refuses_and_the_card_is_503(world, proxy, monkeypatch, fakes):
    r = Replica(proxy, world.dsn)  # a replica with no probe cached
    try:
        s = _session(proxy, monkeypatch, r, r.pool)
        try:
            fakes["support"].raw_card = "{not json"
            status, out, _ = _send(s, world, MARK)
            assert status == 200 and _reason(out) == "agent_unavailable"
            assert _refusal(_req(s, "GET", _path() + "/.well-known/agent-card.json", None, _auth(world))) == \
                (503, {"error": "agent_unavailable"})
            assert _posts(fakes["support"]) == []
        finally:
            fakes["support"].raw_card = None
            s.close()
    finally:
        r.close()


def test_an_unreadable_upstream_credential_is_503_and_nothing_is_sent(world, proxy, monkeypatch, fakes):
    monkeypatch.delenv("CC_A2A_SECRET_LOCKED")
    fakes["locked"].requests.clear()  # the world's own approval probe
    r = Replica(proxy, world.dsn)
    try:
        s = _session(proxy, monkeypatch, r, r.pool)
        try:
            assert _refusal(_req(s, "POST", _path("locked"), {"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                                                              "params": {"message": _msg(MARK)}}, _auth(world))) == \
                (503, {"error": "upstream_credential_unavailable"})
            assert fakes["locked"].requests == []
        finally:
            s.close()
    finally:
        r.close()


@pytest.mark.parametrize("missing", ["CC_A2A_SIGNING_KEY", "CC_A2A_PAIRWISE_KEY"])
def test_a_cc_jwt_agent_is_never_forwarded_without_its_keys_and_status_says_so(world, proxy, monkeypatch, fakes,
                                                                               missing):
    monkeypatch.delenv(missing)
    monkeypatch.setattr(proxy, "A2A_SIGNING", None)
    r = Replica(proxy, world.dsn)
    try:
        s = _session(proxy, monkeypatch, r, r.pool)
        try:
            status, out, _ = _send(s, world, MARK, agent="jwt")
            assert status == 200 and _reason(out) == "delegation_unavailable"
            assert _posts(fakes["jwt"]) == []
            assert _send(s, world, "fine")[0] == 200  # a forward_identity: none agent is unaffected
            st = json.loads(s.get("/__cc_status")[1])["a2a_gateway"]
            key = "signing_key_loaded" if missing == "CC_A2A_SIGNING_KEY" else "pairwise_key_loaded"
            assert st[key] is False and st["refusals"].get("delegation_unavailable", 0) >= 1
        finally:
            s.close()
    finally:
        r.close()


def test_a_quarantine_landing_while_a_stream_is_open_ends_it_after_the_next_event(shared):
    """AG14: the stream relays the event that follows the quarantine, then closes with agent_quarantined; the rest of
    the upstream's stream is never relayed."""
    s, w = shared
    fake = w.fakes["support"]
    hold = threading.Event()
    fake.set("stream", text="part one, part two, part three", chunks=["part one, ", "part two, ", "part three"],
             hold=hold)
    sock = socket.create_connection(s.addr, timeout=15)
    body = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "SendStreamingMessage",
                       "params": {"message": _msg("stream it")}}).encode()
    sock.sendall((f"POST {_path()} HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nA2A-Version: 1.0\r\n"
                  f"Accept: text/event-stream\r\nAuthorization: Bearer {w.tokens['alice']}\r\n"
                  f"Content-Length: {len(body)}\r\n\r\n").encode() + body)
    r = http.client.HTTPResponse(sock)
    r.begin()
    assert r.status == 200
    first = r.fp.readline()
    while first.strip() == b"" or first.startswith(b":"):
        first = r.fp.readline()
    assert b"TASK_STATE_WORKING" in first
    # the card moves; this replica's probe sees it and quarantines (store + NOTIFY cc_auth)
    fake.change_card(description="a moved card")
    w.r1.gateway.prober.mark_stale(w.agents["support"])
    try:
        w.r1.gateway.prober.get(w.row("support"))
    except Exception:
        pass
    end = time.monotonic() + 5
    while time.monotonic() < end and w.row("support")["status"] != "quarantined":
        time.sleep(0.05)
    assert w.row("support")["status"] == "quarantined"
    end = time.monotonic() + 5
    while time.monotonic() < end and next(x for x in w.r1.ta.policy.get().a2a
                                          if x["name"] == "support")["status"] != "quarantined":
        time.sleep(0.05)
    hold.set()
    rest = r.read()
    sock.close()
    frames = [json.loads(e[1]) for e in mcp_gateway.sse_events(io.BytesIO(first + b"\n" + rest).readline)]
    assert _reason(frames[-1]) == "agent_quarantined"
    relayed = frames[1:-1]
    assert len(relayed) <= 1  # the next event at most, then the close
    assert b"part three" not in rest and b"TASK_STATE_COMPLETED" not in rest
    assert w.r1.gateway.status()["streams_aborted"] >= 1


# ── the card (AG4, AG16) ─────────────────────────────────────────────────────────────────────────────────────────

def test_the_card_is_the_approved_card_republished_and_signed(shared, monkeypatch):
    s, w = shared
    monkeypatch.setattr(w.r1.gateway, "public_url", "https://cc.example.test")
    status, h, data = _req(s, "GET", _path() + "/.well-known/agent-card.json", None, _auth(w))
    assert status == 200, data
    card = json.loads(data)
    assert card["supportedInterfaces"] == [{"url": "https://cc.example.test/a2a/ws_default/support",
                                           "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}]
    assert card["name"] == "Support" and card["skills"][0]["id"] == "echo"
    assert "Bearer" in json.dumps(card["securitySchemes"]) and card["capabilities"]["pushNotifications"] is False
    assert card.get("signatures")
    jwk = w.r1.gateway.signing.jwk
    public = base64.b64encode(base64.urlsafe_b64decode(jwk["x"] + "=" * (-len(jwk["x"]) % 4))).decode()
    assert idp.card_verify(card, [{"kid": jwk["kid"], "public": public}]) == {"ok": True, "kid": jwk["kid"]}
    assert UPSTREAM_SECRET not in data.decode() and w.fakes["support"].endpoint not in data.decode()


def test_the_card_url_is_never_made_from_the_host_header(shared, monkeypatch):
    """Shared mode needs CC_A2A_PUBLIC_URL for the card: without it 503 a2a_not_configured, whatever the Host says;
    with it the card carries only that URL."""
    s, w = shared
    url = _path() + "/.well-known/agent-card.json"
    monkeypatch.setattr(w.r1.gateway, "public_url", None)
    for host in (f"{s.addr[0]}:{s.addr[1]}", "evil.example", "evil.example:9"):
        conn = http.client.HTTPConnection(s.addr[0], s.addr[1], timeout=10)
        conn.putrequest("GET", url, skip_host=True)
        conn.putheader("Host", host)
        for k, v in _auth(w).items():
            conn.putheader(k, v)
        conn.endheaders()
        r = conn.getresponse()
        body = r.read()
        conn.close()
        assert r.status == 503 and json.loads(body) == {"error": "a2a_not_configured"}, (host, body)
        assert b"evil.example" not in body
    monkeypatch.setattr(w.r1.gateway, "public_url", "https://cc.example.test")
    conn = http.client.HTTPConnection(s.addr[0], s.addr[1], timeout=10)
    conn.putrequest("GET", url, skip_host=True)
    conn.putheader("Host", "evil.example")
    for k, v in _auth(w).items():
        conn.putheader(k, v)
    conn.endheaders()
    r = conn.getresponse()
    body = r.read()
    conn.close()
    assert r.status == 200 and b"evil.example" not in body
    assert json.loads(body)["supportedInterfaces"][0]["url"] == "https://cc.example.test/a2a/ws_default/support"


def test_the_card_needs_browse_a_known_approved_agent_and_a_signing_key(shared, monkeypatch):
    s, w = shared
    card = _path() + "/.well-known/agent-card.json"
    status, err = _refusal(_req(s, "GET", card, None, _auth(w, "mallory")))
    assert status == 403 and err["error"] in ("no_grant", "not_bound")
    end = time.monotonic() + 5
    rows = []
    while time.monotonic() < end and not rows:
        rows = [r for r in w.decisions() if r["phase"] == "a2a_card" and r["principal_id"] == "mallory"]
        time.sleep(0.05)
    assert rows and rows[0]["outcome"] == "refused"
    assert _refusal(_req(s, "GET", _path("nobody") + "/.well-known/agent-card.json", None, _auth(w))) == \
        (404, {"error": "unknown_agent"})
    signing = w.r1.gateway.signing
    monkeypatch.setattr(w.r1.gateway, "signing", None)
    assert _refusal(_req(s, "GET", card, None, _auth(w))) == (503, {"error": "a2a_not_configured"})
    monkeypatch.setattr(w.r1.gateway, "signing", signing)
    _write(w.dsn, lambda c: a2s.set_disabled(c, w.agents["support"], True, "alice"))
    end = time.monotonic() + 5
    while time.monotonic() < end and _req(s, "GET", card, None, _auth(w))[0] == 200:
        time.sleep(0.05)
    assert _refusal(_req(s, "GET", card, None, _auth(w))) == (503, {"error": "agent_quarantined"})


# ── two replicas on one database ─────────────────────────────────────────────────────────────────────────────────

def test_two_replicas_share_tasks_webhooks_and_quarantine(world, proxy, monkeypatch, fakes, env):
    """A task created through replica A is read, subscribed and cancelled through replica B; the agent's webhook
    arriving at B is delivered; a quarantine seen by A's one probe is refused on B with no probe of B's own."""
    import test_a2a_push as tp
    monkeypatch.setenv("CC_A2A_PUBLIC_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("CC_A2A_PUSH_ALLOWED_HOSTS", ".example.com")
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "ef" * 32)
    proxy_b = ps.load_proxy("cc_proxy_a2a_gateway_replica_b")
    ra, rb = Replica(proxy, world.dsn), Replica(proxy_b, world.dsn)
    receiver = tp.Receiver()
    net = tp.Net(receiver, {"hooks.example.com": [tp.PUBLIC_IP]})
    mp_b = pytest.MonkeyPatch()
    try:
        sa = _session(proxy, monkeypatch, ra, ra.pool)
        sb = _session(proxy_b, mp_b, rb, rb.pool)
        try:
            base_b = f"http://{sb.addr[0]}:{sb.addr[1]}"
            for r in (ra, rb):  # the URL the agent is told (CC_A2A_PUBLIC_URL) is B's; the network is injected
                relay = r.gateway.push
                relay.public_url, relay._workers_n = base_b, 0
                relay._resolve, relay._socket_factory, relay._tls = net.resolve, net.factory, receiver.client_context()
            fake = fakes["support"]
            fake.set("push", push_delay=0.3)
            fake._push = True
            fake.change_card()  # (unchanged card) push capability is not in the digest's way: re-approve to be sure
            ra.gateway.prober.mark_stale(world.agents["support"])
            try:
                ra.gateway.prober.get(world.row("support"))
            except Exception:
                pass
            if world.row("support")["status"] != "approved":
                _write(world.dsn, lambda c: a2s.set_disabled(c, world.agents["support"], False, "alice"))
                world.approve("support", ra.gateway)
            ra.ta.invalidate()
            rb.ta.invalidate()
            hook = {"url": tp.HOOK, "token": tp.CALLER_TOKEN,
                    "authentication": {"scheme": "Bearer", "credentials": tp.CALLER_CREDENTIAL}}
            status, out, _ = _rpc(sa, world, "SendMessage", {"message": _msg("on A"), "configuration": {
                "taskPushNotificationConfig": hook}})
            assert status == 200 and "result" in out, out
            task = out["result"]["task"]["id"]
            # the agent's webhook goes to B, and B delivers it
            end = time.monotonic() + 5
            while time.monotonic() < end and rb.gateway.push.depth() == 0:
                time.sleep(0.02)
            assert rb.gateway.push.depth() == 1 and ra.gateway.push.counts["webhooks"] == 0
            rb.gateway.push.process_due()
            (got,) = receiver.requests
            assert got["body"]["statusUpdate"]["taskId"] == task
            assert got["headers"]["authorization"] == f"Bearer {tp.CALLER_CREDENTIAL}"
            # Get / Subscribe / Cancel on B: the same gateway ids
            status, out, _ = _rpc(sb, world, "GetTask", {"id": task})
            assert status == 200 and out["result"]["id"] == task, out
            fake.tasks[next(iter(fake.tasks))]["status"] = {"state": "TASK_STATE_WORKING"}
            status, out, _ = _rpc(sb, world, "SubscribeToTask", {"id": task})
            assert status == 200, out
            status, out, _ = _rpc(sb, world, "CancelTask", {"id": task})
            assert status == 200 and out["result"]["id"] == task, out
            assert out["result"]["status"]["state"] == "TASK_STATE_CANCELED"
            # quarantine: one probe on A, refused on B with no probe of B's own
            fake.set("echo")
            assert _send(sb, world, "warm b")[0] == 200
            probes_b = rb.gateway.prober.probes
            fake.change_card(description="moved")
            ra.gateway.prober.mark_stale(world.agents["support"])
            try:
                ra.gateway.prober.get(world.row("support"))
            except Exception:
                pass
            fake.requests.clear()
            end = time.monotonic() + 5
            out = None
            while time.monotonic() < end:
                status, out, _ = _send(sb, world, MARK)
                if _reason(out) == "agent_quarantined":
                    break
                time.sleep(0.05)
            assert _reason(out) == "agent_quarantined"
            assert _reason(_send(sa, world, MARK)[1]) == "agent_quarantined"
            assert rb.gateway.prober.probes == probes_b and _posts(fake) == []
        finally:
            sa.close()
            sb.close()
            mp_b.undo()
    finally:
        receiver.close()
        ra.close()
        rb.close()


# ── wiring, status, x-cc-run-id ──────────────────────────────────────────────────────────────────────────────────

def test_the_proxy_wiring_settings_handoff_and_status(shared, proxy):
    s, w = shared
    gwy = w.r1.gateway
    settings = proxy._a2a_settings("ws_default")
    assert settings["on_secrets"] == "block"
    assert settings["moderation"] is None or set(settings["moderation"]) == {"redact", "block"}
    assert gwy._settings is proxy._a2a_settings and gwy._rate_required is True
    assert gwy._tickets_ended == w.r1.ident.forget_task
    gov = gwy._handoff(w.ns)
    assert gov is not None and gov is gwy._handoff(w.ns) and gov.deployment == "shared"
    assert gwy._handoff("bad project id!") is None
    _send(s, w, "a call", who="mallory")
    status, body = s.get("/__cc_status")
    st = json.loads(body)["a2a_gateway"]
    assert st["enabled"] is True and st["mode"] == "shared" and st["start_failed"] is False
    assert st["agents"] == {"approved": 3}
    assert st["signing_key_loaded"] is True and st["pairwise_key_loaded"] is True and st["rate_counted"] is True
    assert st["handoff_ready"] is True and st["push"]["enabled"] is False
    assert st["refusals"].get("no_grant", 0) >= 1
    text = body.decode()
    for secret in (UPSTREAM_SECRET, os.environ["CC_A2A_KEY_MAIN"], os.environ["CC_A2A_PAIRWISE_KEY"],
                   w.tokens["alice"], w.fakes["support"].endpoint):
        assert secret not in text


def test_no_window_book_refuses_instead_of_counting_nothing(shared):
    s, w = shared
    w.r1.gateway.set_windows(None)
    assert _refusal(_req(s, "POST", _path(), {"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                                              "params": {"message": _msg(MARK)}}, _auth(w))) == \
        (503, {"error": "a2a_policy_unavailable"})
    assert _posts(w.fakes["support"]) == []


def test_no_handoff_key_blocks_every_package(proxy, env, monkeypatch):
    monkeypatch.setenv("CC_HANDOFF_KEY_PATH", str(env / "missing.key"))
    h = proxy._A2aHandoffs(object(), None)
    assert h("ns_x") is None and h.ready() is False
    assert not (env / "missing.key").exists()  # never created


def test_status_tells_a_start_failure_from_not_configured(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "A2A_GATEWAY", None)
    monkeypatch.setattr(proxy, "_A2A_START_ERROR", None)
    monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
    assert proxy._a2a_gateway_status() == {"enabled": False, "mode": "shared", "start_failed": False}

    class BadListener:
        def add_callback(self, fn):
            raise RuntimeError("listener gone")

    class Access:
        listener = BadListener()

    class Ident:
        resolvers = ()

    class Sink:
        _pool = object()

    assert proxy._start_a2a_gateway(Access(), Ident(), "shared", Sink()) is None
    st = proxy._a2a_gateway_status()
    assert st == {"enabled": False, "mode": "shared", "start_failed": True, "error": "gateway_start_failed",
                  "error_type": "RuntimeError"}


def test_llm_replies_carry_x_cc_run_id_in_shared_mode(shared):
    s, w = shared
    status, _, headers = s.post({"model": "claude-opus-5-5", "max_tokens": 16,
                                 "messages": [{"role": "user", "content": "hi"}]},
                                headers={"Authorization": f"Bearer {w.tokens['alice']}",
                                         "X-Claude-Code-Session-Id": str(uuid.uuid4())}, full=True)
    assert status == 200
    rid = {k.lower(): v for k, v in headers.items()}.get("x-cc-run-id")
    assert rid and uuid.UUID(rid)


# ── local mode ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_local_mode_answers_404_builds_nothing_and_adds_no_run_id(proxy, monkeypatch):
    assert proxy.A2A_GATEWAY is None  # imported without a database (CC_PROXY_NO_DB=1)
    assert proxy._start_a2a_gateway(object(), object(), "local", object()) is None
    assert proxy._start_a2a_gateway(None, object(), "shared", object()) is None
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
    try:
        for verb in ("POST", "GET", "DELETE"):
            for p in ("/a2a/ws_x/support", "/a2a", "/A2A/ws_x/support?x=1", "/a2a-push/a2ap_x",
                      "/a2a/ws_x/support/.well-known/agent-card.json"):
                body = {"jsonrpc": "2.0", "id": 1, "method": "ListTasks"} if verb == "POST" else None
                status, hdrs, data = _req(s, verb, p, body, {"Authorization": "Bearer ccwt_0123456789abcdef_x"})
                assert (status, json.loads(data)) == (404, {"error": "a2a_gateway_shared_only"}), (verb, p)
                assert hdrs.get("connection", "").lower() == "close", (verb, p)  # M1: answered before the read
        assert ps.Upstream.requests == []
        st = json.loads(s.get("/__cc_status")[1])["a2a_gateway"]
        assert st == {"enabled": False, "mode": "local", "start_failed": False}
        status, _, headers = s.post({"model": "claude-opus-5-5", "max_tokens": 16,
                                     "messages": [{"role": "user", "content": "hi"}]}, full=True)
        assert status == 200 and "x-cc-run-id" not in {k.lower() for k in headers}
    finally:
        s.close()


def _load_from(path: Path, name: str):
    import importlib.util
    old = os.environ.get("CC_PROXY_PROMPT_SCORING")
    os.environ["CC_PROXY_PROMPT_SCORING"] = "0"
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            os.environ.pop("CC_PROXY_PROMPT_SCORING", None)
        else:
            os.environ["CC_PROXY_PROMPT_SCORING"] = old
    return mod


def _local_traffic(mod, monkeypatch):
    s = ps.start(mod, monkeypatch, TraceWriter(ps.Sink()))
    monkeypatch.setattr(mod, "INSTALL_MODE", "local")
    monkeypatch.setattr(mod, "API_KEY", "sk-ant-configured")
    try:
        replies = []
        for stream in (False, True):
            for path, payload in (
                    ("/v1/messages", {"model": "claude-opus-5-5", "max_tokens": 64,
                                      "messages": [{"role": "user", "content": "go"}]}),
                    ("/v1/chat/completions", {"model": "gpt-5", "messages": [{"role": "user", "content": "go"}]})):
                status, body, headers = s.post({**payload, **({"stream": True} if stream else {})}, path=path,
                                               full=True)
                assert status == 200
                replies.append((body, sorted((k.lower(), v) for k, v in headers.items()
                                             if k.lower() not in ("date", "server"))))
        replies.append(s.get("/v1/models")[1])
        assert s.settle(4)
        return list(ps.Upstream.bodies), [(m, p) for m, p, _ in ps.Upstream.requests], replies
    finally:
        s.close()
        monkeypatch.undo()


def test_local_mode_llm_traffic_is_byte_identical(proxy, monkeypatch, tmp_path):
    sent, reqs, replies = _local_traffic(proxy, monkeypatch)
    try:
        old_src = subprocess.run(["git", "show", f"{BASELINE_COMMIT}:demo/cc_proxy.py"], cwd=ps.DEMO, check=True,
                                 capture_output=True, text=True, encoding="utf-8").stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("the baseline proxy is not available from git")
    (tmp_path / "proxy").mkdir()
    old_path = tmp_path / "proxy" / "cc_proxy.py"
    old_path.write_text(old_src, encoding="utf-8")
    old = _load_from(old_path, "cc_proxy_baseline_a2a_gateway")
    assert not hasattr(old, "A2A_GATEWAY")
    old_sent, old_reqs, old_replies = _local_traffic(old, monkeypatch)
    # both sides ask a chat stream for usage (the baseline already did); compare without that member, so the compiler's
    # re-serialisation below does not turn a byte difference in it into a false one
    old_sent, sent = [ps.modulo_stream_usage(b) for b in old_sent], [ps.modulo_stream_usage(b) for b in sent]
    # the one accepted delta: the compiler's trailing newline on the OpenAI user string (ledger concern 1)
    sent = [ps.modulo_compiler_newline(b) if b'"gpt-5"' in b else b for b in sent]
    # unchanged Anthropic requests are forwarded as the client wrote them; the baseline re-serialised them compactly
    assert all(ps.is_client_serialisation(b) for b in sent if b'"claude-' in b)
    old_sent, sent = [ps.modulo_json_whitespace(b) for b in old_sent], [ps.modulo_json_whitespace(b) for b in sent]
    assert (old_sent, old_reqs, old_replies) == (sent, reqs, replies)


# ── performance ──────────────────────────────────────────────────────────────────────────────────────────────────

def _p95(xs):
    xs = sorted(xs)
    return xs[int(0.95 * (len(xs) - 1))]


@pytest.mark.perf  # a latency budget, not logic: left out of the default run like the other timing benchmarks (-m perf)
def test_warm_send_message_overhead_p95_is_at_most_5_ms(world, proxy, monkeypatch):
    """The proxy's own time on a warm SendMessage (token, policy, probe cached): the handler's time for the request
    minus the upstream exchange's (the request sent to the answer read), so the loopback fake's latency is not
    counted. A SendMessage without a task id creates a task, so it also carries the task's two shared-row
    transactions (AG18-AG21: the row, the open-task count, the run before the call; the mappings, states and bytes
    before the answer is relayed): the 5 ms bound is on the overhead without them, and the whole overhead (with them)
    is bounded at 12 ms. CI runners are shared and slow: both bounds are tripled there (CC_PERF_STRICT=1 keeps them)."""
    spent, store = [], []

    class TimedUpstream(gw.Upstream):
        def rpc(self, *a, **k):
            t0 = time.perf_counter()
            r = super().rpc(*a, **k)
            close = r.close

            def timed_close():
                if not getattr(r, "_timed", False):
                    r._timed = True
                    spent.append(("upstream", time.perf_counter() - t0))
                close()
            r.close = timed_close
            return r

    r = Replica(proxy, world.dsn, upstream=TimedUpstream)
    for name in ("create_task", "settle"):
        real_fn = getattr(r.gateway._store, name)

        def timed_store(*a, _f=real_fn, **k):
            t0 = time.perf_counter()
            try:
                return _f(*a, **k)
            finally:
                store.append(time.perf_counter() - t0)
        setattr(r.gateway._store, name, timed_store)
    try:
        s = _session(proxy, monkeypatch, r, r.pool)
        real = proxy.CCProxyHandler._a2a

        def timed(self, trace, verb):
            t0 = time.perf_counter()
            try:
                return real(self, trace, verb)
            finally:
                spent.append(("handler", time.perf_counter() - t0))
        monkeypatch.setattr(proxy.CCProxyHandler, "_a2a", timed)
        try:
            for _ in range(5):
                assert _send(s, world, "warm")[0] == 200
            total, own = [], []
            for _ in range(200):
                spent.clear()
                store.clear()
                status, out, _ = _send(s, world, "hello")
                assert status == 200 and "result" in out
                end = time.monotonic() + 2
                while len(spent) < 2 and time.monotonic() < end:
                    time.sleep(0.001)
                d = dict(spent)
                assert set(d) == {"upstream", "handler"} and len(store) == 2, (spent, store)
                total.append((d["handler"] - d["upstream"]) * 1000)
                own.append((d["handler"] - d["upstream"] - sum(store)) * 1000)
            p95_total, p95_own = _p95(total), _p95(own)
            print(f"warm SendMessage overhead: p50 {sorted(total)[len(total) // 2]:.2f} ms, p95 {p95_total:.2f} ms; "
                  f"without the task's two store transactions: p50 {sorted(own)[len(own) // 2]:.2f} ms, "
                  f"p95 {p95_own:.2f} ms")
            slack = 3.0 if os.environ.get("CI") and os.environ.get("CC_PERF_STRICT") != "1" else 1.0
            assert p95_own <= 5.0 * slack, p95_own
            assert p95_total <= 12.0 * slack, p95_total
        finally:
            s.close()
    finally:
        r.close()
