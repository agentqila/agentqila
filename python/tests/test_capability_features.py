"""Optional features as capabilities (docs/capabilities.md): zero config changes nothing, an excluded feature's routes
refuse in the real app, org excludes hold, and excluding EVERY new capability leaves the safety controls byte-identical."""
from __future__ import annotations

import json
import re

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.routing import APIRoute  # noqa: E402

from context_compiler import _core, capabilities  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from context_compiler.dashboard.capability_gate import GATED_ROUTES  # noqa: E402
from context_compiler.guard import GuardRequest, Limit, RunawayGuard  # noqa: E402
from context_compiler.secret_redact import redact_secrets  # noqa: E402
from _dash import auth, local_client, make_user  # noqa: E402
from test_dashboard_access import FakeDB  # noqa: E402

FEATURES = ("compression-shadow", "stale-truncate", "cache-guard", "quality-monitor", "anomaly-detector", "run-eta",
            "data-sources", "path-label")
PARTS = ("incidents", "connect", "sources", "debug-setup", "tool-decisions", "attachments", "approvals", "compression-reach")
NEW_IDS = tuple(f"feature:{n}" for n in FEATURES) + tuple(f"ui:{n}" for n in PARTS)
EXCLUDE_ALL = json.dumps({"exclude": list(NEW_IDS)})


@pytest.fixture(autouse=True)
def _reset():
    capabilities.reset()
    yield
    capabilities.reset()


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(server, "_get_db", lambda dsn: FakeDB())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return server.create_app("")


def _admin(app):
    return auth(make_user(app, Role.ADMIN).token)


def _paths(app):
    """Every served GET path of a gated route, with {x} filled in."""
    out = []
    for r in app.routes:
        if isinstance(r, APIRoute) and "GET" in r.methods:
            p = re.sub(r"\{[^}]+\}", "abc", r.path)
            if any(rx.match(p) for rx, _ in GATED_ROUTES):
                out.append(p)
    return sorted(set(out))


def test_every_new_id_is_registered_once_with_a_title_and_on_by_default():
    rows = capabilities.list_all()
    for cid in NEW_IDS:
        hit = [r for r in rows if r["id"] == cid]
        assert len(hit) == 1 and hit[0]["enabled"] and hit[0]["title"] and hit[0]["level"] == "default", cid
    assert not [r for r in rows if r["id"] == "gateway:capmesh"]
    assert capabilities.excluded_new() == [] and capabilities.effective() == {"excluded": []}
    assert capabilities.audit() is None  # zero config: nothing in force, nothing to say


def test_golden_zero_config_every_gated_route_is_reached(app):
    """With no config, no gated route answers capability_excluded: the request goes through to the route (or to the
    access answer), exactly as before."""
    paths = _paths(app)
    assert len(paths) >= 12, paths
    c, h = local_client(app), _admin(app)
    for p in paths:
        r = c.get(p, headers=h)
        assert "capability_excluded" not in r.text, p
    assert c.get("/api/capabilities/effective", headers=h).json() == {"excluded": [], "features_off": [], "nav_hidden": []}


def test_an_excluded_feature_refuses_its_routes_with_the_standard_refusal(app):
    assert capabilities.load(EXCLUDE_ALL, "org")["ok"]
    c, h = local_client(app), _admin(app)
    for p in _paths(app):
        r = c.get(p, headers=h)
        assert r.status_code == 400, (p, r.status_code)
        body = r.json()
        assert body["error"]["code"] == "capability_excluded" and body["excluded"] is True, p
        assert body["level"] == "org" and body["capability"] in NEW_IDS, p
    assert "capability_excluded" not in c.get("/api/stats", headers=h).text  # a route no new capability gates is untouched
    eff = c.get("/api/capabilities/effective", headers=h).json()["excluded"]
    assert {e["id"] for e in eff} == set(NEW_IDS) and all(e["level"] == "org" for e in eff)


def test_each_feature_gates_only_its_own_routes(app):
    c, h = local_client(app), _admin(app)
    capabilities.load('{"exclude": ["feature:run-eta"]}', "install")
    assert c.get("/api/eta/live", headers=h).status_code == 400
    assert c.get("/api/runs/abc/eta", headers=h).status_code == 400
    assert "capability_excluded" not in c.get("/api/path-split", headers=h).text
    assert "capability_excluded" not in c.get("/api/incidents", headers=h).text
    capabilities.load('{"exclude": ["ui:incidents"]}', "workspace")
    assert c.get("/api/incidents", headers=h).status_code == 400 and c.get("/api/expectations", headers=h).status_code == 400
    assert "capability_excluded" not in c.get("/api/anomaly/status", headers=h).text


def test_effective_route_is_readable_by_a_viewer(app):
    capabilities.load('{"exclude": ["ui:connect"]}', "org")
    viewer = make_user(app, Role.VIEWER)
    r = local_client(app).get("/api/capabilities/effective", headers=auth(viewer.token))
    assert r.status_code == 200 and r.json()["excluded"][0]["id"] == "ui:connect"


def test_a_workspace_cannot_undo_an_org_exclude():
    a = capabilities.set_levels({"org": {"exclude": ["feature:cache-guard", "ui:connect"]},
                                            "workspace": {"include": ["feature:cache-guard"]}})
    assert not a["ok"]
    a = capabilities.set_levels({"org": {"exclude": ["feature:cache-guard", "ui:connect"]},
                                            "workspace": {"only": ["ui:connect"]}})
    assert not a["ok"]
    capabilities.set_levels({"org": {"exclude": ["feature:cache-guard"]}, "workspace": {"exclude": ["ui:connect"]}})
    assert capabilities.check_feature("cache-guard")["level"] == "org"
    assert capabilities.check_part("connect")["level"] == "workspace"
    assert capabilities.check_feature("cache-guard")["code"] == "capability_excluded"


def test_audit_lists_the_excluded_new_ids():
    capabilities.load('{"exclude": ["feature:run-eta", "ui:sources", "provider:deepseek"]}', "org")
    a = capabilities.audit()
    assert a["ok"] and sorted(a["excluded"]) == ["feature:run-eta", "ui:sources"]
    assert [e["level"] for e in capabilities.excluded_new()] == ["org", "org"]


def test_the_anomaly_thread_is_not_even_created_when_excluded(monkeypatch):
    from context_compiler import anomaly_tick, baseline, incidents_api

    class Db:
        read_only = False

        def incident_connection(self):
            return None

    monkeypatch.setattr(anomaly_tick, "enabled", lambda env: True)
    monkeypatch.setattr(baseline, "status", lambda: "available")
    made = []
    monkeypatch.setattr(anomaly_tick, "AnomalyTicker", lambda *a, **k: made.append(1) or object())

    class State:
        pass

    class A:
        state = State()

    assert incidents_api.start_ticker(A, lambda: Db(), {"CC_ANOMALY": "on"}) is not None and made == [1]
    capabilities.load('{"exclude": ["feature:anomaly-detector"]}', "install")
    made.clear()
    assert incidents_api.start_ticker(A, lambda: Db(), {"CC_ANOMALY": "on"}) is None and made == []


# ---- safety controls are not capabilities ----

CORPUS = [
    "key sk-ant-api03-" + "A" * 40, "Authorization: Bearer abcdef0123456789abcdef0123", "plain text, nothing here",
    "AKIAIOSFODNN7EXAMPLE and ghp_" + "b" * 36, "mail me at jo.doe@example.com or call 415-555-0100",
    '{"x-api-key": "' + "k" * 32 + '"}', "",
]


def _safety_outputs() -> str:
    out = []
    for t in CORPUS:
        out.append(["redact", redact_secrets(t)])
        try:
            out.append(["detect", repr(_core.secret_guard_detect(t, True))])
        except Exception as e:  # noqa: BLE001 - a stale core: the same on both runs
            out.append(["detect", type(e).__name__])
    g = RunawayGuard(settings={"session_turns": Limit(3.0, 5.0), "session_usd": Limit(0.001, 0.002)}, clock=lambda: 1_000_000.0)
    for i in range(8):
        d = g.check(GuardRequest(run_id="r1", root_run_id="r1", turn_seq=i + 1, conv="c1", model="claude-sonnet-5-5",
                                 body_bytes=40_000 * (i + 1), request_id=f"q{i}", now=1_000_000.0 + i))
        out.append(["guard", repr(d)])
    return json.dumps(out, sort_keys=True)


def test_excluding_every_new_capability_leaves_the_safety_controls_byte_identical():
    before = _safety_outputs()
    assert "REDACTED" in before and '"guard"' in before
    assert capabilities.load(EXCLUDE_ALL, "install")["ok"]
    assert {e["id"] for e in capabilities.excluded_new()} == set(NEW_IDS)
    assert _safety_outputs() == before
    for name in ("scan", "redact", "moderation", "guard", "tool_gate", "budget", "audit"):  # a control cannot be named
        assert not capabilities.load(json.dumps({"exclude": [f"feature:{name}"]}))["ok"], name
    assert capabilities.audit()["excluded"]  # the refused offer left the previous good set in force


def test_an_excluded_gateway_is_an_excluded_source_never_red_or_amber():
    facts = {"now": 1_000_000.0, "mcp": {"known": True}, "excluded": {"mcp": True, "a2a": True}}
    v = json.loads(_core.sources_verdict(json.dumps(facts)))
    st = {s["id"]: s["state"] for s in v["sources"]}
    assert st["mcp"] == st["a2a"] == "excluded"
    assert v["chip"]["colour"] not in ("red", "amber")
    assert all(w.get("source") not in ("mcp", "a2a") for w in v["warnings"])
