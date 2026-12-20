"""Route census of datasets and human review (evaluation v2, E3): every route is in both tables, who may call it is the route
table's permission (Rust's role answer), and the new tables carry row level security by workspace. No database needed."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402

from context_compiler import eval_review_api  # noqa: E402
from context_compiler.dashboard import access, scope  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    """The machine environment may name the live database; nothing in this file may reach it."""
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)


EXPECTED = {
    ("POST", "/api/eval/datasets/from-traces"): "config",
    ("POST", "/api/eval/datasets/generate"): "config",
    ("POST", "/api/eval/export-traces"): "config",
    ("POST", "/api/eval/import-run"): "read",
    ("PUT", "/api/eval/datasets/{name}/review-settings"): "config",
    ("POST", "/api/eval/review/assign"): "config",
    ("GET", "/api/eval/review/options"): "read",
    ("GET", "/api/eval/review/calibration"): "read",
    ("GET", "/api/eval/review/queue"): "content",
    ("POST", "/api/eval/review/claim"): "content",
    ("GET", "/api/eval/review/reviewers"): "content",
    ("POST", "/api/eval/review/labels"): "content",
    ("GET", "/api/eval/review/labels.csv"): "content",
    ("POST", "/api/eval/review/goldens"): "write",
    ("GET", "/api/eval/redteam/schema"): "read",
    ("GET", "/api/eval/simulate/schema"): "read",
}


def _routes():
    app = FastAPI()
    eval_review_api.register_routes(app, lambda: None, None, lambda ws: ("standard", True, "content"), lambda: [])
    return {(m, r.path) for r in app.routes for m in getattr(r, "methods", set()) if r.path.startswith("/api/eval") and m not in ("HEAD", "OPTIONS")}


def test_every_review_route_is_in_both_tables_with_the_intended_permission_and_workspace_scope():
    routes = _routes()
    assert routes == set(EXPECTED)
    for key, perm in EXPECTED.items():
        assert access.ROUTE_PERMISSIONS[key] == perm, key
        assert scope.ROUTE_SCOPES[key] == scope.WORKSPACE, key


def test_roles_decide_by_rust_a_viewer_cannot_see_content_or_create_an_operator_can_review_only_an_admin_creates():
    for key, perm in EXPECTED.items():
        assert Role.has_permission("admin", perm), key
    reviewer = {k for k, p in EXPECTED.items() if Role.has_permission("operator", p)}
    assert ("POST", "/api/eval/review/labels") in reviewer and ("POST", "/api/eval/review/goldens") in reviewer
    assert not ({("POST", "/api/eval/datasets/from-traces"), ("POST", "/api/eval/datasets/generate"), ("POST", "/api/eval/review/assign")} & reviewer)
    seen_by_viewer = {k for k, p in EXPECTED.items() if Role.has_permission("viewer", p)}
    assert seen_by_viewer == {("GET", "/api/eval/review/options"), ("GET", "/api/eval/review/calibration"), ("POST", "/api/eval/import-run"),
                              ("GET", "/api/eval/redteam/schema"), ("GET", "/api/eval/simulate/schema")}, "queue, labels and exports are content"


def test_the_new_tables_are_row_level_secured_by_workspace_and_in_the_eval_schema_block():
    from context_compiler import rls
    from pathlib import Path
    for t in ("cc_eval_item_reviews", "cc_eval_dataset_settings", "cc_eval_review_claims"):
        assert t in str(rls.__dict__.get("RLS_TABLES", "")) or t in Path(rls.__file__).read_text(encoding="utf-8"), t
    block = (Path(rls.__file__).parent / "metrics" / "schema.sql").read_text(encoding="utf-8").split("-- eval:begin", 1)[1].split("-- eval:end", 1)[0]
    for t in ("cc_eval_item_reviews", "cc_eval_dataset_settings", "cc_eval_review_claims"):
        assert f"CREATE TABLE IF NOT EXISTS {t}" in block
    assert "ALTER TABLE cc_eval_labels ADD COLUMN IF NOT EXISTS reason TEXT" in block


def test_a_viewer_gets_200_not_403_from_the_red_team_and_simulation_schema_routes(monkeypatch):
    """Both panels read these on load; a route with no declared permission answers every signed-in user 403."""
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
    from _dash import auth, make_user, remote_client
    from context_compiler.dashboard import server
    from test_dashboard_access import FakeDB
    monkeypatch.setattr(server, "_get_db", lambda dsn: FakeDB())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    app = server.create_app("")
    v = make_user(app, Role.VIEWER)
    c = remote_client(app)
    for path in ("/api/eval/redteam/schema", "/api/eval/simulate/schema"):
        r = c.get(path, headers=auth(v.token))
        assert r.status_code == 200, (path, r.status_code, r.text[:200])
