"""The install mode: local on loopback by default, shared off loopback, local refused off loopback, an explicit
shared kept on loopback, and handoffs following the install mode unless CC_HANDOFF_MODE is set."""
from __future__ import annotations

import contextlib

import pytest

fastapi = pytest.importorskip("fastapi")

from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.security import InsecureStartup  # noqa: E402


class _Pool:
    @contextlib.contextmanager
    def connection(self):
        yield None


class FakeDB:
    read_only = False
    _pool = _Pool()


def _app(monkeypatch, db=None, mode=None, bind="127.0.0.1"):
    if mode is None:
        monkeypatch.delenv("CC_INSTALL_MODE", raising=False)
    else:
        monkeypatch.setenv("CC_INSTALL_MODE", mode)
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return server.create_app("", bind_host=bind)


def test_local_is_the_default_on_loopback_and_an_explicit_shared_is_kept(monkeypatch):
    assert _app(monkeypatch, FakeDB()).state.install_mode == "local"
    assert _app(monkeypatch, FakeDB(), mode="shared").state.install_mode == "shared"
    assert _app(monkeypatch, FakeDB(), mode="teams").state.install_mode == "shared"


def test_local_mode_off_loopback_refuses_to_start(monkeypatch, tmp_path):
    monkeypatch.setenv("CC_SECRET_KEY", "s" * 40)
    monkeypatch.setenv("CC_ADMIN_PASSWORD", "a-long-admin-password")
    monkeypatch.setenv("CC_DASHBOARD_USERS_PATH", str(tmp_path / "users.json"))
    with pytest.raises(InsecureStartup, match="CC_INSTALL_MODE=local serves one person on loopback"):
        _app(monkeypatch, FakeDB(), mode="local", bind="0.0.0.0")
    assert _app(monkeypatch, FakeDB(), bind="0.0.0.0").state.install_mode == "shared"


def test_handoffs_follow_the_install_mode_unless_set(monkeypatch):
    from context_compiler.handoff_governance import deployment_from_env
    monkeypatch.delenv("CC_HANDOFF_MODE", raising=False)
    monkeypatch.setenv("CC_INSTALL_MODE", "shared")
    assert deployment_from_env() == "shared"
    monkeypatch.setenv("CC_HANDOFF_MODE", "local")
    assert deployment_from_env() == "local"
