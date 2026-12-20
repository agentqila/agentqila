"""GET /api/overview carries `origin_coverage` through the real route, in local and in shared mode, for the live-shaped counts
(subagent / human / unknown / legacy / script, ended_at set), including a zero unknown rate (a figure, not a missing read)."""
from __future__ import annotations

import uuid
from urllib.parse import quote
from datetime import datetime, timedelta, timezone

import pytest

from _scratch_pg import requires_postgres

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from context_compiler.dashboard import server  # noqa: E402
from test_delegation_api import dsn  # noqa: E402,F401
from test_workspace_scope import _get, ws_world  # noqa: E402,F401


def _runs(conn, spec):
    """spec: {origin: count}; every run ended an hour ago."""
    ids = []
    for origin, n in spec.items():
        for _ in range(n):
            rid = str(uuid.uuid4())
            conn.execute("INSERT INTO cc_runs (run_id, client, title, started_at, ended_at, origin, origin_reason) "
                         "VALUES (%s, 'claude-code', 't', NOW() - interval '90 minutes', NOW() - interval '1 hour', %s, %s)",
                         (rid, origin, "hook" if origin == "unknown" else None))
            ids.append(rid)
    return ids


def _since(hours=24):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def _local_client(dsn, monkeypatch):
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    c = TestClient(server.create_app(dsn), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


@requires_postgres
def test_local_mode_route_returns_origin_coverage_for_the_live_shaped_counts(dsn, monkeypatch):
    import psycopg
    with psycopg.connect(dsn) as conn:
        _runs(conn, {"subagent": 41, "human": 1})          # the live 24 h counts: nothing unknown, so the rate is 0.0
        conn.commit()
    c = _local_client(dsn, monkeypatch)
    r = c.get("/api/overview", params={"since": _since(24)})
    assert r.status_code == 200, r.text
    cov = r.json()["origin_coverage"]
    assert cov is not None, "origin_coverage must be present (a failed read would leave it null)"
    assert cov["by_origin"] == {"subagent": 41, "human": 1} and cov["judged"] == 42 and cov["unknown"] == 0
    assert cov["unknown_rate"] == 0.0 and cov["legacy"] == 0


@requires_postgres
def test_local_mode_route_leaves_legacy_out_and_names_the_reasons(dsn, monkeypatch):
    import psycopg
    with psycopg.connect(dsn) as conn:
        _runs(conn, {"subagent": 662, "legacy": 292, "unknown": 206, "human": 9, "script": 1})   # the live 30 d counts
        conn.commit()
    c = _local_client(dsn, monkeypatch)
    cov = c.get("/api/overview", params={"since": _since(24 * 30)}).json()["origin_coverage"]
    assert cov["total"] == 1170 and cov["legacy"] == 292 and cov["judged"] == 878 and cov["unknown"] == 206
    assert cov["unknown_rate"] == round(206 / 878, 4) and cov["unknown_reasons"] == {"hook": 206}
    # the same figure on a second read (served from the 15 s cache) and with the client filter param ignored by this route
    assert c.get("/api/overview", params={"since": _since(24 * 30)}).json()["origin_coverage"] == cov


@requires_postgres
def test_shared_mode_route_returns_the_workspaces_own_coverage(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    with psycopg.connect(w.dsn) as conn:
        conn.execute("UPDATE cc_runs SET ended_at = NOW() - interval '1 hour', started_at = NOW() - interval '90 minutes', "
                     "origin = 'human' WHERE run_id = %s", (w.fin[0],))
        conn.execute("UPDATE cc_runs SET ended_at = NOW() - interval '1 hour', started_at = NOW() - interval '90 minutes', "
                     "origin = 'unknown', origin_reason = 'hook' WHERE run_id = %s", (w.fin[1],))
        conn.execute("UPDATE cc_runs SET ended_at = NOW() - interval '1 hour', started_at = NOW() - interval '90 minutes', "
                     "origin = 'subagent' WHERE run_id = %s", (w.sup[0],))
        conn.commit()
    fin = _get(w, "fin", "/api/overview?since=" + quote(_since(24)), w.ws_fin)
    assert fin.status_code == 200, fin.text
    cov = fin.json()["origin_coverage"]
    assert cov is not None, "shared mode must carry origin_coverage too"
    assert cov["by_origin"].get("human") == 1 and cov["unknown"] >= 1 and cov["by_origin"].get("subagent") is None  # the fixture's other runs are unclassified
    sup = _get(w, "sup", "/api/overview?since=" + quote(_since(24)), w.ws_sup).json()["origin_coverage"]
    assert sup is not None and sup["by_origin"].get("subagent") == 1 and sup["by_origin"].get("human") is None


@requires_postgres
def test_a_zero_judged_window_answers_n_a_not_a_failure(dsn, monkeypatch):
    import psycopg
    with psycopg.connect(dsn) as conn:
        _runs(conn, {"legacy": 5})
        conn.commit()
    c = _local_client(dsn, monkeypatch)
    cov = c.get("/api/overview", params={"since": _since(24)}).json()["origin_coverage"]
    assert cov is not None and cov["judged"] == 0 and cov["unknown_rate"] is None and cov["legacy"] == 5


@requires_postgres
def test_a_database_without_the_origin_columns_still_answers_coverage(dsn, monkeypatch):
    """A live database the origin migration has not reached: the optional columns read as stand-ins, so the read answers
    (everything unclassified) instead of failing and leaving the Overview tile with no data."""
    import psycopg
    with psycopg.connect(dsn) as conn:
        _runs(conn, {"human": 2, "unknown": 1})
        conn.execute("ALTER TABLE cc_runs DROP COLUMN origin_reason")
        conn.commit()
    c = _local_client(dsn, monkeypatch)
    r = c.get("/api/overview", params={"since": _since(24)})
    assert r.status_code == 200, r.text
    cov = r.json()["origin_coverage"]
    assert cov is not None and cov["total"] == 3 and cov["by_origin"] == {"human": 2, "unknown": 1}
