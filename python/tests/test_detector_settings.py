"""Incident detector settings are admin-editable: access, env ceiling (narrow only), masked webhook, audit, live ticker."""
import json

import pytest

pytest.importorskip("fastapi")

from context_compiler import anomaly_tick, instance_settings as IS  # noqa: E402
from test_instance_settings_api import FakeDB, _changes, _client, _item  # noqa: E402,F401
from test_instance_settings_api import env  # noqa: E402,F401  (fixture)

DET = ("CC_ANOMALY", "CC_ANOMALY_INTERVAL_S", "CC_ANOMALY_WEBHOOK_URL", "CC_ANOMALY_WEBHOOK_KIND", "CC_INCIDENT_ESCALATE_H")
HOOK = "https://hooks.slack.com/services/T000/B000/SECRETSECRET"


@pytest.fixture
def clean(env):
    for n in DET:
        env.delenv(n, raising=False)
    return env


def test_admin_turns_the_detector_on_and_sets_the_interval(clean):
    c = _client(clean)
    assert c.put("/api/settings/instance/CC_ANOMALY", json={"value": "on"}).status_code == 200
    assert c.put("/api/settings/instance/CC_ANOMALY_INTERVAL_S", json={"value": "600"}).status_code == 200
    assert (_item(c, "CC_ANOMALY")["value"], _item(c, "CC_ANOMALY")["applies"]) == ("on", "live")
    assert _item(c, "CC_ANOMALY")["pending_restart"] is False
    assert anomaly_tick.enabled() is True and anomaly_tick.interval_s() == 600.0
    assert len(_changes(c)) == 2


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_non_admin_cannot_change_any_detector_setting(clean, role):
    c = _client(clean, role=role)
    for n in DET:
        assert c.put(f"/api/settings/instance/{n}", json={"value": "on"}).status_code == 403
        assert c.delete(f"/api/settings/instance/{n}").status_code == 403
    assert c.db.store == {} and _changes(c) == []


@pytest.mark.parametrize("name,value", [
    ("CC_ANOMALY", "yes"), ("CC_ANOMALY_INTERVAL_S", "29"), ("CC_ANOMALY_INTERVAL_S", "86401"),
    ("CC_ANOMALY_INTERVAL_S", "abc"), ("CC_INCIDENT_ESCALATE_H", "-1"), ("CC_INCIDENT_ESCALATE_H", "721"),
    ("CC_ANOMALY_WEBHOOK_KIND", "email"),
    ("CC_ANOMALY_WEBHOOK_URL", "http://hooks.example.com/x"), ("CC_ANOMALY_WEBHOOK_URL", "https://127.0.0.1/x"),
    ("CC_ANOMALY_WEBHOOK_URL", "https://localhost/x"), ("CC_ANOMALY_WEBHOOK_URL", "https://10.0.0.5/x"),
    ("CC_ANOMALY_WEBHOOK_URL", "https://169.254.169.254/latest"), ("CC_ANOMALY_WEBHOOK_URL", "https://u:p@hooks.example.com/x")])
def test_bad_values_are_refused_and_nothing_is_stored(clean, name, value):
    c = _client(clean)
    r = c.put(f"/api/settings/instance/{name}", json={"value": value})
    assert r.status_code == 422 and r.json()["reason"] and c.db.store == {} and _changes(c) == []


def test_escalation_zero_means_never(clean):
    c = _client(clean)
    assert c.put("/api/settings/instance/CC_INCIDENT_ESCALATE_H", json={"value": "0"}).status_code == 200
    assert anomaly_tick.escalate_hours() == 0


def test_env_off_is_a_ceiling_the_admin_cannot_raise(clean):
    clean.setenv("CC_ANOMALY", "off")
    c = _client(clean)
    assert _item(c, "CC_ANOMALY")["locked"] is True
    r = c.put("/api/settings/instance/CC_ANOMALY", json={"value": "on"})
    assert r.status_code == 422 and "installation" in r.json()["reason"] and c.db.store == {}
    assert anomaly_tick.enabled() is False


def test_env_on_may_be_narrowed_to_off(clean):
    clean.setenv("CC_ANOMALY", "on")
    c = _client(clean)
    assert _item(c, "CC_ANOMALY")["value"] == "on" and _item(c, "CC_ANOMALY")["locked"] is False
    assert c.put("/api/settings/instance/CC_ANOMALY", json={"value": "off"}).status_code == 200
    assert anomaly_tick.enabled() is False


def test_env_interval_is_a_minimum_the_admin_may_only_raise(clean):
    clean.setenv("CC_ANOMALY_INTERVAL_S", "120")
    c = _client(clean)
    assert _item(c, "CC_ANOMALY_INTERVAL_S")["value"] == "120"
    r = c.put("/api/settings/instance/CC_ANOMALY_INTERVAL_S", json={"value": "60"})
    assert r.status_code == 422 and c.db.store == {}
    assert c.put("/api/settings/instance/CC_ANOMALY_INTERVAL_S", json={"value": "900"}).status_code == 200
    assert anomaly_tick.interval_s() == 900.0


def test_webhook_is_never_echoed_in_full_or_audited_in_full(clean):
    c = _client(clean)
    assert c.put("/api/settings/instance/CC_ANOMALY_WEBHOOK_URL", json={"value": HOOK}).status_code == 200
    i = _item(c, "CC_ANOMALY_WEBHOOK_URL")
    assert i["value"] == "https://hooks.slack.com/..." and i["has_value"] is True and i["secret"] is True
    token = "B000/SECRETSECRET"  # the bare word SECRET is in other settings' labels (the prompt secret-scan override)
    assert token not in json.dumps(c.get("/api/settings/instance").json())
    assert all(token not in a["detail"] for a in c.db.audit)
    assert anomaly_tick.notifier_target() == (HOOK, "webhook")  # the notifier still gets the real value


def test_clearing_the_webhook_is_audited(clean):
    c = _client(clean)
    c.put("/api/settings/instance/CC_ANOMALY_WEBHOOK_URL", json={"value": HOOK})
    assert c.delete("/api/settings/instance/CC_ANOMALY_WEBHOOK_URL").status_code == 200
    assert _item(c, "CC_ANOMALY_WEBHOOK_URL")["has_value"] is False and len(_changes(c)) == 2


def test_audit_failure_blocks_a_detector_change(clean):
    db = FakeDB()
    db.audit_fails = True
    c = _client(clean, db)
    assert c.put("/api/settings/instance/CC_ANOMALY", json={"value": "on"}).status_code == 503
    assert db.store == {}


class _Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def test_ticker_idles_while_off_then_runs_without_restart(clean):
    clock = _Clock()
    t = anomaly_tick.AnomalyTicker(lambda: None, env=None, clock=clock)
    IS.set_snapshot({})
    assert t.due(clock()) is False and t.state()["on"] is False
    IS.set_snapshot({"CC_ANOMALY": "on", "CC_ANOMALY_INTERVAL_S": "60"})
    assert t.due(clock()) is True and t.state()["on"] is True and t.state()["interval_s"] == 60.0
    t.tick()
    clock.t += 30
    assert t.due(clock()) is False
    clock.t += 31
    assert t.due(clock()) is True
    IS.set_snapshot({"CC_ANOMALY": "on", "CC_ANOMALY_INTERVAL_S": "600"})
    assert t.due(clock()) is False  # the new, slower cadence applies on the next cycle
    IS.set_snapshot({"CC_ANOMALY": "off"})
    clock.t += 5000
    assert t.due(clock()) is False


def test_why_not_running_sentences():
    from context_compiler.incidents_api import why_not_running as w
    assert "core" in w(True, "unavailable", object(), {}, True)
    assert "switched off" in w(False, "available", object(), {}, True)
    assert "did not start" in w(True, "available", None, {}, True)
    assert "failed" in w(True, "available", object(), {"last_error": "OSError"}, True)
    assert "Not enough history" in w(True, "available", object(), {}, False)
    assert w(True, "available", object(), {}, True) is None
