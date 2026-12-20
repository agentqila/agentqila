"""Workspace budgets on proxy replicas (slice 4 spec 6.2, 6.4) on a scratch Postgres (never ccdb): two BudgetSync
objects on one database are two replicas. Each sees the other's spend and every budget change within 2 s; a failed
flush puts its deltas back and never counts them twice; a database outage makes the book stale after 5 s; the fail
mode comes from the org setting; the previous period is read in the first hour; outcome counts reach
cc_budget_events; status carries the fields /__cc_status.budgets shows."""
from __future__ import annotations

import calendar
import time
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import budget_sync as bsync, catalog_store as store, cost_store as cs, workspace_store as ws

pytestmark = requires_postgres

OPUS = "claude-opus-5-5"
#: One reply's usage; costs well over $1 at any Opus price.
BIG = {"input_tokens": 2_000_000, "output_tokens": 100_000}
#: A fraction of a cent.
SMALL = {"input_tokens": 1000, "output_tokens": 100}


@pytest.fixture
def dsn():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_bsync") as d:
        with psycopg.connect(d) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True), ("bob", "viewer", True)])
            c.commit()
        yield d


@pytest.fixture
def pools(dsn):
    from psycopg_pool import ConnectionPool
    ps = [ConnectionPool(dsn, min_size=1, max_size=2, open=True) for _ in range(3)]
    try:
        yield ps
    finally:
        for p in ps:
            p.close()


@pytest.fixture
def db(pools):
    """A connection for the test's own writes (pool 3)."""
    with pools[2].connection() as c:
        yield c


def _workspace(c, name: str) -> str:
    wid = ws.create_workspace(c, name, "", [], None, [], [], False, "alice")
    c.commit()
    return wid


def _budget(c, wid: str, limit: str, enforce: str = "block", warn_pct: int = 80) -> None:
    cs.put_budget(c, wid, limit, warn_pct, enforce, "alice")
    c.commit()


def _ledger(c, wid: str, period: str) -> dict:
    c.commit()
    return cs.ledger_totals(c, period).get(wid, {"micros": 0, "requests": 0, "replicas": 0})


def _period(now: float = None) -> str:
    return time.strftime("%Y-%m", time.gmtime(time.time() if now is None else now))


def _wait(pred, timeout: float) -> float:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return time.monotonic() - t0
        time.sleep(0.02)
    raise AssertionError("not within %.1f s" % timeout)


class Clock:
    def __init__(self, t: float = None):
        self.t = time.time() if t is None else t

    def __call__(self) -> float:
        return self.t


class DownPool:
    """A pool whose database is unreachable."""

    def connection(self, timeout=None):
        raise ConnectionError("database down")


# --- two replicas ----------------------------------------------------------------------------------------------------

def test_each_sees_the_others_spend_within_2_s(pools, db):
    a = _workspace(db, "Finance")
    _budget(db, a, "1.00", "block")
    r1 = bsync.BudgetSync(pools[0], "rep_one")
    r2 = bsync.BudgetSync(pools[1], "rep_two")
    r1.start(), r2.start()
    try:
        _wait(lambda: r1.check(a)["reason"] == "within" and r2.check(a)["reason"] == "within", 5)
        micros = r1.charge(a, OPUS, BIG)["micros"]
        assert micros > 1_000_000
        assert r1.check(a)["action"] == "block"  # its own delta at once
        took = _wait(lambda: r2.check(a)["action"] == "block", 5)
        assert took <= 2.0, took
        v = r2.check(a)
        assert v["reason"] == "budget_exhausted" and v["spent_micros"] == micros
    finally:
        r1.stop(), r2.stop()
    led = _ledger(db, a, _period())
    assert led == {"micros": micros, "requests": 1, "replicas": 1}
    rows = db.execute("SELECT replica_id FROM cc_budget_ledger WHERE workspace_id = %s", (a,)).fetchall()
    assert rows == [("rep_one",)]  # each replica writes only its own row


def test_spend_of_both_replicas_sums(pools, db):
    a = _workspace(db, "Support")
    _budget(db, a, "100.00", "warn")
    r1, r2 = bsync.BudgetSync(pools[0], "rep_one"), bsync.BudgetSync(pools[1], "rep_two")
    m1 = r1.charge(a, OPUS, SMALL)["micros"]
    m2 = r2.charge(a, OPUS, SMALL)["micros"] + r2.charge(a, OPUS, SMALL)["micros"]
    assert r1.sync_once() and r2.sync_once() and r1.sync_once()
    assert r1.check(a)["spent_micros"] == r2.check(a)["spent_micros"] == m1 + m2
    assert _ledger(db, a, _period()) == {"micros": m1 + m2, "requests": 3, "replicas": 2}
    assert r1.sync_once() and r2.sync_once()  # nothing new: nothing added
    assert _ledger(db, a, _period())["micros"] == m1 + m2


def test_a_budget_change_applies_on_both_within_2_s(pools, db):
    a = _workspace(db, "Finance")
    r1, r2 = bsync.BudgetSync(pools[0], "rep_one"), bsync.BudgetSync(pools[1], "rep_two")
    r1.start(), r2.start()
    both = lambda pred: (lambda: pred(r1.check(a)) and pred(r2.check(a)))  # noqa: E731
    try:
        _wait(both(lambda v: v["reason"] == "no_budget"), 5)
        assert r1.charge(a, OPUS, BIG)["micros"] > 1_000_000
        changes = [
            (lambda: _budget(db, a, "1000.00", "warn"), lambda v: v["reason"] == "within"),
            (lambda: _budget(db, a, "1.00", "warn"), lambda v: v["reason"] == "budget_exceeded"),
            (lambda: _budget(db, a, "1.00", "block"), lambda v: v["reason"] == "budget_exhausted"),
            (lambda: _budget(db, a, "1000.00", "block"), lambda v: v["reason"] == "within"),  # raising unblocks
            (lambda: (cs.delete_budget(db, a, "alice"), db.commit()), lambda v: v["reason"] == "no_budget"),
        ]
        for apply, pred in changes:
            apply()
            took = _wait(both(pred), 5)
            assert took <= 2.0, took
        cs.put_settings(db, "closed", "alice")
        db.commit()
        took = _wait(lambda: r1.book.fail == "closed" and r2.book.fail == "closed", 5)
        assert took <= 2.0, took
    finally:
        r1.stop(), r2.stop()


# --- failures ------------------------------------------------------------------------------------------------

def test_failed_flush_restores_deltas(pools, db):
    a = _workspace(db, "Finance")
    _budget(db, a, "100.00", "warn")
    good = pools[0]
    r = bsync.BudgetSync(good, "rep_one")
    micros = r.charge(a, OPUS, SMALL)["micros"]
    r._pool = DownPool()
    assert r.sync_once() is False and r.sync_errors == 1 and r.last_error == "ConnectionError"
    assert r.status()["unflushed_usd"] == round(micros / 1e6, 6)
    r._pool = good
    assert r.sync_once() is True and r.last_error is None
    assert _ledger(db, a, _period())["micros"] == micros
    assert r.check(a)["spent_micros"] == micros


def test_a_flush_rolled_back_after_its_write_is_counted_once(pools, db, monkeypatch):
    """The flush ran inside the transaction, the read failed: the transaction rolls back, the deltas go back to the
    book, and the next sync writes them exactly once (no retry of the same deltas in a second transaction)."""
    a = _workspace(db, "Finance")
    _budget(db, a, "100.00", "warn")
    r = bsync.BudgetSync(pools[0], "rep_one")
    assert r.sync_once()  # the budget set is loaded (a book that never loaded one answers the fail mode)
    micros = r.charge(a, OPUS, SMALL)["micros"]
    flushes = []
    real_flush, real_read = cs.flush, cs.read_book

    def flush(conn, replica, deltas):
        flushes.append(list(deltas))
        return real_flush(conn, replica, deltas)

    def broken_read(conn, periods):
        raise RuntimeError("read failed")

    monkeypatch.setattr(cs, "flush", flush)
    monkeypatch.setattr(cs, "read_book", broken_read)
    assert r.sync_once() is False
    assert len(flushes) == 1  # one transaction tried, not retried
    assert _ledger(db, a, _period())["micros"] == 0  # rolled back
    assert r.check(a)["spent_micros"] == micros  # still counted locally
    monkeypatch.setattr(cs, "read_book", real_read)
    assert r.sync_once() is True
    assert _ledger(db, a, _period())["micros"] == micros
    assert r.check(a)["spent_micros"] == micros
    assert r.status()["unflushed_usd"] == 0


def test_database_down_makes_the_book_stale_after_5_s(pools, db):
    a = _workspace(db, "Finance")
    b = _workspace(db, "Support")
    _budget(db, a, "100.00", "warn")
    _budget(db, b, "1.00", "block")
    clock = Clock()
    r = bsync.BudgetSync(pools[0], "rep_one", clock=clock)
    r.charge(b, OPUS, BIG)
    assert r.sync_once()
    t0 = clock.t
    assert r.check(a)["reason"] == "within" and r.check(b)["reason"] == "budget_exhausted"
    r._pool = DownPool()
    clock.t = t0 + 3
    assert r.sync_once() is False
    assert r.check(a)["reason"] == "within"
    clock.t = t0 + 6
    assert r.sync_once() is False
    v = r.check(a)
    assert (v["action"], v["reason"], v["first"]) == ("allow", "budget_unknown", True)
    assert r.check(b)["reason"] == "budget_exhausted"  # known exhaustion never fails open
    assert r.status()["synced_age_s"] == 6.0 and r.status()["sync_errors"] == 2
    r._pool = pools[0]
    clock.t = t0 + 7
    assert r.sync_once()
    assert r.check(a)["reason"] == "within"


def test_fail_mode_from_settings(pools, db):
    a = _workspace(db, "Finance")
    _budget(db, a, "100.00", "warn")
    clock = Clock()
    r = bsync.BudgetSync(pools[0], "rep_one", clock=clock)
    assert r.sync_once() and r.book.fail == "open" and r.status()["fail"] == "open"
    cs.put_settings(db, "closed", "alice")
    db.commit()
    assert r.sync_once() and r.book.fail == "closed" and r.status()["fail"] == "closed"
    r._pool = DownPool()
    clock.t += 6
    assert (r.check(a)["action"], r.check(a)["reason"]) == ("unavailable", "budget_unavailable")


def test_a_refused_budget_set_keeps_the_previous_one(pools, db, monkeypatch):
    a = _workspace(db, "Finance")
    _budget(db, a, "100.00", "warn")
    r = bsync.BudgetSync(pools[0], "rep_one")
    assert r.workspace_name(a) is None  # nothing read yet
    assert r.sync_once()
    assert r.workspace_name(a) == "Finance" and r.workspace_name("ws_other") is None
    real = cs.read_book

    def bad(conn, periods):
        snap = real(conn, periods)
        snap["budgets"] = [{**snap["budgets"][0], "limit_usd": "-1"}]
        return snap

    monkeypatch.setattr(cs, "read_book", bad)
    assert r.sync_once() is True  # the totals still apply
    assert r.load_error == "invalid" and r.status()["load_error"] == "invalid"
    assert r.check(a)["reason"] == "within" and r.check(a)["limit_micros"] == 100_000_000
    monkeypatch.setattr(cs, "read_book", real)
    assert r.sync_once() and r.load_error is None


def test_a_broken_book_is_replaced_and_keeps_its_deltas(pools, db):
    a = _workspace(db, "Finance")
    _budget(db, a, "100.00", "warn")
    r = bsync.BudgetSync(pools[0], "rep_one")
    old = r.book
    micros = r.charge(a, OPUS, SMALL)["micros"]
    old.broken = True
    assert r.sync_once()
    assert r.book is not old and r.rebuilds == 1 and not r.book.broken
    assert _ledger(db, a, _period())["micros"] == micros
    assert r.check(a)["spent_micros"] == micros


# --- periods -------------------------------------------------------------------------------------------------

def _utc(*args) -> float:
    return float(calendar.timegm(datetime(*args, tzinfo=timezone.utc).timetuple()))


def test_previous_period_read_in_the_first_hour(pools, db):
    assert bsync.periods_for(_utc(2026, 11, 1, 0, 30)) == ["2026-11", "2026-10"]
    assert bsync.periods_for(_utc(2027, 1, 1, 0, 59, 59)) == ["2027-01", "2026-12"]
    assert bsync.periods_for(_utc(2026, 11, 1, 1, 0)) == ["2026-11"]
    assert bsync.periods_for(_utc(2026, 11, 15, 12, 0)) == ["2026-11"]
    a = _workspace(db, "Finance")
    _budget(db, a, "100.00", "warn")
    cs.flush(db, "rep_other", [{"workspace": a, "period": "2026-10", "micros": 5_000_000, "requests": 2},
                               {"workspace": a, "period": "2026-11", "micros": 1_000_000, "requests": 1}])
    db.commit()
    seen = []
    clock = Clock(_utc(2026, 11, 1, 0, 30))
    r = bsync.BudgetSync(pools[0], "rep_one", clock=clock)
    real = r.book.set_shared
    r.book.set_shared = lambda shared, now: (seen.append(shared), real(shared, now))[1]
    assert r.sync_once()
    assert seen[-1]["periods"] == ["2026-11", "2026-10"]
    assert sorted((t["period"], t["micros"]) for t in seen[-1]["totals"]) == [("2026-10", 5_000_000),
                                                                             ("2026-11", 1_000_000)]
    assert r.check(a)["spent_micros"] == 1_000_000  # the current period's
    clock.t = _utc(2026, 11, 1, 1, 30)
    assert r.sync_once()
    assert seen[-1]["periods"] == ["2026-11"]


# --- counts and status ---------------------------------------------------------------------------------------

def test_counts_flush_to_events(pools, db):
    a = _workspace(db, "Finance")
    clock = Clock()
    r = bsync.BudgetSync(pools[0], "rep_one", clock=clock)
    for outcome in ("warned", "warned", "blocked", "not_an_outcome"):
        r.count(a, outcome)
    r.count("", "warned")
    r._pool = DownPool()
    assert r.flush_events() is False and r.event_errors == 1
    r._pool = pools[0]
    assert r.flush_events() is True
    db.commit()
    since = datetime.now(timezone.utc) - timedelta(minutes=5)
    assert cs.outcome_counts(db, since) == {a: {"warned": 2, "blocked": 1}}
    assert r.flush_events() is True  # nothing left: nothing added
    db.commit()
    assert cs.outcome_counts(db, since) == {a: {"warned": 2, "blocked": 1}}
    assert r.status()["outcomes"] == {"blocked": 1, "warned": 2}


def test_the_thread_writes_counts_every_events_s_and_flushes_on_stop(pools, db):
    a = _workspace(db, "Finance")
    r = bsync.BudgetSync(pools[0], "rep_one", sync_s=0.05, events_s=0.1).start()
    assert r._thread.name == "cc-budget-sync" and r._thread.daemon
    r.count(a, "unknown")
    since = datetime.now(timezone.utc) - timedelta(minutes=5)
    _wait(lambda: (db.commit(), cs.outcome_counts(db, since))[1] == {a: {"unknown": 1}}, 5)
    micros = r.charge(a, OPUS, SMALL)["micros"]
    r.stop()
    assert not r._thread.is_alive()
    assert _ledger(db, a, _period())["micros"] == micros


def test_status_fields(pools, db):
    a = _workspace(db, "Finance")
    _budget(db, a, "100.00", "block", 50)
    clock = Clock()
    r = bsync.BudgetSync(pools[0], "rep_one", clock=clock)
    st = r.status()
    assert set(st) >= {"enabled", "fail", "synced_age_s", "sync_errors", "budgets", "unflushed_usd", "outcomes"}
    assert st["enabled"] is True and st["synced_age_s"] is None and st["budgets"] == []
    micros = r.charge(a, OPUS, SMALL)["micros"]
    assert r.status()["unflushed_usd"] == round(micros / 1e6, 6)
    assert r.sync_once()
    clock.t += 0.5
    st = r.status()
    assert st["unflushed_usd"] == 0 and st["synced_age_s"] == 0.5 and st["sync_errors"] == 0
    assert st["fail"] == "open"
    (row,) = st["budgets"]
    assert row["workspace"] == a and row["spent_micros"] == micros and row["limit_micros"] == 100_000_000
    assert row["enforce"] == "block" and row["warn_pct"] == 50 and row["action"] == "allow"
    assert row["unflushed_micros"] == 0
    assert all(isinstance(v, (int, float, str, type(None))) for v in row.values())


# --- review (d6640bd): no double count, no lost spend, no fail-open --------------------------------------------------

def test_an_autocommit_pool_never_writes_a_flush_twice(dsn, db, monkeypatch):
    """On an autocommit pooled connection the flush must still share the read's transaction: a failed read rolls the
    flush back, so the restored deltas are written once."""
    from psycopg_pool import ConnectionPool
    a = _workspace(db, "Finance")
    _budget(db, a, "100.00", "warn")
    pool = ConnectionPool(dsn, min_size=1, max_size=1, open=True, kwargs={"autocommit": True})
    try:
        r = bsync.BudgetSync(pool, "rep_one")
        micros = r.charge(a, OPUS, SMALL)["micros"]
        real = cs.read_book

        def broken_read(conn, periods):
            raise RuntimeError("read failed")

        monkeypatch.setattr(cs, "read_book", broken_read)
        assert r.sync_once() is False
        assert _ledger(db, a, _period())["micros"] == 0
        monkeypatch.setattr(cs, "read_book", real)
        assert r.sync_once() is True
        assert _ledger(db, a, _period())["micros"] == micros
        assert r.check(a)["spent_micros"] == micros
    finally:
        pool.close()


class ExitFails:
    """The proxy's pool, except that giving the connection back raises after the block (the commit happened)."""

    def __init__(self, pool):
        self.pool = pool

    def connection(self, timeout=None):
        import contextlib

        @contextlib.contextmanager
        def cm():
            with self.pool.connection(timeout=timeout) as conn:
                yield conn
            raise OSError("connection not returned")
        return cm()


def test_an_error_after_the_commit_never_restores(pools, db):
    a = _workspace(db, "Finance")
    _budget(db, a, "100.00", "warn")
    r = bsync.BudgetSync(ExitFails(pools[0]), "rep_one")
    micros = r.charge(a, OPUS, SMALL)["micros"]
    r.sync_once()
    r._pool = pools[0]
    assert r.sync_once() is True
    assert _ledger(db, a, _period())["micros"] == micros  # once, not twice
    assert r.check(a)["spent_micros"] == micros and r.status()["unflushed_usd"] == 0


def test_check_before_the_first_sync_answers_the_fail_mode(pools, db):
    """A replica that never read the budget set does not know who has a budget: the fail-mode answer, not no_budget."""
    a = _workspace(db, "Finance")
    _budget(db, a, "1.00", "block")
    r = bsync.BudgetSync(DownPool(), "rep_one")
    v = r.check(a)
    assert (v["action"], v["reason"], v["first"]) == ("allow", "budget_unknown", True)
    assert r.sync_once() is False
    assert r.check(a)["reason"] == "budget_unknown"
    r._pool = pools[0]
    assert r.sync_once() is True
    assert r.check(a)["reason"] == "within"
    assert r.check("ws_without_budget")["reason"] == "no_budget"


def test_a_replaced_book_keeps_the_last_read_and_known_exhaustion(pools, db):
    """A broken book replaced while the database is down keeps the last read budgets, fail mode and totals (with the
    read's own time, so it goes stale on schedule): a blocked workspace stays blocked."""
    a = _workspace(db, "Finance")
    b = _workspace(db, "Support")
    _budget(db, a, "100.00", "warn")
    _budget(db, b, "1.00", "block")
    cs.put_settings(db, "closed", "alice")
    db.commit()
    clock = Clock()
    r = bsync.BudgetSync(pools[0], "rep_one", clock=clock)
    spent = r.charge(b, OPUS, BIG)["micros"]
    assert r.sync_once()
    t0 = clock.t
    r.book.broken = True
    r._pool = DownPool()
    clock.t = t0 + 1
    assert r.sync_once() is False and r.rebuilds == 1
    assert r.book.fail == "closed"
    v = r.check(b)
    assert (v["action"], v["reason"], v["spent_micros"]) == ("block", "budget_exhausted", spent)
    assert r.check(a)["reason"] == "within"
    clock.t = t0 + 6
    assert r.check(a)["reason"] == "budget_unavailable"  # stale from the read's time, closed
    assert r.check(b)["reason"] == "budget_exhausted"


def test_a_book_broken_during_the_sync_loses_no_deltas(pools, db):
    """A request marks the book broken after the sync took its deltas: the deltas are still written, and the new book
    holds the read that includes them."""
    a = _workspace(db, "Finance")
    _budget(db, a, "100.00", "warn")
    r = bsync.BudgetSync(pools[0], "rep_one")
    micros = r.charge(a, OPUS, SMALL)["micros"]
    old = r.book
    real = old.take_deltas

    def take():
        out = real()
        old.broken = True  # a concurrent check saw an engine error
        return out

    old.take_deltas = take
    r.sync_once()
    assert r.sync_once() is True
    assert r.book is not old
    assert _ledger(db, a, _period())["micros"] == micros
    assert r.check(a)["spent_micros"] == micros


def test_a_charge_during_a_rebuild_is_not_lost(pools, db, monkeypatch):
    a = _workspace(db, "Finance")
    _budget(db, a, "100.00", "warn")
    r = bsync.BudgetSync(pools[0], "rep_one")
    first = r.charge(a, OPUS, SMALL)["micros"]
    r.book.broken = True
    real = bsync.new_book
    late = []

    def slow_new_book():
        book = real()
        late.append(r.charge(a, OPUS, SMALL)["micros"])  # a request charging while the new book is built
        return book

    monkeypatch.setattr(bsync, "new_book", slow_new_book)
    assert r.sync_once() is True
    assert _ledger(db, a, _period())["micros"] == first + late[0]
    assert r.check(a)["spent_micros"] == first + late[0]


def test_the_request_path_never_raises(pools, db):
    a = _workspace(db, "Finance")
    _budget(db, a, "1.00", "block")
    r = bsync.BudgetSync(pools[0], "rep_one")
    assert r.sync_once()
    for bad in ("soon", float("nan"), float("inf"), object()):
        assert r.check(a, bad)["action"] in ("allow", "block", "unavailable", "warn")
        assert r.charge(a, OPUS, SMALL, bad) == {"ok": False, "error": "invalid"}
        assert r.count(a, "warned", bad) is None
    assert r.status()["outcomes"] == {}


# --- the department budget book (commit c3776f6bb) -------------------------------------------------------------------

def _department(c, dep: str) -> str:
    c.execute("INSERT INTO cc_departments (department_id, org_id, name, created_by) VALUES (%s, 'org_default', %s, 'alice')",
              (dep, dep.upper()))
    c.commit()
    return dep


def test_read_book_carries_each_departments_budget_and_workspace_ids(db):
    dep, other = _department(db, "dep_fin"), _department(db, "dep_ops")
    w1 = ws.create_workspace(db, "Fin one", "", [], None, [], [], False, "alice", dep)
    w2 = ws.create_workspace(db, "Fin two", "", [], None, [], [], False, "alice", dep)
    ws.create_workspace(db, "Ops one", "", [], None, [], [], False, "alice", other)
    db.commit()
    assert cs.read_book(db, [_period()])["department_budgets"] == []
    cs.put_department_budget(db, dep, "12.50", 70, "warn", "alice")
    db.commit()
    book = cs.read_book(db, [_period()])
    assert book["department_budgets"] == [{"department": dep, "limit_usd": "12.50", "warn_pct": 70, "enforce": "warn",
                                           "workspaces": sorted([w1, w2])}]


def test_the_sync_loads_department_budgets_and_reports_the_reason_once(pools, db):
    dep = _department(db, "dep_fin")
    a = ws.create_workspace(db, "Fin one", "", [], None, [], [], False, "alice", dep)
    b = ws.create_workspace(db, "Fin two", "", [], None, [], [], False, "alice", dep)
    out = ws.create_workspace(db, "Elsewhere", "", [], None, [], [], False, "alice")
    db.commit()
    cs.put_department_budget(db, dep, "1.00", 80, "block", "alice")
    db.commit()
    r = bsync.BudgetSync(pools[0], "rep_one")
    assert r.charge(a, OPUS, BIG)["micros"] > 1_000_000
    assert r.sync_once() and r.sync_once()  # flush, then read the ledger back into the book
    first = r.check(b)  # b has no budget of its own: the department's spend (a's) covers it
    assert (first["action"], first["reason"]) == ("block", "department_budget_exceeded")
    assert first["first"] is True  # a REPORTED_ONCE reason: reported once per (workspace, period, reason)
    again = r.check(b)
    assert again["reason"] == "department_budget_exceeded" and again["first"] is False
    assert r.check(out)["reason"] == "no_budget"  # outside the department: untouched
    assert "department_budget_exceeded" in bsync.budgets.REPORTED_ONCE
    assert ("block", "department_budget_exceeded") in bsync.budgets.PAIRS
    assert ("warn", "department_budget_exceeded") in bsync.budgets.PAIRS
