"""GET /api/attachments/summary: declared in ROUTE_PERMISSIONS, authenticated, validated (fake DB)."""
from contextlib import nullcontext

import pytest

from context_compiler import attachments_store as store

RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"


class FakePool:
    def connection(self, timeout=None):
        return nullcontext(object())


class FakeDB:
    read_only = False
    _pool = FakePool()

    def reap_stale_spans(self, *a, **k):
        return 0


def test_the_summary_route_validates_and_is_declared(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from context_compiler.dashboard import access, server
    from context_compiler.dashboard.auth import create_token
    assert access.ROUTE_PERMISSIONS[("GET", "/api/attachments/summary")] == "read"
    seen = []
    monkeypatch.setattr(store, "summary", lambda conn, since, run_id=None: seen.append(run_id) or {"uploads": 1})
    monkeypatch.setattr(server, "_get_db", lambda dsn: FakeDB())
    c = TestClient(server.create_app(""), raise_server_exceptions=False)
    assert c.get("/api/attachments/summary").status_code == 401
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    assert c.get("/api/attachments/summary?run_id=" + RUN.upper()).json() == {"uploads": 1}
    assert seen == [RUN]
    assert c.get("/api/attachments/summary?run_id=nope").status_code == 400
    assert c.get("/api/attachments/summary?since=garbage").status_code == 400
