"""Evaluation trace viewer (E7): span rows, score attachment and the three text gates (Rust decides)."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler import eval_trace_view as tv  # noqa: E402

RUN = "11111111-1111-1111-1111-111111111111"
REASON = "the answer claims a refund policy the context never states"
VIEW = {"privacy_mode": "standard", "store_content": True, "can_read_text": True}


def _timeline():
    return {"run_id": RUN, "truncated": False, "turns": [{"turn_seq": 1, "title": "refund question", "requests": 2, "cost_usd": 0.02, "events": [
        {"kind": "request", "request_id": "r1", "name": "claude", "time": "2026-11-19T10:00:00+00:00", "latency_ms": 900, "input_tokens": 100,
         "cache_read_tokens": 50, "output_tokens": 20, "cost_usd": 0.01},
        {"kind": "tool", "span_id": "s1", "name": "kb_search", "time": "2026-11-19T10:00:01+00:00", "duration_ms": 300, "status": "ok", "input_tokens": 5, "output_tokens": 400},
        {"kind": "request", "request_id": "r2", "name": "claude", "time": "2026-11-19T10:00:02+00:00", "latency_ms": 1200, "input_tokens": 500, "output_tokens": 80, "cost_usd": 0.02}]}]}


def _scores():
    when = "2026-11-19T10:01:00+00:00"
    return [{"metric": "faithfulness", "score": 2.0, "unscored": False, "unscored_code": None, "reason": REASON, "judge_model": "m", "rubric_id": "r",
             "rubric_version": "1", "cost_usd": 0.001, "created_at": when},
            {"metric": "plan_adherence", "score": None, "unscored": True, "unscored_code": "not_measurable_no_plan", "reason": None, "judge_model": "m",
             "rubric_id": "r", "rubric_version": "1", "cost_usd": 0.0, "created_at": when}]


def test_spans_carry_size_latency_cost_and_scores():
    d = tv.build(_timeline(), _scores(), VIEW)
    by = {s["id"]: s for s in d["spans"]}
    assert by["r1"]["category"] == "model" and by["r1"]["duration_ms"] == 900 and by["r1"]["input_tokens"] == 150 and by["r1"]["cost_usd"] == 0.01
    assert by["s1"]["category"] == "retrieval" and by["s1"]["output_tokens"] == 400
    assert by["r2"]["scores"] == ["faithfulness"] and by["s1"]["scores"] == ["faithfulness", "plan_adherence"] and by["r1"]["scores"] == []


def test_score_names_its_evidence_and_reason():
    f = {s["metric"]: s for s in tv.build(_timeline(), _scores(), VIEW)["scores"]}["faithfulness"]
    assert f["span_ids"] == ["r2", "s1"] and f["reason"] == REASON
    assert [(k["key"], k["found"]) for k in f["evidence"]] == [("response", True), ("retrieval_context", True)]


def test_score_without_a_matching_span_says_so():
    p = {s["metric"]: s for s in tv.build(_timeline(), _scores(), VIEW)["scores"]}["plan_adherence"]
    assert p["span_ids"] == ["s1"] and p["unscored_code"] == "not_measurable_no_plan"
    assert [k for k in p["evidence"] if k["key"] == "plan"][0]["found"] is False


@pytest.mark.parametrize("viewer,code", [
    ({"privacy_mode": "standard", "store_content": True, "can_read_text": False}, "role"),
    ({"privacy_mode": "standard", "store_content": None, "can_read_text": True}, "storage_off"),
    ({"privacy_mode": "sealed", "store_content": True, "can_read_text": True}, "sealed"),
    ({"privacy_mode": "encrypted", "store_content": True, "can_read_text": True}, "encrypted"),
])
def test_text_withheld_but_structure_and_numbers_kept(viewer, code):
    d = tv.build(_timeline(), _scores(), viewer)
    assert d["visibility"]["code"] == code and d["visibility"]["text"] is False and d["visibility"]["message"]
    assert REASON not in str(d) and "refund question" not in str(d)
    f = [s for s in d["scores"] if s["metric"] == "faithfulness"][0]
    assert f["reason"] is None and f["has_reason"] is True and f["score"] == 2.0 and f["span_ids"]
    assert len(d["spans"]) == 3 and d["spans"][0]["duration_ms"] == 900


def test_messages_use_the_existing_words():
    assert "cannot see stored text" in tv.build(_timeline(), [], {"privacy_mode": "standard", "store_content": True, "can_read_text": False})["visibility"]["message"]
    assert "off by default" in tv.build(_timeline(), [], {"privacy_mode": "standard", "store_content": False, "can_read_text": True})["visibility"]["message"]


class _Conn:
    def __init__(self, rows):
        self.rows = rows
        self.sql = []

    def execute(self, sql, args=()):
        self.sql.append((sql, args))
        return self

    def fetchall(self):
        return self.rows

    def rollback(self):
        pass


class _Db:
    def __init__(self, rows):
        self.conn = _Conn(rows)
        self._pool = self

    @contextmanager
    def connection(self):
        yield self.conn

    def query_run_timeline(self, run_id, order="desc"):
        return _timeline() if run_id == RUN else None


def _client(rows, can=True, store=True, mode="standard"):
    app = FastAPI()
    db = _Db(rows)
    tv.register_routes(app, lambda: db, lambda request: ("ws_default", None), lambda ws: (mode, store, "content"), lambda request: can,
                       lambda v: len(v) == 36, lambda code, msg: __import__("starlette.responses", fromlist=["JSONResponse"]).JSONResponse({"error": msg}, status_code=code))
    return TestClient(app), db


def test_route_reads_scores_by_workspace_and_gates_reason():
    when = datetime(2026, 11, 19, 10, 1, tzinfo=timezone.utc)
    rows = [("faithfulness", 2.0, False, None, REASON, "m", "r", "1", 0.001, when)]
    c, db = _client(rows, can=False)
    d = c.get(f"/api/runs/{RUN}/trace-view").json()
    assert d["visibility"]["code"] == "role" and d["scores"][0]["reason"] is None and REASON not in c.get(f"/api/runs/{RUN}/trace-view").text
    assert db.conn.sql[0][1][0] == "default" and db.conn.sql[0][1][1] == RUN
    ok, _ = _client(rows)
    assert ok.get(f"/api/runs/{RUN}/trace-view").json()["scores"][0]["reason"] == REASON


def test_route_errors():
    c, _ = _client([])
    assert c.get("/api/runs/not-a-run/trace-view").status_code == 400
    assert c.get("/api/runs/22222222-2222-2222-2222-222222222222/trace-view").status_code == 404


def test_low_scoring_runs_returns_ids_and_numbers_only():
    when = datetime(2026, 11, 19, 10, 1, tzinfo=timezone.utc)
    c, db = _client([(RUN, 1.0, when), ("junk", 0.5, when)])
    d = c.get("/api/eval/low-scoring-runs?metric=faithfulness&agent=support").json()
    assert d["runs"] == [{"run_id": RUN, "score": 1.0, "created_at": when.isoformat()}]
    assert db.conn.sql[0][1][2:4] == ("faithfulness", "support") or "faithfulness" in db.conn.sql[0][1]
    assert c.get("/api/eval/low-scoring-runs").status_code == 422
