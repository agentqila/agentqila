"""Scheduled alert evaluation and delivery (alert_jobs): Rust transitions persisted, deduplicated outbox, scope-filtered
read and acknowledge/resolve, signed webhook with retries and a dead letter."""
import contextlib
import datetime as dt
import hashlib
import hmac
import json

import psycopg
import pytest
from _scratch_pg import requires_postgres
from test_workspace_api_pg import w, _h  # noqa: F401
from test_delegated_routes_pg import d  # noqa: F401

from context_compiler import alert_jobs as aj

pytestmark = requires_postgres


def _alert(rule, kind, ident, sev="warning", reason="app_stale"):
    return {"rule": rule, "severity": sev, "reason": reason, "subject": {"kind": kind, "id": ident}}


def _patch_views(monkeypatch, d, with_ws2=True):
    def views(conn, org_id, now=None):
        out = [("org", org_id, None, {"alerts": [_alert("budget_threshold", "org", org_id, "critical", "budget_exceeded")]}),
               ("workspace", d.w.ws, d.w.ws, {"alerts": [_alert("application_stale", "application", d.app1)]})]
        if with_ws2:
            out.append(("workspace", d.ws2, d.ws2, {"alerts": [_alert("application_stale", "application", d.app2)]}))
        return out
    monkeypatch.setattr(aj, "_views", views)


def _connect(dsn):
    @contextlib.contextmanager
    def connect():
        with psycopg.connect(dsn) as c:
            yield c
    return connect


def _outbox(dsn):
    with psycopg.connect(dsn) as c:
        return c.execute("SELECT event, channel, status FROM cc_monitor_alert_outbox ORDER BY id").fetchall()


def test_evaluate_dedupe_and_resolve(d, monkeypatch):  # noqa: F811
    _patch_views(monkeypatch, d)
    out = aj.run_once(_connect(d.w.dsn), adapters={})
    assert out["orgs"]["org_default"] == {"open": 3, "seen": 0, "resolved": 0}
    assert len(_outbox(d.w.dsn)) == 3 and all(r == ("opened", "feed", "sent") for r in _outbox(d.w.dsn))
    out = aj.run_once(_connect(d.w.dsn), adapters={})  # same alerts: no new notification
    assert out["orgs"]["org_default"] == {"open": 0, "seen": 3, "resolved": 0}
    assert len(_outbox(d.w.dsn)) == 3
    _patch_views(monkeypatch, d, with_ws2=False)
    out = aj.run_once(_connect(d.w.dsn), adapters={})
    assert out["orgs"]["org_default"] == {"open": 0, "seen": 2, "resolved": 1}
    assert _outbox(d.w.dsn)[-1] == ("resolved", "feed", "sent")


def test_scope_isolation_and_actions(d, monkeypatch):  # noqa: F811
    _patch_views(monkeypatch, d)
    aj.run_once(_connect(d.w.dsn), adapters={})
    c, h = d.w.c, d.h
    every = c.get("/api/monitor/alert-states", headers=h["admin"]).json()["alerts"]
    assert len(every) == 3
    mine = c.get("/api/monitor/alert-states", headers=h["dep"]).json()["alerts"]
    assert [(a["scope_kind"], a["scope_id"]) for a in mine] == [("workspace", d.w.ws)]
    aud = c.get("/api/monitor/alert-states", headers=h["audd"]).json()["alerts"]
    assert {a["scope_id"] for a in aud} <= {d.w.ws, d.d1}
    assert all(a["scope_id"] != d.ws2 for a in aud)
    other = next(a for a in every if a["scope_id"] == d.ws2)
    assert c.post(f"/api/monitor/alert-states/{other['alert_key']}/acknowledge", headers=h["dep"]).status_code == 404
    key = mine[0]["alert_key"]
    if aud:
        assert c.post(f"/api/monitor/alert-states/{key}/acknowledge", headers=h["audd"]).status_code == 403
    r = c.post(f"/api/monitor/alert-states/{key}/acknowledge", json={"expected_version": mine[0]["version"]}, headers=h["dep"])
    assert r.status_code == 200 and r.json()["alert"]["state"] == "acknowledged"
    assert c.post(f"/api/monitor/alert-states/{key}/acknowledge", headers=h["dep"]).json()["error"] == "alert_transition_refused"
    aj.run_once(_connect(d.w.dsn), adapters={})  # still raised: the acknowledgement is kept
    assert next(a for a in c.get("/api/monitor/alert-states", headers=h["admin"]).json()["alerts"]
                if a["alert_key"] == key)["state"] == "acknowledged"
    assert c.post(f"/api/monitor/alert-states/{key}/resolve", headers=h["dep"]).json()["alert"]["state"] == "resolved"
    assert c.get("/api/monitor/alert-states?state=bogus", headers=h["admin"]).status_code == 400


class _Resp:
    status = 204

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Opener:
    def __init__(self, fail=False):
        self.reqs, self.fail = [], fail

    def open(self, req, timeout=None):
        if self.fail:
            raise OSError("down")
        self.reqs.append(req)
        return _Resp()


def test_webhook_signed_retry_and_dead_letter(d, monkeypatch):  # noqa: F811
    from context_compiler import outbound_url
    _patch_views(monkeypatch, d, with_ws2=False)
    monkeypatch.setenv(aj.WEBHOOK_URL_ENV, "https://hooks.example.com/cc")
    monkeypatch.setenv("CC_ALERT_SECRET_HOOK", "s3cret")
    monkeypatch.setattr(outbound_url, "check_outbound_url", lambda url, **k: url)
    ok = _Opener()
    hook = aj.WebhookAdapter("https://hooks.example.com/cc", "env:CC_ALERT_SECRET_HOOK", opener=ok, now=lambda: 1700000000)
    out = aj.run_once(_connect(d.w.dsn), adapters={"webhook": hook})
    assert out["delivery"]["sent"] == 2
    req = ok.reqs[0]
    body = req.data
    want = "sha256=" + hmac.new(b"s3cret", b"1700000000." + body, hashlib.sha256).hexdigest()
    assert req.get_header("X-cc-signature") == want
    payload = json.loads(body)
    assert set(payload) == {"event", "alert_key", "org_id", "scope", "rule", "severity", "reason", "subject", "state",
                            "first_seen", "last_seen"}
    # a failing endpoint: retried with back-off, then a dead letter
    with psycopg.connect(d.w.dsn) as c:
        c.execute("UPDATE cc_monitor_alert_outbox SET status = 'pending', attempts = 0 WHERE channel = 'webhook'")
        c.commit()
    bad = aj.WebhookAdapter("https://hooks.example.com/cc", "env:CC_ALERT_SECRET_HOOK", opener=_Opener(fail=True))
    later = dt.datetime.now(dt.timezone.utc)
    for i in range(aj.MAX_ATTEMPTS):
        later += dt.timedelta(hours=2)
        with psycopg.connect(d.w.dsn) as c:
            aj.deliver(c, {"webhook": bad}, now=later)
            c.commit()
    rows = [r for r in _outbox(d.w.dsn) if r[1] == "webhook"]
    assert rows and all(r[2] == "dead" for r in rows)


def test_webhook_url_refused_by_outbound_rules():
    hook = aj.WebhookAdapter("http://169.254.169.254/latest", "env:CC_ALERT_SECRET_X", opener=_Opener())
    with pytest.raises(aj.DeliveryError) as e:
        hook.send({"x": 1})
    assert str(e.value) == "webhook_url_refused"


def test_interval_option_is_validated_by_the_core():
    assert aj.interval_s({}) == 300
    assert aj.interval_s({aj.INTERVAL_ENV: "120"}) == 120
    assert aj.interval_s({aj.INTERVAL_ENV: "5"}) == 300
    assert aj.interval_s({aj.INTERVAL_ENV: "x"}) == 300
