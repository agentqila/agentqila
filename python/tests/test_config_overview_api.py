"""GET /api/config/overview and /api/config/telemetry-catalog: secrets never revealed, admin-only like /api/config/otel."""
import json

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


class FakeDB:
    read_only = False

    def reap_stale_spans(self, *a, **k):
        return 0

    def alert_job_connection(self):  # create_app registers the scheduled alert evaluator with this; never run here
        raise RuntimeError("not used by these tests")


def _client(monkeypatch, server, role="admin", user="test"):
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: FakeDB())
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token(user, role)
    return c


def test_overview_hides_secrets_and_reports_sources(tmp_path, monkeypatch):
    from context_compiler.dashboard import server
    cfg = tmp_path / "cc.config.json"
    cfg.write_text(json.dumps({"rules": [{"id": "a"}], "otel": {"enabled": False}}), encoding="utf-8")
    monkeypatch.setenv("CC_CONFIG_PATH", str(cfg))
    monkeypatch.setenv("CC_SECRET_KEY", "super-secret-value")
    monkeypatch.setenv("CC_PROXY_URL", "http://user:pw@proxy.example:8760/x")
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": True, "recording": {"store_content": False}})
    r = _client(monkeypatch, server).get("/api/config/overview")
    assert r.status_code == 200
    assert "super-secret-value" not in r.text and "pw@" not in r.text
    by = {i["name"]: i for i in r.json()["items"]}
    assert by["CC_SECRET_KEY"]["value"] == "set" and by["CC_SECRET_KEY"]["source"] == "env var"
    assert by["CC_PROXY_URL"]["value"] == "http://proxy.example:8760"
    assert by["CC_PROXY_STORE_CONTENT"]["value"] == "off"
    assert by["cc.config.json:rules"]["value"] == "1 rule(s)" and by["cc.config.json:otel"]["value"] == "set"


def test_telemetry_catalogue_groups_fields(monkeypatch):
    from context_compiler.dashboard import server
    d = _client(monkeypatch, server).get("/api/config/telemetry-catalog").json()
    assert {"public", "local_only"} <= set(d["groups"]) and d["never_leaves"]


def test_config_reads_refused_for_a_viewer(monkeypatch):
    from context_compiler.dashboard import server
    import os
    import secrets
    from pathlib import Path
    from context_compiler.dashboard.auth import Role, UserStore
    store = UserStore(Path(os.environ["CC_DASHBOARD_USERS_PATH"]))
    if store.get_user("viewer-e") is None:
        store.create_user("viewer-e", secrets.token_urlsafe(18), Role.VIEWER)
    c = _client(monkeypatch, server, role="viewer", user="viewer-e")
    assert c.get("/api/config/overview").status_code == 403
    assert c.get("/api/config/telemetry-catalog").status_code == 403
