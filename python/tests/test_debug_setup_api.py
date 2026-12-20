"""GET /api/debug/setup (real app, TestClient, proxy status faked), the /__cc_status.debug reducer, DebugMode.status."""
from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")

from context_compiler import debug_mode  # noqa: E402
from test_runs_api import FakeDB, _client  # noqa: E402


def _status(monkeypatch, raw):
    from context_compiler.dashboard import server
    monkeypatch.setattr(server, "_proxy_status_raw", lambda: raw)


def test_setup_state_when_debug_is_off(monkeypatch):
    _status(monkeypatch, {"reachable": True, "debug": {"enabled": False, "requested": False, "available": True}})
    r = _client(monkeypatch, FakeDB()).get("/api/debug/setup")
    assert r.status_code == 200
    d = r.json()
    assert d["reachable"] is True and d["debug"]["enabled"] is False and d["install_mode"] in ("local", "shared")
    assert isinstance(d["dashboard_forwards"], bool)


def test_setup_state_when_debug_is_on(monkeypatch):
    from context_compiler.dashboard import server
    block = server._debug_block({"enabled": True, "held": 2, "timeout_s": 90, "on_timeout": "release", "max_paused": 4,
                                 "checkpoint_dir_writable": True, "secret_path": "/home/x"})
    _status(monkeypatch, {"reachable": True, "debug": block})
    d = _client(monkeypatch, FakeDB()).get("/api/debug/setup").json()["debug"]
    assert d["enabled"] is True and d["held"] == 2 and d["timeout_s"] == 90 and d["on_timeout"] == "release"
    assert "secret_path" not in d and d["checkpoint_dir_writable"] is True


def test_setup_state_when_the_proxy_is_unreachable(monkeypatch):
    _status(monkeypatch, {"reachable": False})
    d = _client(monkeypatch, FakeDB()).get("/api/debug/setup").json()
    assert d["reachable"] is False and d["debug"] is None


def test_setup_needs_sign_in_but_no_special_privilege(monkeypatch):
    _status(monkeypatch, {"reachable": False})
    assert _client(monkeypatch, FakeDB(), auth=False).get("/api/debug/setup").status_code in (401, 403)


def test_debug_block_is_defensive():
    from context_compiler.dashboard import server
    assert server._debug_block(None) is None and server._debug_block("x") is None
    b = server._debug_block({"enabled": "yes", "held": True, "timeout_s": "9", "on_timeout": "weird"})
    assert b["enabled"] is False and b["held"] is None and b["timeout_s"] is None and b["on_timeout"] is None


def test_dir_writable(tmp_path):
    assert debug_mode.dir_writable(tmp_path) is True
    assert debug_mode.dir_writable(tmp_path / "not" / "yet" / "made") is True  # nearest existing parent accepts writes
    assert not (tmp_path / "not").exists()  # and nothing was created
    f = tmp_path / "file"
    f.write_text("x")
    assert debug_mode.dir_writable(f / "sub") is False


def test_debug_mode_status_reports_settings_and_held_count(tmp_path):
    class Eng:
        def held_targets(self):
            return json.dumps({"ok": True, "held": [{"id": "a"}, {"id": "b"}]})
    dm = debug_mode.DebugMode(lambda rows: None, lambda: None, engine=Eng(), checkpoint_dir=tmp_path)
    dm.settings = {"timeout_s": 60.0, "on_timeout": "reject", "max_paused": 8}
    s = dm.status()
    assert s["enabled"] is True and s["held"] == 2 and s["timeout_s"] == 60.0 and s["max_paused"] == 8
    assert s["checkpoint_dir_writable"] is True and str(tmp_path) not in json.dumps(s)
