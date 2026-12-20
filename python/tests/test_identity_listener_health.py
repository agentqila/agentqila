"""Revocation safety (proxy hardening, goal 3): the auth listener's health is visible without a secret, in
/__cc_status.attribution.listener and in `agentqila doctor` (check `identity.listener`). No database here: the listener's
connection loop is replaced by a fake; the end-to-end revocation tests are in test_proxy_revocation_safety_pg.py."""
from __future__ import annotations

import json
import time

import pytest

import proxy_session as ps
from context_compiler import doctor, identity

from test_doctor import FakeHttp, gatherer, healthy_http, healthy_status, run


class _Conn:
    def __init__(self):
        self.sql = []

    def execute(self, sql, params=None):
        self.sql.append(sql)


class QuietListener(identity.AuthListener):
    """An AuthListener whose background loop never connects: the test drives `_keepalive`, `_serve`'s bookkeeping and
    the loss path by hand."""

    def _run(self):
        return None


@pytest.fixture
def listener():
    cleared = []
    lst = QuietListener("postgresql://never-used/x", "px_test", lambda: cleared.append(1), health_s=5.0)
    lst.cleared = cleared
    yield lst
    lst.close()


def test_a_new_listener_is_unhealthy_with_no_episode_yet(listener):
    h = listener.health()
    since = h.pop("seconds_since_healthy")
    assert h == {"healthy": False, "seconds_since_ok": None, "seconds_since_notify": None, "unhealthy_episodes": 0,
                 "connects": 0, "notifications": 0}
    assert 0 <= since < 1.0  # never healthy yet: counted from when the listener started


def test_seconds_since_healthy_survives_a_lost_connection(listener):
    listener._keepalive(_Conn())
    listener._healthy_at = time.monotonic() - 70.0  # the last healthy keepalive began 70 s ago
    listener._ok_at = listener._healthy_at
    listener._lost()
    h = listener.health()
    assert h["seconds_since_ok"] is None and h["seconds_since_healthy"] >= 70.0
    listener._keepalive(_Conn())
    assert listener.health()["seconds_since_healthy"] < 1.0


def test_keepalive_makes_it_healthy_and_a_stale_spell_counts_one_episode(listener):
    conn = _Conn()
    listener._keepalive(conn)
    h = listener.health()
    assert h["healthy"] is True and 0 <= h["seconds_since_ok"] < 1.0 and h["unhealthy_episodes"] == 0
    listener._ok_at = time.monotonic() - 6.0  # no keepalive for longer than health_s: unhealthy
    h = listener.health()
    assert h["healthy"] is False and h["seconds_since_ok"] >= 6.0
    listener._keepalive(conn)  # recovered on the same connection: the cache is cleared first, one episode counted
    assert listener.health()["healthy"] is True and listener.health()["unhealthy_episodes"] == 1
    assert len(listener.cleared) == 2  # the first keepalive (never healthy) and the recovery both cleared


def test_a_lost_connection_counts_one_episode(listener):
    listener._keepalive(_Conn())
    listener._lost()
    h = listener.health()
    assert h["healthy"] is False and h["seconds_since_ok"] is None and h["unhealthy_episodes"] == 1
    listener._lost()  # already unhealthy: not another episode
    assert listener.health()["unhealthy_episodes"] == 1


def test_a_notification_is_timed(listener):
    listener._notified()
    assert 0 <= listener.health()["seconds_since_notify"] < 1.0


class _FakeIdentity:
    def __init__(self, health):
        self._health = health

    def status(self):
        return {"outcomes": {}, "cache_hits": 0, "listener_ok": bool(self._health and self._health["healthy"]),
                "auth_epoch": 3}

    def listener_health(self):
        return self._health


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_listener_health_test")


def test_status_reports_the_listener_health(proxy, monkeypatch):
    h = {"healthy": False, "seconds_since_ok": 7.5, "seconds_since_notify": None, "unhealthy_episodes": 2,
         "connects": 3, "notifications": 0}
    monkeypatch.setattr(proxy, "IDENTITY", _FakeIdentity(h))
    att = proxy._attribution_status()
    assert att["listener"] == h and att["listener_ok"] is False


def test_status_without_a_resolver_reports_no_listener(proxy, monkeypatch):
    monkeypatch.setattr(proxy, "IDENTITY", None)
    assert proxy._attribution_status()["listener"] is None


def test_identifier_reports_the_least_healthy_listener():
    class R:
        def __init__(self, lst):
            self.listener = lst

    class L:
        def __init__(self, healthy, since, episodes):
            self.h = {"healthy": healthy, "seconds_since_ok": since, "seconds_since_notify": None,
                      "seconds_since_healthy": since, "unhealthy_episodes": episodes, "connects": 1,
                      "notifications": 0}

        def health(self):
            return dict(self.h)

    ident = identity.Identifier.__new__(identity.Identifier)
    ident.resolvers = [R(L(True, 0.5, 1)), R(None), R(L(False, 9.0, 2))]
    h = ident.listener_health()
    assert h["healthy"] is False and h["seconds_since_ok"] == 9.0 and h["unhealthy_episodes"] == 3
    assert h["seconds_since_healthy"] == 9.0  # the longest time any listener has been without a healthy keepalive
    ident.resolvers = [R(None)]
    assert ident.listener_health() is None


# ── doctor: identity.listener ───────────────────────────────────────────────────────────────────────────────────────

def _status_with(listener):
    return healthy_status(attribution={"mode": "shared", "outcomes": {}, "cache_hits": 0,
                                       "listener_ok": bool(listener and listener["healthy"]), "auth_epoch": 1,
                                       "listener": listener})


HEALTHY = {"healthy": True, "seconds_since_ok": 0.4, "seconds_since_notify": None, "seconds_since_healthy": 0.4,
           "unhealthy_episodes": 0, "connects": 1, "notifications": 0}


def test_doctor_listener_is_in_the_check_list():
    assert "identity.listener" in doctor._core().doctor_checks()


def test_doctor_listener_local_mode_is_not_applicable(tmp_path):
    r = run(gatherer(tmp_path, mode="local"), ["identity.listener"])["identity.listener"]
    assert r["status"] == "na"


def test_doctor_listener_healthy_passes(tmp_path):
    g = gatherer(tmp_path, mode="shared", http=healthy_http(_status_with(HEALTHY)))
    assert run(g, ["identity.listener"])["identity.listener"]["status"] == "pass"


def _listener_verdict(tmp_path, **over):
    g = gatherer(tmp_path, mode="shared", http=healthy_http(_status_with(dict(HEALTHY, **over))))
    return g, run(g, ["identity.listener"])["identity.listener"]


def test_doctor_listener_briefly_unhealthy_warns(tmp_path):
    _, r = _listener_verdict(tmp_path, healthy=False, seconds_since_ok=None, seconds_since_healthy=12.0)
    assert r["status"] == "warn" and r["code"] == "listener_unhealthy_brief"


def test_doctor_listener_unhealthy_for_over_a_minute_fails_with_exit_two(tmp_path):
    g, r = _listener_verdict(tmp_path, healthy=False, seconds_since_ok=None, seconds_since_healthy=61.0,
                             unhealthy_episodes=4)
    assert r["status"] == "fail" and r["code"] == "listener_unhealthy"
    import io
    assert doctor.doctor_cli(as_json=True, only=["identity.listener"], gatherer=g, out=io.StringIO()) == 2


def test_doctor_listener_unhealthy_with_no_duration_warns(tmp_path):
    _, r = _listener_verdict(tmp_path, healthy=False, seconds_since_ok=None, seconds_since_healthy=None)
    assert r["status"] == "warn"


def test_doctor_listener_unknown_warns(tmp_path):
    no_field = gatherer(tmp_path, mode="shared")  # a proxy that does not report the listener (older, or no resolver)
    r = run(no_field, ["identity.listener"])["identity.listener"]
    assert r["status"] == "warn" and r["code"] == "listener_unknown"
    down = gatherer(tmp_path, mode="shared", http=FakeHttp())  # the proxy did not answer
    r = run(down, ["identity.listener"])["identity.listener"]
    assert r["status"] == "warn" and r["code"] == "listener_unknown"


def test_doctor_listener_facts_carry_no_secret(tmp_path):
    g = gatherer(tmp_path, mode="shared", http=healthy_http(_status_with(HEALTHY)))
    facts = g.facts_identity_listener()
    assert facts == {"mode": "shared", "listener": {"healthy": True, "seconds_since_healthy": 0.4,
                                                    "unhealthy_episodes": 0}}
    assert json.dumps(facts).find("postgresql") < 0
