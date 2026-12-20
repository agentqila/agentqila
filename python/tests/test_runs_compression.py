"""Compression savings per request (trace) and per run (cc_runs delta): tokens saved/added and est. $."""
import json

import pytest

from context_compiler import ContextInterceptor
from context_compiler.llm_usage import cost_parts, usage_row
from context_compiler.runs import RunContext, run_delta
from context_compiler.trace import TraceRecorder, compression_of
from context_compiler.trace_content import ContentRecord, compression_tokens

RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
MODEL = "claude-opus-5-5"


def _rec(tin, tout, r=True):
    rust = {"input_tokens": tin, "output_tokens": tout} if r else None
    return ContentRecord("p", "tool", "Bash", rust, "" if r else "short", "", "passed", "", 0, tout, False, "",
                         "", tin)


def _trace(records=(), usage=None):
    t = TraceRecorder(agent_id="a", model=MODEL)
    t.link(conversation_id="c", run=RunContext(run_id=RUN, parent_run_id=None, tool_use_id="", session_id=RUN,
                                               turn_seq=1, new_turn=True, first_request=True, title="t"))
    t.content.extend(records)
    t.usage_row = usage
    return t


def test_compression_tokens_sums_per_piece_savings_and_counts_growth_apart():
    recs = [_rec(1000, 400), _rec(200, 200), _rec(50, 80), _rec(300, 100, r=False)]
    assert compression_tokens(recs) == (600 + 200, 30)
    assert compression_tokens([]) == (0, 0)


def test_input_tokens_fall_back_to_the_rust_result():
    old = ContentRecord("p", "tool", "Bash", {"input_tokens": 500, "output_tokens": 100}, "", "", "passed", "",
                        0, 100, False, "")
    assert compression_tokens([old]) == (400, 0)


def test_blended_price_includes_cache_read_and_write():
    u = usage_row(MODEL, {"input_tokens": 100, "cache_read_input_tokens": 8000, "cache_creation_input_tokens": 1900,
                          "output_tokens": 50})
    t = _trace([_rec(1000, 400), _rec(10, 30)], u)
    c = compression_of(t)
    parts = cost_parts(MODEL, 100, 50, 8000, 1900, 0)
    blended = (parts["input"] + parts["cache_read"] + parts["cache_write"]) / 10000
    assert c["tokens_saved"] == 600 and c["tokens_added"] == 20
    assert c["usd_saved"] == pytest.approx(600 * blended)
    # never the uncached input price
    assert c["usd_saved"] < 600 * cost_parts(MODEL, 1, 0)["input"]


def test_no_usage_row_is_zero_dollars():
    c = compression_of(_trace([_rec(1000, 400)], None))
    assert c == {"tokens_saved": 600, "tokens_added": 0, "usd_saved": 0.0}
    c = compression_of(_trace([_rec(1000, 400)], usage_row(MODEL, {})))  # usage with 0 input tokens
    assert c["usd_saved"] == 0.0


def test_run_delta_carries_the_compression_totals():
    u = usage_row(MODEL, {"input_tokens": 1000, "output_tokens": 5})
    t = _trace([_rec(1000, 400), _rec(10, 30)], u)
    d = run_delta(t, t.rows())
    assert d["compression_tokens_saved"] == 600 and d["compression_tokens_added"] == 20
    assert d["compression_usd_saved"] == pytest.approx(600 * cost_parts(MODEL, 1, 0)["input"])
    plain = run_delta(_trace(), [])
    assert (plain["compression_tokens_saved"], plain["compression_tokens_added"],
            plain["compression_usd_saved"]) == (0, 0, 0.0)


def test_totals_ride_on_the_usage_record_row_or_the_compiler_row():
    u = usage_row(MODEL, {"input_tokens": 1000, "output_tokens": 5})
    t = _trace([_rec(1000, 400)], u)
    t.step("usage_record", "applied", "recorded")
    rows = {r["component"]: json.loads(r["detail"]) for r in t.rows()}
    assert rows["usage_record"]["compression_tokens_saved"] == 600
    assert rows["usage_record"]["compression_tokens_added"] == 0
    assert rows["usage_record"]["compression_usd_saved"] > 0
    assert "compression_tokens_saved" not in rows["compiler"]
    t2 = _trace([_rec(1000, 400)], None)  # no usage_record step: the compiler row carries them
    rows2 = {r["component"]: json.loads(r["detail"]) for r in t2.rows()}
    assert rows2["compiler"]["compression_tokens_saved"] == 600 and rows2["compiler"]["compression_usd_saved"] == 0


def test_intercept_value_records_input_tokens_for_resent_pieces():
    cc = ContextInterceptor(agent_id="t")
    steps: list = []
    text = '{"items": [' + ",".join('{"id": %d, "name": "item %d", "ok": true}' % (i, i) for i in range(40)) + "]}"
    cc.intercept_value(text, source="tool", name="Bash", steps=steps, record=False)
    assert len(steps) == 1 and steps[0].input_tokens > 0
    saved, added = compression_tokens(steps)
    assert saved == max(0, steps[0].input_tokens - steps[0].output_tokens)


# ── API ────────────────────────────────────────────────────────────────────────

def test_overview_compression_figures():
    from context_compiler.dashboard.server import overview_compression
    c = overview_compression(250, 10, 0.0123456789, 750)
    assert c == {"tokens_saved": 250, "tokens_added": 10, "usd_saved": 0.012346, "pct_of_input": 25.0,
                 "approx_requests": 0}
    assert overview_compression(None, None, None, None, 3) == {"tokens_saved": 0, "tokens_added": 0, "usd_saved": 0.0,
                                                               "pct_of_input": 0.0, "approx_requests": 3}


def test_request_compression_reads_the_carrier_row_detail():
    from context_compiler.dashboard.server import request_compression
    assert request_compression([{"model": "x"}, {"compression_tokens_saved": 7, "compression_tokens_added": 1,
                                                 "compression_usd_saved": 0.5}]) == \
        {"tokens_saved": 7, "tokens_added": 1, "usd_saved": 0.5}
    assert request_compression([{}, None]) == {"tokens_saved": 0, "tokens_added": 0, "usd_saved": 0.0}


def test_compression_is_a_run_sort():
    from context_compiler.dashboard.server import RUN_SORTS
    assert RUN_SORTS["compression"].startswith("r.compression_tokens_saved + COALESCE(c.comp, 0) DESC")


POSTGRES_DSN = __import__("os").environ.get("CC_TEST_POSTGRES_DSN", "")
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")


@requires_postgres
def test_api_returns_compression_totals_per_run_family_request_and_window():
    import time
    import uuid
    from datetime import datetime, timedelta, timezone
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.runs import child_run_id

    sink = PostgresSink(POSTGRES_DSN, pool_size=1)
    root = str(uuid.uuid4())
    child = child_run_id(root, "toolu_" + uuid.uuid4().hex[:8])
    try:
        since = datetime.now(timezone.utc) - timedelta(minutes=5)
        reqs = {}
        for rid, parent, recs in ((root, None, [_rec(1000, 400), _rec(10, 30)]), (child, root, [_rec(500, 100)])):
            u = {**usage_row(MODEL, {"input_tokens": 1000, "cache_read_input_tokens": 3000, "output_tokens": 5}),
                 "run_id": rid, "turn_seq": 1}
            t = TraceRecorder(agent_id="test-compr", model=MODEL)
            t.link(conversation_id="c", run=RunContext(rid, parent, "", "", 1, True, True, "compression test"))
            t.content.extend(recs)
            t.usage_row = u
            t.step("usage_record", "applied", "recorded")
            sink.emit_trace_steps(t.rows())
            sink.emit_llm_usage({**u, "request_id": t.request_id})
            sink.emit_run(run_delta(t, t.rows(), now=time.time()))
            reqs[rid] = (t.request_id, compression_of(t))
        assert sink.flush(10.0)
        db = _DashboardDB(POSTGRES_DSN)
        usd = reqs[root][1]["usd_saved"] + reqs[child][1]["usd_saved"]
        listed = {r["run_id"]: r for r in db.query_runs(since, 1000, "compression", "")}
        r = listed[root]
        assert (r["compression_tokens_saved"], r["compression_tokens_added"]) == (600, 20)
        assert r["total_compression_tokens_saved"] == 1000 and r["total_compression_tokens_added"] == 20
        assert r["total_compression_usd_saved"] == pytest.approx(usd, abs=1e-6) and usd > 0
        assert r["compression_approx_requests"] == r["total_compression_approx_requests"] == 0  # live: exact
        d = db.query_run(root)["run"]
        assert d["total_compression_tokens_saved"] == 1000
        assert d["total_compression_usd_saved"] == pytest.approx(usd, abs=1e-6)
        by = {x["request_id"]: x for x in db.query_run_requests(root)["requests"]}
        rq = by[reqs[root][0]]
        assert (rq["compression_tokens_saved"], rq["compression_tokens_added"]) == (600, 20)
        assert rq["compression_usd_saved"] == pytest.approx(reqs[root][1]["usd_saved"], abs=1e-6)
        events = [e for t in db.query_run_timeline(root)["turns"] for e in t["events"] if e["kind"] == "request"]
        assert {e["compression_tokens_saved"] for e in events} == {600, 400}
        tr = db.query_trace_request(reqs[child][0])
        assert tr["compression"]["tokens_saved"] == 400 and tr["compression"]["tokens_added"] == 0
        ov = db.query_overview(since)["compression"]
        assert ov["tokens_saved"] >= 1000 and ov["usd_saved"] >= usd - 1e-6 and 0 < ov["pct_of_input"] < 100
    finally:
        sink.close()
