"""JSON answers over 1 KB leave the dashboard compressed for a browser that accepts it; the live event stream is never compressed
(a compressed stream would be held back until the buffer fills)."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi import FastAPI  # noqa: E402
from fastapi.responses import StreamingResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.middleware.gzip import GZipMiddleware  # noqa: E402

from context_compiler.dashboard import server  # noqa: E402


def test_the_dashboard_adds_the_gzip_middleware_unless_switched_off(monkeypatch, tmp_path):
    src = open(server.__file__, encoding="utf-8").read()
    assert "GZipMiddleware, minimum_size=1024" in src and 'CC_DASHBOARD_GZIP' in src


def test_json_is_compressed_and_the_event_stream_is_not():
    app = FastAPI()
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)

    @app.get("/api/big")
    def big():
        return {"rows": [{"id": i, "name": "conversation " + str(i)} for i in range(400)]}

    @app.get("/api/small")
    def small():
        return {"ok": True}

    @app.get("/api/events")
    def events():
        return StreamingResponse(iter([b"data: " + b"x" * 2000 + b"\n\n"]), media_type="text/event-stream")

    c = TestClient(app)
    h = {"Accept-Encoding": "gzip"}
    assert c.get("/api/big", headers=h).headers["content-encoding"] == "gzip"
    assert "content-encoding" not in c.get("/api/small", headers=h).headers
    assert "content-encoding" not in c.get("/api/events", headers=h).headers
    assert len(c.get("/api/big", headers=h).json()["rows"]) == 400
