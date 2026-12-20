"""Every span read carries `run_id`: the stored run of the span, or None (never a made-up value)."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone

import pytest

pytest.importorskip("fastapi")
from context_compiler import eval_trace_view as tv  # noqa: E402
from context_compiler.dashboard import server as srv  # noqa: E402

RUN = "11111111-1111-1111-1111-111111111111"
SPAN_A = "aaaaaaaa-1111-1111-1111-111111111111"
SPAN_B = "bbbbbbbb-1111-1111-1111-111111111111"
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _Conn:
    def execute(self, sql, params=None):
        if "LEFT JOIN cc_runs" in sql:
            return _Rows([])  # no lineage rows: the top-level run_id must not depend on them
        # span_id, agent_id, start, end, calls, quality, in, out, saved, pii, duration, session, user, metadata, run_id
        return _Rows([(SPAN_A, "main", NOW, None, 1, 1.0, 10, 5, 5, 0, 1.0, "", "", {}, RUN),
                      (SPAN_B, "legacy", NOW, None, 0, 1.0, 0, 0, 0, 0, 1.0, "", "", {}, None)])

    def rollback(self):
        pass


class _Pool:
    @contextmanager
    def connection(self):
        yield _Conn()


def test_span_list_carries_run_id_or_none():
    db = object.__new__(srv._DashboardDB)
    db._pool = _Pool()
    by = {s["span_id"]: s for s in db.query_spans(limit=5)}
    assert by[SPAN_A]["run_id"] == RUN
    assert by[SPAN_B]["run_id"] is None


def test_trace_view_spans_carry_run_id_or_none():
    tl = {"run_id": RUN, "truncated": False, "turns": [{"turn_seq": 1, "title": "t", "requests": 1, "cost_usd": 0.0, "events": [
        {"kind": "tool", "span_id": "s1", "run_id": RUN, "name": "kb_search", "time": "2026-11-19T10:00:01+00:00", "duration_ms": 3},
        {"kind": "tool", "span_id": "s2", "name": "x", "time": "2026-11-19T10:00:02+00:00", "duration_ms": 3}]}]}
    d = tv.build(tl, [], {"privacy_mode": "standard", "store_content": True, "can_read_text": True})
    by = {s["id"]: s for s in d["spans"]}
    assert by["s1"]["run_id"] == RUN and by["s2"]["run_id"] is None


def test_api_doc_describes_the_field():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[2] / "docs" / "api" / "spans.md").read_text(encoding="utf-8")
    for route in ("GET /api/spans", "GET /api/runs/{run_id}/trace-view", "GET /api/runs/{run_id}/timeline"):
        assert route in text
    assert "`run_id`" in text and "null" in text
