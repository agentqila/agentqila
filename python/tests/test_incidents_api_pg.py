"""Incident routes (I-4) through the real dashboard app (TestClient) on a scratch Postgres database: lists and
filters, the detail with events / runs / what changed, acknowledge and resolve (audited, role-checked, legal steps
only), the badge summary that shows only when the detector is on and has history, and the honest status."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("fastapi")
core = pytest.importorskip("context_compiler._core")
if not hasattr(core, "baseline_lifecycle"):
    pytest.skip("core built before the incident lifecycle", allow_module_level=True)

from context_compiler import incident_store as st  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.scope import ROUTE_SCOPES  # noqa: E402
from context_compiler.incidents_api import ROUTES  # noqa: E402
from _dash import auth, local_client, make_user  # noqa: E402

CONFIG_ROUTES = {("POST", "/api/incidents/{incident_id}/expect"), ("POST", "/api/expectations/{expectation_id}/revoke"),
                 ("POST", "/api/expectations/{expectation_id}/renew")}  # a standing rule that hides detections: admin
H = 3600
NOW = int(time.time())
HIST_SEED = """
insert into cc_llm_usage (created_at, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, latency_ms)
select now() - h * interval '1 hour', 1000, 9000, 100, 500, 800 from generate_series(0, %s * 24) h
"""


def an(series="cache_miss_rate", start=NOW - 5 * H, **kw):
    return {"series": series, "scope": "all", "window_start": start, "window_end": start + H, "observed": 0.4,
            "baseline": 0.05, "mad": 0.01, "robust_z": 9.0, "index": 1, **kw}


def build_app(dsn, monkeypatch):
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    app = server.create_app(dsn)
    return app, {r: make_user(app, r) for r in ("admin", "operator", "viewer")}


@pytest.fixture
def s(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_incapi") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
        monkeypatch.delenv("CC_ANOMALY", raising=False)
        app, users = build_app(dsn, monkeypatch)
        with psycopg.connect(dsn) as c:
            st.record_anomalies(c, [an(), an(series="latency_ms", start=NOW - 30 * H)], NOW,
                                links=lambda a: ["33333333-3333-3333-3333-333333333333"])
        yield SimpleNamespace(app=app, dsn=dsn, c=local_client(app), users=users, h={r: auth(u.token) for r, u in users.items()})


def test_every_route_is_permissioned_and_scoped():
    for key in ROUTES:
        assert key in ROUTE_PERMISSIONS and key in ROUTE_SCOPES, key
        want = "config" if key in CONFIG_ROUTES else "write" if key[0] == "POST" or key[1] == "/api/incidents/owners" else "read"
        assert ROUTE_PERMISSIONS[key] == want, key


def test_list_filter_and_detail(s):
    r = s.c.get("/api/incidents", headers=s.h["viewer"])
    assert r.status_code == 200
    rows = r.json()["incidents"]
    assert {i["series"] for i in rows} == {"cache_miss_rate", "latency_ms"} and all(i["status"] == "open" for i in rows)
    assert s.c.get("/api/incidents?series=latency_ms", headers=s.h["viewer"]).json()["incidents"][0]["series"] == "latency_ms"
    assert s.c.get("/api/incidents?status=resolved", headers=s.h["viewer"]).json()["incidents"] == []
    assert s.c.get("/api/incidents?since=%d" % (NOW - 10 * H), headers=s.h["viewer"]).json()["incidents"][0]["series"] == "cache_miss_rate"
    assert s.c.get("/api/incidents?status=bogus", headers=s.h["viewer"]).status_code == 422
    iid = next(i["id"] for i in rows if i["series"] == "cache_miss_rate")
    d = s.c.get(f"/api/incidents/{iid}", headers=s.h["viewer"]).json()
    assert d["number"] == f"INC-{iid}" and d["events"][0]["kind"] == "opened"
    assert d["runs"] == [{"run_id": "33333333-3333-3333-3333-333333333333", "event_ref": ""}]
    wc = d["what_changed"]
    assert wc["observed"] == 0.4 and wc["baseline_median"] == 0.05 and wc["mad"] == 0.01 and wc["window_end"] - wc["window_start"] == H
    assert "Cache-miss rate" in d["summary"]["what"] and "40.0%" in d["summary"]["what"] and d["summary"]["todo"]
    assert s.c.get("/api/incidents/99999", headers=s.h["viewer"]).status_code == 404
    dets = s.c.get("/api/anomaly/detections", headers=s.h["viewer"]).json()["anomalies"]
    assert len(dets) == 2 and {x["series"] for x in dets} == {"cache_miss_rate", "latency_ms"}


def test_acknowledge_and_resolve_are_audited_role_checked_and_legal_only(s):
    iid = s.c.get("/api/incidents", headers=s.h["viewer"]).json()["incidents"][0]["id"]
    assert s.c.post(f"/api/incidents/{iid}/acknowledge", headers=s.h["viewer"]).status_code == 403  # viewers read only
    r = s.c.post(f"/api/incidents/{iid}/acknowledge", headers=s.h["operator"], json={"note": "on it"})
    assert r.status_code == 200 and r.json()["incident"]["status"] == "acknowledged"
    assert r.json()["incident"]["acknowledged_by"] == s.users["operator"].name
    assert s.c.post(f"/api/incidents/{iid}/acknowledge", headers=s.h["operator"]).status_code == 409  # already acknowledged
    r = s.c.post(f"/api/incidents/{iid}/resolve", headers=s.h["admin"])
    assert r.status_code == 200 and r.json()["incident"]["status"] == "resolved"
    assert [e["kind"] for e in r.json()["incident"]["events"]][-2:] == ["acknowledged", "resolved"]
    assert s.c.post(f"/api/incidents/{iid}/resolve", headers=s.h["admin"]).status_code == 409
    assert s.c.post("/api/incidents/99999/resolve", headers=s.h["admin"]).status_code == 404
    import psycopg
    with psycopg.connect(s.dsn) as c:
        acts = [r[0] for r in c.execute("select action from cc_audit_log where action like 'incident_%' order by id").fetchall()]
    assert "incident_acknowledge" in acts and "incident_resolve" in acts


def test_summary_badge_only_when_detector_on_with_history(s, monkeypatch):
    import psycopg
    r = s.c.get("/api/incidents/summary", headers=s.h["viewer"]).json()
    assert r["detector_on"] is False and r["show_badge"] is False and r["unresolved"] == 2  # counts are real, the badge is not shown
    monkeypatch.setenv("CC_ANOMALY", "on")
    r = s.c.get("/api/incidents/summary", headers=s.h["viewer"]).json()
    assert r["detector_on"] is True and r["has_history"] is False and r["show_badge"] is False  # on, but no usage history yet
    with psycopg.connect(s.dsn) as c:
        c.execute(HIST_SEED, (10,))
        c.commit()
    app2, users2 = build_app(s.dsn, monkeypatch)  # a fresh app: the history answer is cached for a minute
    r = local_client(app2).get("/api/incidents/summary", headers=auth(users2["viewer"].token)).json()
    assert r["show_badge"] is True and r["unresolved"] == 2 and r["by_severity"]["suspected"] == 2


def test_status_is_honest_when_off_and_when_short_of_history(s, monkeypatch):
    r = s.c.get("/api/anomaly/status", headers=s.h["viewer"]).json()
    assert r["on"] is False and r["has_history"] is False and r["core"] == "available"
    assert "Incident detector" in r["how_to_enable"] and "1.57" in r["replay"] and "switched off" in r["why_not_running"]
    short = {x["series"] for x in r["too_little_history"]}
    assert {"tokens_per_request", "cost_per_run", "guard_blocks"} <= short
    assert all(x["title"] for x in r["too_little_history"])
    assert r["tick"].get("last_tick_at") is None  # idle: the checker exists but has not ticked
    monkeypatch.setenv("CC_ANOMALY", "on")
    assert s.c.get("/api/anomaly/status", headers=s.h["viewer"]).json()["on"] is True


def test_ticker_exists_when_writable_and_idles_while_off(monkeypatch):
    monkeypatch.delenv("CC_ANOMALY", raising=False)
    from context_compiler import incidents_api as api
    app = SimpleNamespace(state=SimpleNamespace())
    db = SimpleNamespace(read_only=False, incident_connection=None)
    t = api.start_ticker(app, lambda: db, env={})  # always created; off means idle, no restart to turn it on
    assert t is not None and app.state.anomaly_ticker is t and t.state()["on"] is False
    assert t.due(1000.0) is False
    ro = SimpleNamespace(read_only=True, incident_connection=None)
    assert api.start_ticker(SimpleNamespace(state=SimpleNamespace()), lambda: ro, env={"CC_ANOMALY": "on"}) is None


def test_incidents_are_listed_per_workspace_and_the_default_is_unchanged(s):
    import psycopg
    with psycopg.connect(s.dsn) as c:
        st.record_anomalies(c, [an(series="tool_error_rate", start=NOW - 8 * H)], NOW, ws="w_a")
        st.record_anomalies(c, [an(series="guard_blocks", start=NOW - 9 * H)], NOW, ws="w_b")
        assert {i["series"] for i in st.list_incidents(c)} == {"cache_miss_rate", "latency_ms"}  # Default: as before
        assert {i["series"] for i in st.list_incidents(c, workspaces=["w_a"])} == {"tool_error_rate"}
        assert {i["series"] for i in st.list_incidents(c, workspaces=["w_a", "w_b"])} == {"tool_error_rate", "guard_blocks"}
        assert len(st.list_incidents(c, workspaces=[st.ANY_WORKSPACE])) == 4
        assert st.list_incidents(c, workspaces=[]) == []
        assert st.summary(c)["unresolved"] == 2 and st.summary(c, ["w_a"])["unresolved"] == 1
        assert [a["series"] for a in st.list_anomalies(c, workspaces=["w_b"])] == ["guard_blocks"]
        wa = st.list_incidents(c, workspaces=["w_a"])[0]["id"]
        assert st.get_incident(c, wa) is None  # the Default workspace does not reach another workspace's incident
        assert st.get_incident(c, wa, workspaces=["w_a"])["workspace_id"] == "w_a"


def test_the_routes_follow_the_request_workspace(s):
    import psycopg
    with psycopg.connect(s.dsn) as c:
        st.record_anomalies(c, [an(series="tool_error_rate", start=NOW - 8 * H)], NOW, ws="ws_a")
        wa = st.list_incidents(c, workspaces=["ws_a"])[0]["id"]
    h = s.h["viewer"]

    def series(path, **hh):
        r = s.c.get(path, headers={**h, **hh})
        assert r.status_code == 200, r.text
        return {i["series"] for i in r.json()["incidents"]}
    assert series("/api/incidents") == {"cache_miss_rate", "latency_ms"}
    assert series("/api/incidents", **{"X-CC-Workspace": "ws_a"}) == {"tool_error_rate"}
    assert series("/api/incidents", **{"X-CC-Workspace": "ws_none"}) == set()
    assert s.c.get("/api/incidents/summary", headers={**h, "X-CC-Workspace": "ws_a"}).json()["unresolved"] == 1
    assert s.c.get("/api/incidents/summary", headers=h).json()["unresolved"] == 2
    assert s.c.get(f"/api/incidents/{wa}", headers=h).json()["workspace_id"] == "ws_a"  # by id, from any page
    r = s.c.get("/api/anomaly/detections", headers={**h, "X-CC-Workspace": "ws_a"}).json()["anomalies"]
    assert [a["series"] for a in r] == ["tool_error_rate"]
