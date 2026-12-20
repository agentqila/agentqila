"""Trend series and the Evaluation / Reliability / Compression summaries: aggregates, scoping, honest gaps."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler.dashboard import series as ser  # noqa: E402
from context_compiler.dashboard import server as srv  # noqa: E402

T0 = 1_760_000_000_000


class _Cur:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else (0, None)


class _Conn:
    def __init__(self, pool):
        self.pool = pool

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.pool.log.append((sql, params))
        for needle, rows in self.pool.rows:
            if needle in sql:
                return _Cur(rows)
        return _Cur([])


class _Pool:
    def __init__(self, rows):
        self.rows, self.log = rows, []

    def connection(self):
        return _Conn(self)


def test_unknown_metric_or_range_is_refused():
    with pytest.raises(ValueError):
        ser.series(_Pool([]), "bogus", "24h")
    with pytest.raises(ValueError):
        ser.range_spec("1y")


def test_latency_points_carry_percentiles_and_gaps_stay_absent():
    pool = _Pool([("percentile_cont(0.99)", [(T0, 10, 100.4, 900.0, 1500.0), (T0 + 3_600_000, 4, 120.0, 800.0, 1000.0)])])
    d = ser.series(pool, "latency", "24h")
    assert d["bucket"] == "hour" and d["unit_of"] == "ms"
    assert d["points"][0] == {"t": T0, "n": 10, "p50": 100, "p95": 900, "p99": 1500}
    assert len(d["points"]) == 2 and d["span_hours"] > 0
    empty = ser.series(_Pool([]), "latency", "24h")
    assert empty["points"] == [] and empty["span_hours"] is None


def test_buckets_are_hours_for_24h_and_7d_and_days_for_30d():
    assert ser.range_spec("24h") == (24, "hour")
    assert ser.range_spec("7d") == (168, "hour")
    assert ser.range_spec("30d") == (720, "day")
    pool = _Pool([])
    ser.series(pool, "latency", "30d")
    assert "date_trunc('day'" in pool.log[0][0]


def test_error_rate_per_bucket_counts_forward_failures_and_429s():
    pool = _Pool([("u.completion", []), ("component = 'forward'", [(T0, 50, 5, 2), (T0 + 1, 0, 0, 0)])])
    d = ser.series(pool, "errors", "7d")
    assert d["points"] == [{"t": T0, "requests": 50, "failed": 5, "rate_limited": 2, "stream_failed": 0,
                            "value": 10.0}]  # empty bucket dropped


def test_error_rate_counts_a_stream_that_did_not_complete_as_failed():
    """D13/D14: a 200 whose stream ended incomplete or failed (cc_llm_usage.completion) is a failure, once."""
    pool = _Pool([("u.completion", [(T0, 3)]), ("component = 'forward'", [(T0, 50, 5, 2)])])
    d = ser.series(pool, "errors", "7d")
    assert d["points"] == [{"t": T0, "requests": 50, "failed": 8, "rate_limited": 2, "stream_failed": 3,
                            "value": 16.0}]


def test_tokens_saved_and_evaluation_series():
    saved = ser.series(_Pool([("compression_usd_saved", [(T0, 1200, 0.5, 8)])]), "tokens_saved", "24h")
    assert saved["points"][0]["value"] == 1200 and saved["points"][0]["usd"] == 0.5
    ev = ser.series(_Pool([("cc_cbe_evaluations", [(T0, 6, 0.81234), (T0 + 1, 0, None)])]), "evaluation", "24h")
    assert ev["points"] == [{"t": T0, "n": 6, "value": 0.8123}] and ev["estimate"] is True


def test_spend_and_cache_points_from_priced_buckets():
    cells = {"2026-01-01T00:00:00+00:00": {"cost_usd": 1.5, "requests": 3, "input_tokens": 100, "cache_read_tokens": 300, "cache_write_tokens": 0},
             "2026-01-01T01:00:00+00:00": {"cost_usd": 0.0, "requests": 1, "input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}}
    spend, cache = ser.spend_points(cells)
    assert [p["value"] for p in spend] == [1.5, 0.0]
    assert [p["value"] for p in cache] == [0.75]  # a bucket with no input has no hit rate (not 0)


def test_scope_is_appended_to_every_read():
    pool = _Pool([])
    scope = (" AND run_id IN (X)", {"scope_workspace": "w"})
    for m in ("latency", "errors", "tokens_saved", "evaluation", "overhead", "anomalies", "held"):
        ser.series(pool, m, "24h", scope)
    ser.evaluation(pool, "24h", scope)
    ser.reliability(pool, "24h", scope)
    ser.compression_by_agent(pool, "24h", scope)
    assert pool.log and all(" AND run_id IN (X)" in sql and p["scope_workspace"] == "w" for sql, p in pool.log)
    local = _Pool([])
    ser.series(local, "latency", "24h")
    assert "run_id IN" not in local.log[0][0]


def test_anomalies_per_day_counts_unsuppressed_detections_by_window_day():
    pool = _Pool([("FROM cc_anomalies", [(T0, 3), (T0 + 86_400_000, 1), (T0 + 2 * 86_400_000, 0)])])
    d = ser.series(pool, "anomalies", "24h")
    assert d["bucket"] == "day" and d["unit_of"] == "count" and d["excludes"] == "suppressed"
    assert d["points"] == [{"t": T0, "value": 3}, {"t": T0 + 86_400_000, "value": 1}]  # an empty day is absent, never 0
    sql = pool.log[0][0]
    assert "date_trunc('day', window_start)" in sql and "suppressed_by IS NULL" in sql and "state <> 'suppressed'" in sql


def test_held_per_day_counts_released_holds():
    pool = _Pool([("FROM cc_debug_holds", [(T0, 2, 12.34)])])
    d = ser.series(pool, "held", "7d")
    assert d["bucket"] == "day" and d["points"] == [{"t": T0, "value": 2, "max_held_s": 12.3}]
    assert "date_trunc('day', ts)" in pool.log[0][0]


def test_overhead_follows_the_range_bucket_and_never_counts_zero():
    pool = _Pool([("proxy_overhead_ms", [(T0, 40, 3.04, 11.26), (T0 + 1, 0, None, None)])])
    d = ser.series(pool, "overhead", "24h")
    assert d["bucket"] == "hour" and d["unit_of"] == "ms"
    assert d["points"] == [{"t": T0, "n": 40, "p50": 3.0, "p95": 11.3}]
    assert "proxy_overhead_ms > 0" in pool.log[0][0]  # NULL (never recorded) and 0 are both left out
    assert ser.series(_Pool([]), "overhead", "30d")["bucket"] == "day"


@pytest.mark.parametrize("metric", ["overhead", "anomalies", "held"])
def test_a_database_without_the_table_or_column_has_no_points_not_an_error(metric):
    class UndefinedTable(Exception):
        pass

    class _Bad(_Conn):
        rolled = False

        def execute(self, sql, params=None):
            raise UndefinedTable("missing")

        def rollback(self):
            _Bad.rolled = True

    class _BadPool(_Pool):
        def connection(self):
            return _Bad(self)

    d = ser.series(_BadPool([]), metric, "24h")
    assert d["points"] == [] and d["span_hours"] is None and _Bad.rolled


def test_evaluation_summary():
    pool = _Pool([("width_bucket", [(1, 2), (4, 10), (5, 28)]), ("GROUP BY agent_id", [("a1", 30, 0.6), ("a2", 10, 0.9)]),
                  ("FROM cc_llm_usage", [(200,)]), ("COUNT(overall_score), AVG", [(40, 0.7)])])
    d = ser.evaluation(pool, "7d")
    assert (d["scored"], d["calls"], d["coverage_pct"], d["avg_score"]) == (40, 200, 20.0, 0.7)
    assert [b["count"] for b in d["distribution"]] == [2, 0, 0, 10, 28]
    assert d["by_agent"][0] == {"agent_id": "a1", "scored": 30, "avg_score": 0.6}
    assert d["kinds"] == {"deterministic": 40, "judge": 0} and d["estimate"] is True


def test_evaluation_with_nothing_scored_has_no_average():
    d = ser.evaluation(_Pool([("GROUP BY agent_id", []), ("FROM cc_llm_usage", [(5,)]), ("COUNT(overall_score), AVG", [(0, None)])]), "24h")
    assert d["avg_score"] is None and d["coverage_pct"] == 0.0 and all(b["count"] == 0 for b in d["distribution"])


def test_reliability_definition_and_unrecorded_fields():
    rows = [(200, "passed", 90), (429, "warned", 4), (500, "warned", 2), (404, "warned", 1), (None, "error", 3)]
    pool = _Pool([("GROUP BY 1, 2", rows), ("upstream_ttfb_ms", [(80, 12.0, 30.0, 400.0, 900.0)])])
    d = ser.reliability(pool, "24h")
    assert (d["requests"], d["failed"], d["rate_limited"], d["server_errors"], d["client_errors"], d["unreachable"]) == (100, 10, 4, 2, 1, 3)
    assert d["ok_pct"] == 90.0 and d["error_pct"] == 10.0
    assert d["retries"] is None and d["timeouts"] is None
    assert d["timing"]["upstream_p95_ms"] == 900.0 and d["timing"]["cc_pre_p50_ms"] == 12.0
    none = ser.reliability(_Pool([]), "24h")
    assert none["ok_pct"] is None and none["timing"] is None


def test_compression_by_agent():
    d = ser.compression_by_agent(_Pool([("GROUP BY agent_id", [("a1", 4, 900, 0.12), (None, 1, 5, 0.0)])]), "24h")
    assert d["by_agent"][0] == {"agent_id": "a1", "requests": 4, "tokens_saved": 900, "usd_saved": 0.12}
    assert d["by_agent"][1]["agent_id"] == ""


def _db_cls():
    return next(c for c in vars(srv).values() if isinstance(c, type) and hasattr(c, "_series_scope"))


def test_db_scope_is_none_locally_and_a_family_filter_in_shared_mode():
    cls = _db_cls()
    assert cls._series_scope(None) is None
    sql, params = cls._series_scope({"workspace": "w1", "namespaces": ["n1"], "org_wide": False})
    assert sql.startswith(" AND run_id IN (SELECT k.run_id FROM cc_runs k") and params["scope_workspace"] == "w1"


def test_db_evaluation_reads_drift_only_org_wide():
    cls = _db_cls()
    db = cls.__new__(cls)
    db._pool = _Pool([("GROUP BY agent_id", []), ("FROM cc_llm_usage", [(0,)]), ("COUNT(overall_score), AVG", [(0, None)])])
    db.query_quality_alerts = lambda n, since=None: [{"agent_id": "a"}]
    assert db.query_evaluation("24h")["drift_alerts"] == [{"agent_id": "a"}]
    assert db.query_evaluation("24h", {"workspace": "w", "namespaces": ["n"]})["drift_alerts"] is None


class _FakeDB:
    def __init__(self):
        self.calls = []

    def query_series(self, metric, range_id, f):
        self.calls.append(("series", metric, range_id, f))
        return {"metric": metric, "range": range_id, "points": []}

    def query_evaluation(self, range_id, f):
        self.calls.append(("evaluation", range_id, f))
        return {"scored": 0}

    def query_reliability(self, range_id, f):
        self.calls.append(("reliability", range_id, f))
        return {"requests": 0}

    def query_compression_breakdown(self, range_id, f):
        self.calls.append(("compression", range_id, f))
        return {"by_agent": []}


def _client(monkeypatch, db):
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(srv, "_get_db", lambda dsn: db)
    c = TestClient(srv.create_app(""))
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_endpoints_validate_input_and_pass_the_run_set(monkeypatch):
    db = _FakeDB()
    c = _client(monkeypatch, db)
    r = c.get("/api/series?metric=latency&range=7d")
    assert r.json().get("metric") == "latency", (r.status_code, r.text)
    assert c.get("/api/series?metric=nope").status_code == 400
    assert c.get("/api/series?metric=latency&range=1y").status_code == 400
    assert c.get("/api/evaluation?range=30d").json() == {"scored": 0}
    assert c.get("/api/reliability").json() == {"requests": 0}
    assert c.get("/api/compression-breakdown?range=24h").json() == {"by_agent": []}
    assert db.calls[0] == ("series", "latency", "7d", None)  # local mode: no filter
    assert c.get("/api/evaluation?range=bad").status_code == 400


def test_compression_by_agent_reports_when_the_top_10_cut_the_list():
    rows = [(f"a{i}", 1, 100 - i, 0.0) for i in range(11)]
    d = ser.compression_by_agent(_Pool([("GROUP BY agent_id", rows)]), "24h")
    assert len(d["by_agent"]) == 10 and d["truncated"] is True and d["shown"] == 10
    d = ser.compression_by_agent(_Pool([("GROUP BY agent_id", rows[:10])]), "24h")
    assert len(d["by_agent"]) == 10 and d["truncated"] is False
