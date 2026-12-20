"""The Budget page's reads: no hard-coded 128,000, no percentage for the 24 h token flow, the fields the page reads,
and a span measured against its own model's window."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres


def test_global_budget_has_no_window_percentage_and_the_span_uses_its_models_window():
    import psycopg
    from context_compiler.dashboard import server
    from context_compiler.metrics.postgres import SCHEMA_SQL
    now = datetime.now(timezone.utc)
    run, span, span_unknown, run_unknown = (str(uuid.uuid4()) for _ in range(4))
    with scratch_dsn("cc_bud") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            for sp, rn, model in ((span, run, "claude-sonnet-5-5"), (span_unknown, run_unknown, "some-unlisted-model")):
                c.execute("INSERT INTO cc_spans (span_id, agent_id, start_time, run_id, kind, name, call_count)"
                          " VALUES (%s, 'ag', %s, %s, 'run', 'n', 1)", (sp, now, rn))
                c.execute("INSERT INTO cc_llm_usage (agent_id, model, input_tokens, output_tokens, run_id, request_id)"
                          " VALUES ('ag', %s, 1, 1, %s, %s)", (model, rn, str(uuid.uuid4())))
            for i, (sp, src, raw, comp) in enumerate(((span, "tool", 50000, 20000), (span, "user_message", 1000, 1000),
                                                      (span_unknown, "tool", 400, 100))):
                c.execute("INSERT INTO cc_telemetry (packet_id, agent_id, timestamp, span_id, input_tokens, output_tokens,"
                          " compression_ratio, quality_score, latency_ms, source_type) VALUES"
                          " (%s, 'ag', %s, %s, %s, %s, 1.0, 1.0, 0, %s)", (str(uuid.uuid4()), now - timedelta(seconds=9 - i), sp, raw, comp, src))

            class Pool:
                def connection(self):
                    return psycopg.connect(dsn)
            db = server._DashboardDB.__new__(server._DashboardDB)
            db._pool = Pool()
            g = db.query_budget()
            s = db.query_span_budget(span)
            u = db.query_span_budget(span_unknown)
    # the global panel: the fields the page reads, and nothing divided by a window
    assert g["total_tokens"] == 21100 and g["total_raw"] == 51400
    assert [x["source_type"] for x in g["by_source"]] == ["tool", "user_message"] and g["by_source"][0]["tokens"] == 20100
    assert "budget_used_pct" not in g and "model_limit" not in g and not any("CRITICAL" in a for a in g["alerts"])
    # a span: the 1M window of its model, the fields the page reads
    assert s["model"] == "claude-sonnet-5-5" and s["model_limit"] == 1_000_000
    assert s["total_tokens"] == 21000 and s["tokens_saved"] == 30000 and s["compression_ratio"] == round(51000 / 21000, 3)
    assert s["steps"][-1]["cumulative_tokens"] == 21000 and s["steps"][0]["step_tokens"] == 20000
    assert s["final_budget_pct"] == 2.1 and s["pressure"] == "low"
    # an unknown model: no window is guessed
    assert u["model_limit"] is None and u["final_budget_pct"] is None and u["pressure"] == "unknown"
