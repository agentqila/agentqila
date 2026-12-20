"""Enforcement coverage routes (governance plan G-D) without a database: the gates, the audit-first target change, the refusals.

The routes are thin: Rust (`_core.coverage_op`) validates a target and computes every figure; these tests drive the HTTP layer
over a fake store. The route list, the permission classes and the scope class are pinned by test_access_matrix.py; the figures
and the roll-up by test_enforcement_coverage_pg.py (scratch Postgres)."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from context_compiler import enforcement_coverage as ec
from context_compiler import enforcement_coverage_api as api
from context_compiler.dashboard import access, scope

GOOD = {"scope_kind": "application", "scope_id": "app_a", "target_pct": 95, "alerts_on": True}


class _Conn:
    def commit(self): ...
    def rollback(self): ...
    def __enter__(self): return self
    def __exit__(self, *a): return False


class _Pool:
    def connection(self): return _Conn()


class _Db:
    read_only = False
    _pool = _Pool()


def _app(monkeypatch, *, enabled=True, audit_fails=False, scoped_refusal=None, put_target=None):
    events: list = []
    monkeypatch.setattr(ec, "flag_on", lambda env=None: enabled)
    monkeypatch.setattr(ec, "enabled_for", lambda conn, ws, env=None: enabled)
    monkeypatch.setattr(ec, "put_target", put_target or (lambda conn, ws, body, actor: events.append(("apply", body)) or {"cleared": False, **body}))
    monkeypatch.setattr(ec, "refresh_and_alert", lambda c, ws, now: {})
    monkeypatch.setattr(ec, "report", lambda c, ws, days, group_by, now, application=None: events.append(("report", days, group_by, application)) or
                        {"groups": [{"key": application or "x", "calls": 1}], "application_known": True, "limits": "l"})
    monkeypatch.setattr(ec, "list_targets", lambda c, ws: [])

    async def audit(actor, action, subject, request, detail=""):
        if audit_fails:
            raise RuntimeError("audit down")
        events.append(("audit", action, subject))

    def scoped(request, write=False):
        return (None, scoped_refusal) if scoped_refusal is not None else ("ws_a", None)

    app = FastAPI()
    api.register_routes(app, lambda: _Db(), audit, scoped, clock=lambda: 1_763_000_000_000)
    return TestClient(app), events


def test_flag_off_every_route_is_404_and_nothing_runs(monkeypatch):
    c, events = _app(monkeypatch, enabled=False)
    for method, path in (("GET", "/api/governance/coverage"), ("GET", "/api/governance/coverage/targets"), ("GET", "/api/governance/coverage/app_a"),
                         ("PUT", "/api/governance/coverage/targets")):
        r = c.request(method, path, json=GOOD if method == "PUT" else None)
        assert (r.status_code, r.json()) == (404, {"error": "coverage_disabled"}), path
    assert events == []


def test_scope_refusal_is_passed_through_before_anything_else(monkeypatch):
    c, events = _app(monkeypatch, scoped_refusal=JSONResponse({"error": "workspace_required"}, status_code=400))
    assert c.get("/api/governance/coverage").status_code == 400
    assert c.put("/api/governance/coverage/targets", json=GOOD).status_code == 400
    assert events == []


def test_group_by_is_a_closed_set_and_days_are_clamped_by_rust_side_store(monkeypatch):
    c, events = _app(monkeypatch)
    assert c.get("/api/governance/coverage?group_by=nonsense").status_code == 422
    assert c.get("/api/governance/coverage?days=30&group_by=workspace").status_code == 200
    assert ("report", 30, "workspace", None) in events


def test_target_change_is_audited_before_it_is_applied(monkeypatch):
    c, events = _app(monkeypatch)
    r = c.put("/api/governance/coverage/targets", json=GOOD)
    assert r.status_code == 200 and r.json()["target_pct"] == 95
    assert [e[0] for e in events] == ["audit", "apply"]
    assert events[0] == ("audit", "coverage_target_change", "application:app_a")


def test_when_the_audit_row_cannot_be_written_the_target_is_not_applied(monkeypatch):
    c, events = _app(monkeypatch, audit_fails=True)
    r = c.put("/api/governance/coverage/targets", json=GOOD)
    assert r.status_code == 503
    assert events == []


@pytest.mark.parametrize("bad", [
    {**GOOD, "target_pct": 0}, {**GOOD, "target_pct": 101}, {**GOOD, "min_calls": 0}, {**GOOD, "window_days": 99}, {**GOOD, "margin_pct": 60},
    {**GOOD, "scope_kind": "galaxy"}, {**GOOD, "alerts_on": "yes"}, {"scope_kind": "workspace", "scope_id": "a b", "target_pct": 90},
])
def test_an_invalid_target_is_refused_by_rust_unaudited_and_unapplied(monkeypatch, bad):
    c, events = _app(monkeypatch)
    r = c.put("/api/governance/coverage/targets", json=bad)
    assert r.status_code == 422 and r.json()["error"] == "invalid_target" and r.json()["errors"]
    assert events == []


def test_a_body_that_is_not_an_object_or_too_large_is_refused(monkeypatch):
    c, events = _app(monkeypatch)
    assert c.put("/api/governance/coverage/targets", content=b"[1]").status_code == 400
    assert c.put("/api/governance/coverage/targets", content=b"{" + b" " * 5000 + b"}").status_code == 400
    assert events == []


def test_a_store_refusal_becomes_422_with_the_code(monkeypatch):
    def refuse(conn, ws, body, actor):
        raise ValueError('[{"field": "scope_id", "code": "unknown_application"}]')
    c, _ = _app(monkeypatch, put_target=refuse)
    r = c.put("/api/governance/coverage/targets", json=GOOD)
    assert r.status_code == 422 and r.json()["errors"] == [{"field": "scope_id", "code": "unknown_application"}]


def test_route_classes_are_declared_in_the_access_and_scope_tables():
    """Reads are `read`, the target change `config`, all four on the caller's workspace."""
    expect = {("GET", "/api/governance/coverage"): "read", ("GET", "/api/governance/coverage/targets"): "read",
              ("GET", "/api/governance/coverage/{application}"): "read", ("PUT", "/api/governance/coverage/targets"): "config"}
    for route, perm in expect.items():
        assert access.ROUTE_PERMISSIONS[route] == perm, route
        assert scope.ROUTE_SCOPES[route] == scope.WORKSPACE, route


def test_the_feature_map_owns_the_page_the_routes_and_the_setting():
    """One Feature Map row (Rust) owns the nav key, the route prefix and the flag; community, default on, read-only, switchable."""
    from context_compiler import features
    row = next(r for r in features.feature_map()["features"] if r["id"] == "enforcement_coverage")
    assert row["category"] == "Governance" and row["edition"] == "community" and row["default_on"] is True
    assert row["nav"] == ["coverage"] and row["routes"] == ["/api/governance/coverage"] and row["switchable"] is True
    assert row["flag"][0] == "CC_ENFORCEMENT_COVERAGE" and "coverage" in features.feature_map()["nav_keys"]
    assert features.flag_on("enforcement_coverage", False, {}) is True
    assert features.flag_on("enforcement_coverage", False, {"CC_ENFORCEMENT_COVERAGE": "off"}) is False

