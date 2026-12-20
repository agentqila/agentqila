"""Every surface shows the same version: /__cc_status, GET /api/version, cc-dashboard --version,
agentqila --version and the MCP server's serverInfo."""
from __future__ import annotations

import contextlib
import json

import pytest

from context_compiler import versioning
from context_compiler._version import VERSION
from context_compiler.version_api import mismatches, version_block

fastapi = pytest.importorskip("fastapi")
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402


class _Pool:
    @contextlib.contextmanager
    def connection(self):
        yield None


class FakeDB:
    read_only = False
    _pool = _Pool()


def _app(monkeypatch, proxy):
    monkeypatch.setattr(server, "_get_db", lambda dsn: FakeDB())
    monkeypatch.setattr(server, "_proxy_status", lambda: proxy)
    return server.create_app("")


def test_api_version_reports_server_and_proxy_and_no_mismatch(monkeypatch):
    app = _app(monkeypatch, {"reachable": True, "version": versioning.info()})
    viewer = make_user(app, Role.VIEWER)
    r = remote_client(app).get("/api/version", headers=auth(viewer.token))
    assert r.status_code == 200
    d = r.json()
    assert d["api"] == versioning.API_VERSION and d["server"] == versioning.info()
    assert d["proxy"] == versioning.info() and d["proxy_reachable"] is True and d["mismatches"] == []


def test_api_version_needs_a_session(monkeypatch):
    app = _app(monkeypatch, {"reachable": False})
    assert remote_client(app).get("/api/version").status_code == 401


def test_an_older_proxy_and_a_stale_core_are_spelled_out(monkeypatch):
    old = {"version": "0.1.0", "core": "0.1.0", "commit": "unknown", "match": True}
    app = _app(monkeypatch, {"reachable": True, "version": old})
    admin = make_user(app, Role.ADMIN)
    d = remote_client(app).get("/api/version", headers=auth(admin.token)).json()
    assert d["mismatches"] == [f"proxy 0.1.0 and dashboard {VERSION} differ: restart the older one"]
    stale = {**versioning.info(), "core": "0.0.9", "match": False}
    assert mismatches(stale, None) == [f"dashboard server {VERSION} runs native core 0.0.9: rebuild the core"]


def test_a_reachable_proxy_without_a_version_block_is_flagged(monkeypatch):
    app = _app(monkeypatch, {"reachable": True})
    admin = make_user(app, Role.ADMIN)
    d = remote_client(app).get("/api/version", headers=auth(admin.token)).json()
    assert d["proxy"] is None
    assert d["mismatches"] == [f"proxy reports no version (older than {VERSION}): restart it"]
    gone = _app(monkeypatch, {"reachable": False})
    d = remote_client(gone).get("/api/version", headers=auth(make_user(gone, Role.ADMIN).token)).json()
    assert d["mismatches"] == []


def test_the_proxy_version_block_keeps_known_fields_only():
    raw = {"version": "0.2.0-alpha.1", "core": "0.2.0-alpha.1", "commit": "x" * 200, "match": "yes", "secret": "k"}
    assert version_block(raw) == {"version": "0.2.0-alpha.1", "core": "0.2.0-alpha.1", "commit": "x" * 64,
                                  "match": False}
    assert version_block({"core": "1"}) is None and version_block("0.2.0") is None


def test_cc_dashboard_and_the_cli_print_the_version(capsys):
    from context_compiler import cli
    from context_compiler.dashboard import main
    for entry, name in ((main, "cc-dashboard"), (cli.main, "agentqila")):
        with pytest.raises(SystemExit) as e:
            entry(["--version"])
        assert e.value.code == 0
        out = capsys.readouterr().out.strip()
        assert out == f"{name} {versioning.describe()}" and VERSION in out


def test_the_proxy_status_carries_the_version(monkeypatch):
    from proxy_session import Sink, load_proxy, start
    from context_compiler.trace import TraceWriter
    proxy = load_proxy("cc_proxy_version_test")
    s = start(proxy, monkeypatch, TraceWriter(Sink()))
    try:
        st = json.loads(s.get("/__cc_status")[1])
    finally:
        s.close()
    assert st["version"] == versioning.info()


def test_the_mcp_server_names_the_application_version():
    from context_compiler import mcp_server
    out = mcp_server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert out["result"]["serverInfo"] == {"name": "context-compiler", "version": VERSION}
