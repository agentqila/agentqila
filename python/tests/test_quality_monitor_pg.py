"""Quality monitor storage and off-switch on a scratch Postgres: additive aggregates, a trip on injected worse rework,
exactly one alert across two replicas, hysteresis, re-enable by an admin, and the fail-safe on missing data."""
from __future__ import annotations

import json
import time

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres


def _row(arm, window, calls, rework, results=None, errors=0, **kw):
    return {"window_start": window, "scope": "workspace", "workspace_id": "", "run_id": "", "feature": "stale_truncate",
            "arm": arm, "requests": calls, "retries": 0, "calls": calls, "rework": rework, "refetch": 0,
            "results": calls if results is None else results, "errors": errors, "cuts": 0, "cost_units": 0, **kw}


def _db(dsn):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(SCHEMA_SQL)

    class Conn:
        def __enter__(self):
            self.c = psycopg.connect(dsn, autocommit=True)
            return self.c

        def __exit__(self, *a):
            self.c.close()
    return Conn


def _gate(connect, events, clock=time.time, mode="on", **env):
    from context_compiler.quality_monitor import QualityGate
    return QualityGate(mode, {"CC_QUALITY_HISTORY": "/nonexistent/h.jsonl", **env}, connect=connect,
                       emit_event=events.append, clock=clock)


def _insert(connect, rows):
    from context_compiler.metrics.postgres import UPSERT_QUALITY_SIGNALS_SQL
    with connect() as c:
        for r in rows:
            c.execute(UPSERT_QUALITY_SIGNALS_SQL, r)


def test_upsert_is_additive():
    with scratch_dsn("cc_qs") as dsn:
        conn = _db(dsn)
        w = int(time.time()) // 3600 * 3600
        _insert(conn, [_row("MAIN", w, 10, 2), _row("MAIN", w, 5, 1)])
        with conn() as c:
            assert c.execute("SELECT calls, rework FROM cc_quality_signals").fetchall() == [(15, 3)]


def test_worse_rework_trips_once_across_two_replicas_and_stays_off_until_an_admin_resets():
    from context_compiler import quality_monitor as qm
    with scratch_dsn("cc_qs") as dsn:
        conn = _db(dsn)
        w = int(time.time()) // 3600 * 3600
        _insert(conn, [_row("MAIN", w, 400, 160), _row("CANARY", w, 400, 40)])
        ev_a, ev_b = [], []
        a, b = _gate(conn, ev_a), _gate(conn, ev_b)
        assert a.refresh_state() and a.effective("MAIN") == "on"
        r1 = a.evaluate_once()
        assert r1["verdict"] == "worse" and r1["trip"] is None, "one bad evaluation is a strike, not a trip"
        assert a.tripped() is False
        # replica B decides at the same moment from the same data (its own view of the state is stale)
        b.refresh_state()
        b.refresh_state = lambda: True
        b.evaluate_once()
        rb = b.evaluate_once()
        assert rb["trip"] == "rework_worse"
        a.refresh_state = lambda: True  # A's view is stale too: it also decides to trip
        ra = a.evaluate_once()
        assert ra["trip"] == "rework_worse"
        assert len(ev_a) + len(ev_b) == 1, "exactly one replica raises the alert"
        ev = (ev_a + ev_b)[0]
        assert ev["kind"] == "quality_trip" and ev["action"] == "warn" and "re-enables" in ev["message"]
        with conn() as c:
            st = c.execute("SELECT state, reason FROM cc_feature_switches").fetchone()
        assert st == ("tripped", "rework_worse")
        # a third replica starting later reads the trip and runs the original request
        d = _gate(conn, [])
        assert d.refresh_state() and d.tripped() and d.effective("MAIN") == "off"
        # shown by the view
        with conn() as c:
            v = qm.view(c, "stale_truncate", "on", None, history_path="/nonexistent")
        assert v["state"] == "tripped" and v["trip"]["reason"] == "rework_worse"
        assert v["comparison"]["verdict"] == "worse" and v["arms"]["MAIN"]["calls"] == 400
        # admin re-enable: only newer data counts, so the old bad rows cannot re-trip it
        with conn() as c:
            assert qm.reenable(c, "stale_truncate", "alice") is True
            assert qm.reenable(c, "stale_truncate", "alice") is False
        e = _gate(conn, [])
        assert e.refresh_state() and not e.tripped() and e.effective("MAIN") == "on"
        r = e.evaluate_once()
        assert r["verdict"] == "not_enough_data" and r["trip"] is None


def test_no_data_never_trips_and_good_data_clears_strikes():
    with scratch_dsn("cc_qs") as dsn:
        conn = _db(dsn)
        w = int(time.time()) // 3600 * 3600
        ev = []
        g = _gate(conn, ev)
        assert g.evaluate_once()["verdict"] == "not_enough_data"
        _insert(conn, [_row("MAIN", w, 400, 160), _row("CANARY", w, 400, 40)])
        assert g.evaluate_once()["verdict"] == "worse"
        _insert(conn, [_row("MAIN", w, 4000, 400), _row("CANARY", w, 4000, 400)])  # the mix evens out
        r = g.evaluate_once()
        assert r["verdict"] == "ok" and r["trip"] is None and g.mon.state()["strikes"] == 0
        assert not ev


def test_baseline_is_used_only_when_the_canary_has_too_little_data():
    with scratch_dsn("cc_qs") as dsn:
        conn = _db(dsn)
        w = int(time.time()) // 3600 * 3600
        _insert(conn, [_row("MAIN", w, 400, 160), _row("CANARY", w, 50, 0), _row("SHADOW", w, 400, 40)])
        g = _gate(conn, [])
        assert g.evaluate_once()["comparator"] == "baseline"


def test_a_failed_nightly_harness_gate_trips_it(tmp_path):
    hist = tmp_path / "h.jsonl"
    hist.write_text(json.dumps({"ts": time.time() + 5, "status": "loss"}) + "\n")
    with scratch_dsn("cc_qs") as dsn:
        conn = _db(dsn)
        ev = []
        g = _gate(conn, ev, CC_QUALITY_HISTORY=str(hist))
        r = g.evaluate_once()
        assert r["trip"] == "harness_loss" and len(ev) == 1 and g.tripped()


def test_unreadable_state_means_off_and_recovers():
    with scratch_dsn("cc_qs") as dsn:
        conn = _db(dsn)
        ok = {"v": False}

        class Flaky:
            def __enter__(self):
                if not ok["v"]:
                    raise RuntimeError("down")
                self.c = conn().__enter__()
                return self.c

            def __exit__(self, *a):
                self.c.close()
        g = _gate(Flaky, [])
        assert g.known is False and g.effective("MAIN") == "off"
        assert g.refresh_state() is False and g.effective("MAIN") == "off"
        ok["v"] = True
        assert g.refresh_state() and g.effective("MAIN") == "on"
