"""Request facts from a TraceRecorder, records through _core, and the TraceWriter export hook. The per-level shape
is tested in Rust (crates/cc-telemetry/tests/records.rs); these tests cover the Python glue."""
import json

from telemetry_samples import KEY, SAMPLE_DECISIONS, sample_trace
from context_compiler.runs import RunContext
from context_compiler.telemetry_guard import ExportGuard
from context_compiler.telemetry_records import RecordingExporter, build_records, firing_records, request_facts
from context_compiler.trace import TraceWriter


def test_request_facts_read_the_trace_and_coerce_missing_values():
    t = sample_trace(warn=True, error=True)
    t.step("secret_guard", "warned", "1 secret", detail={"packets": [{"action": "warned"}, {"action": "warned"}]})
    f = request_facts(t, t.rows(), t.usage_row, [{"tool": "Bash", "outcome": "approved", "client_version": None}])
    assert f["client"] == "claude_code" and f["provider"] == "anthropic" and f["model"] == "claude-opus-5-5"
    assert f["marks"]["done"] == 95.0 and f["streamed"] is True and f["usage"]["cache_read_tokens"] == 3000
    assert f["cost_usd"] > 0 and f["decisions"][0]["client_version"] == "" and f["decisions"][0]["command_class"] == ""
    steps = {s["component"]: s for s in f["steps"]}
    assert steps["response_scan"]["error_type"] == "RuntimeError" and steps["secret_guard"]["secret_items"] == 2
    assert all(isinstance(s["tokens_before"], int) for s in f["steps"])
    json.dumps(f)  # plain data only


def test_build_records_returns_guarded_dicts():
    t = sample_trace()
    r = build_records(t, t.rows(), t.usage_row, SAMPLE_DECISIONS, ExportGuard("info", KEY))
    (span,) = r["spans"]
    assert span["name"] == "chat claude-opus-5-5" and span["end_ns"] - span["start_ns"] == 95_000_000
    assert len(span["attrs"]["cc.run.id"]) == 16 and "cc.turn.summary" in [lg["event"] for lg in r["logs"]]
    assert {"cc.requests", "cc.tool.decisions"} <= {m["name"] for m in r["metrics"]}


def test_firing_records_skip_applied_and_keep_ids_pseudonymous():
    fs = [{"rule_id": "builtin.loop.block", "mode": "enforce", "trigger": "before_request", "outcome": "applied",
           "actions": [{"action": "block"}], "action_outcomes": ["applied"]},
          {"rule_id": "my rule", "mode": "shadow", "trigger": "tick", "outcome": "shadow",
           "actions": [{"action": "notify", "channel": "x"}], "action_outcomes": ["shadow"]}]
    r = firing_records(fs, {"run_id": "run-1", "request_id": None}, ExportGuard("warn", KEY), at=1.0)
    (m,) = [p for p in r["metrics"] if p["name"] == "cc.guard.firings"]
    assert m["attrs"] == {"cc.guard.rule": "custom", "cc.guard.trigger": "tick", "cc.guard.mode": "shadow",
                          "cc.guard.outcome": "shadow", "cc.guard.action": "notify"}
    (log,) = r["logs"]
    assert len(log["attrs"]["cc.run.id"]) == 16 and "run-1" not in json.dumps(r)


class _Sink:
    def __init__(self):
        self.rows, self.runs = [], []

    def emit_trace_steps(self, rows):
        self.rows.extend(rows)

    def emit_run(self, d):
        self.runs.append(d)


def test_writer_exports_last_with_rows_usage_and_decisions():
    calls = []

    class Exp:
        def record(self, trace, rows, usage_row, decisions):
            calls.append((len(rows), usage_row["model"], decisions))

    t = sample_trace()
    t.tool_decisions = list(SAMPLE_DECISIONS)
    exp = Exp()
    w = TraceWriter(_Sink(), exporter=exp)
    w.submit(t)
    assert w.drain(5) and calls == [(len(t.rows()), "claude-opus-5-5", SAMPLE_DECISIONS)] and w.exporter is exp


def test_exporter_failure_never_costs_the_run_delta():
    class Boom:
        def record(self, *a):
            raise RuntimeError("otlp down")

    t = sample_trace()
    t.run = RunContext(run_id=t.run_id, parent_run_id=None, tool_use_id="", session_id="", turn_seq=1,
                       new_turn=True, first_request=True, title="")
    sink = _Sink()
    w = TraceWriter(sink, exporter=Boom())
    w.submit(t)
    assert w.drain(5) and w.export_failed == 1 and len(sink.runs) == 1 and sink.rows


def test_writer_without_a_sink_still_exports():
    rec = RecordingExporter(ExportGuard("info", KEY))
    w = TraceWriter(None, exporter=rec)
    w.submit(sample_trace())
    assert w.drain(5) and len(rec.requests) == 1 and rec.requests[0]["spans"] and w.failed == 0
    assert TraceWriter(_Sink()).exporter is None


# Guards the test panic hook's placement inside the facts read (build_request's first step).
def test_a_panic_reading_request_facts_gives_empty_records_with_a_counted_drop():
    """A panic while the binding reads the facts never builds a request record from default facts."""
    g = ExportGuard("debug", KEY)
    facts = request_facts(sample_trace(), [], None, [])
    g._arm_test_panic("cc-telemetry: panic on the next guard call (tests only)")
    rec = g.build_request(facts)  # the hook fires on the facts read
    assert rec["spans"] == [] and rec["logs"] == []
    assert [(m["name"], m["attrs"]) for m in rec["metrics"]] == [
        ("cc.otel.dropped", {"cc.signal": "span", "cc.field": "records", "cc.reason": "panic"})]
    assert g.build_request(facts)["spans"]  # the next request is whole


def test_unreadable_request_facts_raise_without_echoing_a_value():
    import pytest
    facts = request_facts(sample_trace(), [], None, [])
    facts["started_at"] = "alice@example.com"
    with pytest.raises(ValueError) as e:
        ExportGuard("debug", KEY).build_request(facts)
    assert "alice" not in str(e.value)
