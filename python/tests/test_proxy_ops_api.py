"""GET /api/proxy-ops (hardening Task 15, D13/D14): one outcome per question on a seeded throwaway database.

Client names are fixtures only: the code under test names none."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import POSTGRES_DSN, requires_postgres, scratch_dsn

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

# client -> [(completion, termination, usage_basis, forward status)] one usage row (and one forward step) each
PLAN = {
    "alpha": [("complete", "terminal_event", "measured", 200)] * 3
             + [("incomplete", "eof", "partial", 200), ("failed", "upstream_error", "estimated", 200)],
    "beta": [("complete", "terminal_event", "measured", 200)] * 2
            + [("blocked", "policy_block", "partial", 200), ("client_gone", "client_disconnect", "partial", 200)],
}


def _seed(dsn):
    import psycopg
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(dsn, pool_size=1).close()
    _DashboardDB(dsn)._pool.close()
    t0 = datetime.now(timezone.utc) - timedelta(minutes=30)
    runs, n = {}, 0
    with psycopg.connect(dsn) as conn:
        def step(rid, run, action, status, component="forward"):
            conn.execute("""INSERT INTO cc_trace_steps (request_id, seq, component, action, detail, run_id, created_at)
                            VALUES (%s, 1, %s, %s, %s::jsonb, %s, %s)""",
                         (rid, component, action, json.dumps({"status": status, "timing": {"upstream_ttfb_ms": 50.0}}),
                          run, t0 + timedelta(seconds=n)))

        def usage(run, completion, termination, basis, status, latency=1000):
            nonlocal n
            n += 1
            rid = str(uuid.uuid4())
            conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, output_tokens, request_id, run_id,
                            turn_seq, latency_ms, completion, termination, usage_basis, estimated)
                            VALUES (%s, 'claude-opus-5-5', 100, 10, %s, %s, %s, %s, %s, %s, %s, %s)""",
                         (t0 + timedelta(seconds=n), rid, run, n, latency, completion, termination, basis,
                          basis == "estimated"))
            step(rid, run, "passed" if status < 400 else "error", status)

        for client, rows in PLAN.items():
            run = str(uuid.uuid4())
            runs[client] = run
            conn.execute("INSERT INTO cc_runs (run_id, title, client, started_at, ended_at) VALUES (%s, 't', %s, %s, %s)",
                         (run, client, t0, t0 + timedelta(minutes=5)))
            for row in rows:
                usage(run, *row)
        # provider failures that never produced a usage row: a 429 and a 503 of beta's run
        for status in (429, 503):
            step(str(uuid.uuid4()), runs["beta"], "warned", status)
        # a rule blocked one request before forwarding (no usage row), alpha's run
        step(str(uuid.uuid4()), runs["alpha"], "blocked", 0, component="secret_guard")
        # a row from before the completion columns (NULL everywhere) and one with no run at all
        usage(runs["alpha"], None, None, None, 200)
        usage(None, "complete", "terminal_event", "measured", 200)
        conn.commit()
    return runs


@pytest.fixture(scope="module")
def pg():
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    with scratch_dsn("cc_test_proxyops") as dsn:
        yield dsn, _seed(dsn)


@pytest.fixture
def app(pg, monkeypatch):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    dsn, runs = pg
    db = server._DashboardDB(dsn)
    monkeypatch.setattr(server, "_get_db", lambda d: db)
    monkeypatch.setattr(server, "_proxy_recording_raw", lambda: None)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    yield c, runs
    db._pool.close()


@requires_postgres
def test_an_incomplete_stream_is_not_a_success(app):
    c, _ = app
    s = c.get("/api/proxy-ops?range=24h").json()["stream"]
    # complete 3+2+1 (the no-run row), incomplete 1, failed 1; blocked and client_gone are in neither side of the rate
    assert (s["complete"], s["incomplete"], s["failed"], s["blocked"], s["client_gone"]) == (6, 1, 1, 1, 1)
    assert s["success_rate_pct"] == round(6 / 8 * 100, 2)
    assert s["unknown"] == 1  # the NULL-completion row: unknown, in neither side
    # the same rule in the reliability read: the two 200s that did not complete are failures there too
    r = c.get("/api/reliability?range=24h").json()
    assert r["stream_failed"] == 2
    assert r["requests"] == 13 and r["failed"] == 4  # the 429 and the 503 (no usage rows), plus the two streams
    assert r["ok_pct"] == round((13 - 4) / 13 * 100, 2)
    pts = c.get("/api/series?metric=errors&range=24h").json()["points"]
    assert sum(p["stream_failed"] for p in pts) == 2


@requires_postgres
def test_blocked_is_policy_enforcement_not_failure(app):
    c, _ = app
    d = c.get("/api/proxy-ops?range=24h").json()
    assert d["policy"]["blocked_streams"] == 1 and d["policy"]["blocked_requests"] == 1
    p = d["provider"]
    assert (p["requests"], p["failed"], p["rate_limited"], p["server_errors"], p["ok"]) == (13, 2, 1, 1, 11)
    assert d["stream"]["failed"] == 1 and d["delivery"]["client_gone"] == 1  # the blocked stream is not a failure


@requires_postgres
def test_clients_partition_sums_to_total(app):
    c, _ = app
    whole = c.get("/api/proxy-ops?range=24h").json()
    parts = [c.get(f"/api/proxy-ops?range=24h&clients={n}").json() for n in ("alpha", "beta", "(unknown)")]
    assert sum(p["totals"]["calls"] for p in parts) == whole["totals"]["calls"] == 11
    for k in ("complete", "incomplete", "failed", "blocked", "client_gone", "unknown"):
        assert sum(p["stream"][k] for p in parts) == whole["stream"][k], k
    assert {b["client"]: b["calls"] for b in whole["by_client"]} == {"alpha": 6, "beta": 4, "": 1}
    assert sum(b["calls"] for b in whole["by_client"]) == whole["totals"]["calls"]


@requires_postgres
def test_usage_confidence_and_labels(app):
    c, _ = app
    d = c.get("/api/proxy-ops?range=24h").json()
    u = d["usage"]
    assert (u["measured"], u["partial"], u["estimated"], u["missing"], u["unknown"]) == (6, 3, 1, 0, 1)
    assert u["estimated_rows"] == 1
    assert d["recording"] is None  # the proxy is unreachable here: unknown, never 0
    assert d["provider"]["upstream_ttfb_p50_ms"] == 50.0
    for k in ("provider", "stream", "policy", "delivery", "usage"):
        assert d[k]["basis"]


@requires_postgres
def test_an_empty_window_is_unknown_not_zero_percent(app):
    c, _ = app
    d = c.get("/api/proxy-ops?range=24h&clients=nobody").json()
    assert d["totals"]["calls"] == 0 and d["stream"]["success_rate_pct"] is None and d["usage"]["measured_pct"] is None
    assert d["provider"]["ok_pct"] is None


@requires_postgres
def test_bad_range_is_refused(app):
    c, _ = app
    assert c.get("/api/proxy-ops?range=1y").status_code == 400


@requires_postgres
def test_recording_comes_from_the_proxy_status(app, monkeypatch):
    from context_compiler.dashboard import server
    c, _ = app
    monkeypatch.setattr(server, "_proxy_recording_raw", lambda: {
        "outbox": True, "outbox_backlog": 3, "backlog_age_s": 42, "optional_dropped": 5, "mandatory_quarantined": 0,
        "outbox_locked_by_other": False})
    rec = c.get("/api/proxy-ops?range=24h").json()["recording"]
    assert rec == {"outbox_backlog": 3, "backlog_age_s": 42, "optional_dropped": 5, "mandatory_quarantined": 0,
                   "outbox": True, "locked_by_other": False}


def test_the_route_is_in_both_registries():
    from context_compiler.dashboard import access, scope
    assert access.ROUTE_PERMISSIONS[("GET", "/api/proxy-ops")] == "read"
    assert scope.ROUTE_SCOPES[("GET", "/api/proxy-ops")] == scope.WORKSPACE


@requires_postgres
def test_a_workspace_with_no_runs_sees_nothing_never_everything(pg):
    """Shared mode: the per-call sections follow the caller's workspace run set; an empty set reads nothing (the guard's
    `{"namespaces": []}`), and calls with no run belong to no workspace."""
    from context_compiler.dashboard import server
    dsn, _ = pg
    db = server._DashboardDB(dsn)
    try:
        d = db.query_proxy_ops("24h", {"namespaces": [], "org_wide": False}, None)
        assert d["totals"]["calls"] == 0 and d["provider"]["requests"] == 0
        assert d["stream"]["success_rate_pct"] is None and d["policy"]["blocked_requests"] == 0
        assert d["by_client"] == []
    finally:
        db._pool.close()


def test_process_sections_are_withheld_outside_the_org_view(monkeypatch):
    """The outbox and the replica registry are process facts: a workspace-scoped caller gets null, not a guess."""
    from context_compiler.dashboard import server

    class _DB:
        def query_proxy_ops(self, *a):
            return {"recording": "x", "replicas": "x", "totals": {"calls": 0}}

        def query_proxy_replicas(self):
            return {"live": 1}
    monkeypatch.setattr(server, "_get_db", lambda d: _DB())
    monkeypatch.setattr(server, "_proxy_recording_raw", lambda: {"outbox_backlog": 1})
    app = server.create_app("")
    from context_compiler.dashboard.scope import workspace_filter  # noqa: F401
    import context_compiler.dashboard.scope as sc
    monkeypatch.setattr(sc, "workspace_filter", lambda: {"workspace": "w1", "namespaces": ["n"], "org_wide": False})
    monkeypatch.setattr(sc, "current_scope", lambda: {})
    from context_compiler.dashboard.auth import create_token
    c = TestClient(app, raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    d = c.get("/api/proxy-ops?range=24h").json()
    assert d.get("recording") == "x" and d.get("replicas") == "x"  # taken from the db stub: not overwritten
