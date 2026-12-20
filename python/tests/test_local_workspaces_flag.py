"""CC_LOCAL_WORKSPACES: one decision, Rust's, read by Python; shown in the catalog context and in Settings."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
from context_compiler import catalog, instance_settings  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    """The machine's CC_METRICS_DSN points at the real database: no test here may reach it."""
    for name in ("CC_METRICS_DSN", "CC_PROXY_DSN", "CC_METRICS_DSN_FILE"):
        monkeypatch.delenv(name, raising=False)


def _app(monkeypatch, mode=None, flag=None):
    for name, value in (("CC_INSTALL_MODE", mode), ("CC_LOCAL_WORKSPACES", flag)):
        monkeypatch.delenv(name, raising=False) if value is None else monkeypatch.setenv(name, value)
    monkeypatch.setattr(server, "_get_db", lambda dsn: None)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    instance_settings.start({})
    return server.create_app("", bind_host="127.0.0.1")


@pytest.mark.parametrize("raw,on", [(None, True), ("", True), ("on", True), ("1", True), ("true", True), ("weird", True),
                                    ("off", False), ("OFF", False), ("0", False), ("false", False), (" no ", False)])
def test_rust_resolves_the_flag_for_a_local_install(raw, on):
    got = catalog.resolve_capabilities(True, value="", workspaces=raw if raw is not None else "")
    assert got == {"mode": "local", "workspaces_enabled": on}


def test_a_shared_install_always_has_workspaces():
    assert catalog.resolve_capabilities(False, value="shared", workspaces="off") == {"mode": "shared", "workspaces_enabled": True}
    assert catalog.resolve_capabilities(True, value="shared", workspaces="0")["workspaces_enabled"] is True


def test_the_flag_defaults_on_and_off_is_read_from_the_environment(monkeypatch):
    assert _app(monkeypatch).state.workspace_ui is True
    assert _app(monkeypatch, flag="off").state.workspace_ui is False
    assert _app(monkeypatch, flag="0").state.workspace_ui is False
    assert _app(monkeypatch, flag="false").state.workspace_ui is False
    assert _app(monkeypatch, mode="shared", flag="off").state.workspace_ui is True


def test_the_settings_value_applies_when_the_environment_has_none(monkeypatch):
    monkeypatch.delenv("CC_LOCAL_WORKSPACES", raising=False)
    monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    monkeypatch.setattr(server, "_get_db", lambda dsn: type("D", (), {
        "read_only": True, "instance_settings_load": lambda self: {"CC_LOCAL_WORKSPACES": "off"}})())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    app = server.create_app("", bind_host="127.0.0.1")
    assert app.state.workspace_ui is False
    monkeypatch.setenv("CC_LOCAL_WORKSPACES", "on")  # the environment outranks the stored value
    assert server.create_app("", bind_host="127.0.0.1").state.workspace_ui is True


def test_the_catalog_context_says_whether_workspaces_are_on(monkeypatch):
    for flag, mode, expected in ((None, None, True), ("off", None, False), ("off", "shared", True)):
        app = _app(monkeypatch, mode=mode, flag=flag)
        u = make_user(app, Role.VIEWER)
        body = remote_client(app).get("/api/catalog/context", headers=auth(u.token))
        if mode == "shared":  # no database: the shared context cannot read its snapshot, but the flag is still there
            assert app.state.workspace_ui is expected
            continue
        assert body.status_code == 200 and body.json()["workspace_ui"] is expected, body.text


def test_the_catalog_context_carries_the_modern_ui_default(monkeypatch):
    # CC_MODERN_UI (Rust-resolved instance setting) is the default interface; a person's own choice is remembered in the browser
    for flag, expected in ((None, False), ("on", True), ("off", False)):
        if flag is None:
            monkeypatch.delenv("CC_MODERN_UI", raising=False)
        else:
            monkeypatch.setenv("CC_MODERN_UI", flag)
        app = _app(monkeypatch, mode=None, flag=None)
        u = make_user(app, Role.VIEWER)
        body = remote_client(app).get("/api/catalog/context", headers=auth(u.token))
        assert body.status_code == 200 and body.json()["modern_ui"] is expected, body.text


def test_the_catalog_context_carries_role_views_only_in_shared_mode(monkeypatch):
    # CC_ROLE_VIEWS (Rust-resolved instance setting, default off): the experience flag; a local install never has it
    monkeypatch.setenv("CC_ROLE_VIEWS", "on")
    app = _app(monkeypatch, mode=None, flag=None)  # local mode: the flag is on in the environment, the answer stays false
    u = make_user(app, Role.VIEWER)
    body = remote_client(app).get("/api/catalog/context", headers=auth(u.token))
    assert body.status_code == 200 and body.json()["role_views"] is False, body.text
    monkeypatch.delenv("CC_ROLE_VIEWS", raising=False)
    app = _app(monkeypatch, mode=None, flag=None)
    assert remote_client(app).get("/api/catalog/context", headers=auth(make_user(app, Role.VIEWER).token)).json()["role_views"] is False
    from context_compiler import _core
    assert instance_settings.defs()["CC_ROLE_VIEWS"]["default"] == "off"
    assert _core.instance_setting_validate("CC_ROLE_VIEWS", "on") == (True, "on")


def test_the_catalog_context_role_views_follows_the_flag_in_shared_mode(monkeypatch):
    for raw, want in (("on", True), ("off", False), (None, False)):
        monkeypatch.delenv("CC_ROLE_VIEWS", raising=False) if raw is None else monkeypatch.setenv("CC_ROLE_VIEWS", raw)
        app = _app(monkeypatch, mode="shared", flag=None)
        u = make_user(app, Role.ADMIN)
        body = remote_client(app).get("/api/catalog/context", headers=auth(u.token))
        assert body.status_code == 200 and body.json()["role_views"] is want, (raw, body.text)
    from context_compiler import role_view
    assert role_view.enabled() is False  # the last app read the flag off
    # the Features page lists it as a shared-only Access feature backed by the setting
    from context_compiler import _core
    import json as _json
    name = next(n for n in dir(_core) if "feature" in n and "catalog" in n or n == "features")
    feats = getattr(_core, name)()
    assert "role_views" in (feats if isinstance(feats, str) else _json.dumps(feats))


def test_the_setting_is_in_the_registry_and_applies_on_restart():
    from context_compiler import _core
    d = instance_settings.defs()["CC_LOCAL_WORKSPACES"]
    assert d["kind"] == "flag" and d["default"] == "on" and d["applies"] == "restart"
    assert _core.instance_setting_validate("CC_LOCAL_WORKSPACES", "off") == (True, "off")
    assert _core.instance_setting_validate("CC_LOCAL_WORKSPACES", "maybe")[0] is False


def test_the_catalog_context_carries_the_widget_dashboards_default(monkeypatch):
    # CC_WIDGET_DASHBOARDS (Rust-resolved instance setting) is the default view; a viewer cannot read /api/settings/instance
    # (class `config`), so the dashboard reads the two display flags here, as read-only booleans
    for flag, expected in ((None, False), ("on", True), ("off", False)):
        if flag is None:
            monkeypatch.delenv("CC_WIDGET_DASHBOARDS", raising=False)
        else:
            monkeypatch.setenv("CC_WIDGET_DASHBOARDS", flag)
        app = _app(monkeypatch, mode=None, flag=None)
        u = make_user(app, Role.VIEWER)
        body = remote_client(app).get("/api/catalog/context", headers=auth(u.token))
        assert body.status_code == 200 and body.json()["widget_dashboards"] is expected, body.text
        assert isinstance(body.json()["modern_ui"], bool)
