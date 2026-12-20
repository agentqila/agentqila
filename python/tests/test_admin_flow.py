"""The Admin console guide: Rust owns the table (cc-policy::admin_flow, its consistency is tested there); these tests prove the
thin route serves it unchanged and that the access lists carry the route."""
import pytest

from context_compiler import admin_flow_api as af


def test_guide_comes_from_the_core_and_is_ordered():
    g = af.guide()
    assert g["ok"] is True
    assert [s["n"] for s in g["steps"]] == list(range(1, len(g["steps"]) + 1))
    ids = [s["id"] for s in g["steps"]]
    assert ids.index("people") < ids.index("models") < ids.index("review")
    assert all(1 <= len(s["short"]) <= 14 and s["icon"] for s in g["steps"])  # the stepper chips never truncate
    pages = {p["page"]: p for p in g["pages"]}
    assert pages["incident-detector"]["step"] == "review" and pages["incident-detector"]["depends_on"]
    assert {"label", "page", "path"} <= set(pages["users"]["feeds"][0])


def test_route_serves_it_to_a_reader():
    pytest.importorskip("fastapi")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    af.register_routes(app)
    r = TestClient(app).get("/api/admin/flow")
    assert r.status_code == 200 and r.json() == af.guide()


def test_access_lists_carry_the_route():
    from context_compiler.dashboard import access, scope
    assert access.ROUTE_PERMISSIONS[("GET", "/api/admin/flow")] == "read"
    assert scope.ROUTE_SCOPES[("GET", "/api/admin/flow")] == scope.GLOBAL
