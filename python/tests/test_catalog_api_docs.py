"""docs/api/catalog.md lists every route of the Context catalog page's endpoints (catalog_view_api), and the module's route
table is the real one (no route registered but unlisted, none listed but missing)."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

fastapi = pytest.importorskip("fastapi")

from context_compiler import catalog_view_api  # noqa: E402

DOC = Path(__file__).resolve().parents[2] / "docs" / "api" / "catalog.md"


def _registered() -> set:
    from fastapi import FastAPI
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    noop = lambda *a, **k: None  # noqa: E731 - the routes are only registered here, never called
    catalog_view_api.register(app, SimpleNamespace(read=noop, write=noop, record=noop, answer=noop, mode=lambda: "local", cache=noop))
    return {(m, r.path) for r in app.routes for m in getattr(r, "methods", ()) if m not in ("HEAD", "OPTIONS")}


def test_the_route_table_is_the_registered_routes():
    assert _registered() == set(catalog_view_api.ROUTES)


def test_every_route_is_listed_in_the_api_doc():
    text = DOC.read_text(encoding="utf-8")
    missing = [f"{m} {p}" for m, p in (*catalog_view_api.ROUTES, *catalog_view_api.EXTENDED) if f"{m} {p}" not in text]
    assert not missing, f"not in docs/api/catalog.md: {missing}"
