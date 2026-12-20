"""C3 R3 Task 5: the proxy's MCP gateway route `/mcp/<workspace>/<server>` over the fake MCP upstream
(tests/fake_mcp.py): the CC token authenticates as for LLM calls and never goes further, fixed refusal codes, the
withheld call answered HTTP 200 without its arguments, every MCP request refused while the policy cannot be had, the
4 MiB body cap, client hang-ups and the stream lifetime freeing the stream slot at once, /__cc_status.mcp_gateway,
local mode (404, LLM traffic byte-identical) and the warm tools/call overhead. Scratch Postgres databases only."""
from __future__ import annotations

import contextlib
import http.client
from types import SimpleNamespace
import json
import socket
import subprocess
import time
from pathlib import Path

import pytest

import proxy_session as ps
from _scratch_pg import POSTGRES_DSN, scratch_dsn
from context_compiler import catalog, identity, mcp_gateway, tool_access
from context_compiler import catalog_store as store
from context_compiler import mcp_store as ms
from context_compiler import tool_access_store as tas
from context_compiler import workspace_store as ws
from context_compiler.trace import TraceWriter

from fake_mcp import FakeMcp

USERS = [("alice", "admin", True), ("dev", "viewer", True), ("ops", "viewer", True)]
SECRET = "s3cret-upstream-value-91"
ARG = "argmarker-55127"          # in every tools/call's arguments: never in a refusal, a record or a log
BASELINE_COMMIT = "1ad84879"     # demo/cc_proxy.py before the MCP route (Task 4 head)
ACCEPT = "application/json, text/event-stream"


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_mcp_gateway_test")


@pytest.fixture(scope="module")
def fake():
    with FakeMcp() as f:
        yield f


def _write(dsn, fn):
    import psycopg
    with psycopg.connect(dsn) as c:
        out = fn(c)
        c.commit()
    return out


def _world(dsn, fake):
    """Dev (member dev) is granted the MCP server github; its tool delete_repo has a per-tool registration in a
    schema nobody is granted (withheld). Ops (member ops) has no grant. The gateway row is observed and approved."""
    def build(c):
        from context_compiler.metrics.postgres import SCHEMA_SQL
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        dev_ns = store.create_namespace(c, catalog.CAT_DEFAULT, "Dev tools", "alice")
        locked_ns = store.create_namespace(c, catalog.CAT_DEFAULT, "Locked tools", "alice")
        bind = [{"catalog": catalog.CAT_DEFAULT, "access": "read_write"}]
        wdev = ws.create_workspace(c, "Dev", "", bind, dev_ns, ["dev"], [], False, "alice")
        wops = ws.create_workspace(c, "Ops", "", bind, locked_ns, ["ops"], [], False, "alice")
        aid = tas.register_tool(c, dev_ns, "mcp_server", "github", "", "alice")
        tas.register_tool(c, locked_ns, "tool", "mcp__github__delete_repo", "", "alice")
        store.set_grant(c, "dev", dev_ns, "read", "alice")
        sid = ms.create_server(c, aid, fake.url, credential_ref="env:CC_MCP_SECRET_GITHUB", actor="alice")
        snap = catalog.mcp_snapshot(fake.instructions, fake.tools, fake.prompts)
        ms.observe(c, sid, snap["digest"], snap["snapshot"], "seed", endpoint=fake.url)
        ms.approve(c, sid, snap["digest"], "alice")
        tdev = ws.create_token(c, wdev, "dev", "t", 30, None, actor="dev")["token"]
        tops = ws.create_token(c, wops, "ops", "t", 30, None, actor="ops")["token"]
        return {"ws_dev": wdev, "ws_ops": wops, "server_id": sid, "tok": {"dev": tdev, "ops": tops}}
    return _write(dsn, build)


class DownablePool:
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


@pytest.fixture(scope="module")
def db(fake):
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    from psycopg_pool import ConnectionPool
    mp = pytest.MonkeyPatch()
    mp.setenv("CC_MCP_ALLOW_LOOPBACK_HTTP", "1")
    mp.setenv("CC_MCP_SECRET_GITHUB", SECRET)
    mp.delenv("CC_MCP_ALLOWED_HOSTS", raising=False)
    mp.delenv("CC_MCP_ALLOWED_ORIGINS", raising=False)
    try:
        with scratch_dsn("cc_pxmcp") as dsn:
            info = _world(dsn, fake)
            pool = ConnectionPool(dsn, min_size=1, max_size=6, open=True)
            tpool = DownablePool(pool)
            r = identity.WorkspaceTokenResolver(DownablePool(pool), mode="shared", dsn=dsn)
            assert r.listener.wait_healthy(10)
            ident = identity.Identifier([r], r._pool)
            ta = tool_access.ToolAccess(tpool, r.listener, mode="shared")
            try:
                yield {"dsn": dsn, "ident": ident, "ta": ta, "tpool": tpool, "pool": pool, "listener": r.listener,
                       **info}
            finally:
                ta.close()
                ident.close()
                pool.close()
    finally:
        mp.undo()


def _gateway(proxy, db, **kw):
    gw = mcp_gateway.Gateway(db["ta"], mcp_gateway.PgStore(db["pool"]), replica="replica-test", **kw)
    db["listener"].add_callback(gw.invalidate)
    return gw


@pytest.fixture
def shared(proxy, db, fake, monkeypatch):
    monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
    monkeypatch.setattr(proxy, "_ATTR_OUTCOMES", {})
    sink = DbSink(db["pool"])
    s = ps.start(proxy, monkeypatch, TraceWriter(sink), identity=db["ident"], tool_access=db["ta"])
    monkeypatch.setattr(proxy, "MCP_GATEWAY", _gateway(proxy, db))
    fake.fail()
    fake.clear()
    yield s, sink, db
    s.close()
    fake.fail()
    db["tpool"].down = False
    db["ta"].invalidate()


# ── a client ─────────────────────────────────────────────────────────────────────────────────────────────────────

def _req(s, verb, path, body=None, headers=None, timeout=30):
    c = http.client.HTTPConnection(*s.addr, timeout=timeout)
    try:
        raw = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        h = {"Accept": ACCEPT, **({"Content-Type": "application/json"} if raw is not None else {}), **(headers or {})}
        c.request(verb, path, body=raw, headers=h)
        r = c.getresponse()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
    finally:
        c.close()


def _auth(db, who="dev"):
    return {"Authorization": f"Bearer {db['tok'][who]}"}


def _path(db, ws_key="ws_dev", server="github"):
    return f"/mcp/{db[ws_key]}/{server}"


def _msgs(headers, data):
    if headers.get("content-type", "").startswith("text/event-stream"):
        import io
        return [json.loads(e[1]) for e in mcp_gateway.sse_events(io.BytesIO(data).readline)]
    return [json.loads(data)] if data else []


def _init(s, db, who="dev"):
    status, h, data = _req(s, "POST", _path(db), {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
        _auth(db, who))
    assert status == 200, (status, data)
    return h["mcp-session-id"]


def _rpc(s, db, sid, method, params=None, rid=2, who="dev"):
    body = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        body["params"] = params
    status, h, data = _req(s, "POST", _path(db), body, {**_auth(db, who), "Mcp-Session-Id": sid})
    return status, _msgs(h, data) if status == 200 else json.loads(data)


def _call(s, db, sid, name, rid=3):
    return _rpc(s, db, sid, "tools/call", {"name": name, "arguments": {"note": ARG}}, rid)


def _decisions(db):
    import psycopg
    with psycopg.connect(db["dsn"]) as c:
        cur = c.execute("SELECT * FROM cc_tool_access_decisions ORDER BY created_at")
        cols = [d.name for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def _settled(db, pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        rows = [r for r in _decisions(db) if pred(r)]
        if rows:
            return rows
        time.sleep(0.05)
    return []


# ── the happy path, the withheld call, the token never upstream ──────────────────────────────────────────────────

def test_list_and_calls_follow_the_grants_and_the_token_never_reaches_the_upstream(shared, fake):
    s, sink, db = shared
    sid = _init(s, db)
    status, msgs = _rpc(s, db, sid, "tools/list")
    assert status == 200
    assert [t["name"] for t in msgs[0]["result"]["tools"]] == ["create_issue", "list_prs", "merge_pr"]
    status, msgs = _call(s, db, sid, "create_issue")
    assert status == 200 and msgs[0]["result"]["content"][0]["text"] == "called create_issue"
    # the withheld call: HTTP 200, a JSON-RPC error, no arguments in the body, never upstream
    status, h, data = _req(s, "POST", _path(db), {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
        "name": "delete_repo", "arguments": {"note": ARG}}}, {**_auth(db), "Mcp-Session-Id": sid})
    assert status == 200
    assert ARG.encode() not in data
    err = json.loads(data)
    assert err["id"] == 4 and err["error"]["message"] == "no_grant"
    assert [r["tool"] for r in fake.calls("tools/call")] == ["create_issue"]
    for r in fake.requests:
        assert not any("ccwt_" in v for v in r["headers"].values()), r["headers"]
        assert r["headers"].get("authorization") == f"Bearer {SECRET}"
    rows = _settled(db, lambda r: r["phase"] == "mcp_call" and r["tool"] == "mcp__github__delete_repo")
    assert rows and rows[0]["outcome"] == "refused" and rows[0]["reason"] == "no_grant"
    assert rows[0]["workspace_id"] == db["ws_dev"] and rows[0]["principal_id"] == "dev"
    assert ARG not in json.dumps([{k: str(v) for k, v in r.items()} for r in _decisions(db)])
    assert any(r["phase"] == "mcp_list" and r["tool"] == "mcp__github__delete_repo" for r in _decisions(db))
    # the trace: an attribution step and the gateway step, for the request
    comps = {r.get("component") for r in sink.rows}
    assert {"attribution", "tool_filter"} <= comps


def test_get_and_delete_need_the_session_and_end_it(shared, fake):
    s, _, db = shared
    sid = _init(s, db)
    fake.notify_list_changed()
    status, h, data = _req(s, "GET", _path(db), None, {**_auth(db), "Mcp-Session-Id": sid})
    assert status == 200 and h["content-type"].startswith("text/event-stream")
    assert [m.get("method") for m in _msgs(h, data)] == ["notifications/tools/list_changed"]
    status, _, _ = _req(s, "DELETE", _path(db), None, {**_auth(db), "Mcp-Session-Id": sid})
    assert status == 204
    status, _, data = _req(s, "GET", _path(db), None, {**_auth(db), "Mcp-Session-Id": sid})
    assert status == 404 and json.loads(data) == {"error": "session_not_found"}


def test_a_session_cannot_be_used_by_another_principal(shared, fake, db):
    s, _, _ = shared
    sid = _init(s, db)
    status, _, data = _req(s, "POST", _path(db, "ws_ops"), {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                           {**_auth(db, "ops"), "Mcp-Session-Id": sid})
    assert (status, json.loads(data)) == (404, {"error": "session_not_found"})  # bound to dev, Dev, dev's token


def test_decision_rows_take_the_run_from_the_session_header_only_when_the_run_is_the_callers(shared, fake):
    """M17: run_id from the existing run header (the session id, scoped to the caller's workspace) when that run is
    already attributed to the caller's workspace; a foreign or unknown run, or no header, gives NULL and no run is
    created."""
    import uuid
    from context_compiler.runs import RunIdentity
    s, _, db = shared
    sessions = {k: str(uuid.uuid4()) for k in ("owned", "foreign", "unknown")}
    rid = {k: RunIdentity().resolve([("x-claude-code-session-id", v)], None, "", count=False, is_main=True,
                                    workspace=db["ws_dev"]).run_id for k, v in sessions.items()}

    def seed(c):
        c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s, %s), (%s, %s)",
                  (rid["owned"], db["ws_dev"], rid["foreign"], db["ws_ops"]))
    _write(db["dsn"], seed)
    sid = _init(s, db)

    def refused_call(extra):
        before = {r["request_id"] for r in _decisions(db)}
        status, h, data = _req(s, "POST", _path(db), {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
            "name": "delete_repo", "arguments": {}}}, {**_auth(db), "Mcp-Session-Id": sid, **extra})
        assert status == 200 and "error" in json.loads(data)
        rows = _settled(db, lambda r: r["request_id"] not in before and r["tool"] == "mcp__github__delete_repo")
        assert len(rows) == 1, rows
        return rows[0]["run_id"]

    owned = refused_call({"X-Claude-Code-Session-Id": sessions["owned"]})
    assert owned is not None and str(owned) == rid["owned"]
    assert refused_call({"X-Claude-Code-Session-Id": sessions["foreign"]}) is None
    assert refused_call({"X-Claude-Code-Session-Id": sessions["unknown"]}) is None
    assert refused_call({"X-Claude-Code-Session-Id": "not-a-uuid"}) is None
    assert refused_call({}) is None
    time.sleep(0.3)  # the trace writer has run for every request above (rows settled): nothing attributed it

    def runs(c):
        return (c.execute("SELECT count(*) FROM cc_run_workspaces WHERE run_id = %s", (rid["unknown"],)).fetchone()[0],
                c.execute("SELECT count(*) FROM cc_runs WHERE run_id = %s", (rid["unknown"],)).fetchone()[0])
    assert _write(db["dsn"], runs) == (0, 0)


# ── fixed refusals ───────────────────────────────────────────────────────────────────────────────────────────────

def _refusal(resp):
    status, _, data = resp
    return status, json.loads(data)


def test_no_token_is_401_and_a_bad_token_is_401(shared, fake):
    s, _, db = shared
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert _refusal(_req(s, "POST", _path(db), ping)) == (401, {"error": "credential_required"})
    assert _refusal(_req(s, "POST", _path(db), ping, {"Authorization": "Bearer sk-ant-not-cc"})) == \
        (401, {"error": "credential_required"})
    bad = "ccwt_0123456789abcdef_" + "x" * 43
    status, err = _refusal(_req(s, "POST", _path(db), ping, {"Authorization": f"Bearer {bad}"}))
    assert status == 401 and err["error"] in ("invalid_credential", "unknown_credential")
    status, err = _refusal(_req(s, "GET", _path(db), None, {"X-Other": bad}))
    assert (status, err) == (401, {"error": "invalid_credential"})
    assert fake.requests == []
    assert s.proxy._attribution_status()["outcomes"].get("credential_required") == 2


def test_another_workspace_in_the_path_is_403_workspace_mismatch(shared, fake):
    s, _, db = shared
    for verb in ("POST", "GET", "DELETE"):
        body = {"jsonrpc": "2.0", "id": 1, "method": "ping"} if verb == "POST" else None
        assert _refusal(_req(s, verb, _path(db, "ws_ops"), body, _auth(db))) == \
            (403, {"error": "workspace_mismatch"})
    assert fake.requests == []


def test_an_origin_not_allowed_is_403(shared, fake, monkeypatch):
    s, _, db = shared
    h = {**_auth(db), "Origin": "https://evil.example"}
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
    assert _refusal(_req(s, "POST", _path(db), init, h)) == (403, {"error": "origin_not_allowed"})
    assert fake.requests == []
    monkeypatch.setenv("CC_MCP_ALLOWED_ORIGINS", "https://app.example, https://evil.example")
    assert _req(s, "POST", _path(db), init, h)[0] == 200


def test_unknown_server_and_bad_paths_are_404(shared, fake):
    s, _, db = shared
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert _refusal(_req(s, "POST", _path(db, server="nosuch"), ping, _auth(db))) == \
        (404, {"error": "unknown_server"})
    for p in ("/mcp", "/mcp/", f"/mcp/{db['ws_dev']}", f"/mcp/{db['ws_dev']}/github/extra",
              f"/mcp/{db['ws_dev']}/git%68ub"):
        assert _refusal(_req(s, "POST", p, ping, _auth(db))) == (404, {"error": "unknown_server"}), p
    assert fake.requests == []


def test_a_policy_that_cannot_be_had_refuses_every_mcp_request(shared, fake):
    s, _, db = shared
    sid = _init(s, db)  # token and session cached
    db["tpool"].down = True
    db["ta"].invalidate()
    fake.clear()
    for verb, body in (("POST", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}),
            ("POST", {"jsonrpc": "2.0", "id": 2, "method": "ping"}),
            ("POST", {"jsonrpc": "2.0", "method": "notifications/initialized"}),
            ("POST", {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
            ("GET", None), ("DELETE", None)):
        assert _refusal(_req(s, verb, _path(db), body, {**_auth(db), "Mcp-Session-Id": sid})) == \
            (503, {"error": "tool_policy_unavailable"}), (verb, body)
    assert fake.requests == []


def test_shared_mode_without_a_gateway_fails_closed(shared, proxy, monkeypatch, fake):
    s, _, db = shared
    monkeypatch.setattr(proxy, "MCP_GATEWAY", None)
    assert _refusal(_req(s, "POST", _path(db), {"jsonrpc": "2.0", "id": 1, "method": "ping"}, _auth(db))) == \
        (503, {"error": "tool_policy_unavailable"})
    assert fake.requests == []


def test_a_body_over_4_mib_is_413_before_it_is_read(shared, fake):
    s, _, db = shared
    sock = socket.create_connection(s.addr, timeout=10)
    try:
        sock.sendall((f"POST {_path(db)} HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                      f"Authorization: Bearer {db['tok']['dev']}\r\n"
                      f"Content-Length: {mcp_gateway.MAX_CLIENT_BODY + 1}\r\n\r\n").encode() + b"{")
        r = http.client.HTTPResponse(sock)
        r.begin()
        assert r.status == 413 and json.loads(r.read()) == {"error": "body_too_large"}
    finally:
        sock.close()
    chunked = (f"POST {_path(db)} HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n"
               f"Authorization: Bearer {db['tok']['dev']}\r\n\r\n"
               f"{mcp_gateway.MAX_CLIENT_BODY + 1:x}\r\n").encode()
    sock = socket.create_connection(s.addr, timeout=10)
    try:
        sock.sendall(chunked)
        r = http.client.HTTPResponse(sock)
        r.begin()
        assert r.status == 413 and json.loads(r.read()) == {"error": "body_too_large"}
    finally:
        sock.close()
    assert fake.requests == []


# ── streams: the slot, hang-ups, the lifetime ────────────────────────────────────────────────────────────────────

def _open_stream(s, db, sid):
    """A GET stream held open by the upstream (one byte, then a long pause): (socket, response)."""
    sock = socket.create_connection(s.addr, timeout=10)
    sock.sendall((f"GET {_path(db)} HTTP/1.1\r\nHost: x\r\nAccept: text/event-stream\r\n"
                  f"Authorization: Bearer {db['tok']['dev']}\r\nMcp-Session-Id: {sid}\r\n\r\n").encode())
    r = http.client.HTTPResponse(sock)
    r.begin()
    assert r.status == 200
    return sock, r


def _wait_status(s, db, sid, want, timeout):
    end = time.monotonic() + timeout
    status = None
    while time.monotonic() < end:
        status, _ = _rpc(s, db, sid, "ping", rid=9)
        if status == want:
            return status
        time.sleep(0.05)
    return status


def test_busy_then_a_client_hang_up_frees_the_slot_at_once(shared, proxy, fake, monkeypatch):
    s, _, db = shared
    monkeypatch.setattr(proxy, "MCP_GATEWAY", _gateway(proxy, db, max_streams=1))
    sid = _init(s, db)
    fake.fail("slow_body", 20)  # the stream sends one byte, then holds for 20 s
    sock, r = _open_stream(s, db, sid)
    fake.fail()
    try:
        status, err = _rpc(s, db, sid, "ping", rid=9)
        assert (status, err) == (503, {"error": "gateway_busy"})
    finally:
        t0 = time.monotonic()
        r.close()
        sock.close()  # the client hangs up
    assert _wait_status(s, db, sid, 200, 5) == 200
    assert time.monotonic() - t0 < 3.0  # not the upstream's 20 s, nor the 300 s idle timeout


def test_a_stream_older_than_the_lifetime_is_ended(shared, proxy, fake, monkeypatch):
    s, _, db = shared
    monkeypatch.setattr(proxy, "MCP_GATEWAY", _gateway(proxy, db, max_streams=1))
    monkeypatch.setattr(proxy, "MCP_MAX_STREAM_S", 0.5)
    sid = _init(s, db)
    fake.fail("slow_body", 20)
    sock, r = _open_stream(s, db, sid)
    fake.fail()
    try:
        t0 = time.monotonic()
        r.read()  # the proxy ends the stream (close-delimited)
        assert time.monotonic() - t0 < 3.0
    finally:
        sock.close()
    assert _wait_status(s, db, sid, 200, 3) == 200
    assert proxy._mcp_max_stream_s({"CC_MCP_MAX_STREAM_S": "nan"}) == 3600.0
    assert proxy._mcp_max_stream_s({"CC_MCP_MAX_STREAM_S": "0"}) == 0.0
    assert proxy._mcp_max_stream_s({}) == 3600.0


def test_stray_client_bytes_do_not_hide_a_hang_up(shared, proxy, fake, monkeypatch):
    s, _, db = shared
    monkeypatch.setattr(proxy, "MCP_GATEWAY", _gateway(proxy, db, max_streams=1))
    sid = _init(s, db)
    fake.fail("slow_body", 20)
    sock, r = _open_stream(s, db, sid)
    fake.fail()
    sock.sendall(b"stray bytes after the request")
    time.sleep(1.2)  # the watcher sees them (and drops them)
    t0 = time.monotonic()
    r.close()
    sock.close()
    assert _wait_status(s, db, sid, 200, 5) == 200
    assert time.monotonic() - t0 < 3.5


def test_a_half_close_after_the_request_keeps_the_stream(shared, proxy, fake, monkeypatch):
    """A client that shuts its sending side after the request still reads: the stream is not treated as gone."""
    s, _, db = shared
    sid = _init(s, db)
    fake.notify_list_changed()
    fake.fail("slow_body", 2.5)  # the event comes 2.5 s after the stream opens
    sock, r = _open_stream(s, db, sid)
    fake.fail()
    try:
        sock.shutdown(socket.SHUT_WR)
        data = r.read()
    finally:
        r.close()
        sock.close()
    assert b"notifications/tools/list_changed" in data


# ── status ───────────────────────────────────────────────────────────────────────────────────────────────────────

def test_status_reports_the_gateway_without_secrets(shared, fake):
    s, _, db = shared
    sid = _init(s, db)
    _call(s, db, sid, "delete_repo")
    status, body = s.get("/__cc_status")
    assert status == 200
    st = json.loads(body)["mcp_gateway"]
    assert st["enabled"] is True and st["mode"] == "shared"
    assert st["servers"] == {"approved": 1}
    assert st["refusals"].get("no_grant", 0) >= 1
    assert st["sessions_cached"] >= 1 and "dropped_server_requests" in st and "busy" in st
    assert db["server_id"] in st["probe_age_s"]
    assert SECRET not in body.decode() and fake.url not in body.decode() and sid not in body.decode()


def test_status_tells_a_start_failure_from_not_configured(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "MCP_GATEWAY", None)
    monkeypatch.setattr(proxy, "_MCP_START_ERROR", None)
    monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
    assert proxy._mcp_gateway_status() == {"enabled": False, "mode": "shared", "start_failed": False}

    class BadListener:
        def add_callback(self, fn):
            raise RuntimeError("listener gone")

    class Access:
        listener = BadListener()

    class Ident:
        resolvers = ()

    class Sink:
        _pool = object()

    assert proxy._start_mcp_gateway(Access(), Ident(), "shared", Sink()) is None
    st = proxy._mcp_gateway_status()
    assert st == {"enabled": False, "mode": "shared", "start_failed": True, "error": "gateway_start_failed",
                  "error_type": "RuntimeError"}
    assert "listener gone" not in json.dumps(st)


# ── local mode ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_local_mode_answers_404_and_builds_nothing(proxy, monkeypatch):
    assert proxy.MCP_GATEWAY is None  # imported without a database (CC_PROXY_NO_DB=1)
    assert proxy._start_mcp_gateway(object(), object(), "local", object()) is None
    assert proxy._start_mcp_gateway(None, object(), "shared", object()) is None
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))
    monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
    try:
        for verb in ("POST", "GET", "DELETE"):
            for p in ("/mcp/ws_x/github", "/mcp", "/MCP/ws_x/github?x=1"):
                body = {"jsonrpc": "2.0", "id": 1, "method": "ping"} if verb == "POST" else None
                status, _, data = _req(s, verb, p, body, {"Authorization": "Bearer ccwt_0123456789abcdef_x"})
                assert (status, json.loads(data)) == (404, {"error": "mcp_gateway_shared_only"}), (verb, p)
        assert ps.Upstream.requests == []  # nothing forwarded to the provider
        st = json.loads(s.get("/__cc_status")[1])["mcp_gateway"]
        assert st == {"enabled": False, "mode": "local", "start_failed": False}
    finally:
        s.close()


def _load_from(path: Path, name: str):
    import importlib.util
    import os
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
    tools = [{"name": "mcp__github__create_issue", "description": "d", "input_schema": {"type": "object"}}]
    try:
        replies = []
        for stream in (False, True):
            for path, payload in (
                    ("/v1/messages", {"model": "claude-opus-5-5", "max_tokens": 64, "tools": tools,
                                      "messages": [{"role": "user", "content": "go"}]}),
                    ("/v1/chat/completions", {"model": "gpt-5", "messages": [{"role": "user", "content": "go"}]})):
                status, body = s.post({**payload, **({"stream": True} if stream else {})}, path=path)
                assert status == 200
                replies.append(body)
        replies.append(s.get("/v1/models")[1])
        replies.append(s.get("/v1/files/f1", method="DELETE")[1])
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
    old = _load_from(old_path, "cc_proxy_baseline_mcp_gateway")
    assert not hasattr(old, "MCP_GATEWAY")
    old_sent, old_reqs, old_replies = _local_traffic(old, monkeypatch)
    # the one accepted delta: the compiler's trailing newline on the OpenAI user string (ledger concern 1)
    sent = [ps.modulo_stream_usage(b) for b in sent]  # the accepted stream-usage ask (2a09f376), nothing else
    sent = [ps.modulo_compiler_newline(b) if b'"gpt-5"' in b else b for b in sent]
    # unchanged Anthropic requests are forwarded as the client wrote them; the baseline re-serialised them compactly
    assert all(ps.is_client_serialisation(b) for b in sent if b'"claude-' in b)
    old_sent, sent = [ps.modulo_json_whitespace(b) for b in old_sent], [ps.modulo_json_whitespace(b) for b in sent]
    assert (old_sent, old_reqs, old_replies) == (sent, reqs, replies)


# ── performance ──────────────────────────────────────────────────────────────────────────────────────────────────

def _p95(xs):
    xs = sorted(xs)
    return xs[int(0.95 * (len(xs) - 1))]


def test_warm_tools_call_overhead_p95_is_at_most_5_ms(shared, proxy, fake, monkeypatch):
    """The proxy's own time on a warm tools/call (token, policy, probe and session cached): the handler's time for the
    request (body read, authentication, gate, records, the answer written) minus the upstream exchange's (connect to
    the answer read), so the loopback fake's own latency is not counted."""
    s, _, db = shared
    spent = []

    class TimedUpstream(mcp_gateway.Upstream):
        def request(self, *a, **k):
            t0 = time.perf_counter()
            r = super().request(*a, **k)
            close = r.close

            def timed_close():
                if not getattr(r, "_timed", False):
                    r._timed = True
                    spent.append(("upstream", time.perf_counter() - t0))
                close()
            r.close = timed_close
            return r

    monkeypatch.setattr(proxy, "MCP_GATEWAY", _gateway(proxy, db, upstream=TimedUpstream))
    real = proxy.CCProxyHandler._mcp

    def timed_mcp(self, trace, verb):
        t0 = time.perf_counter()
        try:
            return real(self, trace, verb)
        finally:
            spent.append(("handler", time.perf_counter() - t0))
    monkeypatch.setattr(proxy.CCProxyHandler, "_mcp", timed_mcp)
    sid = _init(s, db)
    for _ in range(5):  # warm: probe, session cache, token cache, policy snapshot
        _call(s, db, sid, "create_issue")
    over = []
    for _ in range(300):
        spent.clear()
        status, msgs = _call(s, db, sid, "create_issue")
        assert status == 200 and msgs[0]["result"]["content"][0]["text"] == "called create_issue"
        end = time.monotonic() + 2
        while len(spent) < 2 and time.monotonic() < end:  # the handler finishes just after the answer is sent
            time.sleep(0.001)
        d = dict(spent)
        assert set(d) == {"upstream", "handler"}, spent
        over.append((d["handler"] - d["upstream"]) * 1000)
    p95 = _p95(over)
    print(f"warm tools/call overhead: p50 {sorted(over)[len(over) // 2]:.2f} ms, p95 {p95:.2f} ms")
    assert p95 <= 5.0, p95


def test_exchange_subject_header_reaches_the_gateway_only_as_subject_token(shared, proxy, monkeypatch):
    """OBO Task 3: X-CC-Subject-Token is read before the X-CC-* headers are stripped and handed to the gateway as
    `subject_token`; it is not among the headers the gateway gets (so never forwarded upstream)."""
    s, _, db = shared
    seen = {}

    class Spy:
        def handle(self, verb, server, ident, headers, body, *, trace=None, subject_token=None):
            seen["subject"], seen["headers"] = subject_token, dict(headers)
            return mcp_gateway.Response(200, [("Content-Type", "application/json")], [b"{}"])

    monkeypatch.setattr(proxy, "MCP_GATEWAY", Spy())
    status, _, _ = _req(s, "POST", _path(db), {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                        {**_auth(db), "X-CC-Subject-Token": "subject.jwt.value-77"})
    assert status == 200
    assert seen["subject"] == ["subject.jwt.value-77"]
    assert not any(k.lower() == "x-cc-subject-token" or "subject.jwt.value-77" in v
                   for k, v in seen["headers"].items())
    status, _, _ = _req(s, "POST", _path(db), {"jsonrpc": "2.0", "id": 1, "method": "ping"}, _auth(db))
    assert status == 200 and seen["subject"] == []


def _req_repeated(s, verb, path, headers, repeated, body=None):
    """Like _req, but sends the header `repeated` ((name, [values])) as one line per value."""
    c = http.client.HTTPConnection(*s.addr, timeout=30)
    try:
        raw = None if body is None else json.dumps(body).encode()
        c.putrequest(verb, path)
        for k, v in {"Accept": ACCEPT, **({"Content-Type": "application/json"} if raw is not None else {}), **headers}.items():
            c.putheader(k, v)
        for v in repeated[1]:
            c.putheader(repeated[0], v)
        c.putheader("Content-Length", str(len(raw or b"")))
        c.endheaders(raw)
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()


@pytest.mark.parametrize("verb", ["POST", "GET"])
def test_repeated_subject_header_reaches_the_gateway_as_every_value_and_is_refused(shared, proxy, monkeypatch, verb):
    """The proxy hands the gateway every X-CC-Subject-Token value (never collapses to one), and the gateway refuses
    a repeated subject as exchange_subject_invalid (also covered at Gateway.handle level in test_mcp_gateway.py)."""
    s, _, db = shared
    seen = {}
    real = mcp_gateway.Gateway.__new__(mcp_gateway.Gateway)

    class Spy:
        def handle(self, verb, server, ident, headers, body, *, trace=None, subject_token=None):
            seen["subject"] = subject_token
            ctx = SimpleNamespace(credential_mode="exchange", row={"name": server}, principal_id="dev", trace=None)
            real._verify_subject, real.exchanger = (lambda *a: None), None
            real._record = lambda *a, **k: None
            real._audit = lambda *a, **k: None
            refused = mcp_gateway.Gateway._exchange(real, ctx, headers, subject_token)
            return refused

    monkeypatch.setattr(proxy, "MCP_GATEWAY", Spy())
    status, data = _req_repeated(s, verb, _path(db), _auth(db), ("X-CC-Subject-Token", ["a.b.c-1", "a.b.c-2"]),
                                 {"jsonrpc": "2.0", "id": 1, "method": "ping"} if verb == "POST" else None)
    assert seen["subject"] == ["a.b.c-1", "a.b.c-2"]
    assert status == 403 and json.loads(data)["error"] == "exchange_subject_invalid"
