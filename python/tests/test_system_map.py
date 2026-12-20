"""The System map: Rust builds it (cc-policy::system_map; its decisions are tested there); these tests prove the route only
gathers facts and calls it, that a fact it cannot read is shown as unknown, and that the access lists carry the route."""
import pytest

from context_compiler import system_map_api as sm


@pytest.fixture
def clean_env(monkeypatch):
    from context_compiler import instance_settings as iset
    for n in iset.defs():
        monkeypatch.delenv(n, raising=False)
    iset.set_snapshot({})
    yield monkeypatch
    iset.set_snapshot({})


def _node(m, node_id):
    return next(n for layer in m["layers"] for n in layer["nodes"] if n["id"] == node_id)


def test_build_calls_the_core_and_keeps_the_layer_order():
    m = sm.build({"shared": False}, {"applications": {"total": 2, "proxy": 1, "embedded": 1, "hybrid": 0}, "proxy": {"reachable": True}})
    assert [layer["id"] for layer in m["layers"]] == ["sources", "enforce", "record", "review", "integrate", "extend"]
    assert _node(m, "apps")["count"] == 2 and _node(m, "proxy")["status"] == "on"
    assert _node(m, "sinks")["status"] == "unknown"  # not gathered: never presented as fine


def test_endpoint_without_a_database_reports_unknowns_not_fine(clean_env):
    pytest.importorskip("fastapi")
    from test_instance_settings_api import _client
    clean_env.setattr("context_compiler.dashboard.server._proxy_status", lambda: {"reachable": False})
    r = _client(clean_env).get("/api/system/map")
    assert r.status_code == 200
    m = r.json()
    assert m["ok"] is True and m["scope"] == "install" and m["shared"] is False
    assert _node(m, "proxy")["status"] == "error"
    assert "proxy_unreachable" in [g["id"] for g in m["gaps"]]
    assert _node(m, "apps")["status"] == "unknown" and _node(m, "sinks")["status"] == "unknown"
    # every link is a page key the dashboard can resolve; no node carries config or secrets
    assert all(n["page"].split(":")[0] in ("nav", "admin") for layer in m["layers"] for n in layer["nodes"])


def test_a_viewer_may_read_it(clean_env):
    pytest.importorskip("fastapi")
    from test_instance_settings_api import _client
    assert _client(clean_env, role="viewer").get("/api/system/map").status_code == 200


def test_route_is_in_the_access_lists():
    from context_compiler.dashboard import access
    assert access.ROUTE_PERMISSIONS[("GET", "/api/system/map")] == "read"
    assert ("GET", "/api/system/map") in sm.ROUTES
