"""The dashboard serves the rule builder's WebAssembly with its real MIME type (browsers compile it while it streams
in only then; the bundle also works without it, just slower)."""
import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


def test_wasm_assets_are_served_as_application_wasm(monkeypatch):
    from context_compiler.dashboard import server
    wasm = sorted((server.STATIC_DIR / "assets").glob("*.wasm"))
    assert wasm, "the dashboard bundle has no .wasm asset: run `npm run build` in dashboard/"
    monkeypatch.setattr(server, "_get_db", lambda dsn: None)
    c = TestClient(server.create_app(""))
    r = c.get(f"/assets/{wasm[0].name}")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/wasm"
