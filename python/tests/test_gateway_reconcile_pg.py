"""C3 R3 gateway reconciliation job (gateway_reconcile.py; plan 2026-10-22-c3-r3-gateways G14-G24) against the Task 5
fake gateways and a scratch Postgres database. AQ's side is recorded as the proxy records it (a `cc_llm_usage` row
and a `cc_request_gateways` record from the reply's headers, read by the core's `reply_facts`); the end-to-end
proxy path is Task 11's corpus test."""
from __future__ import annotations

import functools
import json
import threading
import time
import uuid
from datetime import datetime, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import catalog_store as store, cost_store as cs, gateway_core, gateway_reconcile as gr
from context_compiler import gateway_store as gs, idp_store
from fake_gateways import (FakeLiteLLM, FakePortkey, FakeProvider, corpus_request, hget, load_corpus, parse_usage,
                           serve, usage_cost_usd)

pytestmark = requires_postgres
USERS = [("alice", "admin", True)]
SENT = [e for e in load_corpus() if e["reaches_provider"]]
LL_KEY, PK_KEY, PK_ADMIN, LL_MASTER = "sk-team-a", "pk-team-a", "pk-admin-logs", "sk-litellm-master"
MARK = "ZZPROMPTMARKZZ"


# --- the world -----------------------------------------------------------------------------------------------------

@pytest.fixture
def dsn():
    with scratch_dsn("cc_gwrec") as d:
        yield d


@pytest.fixture
def pool(dsn, monkeypatch):
    import psycopg
    from psycopg_pool import ConnectionPool
    from context_compiler.metrics.postgres import SCHEMA_SQL
    monkeypatch.delenv("CC_GATEWAY_ALLOWED_HOSTS", raising=False)
    monkeypatch.setenv("CC_GATEWAY_ALLOW_LOOPBACK_HTTP", "1")
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, USERS)
        c.commit()
    p = ConnectionPool(dsn, min_size=1, max_size=6, open=True)
    try:
        yield p
    finally:
        p.close()


def _litellm(**kw):
    prov = FakeProvider()
    ll = FakeLiteLLM(prov, master_key=LL_MASTER, **kw)
    ll.add_key(LL_KEY, alias="team-a", team_id="t-a")
    return prov, ll


def _portkey(**kw):
    prov = FakeProvider()
    pk = FakePortkey(prov, **kw)
    for k in (PK_KEY, PK_ADMIN):
        pk.add_api_key(k)
    pk.add_virtual_key("vk-anthropic", "anthropic", "sk-ant-held")
    pk.add_virtual_key("vk-openai", "openai", "sk-oai-held")
    pk.add_config("pc-cache", {"cache": {"mode": "simple"}, "targets": [{"virtual_key": "vk-anthropic"}]})
    return prov, pk


@pytest.fixture
def stack(request):
    """`(kind, fake, served)`; Portkey's signed download URL points at the served fake."""
    kind = request.param if hasattr(request, "param") else "litellm"
    _, fake = _litellm() if kind == "litellm" else _portkey()
    with serve(fake) as s:
        if kind == "portkey":
            fake.public_url = s.url
        yield kind, fake, s


def _register(pool, kind, url, monkeypatch, *, outbound=True, inbound=False, ref="env:CC_GW_SECRET_LOGS", **extra):
    monkeypatch.setenv("CC_GW_SECRET_LOGS", LL_MASTER if kind == "litellm" else PK_ADMIN)
    with pool.connection() as c:
        fields = {"name": kind, "kind": kind, "base_url": url, "admin_url": url if kind == "litellm" else url + "/v1",
                  "log_credential_ref": ref, "outbound": outbound, **extra}
        if inbound:
            fields.update(inbound=True, principal_id=idp_store.create_service_principal(c, kind + "-sp", "alice")
                          ["principal_id"])
        gid = gs.create_gateway(c, "org_default", fields, "alice")
        c.commit()
    return gid


def _send(fake, kind, entry, rid=None, extra=(), vk=True):
    """The client's request through the gateway; with `rid`, AQ's `cc_request_id` merged into the metadata header
    (G7). Returns (reply, normalised usage, reply model)."""
    path, headers, body = corpus_request(entry, kind)
    mh = "x-litellm-spend-logs-metadata" if kind == "litellm" else "x-portkey-metadata"
    if rid:
        base = json.loads(hget(headers, mh) or "{}")
        headers = [(k, v) for k, v in headers if k.lower() != mh] + [(mh, json.dumps({**base, "cc_request_id": rid}))]
    if kind == "litellm":
        auth = [("authorization", "Bearer " + LL_KEY)]
    else:
        auth = [("x-portkey-api-key", PK_KEY)] + ([("x-portkey-virtual-key", "vk-" + entry["family"])] if vk else [])
    r = fake.handle("POST", path, auth + headers + list(extra), body)
    assert r.status == 200, r.body[:200]
    usage, model, _ = parse_usage(entry["family"], r.body, entry["stream"])
    return r, usage, model


def _record(pool, gid, direction, rid, model, usage, *, facts=None, correlation="none", relay_of=None, at=None,
            latency_ms=None):
    """What the proxy records for one request: its usage row (written when the reply's usage arrived, with the
    request's latency) and its gateway record."""
    facts = facts or {}
    with pool.connection() as c:
        c.execute("""INSERT INTO cc_llm_usage (model, input_tokens, cache_read_tokens, cache_write_tokens,
                     cache_write_1h_tokens, output_tokens, request_id, created_at, latency_ms)
                     VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                  (model, usage["input"], usage["cache_read"], usage["cache_write_5m"] + usage["cache_write_1h"],
                   usage["cache_write_1h"], usage["output"], rid, at or datetime.now(timezone.utc), latency_ms))
        assert gs.record_request_gateways(c, [{
            "request_id": rid, "gateway_id": gid, "direction": direction, "correlation": correlation,
            "gateway_call_id": facts.get("gateway_call_id"), "provisional_cost_micros": facts.get("provisional_cost_micros"),
            "gateway_cache_hit": bool(facts.get("gateway_cache_hit")), "relay_of": relay_of}]) == 1
        c.commit()


def outbound(pool, gid, fake, kind, entry, extra=(), vk=True, at=None):
    rid = str(uuid.uuid4())
    r, usage, model = _send(fake, kind, entry, rid, extra, vk)
    _record(pool, gid, "outbound", rid, model, usage, facts=gateway_core.reply_facts(kind, r.headers),
            correlation="merged", at=at)
    return rid


def inbound(pool, gid, fake, kind, entry):
    """The gateway's client calls the gateway, whose upstream is AQ (the fake provider stands in for it); AQ records
    the request it served, without any gateway id (G19: fingerprint)."""
    rid = str(uuid.uuid4())
    _, usage, model = _send(fake, kind, entry)
    _record(pool, gid, "inbound", rid, model, usage)
    return rid


def _job(pool, **kw):
    kw.setdefault("clock", lambda: time.time() + gr.SETTLE_S + 5)
    kw.setdefault("client_options", {"portkey": {"poll_s": 0.01}})
    return gr.Reconciler(pool, **kw)


def _runs(pool, gid):
    with pool.connection() as c:
        return {r["direction"]: r for r in reversed(gs.list_reconciliations(c, gid))}  # the newest per direction


def _costs(pool, gid):
    with pool.connection() as c:
        return gs.read_gateway_costs(c, gid)


def _one(out, gid, direction="outbound"):
    runs = {r["direction"]: r for r in out[gid]}
    return runs[direction]


# --- corpus: ok within 1% ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("stack", ["litellm", "portkey"], indirect=True)
def test_corpus_outbound_reconciles_ok_all_matched(pool, stack, monkeypatch):
    kind, fake, s = stack
    gid = _register(pool, kind, s.url, monkeypatch)
    rids = [outbound(pool, gid, fake, kind, e) for e in SENT]
    out = _job(pool).tick()
    assert _one(out, gid)["verdict"] == "ok"
    run = _runs(pool, gid)["outbound"]
    t = run["totals"]
    assert run["verdict"] == "ok" and run["error"] is None
    assert t["matched"] == len(SENT) and t["unmatched_cc"] == 0 and t["unmatched_gw"] == 0
    assert t["matched_by"]["cc_request_id"] == len(SENT)  # every request merged its id
    assert abs(t["diff_micros"]) * 100 <= t["gw_micros"] and t["gw_micros"] > 0
    costs = _costs(pool, gid)
    assert len(costs) == len(SENT) and {c["matched_request_id"] for c in costs} == set(rids)
    assert "inbound" not in _runs(pool, gid)


@pytest.mark.parametrize("stack", ["litellm", "portkey"], indirect=True)
def test_corpus_inbound_reconciles_ok_by_fingerprint(pool, stack, monkeypatch):
    kind, fake, s = stack
    gid = _register(pool, kind, s.url, monkeypatch, outbound=False, inbound=True)
    for e in SENT:
        inbound(pool, gid, fake, kind, e)
    _job(pool).tick()
    run = _runs(pool, gid)["inbound"]
    t = run["totals"]
    assert run["verdict"] == "ok", t
    assert t["matched"] == len(SENT) and t["matched_by"]["fingerprint"] == len(SENT)
    assert t["unmatched_cc"] == 0 and t["unmatched_gw"] == 0 and abs(t["diff_micros"]) * 100 <= t["gw_micros"]


# --- discrepancies -------------------------------------------------------------------------------------------------

def test_price_drift_of_one_and_a_half_percent_is_drift_with_price_mismatch(pool, stack, monkeypatch):
    kind, fake, s = stack
    for m in ("claude-sonnet-4-5", "claude-haiku-4-5", "gpt-4o", "gpt-4o-mini"):
        fake.price_drift(m, "1.015")
    gid = _register(pool, kind, s.url, monkeypatch)
    for e in SENT:
        outbound(pool, gid, fake, kind, e)
    _job(pool).tick()
    run = _runs(pool, gid)["outbound"]
    assert run["verdict"] == "drift" and run["totals"]["matched"] == len(SENT)
    costs = _costs(pool, gid)
    # 1.5% of a request under ~200 micro-dollars is within the 2-micro floor (G21): not a discrepancy
    assert {c["class"] for c in costs if c["cost_micros"] >= 200} == {"price_mismatch"}
    assert all(c["class"] is None for c in costs if c["cost_micros"] < 130)
    assert run["classes"]["price_mismatch"] == len([c for c in costs if c["class"]]) >= len(SENT) - 2
    assert {d["class"] for d in run["discrepancies"]} == {"price_mismatch"}


def test_fallback_is_a_model_mismatch_only_when_the_gateway_logs_another_model(pool, stack, monkeypatch):
    kind, fake, s = stack
    prov = fake.upstream
    fake.set_fallback("claude-sonnet-4-5", "claude-haiku-4-5")
    prov.fail_model("claude-sonnet-4-5", 529)
    gid = _register(pool, kind, s.url, monkeypatch)
    e = next(x for x in SENT if x["id"] == "c18")
    same = outbound(pool, gid, fake, kind, e)          # the gateway logs the model that answered: no mismatch
    other = outbound(pool, gid, fake, kind, e)
    _, row = fake.spend_logs[-1]                       # this one is logged (and priced) at the requested model
    row["model"] = "claude-sonnet-4-5"
    row["spend"] = float(usage_cost_usd("claude-sonnet-4-5", e["usage"]))
    _job(pool).tick()
    run = _runs(pool, gid)["outbound"]
    assert run["classes"]["model_mismatch"] == 1
    by = {c["matched_request_id"]: c["class"] for c in _costs(pool, gid)}
    assert by == {same: None, other: "model_mismatch"}


def test_litellm_cache_hit_is_classed_gateway_cache_hit(pool, monkeypatch):
    _, ll = _litellm(cache=True)
    with serve(ll) as s:
        gid = _register(pool, "litellm", s.url, monkeypatch)
        e = SENT[0]
        outbound(pool, gid, ll, "litellm", e)
        hit = outbound(pool, gid, ll, "litellm", e)
        _job(pool).tick()
    run = _runs(pool, gid)["outbound"]
    assert run["classes"]["gateway_cache_hit"] == 1 and run["totals"]["matched"] == 2
    assert [d["cc_request_id"] for d in run["discrepancies"] if d["class"] == "gateway_cache_hit"] == [hit]


def test_portkey_cache_hit_comes_from_ccs_reply_header_record(pool, monkeypatch):
    _, pk = _portkey()
    with serve(pk) as s:
        pk.public_url = s.url
        gid = _register(pool, "portkey", s.url, monkeypatch)
        e = next(x for x in SENT if x["id"] == "c01")
        outbound(pool, gid, pk, "portkey", e, extra=[("x-portkey-config", "pc-cache")], vk=False)
        hit = outbound(pool, gid, pk, "portkey", e, extra=[("x-portkey-config", "pc-cache")], vk=False)
        _job(pool).tick()
    with pool.connection() as c:
        rec = {r["request_id"]: r["gateway_cache_hit"] for r in gs.read_request_gateways(c, gid)}
    assert rec[hit] is True  # x-portkey-cache-status: HIT, recorded by AQ
    assert all(c["cache_hit"] is False for c in _costs(pool, gid))  # the export cannot say
    run = _runs(pool, gid)["outbound"]
    assert run["classes"]["gateway_cache_hit"] == 1
    assert [d["cc_request_id"] for d in run["discrepancies"] if d["class"] == "gateway_cache_hit"] == [hit]


def test_missing_log_row_is_unmatched_cc(pool, stack, monkeypatch):
    kind, fake, s = stack
    gid = _register(pool, kind, s.url, monkeypatch)
    rids = [outbound(pool, gid, fake, kind, e) for e in SENT[:5]]
    fake.spend_logs.pop()
    _job(pool).tick()
    run = _runs(pool, gid)["outbound"]
    assert run["verdict"] == "drift"
    assert run["totals"]["unmatched_cc"] == 1 and run["totals"]["unmatched_gw"] == 0
    assert rids[-1] not in {c["matched_request_id"] for c in _costs(pool, gid)}


# --- failed pulls: unknown, nothing stored -------------------------------------------------------------------------

def _no_costs(pool, gid):
    with pool.connection() as c:
        return c.execute("SELECT COUNT(*) FROM cc_gateway_costs WHERE gateway_id = %s", (gid,)).fetchone()[0] == 0


@pytest.mark.parametrize("stack", ["litellm", "portkey"], indirect=True)
@pytest.mark.parametrize("failure", ["status", "redirect", "host", "timeout", "credential"])
def test_failed_pull_is_unknown_with_a_code_and_stores_nothing(pool, stack, monkeypatch, failure):
    kind, fake, s = stack
    log_path = "/spend/logs/v2" if kind == "litellm" else "/v1/logs/exports"
    gid = _register(pool, kind, s.url, monkeypatch)
    for e in SENT[:3]:
        outbound(pool, gid, fake, kind, e)
    other = FakeLiteLLM(FakeProvider(), master_key=LL_MASTER)
    job = _job(pool)
    with serve(other) as elsewhere:
        expected = {"status": "pull_server_error", "redirect": "pull_redirect", "host": "pull_address_refused",
                    "timeout": "pull_timeout", "credential": "pull_credential_unavailable"}[failure]
        if failure == "status":
            fake.fail("status", 503, path=log_path)
        elif failure == "redirect":
            fake.fail("redirect", elsewhere.url + log_path, path=log_path)
        elif failure == "host":
            monkeypatch.delenv("CC_GATEWAY_ALLOW_LOOPBACK_HTTP")  # the admin URL no longer passes G24
        elif failure == "timeout":
            fake.fail("slow", 2, path=log_path)
            job = _job(pool, fetcher=functools.partial(gr.fetch, read_timeout=0.5))
        else:
            monkeypatch.delenv("CC_GW_SECRET_LOGS")
        before = len(fake.requests)
        out = job.tick()
        assert other.requests == []  # a redirect is never followed
    run = _runs(pool, gid)["outbound"]
    assert _one(out, gid)["verdict"] == "unknown" and run["verdict"] == "unknown" and run["error"] == expected
    assert _no_costs(pool, gid)
    if failure in ("host", "credential"):
        assert len(fake.requests) == before  # nothing was sent


def test_portkey_failed_export_and_refused_signed_url_are_unknown(pool, monkeypatch):
    _, pk = _portkey()
    with serve(pk) as s:
        pk.public_url = s.url
        gid = _register(pool, "portkey", s.url, monkeypatch)
        outbound(pool, gid, pk, "portkey", SENT[0])
        pk.fail_export()
        _job(pool).tick()
        assert _runs(pool, gid)["outbound"]["error"] == "export_failed"
        pk.public_url = "http://10.1.2.3:9"  # a private address: refused before any connection
        _job(pool, clock=lambda: time.time() + gr.SETTLE_S + gr.INTERVAL_S + 5).tick()
    runs = _runs(pool, gid)
    assert runs["outbound"]["verdict"] == "unknown" and runs["outbound"]["error"] == "pull_address_refused"
    assert _no_costs(pool, gid)
    assert not [r for r in pk.requests if r["path"].startswith("/_signed")]


def test_a_failed_window_is_pulled_again_by_the_next_run(pool, stack, monkeypatch):
    kind, fake, s = stack
    gid = _register(pool, kind, s.url, monkeypatch)
    rid = outbound(pool, gid, fake, kind, SENT[0])
    fake.fail("status", 500, path="/spend/logs/v2", times=1)
    now = time.time() + gr.SETTLE_S + 5
    assert _one(_job(pool).tick(now), gid)["verdict"] == "unknown"
    assert _job(pool).tick(now + 60)[gid] == []  # not due again within 15 minutes
    later = _job(pool).tick(now + gr.INTERVAL_S)
    assert _one(later, gid)["verdict"] == "ok"
    assert [c["matched_request_id"] for c in _costs(pool, gid)] == [rid]


# --- content never stored --------------------------------------------------------------------------------------------

def test_litellm_store_prompts_marker_is_in_no_table(pool, monkeypatch):
    _, ll = _litellm(store_prompts=True)
    with serve(ll) as s:
        gid = _register(pool, "litellm", s.url, monkeypatch)
        e = json.loads(json.dumps(SENT[0]))
        e["request"]["body"]["messages"][0]["content"] += " " + MARK
        e["request"]["headers_litellm"] = {"x-litellm-spend-logs-metadata": json.dumps({"note": MARK})}
        outbound(pool, gid, ll, "litellm", e)
        assert MARK in json.dumps(ll.spend_logs[0][1])  # the gateway did store it
        _job(pool).tick()
    assert _runs(pool, gid)["outbound"]["verdict"] == "ok"
    with pool.connection() as c:
        tables = [t for (t,) in c.execute("""SELECT table_name FROM information_schema.tables
                                             WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'""")]
        hits = {t: c.execute(f'SELECT COUNT(*) FROM "{t}" x WHERE x::text LIKE %s', ("%" + MARK + "%",)).fetchone()[0]
                for t in tables}
    assert len(tables) > 20 and sum(hits.values()) == 0, {t: n for t, n in hits.items() if n}


# --- one runner per install ----------------------------------------------------------------------------------------

def test_two_replicas_run_one_reconciliation(pool, dsn, stack, monkeypatch):
    from psycopg_pool import ConnectionPool
    kind, fake, s = stack
    gid = _register(pool, kind, s.url, monkeypatch)
    for e in SENT[:4]:
        outbound(pool, gid, fake, kind, e)
    fake.on_request = lambda method, path: time.sleep(1.0) if path == "/spend/logs/v2" else None
    other_pool = ConnectionPool(dsn, min_size=1, max_size=4, open=True)
    try:
        a, b = _job(pool), _job(other_pool)
        go, results = threading.Barrier(2), {}

        def run(name, job):
            go.wait()
            results[name] = job.tick()
        threads = [threading.Thread(target=run, args=(n, j)) for n, j in (("a", a), ("b", b))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert sorted(v is None for v in results.values()) == [False, True]  # one ran, one skipped
        assert a.tick()[gid] == [] and b.tick()[gid] == []  # afterwards: not due again
    finally:
        other_pool.close()
    with pool.connection() as c:
        assert c.execute("SELECT COUNT(*) FROM cc_gateway_reconciliations").fetchone()[0] == 1
    assert len([r for r in fake.requests if r["path"] == "/spend/logs/v2"]) == 1


def test_on_demand_run_takes_the_same_lock(pool, stack, monkeypatch):
    kind, fake, s = stack
    gid = _register(pool, kind, s.url, monkeypatch)
    outbound(pool, gid, fake, kind, SENT[0])
    with pool.connection() as holder:  # another runner holds the install's lock
        assert holder.execute(gr.TRY_LOCK_SQL, (gr.LOCK_KEY,)).fetchone()[0]
        assert _job(pool).run_now(gid) is None and _job(pool).tick() is None
        holder.execute(gr.UNLOCK_SQL, (gr.LOCK_KEY,))
        holder.commit()
    assert [r["verdict"] for r in _job(pool).run_now(gid)] == ["ok"]


# --- Portkey export cap: windowed ----------------------------------------------------------------------------------

def test_portkey_export_is_windowed_under_the_row_cap(pool, monkeypatch):
    _, pk = _portkey(export_cap=5)
    base = float(int(time.time()) - 3600)
    with serve(pk) as s:
        pk.public_url = s.url
        gid = _register(pool, "portkey", s.url, monkeypatch)
        for i, e in enumerate(SENT):
            pk.clock = lambda t=base + 60 * i: t
            outbound(pool, gid, pk, "portkey", e, at=datetime.fromtimestamp(base + 60 * i + 0.5, timezone.utc))
        job = _job(pool, clock=lambda: base + 60 * len(SENT) + gr.SETTLE_S + 60,
                   client_options={"portkey": {"poll_s": 0.01, "cap": 5}})
        job.tick()
    run = _runs(pool, gid)["outbound"]
    assert run["verdict"] == "ok" and run["totals"]["matched"] == len(SENT)
    done = [e for e in pk.exports.values() if e["rows"] is not None]
    assert len(done) > 1 and all(len(e["rows"]) < 5 for e in done)
    assert len(_costs(pool, gid)) == len(SENT)


def test_portkey_window_that_cannot_be_split_under_the_cap_is_unknown(pool, monkeypatch):
    _, pk = _portkey(export_cap=2)
    with serve(pk) as s:
        pk.public_url = s.url
        gid = _register(pool, "portkey", s.url, monkeypatch)
        pk.clock = lambda: float(int(time.time()) - 600)
        for e in SENT[:3]:
            outbound(pool, gid, pk, "portkey", e)
        _job(pool, client_options={"portkey": {"poll_s": 0.01, "cap": 2}}).tick()
    run = _runs(pool, gid)["outbound"]
    assert run["verdict"] == "unknown" and run["error"] == "export_too_large" and _no_costs(pool, gid)


# --- re-examination across windows ---------------------------------------------------------------------------------

def test_unmatched_rows_are_re_examined_by_later_runs(pool, stack, monkeypatch):
    kind, fake, s = stack
    gid = _register(pool, kind, s.url, monkeypatch)
    edge = float(int(time.time()) - 7200)
    fake.clock = lambda: edge - 1  # the gateway logs the call just before the window edge
    rid = outbound(pool, gid, fake, kind, SENT[0], at=datetime.fromtimestamp(edge + 1, timezone.utc))  # AQ just after
    first = _job(pool).tick(edge + gr.SETTLE_S)
    assert _one(first, gid)["verdict"] == "drift"
    assert _costs(pool, gid)[0]["matched_request_id"] is None
    second = _job(pool).tick(edge + gr.SETTLE_S + gr.INTERVAL_S)
    assert _one(second, gid)["late_matched"] == 1
    assert _costs(pool, gid)[0]["matched_request_id"] == rid


# --- relays and the cost pages ---------------------------------------------------------------------------------------

def test_relay_counts_once_in_reconciliation_and_cost_pages_unchanged(pool, stack, monkeypatch):
    kind, fake, s = stack
    gid = _register(pool, kind, s.url, monkeypatch, outbound=True, inbound=True)
    e = SENT[0]
    outer = outbound(pool, gid, fake, kind, e)
    with pool.connection() as c:
        model, = c.execute("SELECT model FROM cc_llm_usage WHERE request_id = %s::uuid", (outer,)).fetchone()
    inner = str(uuid.uuid4())
    _record(pool, gid, "inbound", inner, model, e["usage"], relay_of=outer)  # the inner proxy: checked, not charged
    since = datetime.fromtimestamp(time.time() - 3600, timezone.utc)

    def pages():
        with pool.connection() as c:
            spend = cs.workspace_spend(c, since)
            return {k: (v["requests"], round(v["cost_usd"], 9)) for k, v in spend.items()}
    before = pages()
    assert sum(n for n, _ in before.values()) == 1  # the relay row is left out of the totals
    _job(pool).tick()
    assert pages() == before  # reconciliation never changes a page figure
    runs = _runs(pool, gid)
    assert runs["outbound"]["verdict"] == "ok" and runs["outbound"]["totals"]["matched"] == 1
    assert runs["inbound"]["totals"]["relays_excluded"] == 1 and runs["inbound"]["totals"]["unmatched_gw"] == 0
    with pool.connection() as c:
        assert c.execute("SELECT COUNT(*) FROM cc_llm_usage").fetchone()[0] == 2


def test_dashboard_builds_the_runner_in_shared_mode_only():
    import inspect
    from context_compiler.dashboard import server
    src = inspect.getsource(server)
    i = src.index("gateway_reconciler = None")
    block = src[i: i + 700]
    assert 'install_mode == "shared"' in block and "read_only" in block and "Reconciler(_db._pool)" in block


# --- fix round 1 ---------------------------------------------------------------------------------------------------

class _Trickle:
    """A loopback server that answers one byte every `gap` seconds (headers, or headers then body), for at most
    `limit` seconds."""

    def __init__(self, phase: str, gap: float = 0.3, limit: float = 8.0):
        import socket
        self.phase, self.gap, self.limit = phase, gap, limit
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.url = "http://127.0.0.1:%d" % self.sock.getsockname()[1]
        self._stop = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(c,), daemon=True).start()

    def _one(self, c):
        try:
            c.recv(65536)
            head = b"HTTP/1.1 200 OK\r\n" if self.phase == "headers" else \
                b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: 100000\r\n\r\n"
            c.sendall(head)
            until = time.monotonic() + self.limit
            while time.monotonic() < until and not self._stop.is_set():
                c.sendall(b"x" if self.phase == "headers" else b" ")
                time.sleep(self.gap)
        except OSError:
            pass
        finally:
            c.close()

    def close(self):
        self._stop.set()
        self.sock.close()


@pytest.mark.parametrize("phase", ["headers", "body"])
def test_overall_deadline_holds_against_a_trickling_server(phase, monkeypatch):
    monkeypatch.setenv("CC_GATEWAY_ALLOW_LOOPBACK_HTTP", "1")
    monkeypatch.delenv("CC_GATEWAY_ALLOWED_HOSTS", raising=False)
    t = _Trickle(phase)
    try:
        start = time.monotonic()
        with pytest.raises(gr.PullError) as e:
            gr.fetch("GET", t.url + "/spend/logs/v2", read_timeout=1.0)
        assert e.value.code == "pull_timeout" and time.monotonic() - start < 3.0
    finally:
        t.close()


def test_a_trickling_gateway_times_out_and_releases_the_lock(pool, monkeypatch):
    t = _Trickle("headers")
    try:
        gid = _register(pool, "litellm", t.url, monkeypatch)
        out = _job(pool, fetcher=functools.partial(gr.fetch, read_timeout=1.0)).tick()
        assert _one(out, gid)["verdict"] == "unknown" and _runs(pool, gid)["outbound"]["error"] == "pull_timeout"
        with pool.connection() as c:
            assert c.execute(gr.TRY_LOCK_SQL, (gr.LOCK_KEY,)).fetchone()[0]
            c.execute(gr.UNLOCK_SQL, (gr.LOCK_KEY,))
            c.commit()
    finally:
        t.close()


def test_a_long_stream_matches_by_fingerprint_at_its_arrival_time(pool, monkeypatch):
    """AQ's usage row is written when a stream ends (60 s after the gateway logged the call's start); the AQ row's
    time is the request's arrival (created_at - latency), so the ±30 s fingerprint still matches."""
    _, ll = _litellm()
    with serve(ll) as s:
        gid = _register(pool, "litellm", s.url, monkeypatch, outbound=False, inbound=True)
        e = next(x for x in SENT if x["stream"])
        _, usage, model = _send(ll, "litellm", e)
        logged = ll.spend_logs[-1][0]
        _record(pool, gid, "inbound", str(uuid.uuid4()), model, usage,
                at=datetime.fromtimestamp(logged + 60, timezone.utc), latency_ms=60_000)
        _job(pool, clock=lambda: time.time() + 60 + gr.SETTLE_S + 5).tick()
    t = _runs(pool, gid)["inbound"]["totals"]
    assert t["matched"] == 1 and t["matched_by"]["fingerprint"] == 1 and t["unmatched_cc"] == 0


def _managed(pool, ll, s, monkeypatch):
    """A managed LiteLLM gateway whose default key is the one AQ sends with (LL_KEY)."""
    monkeypatch.setenv("CC_GW_SECRET_MANAGED", LL_KEY)
    return _register(pool, "litellm", s.url, monkeypatch, default_key_ref="env:CC_GW_SECRET_MANAGED")


def _foreign(ll, entry, key="sk-someone-else"):
    """A call through the gateway that never went through AQ (another client's own key)."""
    path, headers, body = corpus_request(entry, "litellm")
    assert ll.handle("POST", path, [("authorization", "Bearer " + key)] + headers, body).status == 200


def test_traffic_with_keys_that_are_not_ccs_is_outside_cc_and_the_window_stays_ok(pool, monkeypatch):
    _, ll = _litellm()
    ll.add_key("sk-someone-else", alias="other-team")
    with serve(ll) as s:
        gid = _managed(pool, ll, s, monkeypatch)
        for e in SENT[:5]:
            outbound(pool, gid, ll, "litellm", e)
        for e in SENT[5:8]:
            _foreign(ll, e)
        _job(pool).tick()
    run = _runs(pool, gid)["outbound"]
    t = run["totals"]
    assert run["verdict"] == "ok" and t["outside_cc"] == 3 and t["unmatched_gw"] == 0 and t["matched"] == 5
    assert sorted(str(c["class"]) for c in _costs(pool, gid)) == ["None"] * 5 + ["outside_cc"] * 3
    assert "sk-someone-else" not in json.dumps(run) and LL_KEY not in json.dumps(_costs(pool, gid))


def test_a_cc_key_call_that_cc_lost_still_makes_the_window_drift(pool, monkeypatch):
    _, ll = _litellm()
    with serve(ll) as s:
        gid = _managed(pool, ll, s, monkeypatch)
        for e in SENT[:5]:
            outbound(pool, gid, ll, "litellm", e)
        _foreign(ll, SENT[6], key=LL_KEY)  # made with AQ's managed key, but no AQ record (correlation lost)
        _job(pool).tick()
    run = _runs(pool, gid)["outbound"]
    assert run["verdict"] == "drift" and run["totals"]["unmatched_gw"] == 1 and run["totals"]["outside_cc"] == 0


def test_no_key_marking_without_a_managed_outbound_key(pool, monkeypatch):
    _, ll = _litellm()
    ll.add_key("sk-someone-else", alias="other-team")
    with serve(ll) as s:
        gid = _register(pool, "litellm", s.url, monkeypatch)  # no managed key: nothing to compare with
        outbound(pool, gid, ll, "litellm", SENT[0])
        _foreign(ll, SENT[1])
        _job(pool).tick()
    t = _runs(pool, gid)["outbound"]["totals"]
    assert t["outside_cc"] == 0 and t["unmatched_gw"] == 1


def _late_case(pool, monkeypatch, appear_after_pass):
    """A call AQ recorded just before the first window's end whose gateway log row appears only after pass
    `appear_after_pass` (1: 20 min late, caught by pass 2's overlap; 2: > 25 min late, missed)."""
    _, ll = _litellm()
    with serve(ll) as s:
        gid = _register(pool, "litellm", s.url, monkeypatch)
        edge = float(int(time.time()) - 7200)
        ll.clock = lambda: edge - 60
        rid = outbound(pool, gid, ll, "litellm", SENT[0], at=datetime.fromtimestamp(edge - 59, timezone.utc))
        held = ll.spend_logs.pop()                                  # not in the gateway's log yet
        passes = [edge + gr.SETTLE_S, edge + gr.SETTLE_S + gr.INTERVAL_S, edge + gr.SETTLE_S + 2 * gr.INTERVAL_S]
        outs = []
        for i, now in enumerate(passes, 1):
            outs.append(_job(pool).tick(now))
            if i == appear_after_pass:
                ll.spend_logs.append(held)
    return gid, rid, outs


def test_a_row_logged_twenty_minutes_late_is_matched_by_the_next_pass(pool, monkeypatch):
    gid, rid, outs = _late_case(pool, monkeypatch, 1)
    assert _one(outs[0], gid)["verdict"] == "drift"                 # pass 1: AQ's request has no log row yet
    assert _one(outs[1], gid)["verdict"] == "ok"                    # pass 2's own window is unaffected
    with pool.connection() as c:
        runs = list(reversed(gs.list_reconciliations(c, gid)))
    assert [r["verdict"] for r in runs] == ["drift", "ok", "ok"]    # pass 1's verdict is left as it was
    run2 = runs[1]
    assert run2["totals"]["late_rows"] == 1 and run2["totals"]["matched"] == 0 and run2["totals"]["unmatched_gw"] == 0
    costs = _costs(pool, gid)
    assert len(costs) == 1 and costs[0]["matched_request_id"] == rid


def test_a_row_more_than_twenty_five_minutes_late_is_not_caught(pool, monkeypatch):
    gid, rid, outs = _late_case(pool, monkeypatch, 2)
    assert _costs(pool, gid) == []                                  # pass 3 pulls from pass 2's start only


def test_a_long_outage_is_reconciled_24_hours_per_pass(pool, stack, monkeypatch):
    kind, fake, s = stack
    gid = _register(pool, kind, s.url, monkeypatch)
    now = time.time() + gr.SETTLE_S
    first = _job(pool).tick(now)
    assert _one(first, gid)["verdict"] == "ok"
    later = now + 3 * 24 * 3600                                     # three days without a pass
    _job(pool).tick(later)
    with pool.connection() as c:
        runs = gs.list_reconciliations(c, gid)
    newest = runs[0]
    span = datetime.fromisoformat(newest["window_end"]) - datetime.fromisoformat(newest["window_start"])
    assert span.total_seconds() == 24 * 3600
    _job(pool).tick(later + 60)                                     # the next pass goes on where it stopped
    with pool.connection() as c:
        assert len(gs.list_reconciliations(c, gid)) == 3


def test_run_now_on_a_gateway_with_no_direction_records_nothing(pool, stack, monkeypatch):
    kind, fake, s = stack
    gid = _register(pool, kind, s.url, monkeypatch, outbound=False)
    assert _job(pool).run_now(gid) == [] and _job(pool).run_now(gid) == []
    assert not [r for r in fake.requests if r["path"] == "/spend/logs/v2"]


# --- LiteLLM's capped count (I1) and deterministic core refusals ---------------------------------------------------

def _in_process(fake):
    """A log-pull fetcher answering from the fake in process (bulk paging without sockets)."""
    from urllib.parse import urlsplit

    def fetch(method, url, headers=None, body=None, **_):
        p = urlsplit(url)
        r = fake.handle(method, p.path + ("?" + p.query if p.query else ""), list((headers or {}).items()),
                        body or b"")
        if r.status >= 400:
            raise gr.PullError("pull_rejected")
        return r.body
    return fetch


def test_litellm_capped_count_is_paged_until_an_empty_page():
    """LiteLLM counts at most 10,000 rows (total_is_capped; total_pages from the capped total): the pull keeps paging
    past total_pages until a page comes back empty, so a busy window is not cut at 10,000 rows."""
    _, ll = _litellm()
    base = 1_790_000_000.0
    ll.add_spend_rows(10_500, base)
    logs = gr.LiteLLMLogs("http://gw.test", LL_MASTER, _in_process(ll))
    rows, rejected = logs.pull(datetime.fromtimestamp(base, timezone.utc),
                               datetime.fromtimestamp(base + 60, timezone.utc))
    assert len(rows) == 10_500 and rejected == {}
    assert len([r for r in ll.requests if r["path"] == "/spend/logs/v2"]) == 12  # 11 pages of rows, then empty


def test_litellm_capped_paging_is_bounded_by_the_pull_deadline():
    _, ll = _litellm()
    base = 1_790_000_000.0
    ll.add_spend_rows(10_500, base)
    ticks = iter(range(0, 10_000, 100))
    logs = gr.LiteLLMLogs("http://gw.test", LL_MASTER, _in_process(ll), clock=lambda: float(next(ticks)),
                          deadline_s=450)
    with pytest.raises(gr.PullError) as e:
        logs.pull(datetime.fromtimestamp(base, timezone.utc), datetime.fromtimestamp(base + 60, timezone.utc))
    assert e.value.code == "pull_timeout"


def _settled(pool, gid, direction="outbound"):
    with pool.connection() as c:
        return gs.last_window(c, gid, direction, settled_only=True)


def test_a_deterministic_core_refusal_settles_the_window(pool, stack, monkeypatch):
    """A core refusal that the same input always gets (invalid_cc_rows) is recorded unknown with its code, and the
    window is settled: the runner moves on instead of pulling the same window forever."""
    kind, fake, s = stack
    gid = _register(pool, kind, s.url, monkeypatch)
    for e in SENT[:2]:
        outbound(pool, gid, fake, kind, e)
    monkeypatch.setattr(gateway_core, "reconcile", lambda *a, **k: {"error": "invalid_cc_rows"})
    _job(pool).tick()
    run = _runs(pool, gid)["outbound"]
    assert run["verdict"] == "unknown" and run["error"] == "invalid_cc_rows"
    assert _settled(pool, gid) is not None


def test_litellm_too_many_rows_is_a_settled_terminal_state(pool, stack, monkeypatch):
    kind, fake, s = stack
    gid = _register(pool, kind, s.url, monkeypatch)
    outbound(pool, gid, fake, kind, SENT[0])
    monkeypatch.setattr(gateway_core, "parse_logs", lambda kind, text, keys=None: {"error": "too_many_rows"})
    _job(pool).tick()
    run = _runs(pool, gid)["outbound"]
    assert run["verdict"] == "unknown" and run["error"] == "pull_too_many_rows"
    assert _settled(pool, gid) is not None
    assert "pull_server_error" not in gs.SETTLED_ERRORS  # a transient failure is pulled again


def test_portkey_export_over_the_core_row_limit_is_split(pool, monkeypatch):
    """An export the core refuses too_many_rows is replaced by two half windows, like one at the export cap."""
    _, pk = _portkey()
    real = gateway_core.parse_logs

    def parse(kind, text, keys=None):
        if len([ln for ln in str(text).splitlines() if ln.strip()]) > 2:
            return {"error": "too_many_rows"}
        return real(kind, text, keys)
    monkeypatch.setattr(gateway_core, "parse_logs", parse)
    base = float(int(time.time()) - 3600)
    with serve(pk) as s:
        pk.public_url = s.url
        gid = _register(pool, "portkey", s.url, monkeypatch)
        for i, e in enumerate(SENT[:6]):
            pk.clock = lambda t=base + 60 * i: t
            outbound(pool, gid, pk, "portkey", e, at=datetime.fromtimestamp(base + 60 * i + 0.5, timezone.utc))
        _job(pool, clock=lambda: base + 60 * 6 + gr.SETTLE_S + 60).tick()
    run = _runs(pool, gid)["outbound"]
    assert run["verdict"] == "ok" and run["totals"]["matched"] == 6
    assert len([e for e in pk.exports.values() if e["rows"] is not None]) > 1


# --- inbound gateway cache hits (I2b) ------------------------------------------------------------------------------

def test_inbound_cache_hits_never_reach_cc_and_are_counted_apart(pool, monkeypatch):
    _, ll = _litellm(cache=True)
    with serve(ll) as s:
        gid = _register(pool, "litellm", s.url, monkeypatch, outbound=False, inbound=True)
        e = SENT[0]
        inbound(pool, gid, ll, "litellm", e)
        _send(ll, "litellm", e)  # answered from the gateway's cache: AQ never sees it
        assert [row["cache_hit"] for _, row in ll.spend_logs] == ["False", "True"]
        _job(pool).tick()
    run = _runs(pool, gid)["inbound"]
    t = run["totals"]
    assert run["verdict"] == "ok", t
    assert t["matched"] == 1 and t["unmatched_gw"] == 0 and t["inbound_cache_hits"] == 1


def test_inbound_rows_with_the_hook_s_call_id_match_by_call_id(pool, monkeypatch):
    """I2c: an inbound request recorded with LiteLLM's call id (the hook's X-CC-Gateway-Call-Id) matches its log row
    by call id, even where identical requests make fingerprints ambiguous."""
    _, ll = _litellm()
    with serve(ll) as s:
        gid = _register(pool, "litellm", s.url, monkeypatch, outbound=False, inbound=True)
        e = SENT[0]
        for _ in range(3):
            rid = str(uuid.uuid4())
            r, usage, model = _send(ll, "litellm", e)
            _record(pool, gid, "inbound", rid, model, usage, facts={"gateway_call_id": hget(r.headers, "x-litellm-call-id")})
        _job(pool).tick()
    t = _runs(pool, gid)["inbound"]["totals"]
    assert t["matched"] == 3 and t["matched_by"]["call_id"] == 3 and t["unmatched_gw"] == 0
