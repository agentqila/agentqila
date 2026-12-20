"""C1 overview trims: the Overview skips the 'recent' list and timing percentiles it never shows and reads its three
distinct-request counts in one pass. Nothing a client sees changes (golden comparison against the old statement
sequence), the trace graph route is cached with the Overview's key rules, and an error is never cached."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytest.importorskip("fastapi")
from context_compiler.dashboard import server as srv  # noqa: E402


def _legacy_overview(db, since):
    """query_overview as it was before C1: separate total/traced/observability scans, full trace graph."""
    import math

    from context_compiler import spend as sp
    hours = max(1, min(24 * 30, math.ceil((datetime.now(timezone.utc) - since).total_seconds() / 3600)))
    usage = db.query_llm_usage(hours, since=since)
    p = {"since": since}
    with db._pool.connection() as conn:
        agg = db._runs_query(conn, srv.OVERVIEW_RUNS_SQL, p).fetchone()
        traced = conn.execute(srv.OVERVIEW_TRACED_SQL, p).fetchone()[0]
        facts = srv.overview_facts_direct(conn, since)  # per-request facts of the window (safety, sent, compression)
        output_split = srv._overview_output_split(conn, since)  # added to the spend tile after this golden was written
    eval_obs = db._overview_eval_obs(since, "", {}, int((usage.get("totals") or {}).get("requests") or 0), drift=True)
    g = db.query_trace_graph(since)
    t = usage.get("totals") or {}
    split = usage.pop("split", None) or {}
    in_runs, un = split.get("runs") or sp.empty(), split.get("unattributed") or sp.empty()
    both = sp.merge([in_runs, un])
    return {
        "since": since.isoformat(), "hours": hours,
        "spend": {**{k: t.get(k, 0) for k in ("cost", "cost_without_cache", "cache_savings", "requests",
                                              "billed_requests", "unpriced_requests")},
                  "scope": "window", "approximate": bool(both["approximate"]),
                  "in_runs_usd": round(in_runs["cost_usd"], 6), "unattributed_usd": round(un["cost_usd"], 6),
                  "in_runs_requests": int(in_runs["requests"]), "unattributed_requests": int(un["requests"]),
                  **({} if output_split is None else {"output_split": output_split})},
        "cache": {"hit_rate": t.get("cache_hit_rate", 0.0), "misses": int(both["cache_misses"]),
                  "miss_cost_usd": round(both["miss_cost_usd"], 6), "scope": "window"},
        **srv._overview_run_tiles(agg, in_runs, facts),
        "top_runs": db.query_runs(since, 10, "cost", ""),
        "graph": srv.build_graph(g["components"], g["actions"], g["requests"], since.isoformat(), [],
                                 g.get("decisions"), g.get("substages")),
        "unattributed": {"llm_calls": int(un["requests"]), "cost_usd": round(un["cost_usd"], 6),
                         "traced_requests": int(traced or 0)},
        **eval_obs,
    }


def _schema(dsn):
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(dsn, pool_size=1)._pool.close()  # applies schema.sql


def _seed(conn, now):
    comps = [("provider_policy", "applied"), ("compression", "applied"), ("compression", "skipped"),
             ("response_scan", "error"), ("forward", "passed"), ("guard", "blocked")]
    run = str(uuid.uuid4())
    for i in range(60):
        rid = str(uuid.uuid4())
        age = timedelta(hours=(i * 13) % 700, minutes=i)
        for seq, (c, a) in enumerate(comps[: 2 + i % 5]):
            if c == "response_scan" and i % 4:
                a = "passed"
            detail = {"timing": {"cc_pre_ms": 3 + i, "upstream_ttfb_ms": 100 + i, "total_ms": 400 + i}} if seq == 0 else {}
            conn.execute(
                "INSERT INTO cc_trace_steps (created_at, request_id, seq, component, action, decision, tokens_before,"
                " tokens_after, detail, run_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (now - age, rid, seq, c, a, f"did thing {i}", 1000, 600, json.dumps(detail), run if i % 3 else None))
    conn.commit()


@requires_postgres
def test_overview_payload_identical_and_scans_reduced():
    with scratch_dsn("cc_ovtrim") as dsn:
        _schema(dsn)
        db = srv._DashboardDB(dsn)
        now = datetime.now(timezone.utc)
        with db._pool.connection() as conn:
            _seed(conn, now)
        seen = []
        import psycopg
        orig = psycopg.Connection.execute

        def spy(self, query, *a, **k):
            seen.append(" ".join(str(query).split()))
            return orig(self, query, *a, **k)
        for hours in (24, 24 * 7, 24 * 30):
            since = now - timedelta(hours=hours)
            old = _legacy_overview(db, since)
            psycopg.Connection.execute = spy
            try:
                seen.clear()
                new = db.query_overview(since)
            finally:
                psycopg.Connection.execute = orig
            assert json.dumps(new, sort_keys=True, default=str) == json.dumps(old, sort_keys=True, default=str), hours
            assert old["unattributed"]["traced_requests"] > 0 and old["graph"]["requests"] > 0
            scans = [q for q in seen if "FROM cc_trace_steps" in q]
            assert not any("percentile_cont" in q and "timing" in q for q in scans)  # timing percentiles skipped
            assert not any("ORDER BY MIN(created_at) DESC LIMIT 50" in q for q in scans)  # recent list skipped
            assert len([q for q in scans if "COUNT(DISTINCT request_id)" in q and "GROUP BY" not in q]) == 1


@requires_postgres
def test_trace_graph_unchanged_with_detail():
    with scratch_dsn("cc_ovtrim") as dsn:
        _schema(dsn)
        db = srv._DashboardDB(dsn)
        now = datetime.now(timezone.utc)
        with db._pool.connection() as conn:
            _seed(conn, now)
        g = db.query_trace_graph(now - timedelta(days=30))
        assert g["recent"] and g["timing"] and g["timing"]["requests"] > 0
        lite = db.query_trace_graph(now - timedelta(days=30), detail=False, requests=g["requests"])
        assert lite["recent"] == [] and lite["timing"] is None
        for k in ("components", "actions", "decisions", "substages", "requests"):
            assert lite[k] == g[k]


class _FakeDB:
    def __init__(self):
        self.calls = []
        self.fail = False

    def reap_stale_spans(self, *a, **k):
        return 0

    def alert_job_connection(self):  # create_app registers the alert job with it (never started in local mode)
        raise RuntimeError("no database")

    def query_trace_graph(self, since):
        self.calls.append(since)
        if self.fail:
            raise RuntimeError("boom")
        return {"components": [], "actions": [], "requests": 3, "recent": [], "timing": None}


def _client(monkeypatch, db):
    from fastapi.testclient import TestClient

    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(srv, "_get_db", lambda dsn: db)
    c = TestClient(srv.create_app(""))
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_trace_graph_is_cached_like_the_overview(monkeypatch):
    db = _FakeDB()
    c = _client(monkeypatch, db)
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat().replace("+00:00", "Z")
    a = c.get("/api/trace/graph", params={"since": since}).json()
    b = c.get("/api/trace/graph", params={"since": since}).json()
    assert a == b and len(db.calls) == 1  # second read served from the 15 s cache
    far = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat().replace("+00:00", "Z")
    c.get("/api/trace/graph", params={"since": far})
    assert len(db.calls) == 2  # a different window never shares an entry


def test_trace_graph_error_is_not_cached(monkeypatch):
    db = _FakeDB()
    c = _client(monkeypatch, db)
    since = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    db.fail = True
    assert c.get("/api/trace/graph", params={"since": since}).status_code == 500
    db.fail = False
    r = c.get("/api/trace/graph", params={"since": since})
    assert r.status_code == 200 and r.json()["requests"] == 3 and len(db.calls) == 2


def test_trace_graph_key_includes_workspace_filter(monkeypatch):
    """Shared mode: the key carries the scope suffix (same rule as the sibling routes), so a workspace never reads
    another's entry should the read ever take a filter."""
    src = open(srv.__file__, encoding="utf-8").read()
    # C2: the key is built by the core from the route, query, scope, workspace and run set (read_cache.parts_for)
    assert '_rc("/api/trace/graph", {"window": window}, 15, compute, f=_workspace_runs_filter())' in src
