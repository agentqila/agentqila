"""Every route of dashboard/actions_api.py is listed in docs/api/actions.md (the dashboard serves no OpenAPI page, so this
file is the API reference for the Action Center)."""
from __future__ import annotations

from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")

from context_compiler.dashboard import actions_api  # noqa: E402

DOC = Path(__file__).resolve().parents[2] / "docs" / "api" / "actions.md"
API_INDEX = Path(__file__).resolve().parents[2] / "docs-site" / "docs" / "reference" / "api.md"


def _routes() -> set:
    app = fastapi.FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    actions_api.register_routes(app, lambda: None, None)
    return {(m, r.path) for r in app.routes if hasattr(r, "methods") for m in r.methods if m != "HEAD"}


def test_the_expected_routes_are_registered():
    got = _routes()
    for want in (("GET", "/api/actions"), ("GET", "/api/runs/{run_id}/actions"), ("POST", "/api/actions/{key}/state"),
                 ("POST", "/api/actions/{key}/preview"), ("POST", "/api/actions/{key}/pilot"), ("POST", "/api/actions/{key}/promote"),
                 ("POST", "/api/actions/{key}/apply"), ("GET", "/api/actions/{key}/example-request")):
        assert want in got


def test_every_route_is_documented_with_its_method_and_path():
    text = DOC.read_text(encoding="utf-8")
    missing = [f"{m} {p}" for m, p in sorted(_routes()) if f"## {m} {p}" not in text]
    assert not missing, f"add these to docs/api/actions.md: {missing}"


def test_the_site_reference_points_at_the_actions_doc():
    assert "docs/api/actions.md" in API_INDEX.read_text(encoding="utf-8")
