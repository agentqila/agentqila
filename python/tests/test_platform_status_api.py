"""GET /api/platform/status: the proxy's state as separate booleans, ages and codes. No database, no real proxy."""
from __future__ import annotations

import contextlib
import json

import pytest

fastapi = pytest.importorskip("fastapi")
from context_compiler.dashboard import platform_status as ps  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402

NOW = 1_800_000_000.0


class _Pool:
    @contextlib.contextmanager
    def connection(self):
        yield None


class FakeDB:
    read_only = False
    _pool = _Pool()


def _raw(**over):
    d = {"core_build": {"status": "match"}, "version": {"version": "1.0", "match": True},
         "guard_enabled": True, "loader": {"failures": 0, "last_error": None, "loaded_at": NOW - 30, "rules_error": None},
         "rules": {"count": 4, "error": None},
         "recording": {"outbox": True, "outbox_backlog": 0, "backlog_age_s": 0, "mandatory_quarantined": 0,
                       "optional_dropped": 0, "idem_index": "valid"},
         # things that must never reach the browser
         "api_key": "sk-secret-123", "pool": {"host": "db.internal"}, "checkpoint": {"dir": "C:/secret/path"}}
    d.update(over)
    return d


def test_reduce_healthy_is_measured_everywhere():
    d = ps.reduce(_raw(), NOW)
    assert d["proxy"] == {"state": "measured", "reachable": True, "core_build_match": True, "version_match": True}
    assert d["policy"]["state"] == "measured" and d["policy"]["loaded_age_s"] == 30 and d["policy"]["rules_loaded"] is True
    assert d["recording"]["state"] == "measured" and d["recording"]["backlog"] == 0 and d["recording"]["idem_index"] == "valid"


def test_reduce_no_answer_is_unavailable_never_healthy():
    for raw in (None, "x", []):
        d = ps.reduce(raw, NOW)
        assert d["proxy"]["state"] == d["policy"]["state"] == d["recording"]["state"] == "unavailable"
        assert d["proxy"]["reachable"] is False


def test_reduce_stale_policy_and_backlog_and_failed_index():
    old = ps.reduce(_raw(loader={"failures": 2, "last_error": "OperationalError", "loaded_at": NOW - 3600}), NOW)
    assert old["policy"]["state"] == "stale" and old["policy"]["load_failures"] == 2
    bad = ps.reduce(_raw(recording={"outbox": True, "outbox_backlog": 9, "backlog_age_s": 900, "mandatory_quarantined": 1,
                                    "idem_index": "invalid"}), NOW)
    assert bad["recording"]["state"] == "stale" and bad["recording"]["errors"] is True and bad["recording"]["quarantined"] == 1
    assert ps.reduce(_raw(core_build={"status": "stale"}), NOW)["proxy"]["core_build_match"] is False
    assert ps.reduce(_raw(core_build={"status": "no_source"}), NOW)["proxy"]["core_build_match"] is None
    assert ps.reduce(_raw(recording=None), NOW)["recording"]["state"] == "unavailable"
    assert ps.reduce(_raw(loader=None, rules={"count": 3}), NOW)["policy"]["state"] == "measured"
    assert ps.reduce(_raw(guard_enabled=False), NOW)["policy"]["state"] == "unavailable"


def _app(monkeypatch, raw):
    calls = []

    def fake():
        calls.append(1)
        return raw
    monkeypatch.setattr(server, "_get_db", lambda dsn: FakeDB())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    monkeypatch.setattr(server, "_proxy_platform_raw", fake)
    return server.create_app(""), calls


def test_route_needs_a_session_and_answers_a_viewer(monkeypatch):
    app, _ = _app(monkeypatch, _raw())
    assert remote_client(app).get("/api/platform/status").status_code == 401
    viewer = make_user(app, Role.VIEWER)
    r = remote_client(app).get("/api/platform/status", headers=auth(viewer.token))
    assert r.status_code == 200
    d = r.json()
    assert d["proxy"]["reachable"] is True and d["policy"]["state"] == "measured" and d["cache_ttl_s"] == 15


def test_route_no_secrets_paths_or_hosts(monkeypatch):
    app, _ = _app(monkeypatch, _raw())
    viewer = make_user(app, Role.VIEWER)
    text = remote_client(app).get("/api/platform/status", headers=auth(viewer.token)).text
    for needle in ("sk-secret", "db.internal", "C:/secret", "api_key", "checkpoint_path", "checkpoint_dir", "checkpoint_key", "pool"):  # the status carries checkpoint counters only
        assert needle not in text


def test_route_is_cached_for_15_seconds(monkeypatch):
    app, calls = _app(monkeypatch, _raw())
    viewer = make_user(app, Role.VIEWER)
    c = remote_client(app)
    for _ in range(3):
        assert c.get("/api/platform/status", headers=auth(viewer.token)).status_code == 200
    assert len(calls) == 1


def test_route_proxy_timeout_is_unavailable(monkeypatch):
    app, _ = _app(monkeypatch, None)   # the 1 s read gave up
    viewer = make_user(app, Role.VIEWER)
    d = remote_client(app).get("/api/platform/status", headers=auth(viewer.token)).json()
    assert d["proxy"]["state"] == "unavailable" and d["proxy"]["reachable"] is False
    assert d["policy"]["state"] == d["recording"]["state"] == "unavailable"


def test_embedded_mode_does_not_probe_proxy_or_invent_host_health(monkeypatch):
    app, calls = _app(monkeypatch, _raw())
    app.state.execution_mode = "embedded"
    viewer = make_user(app, Role.VIEWER)
    d = remote_client(app).get("/api/platform/status", headers=auth(viewer.token)).json()
    assert d["execution_mode"] == "embedded"
    assert calls == []
    assert d["policy"]["state"] == d["recording"]["state"] == "unavailable"


def test_route_answer_is_the_same_in_every_workspace(monkeypatch):
    # install-wide facts as booleans and ages: no workspace data, so another workspace's header changes nothing
    app, _ = _app(monkeypatch, _raw())
    viewer = make_user(app, Role.VIEWER)
    c = remote_client(app)
    a = c.get("/api/platform/status", headers=auth(viewer.token)).json()
    b = c.get("/api/platform/status", headers={**auth(viewer.token), "X-CC-Workspace": "ws_other"})
    assert b.status_code in (200, 403, 404)
    if b.status_code == 200:
        assert json.dumps(b.json(), sort_keys=True) == json.dumps(a, sort_keys=True)


def test_raw_reader_never_raises(monkeypatch):
    monkeypatch.setenv("CC_PROXY_URL", "http://127.0.0.1:9")   # nothing listens
    assert server._proxy_platform_raw() is None
