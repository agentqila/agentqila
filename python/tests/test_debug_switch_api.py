"""The Debug setup switch: PUT /api/debug/setup/switch (organisation admin, typed confirmation, automatic off, audit first, env lock)
and the `switch` block of GET /api/debug/setup. Every rule is Rust's (cc-safety debug_switch); these tests drive it through the real app
with a fake database."""
import json
import time

import pytest

pytest.importorskip("fastapi")

from context_compiler import debug_switch as DS  # noqa: E402
from test_instance_settings_api import FakeDB as _InstanceDB, _client  # noqa: E402
from test_instance_settings_api import env  # noqa: E402,F401  (fixture)

pytestmark = pytest.mark.skipif(not DS.available(), reason="core without the debug switch")

URL = "/api/debug/setup/switch"
ON = {"enabled": True, "confirm": "DEBUG"}


class SwitchDB(_InstanceDB):
    """The instance-settings fake plus the two switch methods the app calls."""

    def __init__(self):
        super().__init__()
        self.record = None
        self.saved = []

    def debug_switch_read(self):
        return json.dumps(self.record) if self.record else None

    def debug_switch_save(self, record, actor):
        self.record = record
        self.saved.append((record, actor))


@pytest.fixture
def c(env):
    env.delenv("CC_PROXY_DEBUG", raising=False)
    from context_compiler.dashboard import server
    env.setattr(server, "_proxy_status_raw", lambda: {"reachable": True, "debug": {"enabled": False, "requested": False, "available": True}})
    return _client(env, SwitchDB())


def _audit(c):
    return [a for a in c.db.audit if a["action"] == "debug_switch"]


def test_admin_turns_it_on_with_the_typed_word_and_it_expires(c):
    t0 = time.time()
    r = c.put(URL, json={**ON, "minutes": 15, "timeout_s": 30, "on_timeout": "release", "max_paused": 3})
    assert r.status_code == 200, r.text
    sw = r.json()["switch"]
    assert sw["state"] == "on" and sw["by"] == "test" and sw["available"] is True
    assert sw["settings"] == {"timeout_s": 30.0, "on_timeout": "release", "max_paused": 3}
    assert t0 + 14 * 60 < sw["until"] < t0 + 16 * 60
    assert c.db.saved[-1][1] == "test"
    # GET keeps its old shape and adds `switch`
    d = c.get("/api/debug/setup").json()
    assert {"reachable", "debug", "dashboard_forwards", "decided_by", "install_mode", "switch"} <= set(d)
    assert d["switch"]["state"] == "on" and d["switch"]["limits"]["confirm"] == "DEBUG" and d["switch"]["limits"]["minutes"] == [15, 60, 240]


def test_default_is_sixty_minutes(c):
    sw = c.put(URL, json=ON).json()["switch"]
    assert abs((sw["until"] - time.time()) - 3600) < 30


@pytest.mark.parametrize("body,reason", [
    ({"enabled": True}, "confirmation_required"), ({"enabled": True, "confirm": "debug"}, "confirmation_required"),
    ({**ON, "minutes": 30}, "bad_minutes"), ({**ON, "timeout_s": 1}, "bad_timeout"), ({**ON, "timeout_s": 99999}, "bad_timeout"),
    ({**ON, "on_timeout": "forward"}, "bad_on_timeout"), ({**ON, "max_paused": 0}, "bad_max_paused"), ({"confirm": "DEBUG"}, "invalid_request")])
def test_refused_without_the_word_or_with_bad_settings_and_nothing_is_stored_or_audited(c, body, reason):
    r = c.put(URL, json=body)
    assert r.status_code == 422 and r.json()["reason"] == reason
    assert c.db.saved == [] and _audit(c) == []


def test_viewer_and_operator_get_403(env):
    env.delenv("CC_PROXY_DEBUG", raising=False)
    for role in ("viewer", "operator"):
        cl = _client(env, SwitchDB(), role=role)
        assert cl.put(URL, json=ON).status_code == 403
        assert cl.db.saved == [] and _audit(cl) == []


def test_off_needs_no_word_and_keeps_the_settings(c):
    c.put(URL, json={**ON, "timeout_s": 45})
    r = c.put(URL, json={"enabled": False})
    assert r.status_code == 200 and r.json()["switch"]["state"] == "off"
    assert c.db.record["enabled"] is False and c.db.record["timeout_s"] == 45.0


def test_an_environment_variable_locks_the_switch(env):
    env.setenv("CC_PROXY_DEBUG", "1")
    c = _client(env, SwitchDB())
    r = c.put(URL, json=ON)
    assert r.status_code == 409 and r.json()["reason"] == "locked" and c.db.saved == [] and _audit(c) == []
    sw = c.get("/api/debug/setup").json()["switch"]
    assert sw["locked"] is True and sw["state"] == "env_on" and "CC_PROXY_DEBUG" in sw["locked_reason"]
    env.setenv("CC_PROXY_DEBUG", "0")  # set to off is still a lock
    assert c.put(URL, json={"enabled": False}).status_code == 409


def test_an_expired_record_reads_as_expired_and_never_on(c):
    c.db.record = {"v": 1, "enabled": True, "until": time.time() - 5, "timeout_s": 120, "on_timeout": "reject", "max_paused": 8, "by": "x", "at": 1}
    sw = c.get("/api/debug/setup").json()["switch"]
    assert sw["state"] == "expired" and sw["settings"] is None


def test_the_audit_row_names_who_and_the_settings_and_is_written_first(c):
    c.put(URL, json={**ON, "minutes": 240})
    rows = _audit(c)
    assert len(rows) == 1 and rows[0]["actor"] == "test" and rows[0]["resource_id"] == "CC_PROXY_DEBUG"
    d = json.loads(rows[0]["detail"])
    assert d["enabled"] is True and d["on_timeout"] == "reject" and d["max_paused"] == 8 and d["timeout_s"] == 120.0 and d["until"] > time.time() + 3 * 3600
    c.put(URL, json={"enabled": False})
    assert json.loads(_audit(c)[-1]["detail"])["enabled"] is False and _audit(c)[-1]["actor"] == "test"


def test_not_applied_when_the_audit_row_cannot_be_written(c):
    c.db.audit_fails = True
    r = c.put(URL, json=ON)
    assert r.status_code == 503 and c.db.saved == []


def test_no_writable_database_means_unavailable(env):
    env.delenv("CC_PROXY_DEBUG", raising=False)
    db = SwitchDB()
    db.read_only = True
    c = _client(env, db)
    assert c.put(URL, json=ON).status_code == 503
    sw = c.get("/api/debug/setup").json()["switch"]
    assert sw["available"] is False and sw["reason"]


def test_the_route_is_registered_with_the_admin_permission():
    from context_compiler.dashboard import access, scope
    assert access.ROUTE_PERMISSIONS[("PUT", "/api/debug/setup/switch")] == "config"
    assert scope.ROUTE_SCOPES[("PUT", "/api/debug/setup/switch")] == scope.INSTALL
