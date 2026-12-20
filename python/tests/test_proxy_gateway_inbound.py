"""C3 R3 gateways, inbound (plan 2026-10-22-c3-r3-gateways G9-G15, G26): AgentQila behind a LiteLLM or
Portkey gateway (the Task 5 fakes), which calls AQ as its provider with a `gateway_key`. Each G13 refusal with its
status and the client family's body (never the reason), nothing of a refused call reaching the provider; the three
identity modes attributing runs and budget charges to the right workspace and principal; access as the intersection of
the person and the gateway service principal; revocation, expiry and CIDRs; assertion replay (sequential and
concurrent) and the LiteLLM hook; relays (AQ -> gateway -> AQ) charged once, a forged, stale or reused hop marker
charged again. Database tests run on scratch Postgres databases (never ccdb)."""
from __future__ import annotations

import contextlib
import json
import threading
import time
import types
import uuid

import pytest

import proxy_session as ps
from _scratch_pg import POSTGRES_DSN, scratch_dsn
from context_compiler import catalog
from context_compiler import catalog_store as store
from context_compiler import gateway_core, gateway_inbound as gi, gateway_store as gs, gateway_upstream as gu
from context_compiler import identity, idp_store, tool_access
from context_compiler import tool_access_store as tas
from context_compiler import workspace_store as ws
from context_compiler.integrations import litellm_gateway as lg
from context_compiler.runs import SESSION_HEADERS
from context_compiler.trace import TraceWriter
from fake_gateways import FakeLiteLLM, FakePortkey, hget

USERS = [("alice", "admin", True), ("fin", "viewer", True), ("sup", "viewer", True), ("pat", "viewer", True)]
KEYS = {"anthropic": "sk-ant-provider-key-0001", "openai": "sk-openai-provider-key-0001"}
ASSERT_SECRET = "assertion-secret-for-tests-0123456789abcdef"
HOP_SECRET = "hop-key-for-tests-only-0123456789abcdef"
SECRETS = {"CC_GW_SECRET_ASSERT": ASSERT_SECRET, "CC_GW_SECRET_WEAK": "short-secret",
           "CC_GW_SECRET_LL_DEFAULT": "sk-gw-ll-default"}
SESSION = SESSION_HEADERS[0]
SONNET = "claude-sonnet-4-5"
CLIENT_KEY = "sk-client-0001"


# ── the world ────────────────────────────────────────────────────────────────────────────────────────────────────

def _write(dsn, fn):
    import psycopg
    with psycopg.connect(dsn) as c:
        out = fn(c)
        c.commit()
    return out


def _world(dsn):
    """Finance (fin, pat and the gateway service principal) and Support (sup). Tools: person_tool (granted to fin
    only), sp_tool (to the gateway SP only), both_tool (to both). Tokens for fin, sup, pat; an sp_access token of
    another service principal; unattributed requests flagged."""
    def build(c):
        from context_compiler.metrics.postgres import SCHEMA_SQL
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        ns = {n: store.create_namespace(c, catalog.CAT_DEFAULT, f"{n} tools", "alice") for n in ("person", "sp", "both")}
        bind = [{"catalog": catalog.CAT_DEFAULT, "access": "read_write"}]
        wf = ws.create_workspace(c, "Finance", "", bind, None, ["fin", "pat"], [], False, "alice")
        wsup = ws.create_workspace(c, "Support", "", bind, None, ["sup"], [], False, "alice")
        sp = idp_store.create_service_principal(c, "gateway sp", "alice")["principal_id"]
        other_sp = idp_store.create_service_principal(c, "other sp", "alice")["principal_id"]
        ws.set_member(c, wf, sp, "user", "alice")
        ws.set_member(c, wf, other_sp, "user", "alice")
        for n in ("person", "sp", "both"):
            tas.register_tool(c, ns[n], "tool", f"{n}_tool", "", "alice")
        store.set_grant(c, "fin", ns["person"], "read", "alice")
        store.set_grant(c, "fin", ns["both"], "read", "alice")
        store.set_grant(c, sp, ns["sp"], "read", "alice")
        store.set_grant(c, sp, ns["both"], "read", "alice")
        ws.put_settings(c, {"unattributed_requests": "flag", "allow_client_provider_keys": False}, "alice")
        tokens = {u: ws.create_token(c, w, u, "t", 30, None, actor=u)["token"]
                  for u, w in (("fin", wf), ("sup", wsup), ("pat", wf))}
        tokens["other_sp"] = ws.create_token(c, wf, other_sp, "t", None, None, actor="alice", kind="sp_access",
                                             expires_minutes=60)["token"]
        return {"fin": wf, "sup": wsup, "sp": sp, "tokens": tokens}
    return _write(dsn, build)


@contextlib.contextmanager
def _replica(dsn):
    """One proxy replica's database side: its own pool, resolver (with listener), Identifier and ToolAccess."""
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(dsn, min_size=1, max_size=6, open=True)
    r = identity.WorkspaceTokenResolver(pool, mode="shared", dsn=dsn)
    assert r.listener.wait_healthy(10)
    ident = identity.Identifier([r], pool)
    ta = tool_access.ToolAccess(pool, r.listener, mode="shared")
    try:
        yield types.SimpleNamespace(pool=pool, resolver=r, ident=ident, ta=ta, listener=r.listener)
    finally:
        ta.close()
        ident.close()
        pool.close()


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_gateway_inbound_test")


@pytest.fixture(scope="module")
def proxy_b():
    return ps.load_proxy("cc_proxy_gateway_inbound_test_b")


@pytest.fixture(scope="module")
def db():
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    with scratch_dsn("cc_pxgi") as dsn:
        info = _world(dsn)
        with _replica(dsn) as rep:
            yield {"dsn": dsn, "rep": rep, **info}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv(gs.LOOPBACK_ENV, "1")


class StubBudgets:
    """The budget book as the proxy sees it: allows, records every check and charge."""

    book = None

    def __init__(self):
        self.checks, self.charges = [], []

    def check(self, workspace):
        self.checks.append(workspace)
        return {"action": "allow", "reason": "no_budget", "workspace": workspace, "first": False}

    def count(self, workspace, outcome):
        pass

    def charge(self, workspace, model, usage):
        self.charges.append((workspace, model, dict(usage)))
        return {"ok": True}

    def status(self):
        return {"enabled": True}


def _register(db, kind="litellm", mode="gateway_only", base_url="http://127.0.0.1:9", issue=True, **fields):
    """The install's one inbound gateway (every earlier one deleted, which revokes its keys) and a key in Finance."""
    if mode == "asserted":
        fields.setdefault("assertion_secret_ref", "env:CC_GW_SECRET_ASSERT")

    def go(c):
        for g in gs.list_gateways(c):
            gs.delete_gateway(c, g["gateway_id"], "alice")
        gid = gs.create_gateway(c, "org_default", {"name": f"{kind} in", "kind": kind, "base_url": base_url,
                                                   "inbound": True, "inbound_identity": mode,
                                                   "principal_id": db["sp"], **fields}, "alice")
        key = gs.issue_gateway_key(c, gid, db["fin"], "k", "alice") if issue else None
        return gid, key
    return _write(db["dsn"], go)


def _update(db, gid, changes):
    _write(db["dsn"], lambda c: gs.update_gateway(c, gid, changes, "alice"))


@contextlib.contextmanager
def _cc(proxy, monkeypatch, rep, hop_key=None, clear=True, gateways=None, **inbound_kw):
    """A shared-mode AQ proxy on replica `rep`, its provider the proxy_session upstream, the inbound path on."""
    monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
    monkeypatch.setattr(proxy, "PROVIDER_KEYS", dict(KEYS))
    monkeypatch.setattr(proxy, "_ATTR_OUTCOMES", {})
    inbound = gi.GatewayInbound(rep.pool, rep.listener, hop_key, flush_s=0.05, **inbound_kw)
    rep.resolver.set_inbound(inbound)
    sink, pg, budgets = ps.Sink(), ps.FakePg(), StubBudgets()
    s = ps.start(proxy, monkeypatch, TraceWriter(sink), pg=pg, identity=rep.ident, tool_access=rep.ta,
                 budgets=budgets, clear=clear)
    monkeypatch.setattr(proxy, "GATEWAYS", gateways)
    monkeypatch.setattr(proxy, "GATEWAY_INBOUND", inbound)
    env = types.SimpleNamespace(s=s, sink=sink, pg=pg, budgets=budgets, inbound=inbound, proxy=proxy,
                                url="http://%s:%d" % s.addr)
    try:
        yield env
    finally:
        s.close()
        inbound.close()
        rep.resolver.set_inbound(None)


def _anth(tools=None, text="hello"):
    body = {"model": SONNET, "max_tokens": 64, "messages": [{"role": "user", "content": f"{text} {uuid.uuid4().hex[:8]}"}]}
    if tools:
        body["tools"] = [{"name": n, "description": "d", "input_schema": {"type": "object"}} for n in tools]
    return body


def _litellm(env, key, **kw):
    fake = FakeLiteLLM(env.url, gateway_key=key["token"], forward_client_headers=True, **kw)
    fake.add_key(CLIENT_KEY, alias="client", user_id="lu-fin")
    return fake


def _via(fake, headers=(), body=None, path="/v1/messages"):
    """A client call through the fake gateway: (status, parsed body or None, reply headers)."""
    h = [("content-type", "application/json"), ("anthropic-version", "2023-06-01"), (SESSION, str(uuid.uuid4())),
         *headers]
    if isinstance(fake, FakeLiteLLM):
        h.append(("authorization", f"Bearer {CLIENT_KEY}"))
    r = fake.handle("POST", path, h, json.dumps(body or _anth()).encode())
    try:
        parsed = json.loads(r.body)
    except ValueError:
        parsed = None
    return r.status, parsed, r.headers


def _direct(env, key, headers=None, body=None):
    """The call as the gateway makes it (the gateway key in x-api-key), straight to the proxy."""
    return env.s.post(body or _anth(), headers={"x-api-key": key["token"], SESSION: str(uuid.uuid4()),
                                                **(headers or {})}, full=True)


def _provider_count():
    return len(ps.Upstream.requests)


def _refused_body(body, code, family="anthropic"):
    """The client family's refusal shape, with the fixed code and nothing else of the request."""
    if family == "anthropic":
        assert body["type"] == "error" and body["error"]["code"] == code, body
    else:
        assert body["error"]["code"] == code, body
    # exactly the fixed text above: no reason (replayed, expired, bad_signature, ...), no credential, no secret
    for leak in ("ccwt_", ASSERT_SECRET, "reason"):
        assert leak not in json.dumps(body)


def _attribution(env):
    """The last request's attribution step detail (waits for the trace writer)."""
    end = time.monotonic() + 5
    while time.monotonic() < end:
        env.proxy.trace_writer.drain(0)
        rows = [r for r in env.sink.rows if r["component"] == "attribution"]
        if rows and len(env.s.handled) and env.proxy.trace_writer.drain(0):
            return json.loads(rows[-1]["detail"])
        time.sleep(0.02)
    raise AssertionError("no attribution step")


def _sent_to_provider(i=-1):
    return ps.Upstream.requests[i][2]


def _no_cc_headers_reached_provider():
    for _, _, headers in ps.Upstream.requests:
        text = json.dumps(headers).lower()
        assert "ccwt_" not in text
        assert not [k for k, _ in headers if k.lower().startswith("x-cc-")], headers


def _sign(db, gid, sub="fin", ws_id=None, iat=None, secret=ASSERT_SECRET, nonce=None):
    fields = {"secret": gateway_core.secret_b64(secret), "gw": gid, "sub": sub, "ws": ws_id or db["fin"],
              "iat": int(time.time()) if iat is None else iat}
    if nonce:
        fields["nonce"] = nonce
    out = gateway_core.assert_sign(**fields)
    assert out["ok"], out
    return out["assertion"]


# ── modes and attribution ─────────────────────────────────────────────────────────────────────────────────────────

def test_gateway_only_through_litellm_attributes_to_the_gateway_sp(proxy, monkeypatch, db):
    gid, key = _register(db)
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        status, body, _ = _via(_litellm(env, key))
        assert status == 200, body
        det = _attribution(env)
        assert det["principal_id"] == db["sp"] and det["chain"] == [db["sp"]] and det["workspace_id"] == db["fin"]
        assert det["inbound_gateway"] == {"gateway_id": gid, "mode": "gateway_only", "relay_of": None}
        assert env.budgets.charges and env.budgets.charges[-1][0] == db["fin"]
        assert _sent_to_provider()  # AQ's provider key went, the gateway key did not
        assert hget(_sent_to_provider(), "x-api-key") == KEYS["anthropic"]
        _no_cc_headers_reached_provider()
        env.inbound.flush()
        rows = _write(db["dsn"], lambda c: gs.read_request_gateways(c, gid))
        assert [(r["direction"], r["relay_of"]) for r in rows] == [("inbound", None)]


def test_a_gateway_gets_the_usage_chunk_the_proxy_asked_for(proxy, monkeypatch, db):
    """An OpenAI stream from a verified inbound gateway that did not ask for usage: the proxy asks the provider for
    it, charges it and passes the usage-only chunk on to the gateway (it logs and reconciles tokens from it)."""
    gid, key = _register(db)
    base = {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4o"}
    usage = {"prompt_tokens": 30, "completion_tokens": 7, "total_tokens": 37}
    # the way OpenAI streams: the text, then the finish, then the usage-only chunk (the stream guard sends a chunk that
    # carries both text and a finish as two frames, so a combined chunk is not byte-identical, C3 R3 CT11)
    chunks = [dict(base, choices=[{"index": 0, "delta": {"content": "ok"}, "finish_reason": None}]),
              dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}]),
              dict(base, choices=[], usage=usage)]
    sse = ("".join("data: %s\n\n" % json.dumps(c) for c in chunks) + "data: [DONE]\n\n").encode()
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        ps.Upstream.next_sse.append(sse)
        body = {"model": "gpt-4o", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
        status, reply, _ = env.s.post(body, path="/v1/chat/completions", full=True,
                                      headers={"x-api-key": key["token"], SESSION: str(uuid.uuid4())})
        assert status == 200 and env.s.settle(1)
        assert ps.Upstream.parsed[-1]["stream_options"] == {"include_usage": True}
        assert reply == sse  # the usage chunk reached the gateway
        assert env.budgets.charges and env.budgets.charges[-1][0] == db["fin"]


@pytest.mark.parametrize("kind", ["litellm", "portkey"])
def test_user_token_attributes_runs_usage_and_budget_to_the_person(proxy, monkeypatch, db, kind):
    gid, key = _register(db, kind=kind, mode="user_token")
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        if kind == "litellm":
            fake = _litellm(env, key)
            headers = [("X-CC-User-Token", db["tokens"]["fin"])]
        else:
            fake = FakePortkey(None)
            fake.add_api_key("pk-client")
            fake.add_virtual_key("cc", "anthropic", key["token"], upstream=env.url)
            headers = [("x-portkey-api-key", "pk-client"), ("x-portkey-virtual-key", "cc"),
                       ("x-portkey-forward-headers", json.dumps(["x-cc-user-token", SESSION])),
                       ("X-CC-User-Token", db["tokens"]["fin"])]
        status, body, _ = _via(fake, headers)
        assert status == 200, body
        assert env.s.settle(1)
        det = _attribution(env)
        assert det["principal_id"] == "fin" and det["chain"] == ["fin", db["sp"]] and det["workspace_id"] == db["fin"]
        assert det["inbound_gateway"]["mode"] == "user_token"
        assert [b[0] for b in env.budgets.charges] == [db["fin"]]
        assert env.pg.usage, "the usage row was not written"
        rw = env.sink.run_workspaces[-1]
        assert (rw["workspace"], rw["principal"]) == (db["fin"], "fin")
        _no_cc_headers_reached_provider()


def test_asserted_through_the_litellm_hook_attributes_to_the_person(proxy, monkeypatch, db, tmp_path):
    gid, key = _register(db, mode="asserted")
    m = tmp_path / "users.json"
    m.write_text(json.dumps({"lu-fin": "fin"}), encoding="utf-8")
    hook = lg.CCAssertionHook(gateway_id=gid, secret=ASSERT_SECRET, user_map=str(m), env={})
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        fake = FakeLiteLLM(env.url, gateway_key=key["token"], forward_client_headers=True, pre_call_hook=hook)
        fake.add_key(CLIENT_KEY, user_id="lu-fin", metadata={"cc_workspace": db["fin"]})
        n = _provider_count()
        status, body, _ = _via(fake, [("X-CC-Assertion", "v1.client.forged")])  # the hook replaces it
        assert status == 200, body
        det = _attribution(env)
        assert det["principal_id"] == "fin" and det["chain"] == ["fin", db["sp"]] and det["workspace_id"] == db["fin"]
        assert det["inbound_gateway"]["mode"] == "asserted"
        assert [b[0] for b in env.budgets.charges] == [db["fin"]]
        assert _provider_count() == n + 1
        # without the hook, LiteLLM forwards the client's own assertion: refused unless signed with the secret
        plain = FakeLiteLLM(env.url, gateway_key=key["token"], forward_client_headers=True)
        plain.add_key(CLIENT_KEY, user_id="lu-fin")
        for forged in ("v1.client.forged", _sign(db, gid, secret="another-secret-of-enough-length-0123456789")):
            status, body, _ = _via(plain, [("X-CC-Assertion", forged)])
            assert status == 401
            _refused_body(body, "invalid_assertion")
        assert _provider_count() == n + 1
        status, body, _ = _via(plain, [("X-CC-Assertion", _sign(db, gid))])  # signed with the secret: accepted
        assert status == 200, body
        # a hook that cannot sign (unmapped user) adds nothing: forwarded_identity_required
        fake.keys[CLIENT_KEY]["user_id"] = "lu-nobody"
        status, body, _ = _via(fake)
        assert status == 401
        _refused_body(body, "forwarded_identity_required")
        st = env.inbound.status()
        assert st["assertion_reasons"] == {"malformed": 1, "bad_signature": 1}


# ── G13 refusals (each its status and the client-family body; the provider sees none) ────────────────────────────

def _refusal_case(db, case):
    """(register kwargs, client headers through LiteLLM, expected status, code, after-register hook)."""
    t = db["tokens"]
    return {
        "not_inbound": ({}, [], 403, "gateway_not_inbound", lambda gid: _update(db, gid, {"inbound": False})),
        "source": ({"source_cidrs": ["10.0.0.0/8"]}, [], 403, "gateway_source_not_allowed", None),
        "user_token_in_gateway_only": ({}, [("X-CC-User-Token", t["fin"])], 403,
                                       "forwarded_identity_not_permitted", None),
        "assertion_in_user_token": ({"mode": "user_token"}, [("X-CC-Assertion", "v1.a.b")], 403,
                                    "forwarded_identity_not_permitted", None),
        "user_token_is_gateway_key": ({"mode": "user_token"}, "KEY", 403, "forwarded_identity_not_permitted", None),
        "user_token_is_sp_token": ({"mode": "user_token"}, [("X-CC-User-Token", t["other_sp"])], 403,
                                   "forwarded_identity_not_permitted", None),
        "both": ({"mode": "user_token"}, [("X-CC-User-Token", t["fin"]), ("X-CC-Assertion", "v1.a.b")], 400,
                 "ambiguous_forwarded_identity", None),
        "repeated_any_case": ({"mode": "user_token"}, [("X-CC-User-Token", t["fin"]), ("x-cc-user-token", t["pat"])],
                              400, "ambiguous_forwarded_identity", None),
        "user_token_refused": ({"mode": "user_token"}, [("X-CC-User-Token", "ccwt_0123456789abcdef_" + "x" * 40)],
                               401, "invalid_credential", None),
        "required_user_token": ({"mode": "user_token"}, [], 401, "forwarded_identity_required", None),
        "required_assertion": ({"mode": "asserted"}, [], 401, "forwarded_identity_required", None),
        "invalid_assertion": ({"mode": "asserted"}, [("X-CC-Assertion", "v1.forged.mac")], 401, "invalid_assertion",
                              None),
        "secret_weak": ({"mode": "asserted", "assertion_secret_ref": "env:CC_GW_SECRET_WEAK"}, "ASSERT", 503,
                        "attribution_unavailable", None),
        "secret_unset": ({"mode": "asserted", "assertion_secret_ref": "env:CC_GW_SECRET_UNSET"}, "ASSERT", 503,
                         "attribution_unavailable", None),
        "sp_not_member": ({"mode": "user_token"}, [("X-CC-User-Token", t["sup"])], 403, "workspace_not_permitted",
                          None),
    }[case]


@pytest.mark.parametrize("case", ["not_inbound", "source", "user_token_in_gateway_only", "assertion_in_user_token",
                                  "user_token_is_gateway_key", "user_token_is_sp_token", "both", "repeated_any_case",
                                  "user_token_refused", "required_user_token", "required_assertion",
                                  "invalid_assertion", "secret_weak", "secret_unset", "sp_not_member"])
def test_each_g13_refusal_through_litellm(proxy, monkeypatch, db, case):
    kw, headers, status, code, after = _refusal_case(db, case)
    kw = dict(kw)
    mode = kw.pop("mode", "gateway_only")
    gid, key = _register(db, mode=mode, **kw)
    if after:
        after(gid)
    if headers == "KEY":
        headers = [("X-CC-User-Token", key["token"])]
    elif headers == "ASSERT":
        headers = [("X-CC-Assertion", _sign(db, gid))]
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        n = _provider_count()
        got, body, _ = _via(_litellm(env, key), headers)
        assert (got, case) == (status, case), body
        _refused_body(body, code)
        assert _provider_count() == n  # the provider saw nothing
        assert not env.budgets.charges and not env.pg.usage


def test_openai_family_refusal_shape(proxy, monkeypatch, db):
    gid, key = _register(db, mode="user_token")
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        body = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}
        got, out, _ = _via(_litellm(env, key), [], body=body, path="/v1/chat/completions")
        assert got == 401
        _refused_body(out, "forwarded_identity_required", family="openai")


def test_a_forwarded_identity_with_an_ordinary_credential_or_none_is_refused(proxy, monkeypatch, db):
    _register(db, mode="user_token")
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        n = _provider_count()
        for headers in ({"x-api-key": db["tokens"]["pat"], "X-CC-User-Token": db["tokens"]["fin"]},
                        {"x-api-key": db["tokens"]["pat"], "X-CC-Assertion": "v1.a.b"},
                        {"Authorization": "Bearer sk-ant-oat01-sub", "X-CC-Assertion": "v1.a.b"},
                        {"X-CC-User-Token": db["tokens"]["fin"]}):
            status, body, _ = env.s.post(_anth(), headers={SESSION: str(uuid.uuid4()), **headers}, full=True)
            assert status == 403, headers
            _refused_body(json.loads(body), "forwarded_identity_not_permitted")
        assert _provider_count() == n


def test_an_expired_key_is_token_expired(proxy, monkeypatch, db):
    gid, key = _register(db)

    def expire(c):
        c.execute("UPDATE cc_workspace_tokens SET expires_at = NOW() - INTERVAL '1 minute' WHERE token_id = %s",
                  (key["token_id"],))
        ws.withdraw(c)
    _write(db["dsn"], expire)
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        assert db["rep"].listener.wait_healthy(5)
        time.sleep(0.2)
        status, body, _ = _via(_litellm(env, key))
        assert status == 401
        _refused_body(body, "token_expired")


def test_source_cidrs_allow_the_gateway_s_network(proxy, monkeypatch, db):
    gid, key = _register(db, source_cidrs=["127.0.0.0/8", "::1/128"])
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        assert _via(_litellm(env, key))[0] == 200
        _update(db, gid, {"source_cidrs": ["192.0.2.0/24"]})  # narrowed: withdraws, the next request refuses
        time.sleep(0.3)
        status, body, _ = _via(_litellm(env, key))
        assert status == 403
        _refused_body(body, "gateway_source_not_allowed")


def test_a_malformed_stored_cidr_refuses_never_skips(proxy, monkeypatch, db):
    gid, key = _register(db, source_cidrs=["127.0.0.0/8"])

    def corrupt(c):
        c.execute("UPDATE cc_gateways SET source_cidrs = ARRAY['999.1.2.3/8'] WHERE gateway_id = %s", (gid,))
        ws.withdraw(c)
    _write(db["dsn"], corrupt)
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        time.sleep(0.3)
        n = _provider_count()
        status, body, _ = _via(_litellm(env, key))
        assert status == 503
        _refused_body(body, "attribution_unavailable")
        assert _provider_count() == n


# ── access: the intersection of the person and the gateway SP ───────────────────────────────────────────────────

def _tools_sent():
    body = ps.Upstream.parsed[-1]
    return sorted(t["name"] for t in body.get("tools") or ())


def test_access_is_the_intersection_of_person_and_gateway_sp(proxy, monkeypatch, db):
    all3 = ["person_tool", "sp_tool", "both_tool"]
    gid, key = _register(db, mode="user_token")
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        # fin directly (no gateway): fin's own grants
        status, _ = env.s.post(_anth(all3), headers={"x-api-key": db["tokens"]["fin"], SESSION: str(uuid.uuid4())})
        assert status == 200 and _tools_sent() == ["both_tool", "person_tool"]
        # fin through the gateway: person_tool (fin only) and sp_tool (SP only) withheld
        status, body, _ = _via(_litellm(env, key), [("X-CC-User-Token", db["tokens"]["fin"])], body=_anth(all3))
        assert status == 200, body
        assert _tools_sent() == ["both_tool"]
    _update(db, gid, {"inbound_identity": "gateway_only"})
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        time.sleep(0.3)
        status, body, _ = _via(_litellm(env, key), body=_anth(all3))  # the SP alone: its own grants
        assert status == 200, body
        assert _tools_sent() == ["both_tool", "sp_tool"]


# ── revocation on two replicas ────────────────────────────────────────────────────────────────────────────────────

def test_a_revoked_key_is_refused_on_the_next_request_on_two_replicas(proxy, proxy_b, monkeypatch, db):
    import psycopg
    gid, key = _register(db)
    with _replica(db["dsn"]) as rep_b, _cc(proxy, monkeypatch, db["rep"]) as a, \
            _cc(proxy_b, monkeypatch, rep_b, clear=False) as b:
        for env in (a, b):
            assert _direct(env, key)[0] == 200  # cached on both
        def revoke(c):
            assert gs.revoke_gateway_key(c, gid, key["token_id"], "alice")
            return ws.current_epoch(c)
        epoch = _write(db["dsn"], revoke)
        ack = identity.wait_for_ack(lambda: psycopg.connect(db["dsn"]), epoch, timeout=5)
        assert ack["pending"] == 0, ack
        n = _provider_count()
        for env in (a, b):
            status, body, _ = _direct(env, key)
            assert status == 401
            _refused_body(json.loads(body), "token_revoked")
        assert _provider_count() == n


# ── replay ────────────────────────────────────────────────────────────────────────────────────────────────────────

def test_an_assertion_is_single_use_per_replica(proxy, monkeypatch, db):
    gid, key = _register(db, mode="asserted")
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        a = _sign(db, gid)
        assert _direct(env, key, {"X-CC-Assertion": a})[0] == 200
        status, body, _ = _direct(env, key, {"X-CC-Assertion": a})
        assert status == 401
        _refused_body(json.loads(body), "invalid_assertion")
        assert env.inbound.status()["assertion_reasons"].get("replayed") == 1
        # a refused request burns its nonce: sent from a network the gateway does not allow, then from its own
        b = _sign(db, gid)
        _update(db, gid, {"source_cidrs": ["192.0.2.0/24"]})
        time.sleep(0.3)
        assert _direct(env, key, {"X-CC-Assertion": b})[0] == 403
        _update(db, gid, {"source_cidrs": []})  # widening does not withdraw: seen once the 30 s snapshot ends
        env.inbound.clear()
        status, body, _ = _direct(env, key, {"X-CC-Assertion": b})
        assert status == 401
        assert env.inbound.status()["assertion_reasons"].get("replayed") == 2
        # stale and other-gateway / other-workspace assertions
        for bad in (_sign(db, gid, iat=int(time.time()) - 300), _sign(db, "gw_00000000000000ff"),
                    _sign(db, gid, ws_id=db["sup"])):
            status, body, _ = _direct(env, key, {"X-CC-Assertion": bad})
            assert status == 401
            _refused_body(json.loads(body), "invalid_assertion")
        # the asserted person in a workspace the gateway SP is not a member of
        status, body, _ = _direct(env, key, {"X-CC-Assertion": _sign(db, gid, sub="sup", ws_id=db["sup"])})
        assert status == 403
        _refused_body(json.loads(body), "workspace_not_permitted")


def test_concurrent_copies_of_one_assertion_admit_one(proxy, monkeypatch, db):
    gid, key = _register(db, mode="asserted")
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        assert _direct(env, key)[0] == 401  # warms the snapshot and key cache
        a = _sign(db, gid)
        results, start = [], threading.Barrier(8)

        def go():
            start.wait()
            results.append(_direct(env, key, {"X-CC-Assertion": a})[0])
        threads = [threading.Thread(target=go) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert sorted(results) == [200] + [401] * 7, results


def test_single_use_store_expires_and_stays_bounded():
    now = [0.0]
    s = gi.SingleUse(ttl_s=120, max_items=3, clock=lambda: now[0])
    assert s.insert("a") and not s.insert("a")
    now[0] = 119.9
    assert not s.insert("a")
    now[0] = 120.0
    assert s.insert("a")  # expired: a fresh value
    assert s.insert("b") and s.insert("c")
    assert s.insert("d") is gi.SingleUse.FULL  # full of unexpired values: never evicts one
    assert len(s) == 3 and s.insert("a") is False and s.insert("b") is False  # all three still held
    now[0] = 240.0  # "a" expired at 240, "b", "c" (inserted at 120) too: dropped, room again
    assert s.insert("d") is True and len(s) == 1


def test_a_full_hop_store_charges_never_evicts(proxy, monkeypatch, db):
    hop_key = gu.hop_key_value({"env": "CC_TEST_HOP"}, env={"CC_TEST_HOP": HOP_SECRET})
    gid, key = _register(db)

    def hop(rid):
        return gateway_core.hop_sign(key=hop_key, request_id=rid, iat=int(time.time()))["hop"]
    with _cc(proxy, monkeypatch, db["rep"], hop_key=hop_key, hops=gi.SingleUse(max_items=1)) as env:
        first = hop("outer-full-1")
        assert _direct(env, key, {"X-CC-Hop": first})[0] == 200 and not env.budgets.charges  # a relay
        assert _direct(env, key, {"X-CC-Hop": hop("outer-full-2")})[0] == 200  # store full: charged
        assert len(env.budgets.charges) == 1
        assert _direct(env, key, {"X-CC-Hop": first})[0] == 200  # still held, so a reuse: charged
        assert len(env.budgets.charges) == 2
        st = env.inbound.status()
        assert st["hop_verified"] == 1 and st["hop_rejected"] == 2 and st["hop_store_full"] == 1


def test_a_full_nonce_store_refuses_never_evicts(proxy, monkeypatch, db):
    gid, key = _register(db, mode="asserted")
    with _cc(proxy, monkeypatch, db["rep"], nonces=gi.SingleUse(max_items=1)) as env:
        a = _sign(db, gid)
        assert _direct(env, key, {"X-CC-Assertion": a})[0] == 200
        n = _provider_count()
        status, body, _ = _direct(env, key, {"X-CC-Assertion": _sign(db, gid)})
        assert status == 503
        _refused_body(json.loads(body), "attribution_unavailable")
        status, body, _ = _direct(env, key, {"X-CC-Assertion": a})  # the first nonce is still held: a replay
        assert status == 401
        _refused_body(json.loads(body), "invalid_assertion")
        assert _provider_count() == n
        assert env.inbound.status()["nonce_store_full"] == 1


@pytest.mark.parametrize("answer,expect", [
    ({"ok": False, "error": "engine_error", "refuse": "engine_error", "status": 500}, (503, "attribution_unavailable")),
    ({"ok": False, "error": "unsupported_core", "refuse": "unsupported_core", "status": 503},
     (503, "attribution_unavailable")),
    ({"ok": False, "refuse": "invalid_request", "status": 400}, (503, "attribution_unavailable")),
    ({"ok": False, "refuse": "made_up_code", "status": 418}, (503, "attribution_unavailable")),
    ({"ok": False, "refuse": "gateway_source_not_allowed", "status": 403}, (403, "gateway_source_not_allowed")),
    ({"ok": False, "refuse": "token_revoked", "status": 401}, (401, "token_revoked")),
])
def test_only_known_refusal_codes_reach_the_client(proxy, monkeypatch, db, answer, expect):
    gid, key = _register(db)
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        monkeypatch.setattr(gateway_core, "inbound", lambda **f: dict(answer))
        status, body, _ = _direct(env, key)
        assert status == expect[0]
        _refused_body(json.loads(body), expect[1])


# ── relays: charged once ──────────────────────────────────────────────────────────────────────────────────────────

def test_a_relay_through_litellm_is_charged_once(proxy, proxy_b, monkeypatch, db):
    from fake_gateways import serve
    hop_key = gu.hop_key_value({"env": "CC_TEST_HOP"}, env={"CC_TEST_HOP": HOP_SECRET})
    with _cc(proxy_b, monkeypatch, db["rep"], hop_key=hop_key) as inner:
        fake = FakeLiteLLM(inner.url, forward_client_headers=True)
        fake.add_key("sk-gw-ll-default")
        served = serve(fake)
        try:
            gid, key = _register(db, base_url=served.url, outbound=True, outbound_credentials="managed",
                                 default_key_ref="env:CC_GW_SECRET_LL_DEFAULT")
            fake.gateway_key = key["token"]
            with _replica(db["dsn"]) as rep_a:
                up = gu.GatewayUpstream(rep_a.pool, served.url, rep_a.listener, hop_key, flush_s=0.05)
                with _cc(proxy, monkeypatch, rep_a, clear=False, gateways=up) as outer:
                    monkeypatch.setattr(proxy, "ANTHROPIC_API", served.url.split("//", 1)[1])
                    status, body = outer.s.post(_anth(), headers={"x-api-key": db["tokens"]["fin"],
                                                                  SESSION: str(uuid.uuid4())})
                    assert status == 200, body
                    assert outer.s.settle(1)
                    up.flush()
                    inner.inbound.flush()
                    out_rows = _write(db["dsn"], lambda c: gs.read_request_gateways(c, gid))
                    outer_rid = [r for r in out_rows if r["direction"] == "outbound"][0]["request_id"]
                    relay = [r for r in out_rows if r["direction"] == "inbound"]
                    assert [r["relay_of"] for r in relay] == [outer_rid]
                    assert [c[0] for c in outer.budgets.charges] == [db["fin"]]  # the outer proxy charged once
                    assert inner.budgets.checks and not inner.budgets.charges  # checked, never charged
                    assert _attribution(inner)["inbound_gateway"]["relay_of"] == outer_rid
                    st = inner.inbound.status()
                    assert st["hop_verified"] == 1 and st["hop_rejected"] == 0
                    up.close()
        finally:
            served.close()


def test_a_forged_stale_reused_or_unkeyed_hop_is_charged(proxy, monkeypatch, db):
    hop_key = gu.hop_key_value({"env": "CC_TEST_HOP"}, env={"CC_TEST_HOP": HOP_SECRET})
    gid, key = _register(db)

    def hop(rid, iat=None, k=hop_key):
        out = gateway_core.hop_sign(key=k, request_id=rid, iat=int(time.time()) if iat is None else iat)
        assert out["ok"], out
        return out["hop"]
    with _cc(proxy, monkeypatch, db["rep"], hop_key=hop_key) as env:
        valid = hop("outer-req-1")
        assert _direct(env, key, {"X-CC-Hop": valid})[0] == 200
        assert len(env.budgets.charges) == 0  # a verified relay: checked, not charged
        cases = [{"X-CC-Hop": valid},  # reused: single-use per replica
                 {"X-CC-Hop": hop("outer-req-2", k=gateway_core.secret_b64("another-hop-key-0123456789abcdefgh"))},
                 {"X-CC-Hop": hop("outer-req-3", iat=int(time.time()) - 300)},  # stale
                 {"X-CC-Hop": "v1.outer-req-4.%d.AAAA" % int(time.time())}]  # forged
        for i, h in enumerate(cases, start=1):
            assert _direct(env, key, h)[0] == 200
            assert len(env.budgets.charges) == i, h
        assert _direct(env, key, {"X-CC-Hop": hop("r5")})[0] == 200
        assert len(env.budgets.charges) == len(cases)  # r5 was a fresh valid marker: not charged
        st = env.inbound.status()
        assert st["hop_verified"] == 2 and st["hop_rejected"] == 4 and st["hop_reused"] == 1
    with _cc(proxy, monkeypatch, db["rep"], hop_key=None) as env:  # an inner proxy without the hop key charges
        assert _direct(env, key, {"X-CC-Hop": hop("outer-req-7")})[0] == 200
        assert len(env.budgets.charges) == 1


# ── status and local mode ─────────────────────────────────────────────────────────────────────────────────────────

def test_status_is_content_free(proxy, monkeypatch, db):
    gid, key = _register(db, mode="asserted")
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        _direct(env, key, {"X-CC-Assertion": "v1.bad.mac"})
        status, raw = env.s.get("/__cc_status")
        st = json.loads(raw)["gateways"]
        assert st["inbound"]["refusals"].get("invalid_assertion") == 1
        text = json.dumps(st)
        for secret in (ASSERT_SECRET, key["token"], "v1.bad.mac"):
            assert secret not in text


def test_local_mode_refuses_a_gateway_key_and_forwards_forwarded_headers_as_before(proxy, monkeypatch, db):
    gid, key = _register(db)
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
        db["rep"].resolver.set_inbound(None)  # local mode builds no inbound path
        monkeypatch.setattr(proxy, "GATEWAY_INBOUND", None)
        status, body, _ = _direct(env, key)
        assert status == 403
        _refused_body(json.loads(body), "gateway_not_inbound")
        n = _provider_count()
        status, _ = env.s.post(_anth(), headers={"Authorization": "Bearer sk-ant-oat01-sub",
                                                 "X-CC-Assertion": "v1.a.b", SESSION: str(uuid.uuid4())})
        assert status == 200 and _provider_count() == n + 1
        assert hget(_sent_to_provider(), "x-cc-assertion") == "v1.a.b"  # local pass-through unchanged


# ── LiteLLM's call id (I2c) ───────────────────────────────────────────────────────────────────────────────────────

def test_the_hook_s_call_id_is_recorded_as_the_gateway_call_id(proxy, monkeypatch, db, tmp_path):
    """The LiteLLM hook sends LiteLLM's call id as X-CC-Gateway-Call-Id; AQ records it (validated) as the inbound
    request's gateway_call_id, so reconciliation matches the request to its log row by call id. It never reaches the
    provider; an invalid value is recorded as none."""
    gid, key = _register(db, mode="asserted")
    m = tmp_path / "users.json"
    m.write_text(json.dumps({"lu-fin": "fin"}), encoding="utf-8")
    hook = lg.CCAssertionHook(gateway_id=gid, secret=ASSERT_SECRET, user_map=str(m), env={})
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        fake = FakeLiteLLM(env.url, gateway_key=key["token"], forward_client_headers=True, pre_call_hook=hook)
        fake.add_key(CLIENT_KEY, user_id="lu-fin", metadata={"cc_workspace": db["fin"]})
        status, body, reply = _via(fake)
        assert status == 200, body
        _no_cc_headers_reached_provider()
        assert env.s.settle(1)
        env.inbound.flush()
        rows = _write(db["dsn"], lambda c: gs.read_request_gateways(c, gid))
        assert [r["gateway_call_id"] for r in rows] == [hget(reply, "x-litellm-call-id")]
        assert rows[0]["gateway_call_id"] == fake.spend_logs[-1][1]["litellm_call_id"]


@pytest.mark.parametrize("value, recorded", [("call-1.a:b_c-d", "call-1.a:b_c-d"), ("has space", None),
                                             ("x" * 129, None), ("a/b", None)])
def test_a_direct_gateway_call_id_is_validated(proxy, monkeypatch, db, value, recorded):
    gid, key = _register(db)
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        status, body = _direct(env, key, headers={"X-CC-Gateway-Call-Id": value})[:2]
        assert status == 200, body
        _no_cc_headers_reached_provider()
        assert env.s.settle(1)
        env.inbound.flush()
        rows = _write(db["dsn"], lambda c: gs.read_request_gateways(c, gid))
        assert [r["gateway_call_id"] for r in rows] == [recorded]


def test_shared_mode_without_the_inbound_path_refuses_forwarded_identity_headers(proxy, monkeypatch, db):
    """If the inbound path failed to start in shared mode, a request carrying X-CC-User-Token or X-CC-Assertion is
    refused 503 attribution_unavailable (never served as if the header were not there); without one it is served."""
    _register(db, mode="user_token")
    with _cc(proxy, monkeypatch, db["rep"]) as env:
        def broken(*a, **k):
            raise RuntimeError("no inbound")
        monkeypatch.setattr(proxy._gateway_inbound, "GatewayInbound", broken)
        try:
            assert proxy._start_gateway_inbound(db["rep"].ident, "shared") is None
            db["rep"].resolver.set_inbound(None)
            n = _provider_count()
            for headers in ({"x-api-key": db["tokens"]["pat"], "X-CC-User-Token": db["tokens"]["fin"]},
                            {"x-api-key": db["tokens"]["pat"], "x-cc-assertion": "v1.a.b"}):
                status, body, _ = env.s.post(_anth(), headers={SESSION: str(uuid.uuid4()), **headers}, full=True)
                assert status == 503, headers
                _refused_body(json.loads(body), "attribution_unavailable")
            assert _provider_count() == n
            status, body, _ = env.s.post(_anth(), headers={SESSION: str(uuid.uuid4()),
                                                           "x-api-key": db["tokens"]["pat"]}, full=True)
            assert status == 200, body
        finally:
            db["rep"].resolver.set_inbound_unavailable(False)
