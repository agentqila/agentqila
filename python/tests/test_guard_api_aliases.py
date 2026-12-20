"""The old /api/guard/* endpoints keep their responses after the rule engine took over (Task 8, Ruling P2).

tests/fixtures/guard_api_before.json holds the responses of the dashboard as it was at the branch base (before the
rules API), captured with FastAPI's TestClient against a fresh database in the throwaway Postgres seeded with the
data below. This test replays the same requests on the same data against the current code and compares: same
shapes, and values equal for the same data (timestamps, which depend on when the test runs, are normalized).

Recapture (only on the code the fixture describes): CC_CAPTURE_GUARD_FIXTURE=1 pytest tests/test_guard_api_aliases.py
"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
FIXTURE = Path(__file__).parent / "fixtures" / "guard_api_before.json"

ROOT = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
CHILD = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
OTHER = "5f6e7d8c-9b0a-4c1d-8e2f-3a4b5c6d7e8f"
REQ = "11111111-2222-4333-8444-555555555555"
_TS_KEYS = ("created_at", "stopped_at", "since")


def normalize(v):
    """Timestamps depend on when the test runs: replaced by a marker (their order is kept by the list order)."""
    if isinstance(v, dict):
        return {k: ("<ts>" if k in _TS_KEYS and isinstance(x, str) else normalize(x)) for k, x in v.items()}
    if isinstance(v, list):
        return [normalize(x) for x in v]
    return v


def seed(dsn: str) -> None:
    """Schema (as the proxy creates it) plus runs, guard events (one older than 30 days), two custom settings
    (one disabled) and a stop request."""
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(dsn, pool_size=1).close()
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO cc_runs (run_id, cost_usd, turns) VALUES (%s, 3.5, 12), (%s, 0.25, 2)",
                     (ROOT, OTHER))
        conn.execute("INSERT INTO cc_runs (run_id, parent_run_id, tool_use_id, cost_usd) VALUES (%s, %s, 't', 1.5)",
                     (CHILD, ROOT))
        rows = [
            (CHILD, ROOT, None, "loop", "warn", "loop msg", 0.0, "50 minutes"),
            (ROOT, ROOT, REQ, "session_usd", "warn", "spend msg", 3.25, "40 minutes"),
            (ROOT, ROOT, None, "stopped", "block", "stopped msg", 0.0, "30 minutes"),
            (OTHER, OTHER, None, "day_usd", "warn", "day msg", 101.5, "20 minutes"),
            (ROOT, ROOT, None, "session_turns", "warn", "old msg", 0.0, "40 days"),
        ]
        for run, root, req, kind, action, msg, usd, ago in rows:
            conn.execute("""INSERT INTO cc_guard_events (created_at, run_id, root_run_id, request_id, kind, action,
                            message, usd) VALUES (NOW() - %s::interval, %s, %s, %s, %s, %s, %s, %s)""",
                         (ago, run, root, req, kind, action, msg, usd))
        conn.execute("INSERT INTO cc_guard_settings (scope, warn, block, enabled) VALUES "
                     "('session_usd', 4, NULL, TRUE), ('loop', NULL, 4, FALSE)")
        conn.execute("INSERT INTO cc_guard_stops (run_id, note) VALUES (%s, 'n')", (ROOT,))
        conn.commit()


#: (name, method, path, json body) in order: reads, then writes and the reads that show their effect.
REQUESTS = [
    ("settings_0", "GET", "/api/guard/settings", None),
    ("events_all", "GET", "/api/guard/events", None),
    ("events_root", "GET", f"/api/guard/events?run={ROOT}", None),
    ("events_child_1", "GET", f"/api/guard/events?run={CHILD}&limit=1", None),
    ("summary_7", "GET", "/api/guard/summary?days=7", None),
    ("summary_30", "GET", "/api/guard/summary?days=30", None),
    ("run_guard_child", "GET", f"/api/runs/{CHILD}/guard", None),
    ("run_guard_root", "GET", f"/api/runs/{ROOT}/guard", None),
    ("run_guard_other", "GET", f"/api/runs/{OTHER}/guard", None),
    ("stops", "GET", "/api/guard/stops", None),
    ("put_turns", "PUT", "/api/guard/settings/session_turns", {"warn": 150, "block": 300, "enabled": True}),
    ("put_bad", "PUT", "/api/guard/settings/session_usd", {"warn": 30, "block": 5}),
    ("settings_1", "GET", "/api/guard/settings", None),
    ("run_guard_child_1", "GET", f"/api/runs/{CHILD}/guard", None),
    ("delete_session_usd", "DELETE", "/api/guard/settings/session_usd", None),
    ("settings_2", "GET", "/api/guard/settings", None),
    ("put_loop", "PUT", "/api/guard/settings/loop", {"warn": 3, "block": None, "enabled": False}),
    ("put_cache", "PUT", "/api/guard/settings/cache_loss_usd", {"warn": 2, "block": 5, "enabled": True}),
    ("settings_3", "GET", "/api/guard/settings", None),
    ("delete_loop", "DELETE", "/api/guard/settings/loop", None),
    ("settings_4", "GET", "/api/guard/settings", None),
]


def capture(client) -> dict:
    out = {}
    for name, method, path, body in REQUESTS:
        r = client.request(method, path, json=body) if body is not None else client.request(method, path)
        out[name] = {"status": r.status_code, "body": normalize(r.json())}
    runs = client.get("/api/runs").json()["runs"]
    out["runs_counts"] = {"status": 200, "body": {r["run_id"]: [r["guard_warnings"], r["guard_blocks"]]
                                                  for r in runs if r["run_id"] in (ROOT, CHILD, OTHER)}}
    return out


@pytest.fixture
def fresh_db(monkeypatch):
    import psycopg
    from context_compiler.dashboard import server
    name = "guard_alias_" + uuid.uuid4().hex[:8]
    with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    dsn = POSTGRES_DSN.rsplit("/", 1)[0] + "/" + name
    dbs = []
    try:
        seed(dsn)
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})

        def make(_dsn):
            dbs.append(server._DashboardDB(dsn))
            return dbs[-1]
        monkeypatch.setattr(server, "_get_db", make)
        yield dsn
    finally:
        for d in dbs:
            d._pool.close()
        with psycopg.connect(POSTGRES_DSN, autocommit=True) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def _client():
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


@requires_postgres
def test_old_guard_endpoints_answer_as_before(fresh_db):
    got = capture(_client())
    if os.environ.get("CC_CAPTURE_GUARD_FIXTURE") == "1":
        FIXTURE.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        pytest.skip("fixture captured")
    want = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert set(got) == set(want)
    for name in want:
        assert _without_added(got[name]) == want[name], name


#: Fields added since the fixture (additive: old clients ignore them): the run Guard strip's limits carry the warn
#: rule's repeat and where its next warning comes (repeat crossing).
ADDED_LIMIT_FIELDS = ("repeat", "next_warn_at")


def _without_added(resp):
    body = resp.get("body") if isinstance(resp, dict) else None
    if not isinstance(body, dict) or not isinstance(body.get("limits"), list):
        return resp
    limits = [{k: v for k, v in lim.items() if k not in ADDED_LIMIT_FIELDS} if isinstance(lim, dict) else lim
              for lim in body["limits"]]
    return {**resp, "body": {**body, "limits": limits}}
