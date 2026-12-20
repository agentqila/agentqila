"""GET /api/config/otel: effective settings (read through server._rules_config) and the proxy's counts (through
server._proxy_status); header values and endpoint user info never returned."""
import json

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

_ENV = ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_HEADERS", "OTEL_EXPORTER_OTLP_PROTOCOL", "OTEL_SERVICE_NAME",
        "OTEL_SDK_DISABLED", "CC_OTEL_ENABLED", "CC_OTEL_ENDPOINT", "CC_OTEL_PROTOCOL", "CC_OTEL_SERVICE_NAME")


class FakeDB:
    read_only = False

    def reap_stale_spans(self, *a, **k):
        return 0


def _client(monkeypatch, server, token=True):
    from context_compiler.dashboard.auth import create_token
    for k in _ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(server, "_get_db", lambda dsn: FakeDB())
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    if token:
        c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_config_endpoint_hides_secrets(tmp_path, monkeypatch):
    from context_compiler.dashboard import server
    cfg = tmp_path / "cc.config.json"
    cfg.write_text(json.dumps({"otel": {"enabled": True, "level": "warn", "headers": {"authorization": "Bearer sekrit-7"},
                                        "endpoint": "https://u:pw@collector.example:4318"}}), encoding="utf-8")
    monkeypatch.setenv("CC_CONFIG_PATH", str(cfg))
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": True, "safe_to_restart": True,
                                                          "otel": {"traces": {"exported": 3, "failed": 0}}})
    c = _client(monkeypatch, server)
    r = c.get("/api/config/otel")
    d = r.json()
    assert r.status_code == 200 and d["enabled"] is True and d["level"] == "warn" and d["headers_set"] is True
    assert d["endpoint"] == "https://collector.example:4318" and d["proxy"]["otel"]["traces"]["exported"] == 3
    assert d["proxy"]["reachable"] is True and "sekrit" not in r.text and "pw@" not in r.text


def test_config_endpoint_without_a_section_or_a_proxy(tmp_path, monkeypatch):
    from context_compiler.dashboard import server
    monkeypatch.setenv("CC_CONFIG_PATH", str(tmp_path / "missing.json"))
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    r = _client(monkeypatch, server).get("/api/config/otel")
    assert r.status_code == 200
    d = r.json()
    assert d["enabled"] is False and d["proxy"] == {"reachable": False, "otel": None}


def test_config_endpoint_needs_the_same_auth_as_its_neighbours(tmp_path, monkeypatch):
    from context_compiler.dashboard import server
    monkeypatch.setenv("CC_CONFIG_PATH", str(tmp_path / "missing.json"))
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    c = _client(monkeypatch, server, token=False)
    assert c.get("/api/config/otel").status_code == c.get("/api/config").status_code == 401


def test_proxy_status_carries_only_the_whitelisted_otel_block(monkeypatch):
    import io
    import urllib.request
    from context_compiler.dashboard import server
    body = json.dumps({"safe_to_restart": True, "active_sessions": 1, "recache_usd": 0.5,
                       "otel": {"available": True, "traces": {"exported": 2}, "headers": {"a": "sekrit"}}}).encode()

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout=1.0: Resp(body))
    st = server._proxy_status_raw()
    assert st["otel"] == {"available": True, "traces": {"exported": 2}} and "sekrit" not in json.dumps(st)


def test_config_endpoint_returns_warnings_without_logging_them(tmp_path, monkeypatch, caplog):
    import logging
    from context_compiler.dashboard import server
    cfg = tmp_path / "cc.config.json"
    cfg.write_text(json.dumps({"otel": {"enabled": True, "service_name": "My Service"}}), encoding="utf-8")
    monkeypatch.setenv("CC_CONFIG_PATH", str(cfg))
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    c = _client(monkeypatch, server)
    with caplog.at_level(logging.WARNING, logger="context_compiler.otel"):
        d = c.get("/api/config/otel").json()
        c.get("/api/config/otel")
    assert d["service_name"] == "context-compiler" and any("service_name" in w for w in d["warnings"])
    assert "service_name" not in caplog.text
