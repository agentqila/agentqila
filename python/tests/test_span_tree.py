"""Span hierarchy: parent_id / depth / path on the span list, and GET /api/spans/{id}/tree.

A fake pool answers the three query shapes from an in-memory span table (an upward recursive walk, the per-level lateral
child read, the child counts); the Rust core (`_core.span_placements` / `span_subtree`) does the real work. The query
count is the performance guard: a page costs ONE recursive query, never one per row."""
from __future__ import annotations

import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler.dashboard import server as srv  # noqa: E402

T0 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")


def _id(n: int) -> str:
    return str(uuid.UUID(int=n))


class Spans:
    """span_id -> (parent, kind, name, start offset seconds)."""
    def __init__(self):
        self.rows: dict[str, tuple] = {}

    def add(self, n, parent, kind, name="", at=0):
        self.rows[_id(n)] = (_id(parent) if parent else None, kind, name or f"{kind}-{n}", at)
        return _id(n)

    def children(self, pid):
        return sorted(((k, v) for k, v in self.rows.items() if v[0] == pid), key=lambda kv: (kv[1][3], kv[0]))


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _Conn:
    def __init__(self, spans, log):
        self.s, self.log = spans, log

    def _node(self, k):
        p, kind, name, at = self.s.rows[k]
        return (uuid.UUID(k), uuid.UUID(p) if p else None, kind, name, "agent", 3, T0 + timedelta(seconds=at), None, None)

    def execute(self, sql, params=None):
        self.log.append(sql)
        p = params or {}
        if "WITH RECURSIVE up" in sql:
            out = []
            for o in p["ids"]:
                cur, d = o, 0
                while cur in self.s.rows and d <= p["cap"]:
                    par, kind, name, _ = self.s.rows[cur]
                    out.append((uuid.UUID(o), uuid.UUID(cur), uuid.UUID(par) if par else None, kind, name, d))
                    if not par:
                        break
                    cur, d = par, d + 1
            return _Rows(out)
        if "FROM unnest(" in sql:
            out = []
            for f in p["ids"]:
                out += [self._node(k) for k, _ in self.s.children(f)[: p["lim"]]]
            return _Rows(out)
        if "count(*) FROM cc_spans WHERE parent_span_id" in sql:
            return _Rows([(uuid.UUID(i), len(self.s.children(i))) for i in p["ids"] if self.s.children(i)])
        if "WHERE c.span_id = %(id)s" in sql:
            return _Rows([self._node(p["id"])] if p["id"] in self.s.rows else [])
        if "LEFT JOIN cc_runs" in sql:
            return _Rows([])
        # the list query: span_id, agent, start, end, calls, quality, in, out, saved, pii, duration, session, user, meta, run
        pool = [kv for kv in self.s.rows.items() if not ("parent_span_id IS NULL" in sql and kv[1][0])]
        newest = sorted(pool, key=lambda kv: -kv[1][3])[: p.get("limit", 50)]
        return _Rows([(uuid.UUID(k), v[2], T0 + timedelta(seconds=v[3]), None, 1, 1.0, 1, 1, 0, 0, 1.0, "", "", {}, None)
                      for k, v in newest])

    def rollback(self):
        pass


class _Pool:
    def __init__(self, spans, log):
        self.s, self.log = spans, log

    @contextmanager
    def connection(self):
        yield _Conn(self.s, self.log)


def _db(spans):
    log: list[str] = []
    db = object.__new__(srv._DashboardDB)
    db._pool = _Pool(spans, log)
    return db, log


def _chain():
    s = Spans()
    s.add(1, None, "conversation", "conv", 0)
    s.add(2, 1, "run", "the-run", 1)
    s.add(3, 2, "agent", "main", 2)
    s.add(4, 3, "tool", "Read", 3)
    s.add(5, 3, "tool", "Edit", 4)
    return s


def test_list_spans_carry_parent_depth_and_path():
    s = _chain()
    db, _ = _db(s)
    by = {x["span_id"]: x for x in db.query_spans(limit=10)}
    tool = by[_id(4)]
    assert tool["parent_id"] == _id(3) and tool["depth"] == 3
    assert [(c["kind"], c["span_id"]) for c in tool["path"]] == [("conversation", _id(1)), ("run", _id(2)), ("agent", _id(3))]
    assert by[_id(1)]["parent_id"] is None and by[_id(1)]["depth"] == 0 and by[_id(1)]["path"] == []
    assert "run_id" in tool and "call_count" in tool  # existing fields are untouched


def test_a_page_costs_one_recursive_query_not_one_per_row():
    s = _chain()
    for n in range(100, 300):  # 200 more tools under the agent
        s.add(n, 3, "tool", f"t{n}", n)
    db, log = _db(s)
    rows = db.query_spans(limit=200)
    assert len(rows) == 200
    rec = [q for q in log if "WITH RECURSIVE" in q]
    assert len(rec) == 1, "depth/path for the whole page must come from ONE recursive query"
    assert len(log) <= 4, log  # list + placement + child counts + lineage, whatever the number of rows
    assert all(x["depth"] == 3 for x in rows if x["span_id"] != _id(3))


def test_list_spans_carry_child_count_and_roots_filter_keeps_top_level_only():
    s = _chain()
    db, _ = _db(s)
    by = {x["span_id"]: x for x in db.query_spans(limit=10)}
    assert by[_id(3)]["child_count"] == 2 and by[_id(4)]["child_count"] == 0 and by[_id(1)]["child_count"] == 1
    top = db.query_spans(limit=10, roots=True)
    assert [x["span_id"] for x in top] == [_id(1)] and top[0]["depth"] == 0


def test_a_cycle_and_a_missing_parent_do_not_loop_or_crash():
    s = Spans()
    s.add(10, 11, "run", "a")
    s.add(11, 10, "run", "b")
    s.add(12, 99, "tool", "orphan")  # parent 99 does not exist
    db, _ = _db(s)
    by = db.query_span_placements([_id(10), _id(12)])
    assert by[_id(10)]["truncated"] is True and by[_id(10)]["depth"] <= 1
    assert by[_id(12)]["depth"] == 0 and by[_id(12)]["parent_id"] == _id(99) and by[_id(12)]["truncated"] is False
    assert db.query_span_tree(_id(10), 5, 6)["tree"]["children"][0]["children"] == []


def test_depth_is_capped():
    s = Spans()
    for n in range(1, 40):
        s.add(n, n + 1 if n < 39 else None, "run", f"r{n}")
    db, _ = _db(s)
    p = db.query_span_placements([_id(1)])[_id(1)]
    assert p["depth"] == srv._DashboardDB.SPAN_PATH_MAX and p["truncated"] is True
    assert p["path"][-1]["span_id"] == _id(2)  # nearest ancestors kept


def test_tree_children_are_capped_with_has_more_and_counts():
    s = _chain()
    db, _ = _db(s)
    out = db.query_span_tree(_id(3), limit=1, max_depth=1)
    t = out["tree"]
    assert [c["span_id"] for c in out["ancestors"]] == [_id(1), _id(2)]
    assert t["child_count"] == 2 and t["has_more"] is True and len(t["children"]) == 1
    assert t["children"][0]["children_loaded"] is False and t["children"][0]["child_count"] == 0
    full = db.query_span_tree(_id(2), limit=10, max_depth=2)["tree"]
    assert full["children"][0]["children"][0]["span_id"] == _id(4) and full["has_more"] is False
    assert db.query_span_tree(_id(999), 5, 1) is None


def test_tree_costs_a_query_per_level_not_per_node():
    s = _chain()
    db, log = _db(s)
    db.query_span_tree(_id(1), limit=50, max_depth=3)
    assert len([q for q in log if "FROM unnest(" in q]) == 3
    assert len([q for q in log if "count(*)" in q]) == 1


def _client(monkeypatch, db):
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(srv, "_get_db", lambda dsn: db)
    c = TestClient(srv.create_app(""))
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_the_tree_route(monkeypatch):
    s = _chain()
    db, _ = _db(s)
    db.reap_stale_spans = lambda *a, **k: 0
    c = _client(monkeypatch, db)
    r = c.get(f"/api/spans/{_id(3)}/tree?limit=1&max_depth=1")
    assert r.status_code == 200
    body = r.json()
    assert body["tree"]["has_more"] is True and body["depth"] == 2 and len(body["ancestors"]) == 2
    assert c.get(f"/api/spans/{_id(999)}/tree").status_code == 404
    assert c.get("/api/spans/not-a-uuid/tree").status_code == 400
    assert c.get(f"/api/spans/{_id(3)}/tree?limit=100000").status_code == 422
    assert c.get(f"/api/spans/{_id(3)}/tree?max_depth=99").status_code == 422


def test_the_tree_route_has_the_same_permission_and_scope_as_the_other_span_reads():
    from context_compiler.dashboard import access, scope
    k = ("GET", "/api/spans/{span_id}/tree")
    assert access.ROUTE_PERMISSIONS[k] == access.ROUTE_PERMISSIONS[("GET", "/api/spans/{span_id}/calls")] == "read"
    assert scope.ROUTE_SCOPES[k] == scope.ROUTE_SCOPES[("GET", "/api/spans/{span_id}/calls")]


def test_the_api_doc_lists_the_hierarchy_fields_and_route():
    text = (Path(__file__).resolve().parents[2] / "docs" / "api" / "spans.md").read_text(encoding="utf-8")
    for needle in ("GET /api/spans/{span_id}/tree", "parent_id", "depth", "path", "max_depth", "limit", "has_more",
                   "child_count", "ancestors"):
        assert needle in text, needle
