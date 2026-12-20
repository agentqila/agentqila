"""Account > Features: GET /api/switchboard merges the Rust catalog with the editable instance settings."""
import pytest

pytest.importorskip("fastapi")

from context_compiler import _core, features as F  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from test_instance_settings_api import FakeDB, _changes, _client  # noqa: E402,F401
from test_instance_settings_api import env  # noqa: E402,F401  (fixture)


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})


def _rows(c):
    r = c.get("/api/switchboard")
    assert r.status_code == 200
    return {f["id"]: f for f in r.json()["features"]}


def test_every_catalog_feature_is_listed_in_order(env):
    c = _client(env)
    ids = [f["id"] for f in c.get("/api/switchboard").json()["features"]]
    assert ids == [f["id"] for f in _core.feature_catalog()]
    assert {"incident_detector", "evaluation_judging", "async_eval_coverage", "local_workspaces",
            "workspace_token_enforcement", "capmesh_registry", "content_capture", "telemetry_export"} <= set(ids)


def test_editable_row_carries_state_effect_cost_and_no_change_yet(env):
    r = _rows(_client(env))["incident_detector"]
    assert r["editable"] and r["state"] == "off" and r["source"] == "default" and r["locked"] is False
    assert r["setting"]["name"] == "CC_ANOMALY" and r["setting"]["options"] == ["on", "off"]
    assert r["on"] and r["off"] and r["cost"] and r["changed_by"] is None and r["changed_at"] is None
    assert r["applies"] == "live"


def test_edit_goes_through_the_audited_route_and_shows_who_and_when(env):
    c = _client(env)
    assert c.put("/api/settings/instance/CC_ANOMALY", json={"value": "on"}).status_code == 200
    r = _rows(c)["incident_detector"]
    assert (r["state"], r["source"], r["changed_by"]) == ("on", "ui", "test") and r["changed_at"]
    assert len(_changes(c)) == 1


def test_env_lock_is_reported_with_the_variable_named(env):
    env.setenv("CC_LOCAL_WORKSPACES", "off")
    r = _rows(_client(env))["local_workspaces"]
    assert r["locked"] is True and r["env_set"] is True and r["source"] == "env var"
    assert "CC_LOCAL_WORKSPACES" in r["env_note"] and "Locked" in r["env_note"]


def test_env_ceiling_off_cannot_be_raised(env):
    env.setenv("CC_ANOMALY", "off")
    c = _client(env)
    r = _rows(c)["incident_detector"]
    assert r["locked"] is True and "cannot be turned on" in r["env_note"]
    assert c.put("/api/settings/instance/CC_ANOMALY", json={"value": "on"}).status_code == 422


def test_linked_rows_are_not_editable_and_shared_only_ones_say_so_in_local_mode(env):
    rows = _rows(_client(env))
    cm = rows["capmesh_registry"]
    assert cm["editable"] is False and cm["link"] == "/account/capabilities" and cm["available"] is False
    assert cm["state"] is None and "shared" in cm["detail"]
    assert rows["async_eval_coverage"]["link"] == "/settings/evaluation" and rows["async_eval_coverage"]["available"] is True


def test_content_capture_state_comes_from_the_running_proxy(env, monkeypatch):
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": True, "recording": {"store_content": True}})
    assert _rows(_client(env))["content_capture"]["state"] == "on"


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_non_admin_is_refused(env, role):
    assert _client(env, role=role).get("/api/switchboard").status_code == 403


def test_modern_ui_default_is_an_editable_live_flag_off_by_default(env):
    r = _rows(_client(env))["modern_ui"]
    assert r["editable"] and r["state"] == "off" and r["source"] == "default" and r["applies"] == "live"
    assert r["setting"]["name"] == "CC_MODERN_UI" and r["group"] == "Interface" and r["available"] is True


def test_view_without_instance_items_still_lists_linked_rows():
    out = F.view([], {}, True, {"capmesh_registry": {"state": "on", "detail": None}})["features"]
    assert {f["id"]: f for f in out}["capmesh_registry"]["state"] == "on"
