"""GET /api/quality-monitor and the admin re-enable through the real app (TestClient) over a scratch Postgres: the
view, the permission split (read for the view, config for the re-enable), the audit row, and the table classification."""
from __future__ import annotations

import json
import time

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from _scratch_pg import requires_postgres, scratch_dsn  # noqa: E402
from test_dashboard_access import auth, make_user, remote_client  # noqa: E402


def test_routes_are_classified():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES, ORG, WORKSPACE
    assert ROUTE_PERMISSIONS[("GET", "/api/quality-monitor")] == "read"
    assert ROUTE_SCOPES[("GET", "/api/quality-monitor")] == WORKSPACE
    k = ("POST", "/api/quality-monitor/{feature}/reenable")
    assert ROUTE_PERMISSIONS[k] == "config" and ROUTE_SCOPES[k] == ORG


def test_tables_are_classified_for_row_level_security():
    from context_compiler.rls import TENANCY
    assert TENANCY["cc_quality_signals"] == "direct" and TENANCY["cc_feature_switches"] == "platform"


@requires_postgres
def test_view_and_admin_reenable_over_the_real_app(monkeypatch):
    import psycopg
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    from context_compiler.metrics.postgres import SCHEMA_SQL, UPSERT_QUALITY_SIGNALS_SQL
    with scratch_dsn("cc_qapi") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            w = int(time.time()) // 3600 * 3600
            base = {"window_start": w, "scope": "workspace", "workspace_id": "", "run_id": "", "feature": "stale_truncate",
                    "requests": 400, "retries": 0, "calls": 400, "refetch": 0, "results": 400, "errors": 0, "cuts": 0,
                    "cost_units": 0}
            c.execute(UPSERT_QUALITY_SIGNALS_SQL, {**base, "arm": "MAIN", "rework": 160})
            c.execute(UPSERT_QUALITY_SIGNALS_SQL, {**base, "arm": "CANARY", "rework": 40})
            c.execute("INSERT INTO cc_feature_switches (feature, workspace_id, state, reason, detail, tripped_at) "
                      "VALUES ('stale_truncate', '', 'tripped', 'rework_worse', %s::jsonb, NOW())",
                      (json.dumps({"mode": "on", "canary_pct": 5.0}),))
        audits = []

        class Pool:
            def connection(self):
                return psycopg.connect(dsn, autocommit=True)

        class DB:
            read_only = False
            _pool = Pool()

            def alert_job_connection(self):
                raise RuntimeError("no database")

            def quality_switch_connection(self):
                import contextlib
                return contextlib.nullcontext(psycopg.connect(dsn, autocommit=True))

            def reap_stale_spans(self, *a, **k):
                return 0

            def log_audit(self, action, resource_id, ip_address, user_agent, *, actor, detail=""):
                audits.append((action, resource_id, actor))
        monkeypatch.setattr(server, "_get_db", lambda d: DB())
        monkeypatch.setenv("CC_STALE_TRUNCATE", "on")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app("")
        users = {r: make_user(app, r) for r in ("viewer", "operator", "admin")}

        def client(role):
            c = remote_client(app)
            c.headers.update(auth(users[role].token))
            return c

        v = client("viewer").get("/api/quality-monitor").json()["features"][0]
        assert v["state"] == "tripped" and v["trip"]["reason"] == "rework_worse" and v["canary_pct"] == 5.0
        assert v["comparison"]["verdict"] == "worse" and v["arms"]["MAIN"]["rework"] == 160
        m = next(x for x in v["comparison"]["metrics"] if x["name"] == "rework")
        assert m["n_main"] == 400 and m["cmp"]["delta_pts"] == pytest.approx(30.0)
        assert client("viewer").post("/api/quality-monitor/stale_truncate/reenable").status_code == 403
        assert client("operator").post("/api/quality-monitor/stale_truncate/reenable").status_code == 403
        assert client("admin").post("/api/quality-monitor/other/reenable").status_code == 404
        r = client("admin").post("/api/quality-monitor/stale_truncate/reenable")
        assert r.status_code == 200 and r.json()["reenabled"] is True
        assert ("quality_reenable", "stale_truncate", users["admin"].name) in audits
        v = client("viewer").get("/api/quality-monitor").json()["features"][0]
        assert v["state"] == "on" and v["trip"] is None and v["reset"]["by"] == users["admin"].name
        assert client("admin").post("/api/quality-monitor/stale_truncate/reenable").json()["reenabled"] is False
