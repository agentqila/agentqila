"""Execution trace endpoints (fake DB) and their SQL (live Postgres, insert-only)."""
from __future__ import annotations

import os
import uuid

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler.trace import COMPONENT_IDS  # noqa: E402

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")

RID = "5b0c6f3e-8a51-4c1e-9d4e-0f6f0d1b2c3a"
PID = "9e1d2c3b-4a5f-4e6d-8c7b-1a2b3c4d5e6f"


class FakeDB:
    def __init__(self):
        self.graph_since = None

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_trace_request(self, request_id, packet_id=""):
        if request_id != RID:
            return None
        return {"request_id": RID, "created_at": "2026-10-10T10:00:00+00:00", "conversation_id": "c",
                "span_id": None, "agent_id": "claude-code", "usage": None,
                "packet": {"packet_id": packet_id, "source_type": "tool", "source_name": "Bash"} if packet_id else None,
                "steps": [
                    {"seq": 1, "component": "provider_policy", "action": "applied",
                     "decision": "anthropic+claude_code", "tokens_before": 0, "tokens_after": 0,
                     "duration_ms": 0.1, "detail": {}},
                    {"seq": 2, "component": "log_collapse", "action": "applied",
                     "decision": "1 of 2 items: 1,000 → 200 tokens", "tokens_before": 1000, "tokens_after": 200,
                     "duration_ms": 0.3,
                     "detail": {"items": 2, "truncated": 0,
                                "packets": [{"packet_id": PID, "action": "applied",
                                             "decision": "log collapse: 412 lines → 9",
                                             "tokens_before": 1000, "tokens_after": 200}],
                                "groups": {"tool/Bash": {"items": 2, "listed": 1, "action": "passed",
                                                         "decision": "no repeated noise", "mixed": False}}}}]}

    def query_trace_graph(self, since):
        self.graph_since = since
        return {"components": [{"component": "log_collapse", "requests": 2, "fired": 1, "tokens_before": 1000,
                                "tokens_after": 200, "usd": 0.004}],
                "actions": [{"component": "log_collapse", "action": "applied", "requests": 1}],
                "requests": 2, "recent": [{"request_id": RID, "created_at": "2026-10-10T10:00:00+00:00"}]}


@pytest.fixture
def db():
    return FakeDB()


def _client(monkeypatch, db, auth=True):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(server, "_get_db", lambda dsn: db)
    c = TestClient(server.create_app(""))
    if auth:
        c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


@pytest.fixture
def client(db, monkeypatch):
    return _client(monkeypatch, db)


def test_request_trace(client):
    d = client.get(f"/api/trace/request/{RID}").json()
    assert [s["component"] for s in d["steps"]] == ["provider_policy", "log_collapse"]
    assert [c["id"] for c in d["components"]][:2] == ["attribution", "provider_policy"]  # identify runs first
    assert "packet" not in d["steps"][1]


def test_request_trace_for_packet(client):
    d = client.get(f"/api/trace/request/{RID}?packet_id={PID}").json()
    lc = d["steps"][1]
    assert lc["packet"]["action"] == "applied" and lc["packet"]["decision"] == "log collapse: 412 lines → 9"
    other = client.get(f"/api/trace/request/{RID}?packet_id={uuid.uuid4()}").json()["steps"][1]
    assert other["packet"]["action"] == "passed"
    assert "packet" not in d["steps"][0]


def test_bad_and_unknown_ids(client):
    assert client.get("/api/trace/request/not-a-uuid").status_code == 400
    assert client.get(f"/api/trace/request/{RID}?packet_id=x").status_code == 400
    assert client.get(f"/api/trace/request/{uuid.uuid4()}").status_code == 404


@pytest.mark.parametrize("bad", [f"urn:uuid:{RID}", "5b0c6f3e8a-51-4c1e-9d4e-0f6f0d1b2c3a", f"{{{RID}}}",
                                 RID.replace("-", ""), RID.replace("-", "_", 1), f" {RID}", f"{RID}\n"])
def test_noncanonical_ids_are_400(client, bad):
    from urllib.parse import quote
    assert client.get(f"/api/trace/request/{quote(bad, safe='')}").status_code == 400
    assert client.get(f"/api/trace/request/{RID}", params={"packet_id": bad}).status_code == 400


def test_requires_auth(db, monkeypatch):
    c = _client(monkeypatch, db, auth=False)
    assert c.get(f"/api/trace/request/{RID}").status_code == 401
    assert c.get("/api/trace/graph").status_code == 401


def test_graph(client, db):
    d = client.get("/api/trace/graph?since=2026-10-09T00:00:00Z").json()
    assert d["requests"] == 2 and d["recent"][0]["request_id"] == RID
    n = {x["id"]: x for x in d["nodes"]}
    assert n["log_collapse"]["fired"] == 1 and n["log_collapse"]["tokens_saved"] == 800
    assert n["auto_cache"]["active"] is True
    assert db.graph_since.isoformat().startswith("2026-10-09T00:00:00")
    assert d["timing"] is None  # no timing recorded in the window: null, not zeros


def test_graph_default_window_and_bad_since(client, db):
    assert client.get("/api/trace/graph").status_code == 200
    assert db.graph_since is not None and db.graph_since.tzinfo is not None
    assert client.get("/api/trace/graph?since=yesterday").status_code == 400


def test_no_database(monkeypatch):
    c = _client(monkeypatch, None)
    assert c.get(f"/api/trace/request/{RID}").status_code == 503
    g = c.get("/api/trace/graph").json()
    assert g["requests"] == 0 and len(g["nodes"]) == len(COMPONENT_IDS)


def test_query_errors_do_not_leak(monkeypatch, db):
    def boom(*a, **k):
        raise RuntimeError("connection to postgresql://" "u:hunter2@h failed")

    db.query_trace_request = boom
    c = _client(monkeypatch, db)
    r = c.get(f"/api/trace/request/{RID}")
    assert r.status_code == 503 and "hunter2" not in r.text


@requires_postgres
def test_dashboard_db_trace_queries():
    from datetime import datetime, timedelta, timezone

    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.base import TelemetryPacket
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.trace import TraceRecorder
    from context_compiler.trace_content import ContentRecord

    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    try:
        t = TraceRecorder(agent_id="test-trace-api", model="claude-opus-5-5")
        pkt = TelemetryPacket(agent_id="test-trace-api", source_type="tool", source_name="Bash",
                              request_id=t.request_id)
        r = {"input_tokens": 1000, "output_tokens": 200, "tokens_before_extract": 1000, "content_type": "text",
             "effective_level": "O2", "extract_applied": "log_collapse", "tokens_saved_by_extract": 800,
             "extract_ms": 0.1, "extract_lines_before": 400, "extract_lines_after": 9, "select_applied": False,
             "select_skip": "no task", "compile_method": "scan_only"}
        t.step("provider_policy", "applied", "anthropic+claude_code", detail={"model": "claude-opus-5-5"})
        t.content.append(ContentRecord(packet_id=pkt.packet_id, source="tool", name="Bash", r=r, skip_reason="",
                                       protect_reason="tool output is never reworded", dedup_action="passed",
                                       dedup_decision="first occurrence", tokens_before_dedup=0, output_tokens=200,
                                       blocked=False, guardrail_rule=""))
        t.step("forward", "passed", "HTTP 200")
        sink.emit(pkt)
        sink.emit_trace_steps(t.rows())
        assert sink.flush(10.0)  # emit only queues; the writer thread inserts
        db = _DashboardDB(POSTGRES_DSN)
        d = db.query_trace_request(t.request_id, pkt.packet_id)
        assert d["packet"]["source_name"] == "Bash"
        comps = [s["component"] for s in d["steps"]]
        assert comps[0] == "provider_policy" and "log_collapse" in comps and comps[-1] == "forward"
        assert isinstance(d["steps"][0]["detail"], dict)
        g = db.query_trace_graph(datetime.now(timezone.utc) - timedelta(minutes=5))
        assert g["requests"] >= 1
        mine = next(x for x in g["recent"] if x["request_id"] == t.request_id)
        assert mine["model"] == "claude-opus-5-5" and mine["forward"] == "HTTP 200"
        assert next(c for c in g["components"] if c["component"] == "log_collapse")["fired"] >= 1
        assert db.query_trace_request(str(uuid.uuid4())) is None
    finally:
        sink._pool.close()


def _calls_page(self, span_id, limit=0, offset=0):
    base = {"source_type": "tool", "source_name": "Bash", "input_tokens": 1000, "output_tokens": 200,
            "compression_ratio": 0.2, "quality_score": 1.0, "latency_ms": 1.0, "pii_count": 0, "blocked": False,
            "timestamp": "2026-10-10T10:00:00+00:00", "completeness": 1.0, "redundancy_removed": 0.0,
            "structure_preserved": 1.0}
    return [{**base, "seq": 1, "packet_id": PID, "cumulative_tokens": 200, "request_id": RID},
            {**base, "seq": 2, "packet_id": str(uuid.uuid4()), "cumulative_tokens": 400, "request_id": None}], 2


FakeDB.query_span_calls_page = _calls_page


def test_enriched_calls_carry_request_id_and_no_synthesized_passes(client):
    calls = client.get("/api/spans/00000000-0000-0000-0000-00000000000a/enriched-calls").json()
    assert [c["request_id"] for c in calls] == [RID, None]
    assert all("cc_details" not in c for c in calls)


@requires_postgres
def test_request_timing_queries():
    """Timing rides on the trace (request view, window p50/p95, run requests) and on cc_llm_usage.latency_ms;
    an older request without timing says when timing started instead of showing zeros."""
    from datetime import datetime, timedelta, timezone

    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.trace import TraceRecorder

    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    run_id = str(uuid.uuid4())
    try:
        old = TraceRecorder(agent_id="test-timing")
        old.step("forward", "passed", "HTTP 200")
        old_rows = old.rows()
        for r in old_rows:  # recorded before timing existed: no timing block
            r["detail"] = r["detail"].replace('"timing"', '"x_timing"')
        sink.emit_trace_steps(old_rows)
        assert sink.flush(10.0)
        timed = []
        for n, (pre, ttfb, total) in enumerate([(10.0, 100.0, 300.0), (30.0, 300.0, 900.0)]):
            t = TraceRecorder(agent_id="test-timing")
            t.run_id, t.turn_seq = run_id, 1
            t._marks.update(send=pre, headers=pre + ttfb, first_byte=pre + ttfb, last_byte=total - 5, done=total)
            t.step("provider_policy", "applied", "anthropic+claude_code")
            t.step("forward", "passed", "HTTP 200")
            sink.emit_trace_steps(t.rows())
            sink.emit_llm_usage({"model": "claude-opus-5-5", "input_tokens": 1, "cache_read_tokens": 0,
                                 "cache_write_tokens": 0, "output_tokens": 1, "request_id": t.request_id,
                                 "run_id": run_id, "turn_seq": 1, "latency_ms": int(total - 5)})
            timed.append(t)
        # answered in the proxy (never sent upstream): counted, but not in the total percentiles
        local = TraceRecorder(agent_id="test-timing")
        local._marks.update(done=99999.0)
        local.step("provider_policy", "applied", "anthropic+claude_code")
        sink.emit_trace_steps(local.rows())
        assert sink.flush(10.0)
        # a usage-only request (tracing off): its latency comes from cc_llm_usage
        bare = str(uuid.uuid4())
        sink.emit_llm_usage({"model": "claude-opus-5-5", "input_tokens": 1, "cache_read_tokens": 0,
                             "cache_write_tokens": 0, "output_tokens": 1, "request_id": bare,
                             "run_id": run_id, "turn_seq": 1, "latency_ms": 777})
        # and an old usage row without latency: None, never 0
        sink.emit_llm_usage({"model": "claude-opus-5-5", "input_tokens": 1, "cache_read_tokens": 0,
                             "cache_write_tokens": 0, "output_tokens": 1, "request_id": str(uuid.uuid4()),
                             "run_id": run_id, "turn_seq": 1})
        db = _DashboardDB(POSTGRES_DSN)
        d = db.query_trace_request(timed[1].request_id)
        assert d["timing"]["cc_pre_ms"] == 30.0 and d["timing"]["upstream_ttfb_ms"] == 300.0
        assert d["timing"]["total_ms"] == 900.0 and d["timing_since"] is None
        assert d["usage"]["latency_ms"] == 895
        o = db.query_trace_request(old.request_id)
        assert o["timing"] is None and o["timing_since"] is not None
        g = db.query_trace_graph(datetime.now(timezone.utc) - timedelta(minutes=5))
        assert g["timing"]["requests"] >= 2 and g["timing"]["since"]
        assert set(g["timing"]) == {"requests", "since", "cc_pre_ms", "upstream_ttfb_ms", "total_ms"}
        assert g["timing"]["total_ms"]["p50"] is not None and g["timing"]["total_ms"]["p95"] >= 300.0
        assert g["timing"]["total_ms"]["p95"] < 99999.0  # the proxy-answered request is excluded
        with db._pool.connection() as conn:
            reqs = db._requests_of(conn, [run_id], None)["requests"]
        lat = {r["request_id"]: r["latency_ms"] for r in reqs}
        assert lat[timed[0].request_id] == 300.0 and lat[timed[1].request_id] == 900.0  # trace total wins
        assert lat[bare] == 777.0
        src = {r["request_id"]: r["latency_source"] for r in reqs}
        assert src[timed[0].request_id] == "trace" and src[bare] == "usage"
        assert sorted(v is None for v in lat.values()) == [False, False, False, True]
    finally:
        with sink._pool.connection() as conn:
            conn.execute("DELETE FROM cc_trace_steps WHERE agent_id = 'test-timing'")
            conn.execute("DELETE FROM cc_llm_usage WHERE run_id = %s", (run_id,))
            conn.commit()
        sink._pool.close()
