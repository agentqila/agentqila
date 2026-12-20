"""C3 R3 gateways, corpus conformance across paths (plan 2026-10-22-c3-r3-gateways Task 11; G14, G15, G19-G25).

The 20 corpus requests (tests/data/gateway_corpus.json) go through real AgentQila proxies (proxy/cc_proxy.py,
shared mode, a scratch Postgres database, a real BudgetSync and PostgresSink) on six paths:

  direct                 client -> AQ -> provider
  cc_litellm             client -> AQ -> LiteLLM -> provider            (outbound, managed key)
  cc_portkey             client -> AQ -> Portkey -> provider            (outbound, managed key)
  litellm_cc_user_token  client -> LiteLLM -> AQ -> provider            (inbound, X-CC-User-Token)
  portkey_cc_user_token  client -> Portkey -> AQ -> provider            (inbound, X-CC-User-Token)
  litellm_cc_asserted    client -> LiteLLM (AQ's hook) -> AQ -> provider (inbound, X-CC-Assertion)

plus the relay AQ -> LiteLLM -> AQ (one install, hop marker). The provider, LiteLLM and Portkey are the Task 5 fakes.

Asserted: every entry's stored decision JSON (trace component `decision_summary`) is byte-identical on all six paths;
the forced-withheld-tool, budget- and guard-blocked entries never reach the provider on any path; reconciliation (the
real job over the gateway's log API and what the proxy recorded) is `ok` per gateway and direction, |diff| <= 1% and
the matched pairs' tokens equal; the budget ledger moves by exactly one charge per served request (the AQ price of
each usage row, and within 1% of the corpus's independently computed cost) on every path, and once for the relay.

c15 runs under an exhausted block budget (a real budget, set for that one request) and c16 under a blocking guard
rule (the runaway guard's rule engine; request-side secret detection redacts and never refuses, so the corpus's
guard-blocked entry is a configured guard rule, in force for that one request).

c18 (a provider failure the gateway falls back from) fails `claude-sonnet-4-5` once on every path: a gateway falls
back to `claude-haiku-4-5` (outbound: inside the gateway; inbound: the gateway calls AQ again), while the direct path
has no gateway, so the client sees the provider's 529 and nothing is charged."""
from __future__ import annotations

import contextlib
import http.client
import json
import time
import types
import uuid
from decimal import Decimal
from urllib.parse import urlsplit

import pytest

import proxy_session as ps
from _scratch_pg import POSTGRES_DSN, scratch_dsn
from context_compiler import budget_sync, budgets, catalog, spend
from context_compiler import catalog_store as store
from context_compiler import cost_store as cs
from context_compiler import gateway_inbound as gi, gateway_reconcile as gr, gateway_store as gs
from context_compiler import gateway_upstream as gu, identity, idp_store, tool_access
from context_compiler import tool_access_store as tas
from context_compiler import workspace_store as ws
from context_compiler.integrations import litellm_gateway as lg
from context_compiler.runs import SESSION_HEADERS
from context_compiler.trace import TraceWriter
from fake_gateways import FakeLiteLLM, FakePortkey, FakeProvider, corpus_request, load_corpus, serve

USERS = [("alice", "admin", True), ("fin", "viewer", True)]
KEYS = {"anthropic": "sk-ant-provider-key-0001", "openai": "sk-openai-provider-key-0001"}
ASSERT_SECRET = "assertion-secret-for-tests-0123456789abcdef"
HOP_SECRET = "hop-key-for-tests-only-0123456789abcdef"
LL_MASTER, PK_ADMIN = "sk-litellm-master", "pk-admin-logs"
SECRETS = {"CC_GW_SECRET_ASSERT": ASSERT_SECRET, "CC_GW_SECRET_LL_DEFAULT": "sk-gw-ll-default",
           "CC_GW_SECRET_PK_DEFAULT": "pk-gw-default", "CC_GW_SECRET_LL_LOGS": LL_MASTER,
           "CC_GW_SECRET_PK_LOGS": PK_ADMIN}
SESSION = SESSION_HEADERS[0]
SONNET, HAIKU = "claude-sonnet-4-5", "claude-haiku-4-5"
CLIENT_KEY = "sk-client-0001"
CORPUS = load_corpus()
BLOCKED = [e["id"] for e in CORPUS if not e["reaches_provider"]]
PATHS = ("direct", "cc_litellm", "cc_portkey", "litellm_cc_user_token", "portkey_cc_user_token",
         "litellm_cc_asserted")
RELAY_ENTRIES = ("c01", "c02", "c07", "c10")


# ── the world ────────────────────────────────────────────────────────────────────────────────────────────────────

def _write(dsn, fn):
    import psycopg
    with psycopg.connect(dsn) as c:
        out = fn(c)
        c.commit()
    return out


def _world(dsn):
    """Finance (fin), bound to the default catalog. Tools: search_docs (granted to fin and to every gateway service
    principal) and delete_repo (granted to nobody: withheld on every path). A token for fin."""
    def build(c):
        from context_compiler.metrics.postgres import SCHEMA_SQL
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
        ns_search = store.create_namespace(c, catalog.CAT_DEFAULT, "search tools", "alice")
        ns_delete = store.create_namespace(c, catalog.CAT_DEFAULT, "delete tools", "alice")
        bind = [{"catalog": catalog.CAT_DEFAULT, "access": "read_write"}]
        wf = ws.create_workspace(c, "Finance", "", bind, None, ["fin"], [], False, "alice")
        tas.register_tool(c, ns_search, "tool", "search_docs", "", "alice")
        tas.register_tool(c, ns_delete, "tool", "delete_repo", "", "alice")
        store.set_grant(c, "fin", ns_search, "read", "alice")
        ws.put_settings(c, {"unattributed_requests": "flag", "allow_client_provider_keys": False}, "alice")
        token = ws.create_token(c, wf, "fin", "t", 30, None, actor="fin")["token"]
        return {"fin": wf, "token": token, "ns_search": ns_search}
    return _write(dsn, build)


def _service_principal(db, name):
    """A gateway's service principal: a member of Finance with the same tool grant as fin (so the intersection of
    person and gateway grants the person's tools exactly)."""
    def go(c):
        sp = idp_store.create_service_principal(c, name, "alice")["principal_id"]
        ws.set_member(c, db["fin"], sp, "user", "alice")
        store.set_grant(c, sp, db["ns_search"], "read", "alice")
        return sp
    return _write(db["dsn"], go)


@contextlib.contextmanager
def _replica(dsn):
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(dsn, min_size=1, max_size=8, open=True)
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


def _clear_gateways(db):
    def go(c):
        for g in gs.list_gateways(c):
            gs.delete_gateway(c, g["gateway_id"], "alice")
    _write(db["dsn"], go)


def _register(db, fields, key=True):
    """The install's gateway for this path (every earlier one removed first); a gateway key in Finance when the
    gateway is inbound."""
    _clear_gateways(db)

    def go(c):
        gid = gs.create_gateway(c, "org_default", fields, "alice")
        k = gs.issue_gateway_key(c, gid, db["fin"], "k", "alice")["token"] if key and fields.get("inbound") else None
        return gid, k
    return _write(db["dsn"], go)


class CountingBudgets:
    """The real BudgetSync, with every charge's answer kept (micros per served request)."""

    def __init__(self, sync):
        self._sync, self.charged = sync, []

    def charge(self, workspace, model, usage, now=None, **kw):
        r = self._sync.charge(workspace, model, usage, now, **kw)
        self.charged.append((workspace, model, r))
        return r

    def __getattr__(self, name):
        return getattr(self._sync, name)


def _period():
    return budgets.period_of(time.time())["key"]


def _ledger(db):
    tot = _write(db["dsn"], lambda c: cs.ledger_totals(c, _period())).get(db["fin"]) or {"micros": 0, "requests": 0}
    return tot["micros"], tot["requests"]


@contextlib.contextmanager
def _cc(proxy, mp, rep, db, upstream, hop_key=None, clear=True):
    """A shared-mode AQ proxy on replica `rep`: its upstream `upstream` (a base URL), the outbound glue built for that
    upstream (a registered outbound gateway at that address applies, anything else is a provider), the inbound path
    on, a real BudgetSync and a PostgresSink on the scratch database."""
    from context_compiler.metrics.postgres import PostgresSink
    from psycopg_pool import ConnectionPool
    mp.setattr(proxy, "INSTALL_MODE", "shared")
    mp.setattr(proxy, "PROVIDER_KEYS", dict(KEYS))
    mp.setattr(proxy, "_ATTR_OUTCOMES", {})
    assert proxy.DECISION_SUMMARY_STORED is True
    inbound = gi.GatewayInbound(rep.pool, rep.listener, hop_key, flush_s=0.05)
    rep.resolver.set_inbound(inbound)
    up = gu.GatewayUpstream(rep.pool, upstream, rep.listener, hop_key, flush_s=0.05)
    bpool = ConnectionPool(db["dsn"], min_size=1, max_size=2, open=True)
    sync = budget_sync.BudgetSync(bpool, "px_" + uuid.uuid4().hex[:12])
    sync.sync_once()
    books = CountingBudgets(sync)
    sink, pg = ps.Sink(), PostgresSink(db["dsn"])
    s = ps.start(proxy, mp, TraceWriter(sink), pg=pg, identity=rep.ident, tool_access=rep.ta, budgets=books,
                 clear=clear)
    mp.setattr(proxy, "ANTHROPIC_API", urlsplit(upstream).netloc)
    mp.setattr(proxy, "GATEWAYS", up)
    mp.setattr(proxy, "GATEWAY_INBOUND", inbound)
    env = types.SimpleNamespace(s=s, sink=sink, pg=pg, books=books, sync=sync, up=up, inbound=inbound, proxy=proxy,
                                url="http://%s:%d" % s.addr)
    try:
        yield env
    finally:
        s.close()
        up.close()
        inbound.close()
        rep.resolver.set_inbound(None)
        sync.stop()
        bpool.close()


def _post(base, path, headers, body):
    """POST to a loopback server; (status, body bytes). A stream is read to its end."""
    u = urlsplit(base)
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=60)
    try:
        c.request("POST", path, body=body, headers=dict(headers))
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()


def _cred(family, token):
    return [("x-api-key", token)] if family == "anthropic" else [("authorization", "Bearer " + token)]


def _cc_requests(env):
    return len(env.s.handled)


def _settle(env, n):
    assert env.s.settle(n, timeout=15), f"the proxy did not handle {n} requests"


def _summaries(env, since):
    """Decision JSON texts of the trace rows after index `since`, in order."""
    out = []
    for r in env.sink.rows[since:]:
        if r["component"] == "decision_summary":
            assert r["action"] == "applied", r
            out.append(json.loads(r["detail"])["summary"])
    return out


# ── budget around c15 ────────────────────────────────────────────────────────────────────────────────────────────

@contextlib.contextmanager
def _exhausted(db, syncs):
    """Finance's budget exhausted (a 1 cent block budget under the spend so far) for one request."""
    _write(db["dsn"], lambda c: cs.put_budget(c, db["fin"], "0.01", 80, "block", "alice"))
    for s in syncs:
        assert s.sync_once()
    try:
        yield
    finally:
        _write(db["dsn"], lambda c: cs.delete_budget(c, db["fin"], "alice"))
        for s in syncs:
            assert s.sync_once()


GUARD_RULE = {"id": "corpus_secret_pattern", "on": "before_request", "scope": "request",
              "when": {"all": [{"metric": "request.model", "op": "matches", "value": "."}]},
              "then": [{"action": "block"}]}


@contextlib.contextmanager
def _guarded(proxy):
    """A blocking guard rule (the runaway guard's engine, a configured rule) in force for one request: the corpus's
    guard-blocked entry (the real rule engine decides; the rule matches any model, so it is on for that entry only)."""
    proxy.guard.apply_snapshot(settings={}, rules=[GUARD_RULE])
    try:
        yield
    finally:
        proxy.guard.apply_snapshot(settings={}, rules=[])


# ── one path ─────────────────────────────────────────────────────────────────────────────────────────────────────

def _sent_status(entry):
    """The status the client sees for an entry on a path with a gateway (the gateway falls back on c18)."""
    return {"tool_refused": 403, "budget_blocked": 400, "guard_blocked": 400}.get(entry["outcome"], 200)


def _run_entries(env, db, send, gateway_falls_back, syncs):
    """Send every corpus entry with `send(entry) -> (status, body)`. Returns {id: [decision JSON texts]} and
    {id: status}. c18's model fails once at the provider; c15 runs under an exhausted budget."""
    summaries, statuses = {}, {}
    for e in CORPUS:
        before_rows, before_n = len(env.sink.rows), _cc_requests(env)
        if e["id"] == "c18":
            env.provider.fail_model(SONNET, 529, times=1)
        ctx = (_exhausted(db, syncs) if e["outcome"] == "budget_blocked" else
               _guarded(env.proxy) if e["outcome"] == "guard_blocked" else contextlib.nullcontext())
        with ctx:
            status, body = send(e)
            # every AQ request of this entry (two for an inbound fallback: the failed one and the retried one)
            cc_calls = 2 if (e["id"] == "c18" and gateway_falls_back == "inbound") else 1
            _settle(env, before_n + cc_calls)
        statuses[e["id"]] = status
        if e["id"] == "c18" and gateway_falls_back is None:
            assert status == 529, (status, body[:300])
        else:
            assert status == _sent_status(e), (e["id"], status, body[:300])
        summaries[e["id"]] = _summaries(env, before_rows)
        assert len(summaries[e["id"]]) == cc_calls, (e["id"], summaries[e["id"]])
    return summaries, statuses


def _served(path):
    """The corpus entries the path's AQ proxy charges (c18 fails on the direct path)."""
    return [e for e in CORPUS if e["reaches_provider"] and not (path == "direct" and e["id"] == "c18")]


def _usage_rows(db, request_ids):
    def go(c):
        return c.execute("""SELECT request_id, model, input_tokens, cache_read_tokens, cache_write_tokens,
                                   cache_write_1h_tokens, output_tokens
                            FROM cc_llm_usage WHERE request_id = ANY(%s)""", (list(request_ids),)).fetchall()
    cols = ("request_id", "model", "input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens",
            "output_tokens")
    return [dict(zip(cols, r)) for r in _write(db["dsn"], go)]


def _cc_price_micros(row):
    """AQ's price (cc_rules, the pages' and budgets' table) of one usage row, in micro-dollars."""
    group = {"key": "x", "model": row["model"], "miss": False, "requests": 1, "billed": 1, "approx": 0,
             **{k: int(row[k] or 0) for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens",
                                               "cache_write_1h_tokens", "output_tokens")}}
    return round(spend.price([group])["x"]["cost_usd"] * 1e6)


def _reconcile(rep, gid):
    job = gr.Reconciler(rep.pool, clock=lambda: time.time() + gr.SETTLE_S + 5,
                        client_options={"portkey": {"poll_s": 0.01}})
    assert job.run_now(gid) is not None
    with rep.pool.connection() as c:
        runs = {r["direction"]: r for r in reversed(gs.list_reconciliations(c, gid))}
        costs = gs.read_gateway_costs(c, gid)
    return runs, costs


def _finish(env, db, path, summaries, statuses, provider, rep=None, gid=None, ledger0=None):
    """Flush every writer, then collect what the assertions read."""
    assert env.pg.flush(15)
    env.up.flush()
    env.inbound.flush()
    assert env.sync.sync_once()
    request_ids = {r["request_id"] for r in env.sink.rows}
    usage = _usage_rows(db, request_ids)
    ledger = _ledger(db)
    out = types.SimpleNamespace(path=path, summaries=summaries, statuses=statuses, provider=provider, usage=usage,
                                charged=list(env.books.charged), ledger=(ledger[0] - ledger0[0], ledger[1] - ledger0[1]),
                                runs=None, costs=None, gid=gid)
    if gid is not None:
        out.runs, out.costs = _reconcile(rep, gid)
    return out


# ── paths ────────────────────────────────────────────────────────────────────────────────────────────────────────

def _path_direct(proxy, mp, rep, db):
    provider = FakeProvider()
    with serve(provider) as prov, _cc(proxy, mp, rep, db, prov.url) as env:
        env.provider = provider
        ledger0 = _ledger(db)

        def send(e):
            path, headers, body = corpus_request(e)
            return _post(env.url, path, headers + _cred(e["family"], db["token"]) + [(SESSION, str(uuid.uuid4()))],
                         body)
        summaries, statuses = _run_entries(env, db, send, None, [env.sync])
        return _finish(env, db, "direct", summaries, statuses, provider, ledger0=ledger0)


def _litellm_fake(upstream, **kw):
    fake = FakeLiteLLM(upstream, master_key=LL_MASTER, **kw)
    fake.set_fallback(SONNET, HAIKU)
    return fake


def _path_cc_litellm(proxy, mp, rep, db):
    provider = FakeProvider()
    fake = _litellm_fake(provider)
    fake.add_key("sk-gw-ll-default", alias="cc")
    with serve(fake) as served:
        gid, _ = _register(db, {"name": "litellm out", "kind": "litellm", "base_url": served.url,
                                "admin_url": served.url, "log_credential_ref": "env:CC_GW_SECRET_LL_LOGS",
                                "outbound": True, "outbound_credentials": "managed",
                                "default_key_ref": "env:CC_GW_SECRET_LL_DEFAULT"})
        with _cc(proxy, mp, rep, db, served.url) as env:
            env.provider = provider
            ledger0 = _ledger(db)

            def send(e):
                path, headers, body = corpus_request(e, "litellm")
                return _post(env.url, path,
                             headers + _cred(e["family"], db["token"]) + [(SESSION, str(uuid.uuid4()))], body)
            summaries, statuses = _run_entries(env, db, send, "outbound", [env.sync])
            return _finish(env, db, "cc_litellm", summaries, statuses, provider, rep, gid, ledger0)


def _portkey_configs(fake, vk_anth, vk_oai):
    fake.add_config("cfg-anth", {"targets": [{"virtual_key": vk_anth},
                                             {"virtual_key": vk_anth, "override_params": {"model": HAIKU}}]})
    fake.add_config("cfg-oai", {"targets": [{"virtual_key": vk_oai}]})


def _portkey_config_header(e):
    return [("x-portkey-config", "cfg-anth" if e["family"] == "anthropic" else "cfg-oai")]


def _path_cc_portkey(proxy, mp, rep, db):
    provider = FakeProvider()
    fake = FakePortkey(provider)
    for k in ("pk-gw-default", PK_ADMIN):
        fake.add_api_key(k)
    fake.add_virtual_key("vk-anth", "anthropic", "sk-ant-portkey-held")
    fake.add_virtual_key("vk-oai", "openai", "sk-openai-portkey-held")
    _portkey_configs(fake, "vk-anth", "vk-oai")
    with serve(fake) as served:
        fake.public_url = served.url
        gid, _ = _register(db, {"name": "portkey out", "kind": "portkey", "base_url": served.url,
                                "admin_url": served.url + "/v1", "log_credential_ref": "env:CC_GW_SECRET_PK_LOGS",
                                "outbound": True, "outbound_credentials": "managed",
                                "default_key_ref": "env:CC_GW_SECRET_PK_DEFAULT"})
        with _cc(proxy, mp, rep, db, served.url) as env:
            env.provider = provider
            ledger0 = _ledger(db)

            def send(e):
                path, headers, body = corpus_request(e, "portkey")
                return _post(env.url, path, headers + _portkey_config_header(e) + _cred(e["family"], db["token"])
                             + [(SESSION, str(uuid.uuid4()))], body)
            summaries, statuses = _run_entries(env, db, send, "outbound", [env.sync])
            return _finish(env, db, "cc_portkey", summaries, statuses, provider, rep, gid, ledger0)


def _path_litellm_cc(proxy, mp, rep, db, mode, tmp_path):
    provider = FakeProvider()
    with serve(provider) as prov, _cc(proxy, mp, rep, db, prov.url) as env:
        env.provider = provider
        sp = _service_principal(db, f"litellm {mode} sp")
        fields = {"name": f"litellm in {mode}", "kind": "litellm", "base_url": "http://127.0.0.1:9",
                  "log_credential_ref": "env:CC_GW_SECRET_LL_LOGS", "inbound": True, "inbound_identity": mode,
                  "principal_id": sp}
        if mode == "asserted":
            fields["assertion_secret_ref"] = "env:CC_GW_SECRET_ASSERT"
        fake = _litellm_fake(env.url, forward_client_headers=True)
        with serve(fake) as served:
            fields["admin_url"] = served.url
            gid, key = _register(db, fields)
            fake.gateway_key = key
            if mode == "asserted":
                m = tmp_path / "users.json"
                m.write_text(json.dumps({"lu-fin": "fin"}), encoding="utf-8")
                fake.pre_call_hook = lg.CCAssertionHook(gateway_id=gid, secret=ASSERT_SECRET, user_map=str(m), env={})
            fake.add_key(CLIENT_KEY, alias="client", user_id="lu-fin", metadata={"cc_workspace": db["fin"]})
            ledger0 = _ledger(db)

            def send(e):
                path, headers, body = corpus_request(e, "litellm")
                headers += [("authorization", "Bearer " + CLIENT_KEY), (SESSION, str(uuid.uuid4()))]
                if mode == "user_token":
                    headers.append(("X-CC-User-Token", db["token"]))
                r = fake.handle("POST", path, headers, body)
                return r.status, r.body
            summaries, statuses = _run_entries(env, db, send, "inbound", [env.sync])
            return _finish(env, db, f"litellm_cc_{mode}", summaries, statuses, provider, rep, gid, ledger0)


def _path_portkey_cc(proxy, mp, rep, db):
    provider = FakeProvider()
    with serve(provider) as prov, _cc(proxy, mp, rep, db, prov.url) as env:
        env.provider = provider
        sp = _service_principal(db, "portkey user_token sp")
        fake = FakePortkey(None)
        for k in ("pk-client", PK_ADMIN):
            fake.add_api_key(k)
        with serve(fake) as served:
            fake.public_url = served.url
            gid, key = _register(db, {"name": "portkey in", "kind": "portkey", "base_url": "http://127.0.0.1:9",
                                      "admin_url": served.url + "/v1",
                                      "log_credential_ref": "env:CC_GW_SECRET_PK_LOGS", "inbound": True,
                                      "inbound_identity": "user_token", "principal_id": sp})
            fake.add_virtual_key("cc-anth", "anthropic", key, upstream=env.url)
            fake.add_virtual_key("cc-oai", "openai", key, upstream=env.url)
            _portkey_configs(fake, "cc-anth", "cc-oai")
            ledger0 = _ledger(db)

            def send(e):
                path, headers, body = corpus_request(e, "portkey")
                headers += [("x-portkey-api-key", "pk-client"), *_portkey_config_header(e),
                            ("x-portkey-forward-headers", json.dumps(["x-cc-user-token", SESSION])),
                            ("X-CC-User-Token", db["token"]), (SESSION, str(uuid.uuid4()))]
                r = fake.handle("POST", path, headers, body)
                return r.status, r.body
            summaries, statuses = _run_entries(env, db, send, "inbound", [env.sync])
            return _finish(env, db, "portkey_cc_user_token", summaries, statuses, provider, rep, gid, ledger0)


# ── fixtures ─────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_gateway_corpus_test")


@pytest.fixture(scope="module")
def proxy_b():
    return ps.load_proxy("cc_proxy_gateway_corpus_test_b")


@pytest.fixture(scope="module")
def db():
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    with scratch_dsn("cc_gwcorp") as dsn:
        info = _world(dsn)
        with _replica(dsn) as rep:
            yield {"dsn": dsn, "rep": rep, **info}


@pytest.fixture(scope="module")
def runs(proxy, db, tmp_path_factory):
    """Every path run once, in turn, on the module database: {path: result}."""
    out = {}
    with pytest.MonkeyPatch.context() as mp:
        for k, v in SECRETS.items():
            mp.setenv(k, v)
        mp.setenv(gs.LOOPBACK_ENV, "1")
        mp.delenv("CC_GATEWAY_ALLOWED_HOSTS", raising=False)
        rep = db["rep"]
        for path in PATHS:
            with pytest.MonkeyPatch.context() as pmp:
                if path == "direct":
                    out[path] = _path_direct(proxy, pmp, rep, db)
                elif path == "cc_litellm":
                    out[path] = _path_cc_litellm(proxy, pmp, rep, db)
                elif path == "cc_portkey":
                    out[path] = _path_cc_portkey(proxy, pmp, rep, db)
                elif path == "portkey_cc_user_token":
                    out[path] = _path_portkey_cc(proxy, pmp, rep, db)
                else:
                    mode = path.rsplit("_cc_", 1)[1]
                    out[path] = _path_litellm_cc(proxy, pmp, rep, db, mode, tmp_path_factory.mktemp(path))
    return out


# ── assertions ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_decision_json_is_byte_identical_on_every_path(runs):
    direct = runs["direct"].summaries
    for e in CORPUS:
        texts = direct[e["id"]]
        assert len(texts) == 1 and texts[0], (e["id"], texts)
        for path in PATHS:
            got = set(runs[path].summaries[e["id"]])
            assert got == {texts[0]}, (e["id"], path, got, texts[0])


def test_decision_json_says_what_was_decided(runs):
    s = {cid: json.loads(t[0]) for cid, t in runs["direct"].summaries.items()}
    assert len({json.dumps(v, sort_keys=True) for v in s.values()}) > 1  # entries differ where decisions differ
    flat = {cid: json.dumps(v) for cid, v in s.items()}
    assert "fin" in flat["c01"]
    for cid in ("c11", "c12"):
        assert "search_docs" in flat[cid] and "delete_repo" in flat[cid], flat[cid]
    for cid in ("c13", "c14", "c15", "c16"):
        assert flat[cid] != flat["c01"]
    assert "budget_exhausted" in flat["c15"]
    assert s["c16"]["guard"] == {"action": "blocked", "rules": [GUARD_RULE["id"]]}  # the rule that blocked
    assert s["c13"]["forwarded"] is False and s["c01"]["forwarded"] is True


@pytest.mark.parametrize("path", PATHS)
def test_refused_entries_never_reach_the_provider(runs, path):
    r = runs[path]
    for cid in BLOCKED:
        assert r.provider.requests_for(cid) == [], (path, cid)
    for e in _served(path):
        assert r.provider.requests_for(e["id"]), (path, e["id"])


@pytest.mark.parametrize("path", PATHS)
def test_the_ledger_moves_by_one_charge_per_served_request(runs, path):
    r = runs[path]
    served = _served(path)
    assert len(r.usage) == len(served), (path, len(r.usage), len(served))
    micros, requests = r.ledger
    assert requests == len(served)  # each served request charged once, none twice, none refused
    assert all(ch[2].get("ok") for ch in r.charged) and len(r.charged) == len(served)
    assert micros == sum(ch[2]["micros"] for ch in r.charged)
    # AQ's own price of each usage row (the pages' table; the book prices in integers, the pages' float path may
    # round a row the other way by one micro-dollar)
    assert abs(micros - sum(_cc_price_micros(u) for u in r.usage)) <= len(r.usage)
    corpus = sum(Decimal(e["expected_cost_usd"]) for e in served) * 1_000_000
    assert abs(Decimal(micros) - corpus) <= corpus / 100, (path, micros, corpus)  # the independent price, within 1%


@pytest.mark.parametrize("path,direction", [("cc_litellm", "outbound"), ("cc_portkey", "outbound"),
                                            ("litellm_cc_user_token", "inbound"),
                                            ("portkey_cc_user_token", "inbound"),
                                            ("litellm_cc_asserted", "inbound")])
def test_reconciliation_is_ok_within_one_percent_with_equal_tokens(runs, path, direction):
    r = runs[path]
    served = _served(path)
    run = r.runs[direction]
    t = run["totals"]
    assert run["verdict"] == "ok" and run["error"] is None, run
    assert t["matched"] == len(served) and t["unmatched_cc"] == 0 and t["unmatched_gw"] == 0, t
    assert t["gw_micros"] > 0 and abs(t["diff_micros"]) * 100 <= t["gw_micros"], t
    if direction == "outbound":
        assert t["matched_by"]["cc_request_id"] == len(served), t  # every request carried AQ's id (G7)
    classes = [d["class"] for d in run["discrepancies"] or ()]
    assert "token_mismatch" not in classes
    if direction == "outbound":
        # c18: the gateway fell back to Haiku; AQ records (and charges) the model the client asked for, so the one
        # request is a model_mismatch (AQ over-counts, never under-counts); within the 1% total
        assert classes == ["model_mismatch"], run["discrepancies"]
    else:
        assert classes == [], run["discrepancies"]  # inbound: AQ called the provider itself, same model both sides
    by_rid = {str(u["request_id"]): u for u in r.usage}
    matched = [c for c in r.costs if c["matched_request_id"]]
    assert len(matched) == len(served)
    for c in matched:
        u = by_rid[c["matched_request_id"]]
        cc_input = u["input_tokens"] + u["cache_read_tokens"] + u["cache_write_tokens"]
        assert (c["input_tokens"], c["output_tokens"]) == (cc_input, u["output_tokens"]), (c, u)


def test_a_relay_through_litellm_is_charged_once(proxy, proxy_b, db, runs):
    """AQ -> LiteLLM -> AQ on one install: the outer proxy charges, the inner one (hop marker verified) checks the
    budget and records the relay, never charges; the ledger moves by the served requests' cost once."""
    entries = [e for e in CORPUS if e["id"] in RELAY_ENTRIES]
    hop_key = gu.hop_key_value({"env": "CC_TEST_HOP"}, env={"CC_TEST_HOP": HOP_SECRET})
    with pytest.MonkeyPatch.context() as mp:
        for k, v in SECRETS.items():
            mp.setenv(k, v)
        mp.setenv(gs.LOOPBACK_ENV, "1")
        provider = FakeProvider()
        with serve(provider) as prov, _cc(proxy_b, mp, db["rep"], db, prov.url, hop_key=hop_key) as inner:
            sp = _service_principal(db, "relay sp")
            fake = _litellm_fake(inner.url, forward_client_headers=True)
            fake.add_key("sk-gw-ll-default", alias="cc")
            with serve(fake) as served:
                gid, key = _register(db, {"name": "relay", "kind": "litellm", "base_url": served.url,
                                          "admin_url": served.url, "log_credential_ref": "env:CC_GW_SECRET_LL_LOGS",
                                          "outbound": True, "outbound_credentials": "managed",
                                          "default_key_ref": "env:CC_GW_SECRET_LL_DEFAULT", "inbound": True,
                                          "principal_id": sp})
                fake.gateway_key = key
                with _replica(db["dsn"]) as rep_a, _cc(proxy, mp, rep_a, db, served.url, hop_key=hop_key,
                                                       clear=False) as outer:
                    ledger0 = _ledger(db)
                    for n, e in enumerate(entries, start=1):
                        path, headers, body = corpus_request(e, "litellm")
                        status, reply = _post(outer.url, path, headers + _cred(e["family"], db["token"])
                                              + [(SESSION, str(uuid.uuid4()))], body)
                        assert status == 200, (e["id"], reply[:300])
                        _settle(outer, n)
                        _settle(inner, n)
                    assert outer.pg.flush(15) and inner.pg.flush(15)
                    outer.up.flush()
                    inner.inbound.flush()
                    assert outer.sync.sync_once() and inner.sync.sync_once()
                    micros, requests = (a - b for a, b in zip(_ledger(db), ledger0))
                    assert inner.books.charged == []  # checked, never charged
                    assert len(outer.books.charged) == len(entries) and requests == len(entries)
                    corpus = sum(Decimal(e["expected_cost_usd"]) for e in entries) * 1_000_000
                    assert micros == sum(ch[2]["micros"] for ch in outer.books.charged)
                    assert abs(Decimal(micros) - corpus) <= corpus / 100
                    rows = _write(db["dsn"], lambda c: gs.read_request_gateways(c, gid))
                    outer_ids = {r["request_id"] for r in rows if r["direction"] == "outbound"}
                    assert len(outer_ids) == len(entries)
                    assert sorted(r["relay_of"] for r in rows if r["direction"] == "inbound") == sorted(outer_ids)
