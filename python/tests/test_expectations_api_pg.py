"""Expectation and owner routes (I-5) through the real dashboard app (TestClient) on a scratch Postgres database: roles,
the preview and the typed confirmation when it cannot be computed, validation, strict audit-before-change, the review
list, revoke and renew, "exceeds expectation" on the incident list, assign with the owner checks and the list filters."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("fastapi")
core = pytest.importorskip("context_compiler._core")
if 3 not in list(getattr(core, "baseline_contract", lambda: [])()):
    pytest.skip("core built before the expectations contract", allow_module_level=True)

from context_compiler import incident_store as st  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from _dash import auth, local_client, make_user  # noqa: E402
from test_incidents_api_pg import HIST_SEED  # noqa: E402

H = 3600
D = 86400
NOW = int(time.time())
T0 = (NOW - 2 * D) - (NOW - 2 * D) % H


def an(series="cache_miss_rate", start=T0, observed=0.4, **kw):
    return {"series": series, "scope": "all", "window_start": start, "window_end": start + H, "observed": observed,
            "baseline": 0.05, "mad": 0.01, "robust_z": 9.0, "index": 1, **kw}


@pytest.fixture
def s(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_expapi") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
        monkeypatch.delenv("CC_ANOMALY", raising=False)
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        app = server.create_app(dsn)
        users = {r: make_user(app, r) for r in ("admin", "operator", "viewer")}
        with psycopg.connect(dsn) as c:
            c.execute(HIST_SEED, (10,))
            c.execute("INSERT INTO cc_principals (principal_id, kind, display_name) VALUES (%s, 'user', 'Op'), ('ana', 'user', 'Ana'), "
                      "('grp_ops', 'group', 'Ops') ON CONFLICT (principal_id) DO UPDATE SET display_name = EXCLUDED.display_name",
                      (users["operator"].name,))  # make_user already registers the operator as a principal named by its id
            c.commit()
            st.record_anomalies(c, [an(), an(series="tool_error_rate", observed=0.5)], NOW)
        yield SimpleNamespace(app=app, dsn=dsn, c=local_client(app), users=users, h={r: auth(u.token) for r, u in users.items()})


def inc(s, series="cache_miss_rate"):
    return next(i for i in s.c.get("/api/incidents", headers=s.h["viewer"]).json()["incidents"] if i["series"] == series)


def audit_rows(s, like):
    import psycopg
    with psycopg.connect(s.dsn) as c:
        return c.execute("select action, resource_id, detail, actor from cc_audit_log where action like %s order by id", (like,)).fetchall()


def expect(s, iid, role="admin", **body):
    return s.c.post(f"/api/incidents/{iid}/expect", headers=s.h[role], json={"reason": "planned load test", **body})


def test_roles_create_revoke_renew_need_config_assign_needs_write_reads_need_read(s):
    iid = inc(s)["id"]
    for role, want in (("viewer", 403), ("operator", 403)):
        assert expect(s, iid, role).status_code == want, role
    assert s.c.post("/api/expectations/1/revoke", headers=s.h["operator"], json={"reason": "x"}).status_code == 403
    assert s.c.post("/api/expectations/1/renew", headers=s.h["operator"], json={"reason": "x", "days": 3}).status_code == 403
    assert s.c.post(f"/api/incidents/{iid}/assign", headers=s.h["viewer"], json={"owner_type": "unassigned"}).status_code == 403
    assert s.c.get("/api/incidents/owners", headers=s.h["viewer"]).status_code == 403
    for path in (f"/api/incidents/{iid}/expect/preview", "/api/expectations"):
        assert s.c.get(path, headers=s.h["viewer"]).status_code == 200, path
    assert s.c.get("/api/incidents/owners", headers=s.h["operator"]).status_code == 200
    assert audit_rows(s, "incident_expect%") == []  # refused requests leave no audit row of a change


def test_preview_is_the_rust_replay_over_the_stored_history(s):
    iid = inc(s)["id"]
    p = s.c.get(f"/api/incidents/{iid}/expect/preview", headers=s.h["viewer"]).json()
    assert p["computable"] is True and p["days"] == 30 and p["history_buckets"] > 100, p
    assert {"detections", "detections_suppressed", "incidents", "incidents_suppressed", "detections_exceeding"} <= set(p)
    assert p["band"]["limit"] == pytest.approx(0.6) and p["band"]["days"] == 30 and p["band"]["side"] == "above"
    p2 = s.c.get(f"/api/incidents/{iid}/expect/preview?days=60&cap_factor=2&window_days=0,1&start_hour=9&end_hour=17", headers=s.h["viewer"]).json()
    assert p2["band"]["days"] == 60 and p2["band"]["limit"] == pytest.approx(0.8) and p2["band"]["window"]["start_hour"] == 9
    assert s.c.get(f"/api/incidents/{iid}/expect/preview?days=500", headers=s.h["viewer"]).status_code == 422
    assert s.c.get(f"/api/incidents/{iid}/expect/preview?cap_factor=9", headers=s.h["viewer"]).json()["error"] == "bad_cap"
    assert s.c.get("/api/incidents/99999/expect/preview", headers=s.h["viewer"]).status_code == 404


def test_create_records_the_rule_the_audit_row_and_resolves_the_incident(s):
    i = inc(s)
    r = expect(s, i["id"])
    assert r.status_code == 200, r.text
    e = r.json()["expectation"]
    assert e["existing"] is False and e["reason"] == "planned load test" and e["created_by"] == s.users["admin"].name
    assert e["expires_at"] - e["created_at"] == pytest.approx(30 * D, abs=10) and r.json()["preview"]["computable"] is True
    assert s.c.get(f"/api/incidents/{i['id']}", headers=s.h["viewer"]).json()["status"] == "resolved"
    a = audit_rows(s, "incident_expect_create")
    assert len(a) == 1 and a[0][1] == f"INC-{i['id']}" and "planned load test" in a[0][2] and a[0][3] == s.users["admin"].name
    again = expect(s, i["id"])  # a double click: the same rule, no second row, and no second audit row of a new rule
    assert again.status_code == 200 and again.json()["expectation"]["existing"] is True and again.json()["expectation"]["id"] == e["id"]
    assert len(audit_rows(s, "incident_expect_create")) == 2  # the second click is audited as an attempt; it changed nothing
    import psycopg
    with psycopg.connect(s.dsn) as c:
        assert c.execute("select count(*) from cc_run_expectations").fetchone()[0] == 1
    lst = s.c.get("/api/expectations", headers=s.h["viewer"]).json()
    assert [x["id"] for x in lst["expectations"]] == [e["id"]] and lst["expectations"][0]["days_left"] == 30
    assert lst["expectations"][0]["needs_review"] is False and lst["warn_days"] == 7
    assert s.c.get("/api/incidents/summary", headers=s.h["viewer"]).json()["expectations_in_force"] == 1


def test_validation_and_unknown_incident(s):
    iid = inc(s)["id"]
    assert expect(s, iid, days=181).json()["error"] == "bad_days"
    assert expect(s, iid, days=0).status_code == 422
    assert expect(s, iid, cap_factor=9).json()["error"] == "bad_cap"
    assert expect(s, iid, window={"days": [9], "start_hour": 1, "end_hour": 2}).json()["error"] == "bad_window"
    r = s.c.post(f"/api/incidents/{iid}/expect", headers=s.h["admin"], json={"reason": "  "})
    assert r.status_code == 422 and r.json()["error"] == "reason_required"
    assert expect(s, 99999).status_code == 404
    assert expect(s, iid, days=180).status_code == 200  # the maximum is allowed
    assert s.c.get(f"/api/incidents/{iid}", headers=s.h["viewer"]).json()["status"] == "resolved"


def test_a_preview_that_cannot_be_computed_needs_the_typed_confirmation(s):
    iid = inc(s, "tool_error_rate")["id"]  # no tool decisions are stored: there is nothing to replay
    p = s.c.get(f"/api/incidents/{iid}/expect/preview", headers=s.h["viewer"]).json()
    assert p["computable"] is False and p["why"]
    r = expect(s, iid)
    assert r.status_code == 409 and r.json()["error"] == "preview_not_computable" and r.json()["confirm_text"] == "EXPECTED"
    assert expect(s, iid, confirm_text="yes").status_code == 409
    assert audit_rows(s, "incident_expect_create") == []  # nothing audited, nothing changed
    assert s.c.get("/api/expectations", headers=s.h["viewer"]).json()["expectations"] == []
    ok = expect(s, iid, confirm_text="EXPECTED")
    assert ok.status_code == 200 and ok.json()["preview"]["computable"] is False


def test_audit_comes_first_and_a_failed_audit_changes_nothing(s, monkeypatch):
    i = inc(s)
    iid = i["id"]
    boom = lambda self, *a, **k: (_ for _ in ()).throw(RuntimeError("audit down"))  # noqa: E731
    monkeypatch.setattr(server._DashboardDB, "log_audit", boom)
    r = expect(s, iid)
    assert r.status_code == 503 and "nothing was changed" in r.json()["error"]
    assert s.c.post(f"/api/incidents/{iid}/assign", headers=s.h["operator"], json={"owner_type": "user", "owner_id": "ana"}).status_code == 503
    monkeypatch.undo()
    assert s.c.get("/api/expectations", headers=s.h["viewer"]).json()["expectations"] == []
    assert s.c.get(f"/api/incidents/{iid}", headers=s.h["viewer"]).json()["status"] == "open"
    assert s.c.get(f"/api/incidents/{iid}", headers=s.h["viewer"]).json()["owner_type"] == "unassigned"
    e = expect(s, iid).json()["expectation"]
    monkeypatch.setattr(server._DashboardDB, "log_audit", boom)
    assert s.c.post(f"/api/expectations/{e['id']}/revoke", headers=s.h["admin"], json={"reason": "x"}).status_code == 503
    assert s.c.post(f"/api/expectations/{e['id']}/renew", headers=s.h["admin"], json={"reason": "x", "days": 3}).status_code == 503
    monkeypatch.undo()
    assert [x["status"] for x in s.c.get("/api/expectations?include_ended=true", headers=s.h["viewer"]).json()["expectations"]] == ["in_force"]


def test_revoke_and_renew_need_a_reason_and_are_audited(s):
    e = expect(s, inc(s)["id"]).json()["expectation"]
    path = f"/api/expectations/{e['id']}"
    assert s.c.post(path + "/revoke", headers=s.h["admin"], json={}).json()["error"] == "reason_required"
    assert s.c.post(path + "/renew", headers=s.h["admin"], json={"reason": "x"}).json()["error"] == "bad_days"
    assert s.c.post(path + "/renew", headers=s.h["admin"], json={"reason": "x", "days": 181}).json()["error"] == "bad_days"
    assert s.c.post(path + "/renew", headers=s.h["admin"], json={"reason": " ", "days": 5}).json()["error"] == "reason_required"
    r = s.c.post(path + "/renew", headers=s.h["admin"], json={"reason": "test ends early", "days": 5})
    assert r.status_code == 200 and r.json()["expectation"]["expires_at"] - time.time() < 6 * D
    row = s.c.get("/api/expectations", headers=s.h["viewer"]).json()["expectations"][0]
    assert row["needs_review"] is True and row["days_left"] <= 5  # shown for review before it lapses
    r = s.c.post(path + "/revoke", headers=s.h["admin"], json={"reason": "no longer planned"})
    assert r.status_code == 200 and r.json()["expectation"]["revoke_reason"] == "no longer planned"
    assert s.c.post(path + "/revoke", headers=s.h["admin"], json={"reason": "again"}).json()["expectation"]["already_revoked"] is True
    assert s.c.post("/api/expectations/99999/revoke", headers=s.h["admin"], json={"reason": "x"}).status_code == 404
    assert s.c.get("/api/expectations", headers=s.h["viewer"]).json()["expectations"] == []
    assert [x["status"] for x in s.c.get("/api/expectations?include_ended=true", headers=s.h["viewer"]).json()["expectations"]] == ["revoked"]
    acts = [a[0] for a in audit_rows(s, "incident_expect%")]
    assert acts[:2] == ["incident_expect_create", "incident_expect_edit"] and acts.count("incident_expect_revoke") == 3  # the 404 one is audited before the store refuses


def test_suppressed_detections_are_stored_and_a_larger_one_exceeds_the_expectation(s):
    import psycopg
    i = inc(s)
    e = expect(s, i["id"]).json()["expectation"]
    with psycopg.connect(s.dsn) as c:
        assert st.record_anomalies(c, [an(start=T0 + 3 * H, observed=0.55)], NOW) == []
        n = st.record_anomalies(c, [an(start=T0 + 6 * H, observed=0.9)], NOW)
        assert [x["kind"] for x in n] == ["opened"]
    dets = {round(d["observed"], 2): d for d in s.c.get("/api/anomaly/detections", headers=s.h["viewer"]).json()["anomalies"]
            if d["series"] == "cache_miss_rate"}
    assert dets[0.55]["state"] == "suppressed" and dets[0.55]["suppressed_by"] == e["id"] and dets[0.55]["incident_id"] is None
    assert dets[0.9]["exceeds_by"] == e["id"] and dets[0.9]["state"] == "attached"
    rows = [x for x in s.c.get("/api/incidents", headers=s.h["viewer"]).json()["incidents"] if x["series"] == "cache_miss_rate"]
    new = next(x for x in rows if x["status"] == "open")
    assert new["exceeds_expectation"] is True and new["exceeds_expectation_id"] == e["id"]
    row = s.c.get("/api/expectations", headers=s.h["viewer"]).json()["expectations"][0]
    assert row["matched"] == 1 and row["suppressed_incidents"] == 1 and row["exceeded"] == 1 and row["last_matched_at"]


def test_assign_checks_the_owner_audits_and_filters(s):
    a, b = inc(s), inc(s, "tool_error_rate")
    op = s.users["operator"].name
    r = s.c.post(f"/api/incidents/{a['id']}/assign", headers=s.h["operator"], json={"owner_type": "user", "owner_id": "me", "note": "mine"})
    assert r.status_code == 200 and r.json()["incident"]["owner_id"] == op and r.json()["incident"]["owner_name"] == "Op"
    assert [e["kind"] for e in r.json()["incident"]["events"]].count("assigned") == 1
    assert s.c.post(f"/api/incidents/{a['id']}/assign", headers=s.h["operator"], json={"owner_type": "user", "owner_id": op}).status_code == 200
    got = s.c.get(f"/api/incidents/{a['id']}", headers=s.h["viewer"]).json()
    assert [e["kind"] for e in got["events"]].count("assigned") == 1  # idempotent
    mine = s.c.get("/api/incidents?owner=me", headers=s.h["operator"]).json()["incidents"]
    assert [x["id"] for x in mine] == [a["id"]]
    assert [x["id"] for x in s.c.get("/api/incidents?owner=unassigned", headers=s.h["operator"]).json()["incidents"]] == [b["id"]]
    assert s.c.get("/api/incidents?owner=everyone", headers=s.h["operator"]).status_code == 422
    for body, code, status in (({"owner_type": "user", "owner_id": "nobody"}, "owner_not_found", 422),
                               ({"owner_type": "user", "owner_id": "grp_ops"}, "owner_not_found", 422),
                               ({"owner_type": "robot", "owner_id": "x"}, "bad_owner_type", 422),
                               ({"owner_type": "user", "owner_id": ""}, "bad_owner", 422)):
        r = s.c.post(f"/api/incidents/{b['id']}/assign", headers=s.h["operator"], json=body)
        assert (r.status_code, r.json()["error"]) == (status, code), body
    assert s.c.post(f"/api/incidents/{b['id']}/assign", headers=s.h["operator"], json={"owner_type": "group", "owner_id": "grp_ops"}).status_code == 200
    assert s.c.post("/api/incidents/99999/assign", headers=s.h["operator"], json={"owner_type": "unassigned"}).status_code == 404
    owners = s.c.get("/api/incidents/owners", headers=s.h["operator"]).json()["owners"]
    assert {"id": "ana", "kind": "user", "name": "Ana"} in owners and {"id": "grp_ops", "kind": "group", "name": "Ops"} in owners
    assert set(owners[0]) == {"id", "kind", "name"}  # names and ids only
    s.c.post(f"/api/incidents/{b['id']}/resolve", headers=s.h["operator"])
    assert s.c.post(f"/api/incidents/{b['id']}/assign", headers=s.h["operator"], json={"owner_type": "user", "owner_id": "ana"}).status_code == 409
    acts = audit_rows(s, "incident_assign")
    assert len(acts) >= 3 and acts[0][1] == f"INC-{a['id']}" and "mine" in acts[0][2]


def test_an_escalated_incident_says_so_on_the_list(s):
    import psycopg
    i = inc(s)
    with psycopg.connect(s.dsn) as c:
        c.execute("UPDATE cc_incidents SET created_at = NOW() - interval '30 hours'")
        c.commit()
        assert len(st.escalate_unacknowledged(c, NOW, 24)) == 2
    assert inc(s)["escalated"] is True
    ev = s.c.get(f"/api/incidents/{i['id']}", headers=s.h["viewer"]).json()["events"]
    assert [e["kind"] for e in ev].count("escalation") == 1
