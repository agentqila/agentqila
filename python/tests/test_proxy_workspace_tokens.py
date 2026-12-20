"""The proxy's identify step (spec 6): workspace tokens are resolved before anything reads the body, refused in the
client's error shape, stripped and replaced by the provider key, and every run they make is attributed to the
token's workspace and principal. Local mode without a token forwards exactly as before. Database tests run on a
scratch Postgres database (never ccdb); two proxy modules on one database are two replicas."""
from __future__ import annotations

import contextlib
import json
import logging
import re
import subprocess
import time
import uuid
from pathlib import Path

import pytest

import proxy_session as ps
from _scratch_pg import POSTGRES_DSN, requires_postgres, scratch_dsn
from context_compiler import catalog, catalog_store as store, identity, workspace_store as ws
from context_compiler.runs import SESSION_HEADERS, child_run_id
from context_compiler.trace import TraceWriter

USERS = [("alice", "admin", True), ("bob", "viewer", True), ("carol", "operator", True)]
SECRET_RE = re.compile(r"ccwt_[0-9a-f]{16}_")
KEYS = {"anthropic": "sk-ant-provider-key-0001", "openai": "sk-openai-provider-key-0001"}
PATHS = {"anthropic": "/v1/messages", "openai": "/v1/chat/completions"}
SESSION_HEADER = SESSION_HEADERS[0]
PROMPT = "Investigate why the release script fails"
TOOLS = [{"name": "Task", "input_schema": {"type": "object"}}]
BASELINE_COMMIT = "8ea2eed"  # proxy/cc_proxy.py before the identify step


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_ws_tokens_test")


def _payload(text="hello", family="anthropic", stream=False):
    if family == "openai":
        return {"model": "gpt-5", "messages": [{"role": "user", "content": text}]}
    return {"model": "claude-opus-5-5", "max_tokens": 64, "stream": stream, "tools": TOOLS,
            "system": "You are Claude Code, Anthropic's official CLI for Claude.",
            "messages": [{"role": "user", "content": text}]}


def _wait(pred, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def _upstream_text():
    """Everything the fake upstream received: methods, paths, header names and values, bodies."""
    parts = [f"{m} {p} " + " ".join(f"{k}: {v}" for k, v in h) for m, p, h in ps.Upstream.requests]
    return "\n".join(parts + [b.decode("utf-8", "replace") for b in ps.Upstream.bodies])


def _headers(i=-1):
    return {k.lower(): v for k, v in ps.Upstream.requests[i][2]}


# ── database helpers ─────────────────────────────────────────────────────────────────────────────────────────────

def _prepare(dsn):
    """Schema, the R2 migration and a second workspace "Team B" (bob a member, its own runs schema)."""
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        ns = store.create_namespace(c, catalog.CAT_DEFAULT, "Team B runs", "alice")
        wsb = ws.create_workspace(c, "Team B", "", [{"catalog": catalog.CAT_DEFAULT, "access": "read_write"}], ns,
                                  ["bob"], [], False, "alice")
        c.commit()
    return {"ws_b": wsb, "ns_b": ns}


def _write(dsn, fn):
    import psycopg
    with psycopg.connect(dsn) as c:
        out = fn(c)
        c.commit()
    return out


def _token(dsn, principal="bob", workspace="ws_default"):
    return _write(dsn, lambda c: ws.create_token(c, workspace, principal, "t", 30, None, actor=principal))["token"]


def _withdraw_and_ack(dsn, fn):
    """Run a withdrawing write, then wait until every live replica acknowledged its epoch (spec 6.4)."""
    import psycopg
    out = _write(dsn, fn)
    epoch = _write(dsn, lambda c: int(c.execute("SELECT epoch FROM cc_auth_meta").fetchone()[0]))
    # wait_for_ack returns as soon as pending is 0, so a generous bound costs nothing when healthy; a 5 s bound made the
    # replica tests fail on a loaded machine (the replicas' poll loops starve), not because an ack was lost.
    ack = identity.wait_for_ack(lambda: psycopg.connect(dsn, autocommit=True), epoch, timeout=30.0)
    assert ack["pending"] == 0, ack
    return out


class DownablePool:
    """A pool whose checkouts fail like an unreachable database while `down` is set."""

    def __init__(self, pool):
        self._pool, self.down, self.conninfo = pool, False, pool.conninfo

    @contextlib.contextmanager
    def connection(self, timeout=None):
        import psycopg
        if self.down:
            raise psycopg.OperationalError("down")
        with self._pool.connection(timeout=timeout) as conn:
            yield conn


@contextlib.contextmanager
def _identifier(dsn, **kw):
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(dsn, min_size=1, max_size=4, open=True)
    wrapped = DownablePool(pool)
    r = identity.WorkspaceTokenResolver(wrapped, mode="shared", dsn=dsn, **kw)
    assert r.listener.wait_healthy(10)
    ident = identity.Identifier([r], wrapped)
    try:
        yield ident
    finally:
        ident.close()
        pool.close()


@pytest.fixture(scope="module")
def db():
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    with scratch_dsn("cc_pxwt") as dsn:
        info = _prepare(dsn)
        with _identifier(dsn) as ident:
            yield {"dsn": dsn, "ident": ident, **info}


@pytest.fixture
def shared(proxy, db, monkeypatch):
    """A shared-mode proxy session over the module database; a fresh limiter and cache per test."""
    r = db["ident"].resolvers[0]
    monkeypatch.setattr(r, "_limiter", catalog.FailureLimiter())
    r.clear_cache()
    monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
    monkeypatch.setattr(proxy, "PROVIDER_KEYS", dict(KEYS))
    monkeypatch.setattr(proxy, "_ATTR_OUTCOMES", {})
    sink = ps.Sink()
    s = ps.start(proxy, monkeypatch, TraceWriter(sink), identity=db["ident"])
    yield s, sink, db
    s.close()
    db["ident"].pool.down = False


# ── local mode without a token: unchanged ────────────────────────────────────────────────────────────────────────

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


LOCAL_CASES = [
    {"x-api-key": "sk-ant-client-key", SESSION_HEADER: "3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c01"},
    {"Authorization": "Bearer sk-ant-oat01-subscription", SESSION_HEADER: "5b1e0c2d-7f3a-4b9c-8d0e-1a2b3c4d5e6f",
     "X-Custom": "kept", "anthropic-beta": "a,b"},
    {},  # no credential: the configured key is added, as before
]


def _local_traffic(mod, monkeypatch):
    sink = ps.Sink()
    pg = ps.FakePg()
    s = ps.start(mod, monkeypatch, TraceWriter(sink), pg=pg)
    monkeypatch.setattr(mod, "API_KEY", "sk-ant-configured")
    monkeypatch.setattr(mod, "run_identity", mod.RunIdentity())
    if hasattr(mod, "INSTALL_MODE"):
        monkeypatch.setattr(mod, "INSTALL_MODE", "local")
    try:
        for i, h in enumerate(LOCAL_CASES):
            assert s.post(_payload(f"local request {i}"), headers=h)[0] == 200
        assert s.get("/v1/models", headers={"x-api-key": "sk-ant-client-key"})[0] == 200
        assert s.settle(len(LOCAL_CASES))
        sent = [(m, p, h) for m, p, h in ps.Upstream.requests]
        runs = [u["run_id"] for u in pg.usage]
        return sent, runs, sink
    finally:
        s.close()
        monkeypatch.undo()


def _normalised(sent):
    # The fake upstream's own port is the only difference between two sessions, and Content-Length: the baseline
    # re-serialised an unchanged body compactly, the current proxy forwards the client's bytes (docs/compatibility.md,
    # "Request bytes"); the length is checked against the body instead (below).
    return [(m, p, [(k, re.sub(r":\d+$", ":PORT", v) if k.lower() == "host" else v) for k, v in h
                    if k.lower() != "content-length"])
            for m, p, h in sent]


def test_local_mode_forwards_an_oddly_formatted_body_unchanged(proxy, monkeypatch):
    """The proxy forwards the client's own bytes when no step edits them: extra whitespace, a tab, a newline, a
    backslash-u escape and a raw UTF-8 character survive; a re-dump (default or compact) would change every one."""
    odd = ('{ "model":"claude-opus-5-5",\n  "max_tokens" : 64 ,"stream":false,\t"tools":[{"name":"Task",'
           '"input_schema":{"type":"object"}}],"messages":[{"role":"user",\n'
           '"content":"caf\u00e9 \u2713  odd"}] }').encode()
    s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()), pg=ps.FakePg())
    monkeypatch.setattr(proxy, "API_KEY", "sk-ant-configured")
    monkeypatch.setattr(proxy, "run_identity", proxy.RunIdentity())
    if hasattr(proxy, "INSTALL_MODE"):
        monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
    try:
        assert s.post(None, headers={"x-api-key": "sk-ant-client-key"}, raw=odd)[0] == 200
        assert ps.Upstream.bodies == [odd]
        assert [v for k, v in ps.Upstream.requests[0][2] if k.lower() == "content-length"] == [str(len(odd))]
    finally:
        s.close()
        monkeypatch.undo()


def test_local_mode_without_a_token_forwards_byte_identical_headers_and_the_same_run_id(proxy, monkeypatch,
                                                                                     tmp_path):
    sent, runs, sink = _local_traffic(proxy, monkeypatch)
    # Request bytes: unchanged requests are forwarded exactly as the client wrote them, Content-Length is their length.
    posted = list(ps.Upstream.bodies)
    assert posted and all(ps.is_client_serialisation(b) for b in posted)
    assert [dict((k.lower(), v) for k, v in h)["content-length"] for m, _, h in sent if m == "POST"] == [str(len(b)) for b in posted]
    # The pre-change header rule: every client header (Host and Content-Length rewritten), Accept-Encoding
    # identity, and x-api-key added only when the client sent no credential.
    first = sent[0][2]
    names = [k.lower() for k, _ in first]
    assert {"content-length", "host", "accept-encoding", "x-custom"} - set(names) == {"x-custom"}
    assert "x-custom" in [k.lower() for k, _ in sent[1][2]]
    assert dict((k.lower(), v) for k, v in first)["x-api-key"] == "sk-ant-client-key"
    assert dict((k.lower(), v) for k, v in sent[1][2])["authorization"] == "Bearer sk-ant-oat01-subscription"
    assert "x-api-key" not in {k.lower() for k, _ in sent[1][2]}
    assert dict((k.lower(), v) for k, v in sent[2][2])["x-api-key"] == "sk-ant-configured"
    assert runs[:2] == [LOCAL_CASES[0][SESSION_HEADER], LOCAL_CASES[1][SESSION_HEADER]]
    assert sink.run_workspaces == [] and not [r for r in sink.rows if r["component"] == "attribution"]
    # Against the proxy as it was before this change: the same bytes upstream and the same run ids.
    try:
        old_src = subprocess.run(["git", "show", f"{BASELINE_COMMIT}:demo/cc_proxy.py"], cwd=ps.DEMO, check=True,
                                 capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("the baseline proxy is not available from git")
    (tmp_path / "proxy").mkdir()
    old_path = tmp_path / "proxy" / "cc_proxy.py"
    old_path.write_text(old_src)
    old = _load_from(old_path, "cc_proxy_baseline_test")
    assert not hasattr(old, "IDENTITY")
    old_sent, old_runs, _ = _local_traffic(old, monkeypatch)
    assert _normalised(old_sent) == _normalised(sent)
    assert [ps.modulo_json_whitespace(b) for b in ps.Upstream.bodies] == [ps.modulo_json_whitespace(b) for b in posted]
    assert old_runs == runs


# ── outcomes (spec 6.3) ──────────────────────────────────────────────────────────────────────────────────────────

class _refusal_shape:
    """A refusal body: `{"error": {type, code, message, request_id}}` (the Anthropic shape keeps its top-level
    `type: error`). The type follows the status (authentication_error only for 401), the code is the reason, the
    message is a sentence and the request id is set; compared with `==` against the parsed body."""

    _TYPES = {"too_many_auth_failures": "rate_limit_error", "run_in_another_workspace": "permission_error",
              "attribution_unavailable": "api_error", "provider_key_missing": "api_error"}

    def __init__(self, family, reason):
        self.family, self.reason = family, reason

    def __eq__(self, body):
        err = body.get("error") or {}
        want = self._TYPES.get(self.reason, "authentication_error")
        if self.family == "openai" and want == "api_error":
            want = "server_error"
        shape_ok = body.get("type") == "error" if self.family != "openai" else "type" not in body
        return (shape_ok and err.get("type") == want and err.get("code") == self.reason and bool(err.get("request_id"))
                and isinstance(err.get("message"), str) and err["message"] != f"AgentQila: {self.reason}")

    def __repr__(self):
        return f"<refusal {self.family} {self.reason}>"


def _setup_case(case, db, proxy, monkeypatch):
    """(headers, expected status, expected reason or None) after preparing the database for `case`."""
    dsn = db["dsn"]
    if case in ("shared_flag_bearer", "shared_flag_no_credential", "client_provider_key",
                "client_provider_key_allowed"):
        allow = case == "client_provider_key_allowed"
        _withdraw_and_ack(dsn, lambda c: ws.put_settings(
            c, {"unattributed_requests": "flag", "allow_client_provider_keys": allow}, "alice"))
    if case == "shared_refuse":
        return {"Authorization": "Bearer sk-ant-oat01-subscription"}, 401, "credential_required"
    if case == "shared_flag_bearer":
        return {"Authorization": "Bearer sk-ant-oat01-subscription"}, 200, None
    if case == "shared_flag_no_credential":
        return {}, 401, "credential_required"
    if case == "client_provider_key":
        return {"x-api-key": "sk-ant-client-key"}, 401, "client_provider_key"
    if case == "client_provider_key_allowed":
        return {"x-api-key": "sk-ant-client-key"}, 200, None
    if case == "valid":
        return {"x-api-key": _token(dsn)}, 200, None
    if case == "malformed":
        return {"x-api-key": "ccwt_not-a-token"}, 401, "invalid_credential"
    if case == "unknown":
        return {"x-api-key": "ccwt_" + "0" * 16 + "_" + "a" * 43}, 401, "invalid_credential"
    if case == "wrong_secret":
        tok = _token(dsn)
        return {"x-api-key": tok[:22] + ("A" if tok[22] != "A" else "B") + tok[23:]}, 401, "invalid_credential"
    if case == "revoked":
        tok = _token(dsn)
        _withdraw_and_ack(dsn, lambda c: ws.revoke_token(c, tok[5:21], "alice", "test"))
        return {"x-api-key": tok}, 401, "token_revoked"
    if case == "expired":
        tok = _token(dsn)
        _write(dsn, lambda c: c.execute("UPDATE cc_workspace_tokens SET expires_at = NOW() - INTERVAL '1 day' "
                                        "WHERE token_id = %s", (tok[5:21],)))
        return {"x-api-key": tok}, 401, "token_expired"
    if case == "disabled":
        user = "u" + uuid.uuid4().hex[:8]
        _write(dsn, lambda c: (ws.mirror_users(c, [(user, "viewer", True)], complete=False),
                               ws.set_member(c, "ws_default", user, "user", "alice")))
        tok = _token(dsn, user)
        _withdraw_and_ack(dsn, lambda c: ws.set_principal_status(c, user, "disabled", "alice"))
        return {"x-api-key": tok}, 401, "principal_disabled"
    if case == "not_a_member":
        user = "u" + uuid.uuid4().hex[:8]
        _write(dsn, lambda c: (ws.mirror_users(c, [(user, "viewer", True)], complete=False),
                               ws.set_member(c, db["ws_b"], user, "user", "alice")))
        tok = _token(dsn, user, db["ws_b"])
        _withdraw_and_ack(dsn, lambda c: ws.remove_member(c, db["ws_b"], user, "alice"))
        return {"x-api-key": tok}, 401, "not_a_member"
    if case == "archived":
        wid = _write(dsn, lambda c: ws.create_workspace(c, "Archived " + uuid.uuid4().hex[:6], "", [], None,
                                                        ["carol"], [], False, "alice"))
        tok = _token(dsn, "carol", wid)
        _withdraw_and_ack(dsn, lambda c: ws.update_workspace(c, wid, "alice", status="archived"))
        return {"x-api-key": tok}, 401, "workspace_archived"
    if case == "ambiguous":
        return {"x-api-key": _token(dsn), "X-CC-Token": _token(dsn)}, 401, "ambiguous_credential"
    if case == "provider_key_missing":
        monkeypatch.setattr(proxy, "PROVIDER_KEYS", {"anthropic": "", "openai": ""})
        return {"x-api-key": _token(dsn)}, 503, "provider_key_missing"
    if case == "database_down":
        tok = _token(dsn)
        db["ident"].pool.down = True
        return {"x-api-key": tok}, 503, "attribution_unavailable"
    if case == "no_db_proxy":
        tok = _token(dsn)
        monkeypatch.setattr(proxy, "IDENTITY", None)
        monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
        return {"x-api-key": tok}, 503, "attribution_unavailable"
    raise AssertionError(case)


CASES = ["shared_refuse", "shared_flag_bearer", "shared_flag_no_credential", "client_provider_key",
         "client_provider_key_allowed", "valid", "malformed", "unknown", "wrong_secret", "revoked", "expired",
         "disabled", "not_a_member", "archived", "ambiguous", "provider_key_missing", "database_down", "no_db_proxy"]


@requires_postgres
@pytest.mark.parametrize("family", ["anthropic", "openai"])
@pytest.mark.parametrize("case", CASES)
def test_each_outcome_row(shared, proxy, monkeypatch, case, family):
    s, sink, db = shared
    try:
        headers, status, reason = _setup_case(case, db, proxy, monkeypatch)
        got, body, resp_headers = s.post(_payload(family=family), headers=headers, path=PATHS[family], full=True)
        assert got == status, (case, body)
        if reason is None:
            assert len(ps.Upstream.requests) == 1
            assert not SECRET_RE.search(_upstream_text())
        else:
            assert json.loads(body) == _refusal_shape(family, reason)
            assert ps.Upstream.requests == [] and ps.Upstream.bodies == []  # nothing reached upstream
            assert s.settle(1)
            steps = [r for r in sink.rows if r["component"] == "attribution"]
            assert [(r["action"], json.loads(r["detail"])["reason"]) for r in steps] == [("blocked", reason)]
            assert "Retry-After" not in resp_headers
    finally:
        db["ident"].pool.down = False
        if case.startswith(("shared_flag", "client_provider")):
            _withdraw_and_ack(db["dsn"], lambda c: ws.put_settings(
                c, {"unattributed_requests": "refuse", "allow_client_provider_keys": False}, "alice"))


@requires_postgres
@pytest.mark.parametrize("family", ["anthropic", "openai"])
def test_the_21st_failure_from_one_address_is_429_with_retry_after(shared, family):
    s, _, _ = shared
    for _ in range(20):
        assert s.post(_payload(family=family), headers={"x-api-key": "ccwt_bad"}, path=PATHS[family])[0] == 401
    status, body, headers = s.post(_payload(family=family), headers={"x-api-key": "ccwt_bad"}, path=PATHS[family],
                                   full=True)
    assert status == 429 and headers.get("Retry-After") == "60"
    assert json.loads(body) == _refusal_shape(family, "too_many_auth_failures")
    assert ps.Upstream.requests == []


@requires_postgres
def test_a_flagged_unattributed_request_is_recorded_in_ws_default(shared):
    s, sink, db = shared
    _withdraw_and_ack(db["dsn"], lambda c: ws.put_settings(c, {"unattributed_requests": "flag"}, "alice"))
    try:
        assert s.post(_payload(), headers={"Authorization": "Bearer sk-ant-oat01-sub",
                                           SESSION_HEADER: str(uuid.uuid4())})[0] == 200
        assert s.settle(1)
        (row,) = sink.run_workspaces
        assert (row["workspace"], row["unattributed"], row["principal"], row["credential"]) == (
            "ws_default", True, None, None)
        assert _headers()["authorization"] == "Bearer sk-ant-oat01-sub"
    finally:
        _withdraw_and_ack(db["dsn"], lambda c: ws.put_settings(c, {"unattributed_requests": "refuse"}, "alice"))


# ── stripping and injection ──────────────────────────────────────────────────────────────────────────────────────

@requires_postgres
def test_a_valid_token_is_stripped_and_the_provider_key_injected(shared):
    s, _, db = shared
    tok = _token(db["dsn"])
    for headers in ({"x-api-key": tok}, {"Authorization": f"Bearer {tok}"}, {"X-CC-Token": tok},
                    {"x-api-key": tok, "X-CC-Token": tok}):
        ps.Upstream.requests.clear()
        assert s.post(_payload(), headers=headers)[0] == 200
        h = _headers()
        assert h["x-api-key"] == KEYS["anthropic"] and "authorization" not in h and "x-cc-token" not in h
        assert not SECRET_RE.search(_upstream_text()) and "ccwt_" not in _upstream_text()
    ps.Upstream.requests.clear()
    assert s.post(_payload(family="openai"), headers={"Authorization": f"Bearer {tok}"},
                  path="/v1/chat/completions")[0] == 200
    h = _headers()
    assert h["authorization"] == f"Bearer {KEYS['openai']}" and "x-api-key" not in h
    ps.Upstream.requests.clear()
    # A client's own provider key next to a token is replaced, never forwarded.
    assert s.post(_payload(), headers={"x-api-key": "sk-ant-client", "X-CC-Token": tok})[0] == 200
    assert _headers()["x-api-key"] == KEYS["anthropic"]
    for method in ("GET", "DELETE"):
        ps.Upstream.requests.clear()
        assert s.get("/v1/files/file_1", headers={"x-api-key": tok}, method=method)[0] == 200
        assert _headers()["x-api-key"] == KEYS["anthropic"] and "ccwt_" not in _upstream_text()
        ps.Upstream.requests.clear()
        status, body = s.get("/v1/files/file_1", headers={"x-api-key": "ccwt_bad"}, method=method)
        assert status == 401 and ps.Upstream.requests == []
        assert json.loads(body) == _refusal_shape("anthropic", "invalid_credential")


@requires_postgres
def test_x_cc_token_with_a_subscription_bearer_keeps_the_bearer(shared):
    s, sink, db = shared
    tok = _token(db["dsn"])
    assert s.post(_payload(), headers={"X-CC-Token": tok, "Authorization": "Bearer sk-ant-oat01-subscription",
                                       SESSION_HEADER: str(uuid.uuid4())})[0] == 200
    h = _headers()
    assert h["authorization"] == "Bearer sk-ant-oat01-subscription"
    assert "x-cc-token" not in h and "x-api-key" not in h
    assert s.settle(1)
    (row,) = sink.run_workspaces
    assert (row["workspace"], row["principal"], row["credential"]) == ("ws_default", "bob", tok[5:21])


# ── attribution ──────────────────────────────────────────────────────────────────────────────────────────────────

def _spawn_reply(tool_id):
    return {**ps.REPLY, "content": [{"type": "tool_use", "id": tool_id, "name": "Task",
                                      "input": {"description": "investigate", "prompt": PROMPT,
                                                "subagent_type": "general-purpose"}}],
            "stop_reason": "tool_use"}


@requires_postgres
def test_every_token_request_is_attributed_and_subagents_follow_the_root(proxy, monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    with scratch_dsn("cc_pxwt") as dsn:
        info = _prepare(dsn)
        tok_b = _token(dsn, "bob", info["ws_b"])
        tok_d = _token(dsn, "carol", "ws_default")
        sessions = [(str(uuid.uuid4()), tok_b, info["ws_b"], "bob", info["ns_b"]),
                    (str(uuid.uuid4()), tok_d, "ws_default", "carol", catalog.NS_DEFAULT),
                    (str(uuid.uuid4()), tok_b, info["ws_b"], "bob", info["ns_b"])]
        pg = PostgresSink(dsn)
        monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
        monkeypatch.setattr(proxy, "PROVIDER_KEYS", dict(KEYS))
        monkeypatch.setattr(proxy, "run_identity", proxy.RunIdentity())
        with _identifier(dsn) as ident:
            s = ps.start(proxy, monkeypatch, TraceWriter(pg), pg=pg, identity=ident)
            try:
                sent = 0
                # Session 0 spawns a subagent: its first request returns a Task call, then the subagent asks.
                ps.Upstream.next_json.append(_spawn_reply("toolu_W1"))
                sid, tok = sessions[0][:2]
                assert s.post(_payload("plan the release"), headers={"x-api-key": tok, SESSION_HEADER: sid})[0] == 200
                assert s.post(_payload(PROMPT), headers={"x-api-key": tok, SESSION_HEADER: sid})[0] == 200
                sent += 2
                for i in range(48):
                    sid, tok = sessions[i % 3][:2]
                    assert s.post(_payload(f"request {i}"), headers={"x-api-key": tok, SESSION_HEADER: sid})[0] == 200
                    sent += 1
                assert sent == 50 and s.settle(50, timeout=30)
                assert pg.flush(10)
            finally:
                s.close()
        with psycopg.connect(dsn) as c:
            req_runs = c.execute("SELECT DISTINCT request_id::text, run_id::text FROM cc_trace_steps "
                                 "WHERE run_id IS NOT NULL").fetchall()
            parents = dict(c.execute("SELECT run_id::text, parent_run_id::text FROM cc_runs").fetchall())
            attributed = {r: (w, p, cr) for r, w, p, cr in c.execute(
                "SELECT run_id::text, workspace_id, principal_id, credential_id FROM cc_run_workspaces").fetchall()}
            namespaces = {r: (n, b) for r, n, b in c.execute(
                "SELECT run_id::text, namespace_id, assigned_by FROM cc_run_namespaces").fetchall()}
        pg.close()
    assert len({r for r, _ in req_runs}) == 50
    def root(run_id):
        while parents.get(run_id):
            run_id = parents[run_id]
        return run_id

    roots = {root(run) for _, run in req_runs}
    subagents = {run for _, run in req_runs if parents.get(run)}
    assert len(subagents) == 1 and len(roots) == 3
    assert not subagents & set(attributed)  # subagents write nothing: they follow their root
    for _, run in req_runs:  # 100 % of the requests: their root run carries the token's workspace and principal
        assert root(run) in attributed
    expected = {(wid, p, tok[5:21]) for _, tok, wid, p, _ in sessions}
    assert set(attributed.values()) == expected
    for r, (wid, p, cred) in attributed.items():
        ns = info["ns_b"] if wid == info["ws_b"] else catalog.NS_DEFAULT
        assert namespaces[r] == (ns, f"token:{cred}")
    (child,) = subagents
    sid0 = sessions[0][0]
    assert parents[child] == root(child) and child != child_run_id(sid0, "toolu_W1")  # workspace-scoped (5.5)
    assert sid0 not in attributed  # a non-default workspace never uses the raw session id as its run


@requires_postgres
def test_a_session_id_attributed_to_another_workspace_is_refused(shared):
    """Task 3 open item: default-workspace run ids are the raw session id, so a ws_default (or flagged) client that
    sends another workspace's run id as its session id is refused, never added to that run."""
    s, sink, db = shared
    tok_b, tok_d = _token(db["dsn"], "bob", db["ws_b"]), _token(db["dsn"], "carol")
    assert s.post(_payload(), headers={"x-api-key": tok_b, SESSION_HEADER: str(uuid.uuid4())})[0] == 200
    assert s.settle(1)
    (row,) = sink.run_workspaces
    foreign_run = row["run_id"]
    # In production the trace writer's PostgresSink writes this row; this session's sink is in memory.
    _write(db["dsn"], lambda c: ws.attribute_run(c, row))
    ps.Upstream.requests.clear()
    status, body = s.post(_payload(), headers={"x-api-key": tok_d, SESSION_HEADER: foreign_run})
    assert status == 403 and json.loads(body) == _refusal_shape("anthropic", "run_in_another_workspace")
    assert ps.Upstream.requests == []
    _withdraw_and_ack(db["dsn"], lambda c: ws.put_settings(c, {"unattributed_requests": "flag"}, "alice"))
    try:
        status, _ = s.post(_payload(), headers={"Authorization": "Bearer sk-ant-oat01-sub",
                                                SESSION_HEADER: foreign_run})
        assert status == 403 and ps.Upstream.requests == []
    finally:
        _withdraw_and_ack(db["dsn"], lambda c: ws.put_settings(c, {"unattributed_requests": "refuse"}, "alice"))
    # The owner's own session keeps working, and an unrelated session of the default workspace too.
    assert s.post(_payload(), headers={"x-api-key": tok_d, SESSION_HEADER: str(uuid.uuid4())})[0] == 200


@requires_postgres
def test_a_refused_cross_workspace_request_is_not_counted_in_that_run(shared, proxy):
    """The run check resolves without counting: the refused request leaves the other workspace's run tracker state
    (requests, turn numbering) as it was."""
    s, sink, db = shared
    tok_b, tok_d = _token(db["dsn"], "bob", db["ws_b"]), _token(db["dsn"], "carol")
    assert s.post(_payload(), headers={"x-api-key": tok_b, SESSION_HEADER: str(uuid.uuid4())})[0] == 200
    assert s.settle(1)
    row = sink.run_workspaces[-1]
    _write(db["dsn"], lambda c: ws.attribute_run(c, row))
    foreign = row["run_id"]

    def turn():
        data = _payload("a different prompt from another workspace")
        return proxy.run_identity.resolve([(SESSION_HEADER, foreign)], data,
                                          proxy.RunTracker._conv_key(data["messages"]), count=False).turn_seq
    before = turn()
    status, _ = s.post(_payload("a different prompt from another workspace"),
                       headers={"x-api-key": tok_d, SESSION_HEADER: foreign})
    assert status == 403
    assert turn() == before


@requires_postgres
def test_a_resolver_exception_fails_closed(shared, proxy, monkeypatch):
    s, _, db = shared

    def boom(*a, **k):
        raise RuntimeError("resolver bug")
    monkeypatch.setattr(db["ident"], "resolve", boom)
    for family in ("anthropic", "openai"):
        status, body = s.post(_payload(family=family), headers={"x-api-key": _token(db["dsn"])}, path=PATHS[family])
        assert status == 503 and json.loads(body) == _refusal_shape(family, "attribution_unavailable")
    assert ps.Upstream.requests == []


def test_a_token_shaped_value_outside_the_token_headers_is_never_forwarded(proxy, monkeypatch):
    """Local mode, no database: a ccwt_ value under another scheme, another header or another case is refused
    (invalid_credential), on POST, GET and DELETE; nothing reaches upstream."""
    sink = ps.Sink()
    s = ps.start(proxy, monkeypatch, TraceWriter(sink))
    monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
    secret = "ccwt_" + "ab" * 8 + "_" + "c" * 43
    try:
        for h in ({"Authorization": "Token " + secret}, {"X-Other": secret}, {"x-api-key": secret.upper()},
                  {"Authorization": "Basic " + secret.upper()}):
            status, body = s.post(_payload(), headers=h)
            assert status == 401 and json.loads(body) == _refusal_shape("anthropic", "invalid_credential"), h
            assert s.get("/v1/models", headers=h)[0] == 401
            assert s.get("/v1/files/file_1", headers=h, method="DELETE")[0] == 401
        assert ps.Upstream.requests == []
    finally:
        s.close()


@requires_postgres
def test_a_valid_token_strips_every_copy_in_any_case(shared):
    s, _, db = shared
    tok = _token(db["dsn"])
    assert s.post(_payload(), headers={"x-api-key": tok, "X-Copy": tok.upper(), "X-CC-Token": tok})[0] == 200
    assert s.get("/v1/models", headers={"Authorization": "bearer " + tok, "X-Copy": tok.upper()})[0] == 200
    assert not re.search(r"ccwt_", _upstream_text(), re.IGNORECASE)


def test_the_auth_listener_is_quiet_and_backs_off_while_failing(caplog):
    """Missing R2 tables (or a database that keeps failing): one warning per spell, not one per second, and
    reconnects back off."""
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    with scratch_dsn("cc_pxquiet") as dsn:  # no R2 tables: every keepalive fails
        caplog.set_level(logging.DEBUG, logger="context_compiler.identity")
        lst = identity.AuthListener(dsn, "px_quiet", lambda: None, reconnect_s=0.05)
        try:
            time.sleep(1.5)
        finally:
            lst.close()
        failures = [r for r in caplog.records if "auth listener" in r.getMessage()]
        warnings = [r for r in failures if r.levelno >= logging.WARNING]
        assert len(warnings) == 1, [r.getMessage() for r in warnings]
        assert 2 <= len(failures) <= 6  # 0.05 s doubling: ~5 attempts in 1.5 s, not 30
        assert not lst.healthy()


# ── revocation across replicas ───────────────────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def replicas():
    return ps.load_proxy("cc_proxy_replica_1"), ps.load_proxy("cc_proxy_replica_2")


WITHDRAWALS = ["revoke", "member_removal", "group_member_removal", "disable", "archive"]


@requires_postgres
@pytest.mark.parametrize("withdrawal", WITHDRAWALS)
def test_revoke_two_replicas(replicas, withdrawal):
    with scratch_dsn("cc_pxrep") as dsn:
        info = _prepare(dsn)
        user = "dave"
        wid = info["ws_b"]
        group = None

        def setup(c):
            nonlocal group
            ws.mirror_users(c, [(user, "viewer", True)], complete=False)
            if withdrawal == "group_member_removal":
                group = ws.create_group(c, "Team B people", "alice")
                ws.add_group_member(c, group, user, "alice")
                ws.set_member(c, wid, group, "user", "alice")
            else:
                ws.set_member(c, wid, user, "user", "alice")

        _write(dsn, setup)
        tok = _token(dsn, user, wid)
        expected = {"revoke": "token_revoked", "member_removal": "not_a_member",
                    "group_member_removal": "not_a_member", "disable": "principal_disabled",
                    "archive": "workspace_archived"}[withdrawal]
        mp = pytest.MonkeyPatch()
        sessions, stack = [], contextlib.ExitStack()
        try:
            for mod in replicas:
                ident = stack.enter_context(_identifier(dsn))
                mp.setattr(mod, "INSTALL_MODE", "shared")
                mp.setattr(mod, "PROVIDER_KEYS", dict(KEYS))
                sessions.append((mod, ps.start(mod, mp, TraceWriter(ps.Sink()), identity=ident), ident))
            for _, s, ident in sessions:  # warm both caches: the second request is a cache hit
                assert s.post(_payload(), headers={"x-api-key": tok})[0] == 200
                assert s.post(_payload(), headers={"x-api-key": tok})[0] == 200
                assert ident.resolvers[0].status()["cache_hits"] >= 1
            fn = {"revoke": lambda c: ws.revoke_token(c, tok[5:21], "alice", "test"),
                  "member_removal": lambda c: ws.remove_member(c, wid, user, "alice"),
                  "group_member_removal": lambda c: ws.remove_group_member(c, group, user, "alice"),
                  "disable": lambda c: ws.set_principal_status(c, user, "disabled", "alice"),
                  "archive": lambda c: ws.update_workspace(c, wid, "alice", status="archived")}[withdrawal]
            _withdraw_and_ack(dsn, fn)  # returns only with pending: 0
            for _, s, _ in sessions:  # the very next request is refused on both replicas
                status, body = s.post(_payload(), headers={"x-api-key": tok})
                assert status == 401 and json.loads(body) == _refusal_shape("anthropic", expected), withdrawal
        finally:
            for _, s, _ in sessions:
                s.close()
            mp.undo()
            stack.close()


@requires_postgres
def test_listener_loss_bypasses_the_cache(proxy, monkeypatch):
    import psycopg
    with scratch_dsn("cc_pxll") as dsn:
        _prepare(dsn)
        tok = _token(dsn)
        monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
        monkeypatch.setattr(proxy, "PROVIDER_KEYS", dict(KEYS))
        with _identifier(dsn, reconnect_s=60.0) as ident:
            s = ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()), identity=ident)
            try:
                r = ident.resolvers[0]
                assert s.post(_payload(), headers={"x-api-key": tok})[0] == 200
                assert s.post(_payload(), headers={"x-api-key": tok})[0] == 200
                assert r.status()["cache_hits"] >= 1
                pid = r.listener.backend_pid()
                _write(dsn, lambda c: c.execute("SELECT pg_terminate_backend(%s)", (pid,)))
                assert _wait(lambda: not r.listener.healthy())
                # Revoked behind the listener's back (no notification reaches it): only a lookup can see it.
                with psycopg.connect(dsn, autocommit=True) as c:
                    c.execute("UPDATE cc_workspace_tokens SET revoked_at = NOW() WHERE token_id = %s", (tok[5:21],))
                status, body = s.post(_payload(), headers={"x-api-key": tok})
                assert status == 401 and json.loads(body) == _refusal_shape("anthropic", "token_revoked")
            finally:
                s.close()


# ── no secret anywhere ───────────────────────────────────────────────────────────────────────────────────────────

@requires_postgres
def test_no_token_secret_reaches_upstream_logs_traces_or_tables(proxy, monkeypatch, caplog):
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    caplog.set_level(logging.DEBUG)
    with scratch_dsn("cc_pxns") as dsn:
        info = _prepare(dsn)
        good, other = _token(dsn, "bob", info["ws_b"]), _token(dsn)
        revoked = _token(dsn)
        _write(dsn, lambda c: ws.revoke_token(c, revoked[5:21], "alice", "test"))
        wrong = good[:22] + ("A" if good[22] != "A" else "B") + good[23:]
        pg = PostgresSink(dsn)
        monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
        monkeypatch.setattr(proxy, "PROVIDER_KEYS", dict(KEYS))
        writer = TraceWriter(pg)
        with _identifier(dsn) as ident:
            s = ps.start(proxy, monkeypatch, writer, pg=pg, identity=ident)
            try:
                n = 0
                for headers in ({"x-api-key": good}, {"Authorization": f"Bearer {good}"}, {"X-CC-Token": good},
                                {"x-api-key": wrong}, {"x-api-key": revoked}, {"x-api-key": good, "X-CC-Token": other},
                                {"x-api-key": "ccwt_" + good[5:21] + "_"}, {}):
                    for stream in (False, True):
                        s.post(_payload(f"secret check {n}", stream=stream),
                               headers={**headers, SESSION_HEADER: str(uuid.uuid4())})
                        n += 1
                s.post(_payload(family="openai"), headers={"Authorization": f"Bearer {good}"},
                       path="/v1/chat/completions")
                s.get("/v1/models", headers={"x-api-key": good})
                assert s.settle(n + 1, timeout=30)
                assert pg.flush(10)
                upstream = _upstream_text()
            finally:
                s.close()
            identity.close_auth_events(ident.pool)
        assert len(ps.Upstream.requests) > 0 and KEYS["anthropic"] in upstream
        assert not SECRET_RE.search(upstream)
        assert not SECRET_RE.search(caplog.text)
        with psycopg.connect(dsn) as c:
            assert c.execute("SELECT COUNT(*) FROM cc_trace_steps WHERE component = 'attribution'").fetchone()[0]
            assert c.execute("SELECT COALESCE(SUM(count), 0) FROM cc_auth_events").fetchone()[0] > 0
            cols = c.execute("""SELECT table_name, column_name FROM information_schema.columns
                                WHERE table_schema = 'public'
                                  AND data_type IN ('text', 'character varying', 'character', 'jsonb', 'json')
                             """).fetchall()
            hits = []
            for table, col in cols:
                n_hits = c.execute(f'SELECT COUNT(*) FROM "{table}" WHERE "{col}"::text ~ %s',
                                   (SECRET_RE.pattern,)).fetchone()[0]
                if n_hits:
                    hits.append((table, col, n_hits))
            assert hits == []
        pg.close()


# ── status and start ─────────────────────────────────────────────────────────────────────────────────────────────

def test_status_reports_attribution_without_a_database(proxy, monkeypatch):
    sink = ps.Sink()
    monkeypatch.setattr(proxy, "_ATTR_OUTCOMES", {})
    s = ps.start(proxy, monkeypatch, TraceWriter(sink))
    try:
        assert s.post(_payload(), headers={"x-api-key": "ccwt_" + "1" * 16 + "_" + "b" * 43})[0] == 503
        status, body = s.get("/__cc_status")
        assert status == 200
        att = json.loads(body)["attribution"]
        assert att == {"mode": proxy.INSTALL_MODE, "outcomes": {"attribution_unavailable": 1}, "cache_hits": 0,
                       "listener_ok": False, "auth_epoch": None, "listener": None}
    finally:
        s.close()


@requires_postgres
def test_status_reports_attribution(shared):
    s, _, db = shared
    tok = _token(db["dsn"])
    assert s.post(_payload(), headers={"x-api-key": tok})[0] == 200
    assert s.post(_payload(), headers={"x-api-key": tok})[0] == 200
    assert s.post(_payload(), headers={"x-api-key": "ccwt_bad"})[0] == 401
    assert s.post(_payload(), headers={})[0] == 401
    status, body = s.get("/__cc_status")
    att = json.loads(body)["attribution"]
    assert att["mode"] == "shared" and att["listener_ok"] is True and att["auth_epoch"] >= 1
    assert att["listener"]["healthy"] is True and att["listener"]["seconds_since_ok"] < 5.0
    assert att["outcomes"]["allowed"] >= 2 and att["outcomes"]["invalid_credential"] >= 1
    assert att["outcomes"]["credential_required"] >= 1 and att["cache_hits"] >= 1
    assert "ccwt_" not in body.decode()


def test_shared_mode_without_a_database_refuses_to_start(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
    monkeypatch.setattr(proxy, "IDENTITY", None)
    with pytest.raises(SystemExit) as e:
        proxy.main()
    assert "Shared mode needs a database" in str(e.value)
    monkeypatch.setattr(proxy, "INSTALL_MODE", None)
    monkeypatch.setattr(proxy, "_INSTALL_MODE_ERROR", "local off loopback")
    with pytest.raises(SystemExit):
        proxy.main()


def test_install_mode_and_provider_keys_from_config(proxy, tmp_path):
    assert proxy._install_mode({"CC_PROXY_HOST": "127.0.0.1"}) == ("local", None)
    assert proxy._install_mode({"CC_PROXY_HOST": "0.0.0.0"})[0] == "shared"
    import os
    old = os.environ.get("CC_INSTALL_MODE")
    os.environ["CC_INSTALL_MODE"] = "local"
    try:
        mode, why = proxy._install_mode({"CC_PROXY_HOST": "0.0.0.0"})
        assert mode is None and "loopback" in why
    finally:
        if old is None:
            os.environ.pop("CC_INSTALL_MODE", None)
        else:
            os.environ["CC_INSTALL_MODE"] = old
    key_file = tmp_path / "anthropic.key"
    key_file.write_text("sk-ant-from-file\n")
    env = {"ANTHROPIC_API_KEY": "sk-ant-env", "OPENAI_API_KEY": "sk-oa-env", "TEAM_OPENAI": "sk-oa-team"}
    assert proxy._provider_keys(None, env) == {"anthropic": "sk-ant-env", "openai": "sk-oa-env"}
    assert proxy._provider_keys({"anthropic": {"file": str(key_file)}, "openai": {"env": "TEAM_OPENAI"}}, env) == {
        "anthropic": "sk-ant-from-file", "openai": "sk-oa-team"}
    assert proxy._path_family("/v1/chat/completions") == "openai"
    assert proxy._path_family("/v1/messages?beta=true") == "anthropic"
