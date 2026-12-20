"""What compression could touch: the proxy records each request's scope on its usage_record step, the core sums a
window, /api/compression/scope serves it (real app, fake DB), and the record holds no content."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import _core, trace as tr  # noqa: E402
from context_compiler.dashboard import server as srv, series  # noqa: E402

BODY = {"model": "m", "system": "You are helpful.", "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
        "messages": [{"role": "user", "content": "first question"},
                     {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]},
                     {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "file one\nfile two"},
                                                  {"type": "image", "source": {"type": "base64", "data": "AAAABBBBCCCC"}},
                                                  {"type": "text", "text": "now what"}]}]}


def _bytes(d):
    return json.dumps(d, separators=(",", ":")).encode()


def test_the_proxy_records_a_content_free_scope_on_the_usage_row():
    sent = json.loads(json.dumps(BODY))
    sent["messages"][2]["content"][0]["content"] = "file one"
    trace = SimpleNamespace(usage_detail={}, content=[])
    tr.record_compression_scope(trace, _bytes(BODY), _bytes(sent))
    rec = trace.usage_detail["compression_scope"]
    assert rec["parts"]["tool_results"]["bytes_after"] < rec["parts"]["tool_results"]["bytes_before"]
    assert rec["parts"]["images"]["bytes_before"] == 12 == rec["parts"]["images"]["bytes_after"]
    assert rec["untouchable"]["bytes_before"] == rec["untouchable"]["bytes_after"]
    assert "AAAABBBB" not in json.dumps(rec) and "first question" not in json.dumps(rec)
    # not JSON: no record, no failure
    t2 = SimpleNamespace(usage_detail={}, content=[])
    tr.record_compression_scope(t2, b"nope", b"nope")
    assert t2.usage_detail == {}


class _Pool:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    def connection(self):
        pool = self

        class _C:
            def __enter__(s):
                return s

            def __exit__(s, *a):
                return False

            def execute(s, sql, params):
                pool.sql.append((sql, params))
                return SimpleNamespace(fetchall=lambda: pool.rows, fetchone=lambda: (7,))
        return _C()


def test_the_window_is_summed_by_the_core():
    rec = json.loads(_core.compression_scope(_bytes(BODY), _bytes(BODY), json.dumps([["compiler", "applied", 10, 4]])))
    pool = _Pool([(rec,), (rec,), ("junk",)])
    out = series.compression_reach(pool, "24h")
    assert out["requests"] == 2 and out["range"] == "24h" and out["truncated"] is False
    assert out["window_requests"] == 7  # "2 of 7 requests": the page prints how many of the window's calls it covers
    assert out["parts"]["images"]["bytes_before"] == 24
    assert out["steps"] == [{"name": "compiler", "requests": 2, "applied": 2, "skipped": 0, "saved_tokens": 12}]
    assert "usage_record" in pool.sql[0][0] and "compression_scope" in pool.sql[0][0]


class _DB:
    read_only = False

    def __init__(self):
        self.calls = []

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_compression_reach(self, range_id, f):
        self.calls.append((range_id, f))
        return {"requests": 0, "range": range_id, "parts": {}, "steps": []}


def test_the_route_validates_the_range_and_reads_through_the_real_app(monkeypatch):
    from context_compiler.dashboard.auth import create_token
    db = _DB()
    monkeypatch.setattr(srv, "_get_db", lambda dsn: db)
    c = TestClient(srv.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    assert c.get("/api/compression/scope?range=7d").json()["range"] == "7d"
    assert c.get("/api/compression/scope").status_code == 200
    assert c.get("/api/compression/scope?range=1y").status_code == 400
    assert db.calls[0] == ("7d", None)  # local mode: no run filter


def test_the_route_is_read_and_workspace_scoped():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES, WORKSPACE
    key = ("GET", "/api/compression/scope")
    assert ROUTE_PERMISSIONS[key] == "read" and ROUTE_SCOPES[key] == WORKSPACE
