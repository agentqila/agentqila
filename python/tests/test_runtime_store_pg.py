"""C3 R3 embedded SDK control-plane storage (runtime_store, the `-- C3 R3 embedded SDK` block) on a scratch Postgres
(never ccdb): placement per workspace (default proxy_only; a write bumps the auth epoch), budget leases granted in
one transaction with the ledger read and counted as spend by every proxy replica, settlement (idempotent), expired
leases charged in full and corrected once within 24 h, usage charged once per (workspace, request_id) and priced by
the server, runtime hosts and upload-batch idempotency."""
from __future__ import annotations

import re
import threading
import time

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import budget_sync as bsync, budgets, catalog_store as store, cost_store as cs, identity
from context_compiler import runtime_store as rs, workspace_store as ws

pytestmark = requires_postgres

OPUS = "claude-opus-5-5"
DAY = 86400.0


@pytest.fixture
def dsn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_runtime") as d:
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True), ("bob", "viewer", True)])
            c.commit()
        yield d


@pytest.fixture
def conn(dsn):
    import psycopg
    with psycopg.connect(dsn) as c:
        yield c


def _workspace(c, name: str) -> str:
    wid = ws.create_workspace(c, name, "", [], None, [], [], False, "alice")
    c.commit()
    return wid


def _budget(c, wid: str, limit: str, enforce: str = "block") -> None:
    cs.put_budget(c, wid, limit, 80, enforce, "alice")
    c.commit()


def _period(now: float) -> str:
    return budgets.period_of(now)["key"]


def _total(c, wid: str, now: float) -> int:
    c.commit()
    return cs.ledger_totals(c, _period(now)).get(wid, {"micros": 0})["micros"]


def _book_total(c, wid: str, now: float) -> int:
    c.commit()
    snap = cs.read_book(c, [_period(now)])
    return sum(t["micros"] for t in snap["totals"] if t["workspace"] == wid)


def _usage(rid: str, lease_id=None, inp=1000, out=100) -> dict:
    row = {"request_id": rid, "model": OPUS, "input_tokens": inp, "output_tokens": out}
    if lease_id is not None:
        row["lease_id"] = lease_id
    return row


def _price(inp=1000, out=100) -> int:
    return bsync.new_book().charge("ws_x", OPUS, {"input_tokens": inp, "output_tokens": out}, time.time())["micros"]


def _epoch(c) -> int:
    return c.execute("SELECT epoch FROM cc_auth_meta WHERE id = 1").fetchone()[0]


# --- schema ----------------------------------------------------------------------------------------------------------

def test_the_block_is_additive_and_idempotent(conn):
    assert "-- C3 R3 embedded SDK" in store.CATALOG_SCHEMA_SQL
    block = store.CATALOG_SCHEMA_SQL.split("-- C3 R3 embedded SDK", 1)[1].split("\n", 1)[1]
    block = block.split("-- C3 R3 cache recovery", 1)[0]  # up to the next block
    assert not re.search(r"\b(ALTER|DROP|UPDATE|DELETE)\b", block, re.IGNORECASE)
    for part in block.split(";"):
        stmt = " ".join(l for l in part.splitlines() if not l.strip().startswith("--")).strip()  # comments lead a statement
        if not stmt:
            continue
        assert stmt.startswith(("CREATE TABLE IF NOT EXISTS", "CREATE INDEX IF NOT EXISTS")), stmt
    names = {r[0] for r in conn.execute("SELECT table_name FROM information_schema.tables "
                                        "WHERE table_schema = current_schema()")}
    assert set(rs.TABLES) <= names
    store.ensure_schema(conn)
    store.ensure_schema(conn)
    conn.commit()


def test_retention_covers_the_new_tables():
    from context_compiler.metrics import postgres as pg
    tables = {t for t, _ in pg.RETENTION_TABLES}
    assert set(rs.TABLES) - {"cc_workspace_runtime"} <= tables
    assert pg.RETENTION_FIXED_DAYS["cc_runtime_batches"] == 7
    assert pg.RETENTION_MIN_DAYS["cc_budget_leases"] >= 62 and pg.RETENTION_MIN_DAYS["cc_runtime_charges"] >= 62


def test_runtime_auth_outcomes_fit_the_event_column():
    assert all(re.fullmatch(r"[a-z_]{1,32}", o) for o in identity.RUNTIME_OUTCOMES)
    assert {"embedded_not_permitted", "lease_settlement_late", "record_scope_mismatch"} <= set(
        identity.RUNTIME_OUTCOMES)


# --- placement -------------------------------------------------------------------------------------------------------

def test_placement_defaults_to_proxy_only(conn):
    wid = _workspace(conn, "A")
    r = rs.get_runtime(conn, wid)
    assert (r["placement"], r["bundle_ttl_s"], r["max_lease_micros"]) == ("proxy_only", 120, 2_000_000)
    assert rs.get_runtime(conn, "ws_nope") is None


def test_a_placement_write_bumps_the_epoch_and_is_audited(conn):
    wid = _workspace(conn, "A")
    e0 = _epoch(conn)
    assert rs.set_runtime(conn, wid, {"placement": "proxy_or_embedded"}, "alice") is True
    conn.commit()
    assert _epoch(conn) == e0 + 1
    assert rs.get_runtime(conn, wid)["placement"] == "proxy_or_embedded"
    assert rs.set_runtime(conn, wid, {"placement": "proxy_or_embedded"}, "alice") is False  # no change, no bump
    conn.commit()
    assert _epoch(conn) == e0 + 1
    assert rs.set_runtime(conn, wid, {"bundle_ttl_s": 60, "max_lease_micros": 500_000}, "alice") is True
    conn.commit()
    assert _epoch(conn) == e0 + 2
    r = rs.get_runtime(conn, wid)
    assert (r["bundle_ttl_s"], r["max_lease_micros"], r["updated_by"]) == (60, 500_000, "alice")
    actions = [a for (a,) in conn.execute("SELECT action FROM cc_audit_log WHERE resource_id = %s ORDER BY id",
                                          (wid,))]
    assert actions.count("runtime.set") == 2


def test_a_placement_write_notifies_cc_auth(dsn, conn):
    import psycopg
    wid = _workspace(conn, "A")
    with psycopg.connect(dsn, autocommit=True) as listener:
        listener.execute("LISTEN cc_auth")
        rs.set_runtime(conn, wid, {"placement": "proxy_or_embedded"}, "alice")
        conn.commit()
        got = [n.payload for n in listener.notifies(timeout=2.0, stop_after=1)]
    assert got == [str(_epoch(conn))]


@pytest.mark.parametrize("changes,code", [
    ({"placement": "embedded"}, "invalid_placement"), ({"bundle_ttl_s": 29}, "invalid_bundle_ttl"),
    ({"bundle_ttl_s": 301}, "invalid_bundle_ttl"), ({"bundle_ttl_s": True}, "invalid_bundle_ttl"),
    ({"max_lease_micros": 0}, "invalid_max_lease"), ({"max_lease_micros": 10**13 + 1}, "invalid_max_lease"),
    ({"other": 1}, "invalid_field"), ({}, "invalid_field")])
def test_invalid_runtime_settings_are_refused(conn, changes, code):
    wid = _workspace(conn, "A")
    with pytest.raises(rs.RuntimeStoreError, match=f"^{code}$"):
        rs.set_runtime(conn, wid, changes, "alice")


def test_runtime_settings_of_unknown_or_archived_workspaces_are_refused(conn):
    with pytest.raises(rs.RuntimeStoreError, match="^workspace_not_found$"):
        rs.set_runtime(conn, "ws_nope", {"placement": "proxy_only"}, "alice")
    wid = _workspace(conn, "A")
    conn.execute("UPDATE cc_workspaces SET status = 'archived' WHERE workspace_id = %s", (wid,))
    with pytest.raises(rs.RuntimeStoreError, match="^workspace_archived$"):
        rs.set_runtime(conn, wid, {"placement": "proxy_or_embedded"}, "alice")


# --- leases ----------------------------------------------------------------------------------------------------------

def test_no_budget_means_no_lease(conn):
    wid = _workspace(conn, "A")
    assert rs.grant_lease(conn, wid, "host_aaaaaaaa", time.time()) == {"ok": False, "reason": "no_budget"}


def test_a_grant_is_sized_by_cc_embed_and_counted_as_spend(conn):
    wid = _workspace(conn, "A")
    _budget(conn, wid, "10")
    now = time.time()
    conn.execute("INSERT INTO cc_budget_ledger (workspace_id, period, replica_id, usd_micros, requests) "
                 "VALUES (%s, %s, 'r1', 2000000, 3)", (wid, _period(now)))
    g = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)
    conn.commit()
    assert g["ok"] and g["reason"] == "granted"
    lease = g["lease"]
    assert re.fullmatch(r"lease_[0-9a-f]{24}", lease["lease_id"])
    assert (lease["micros"], lease["spent_snapshot_micros"], lease["limit_micros"], lease["exhausted"]) == \
        (800_000, 2_000_000, 10_000_000, False)
    assert lease["ttl_s"] == rs.LEASE_TTL_S and lease["workspace"] == wid and lease["period"] == _period(now)
    # every replica's reads count the active lease as spent: window totals and the budget book
    assert _total(conn, wid, now) == 2_800_000
    assert _book_total(conn, wid, now) == 2_800_000
    g2 = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)
    assert g2["lease"]["spent_snapshot_micros"] == 2_800_000 and g2["lease"]["micros"] == 720_000


def test_a_configured_max_lease_caps_the_grant(conn):
    wid = _workspace(conn, "A")
    _budget(conn, wid, "1000")
    rs.set_runtime(conn, wid, {"max_lease_micros": 300_000}, "alice")
    assert rs.grant_lease(conn, wid, "host_aaaaaaaa", time.time())["lease"]["micros"] == 300_000


def test_two_concurrent_grants_never_exceed_the_remaining_budget(dsn, conn):
    import psycopg
    wid = _workspace(conn, "A")
    _budget(conn, wid, "1")
    rs.set_runtime(conn, wid, {"max_lease_micros": 10**12}, "alice")
    conn.commit()
    now = time.time()
    a = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)  # held: not committed yet
    out = {}

    def other():
        with psycopg.connect(dsn) as c2:
            out["b"] = rs.grant_lease(c2, wid, "host_bbbbbbbb", now)
            c2.commit()

    t = threading.Thread(target=other)
    t.start()
    t.join(0.5)
    assert t.is_alive(), "the second grant must wait for the first one's transaction"
    conn.commit()
    t.join(10)
    b = out["b"]
    assert a["lease"]["micros"] == 100_000
    assert b["lease"]["spent_snapshot_micros"] == 100_000 and b["lease"]["micros"] == 90_000
    assert a["lease"]["micros"] + b["lease"]["micros"] <= 1_000_000


def test_many_concurrent_grants_stay_within_the_budget(dsn, conn):
    import psycopg
    wid = _workspace(conn, "A")
    _budget(conn, wid, "1")
    rs.set_runtime(conn, wid, {"max_lease_micros": 10**12}, "alice")
    conn.commit()
    now, grants, barrier = time.time(), [], threading.Barrier(8)

    def worker(i):
        with psycopg.connect(dsn) as c:
            barrier.wait()
            grants.append(rs.grant_lease(c, wid, f"host_{i:08d}", now)["lease"])
            c.commit()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    sizes = sorted((g["micros"] for g in grants), reverse=True)
    expect, spent = [], 0
    for _ in range(8):
        m = -(-(1_000_000 - spent) // 10)
        expect.append(m)
        spent += m
    assert sizes == expect and sum(sizes) <= 1_000_000
    assert _total(conn, wid, now) == sum(sizes)


def test_a_proxy_replica_s_budget_sees_active_leases_as_spend(dsn, conn):
    from psycopg_pool import ConnectionPool
    wid = _workspace(conn, "A")
    _budget(conn, wid, "1")
    rs.set_runtime(conn, wid, {"max_lease_micros": 10**12}, "alice")
    conn.commit()
    now = time.time()
    pool = ConnectionPool(dsn, min_size=1, max_size=2, open=True)
    try:
        replica = bsync.BudgetSync(pool, "rep_1")
        assert replica.sync_once()
        assert replica.check(wid)["action"] != "block"
        for _ in range(250):  # leases take the remaining budget down to nothing
            g = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)
            conn.commit()
            if g["lease"]["micros"] == 0:
                break
        # only reservations hold the rest: a transient 0 lease, never sticky (I6)
        assert (g["reason"], g["lease"]["exhausted"]) == ("budget_unavailable", False)
        assert replica.sync_once()
        v = replica.check(wid)
        assert (v["action"], v["reason"]) == ("block", "budget_exhausted")
        assert replica.status()["budgets"][0]["spent_micros"] >= 1_000_000
    finally:
        pool.close()


def test_exhaustion_is_sticky_across_leases_in_a_period(conn):
    wid = _workspace(conn, "A")
    _budget(conn, wid, "1")
    now = time.time()
    conn.execute("INSERT INTO cc_budget_ledger (workspace_id, period, replica_id, usd_micros) "
                 "VALUES (%s, %s, 'r1', 1000000)", (wid, _period(now)))
    g = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)
    assert (g["reason"], g["lease"]["micros"], g["lease"]["exhausted"]) == ("budget_exhausted", 0, True)
    conn.execute("DELETE FROM cc_budget_ledger WHERE workspace_id = %s", (wid,))  # a dip: the flag still holds
    g = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)
    assert (g["reason"], g["lease"]["exhausted"]) == ("budget_exhausted", True)
    conn.commit()
    _budget(conn, wid, "2")  # a raised limit lifts it, as in the proxy
    g = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)
    assert (g["reason"], g["lease"]["exhausted"]) == ("granted", False)


def test_a_shortfall_held_only_by_other_leases_is_transient(conn):
    wid = _workspace(conn, "A")
    _budget(conn, wid, "1")
    rs.set_runtime(conn, wid, {"max_lease_micros": 10**12}, "alice")
    now = time.time()
    conn.execute("INSERT INTO cc_budget_ledger (workspace_id, period, replica_id, usd_micros) "
                 "VALUES (%s, %s, 'r1', 500000)", (wid, _period(now)))
    held = []
    for _ in range(250):
        g = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)
        if g["lease"]["micros"] == 0:
            break
        held.append(g["lease"]["lease_id"])
    assert (g["reason"], g["lease"]["micros"], g["lease"]["exhausted"]) == ("budget_unavailable", 0, False)
    assert g["lease"]["spent_snapshot_micros"] == 500_000  # the ledger's spend, not the reservations
    for lease_id in held:  # the other hosts settle without spending: the budget is available again
        rs.settle_lease(conn, wid, lease_id, now)
    g = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)
    assert (g["reason"], g["lease"]["exhausted"]) == ("granted", False) and g["lease"]["micros"] > 0


def test_a_grant_for_an_archived_or_unknown_workspace_is_refused(conn):
    with pytest.raises(rs.RuntimeStoreError, match="^workspace_not_found$"):
        rs.grant_lease(conn, "ws_nope", "host_aaaaaaaa", time.time())
    wid = _workspace(conn, "A")
    _budget(conn, wid, "1")
    conn.execute("UPDATE cc_workspaces SET status = 'archived' WHERE workspace_id = %s", (wid,))
    with pytest.raises(rs.RuntimeStoreError, match="^workspace_archived$"):
        rs.grant_lease(conn, wid, "host_aaaaaaaa", time.time())
    with pytest.raises(rs.RuntimeStoreError, match="^invalid_host$"):
        rs.grant_lease(conn, wid, "bad host!", time.time())


def test_settle_twice_is_settle_once(conn):
    wid = _workspace(conn, "A")
    _budget(conn, wid, "100")
    now = time.time()
    lease = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)["lease"]
    out = rs.charge_usage(conn, wid, [_usage("req_1", lease["lease_id"])], now)
    assert out == [{"request_id": "req_1", "outcome": "charged", "micros": _price()}]
    assert _total(conn, wid, now) == lease["micros"]  # usage within the lease: the lease still counts in full
    s1 = rs.settle_lease(conn, wid, lease["lease_id"], now + 5)
    conn.commit()
    assert (s1["state"], s1["spent_micros"]) == ("settled", _price())
    assert _total(conn, wid, now) == _price()  # the unspent part is released
    s2 = rs.settle_lease(conn, wid, lease["lease_id"], now + 9)
    conn.commit()
    assert s2 == s1
    assert _total(conn, wid, now) == _price()


def test_a_lease_of_another_workspace_is_not_found(conn):
    a, b = _workspace(conn, "A"), _workspace(conn, "B")
    _budget(conn, a, "100")
    now = time.time()
    lease = rs.grant_lease(conn, a, "host_aaaaaaaa", now)["lease"]
    with pytest.raises(rs.RuntimeStoreError, match="^lease_not_found$"):
        rs.settle_lease(conn, b, lease["lease_id"], now)
    with pytest.raises(rs.RuntimeStoreError, match="^lease_not_found$"):
        rs.correct_lease(conn, b, lease["lease_id"], now)
    out = rs.charge_usage(conn, b, [_usage("req_1", lease["lease_id"])], now)
    assert out == [{"request_id": "req_1", "outcome": "lease_not_found"}]
    assert _total(conn, b, now) == 0


def test_an_expired_lease_is_charged_in_full_then_corrected_once(conn):
    wid = _workspace(conn, "A")
    _budget(conn, wid, "100")
    now = time.time()
    lease = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)["lease"]
    full = lease["micros"]
    rs.charge_usage(conn, wid, [_usage("req_1", lease["lease_id"])], now)
    conn.commit()
    assert rs.expire_leases(conn, now + 30) == 0  # not yet
    assert rs.expire_leases(conn, now + rs.LEASE_TTL_S + 1) == 1
    conn.commit()
    assert rs.expire_leases(conn, now + rs.LEASE_TTL_S + 2) == 0
    assert _total(conn, wid, now) == full and _book_total(conn, wid, now) == full
    # usage arriving within 24 h is absorbed by the full charge (never counted twice)
    rs.charge_usage(conn, wid, [_usage("req_2", lease["lease_id"])], now + 3600)
    conn.commit()
    assert _total(conn, wid, now) == full
    c1 = rs.correct_lease(conn, wid, lease["lease_id"], now + 3600)
    conn.commit()
    assert (c1["state"], c1["spent_micros"]) == ("corrected", 2 * _price())
    assert _total(conn, wid, now) == 2 * _price()
    c2 = rs.correct_lease(conn, wid, lease["lease_id"], now + 7200)
    conn.commit()
    assert c2 == c1 and _total(conn, wid, now) == 2 * _price()
    assert rs.settle_lease(conn, wid, lease["lease_id"], now + 7200) == c1


def test_a_settle_of_an_expired_lease_within_24h_corrects_it(conn):
    wid = _workspace(conn, "A")
    _budget(conn, wid, "100")
    now = time.time()
    lease = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)["lease"]
    rs.expire_leases(conn, now + rs.LEASE_TTL_S + 1)
    assert rs.settle_lease(conn, wid, lease["lease_id"], now + 600)["state"] == "corrected"
    assert _total(conn, wid, now) == 0


def test_a_correction_after_24h_is_refused_and_the_full_charge_stands(conn):
    wid = _workspace(conn, "A")
    _budget(conn, wid, "100")
    now = time.time()
    lease = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)["lease"]
    rs.expire_leases(conn, now + rs.LEASE_TTL_S + 1)
    conn.commit()
    late = now + rs.LEASE_TTL_S + DAY + 1
    with pytest.raises(rs.RuntimeStoreError, match="^lease_settlement_late$"):
        rs.correct_lease(conn, wid, lease["lease_id"], late)
    conn.rollback()
    with pytest.raises(rs.RuntimeStoreError, match="^lease_settlement_late$"):
        rs.settle_lease(conn, wid, lease["lease_id"], late)
    conn.rollback()
    out = rs.charge_usage(conn, wid, [_usage("req_late", lease["lease_id"])], late)
    assert out == [{"request_id": "req_late", "outcome": "lease_settlement_late"}]
    assert _total(conn, wid, now) == lease["micros"]


def test_an_unswept_lease_settled_after_25h_is_late_and_charged_in_full(conn):
    wid = _workspace(conn, "A")
    _budget(conn, wid, "100")
    now = time.time()
    lease = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)["lease"]
    rs.charge_usage(conn, wid, [_usage("req_1", lease["lease_id"])], now)
    conn.commit()
    late = now + rs.LEASE_TTL_S + 25 * 3600
    with pytest.raises(rs.RuntimeStoreError, match="^lease_settlement_late$"):
        rs.settle_lease(conn, wid, lease["lease_id"], late)
    conn.commit()  # the expiry the settle found is kept
    assert _total(conn, wid, now) == lease["micros"]
    (state,) = conn.execute("SELECT state FROM cc_budget_leases WHERE lease_id = %s", (lease["lease_id"],)).fetchone()
    assert state == "expired_charged"
    out = rs.charge_usage(conn, wid, [_usage("req_2", lease["lease_id"])], late)
    assert out == [{"request_id": "req_2", "outcome": "lease_settlement_late"}]
    assert _total(conn, wid, now) == lease["micros"]


def test_unswept_usage_after_expiry_is_absorbed_by_the_full_charge(conn):
    wid = _workspace(conn, "A")
    _budget(conn, wid, "100")
    now = time.time()
    lease = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)["lease"]
    rs.charge_usage(conn, wid, [_usage("req_1", lease["lease_id"])], now + rs.LEASE_TTL_S + 5)
    assert _total(conn, wid, now) == lease["micros"]
    assert rs.settle_lease(conn, wid, lease["lease_id"], now + 600)["state"] == "corrected"
    assert _total(conn, wid, now) == _price()


def test_usage_on_a_corrected_lease_after_24h_is_late(conn):
    wid = _workspace(conn, "A")
    _budget(conn, wid, "100")
    now = time.time()
    lease = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)["lease"]
    rs.expire_leases(conn, now + rs.LEASE_TTL_S + 1)
    rs.correct_lease(conn, wid, lease["lease_id"], now + 600)
    out = rs.charge_usage(conn, wid, [_usage("req_1", lease["lease_id"])], now + rs.LEASE_TTL_S + DAY + 1)
    assert out == [{"request_id": "req_1", "outcome": "lease_settlement_late"}]
    assert _total(conn, wid, now) == 0


def test_usage_names_only_a_host_of_its_workspace(conn):
    a, b = _workspace(conn, "A"), _workspace(conn, "B")
    now = time.time()
    rs.upsert_host(conn, _host(a), now)
    conn.commit()
    with pytest.raises(rs.RuntimeStoreError, match="^host_conflict$"):
        rs.charge_usage(conn, b, [_usage("req_1")], now, host_id="host_aaaaaaaa")
    conn.rollback()
    with pytest.raises(rs.RuntimeStoreError, match="^invalid_host$"):
        rs.charge_usage(conn, a, [_usage("req_1")], now, host_id="bad host")
    conn.rollback()
    with pytest.raises(rs.RuntimeStoreError, match="^host_not_found$"):
        rs.charge_usage(conn, a, [_usage("req_1")], now, host_id="host_unknown1")
    conn.rollback()
    assert rs.charge_usage(conn, a, [_usage("req_1")], now, host_id="host_aaaaaaaa")[0]["outcome"] == "charged"


def test_a_correction_of_an_active_lease_is_refused(conn):
    wid = _workspace(conn, "A")
    _budget(conn, wid, "100")
    now = time.time()
    lease = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)["lease"]
    with pytest.raises(rs.RuntimeStoreError, match="^lease_not_expired$"):
        rs.correct_lease(conn, wid, lease["lease_id"], now)


def test_usage_beyond_the_lease_counts_in_full(conn):
    wid = _workspace(conn, "A")
    _budget(conn, wid, "100")
    rs.set_runtime(conn, wid, {"max_lease_micros": 1000}, "alice")
    now = time.time()
    lease = rs.grant_lease(conn, wid, "host_aaaaaaaa", now)["lease"]
    rs.charge_usage(conn, wid, [_usage("req_1", lease["lease_id"])], now)
    assert _price() > 1000 and _total(conn, wid, now) == _price()
    rs.expire_leases(conn, now + rs.LEASE_TTL_S + 1)
    assert _total(conn, wid, now) == _price()


# --- charges ---------------------------------------------------------------------------------------------------------

def test_usage_is_charged_once_per_workspace_and_request_id(conn):
    a, b = _workspace(conn, "A"), _workspace(conn, "B")
    now = time.time()
    out = rs.charge_usage(conn, a, [_usage("req_1"), _usage("req_1"), _usage("req_2", inp=5000)], now)
    assert [o["outcome"] for o in out] == ["charged", "duplicate", "charged"]
    conn.commit()
    assert rs.charge_usage(conn, a, [_usage("req_1")], now)[0]["outcome"] == "duplicate"
    assert rs.charge_usage(conn, b, [_usage("req_1")], now)[0]["outcome"] == "charged"
    conn.commit()
    assert _total(conn, a, now) == _price() + _price(inp=5000)
    assert _total(conn, b, now) == _price()
    assert cs.ledger_totals(conn, _period(now))[a]["requests"] == 2


def test_usage_is_priced_by_the_server_from_token_counts(conn):
    wid = _workspace(conn, "A")
    now = time.time()
    row = {**_usage("req_1"), "cache_read_tokens": 400, "cache_write_tokens": 300, "cache_write_1h_tokens": 100,
           "cost_usd": 0.0, "micros": 1}
    out = rs.charge_usage(conn, wid, [row], now)
    expect = bsync.new_book().charge(wid, OPUS, {"input_tokens": 1000, "output_tokens": 100,
                                                 "cache_read_input_tokens": 400,
                                                 "cache_creation_input_tokens": 300,
                                                 "cache_creation": {"ephemeral_5m_input_tokens": 200,
                                                                    "ephemeral_1h_input_tokens": 100}}, now)["micros"]
    assert out[0]["micros"] == expect


@pytest.mark.parametrize("row", [
    {"request_id": "bad id", "model": OPUS, "input_tokens": 1, "output_tokens": 1},
    {"request_id": "r", "model": OPUS, "input_tokens": -1, "output_tokens": 1},
    {"request_id": "r", "model": OPUS, "input_tokens": True, "output_tokens": 1},
    {"request_id": "r", "model": "", "input_tokens": 1, "output_tokens": 1},
    {"request_id": "r", "model": OPUS, "input_tokens": 1},
    {"request_id": "r", "model": OPUS, "input_tokens": 10**13, "output_tokens": 1},
    {"request_id": "r", "model": OPUS, "input_tokens": 1, "output_tokens": 1, "lease_id": "x y"},
    "not a row"])
def test_invalid_usage_rows_are_refused_and_never_charged(conn, row):
    wid = _workspace(conn, "A")
    now = time.time()
    assert rs.charge_usage(conn, wid, [row], now)[0]["outcome"] == "invalid"
    assert _total(conn, wid, now) == 0


# --- hosts and batches -----------------------------------------------------------------------------------------------

def _host(wid, hid="host_aaaaaaaa", principal="alice") -> dict:
    return {"host_id": hid, "workspace_id": wid, "principal_id": principal, "sdk_language": "python",
            "sdk_version": "0.2.0", "core_build": "abc123", "bundle_version": 7}


def test_hosts_are_upserted_counted_and_bound_to_one_workspace(conn):
    a, b = _workspace(conn, "A"), _workspace(conn, "B")
    _budget(conn, a, "100")
    now = time.time()
    rs.upsert_host(conn, _host(a), now)
    rs.upsert_host(conn, {**_host(a), "bundle_version": 9}, now + 5)
    rs.count_host(conn, a, "host_aaaaaaaa", accepted=10, refused=2, dropped=1)
    rs.count_host(conn, a, "host_aaaaaaaa", accepted=1)
    rs.grant_lease(conn, a, "host_aaaaaaaa", now)
    (h,) = rs.list_hosts(conn, a)
    assert (h["bundle_version"], h["records_accepted"], h["records_refused"], h["records_dropped"],
            h["lease_grants"], h["sdk_language"]) == (9, 11, 2, 1, 1, "python")
    assert h["first_seen"] < h["last_seen"]
    assert rs.list_hosts(conn, b) == []
    conn.commit()
    with pytest.raises(rs.RuntimeStoreError, match="^host_conflict$"):
        rs.upsert_host(conn, _host(b), now)
    conn.rollback()
    with pytest.raises(rs.RuntimeStoreError, match="^host_conflict$"):
        rs.upsert_host(conn, _host(a, principal="bob"), now)
    conn.rollback()
    with pytest.raises(rs.RuntimeStoreError, match="^host_conflict$"):
        rs.count_host(conn, b, "host_aaaaaaaa", accepted=1)


@pytest.mark.parametrize("field,value", [("host_id", "x"), ("sdk_language", "go"), ("sdk_version", "v" * 33),
                                          ("bundle_version", -1), ("principal_id", "")])
def test_invalid_hosts_are_refused(conn, field, value):
    wid = _workspace(conn, "A")
    with pytest.raises(rs.RuntimeStoreError, match="^invalid_host$"):
        rs.upsert_host(conn, {**_host(wid), field: value}, time.time())


def test_a_batch_is_accepted_once_per_host_and_key(conn):
    a = _workspace(conn, "A")
    now = time.time()
    rs.upsert_host(conn, _host(a), now)
    rs.upsert_host(conn, _host(a, "host_bbbbbbbb"), now)
    assert rs.claim_batch(conn, a, "host_aaaaaaaa", "b1", now) is None
    rs.finish_batch(conn, a, "host_aaaaaaaa", "b1", accepted=5, refused=1)
    conn.commit()
    assert rs.claim_batch(conn, a, "host_aaaaaaaa", "b1", now) == {"accepted": 5, "refused": 1}
    assert rs.claim_batch(conn, a, "host_bbbbbbbb", "b1", now) is None  # another host's key space
    with pytest.raises(rs.RuntimeStoreError, match="^invalid_batch$"):
        rs.claim_batch(conn, a, "host_aaaaaaaa", "bad key", now)


def test_another_workspace_cannot_claim_a_host_s_batch_key(conn):
    a, b = _workspace(conn, "A"), _workspace(conn, "B")
    now = time.time()
    rs.upsert_host(conn, _host(a), now)
    conn.commit()
    with pytest.raises(rs.RuntimeStoreError, match="^host_conflict$"):
        rs.claim_batch(conn, b, "host_aaaaaaaa", "b1", now)
    conn.rollback()
    with pytest.raises(rs.RuntimeStoreError, match="^host_conflict$"):
        rs.finish_batch(conn, b, "host_aaaaaaaa", "b1", accepted=1, refused=0)
    conn.rollback()
    with pytest.raises(rs.RuntimeStoreError, match="^host_not_found$"):
        rs.claim_batch(conn, b, "host_unknown1", "b1", now)
    conn.rollback()
    assert rs.claim_batch(conn, a, "host_aaaaaaaa", "b1", now) is None  # the key was never taken
