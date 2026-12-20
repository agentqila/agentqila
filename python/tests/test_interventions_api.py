"""Run interventions (ops slice O5): POST /api/runs/{run_id}/interventions records one supported action (the Rust core
decides which are supported for the run's current state, and whether a notification is within the shared rate limit),
the dashboard audit row first; GET lists them with the verification verdict. Postgres tests run on a scratch database."""
from __future__ import annotations

import json
import re

import pytest

from _scratch_pg import requires_postgres

pytest.importorskip("fastapi")

from context_compiler.dashboard import interventions_api, server  # noqa: E402
from test_delegation_api import _db, dsn  # noqa: E402,F401
from test_stale_runs_api import _root, _span  # noqa: E402
from test_workspace_scope import ws_world  # noqa: E402,F401


def _client(monkeypatch, db, role="admin"):
    from fastapi.testclient import TestClient
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", role)
    return c


def _stalled(dsn, title="TOPSECRET run title"):
    import psycopg
    with psycopg.connect(dsn) as conn:
        r = _root(conn, title=title)
        _span(conn, r, "tool", 20, name="cargo")  # open 20 min > default tool_min 10: possibly stalled
        conn.commit()
    return r


def _count(dsn, sql, *a):
    import psycopg
    with psycopg.connect(dsn) as conn:
        return conn.execute(sql, a).fetchone()[0]


def _capture(monkeypatch, outcome="sent"):
    from context_compiler import stuck_alerts
    sent = []
    monkeypatch.setenv("CC_STUCK_WEBHOOK_URL", "https://hooks.example.com/x")
    monkeypatch.setattr(stuck_alerts, "send_notice",
                        lambda rec, url, kind="webhook", text=None, **k: sent.append((rec, text)) or outcome)
    return sent


@requires_postgres
def test_mark_expected_needs_a_reason_and_an_expiry_and_is_audited_first(dsn, monkeypatch):
    import psycopg
    r = _stalled(dsn)
    c = _client(monkeypatch, _db(dsn))
    url = f"/api/runs/{r}/interventions"
    assert c.post(url, json={"action": "mark_expected"}).json()["error"] == "reason_required"
    assert c.post(url, json={"action": "mark_expected", "reason": "long build", "expires_days": 45}).json()["error"] == "expiry_too_long"
    ok = c.post(url, json={"action": "mark_expected", "reason": "long build", "expires_days": 7})
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["action"] == "mark_expected" and body["verdict"] == "pending" and "expected until" in body["message"]
    # a double submit is one row
    again = c.post(url, json={"action": "mark_expected", "reason": "long build", "expires_days": 7})
    assert again.status_code == 409 and again.json()["error"] == "duplicate"
    with psycopg.connect(dsn) as conn:
        audit = conn.execute("SELECT action, actor, resource_id FROM cc_audit_log WHERE action LIKE 'run_intervention%%' "
                             "ORDER BY id").fetchall()
        rows = conn.execute("SELECT action, actor, expires_at IS NOT NULL, state_seen FROM cc_interventions WHERE run_id = %s",
                            (r,)).fetchall()
    assert len(audit) == 1 and audit[0][0] == "run_intervention_mark_expected" and audit[0][1] == "test" and r in audit[0][2]
    assert rows == [("mark_expected", "test", True, "possibly_stalled")]
    listed = c.get(url).json()["interventions"][0]
    assert listed["action"] == "mark_expected" and listed["verdict"] == "pending" and listed["expired"] is False


@requires_postgres
def test_unsupported_actions_are_refused_and_nothing_is_written(dsn, monkeypatch):
    r = _stalled(dsn)
    monkeypatch.delenv("CC_STUCK_WEBHOOK_URL", raising=False)
    c = _client(monkeypatch, _db(dsn))
    url = f"/api/runs/{r}/interventions"
    for action in ("kill", "cancel_request", "stop_future_calls", "notify_owner"):  # notify: no channel configured
        res = c.post(url, json={"action": action})
        assert res.status_code == 409 and res.json()["error"] == "not_supported", (action, res.text)
    assert c.post(url, json=["x"]).status_code == 400
    assert c.post("/api/runs/not-a-uuid/interventions", json={"action": "notify_owner"}).status_code in (400, 404)
    assert _count(dsn, "SELECT COUNT(*) FROM cc_interventions") == 0


@requires_postgres
def test_notify_is_rate_limited_per_run_before_any_audit_row(dsn, monkeypatch):
    r = _stalled(dsn)
    sent = _capture(monkeypatch)
    c = _client(monkeypatch, _db(dsn))
    codes = [c.post(f"/api/runs/{r}/interventions", json={"action": "notify_owner"}).status_code for _ in range(4)]
    assert codes == [200, 429, 429, 429], codes
    assert len(sent) == 1
    assert _count(dsn, "SELECT COUNT(*) FROM cc_interventions") == 1
    assert _count(dsn, "SELECT COUNT(*) FROM cc_audit_log WHERE action = 'run_intervention_notify_owner'") == 1


@requires_postgres
def test_the_hourly_cap_is_shared_with_the_stuck_alerts(dsn, monkeypatch):
    import psycopg
    r = _stalled(dsn)
    sent = _capture(monkeypatch)
    with psycopg.connect(dsn) as conn:  # the install cap (5/h) already used by stuck-alert notifications
        for i in range(5):
            conn.execute("""INSERT INTO cc_stuck_alerts (dedup_key, detector, workspace_id, root_run_id, run_id, quiet_since,
                            last_seen_at, threshold_min, severity, notified_at, notify_outcome, notify_attempts)
                            VALUES (%s, 'agent', 'ws_default', %s, %s, NOW(), NOW(), 10, 'warn', NOW(), 'sent', 1)""",
                         (f"k{i}", r, r))
        conn.commit()
    res = _client(monkeypatch, _db(dsn)).post(f"/api/runs/{r}/interventions", json={"action": "notify_owner"})
    assert res.status_code == 429 and res.json()["error"] == "rate_limited", res.text
    assert sent == [] and _count(dsn, "SELECT COUNT(*) FROM cc_interventions") == 0


@requires_postgres
def test_the_notice_is_content_free_and_a_failed_send_is_502(dsn, monkeypatch):
    r = _stalled(dsn)
    sent = _capture(monkeypatch, outcome="failed")
    res = _client(monkeypatch, _db(dsn)).post(f"/api/runs/{r}/interventions", json={"action": "notify_owner",
                                                                                  "reason": "ping bob@example.com"})
    assert res.status_code == 502 and res.json()["outcome"] == "failed" and "not delivered" in res.json()["message"]
    rec, text = sent[0]
    blob = json.dumps(rec) + text
    assert r[:8] in text and "Possibly stalled" in text
    assert not re.search(r"\btest\b", blob) and "ws_default" not in blob and "TOPSECRET" not in blob and "nvs@" not in blob
    assert _count(dsn, "SELECT COUNT(*) FROM cc_interventions WHERE outcome = 'failed'") == 1


@requires_postgres
def test_expired_marks_read_as_expired(dsn, monkeypatch):
    import psycopg
    r = _stalled(dsn)
    with psycopg.connect(dsn) as conn:
        conn.execute("INSERT INTO cc_interventions (run_id, action, actor, reason, expires_at, at) VALUES "
                     "(%s, 'mark_expected', 'x', 'r', NOW() - interval '1 day', NOW() - interval '3 days')", (r,))
        conn.commit()
    x = _client(monkeypatch, _db(dsn)).get(f"/api/runs/{r}/interventions").json()["interventions"][0]
    assert x["expired"] is True


@pytest.mark.parametrize("mode", ["standard", "encrypted", "sealed"])
def test_the_reason_is_never_stored_raw(mode):
    raw = "ping bob@example.com key AKIAIOSFODNN7EXAMPLE"
    stored = interventions_api.store_reason(raw, mode)
    assert "bob@example.com" not in (stored or "") and "AKIAIOSFODNN7EXAMPLE" not in (stored or "")


def test_a_reader_without_content_sees_only_the_length():
    assert interventions_api.reason_view("[REDACTED] long build", False) == {"reason": "recorded", "reason_chars": 21}
    assert interventions_api.reason_view("", False) == {"reason": "", "reason_chars": 0}
    assert interventions_api.reason_view("long build", True)["reason"] == "long build"


def test_notify_needs_config_and_reading_needs_read():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    assert ROUTE_PERMISSIONS[("POST", "/api/runs/{run_id}/interventions")] == "config"
    assert ROUTE_PERMISSIONS[("GET", "/api/runs/{run_id}/interventions")] == "read"


@requires_postgres
def test_viewer_403_and_cross_workspace_409_through_the_middleware(ws_world, monkeypatch):  # noqa: F811
    import psycopg
    from _dash import auth, remote_client
    w = ws_world
    sent = _capture(monkeypatch)
    with psycopg.connect(w.dsn) as conn:
        _span(conn, w.sup[0], "tool", 20, name="cargo")
        conn.commit()
    post = lambda who, run, ws: remote_client(w.app).post(  # noqa: E731
        f"/api/runs/{run}/interventions", json={"action": "notify_owner"},
        headers={**auth(w.users[who].token), "X-CC-Workspace": ws})
    assert post("sup", w.sup[0], w.ws_sup).status_code == 403  # a viewer
    res = post("admin", w.sup[0], w.ws_fin)  # a run of another workspace than the request's
    assert res.status_code in (404, 409), res.text
    assert sent == [] and _count(w.dsn, "SELECT COUNT(*) FROM cc_interventions") == 0


@requires_postgres
def test_an_audit_failure_writes_and_sends_nothing(dsn, monkeypatch):
    r = _stalled(dsn)
    sent = _capture(monkeypatch)
    db = _db(dsn)
    monkeypatch.setattr(type(db), "log_audit", lambda self, **k: (_ for _ in ()).throw(RuntimeError("down")))
    res = _client(monkeypatch, db).post(f"/api/runs/{r}/interventions", json={"action": "notify_owner"})
    assert res.status_code == 503 and res.json()["error"] == "audit_unavailable"
    assert sent == [] and _count(dsn, "SELECT COUNT(*) FROM cc_interventions") == 0


@requires_postgres
def test_controls_lists_what_the_run_offers_and_the_privilege_each_needs(dsn, monkeypatch):
    r = _stalled(dsn)
    _capture(monkeypatch)
    c = _client(monkeypatch, _db(dsn))
    d = c.get(f"/api/runs/{r}/controls").json()
    assert d["state"] == "possibly_stalled"
    by = {x["action"]: x for x in d["controls"]}
    assert set(by) == {"notify_owner", "mark_expected", "change_budget"}
    assert by["notify_owner"]["permission"] == "config" and by["notify_owner"]["kind"] == "post"
    assert by["notify_owner"]["rate_limited"] is False
    assert by["change_budget"]["kind"] == "link" and by["change_budget"]["permission"] == "read"
    assert c.post(f"/api/runs/{r}/interventions", json={"action": "notify_owner"}).status_code == 200
    again = {x["action"]: x for x in c.get(f"/api/runs/{r}/controls").json()["controls"]}
    assert again["notify_owner"]["rate_limited"] is True
    monkeypatch.delenv("CC_STUCK_WEBHOOK_URL")
    none = c.get(f"/api/runs/{r}/controls").json()
    assert "notify_owner" not in {x["action"] for x in none["controls"]}
    assert c.get("/api/runs/not-a-uuid/controls").status_code in (400, 404)


def test_the_controls_route_needs_read():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES
    assert ROUTE_PERMISSIONS[("GET", "/api/runs/{run_id}/controls")] == "read"
    assert ("GET", "/api/runs/{run_id}/controls") in ROUTE_SCOPES
