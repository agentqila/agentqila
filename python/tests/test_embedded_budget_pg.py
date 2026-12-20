"""Embedded budgets on Postgres (C3 R3 Task 11, EM13-EM15), against the real dashboard routes.

- 3 embedded processes (each its own dashboard app and runtime on one scratch database: 3 replicas, 3 hosts) and 1 proxy
  replica (`BudgetSync`) spend one $1 blocking budget: the overshoot stays within the stated bound (outstanding
  leases + in-flight requests), the ledger equals the priced usage exactly, one charge per request id.
- An expired unsettled lease is charged in full, then corrected to its usage by a settlement within 24 h.
- A lease replayed by a second process (another host of the same credential) can be neither settled nor spent by it:
  its usage is charged to the ledger (never lost) but not against the other host's lease."""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("fastapi")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _embedded_pg as epg  # noqa: E402

from context_compiler import budget_sync as bsync  # noqa: E402
from context_compiler import budgets, identity, idp_store, project_store, runtime_api  # noqa: E402
from context_compiler import cost_store as cs  # noqa: E402
from context_compiler import runtime_store as rs  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.embedded import Refused  # noqa: E402

HERE = Path(__file__).resolve().parent
WORKER = HERE / "_embedded_budget_worker.py"
#: One call's usage (Sonnet: a little over 1.5 cents).
USAGE = {"input_tokens": 4000, "output_tokens": 200}


@pytest.fixture
def b(monkeypatch):
    import psycopg
    seed = runtime_api.new_seed()
    env = epg.runtime_env(seed)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with scratch_dsn("cc_emb_budget") as dsn:
        epg.schema(dsn)
        app = epg.app_for(dsn)
        with psycopg.connect(dsn) as conn:
            ws = wstore.create_workspace(conn, "Budget team", "", [], None, [], [], False, "setup")
            sp = idp_store.create_service_principal(conn, "budget-sp", "setup")["principal_id"]
            wstore.set_member(conn, ws, sp, "user", "setup")
            rs.set_runtime(conn, ws, {"placement": "proxy_or_embedded"}, "setup")
            prj = project_store.create_project(conn, ws, "Budget project", [sp], [], "setup")
            cs.put_budget(conn, ws, "1", 80, "block", "setup")
            tok = wstore.create_token(conn, ws, sp, "rt", 30)
            conn.commit()
        c = epg.client_for(app)
        yield SimpleNamespace(dsn=dsn, app=app, c=c, ws=ws, sp=sp, prj=prj, tok=tok, env=env, seed=seed)
        identity.close_auth_events()
        resolver = app.state.runtime_resolver()
        if resolver is not None:
            resolver.close()


def _sql(b, q, args=()):
    import psycopg
    with psycopg.connect(b.dsn) as conn:
        cur = conn.execute(q, args)
        out = cur.fetchall() if cur.description else []
        conn.commit()
        return out


def _ledger(b) -> int:
    return int(_sql(b, "SELECT COALESCE(SUM(usd_micros), 0) FROM cc_budget_ledger WHERE workspace_id = %s",
                    (b.ws,))[0][0])


def _charges(b) -> int:
    return int(_sql(b, "SELECT COALESCE(SUM(micros), 0) FROM cc_runtime_charges WHERE workspace_id = %s",
                    (b.ws,))[0][0])


def _cost() -> int:
    return bsync.new_book().charge("ws_x", epg.MODEL, USAGE, time.time())["micros"]


def _rt(b, **kw):
    return epg.runtime_for(b.c, b.tok["token"], b.ws, **kw)


def _host_headers(b, host):
    return {"X-CC-Token": b.tok["token"], "X-CC-Host": host, "X-CC-SDK": "python/0", "X-CC-Core-Build": "t"}


# ---- a replayed lease ------------------------------------------------------------------------------------------

def test_a_lease_replayed_by_a_second_process_can_be_neither_settled_nor_spent_by_it(b):
    a = _rt(b)
    epg.call(a, project=b.prj, **USAGE)
    lease_id = a._held[""].lease.lease_id
    other = "host_" + secrets.token_hex(6)  # a second process of the same credential
    r = b.c.post("/api/runtime/lease", json={"op": "settle", "lease_id": lease_id}, headers=_host_headers(b, other))
    assert (r.status_code, r.json()) == (404, {"error": "lease_not_found"})
    assert _sql(b, "SELECT state FROM cc_budget_leases WHERE lease_id = %s", (lease_id,)) == [("active",)]
    # its usage naming the replayed lease is charged (never lost), but not against that lease
    import gzip
    rec = {"kind": "usage", "request_id": "replayed1", "ts": int(time.time() * 1000), "model": epg.MODEL,
           "lease_id": lease_id, **USAGE}
    h = {**_host_headers(b, other), "Idempotency-Key": secrets.token_hex(8), "Content-Encoding": "gzip"}
    r = b.c.post("/api/runtime/records", content=gzip.compress(json.dumps([rec]).encode()), headers=h)
    assert r.status_code == 200 and r.json()["accepted"] == 1, r.text
    assert _sql(b, "SELECT lease_id FROM cc_runtime_charges WHERE request_id = 'replayed1'") == [(None,)]
    assert _sql(b, "SELECT used_micros, requests FROM cc_budget_leases WHERE lease_id = %s", (lease_id,)) == [(0, 0)]
    a.close()  # the owner settles its own lease
    assert _sql(b, "SELECT state FROM cc_budget_leases WHERE lease_id = %s", (lease_id,)) == [("settled",)]
    assert _ledger(b) == _charges(b) == 2 * _cost()


# ---- 3 embedded processes + 1 proxy replica on one $1 blocking budget ------------------------------------------

def _proxy_replica(b, stop: threading.Event, out: dict) -> None:
    """A proxy replica's budget path: check, forward (charge the fixed usage), flush. Stops when it blocks."""
    from psycopg_pool import ConnectionPool
    pool = ConnectionPool(b.dsn, min_size=1, max_size=2, open=True)
    sync = bsync.BudgetSync(pool, "proxy-1")
    try:
        while not stop.is_set():
            sync.sync_once()
            v = sync.check(b.ws)
            out.setdefault("actions", []).append(v["action"])
            if v["action"] == "block":
                break
            if v["action"] in ("allow", "warn"):
                r = sync.charge(b.ws, epg.MODEL, USAGE)
                assert r.get("ok"), r
                out["calls"] = out.get("calls", 0) + 1
                out["micros"] = out.get("micros", 0) + r["micros"]
            time.sleep(0.02)
        sync.sync_once()  # its last deltas reach the ledger
    finally:
        out["unflushed"] = sync._charged - sync._flushed
        pool.close()


def test_three_embedded_processes_and_a_proxy_replica_stay_within_the_bound(b):
    cost, limit = _cost(), 1_000_000
    cfg = {"dsn": b.dsn, "token": b.tok["token"], "ws": b.ws, "project": b.prj, "seconds": 90, "usage": USAGE}
    env = {**os.environ, **b.env}
    procs = [subprocess.Popen([sys.executable, str(WORKER), json.dumps(cfg)], env=env, cwd=str(HERE.parent),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
    stop, proxy = threading.Event(), {}
    t = threading.Thread(target=_proxy_replica, args=(b, stop, proxy))
    t.start()
    results = []
    try:
        for p in procs:
            so, se = p.communicate(timeout=150)
            assert p.returncode == 0, se[-3000:]
            results.append(json.loads(so.strip().splitlines()[-1]))
    finally:
        stop.set()
        t.join(30)
        for p in procs:
            if p.poll() is None:
                p.kill()
    # every process was stopped by the budget, nothing left unsent
    for r in results:
        assert r["codes"].get("budget_exhausted", 0) >= 1, r
        assert r["queues"] == {"usage": 0, "telemetry": 0, "retry_batches": 0}, r
    assert proxy["actions"][-1] == "block" and proxy["unflushed"] == 0
    embedded_calls = sum(r["calls"] for r in results)
    # one charge per request id, nothing lost: every admitted embedded call is one charge row
    n, distinct = _sql(b, "SELECT count(*), count(DISTINCT request_id) FROM cc_runtime_charges WHERE workspace_id = %s",
                       (b.ws,))[0]
    assert n == distinct == embedded_calls
    # every lease settled: no reservation left, so the ledger is exactly the priced usage
    states = dict(_sql(b, "SELECT state, count(*) FROM cc_budget_leases WHERE workspace_id = %s GROUP BY state",
                       (b.ws,)))
    assert set(states) <= {"settled"}, states
    ledger = _ledger(b)
    assert ledger == _charges(b) + proxy.get("micros", 0)
    assert _charges(b) == embedded_calls * cost
    # the overshoot bound: outstanding leases (at most one per host, each at most the largest grant) + one call in
    # flight per host and on the proxy replica
    largest = int(_sql(b, "SELECT max(micros) FROM cc_budget_leases WHERE workspace_id = %s", (b.ws,))[0][0])
    bound = 3 * largest + 4 * cost
    assert ledger >= limit, (ledger, limit)
    assert ledger - limit <= bound, (ledger - limit, bound, results, proxy.get("calls"))
    print(f"\nembedded calls {embedded_calls}, proxy calls {proxy.get('calls', 0)}, leases "
          f"{sum(states.values())}, overshoot ${(ledger - limit) / 1e6:.4f}, bound ${bound / 1e6:.4f}")


# ---- an expired lease ------------------------------------------------------------------------------------------

def test_an_expired_lease_is_charged_in_full_then_corrected_by_its_settlement(b):
    a = _rt(b)
    epg.call(a, project=b.prj, **USAGE)
    lease = a._held[""].lease
    a._held[""].lease = None  # the process dies holding it: never settled
    a._upload(a._clock(), force=True)  # its usage reached the control plane before it died
    granted = int(_sql(b, "SELECT micros FROM cc_budget_leases WHERE lease_id = %s", (lease.lease_id,))[0][0])
    assert _ledger(b) == _charges(b) == _cost()  # the usage; the active lease is a reservation, not in the ledger
    with __import__("psycopg").connect(b.dsn) as conn:
        assert rs.expire_leases(conn, time.time() + 61) == 1
        conn.commit()
    assert _sql(b, "SELECT state FROM cc_budget_leases WHERE lease_id = %s", (lease.lease_id,)) == [
        ("expired_charged",)]
    assert _ledger(b) == granted  # charged in full (usage + the unused part): over-count, never under
    host = a._hosts[b.ws]
    r = b.c.post("/api/runtime/lease", json={"op": "settle", "lease_id": lease.lease_id},
                 headers=_host_headers(b, host))
    assert r.status_code == 200 and r.json()["state"] == "corrected", r.text
    assert _ledger(b) == _charges(b) == _cost()  # corrected down to the priced usage, once
    r = b.c.post("/api/runtime/lease", json={"op": "settle", "lease_id": lease.lease_id},
                 headers=_host_headers(b, host))
    assert r.json()["state"] == "corrected" and _ledger(b) == _cost()
    a.close()
