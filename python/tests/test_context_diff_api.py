"""Workbench M2a: GET /api/context-diff (fake DB pool, no Postgres)."""
from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import context_units as cu  # noqa: E402
from context_compiler.trace import TraceRecorder  # noqa: E402

A = "5b0c6f3e-8a51-4c1e-9d4e-0f6f0d1b2c3a"
B = "9e1d2c3b-4a5f-4e6d-8c7b-1a2b3c4d5e6f"
SECRET = bytes(range(32))
BODY = "a long enough file body for the fingerprint"


def _row(rid, after, refs=(), ok=True):
    t = TraceRecorder(request_id=rid)
    t.context_unit("m1.0", "tool", "Read", "toolu_01", BODY, after)
    r = cu.build_row(t, SECRET, workspace="ws", referenced=list(refs))
    r["response_ok"] = ok
    return r


class _Conn:
    def __init__(self, rows, missing=False):
        self.rows, self.missing, self._last = rows, missing, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        if self.missing and "cc_context_manifest" in sql:
            e = Exception("missing")
            e.sqlstate = "42P01"
            raise e
        if "cc_context_manifest" in sql:
            r = self.rows.get(params[0])
            if r is not None and len(params) > 1 and r["workspace_id"] not in params[1]:
                r = None
            self._last = [] if r is None else [(r["request_id"], r["workspace_id"], r["conversation_id"], r["keyed"],
                                               r["response_ok"], json.dumps(r["units"]), json.dumps(r["referenced"]),
                                               r.get("key_id"), r.get("dropped", 0))]
        else:
            self._last = [("compiler", "applied", 11, 0)]
        return self

    def fetchall(self):
        return self._last


class FakeDB:
    def __init__(self, conn):
        self._pool = type("P", (), {"connection": lambda s: conn})()

    def reap_stale_spans(self, *a, **k):
        return 0


def _client(monkeypatch, conn):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: FakeDB(conn))
    c = TestClient(server.create_app(""))
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_context_diff_flags_a_removed_referenced_unit(monkeypatch):
    rows = {A: _row(A, BODY), B: _row(B, "", refs=["toolu_01"], ok=None)}
    d = _client(monkeypatch, _Conn(rows)).get(f"/api/context-diff?a={A}&b={B}").json()
    assert d["verdict"] == "suspected context problem"
    assert d["outcome_b"] == "no data"
    assert d["stages_b"][0]["component"] == "compiler"
    assert BODY not in json.dumps(d)


def test_context_diff_no_data_when_not_recorded_or_table_missing(monkeypatch):
    c = _client(monkeypatch, _Conn({A: _row(A, BODY)}))
    assert c.get(f"/api/context-diff?a={A}&b={B}").json()["verdict"] == "no data"
    c = _client(monkeypatch, _Conn({}, missing=True))
    assert c.get(f"/api/context-diff?a={A}&b={B}").json()["verdict"] == "no data"


def test_context_diff_rejects_bad_ids(monkeypatch):
    assert _client(monkeypatch, _Conn({})).get("/api/context-diff?a=x&b=y").status_code == 400


def test_context_diff_needs_auth(monkeypatch):
    from context_compiler.dashboard import server
    monkeypatch.setattr(server, "_get_db", lambda dsn: FakeDB(_Conn({})))
    assert TestClient(server.create_app("")).get(f"/api/context-diff?a={A}&b={B}").status_code in (401, 403)


def test_another_workspace_gets_the_same_no_data_answer_and_no_counts(monkeypatch):
    from context_compiler.dashboard import scope
    rows = {A: _row(A, BODY), B: _row(B, "", refs=["toolu_01"])}
    monkeypatch.setattr(scope, "workspace_filter", lambda: {"workspace": "other", "namespaces": [], "org_wide": False})
    c = _client(monkeypatch, _Conn(rows))
    theirs = c.get(f"/api/context-diff?a={A}&b={B}").json()
    unrecorded = _client(monkeypatch, _Conn({})).get(f"/api/context-diff?a={A}&b={B}").json()
    assert theirs == unrecorded and theirs["verdict"] == "no data"
    assert "summary" not in theirs and "stages_a" not in theirs and "missing" not in theirs
    monkeypatch.setattr(scope, "workspace_filter", lambda: {"workspace": "ws", "namespaces": [], "org_wide": False})
    assert c.get(f"/api/context-diff?a={A}&b={B}").json()["verdict"] == "suspected context problem"


def test_token_figures_are_labelled_estimates(monkeypatch):
    rows = {A: _row(A, BODY), B: _row(B, "")}
    d = _client(monkeypatch, _Conn(rows)).get(f"/api/context-diff?a={A}&b={B}").json()
    assert "est_tokens_sent_a" in d["summary"] and d["token_figures"].startswith("est.")


def test_a_key_rotation_is_noted_and_fingerprint_changes_are_not_compared(monkeypatch):
    a, b = _row(A, BODY), _row(B, BODY)
    b["key_id"] = "0badc0de"  # same slot, fingerprinted under another key
    d = _client(monkeypatch, _Conn({A: a, B: b})).get(f"/api/context-diff?a={A}&b={B}").json()
    assert any("different keys" in n and "not comparable" in n for n in d["notes"])
    assert all(r["permitted_changed"] is None and r["sent_changed"] is None for r in d["rows"])
    assert d["verdict"] == "no suspected context problem found"


def test_units_dropped_by_the_cap_are_noted(monkeypatch):
    a, b = _row(A, BODY), _row(B, BODY)
    b["dropped"] = 3
    d = _client(monkeypatch, _Conn({A: a, B: b})).get(f"/api/context-diff?a={A}&b={B}").json()
    assert any("3 units dropped by the recording cap on side B" in n for n in d["notes"])
