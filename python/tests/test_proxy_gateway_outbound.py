"""C3 R3 gateways, outbound (plan 2026-10-22-c3-r3-gateways G1-G8, G15, G23, G26): AgentQila in front of a
LiteLLM or Portkey gateway (the Task 5 fakes). Managed and client credentials per kind, per-workspace keys, fixed
refusals, nothing CC-internal crossing (no AQ token, no provider key, no X-CC-* header but a valid hop marker), the
allow-listed headers byte for byte, the `cc_request_id` merge, the reply filter, the per-request records (call /
trace id, provisional cost, cache hit), refused requests never reaching the gateway, local mode byte-identical and
the glue's overhead. Database tests run on scratch Postgres databases (never ccdb)."""
from __future__ import annotations

import contextlib
import json
import subprocess
import time
import types
import uuid
from pathlib import Path

import pytest

import proxy_session as ps
from _scratch_pg import POSTGRES_DSN, scratch_dsn
from context_compiler import catalog_store as store
from context_compiler import gateway_core, gateway_store as gs, gateway_upstream as gu, identity, idp_store
from context_compiler import tool_access
from context_compiler import workspace_store as ws
from context_compiler.runs import SESSION_HEADERS
from context_compiler.trace import TraceWriter
from fake_gateways import FakeLiteLLM, FakePortkey, FakeProvider, hall, hget, serve

USERS = [("alice", "admin", True), ("fin", "viewer", True), ("sup", "viewer", True)]
KEYS = {"anthropic": "sk-ant-provider-key-0001", "openai": "sk-openai-provider-key-0001"}
SECRETS = {"CC_GW_SECRET_LL_DEFAULT": "sk-gw-ll-default", "CC_GW_SECRET_LL_FIN": "sk-gw-ll-fin",
           "CC_GW_SECRET_PK_DEFAULT": "pk-gw-default", "CC_GW_SECRET_PK_FIN": "pk-gw-fin",
           "CC_GW_SECRET_VK_DEFAULT": "vk-anth", "CC_GW_SECRET_VK_FIN": "vk-fin",
           "CC_GW_SECRET_ROTATED": "sk-gw-ll-rotated"}
HOP_SECRET = "hop-key-for-tests-only-0123456789abcdef"
SESSION = SESSION_HEADERS[0]
SONNET = "claude-sonnet-4-5"
BASELINE_COMMIT = "6eda5ed9"  # proxy/cc_proxy.py before the outbound gateway glue


# ── the world ────────────────────────────────────────────────────────────────────────────────────────────────────

def _write(dsn, fn):
    import psycopg
    with psycopg.connect(dsn) as c:
        out = fn(c)
        c.commit()
    return out


def _world(dsn):
    """Finance (fin) and Support (sup), a token each, a service principal for the inbound side; unattributed
    requests flagged."""
    def build(c):
        from context_compiler.metrics.postgres import SCHEMA_SQL
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        wf = ws.create_workspace(c, "Finance", "", [], None, ["fin"], [], False, "alice")
        wsup = ws.create_workspace(c, "Support", "", [], None, ["sup"], [], False, "alice")
        ws.put_settings(c, {"unattributed_requests": "flag", "allow_client_provider_keys": False}, "alice")
        tf = ws.create_token(c, wf, "fin", "t", 30, None, actor="fin")["token"]
        ts = ws.create_token(c, wsup, "sup", "t", 30, None, actor="sup")["token"]
        sp = idp_store.create_service_principal(c, "gateway sp", "alice")["principal_id"]
        return {"fin": wf, "sup": wsup, "sp": sp, "tokens": {"fin": tf, "sup": ts}}
    return _write(dsn, build)


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_gateway_outbound_test")


@pytest.fixture(scope="module")
def db():
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    from psycopg_pool import ConnectionPool
    with scratch_dsn("cc_pxgo") as dsn:
        info = _world(dsn)
        pool = ConnectionPool(dsn, min_size=1, max_size=6, open=True)
        r = identity.WorkspaceTokenResolver(pool, mode="shared", dsn=dsn)
        assert r.listener.wait_healthy(10)
        ident = identity.Identifier([r], pool)
        ta = tool_access.ToolAccess(pool, r.listener, mode="shared")
        try:
            yield {"dsn": dsn, "pool": pool, "ident": ident, "ta": ta, "listener": r.listener, **info}
        finally:
            ta.close()
            ident.close()
            pool.close()


class StubBudgets:
    """The budget book as the proxy sees it: allows (or blocks) and records every charge."""

    book = None

    def __init__(self, block=False):
        self.block, self.charges = block, []

    def check(self, workspace):
        if self.block:
            return {"action": "block", "reason": "budget_exhausted", "workspace": workspace, "first": False,
                    "spent_micros": 2, "limit_micros": 1, "pct": 200.0, "period": "2026-10"}
        return {"action": "allow", "reason": "no_budget", "workspace": workspace, "first": False}

    def count(self, workspace, outcome):
        pass

    def charge(self, workspace, model, usage):
        self.charges.append((workspace, model, dict(usage)))
        return {"ok": True}

    def status(self):
        return {"enabled": True}


def _fake(kind, mode):
    provider = FakeProvider()
    if kind == "litellm":
        fake = FakeLiteLLM(provider)
        for k in ("sk-gw-ll-default", "sk-gw-ll-fin", "sk-gw-ll-rotated", "sk-ll-team"):
            fake.add_key(k, alias=k)
    else:
        fake = FakePortkey(provider)
        for k in ("pk-gw-default", "pk-gw-fin", "pk-team"):
            fake.add_api_key(k)
        fake.add_virtual_key("vk-anth", "anthropic", "sk-ant-portkey-held")
        fake.add_virtual_key("vk-fin", "anthropic", "sk-ant-portkey-held-fin")
        fake.add_virtual_key("vk-oai", "openai", "sk-openai-portkey-held")
        fake.add_config("cfg-cache", {"cache": {"mode": "simple"}, "targets": [{"virtual_key": "vk-anth"}]})
    return provider, fake


def _register(db, kind, mode, base_url, **fields):
    """The one outbound gateway of the install (every earlier row removed)."""
    defaults = {"litellm": {"default_key_ref": "env:CC_GW_SECRET_LL_DEFAULT", "litellm_key_header_name": "x-team-key"},
                "portkey": {"default_key_ref": "env:CC_GW_SECRET_PK_DEFAULT",
                            "default_virtual_key_ref": "env:CC_GW_SECRET_VK_DEFAULT"}}[kind]
    defaults = defaults if mode == "managed" else {}

    def go(c):
        for g in gs.list_gateways(c):
            gs.delete_gateway(c, g["gateway_id"], "alice")
        gid = gs.create_gateway(c, "org_default", {"name": f"{kind} gw", "kind": kind, "base_url": base_url,
                                                   "outbound": True, "outbound_credentials": mode,
                                                   **{**defaults, **fields}}, "alice")
        if mode == "managed":
            key, vk = (("env:CC_GW_SECRET_LL_FIN", None) if kind == "litellm" else
                       ("env:CC_GW_SECRET_PK_FIN", "env:CC_GW_SECRET_VK_FIN"))
            gs.set_workspace_key(c, gid, db["fin"], key, vk, "alice")
        return gid
    return _write(db["dsn"], go)


@contextlib.contextmanager
def _gateway(proxy, monkeypatch, db, kind, mode, budgets=None, hop_key=None, base_suffix="", **fields):
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv(gs.LOOPBACK_ENV, "1")
    provider, fake = _fake(kind, mode)
    served = serve(fake)
    gid = _register(db, kind, mode, served.url + base_suffix, **fields)
    up = gu.GatewayUpstream(db["pool"], served.url, db["listener"], hop_key, flush_s=0.05)
    monkeypatch.setattr(proxy, "INSTALL_MODE", "shared")
    monkeypatch.setattr(proxy, "PROVIDER_KEYS", dict(KEYS))
    monkeypatch.setattr(proxy, "_ATTR_OUTCOMES", {})
    sink, pg = ps.Sink(), ps.FakePg()
    budgets = budgets if budgets is not None else StubBudgets()
    s = ps.start(proxy, monkeypatch, TraceWriter(sink), pg=pg, identity=db["ident"], tool_access=db["ta"],
                 budgets=budgets)
    monkeypatch.setattr(proxy, "ANTHROPIC_API", served.url.split("//", 1)[1])
    monkeypatch.setattr(proxy, "GATEWAYS", up)
    env = types.SimpleNamespace(s=s, fake=fake, provider=provider, up=up, gid=gid, sink=sink, pg=pg,
                                budgets=budgets, db=db)
    try:
        yield env
    finally:
        s.close()
        up.close()
        served.close()


def _anth(text="hello", stream=False, model=SONNET):
    return {"model": model, "max_tokens": 64, "stream": stream,
            "messages": [{"role": "user", "content": f"{text} {uuid.uuid4().hex[:8]}"}]}


def _oai(model="gpt-4o", stream=False):
    body = {"model": model, "messages": [{"role": "user", "content": f"hello {uuid.uuid4().hex[:8]}"}]}
    if stream:
        body["stream"] = True
    return body


def _post(env, headers, payload=None, path="/v1/messages"):
    return env.s.post(payload or _anth(), headers={SESSION: str(uuid.uuid4()), **headers}, path=path, full=True)


def _records(env):
    env.up.flush()
    return _write(env.db["dsn"], lambda c: gs.read_request_gateways(c, env.gid))


def _never_leaks(env):
    """No AQ token, no AQ provider key and no X-CC-* header (a hop marker aside) ever reached the gateway."""
    pairs = env.fake.all_header_pairs()
    assert pairs, "the gateway saw no request"
    text = json.dumps(pairs) + "".join(r["body"].decode("utf-8", "replace") for r in env.fake.requests)
    assert "ccwt_" not in text.lower()
    for key in KEYS.values():
        assert key not in text
    assert not [k for k, _ in pairs if k.lower().startswith("x-cc-") and k.lower() != "x-cc-hop"]


def _sent(env, i=-1):
    return env.fake.requests[i]["headers"]


# ── LiteLLM ──────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("family", ["anthropic", "openai"])
def test_litellm_managed_default_key_and_allow_list(proxy, monkeypatch, db, family):
    with _gateway(proxy, monkeypatch, db, "litellm", "managed") as env:
        tok = db["tokens"]["sup"]  # Support has no workspace key: the gateway default
        cred = {"x-api-key": tok} if family == "anthropic" else {"Authorization": f"Bearer {tok}"}
        headers = {**cred, "x-litellm-api-key": "sk-client-own", "x-team-key": "sk-team-own",
                   "x-litellm-tags": "team-a,cost", "x-litellm-timeout": "30", "x-litellm-num-retries": "2",
                   "x-litellm-foo": "bar", "anthropic-beta": "tools-2024-04-04", "X-CC-Project": ""}
        path = "/v1/messages" if family == "anthropic" else "/v1/chat/completions"
        status, body, reply = _post(env, headers, _anth() if family == "anthropic" else _oai(), path)
        assert status == 200, body
        sent = _sent(env)
        assert hall(sent, "authorization") == ["Bearer sk-gw-ll-default"]
        for gone in ("x-api-key", "x-litellm-api-key", "x-team-key", "x-litellm-foo"):
            assert hall(sent, gone) == [], gone
        for name, value in (("x-litellm-tags", "team-a,cost"), ("x-litellm-timeout", "30"),
                            ("x-litellm-num-retries", "2"), ("anthropic-beta", "tools-2024-04-04")):
            assert (name, value) in sent  # byte for byte, in the client's spelling
        meta = json.loads(hget(sent, "x-litellm-spend-logs-metadata"))
        assert list(meta) == ["cc_request_id"]
        _never_leaks(env)
        # managed replies: the call id passes, the shared key's spend and limits do not
        assert reply.get("x-litellm-call-id")
        assert not [k for k in reply if k.lower() in ("x-litellm-key-spend", "x-litellm-response-cost-original")]
        rows = _records(env)
        assert len(rows) == 1
        row = rows[0]
        assert row["request_id"] == meta["cc_request_id"] and row["correlation"] == "merged"
        assert row["gateway_call_id"] == reply["x-litellm-call-id"]
        assert row["provisional_cost_micros"] is not None and row["provisional_cost_micros"] > 0
        assert env.pg.usage and env.pg.usage[-1]["request_id"] == row["request_id"]  # charged by AQ, once
        assert len(env.budgets.charges) == 1
        attribution = [r for r in env.sink.rows if r["component"] == "attribution"]
        assert json.loads(attribution[-1]["detail"])["gateway"] == {"gateway_id": env.gid, "mode": "managed"}


def test_litellm_managed_per_workspace_key(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "litellm", "managed") as env:
        status, body, _ = _post(env, {"x-api-key": db["tokens"]["fin"]})
        assert status == 200, body
        assert hall(_sent(env), "authorization") == ["Bearer sk-gw-ll-fin"]
        status, _, _ = _post(env, {"x-api-key": db["tokens"]["sup"]})
        assert status == 200
        assert hall(_sent(env), "authorization") == ["Bearer sk-gw-ll-default"]
        _never_leaks(env)


def test_litellm_client_mode_passes_the_clients_key(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "litellm", "client") as env:
        status, body, reply = _post(env, {"X-CC-Token": db["tokens"]["fin"], "Authorization": "Bearer sk-ll-team"})
        assert status == 200, body
        assert hall(_sent(env), "authorization") == ["Bearer sk-ll-team"]
        _never_leaks(env)
        assert reply.get("x-litellm-key-spend") is not None  # client mode: the key is the client's, all pass
        # the AQ token anywhere but X-CC-Token: refused, nothing forwarded
        n = len(env.fake.requests)
        status, body, _ = _post(env, {"Authorization": f"Bearer {db['tokens']['fin']}"})
        assert status == 401 and b"invalid_credential" in body
        assert len(env.fake.requests) == n


def test_litellm_stream_records_call_id_without_cost(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "litellm", "managed") as env:
        status, body, reply = _post(env, {"x-api-key": db["tokens"]["sup"]}, _anth(stream=True))
        assert status == 200 and b"message_stop" in body
        assert not [k for k in reply if k.lower().startswith("x-litellm-key-")]
        row = _records(env)[0]
        assert row["gateway_call_id"] == reply["x-litellm-call-id"]
        assert row["provisional_cost_micros"] is None
        assert env.pg.usage  # the stream's usage is still charged by AQ


def test_litellm_key_unavailable_and_missing(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "litellm", "managed",
                  default_key_ref="env:CC_GW_SECRET_NOT_SET") as env:
        status, body, _ = _post(env, {"x-api-key": db["tokens"]["sup"]})
        assert status == 503 and b"gateway_key_unavailable" in body
        assert env.fake.requests == []
    with _gateway(proxy, monkeypatch, db, "litellm", "managed", default_key_ref=None) as env:
        status, body, _ = _post(env, {"x-api-key": db["tokens"]["sup"]})
        assert status == 503 and b"gateway_key_missing" in body
        assert env.fake.requests == []
        assert env.up.status()["refusals"] == {"gateway_key_missing": 1}


def test_withdrawal_drops_the_cached_key(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "litellm", "managed") as env:
        assert _post(env, {"x-api-key": db["tokens"]["sup"]})[0] == 200
        assert hall(_sent(env), "authorization") == ["Bearer sk-gw-ll-default"]
        _write(db["dsn"], lambda c: gs.update_gateway(c, env.gid, {"default_key_ref": "env:CC_GW_SECRET_ROTATED"},
                                                      "alice"))
        end = time.monotonic() + 5
        while env.up._snapshot is not None and time.monotonic() < end:
            time.sleep(0.02)
        assert _post(env, {"x-api-key": db["tokens"]["sup"]})[0] == 200
        assert hall(_sent(env), "authorization") == ["Bearer sk-gw-ll-rotated"]


# ── Portkey ──────────────────────────────────────────────────────────────────────────────────────────────────────

def test_portkey_managed_keys_allow_list_and_metadata(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "portkey", "managed") as env:
        headers = {"x-api-key": db["tokens"]["sup"], "x-portkey-api-key": "pk-team",
                   "x-portkey-trace-id": "trace-abc-1", "x-portkey-metadata": '{"team":"blue","n":1}',
                   "x-portkey-custom-host": "http://10.0.0.1", "x-portkey-foo": "bar",
                   "x-portkey-cache-namespace": "ns-1"}
        status, body, reply = _post(env, headers)
        assert status == 200, body
        sent = _sent(env)
        assert hall(sent, "x-portkey-api-key") == ["pk-gw-default"]
        assert hall(sent, "x-portkey-virtual-key") == ["vk-anth"]
        for gone in ("x-portkey-custom-host", "x-portkey-foo", "x-api-key"):
            assert hall(sent, gone) == [], gone
        assert ("x-portkey-trace-id", "trace-abc-1") in sent and ("x-portkey-cache-namespace", "ns-1") in sent
        meta = json.loads(hget(sent, "x-portkey-metadata"))
        assert meta["team"] == "blue" and meta["n"] == 1 and set(meta) == {"team", "n", "cc_request_id"}
        _never_leaks(env)
        assert reply["x-portkey-trace-id"] == "trace-abc-1"  # the client's trace id is never replaced
        assert "x-portkey-request-id" not in reply and "x-portkey-provider" not in reply
        row = _records(env)[0]
        assert row["gateway_call_id"] == "trace-abc-1" and row["request_id"] == meta["cc_request_id"]
        assert row["correlation"] == "merged" and row["gateway_cache_hit"] is False
        assert env.up.status()["dropped_headers"] >= 2
        # Finance has its own Portkey key and virtual key
        status, body, _ = _post(env, {"x-api-key": db["tokens"]["fin"]})
        assert status == 200, body
        assert hall(_sent(env), "x-portkey-api-key") == ["pk-gw-fin"]
        assert hall(_sent(env), "x-portkey-virtual-key") == ["vk-fin"]


def test_portkey_client_mode(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "portkey", "client") as env:
        status, body, reply = _post(env, {"X-CC-Token": db["tokens"]["fin"], "x-portkey-api-key": "pk-team",
                                          "x-portkey-virtual-key": "vk-anth"})
        assert status == 200, body
        sent = _sent(env)
        assert hall(sent, "x-portkey-api-key") == ["pk-team"] and hall(sent, "x-portkey-virtual-key") == ["vk-anth"]
        _never_leaks(env)
        assert "x-portkey-request-id" in reply  # client mode: every reply header passes


def test_portkey_unreadable_virtual_key_and_missing_key(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "portkey", "managed",
                  default_virtual_key_ref="env:CC_GW_SECRET_NOT_SET") as env:
        status, body, _ = _post(env, {"x-api-key": db["tokens"]["sup"]})
        assert status == 503 and b"gateway_key_unavailable" in body
        assert env.fake.requests == []
    with _gateway(proxy, monkeypatch, db, "portkey", "managed", default_key_ref=None) as env:
        status, body, _ = _post(env, {"x-api-key": db["tokens"]["sup"]})
        assert status == 503 and b"gateway_key_missing" in body
        assert env.fake.requests == []


def test_portkey_managed_takes_a_config_id_slug_never_an_inline_config(proxy, monkeypatch, db):
    """I3: in managed mode an inline JSON `x-portkey-config` (its own provider keys, custom hosts) would route around
    the managed key: refused 400 gateway_config_not_allowed before the gateway; a config id slug passes."""
    with _gateway(proxy, monkeypatch, db, "portkey", "managed") as env:
        inline = json.dumps({"targets": [{"provider": "anthropic", "api_key": "sk-ant-client-own",
                                          "custom_host": "http://10.0.0.1"}]})
        status, body, _ = _post(env, {"x-api-key": db["tokens"]["sup"], "x-portkey-config": inline})
        assert status == 400 and b"gateway_config_not_allowed" in body
        assert env.fake.requests == []
        status, body, _ = _post(env, {"x-api-key": db["tokens"]["sup"], "x-portkey-config": "cfg-cache"})
        assert status == 200, body
        assert hall(_sent(env), "x-portkey-config") == ["cfg-cache"]


def test_portkey_cache_hit_is_recorded_and_still_charged(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "portkey", "managed", portkey_config_id="cfg-cache") as env:
        payload = _anth(text="same question")
        for _ in range(2):
            status, body, _ = _post(env, {"x-api-key": db["tokens"]["sup"]}, payload)
            assert status == 200, body
        assert hall(_sent(env), "x-portkey-config") == ["cfg-cache"]
        rows = _records(env)  # one batch: the same created_at, so compare as a multiset
        assert sorted(r["gateway_cache_hit"] for r in rows) == [False, True]
        assert len(env.provider.requests) == 1  # the second answer came from the gateway's cache
        assert len(env.pg.usage) == 2 and len(env.budgets.charges) == 2  # charged both times (conservative, G23)


# ── refusals never reach the gateway ─────────────────────────────────────────────────────────────────────────────

def test_refused_requests_never_reach_the_gateway(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "litellm", "managed") as env:
        # tool filter: an unreadable tools field is refused
        status, body, _ = _post(env, {"x-api-key": db["tokens"]["sup"]}, {**_anth(), "tools": "not a list"})
        assert status == 400, body
        # budget: exhausted
        env.budgets.block = True
        status, body, _ = _post(env, {"x-api-key": db["tokens"]["sup"]})
        assert status == 400 and b"budget_exhausted" in body
        env.budgets.block = False
        # guard: a block decision
        block = types.SimpleNamespace(block=types.SimpleNamespace(message="AgentQila: blocked", kind="loop"),
                                      quota=None)  # the proxy reads decision.quota since SO9
        monkeypatch.setattr(proxy, "_guard_step", lambda *a, **k: block)
        monkeypatch.setattr(proxy, "_decision_record", lambda *a, **k: None)
        status, body, _ = _post(env, {"x-api-key": db["tokens"]["sup"]})
        assert status == 400 and b"blocked" in body
        assert env.fake.requests == [] and _records(env) == []


# ── relays (G15) ─────────────────────────────────────────────────────────────────────────────────────────────────

def test_hop_marker_only_when_the_gateway_is_also_inbound(proxy, monkeypatch, db):
    key = gu.hop_key_value({"env": "CC_TEST_HOP_KEY"}, {"CC_TEST_HOP_KEY": HOP_SECRET})
    with _gateway(proxy, monkeypatch, db, "litellm", "managed", hop_key=key) as env:
        assert _post(env, {"x-api-key": db["tokens"]["sup"]})[0] == 200
        assert hall(_sent(env), "x-cc-hop") == []  # not inbound: no AQ header at all
    with _gateway(proxy, monkeypatch, db, "litellm", "managed", hop_key=key, inbound=True,
                  principal_id=db["sp"]) as env:
        assert _post(env, {"x-api-key": db["tokens"]["sup"]})[0] == 200
        hops = hall(_sent(env), "x-cc-hop")
        assert len(hops) == 1
        v = gateway_core.hop_verify(key=key, hop=hops[0], now=int(time.time()))
        assert v["ok"] and v["valid"] and v["relay_of"] == _records(env)[0]["request_id"]
        _never_leaks(env)
        st = env.up.status()
        assert st["hop_emitted"] == 1 and st["outbound"]["hop"] is True
    with _gateway(proxy, monkeypatch, db, "litellm", "managed", inbound=True, principal_id=db["sp"]) as env:
        assert _post(env, {"x-api-key": db["tokens"]["sup"]})[0] == 200
        assert hall(_sent(env), "x-cc-hop") == []  # no hop key: no marker (the inner proxy charges again)
        assert env.up.status()["outbound"]["relays_counted_twice"] is True


# ── status ───────────────────────────────────────────────────────────────────────────────────────────────────────

def test_status_reports_the_profile_without_secrets(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "portkey", "managed") as env:
        assert _post(env, {"x-api-key": db["tokens"]["sup"]})[0] == 200
        status, body = env.s.get("/__cc_status")
        assert status == 200
        st = json.loads(body)["gateways"]
        assert st["outbound"]["kind"] == "portkey" and st["outbound"]["mode"] == "managed"
        assert st["outbound"]["keys_resolvable"] is True and st["forwarded"] == 1
        for value in SECRETS.values():
            assert value not in body.decode()


def test_no_matching_outbound_gateway_is_a_plain_provider_upstream(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "litellm", "managed") as env:
        # this replica's CC_UPSTREAM is not the registered gateway: AQ's provider key as before, nothing recorded
        other = gu.GatewayUpstream(db["pool"], "https://api.anthropic.com", db["listener"], flush_s=0.05)
        monkeypatch.setattr(proxy, "GATEWAYS", other)
        try:
            status, _, _ = _post(env, {"x-api-key": db["tokens"]["sup"]})
            assert status == 401  # the fake LiteLLM refuses AQ's provider key: proof it was sent as before
            assert hall(_sent(env), "x-api-key") == [KEYS["anthropic"]]
            assert hall(_sent(env), "x-litellm-spend-logs-metadata") == []
            other.flush()
            assert _records(env) == []
        finally:
            other.close()


# ── the reply filter fails closed ────────────────────────────────────────────────────────────────────────────────

def test_reply_filter_invalid_request_drops_every_gateway_header():
    up = gu.GatewayUpstream(None, "http://127.0.0.1:1", writer=False)
    fwd = gu.Forward("gw_0123456789abcdef", "litellm", "client", [], "merged", [], False)
    good = up.reply(fwd, [("x-litellm-key-spend", "1"), ("content-type", "application/json")])
    assert ("x-litellm-key-spend", "1") in good  # client mode passes everything
    bad = up.reply(fwd, [("x-litellm-key-spend", "1"), ("x-ratelimit-api_key-remaining-requests", "9"),
                         ("x-portkey-trace-id", "t"), ("bad header", "v"), ("content-type", "application/json")])
    assert not [k for k, _ in bad if k.lower().startswith(("x-litellm-", "x-portkey-", "x-ratelimit-"))]
    assert ("content-type", "application/json") in bad
    assert up.status()["reply_filter_closed"] == 1


# ── local mode ───────────────────────────────────────────────────────────────────────────────────────────────────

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
    provider, fake = _fake("litellm", "client")
    served = serve(fake)
    s = ps.start(mod, monkeypatch, TraceWriter(ps.Sink()))
    monkeypatch.setattr(mod, "INSTALL_MODE", "local")
    monkeypatch.setattr(mod, "API_KEY", "")
    monkeypatch.setattr(mod, "run_identity", mod.RunIdentity())
    monkeypatch.setattr(mod, "ANTHROPIC_API", served.url.split("//", 1)[1])
    try:
        replies = []
        headers = {"Authorization": "Bearer sk-ll-team", "x-litellm-tags": "a", "x-litellm-foo": "kept-locally"}
        cases = [("/v1/messages", {"model": SONNET, "max_tokens": 8, "messages": [{"role": "user", "content": "one"}]}),
                 ("/v1/messages", {"model": SONNET, "max_tokens": 8, "stream": True,
                                   "messages": [{"role": "user", "content": "two"}]}),
                 ("/v1/chat/completions", {"model": "gpt-4o", "messages": [{"role": "user", "content": "three"}]})]
        for i, (path, payload) in enumerate(cases):
            status, body, reply = s.post(payload, path=path, full=True,
                                         headers={**headers, SESSION: f"3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c0{i}"})
            assert status == 200, body
            replies.append((status, sorted(k.lower() for k in reply if not k.lower().startswith("date"))))
        assert s.settle(len(cases))
        # the fake listens on a new port per run: Host aside, every byte compared
        sent = [(r["method"], r["path"], [(k, "-" if k.lower() == "host" else v) for k, v in r["headers"]], r["body"])
                for r in fake.requests]
        return sent, replies
    finally:
        s.close()
        served.close()
        monkeypatch.undo()


def test_local_mode_builds_nothing_and_is_byte_identical(proxy, monkeypatch, tmp_path):
    assert proxy.GATEWAYS is None  # built only by main(), in shared mode with a database
    assert proxy._start_gateways(object(), "local", "http://127.0.0.1:1") is None
    assert proxy._start_gateways(None, "shared", "http://127.0.0.1:1") is None
    assert proxy._gateway_status() == {"enabled": False}
    sent, replies = _local_traffic(proxy, monkeypatch)
    assert ("x-litellm-foo", "kept-locally") in sent[0][2]  # local pass-through: the client's headers as before
    try:
        old_src = subprocess.run(["git", "show", f"{BASELINE_COMMIT}:demo/cc_proxy.py"], cwd=ps.DEMO, check=True,
                                 capture_output=True, text=True, encoding="utf-8").stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("the baseline proxy is not available from git")
    (tmp_path / "proxy").mkdir()
    old_path = tmp_path / "proxy" / "cc_proxy.py"
    old_path.write_text(old_src, encoding="utf-8")
    old = _load_from(old_path, "cc_proxy_baseline_gateways")
    assert not hasattr(old, "GATEWAYS")
    old_sent, old_replies = _local_traffic(old, monkeypatch)
    # Accepted deltas: the compiler's trailing newline on the OpenAI user string (ledger concern 1), and the Anthropic
    # body's whitespace (the baseline re-serialised it compactly, the current proxy forwards the client's bytes).
    # Either moves Content-Length, so it is compared as len(body) instead.
    assert all(ps.is_client_serialisation(b) for _, p, _, b in sent if p.endswith("/messages"))
    assert all(dict((k.lower(), v) for k, v in hs)["content-length"] == str(len(b)) for _, _, hs, b in sent)

    def _modulo(rows):
        return [(m, p, [h for h in hs if h[0].lower() != "content-length"],
                 ps.modulo_compiler_newline(b) if p.endswith("/chat/completions") else ps.modulo_json_whitespace(b))
                for m, p, hs, b in rows]
    assert _modulo(old_sent) == _modulo(sent)
    assert old_replies == replies


# ── overhead ─────────────────────────────────────────────────────────────────────────────────────────────────────

def test_added_overhead_p95_under_one_millisecond():
    """The glue's per-request work (plan, reply filter, facts and the queued record) with a cached profile and
    secrets: p95 at most 1 ms."""
    clock = [0.0]
    up = gu.GatewayUpstream(None, "http://127.0.0.1:4000", writer=False, clock=lambda: clock[0],
                            resolve=lambda ref: "sk-gw-ll-default")
    profile = {"gateway_id": "gw_0123456789abcdef", "kind": "litellm", "mode": "managed", "key_header": "x-team-key",
               "default_key_ref": "env:CC_GW_SECRET_LL_DEFAULT", "default_virtual_key_ref": None, "config_id": None,
               "inbound": False, "workspace_keys": {}}
    up._snapshot = (profile, [], True, 0.0)
    client = [("Host", "127.0.0.1:8760"), ("Content-Type", "application/json"), ("anthropic-version", "2023-06-01"),
              ("User-Agent", "claude-cli/2.1.291 (external, cli)"), ("x-api-key", "ccwt_0123456789abcdef_" + "a" * 32),
              ("x-claude-code-session-id", str(uuid.uuid4())), ("anthropic-beta", "tools-2024-04-04"),
              ("x-litellm-tags", "a,b"), ("x-litellm-spend-logs-metadata", '{"team":"blue"}'), ("Accept", "*/*"),
              ("Content-Length", "1234"), ("Accept-Encoding", "gzip")]
    reply = [("content-type", "application/json"), ("x-litellm-call-id", str(uuid.uuid4())),
             ("x-litellm-model-id", "dep-1"), ("x-litellm-key-spend", "1.5"), ("x-litellm-response-cost", "0.0012"),
             ("x-litellm-version", "1.98.0"), ("anthropic-ratelimit-requests-remaining", "99"),
             ("x-ratelimit-api_key-remaining-requests", "9")]
    times = []
    for i in range(600):
        t0 = time.perf_counter()
        fwd = up.plan(client, "anthropic", "ws_x", str(uuid.uuid4()))
        up.reply(fwd, reply)
        up.record(fwd, "r" + str(i), reply, False)
        times.append(time.perf_counter() - t0)
        assert isinstance(fwd, gu.Forward)
    times = sorted(times[100:])
    p95 = times[int(len(times) * 0.95)]
    assert p95 <= 0.001, f"p95 {p95 * 1000:.3f} ms"


# ── decision summary input (G25) ─────────────────────────────────────────────────────────────────────────────────

def test_decision_steps_shape_and_summary_ignore_how_the_caller_came():
    ident = {"principal": "fin", "workspace": "ws_x", "project": "prj_1", "credential_id": "t1", "chain": ["fin"],
             "unattributed": False}
    steps = [("attribution", "passed", "", 0, 0, 1.0, {"gateway": {"gateway_id": "gw_0123456789abcdef"}}),
             ("tool_filter", "applied", "", 0, 0, 1.0, {"allowed": 1, "withheld": [{"tool": "t", "reason": "r"}]}),
             ("budget", "passed", "", 0, 0, 1.0, {"reason": "within", "spent_usd": 1.0}),
             ("forward", "passed", "", 0, 0, 9.0, {"status": 200})]
    out = gu.decision_steps(ident, steps)
    assert all(set(s) <= {"component", "action", "detail"} for s in out)
    assert [s["component"] for s in out] == ["identify", "tool_filter", "budget", "forward"]
    text = gu.decision_summary(ident, steps)
    assert text is not None and "gw_" not in text and "t1" not in text
    inbound = {**ident, "credential_id": "t2", "chain": ["fin", "sp_gw"]}
    assert gu.decision_summary(inbound, [s[:5] + (2.0,) + s[6:] for s in steps]) == text


# ── fix round 1 ──────────────────────────────────────────────────────────────────────────────────────────────────

UNATTRIBUTED = {"Authorization": "Bearer sk-ll-team"}  # the client's own credential, flagged (no AQ token)


def test_unattributed_through_a_managed_gateway_is_refused(proxy, monkeypatch, db):
    for kind in ("litellm", "portkey"):
        with _gateway(proxy, monkeypatch, db, kind, "managed") as env:
            status, body, _ = _post(env, UNATTRIBUTED)
            assert status == 401 and b"gateway_identity_required" in body, body
            assert env.fake.requests == [] and _records(env) == []


def test_unattributed_through_a_client_mode_gateway_passes(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "litellm", "client") as env:
        status, body, _ = _post(env, UNATTRIBUTED)
        assert status == 200, body
        assert hall(_sent(env), "authorization") == ["Bearer sk-ll-team"]
        _never_leaks(env)


def _withdrawn(env, change):
    """Apply a gateway change and wait until this replica dropped its cached profile (the cc_auth notification)."""
    _write(env.db["dsn"], lambda c: gs.update_gateway(c, env.gid, change, "alice"))
    end = time.monotonic() + 5
    while env.up._snapshot is not None and time.monotonic() < end:
        time.sleep(0.02)
    assert env.up._snapshot is None


def test_outbound_disabled_gateway_host_is_refused_never_given_provider_keys(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "litellm", "managed") as env:
        assert _post(env, {"x-api-key": db["tokens"]["sup"]})[0] == 200
        n = len(env.fake.requests)
        _withdrawn(env, {"outbound": False})
        for who in ("sup", "fin"):
            status, body, _ = _post(env, {"x-api-key": db["tokens"][who]})
            assert status == 503 and b"gateway_not_configured" in body, body
        status, body, _ = _post(env, UNATTRIBUTED)
        assert status == 503 and b"gateway_not_configured" in body, body
        assert len(env.fake.requests) == n  # nothing more reached the gateway host, AQ's provider keys above all
        _never_leaks(env)


def test_profile_matches_on_scheme_host_port_whatever_the_path(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "litellm", "managed", base_suffix="/V1/") as env:
        status, body, _ = _post(env, {"x-api-key": db["tokens"]["sup"]})
        assert status == 200, body
        assert hall(_sent(env), "authorization") == ["Bearer sk-gw-ll-default"]
        _never_leaks(env)


def _raw(env, method, path, pairs, body=None):
    """One request with headers as (name, value) pairs, repeats and spelling kept: (status, body, reply pairs)."""
    import http.client
    c = http.client.HTTPConnection(*env.s.addr, timeout=30)
    try:
        c.putrequest(method, path, skip_accept_encoding=True)
        for k, v in pairs:
            c.putheader(k, v)
        if body is not None:
            c.putheader("Content-Length", str(len(body)))
        c.endheaders(body)
        r = c.getresponse()
        return r.status, r.read(), r.getheaders()
    finally:
        c.close()


def _plain_routes(env):
    """The fake answers GET and DELETE with gateway reply headers (a key-spend header among them)."""
    from fake_gateways import Resp
    real = env.fake._route

    def route(method, path, query, headers, body):
        if method in ("GET", "DELETE"):
            return Resp(200, [("content-type", "application/json"), ("x-litellm-call-id", "c-1"),
                              ("x-litellm-key-spend", "12.5")], b'{"data": []}')
        return real(method, path, query, headers, body)
    env.fake._route = route


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_get_and_delete_follow_the_plan_without_hop_or_metadata(proxy, monkeypatch, db, method):
    key = gu.hop_key_value({"env": "CC_TEST_HOP_KEY"}, {"CC_TEST_HOP_KEY": HOP_SECRET})
    with _gateway(proxy, monkeypatch, db, "litellm", "managed", hop_key=key, inbound=True,
                  principal_id=db["sp"]) as env:
        _plain_routes(env)
        pairs = [("x-api-key", db["tokens"]["sup"]), ("x-litellm-spend-logs-metadata", '{"team":"blue"}'),
                 ("x-litellm-foo", "bar"), ("x-team-key", "sk-team-own")]
        status, body, reply = _raw(env, method, "/v1/files/file_1", pairs, b"" if method == "DELETE" else None)
        assert status == 200, body
        sent = _sent(env)
        assert hall(sent, "authorization") == ["Bearer sk-gw-ll-default"]
        assert hall(sent, "x-cc-hop") == []  # a hop marker only on a POST
        assert hall(sent, "x-litellm-spend-logs-metadata") == ['{"team":"blue"}']  # the client's, never merged
        assert hall(sent, "x-litellm-foo") == [] and hall(sent, "x-team-key") == []
        _never_leaks(env)
        names = [k.lower() for k, _ in reply]
        assert "x-litellm-call-id" in names and "x-litellm-key-spend" not in names
        assert env.up.status()["hop_emitted"] == 0


def test_custom_key_header_any_spelling_and_repeated_is_stripped_in_managed_mode(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "litellm", "managed") as env:
        body = json.dumps(_anth()).encode()
        pairs = [("Content-Type", "application/json"), ("anthropic-version", "2023-06-01"),
                 ("x-api-key", db["tokens"]["sup"]), ("X-Team-Key", "sk-team-own-1"), ("x-TEAM-key", "sk-team-own-2"),
                 (SESSION, str(uuid.uuid4()))]
        status, out, _ = _raw(env, "POST", "/v1/messages", pairs, body)
        assert status == 200, out
        text = json.dumps(_sent(env))
        assert "sk-team-own" not in text and "team-key" not in text.lower()
        _never_leaks(env)


@pytest.mark.parametrize("a,b,same", [
    ("https://GW.example.com/", "https://gw.example.com", True),
    ("https://gw.example.com:443/v1/", "https://gw.example.com/V1", True),
    ("http://gw.example.com", "http://gw.example.com:80/", True),
    ("https://gw.example.com.", "https://gw.example.com", True),
    ("https://gw.example.com/v1", "https://gw.example.com/other", True),  # host key: the path is not routed on
    ("https://gw.example.com", "http://gw.example.com", False),
    ("https://gw.example.com", "https://gw.example.com:8443", False),
    ("https://gw.example.com", "https://gw2.example.com", False),
])
def test_host_key_normalises(a, b, same):
    assert (gu.host_key(a) == gu.host_key(b)) is same
    assert gu.host_key(a) is not None


def test_normalise_url_refuses_userinfo_and_non_http():
    assert gu.normalise_url("https://user:pw@gw.example.com") is None
    assert gu.normalise_url("https://@gw.example.com") is None
    assert gu.normalise_url("ftp://gw.example.com") is None
    assert gu.normalise_url("https://") is None and gu.normalise_url(None) is None
    assert gu.normalise_url("https://gw.example.com:99999") is None
    assert gu.normalise_url("https://GW.example.com/V1/") == ("https", "gw.example.com", 443, "/v1")


def test_mode_change_applies_on_the_next_request(proxy, monkeypatch, db):
    with _gateway(proxy, monkeypatch, db, "litellm", "managed") as env:
        assert _post(env, {"x-api-key": db["tokens"]["sup"]})[0] == 200
        assert hall(_sent(env), "authorization") == ["Bearer sk-gw-ll-default"]
        _withdrawn(env, {"outbound_credentials": "client"})
        status, body, reply = _post(env, {"X-CC-Token": db["tokens"]["sup"], "Authorization": "Bearer sk-ll-team"})
        assert status == 200, body
        assert hall(_sent(env), "authorization") == ["Bearer sk-ll-team"]
        assert reply.get("x-litellm-key-spend") is not None  # client mode: the reply is no longer filtered
        _never_leaks(env)


def test_decision_steps_carry_the_guard_and_moderation_rule_ids():
    """The runaway guard names the acting rule in detail.kind and moderation names one rule per category
    (`<id>@v<n>`): both reach the summary's rule ids (G25); a passing guard step names none."""
    steps = [("content_moderation", "blocked", "", 0, 0, 1.0,
              {"weapons": {"severity": "high", "action": "blocked", "rule": "builtin.moderation.weapons@v3"},
               "hate": {"severity": "low", "action": "warned", "rule": "builtin.moderation.hate@v1"}}),
             ("runaway_guard", "blocked", "", 0, 0, 1.0, {"kind": "my_rule", "session_usd": 0.0})]
    out = {s["component"]: s for s in gu.decision_steps({"principal": "fin"}, steps)}
    assert out["guard"]["detail"]["rules"] == ["my_rule"]
    assert out["moderation"]["detail"]["rules"] == ["builtin.moderation.hate", "builtin.moderation.weapons"]
    passed = gu.decision_steps(None, [("runaway_guard", "passed", "", 0, 0, 1.0, {"kind": "x", "day_usd": 0.0})])
    assert passed[0]["detail"]["rules"] == []
    text = gu.decision_summary({"principal": "fin"}, steps)
    assert "my_rule" in text and "builtin.moderation.weapons" in text and "@v3" not in text


def test_decision_summary_is_computed_only_when_it_is_stored(proxy, monkeypatch, db):
    calls = []
    monkeypatch.setattr(gu, "decision_summary", lambda ident, steps: calls.append(1) or "{}")
    with _gateway(proxy, monkeypatch, db, "litellm", "managed") as env:
        assert proxy.DECISION_SUMMARY_STORED is True  # on: the trace stores it (component decision_summary)
        monkeypatch.setattr(proxy, "DECISION_SUMMARY_STORED", False)
        assert _post(env, {"x-api-key": db["tokens"]["sup"]})[0] == 200
        assert env.s.settle(1)
        assert calls == []  # no per-request core call while nothing stores it
        assert not [r for r in env.sink.rows if r["component"] == "decision_summary"]
        monkeypatch.setattr(proxy, "DECISION_SUMMARY_STORED", True)
        assert _post(env, {"x-api-key": db["tokens"]["sup"]})[0] == 200
        assert env.s.settle(2)
        assert calls == [1]
        rows = [r for r in env.sink.rows if r["component"] == "decision_summary"]
        assert len(rows) == 1 and rows[0]["action"] == "applied"
        assert json.loads(rows[0]["detail"])["summary"] == "{}"
