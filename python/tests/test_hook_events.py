"""Content-free guardrail and breakpoint rows written from the interceptor hooks (cc_guardrail_events,
cc_breakpoint_events), and their queued sink writers."""
from __future__ import annotations

import time

from context_compiler import ContextInterceptor
from context_compiler.breakpoints import BreakpointCondition, BreakpointManager
from context_compiler.metrics.postgres import PostgresSink
from test_runs_storage import FAKE_DSN, RecPool


class _Rec:
    def __init__(self):
        self.guardrail, self.breakpoint = [], []

    def emit(self, packet):
        pass

    def emit_guardrail(self, e):
        self.guardrail.append(e)

    def emit_breakpoint_event(self, e):
        self.breakpoint.append(e)


def test_breakpoint_prod_hit_writes_a_content_free_row():
    rec, mgr = _Rec(), BreakpointManager()
    mgr.add_condition(BreakpointCondition(name="always-log", trigger="always", mode="prod", action="log"))
    cc = ContextInterceptor(level="O1", metrics_sink=rec, breakpoint_manager=mgr)
    secret = "unique-body-text-xyz " * 5
    cc.intercept_value(secret, source="tool", name="t")
    assert len(rec.breakpoint) == 1
    row = rec.breakpoint[0]
    assert row["condition"] == "always-log" and row["mode"] == "prod" and row["action_taken"] == "log"
    assert row["breakpoint_id"] and row["packet_id"]
    assert "unique-body-text" not in repr(row)


def test_breakpoint_dev_pause_records_resolution_and_duration():
    rec, mgr = _Rec(), BreakpointManager(timeout=0.05)
    mgr.add_condition(BreakpointCondition(name="p", trigger="always", mode="dev"))
    cc = ContextInterceptor(level="O1", metrics_sink=rec, breakpoint_manager=mgr)
    cc.intercept_value("hello world " * 5, source="tool", name="t")
    row = rec.breakpoint[0]
    assert row["action_taken"] == "pause" and row["resolution"] == "resume"
    assert row["pause_duration_ms"] >= 0


def test_guardrail_firing_writes_a_row_without_the_text():
    rec = _Rec()
    cc = ContextInterceptor(level="O1", metrics_sink=rec, guardrails=True, on_secrets="block")
    cc.intercept_value("token sk-ant-api03-" + "A" * 40 + " end", source="tool", name="Bash")
    assert rec.guardrail, "a blocked secret must write a guardrail row"
    row = rec.guardrail[0]
    assert row["source_type"] == "tool" and row["source_name"] == "Bash" and row["rule_name"]
    assert row["detail"] is None and "sk-ant" not in repr(row)


def test_postgres_sink_queues_both_rows():
    pool = RecPool()
    sink = PostgresSink(FAKE_DSN, pool=pool)
    sink.emit_guardrail({"packet_id": None, "agent_id": "a", "timestamp": time.time(), "rule_name": "r",
                         "action_taken": "block", "source_type": "tool", "source_name": "Bash"})
    sink.emit_breakpoint_event({"breakpoint_id": "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e", "condition": "c",
                                "trigger": "always", "mode": "prod", "action_taken": "log", "run_id": None})
    assert sink.flush()
    sqls = " ".join(s for s, _ in pool.calls)
    assert "INTO cc_guardrail_events" in sqls and "INTO cc_breakpoint_events" in sqls
    sink.close()
