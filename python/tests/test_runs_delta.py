"""Run keys reach telemetry, spans, traces and prompt rows; one cc_runs delta per request."""
import threading
import time

from context_compiler import ContextInterceptor
from context_compiler.interceptor import _get_current_run, _set_current_run
from context_compiler.llm_usage import cost_of, usage_row
from context_compiler.metrics.memory import InMemorySink
from context_compiler.prompt_scoring.config import PromptScoringConfig
from context_compiler.prompt_scoring.service import PromptScoring
from context_compiler.prompt_scoring.store import PromptStore
from context_compiler.runs import RunContext, run_delta
from context_compiler.trace import TraceRecorder, TraceWriter

RUN = "7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"
PARENT = "3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c01"
FAKE_KEY = "AKIA" "ABCDEFGHIJKLMNOP"


def _ctx(**kw):
    base = dict(run_id=RUN, parent_run_id=None, tool_use_id="", session_id=RUN, turn_seq=2, new_turn=True,
                first_request=False, title="deploy with " + FAKE_KEY + " " + "x" * 400)
    base.update(kw)
    return RunContext(**base)


def _trace(**ctx):
    t = TraceRecorder(agent_id="a", model="claude-opus-5-5")
    t.policy = {"client": "claude_code", "provider": "anthropic"}
    t.link(conversation_id="c", run=_ctx(**ctx))
    return t


def test_delta_prices_usage_and_flags_the_request():
    t = _trace()
    t.usage_row = usage_row("claude-opus-5-5", {"input_tokens": 10, "cache_read_input_tokens": 100,
                                               "cache_creation_input_tokens": 500, "output_tokens": 7})
    t.step("forward", "warned", "upstream HTTP 529")
    t.step("response_scan", "blocked", "secret")
    d = run_delta(t, t.rows(), now=t.started_at + 2)
    assert d["run_id"] == RUN and d["requests"] == 1 and d["turns"] == 1
    assert d["cost_usd"] == cost_of("claude-opus-5-5", 10, 7, 100, 500, 0)["cost"]
    assert d["cache_misses"] == 1 and d["miss_cost_usd"] == d["cost_usd"]
    assert (d["warned"], d["blocked"], d["errors"]) == (1, 1, 0)
    assert (d["client"], d["provider"], d["model"]) == ("claude_code", "anthropic", "claude-opus-5-5")
    assert FAKE_KEY not in d["title"] and len(d["title"]) <= 200
    assert d["ended_at"] == t.started_at + 2 and d["parent_run_id"] is None and d["tool_use_id"] == ""


def test_first_request_miss_is_a_warm_up_and_no_usage_is_zero():
    t = _trace(first_request=True)
    t.usage_row = usage_row("claude-opus-5-5", {"input_tokens": 1, "cache_creation_input_tokens": 900})
    assert run_delta(t, [])["cache_misses"] == 0
    t2 = _trace(new_turn=False)
    d = run_delta(t2, [])
    assert d["cost_usd"] == 0.0 and d["model"] == "" and d["turns"] == 0 and d["input_tokens"] == 0


def test_no_delta_without_a_counted_run():
    assert run_delta(TraceRecorder(), []) is None
    assert run_delta(_trace(counted=False), []) is None


class Sink:
    def __init__(self):
        self.rows, self.runs = [], []

    def emit_trace_steps(self, rows):
        self.rows.extend(rows)

    def emit_run(self, d):
        self.runs.append(d)


def test_trace_rows_carry_the_run_and_the_writer_emits_one_delta():
    s, w = Sink(), None
    w = TraceWriter(s)
    t = _trace()
    t.step("forward", "passed", "HTTP 200")
    w.submit(t)
    assert w.drain(5.0)
    assert s.rows and all(r["run_id"] == RUN and r["turn_seq"] == 2 for r in s.rows)
    assert len(s.runs) == 1 and s.runs[0]["run_id"] == RUN


def test_disabled_trace_still_emits_the_delta_and_old_sinks_are_fine():
    s = Sink()
    w = TraceWriter(s)
    t = TraceRecorder(enabled=False)
    t.link(run=_ctx())
    w.submit(t)
    assert w.drain(5.0) and s.rows == [] and len(s.runs) == 1

    class Old:
        def emit_trace_steps(self, rows):
            pass

    w2 = TraceWriter(Old())
    w2.submit(_trace())
    assert w2.drain(5.0) and w2.failed == 0


def test_failed_trace_write_keeps_the_flags_in_the_delta():
    """Ruling P7: the rows computed before a failed insert still feed warned/blocked/errors."""
    class Failing(Sink):
        def emit_trace_steps(self, rows):
            raise RuntimeError("db down")

    s = Failing()
    w = TraceWriter(s)
    t = _trace()
    t.step("forward", "warned", "upstream HTTP 529")
    t.step("response_scan", "blocked", "secret")
    w.submit(t)
    assert w.drain(5.0) and w.failed == 1
    assert len(s.runs) == 1 and (s.runs[0]["warned"], s.runs[0]["blocked"]) == (1, 1)


def test_steps_are_written_before_the_run_delta():
    order = []

    class Ordered:
        def emit_trace_steps(self, rows):
            order.append("steps")

        def emit_run(self, d):
            order.append("run")

    w = TraceWriter(Ordered())
    t = _trace()
    t.step("forward", "passed", "HTTP 200")
    w.submit(t)
    assert w.drain(5.0) and order == ["steps", "run"]


def test_queue_is_large_and_dropped_run_deltas_are_counted():
    """Ruling P8: queue of 1024; a trace dropped on a full queue that carried a counted run is counted
    in dropped_runs as well as dropped."""
    assert TraceWriter(Sink())._q.maxsize == 1024
    gate, started = threading.Event(), threading.Event()

    class Blocking(Sink):
        def emit_trace_steps(self, rows):
            started.set()
            gate.wait(5.0)

    first = _trace()
    first.step("forward", "passed", "HTTP 200")
    w = TraceWriter(Blocking(), maxsize=1)
    try:
        w.submit(first)                          # taken by the writer, blocks in emit_trace_steps
        assert started.wait(5.0)
        w.submit(_trace())                       # fills the queue
        w.submit(_trace())                       # dropped, had a counted run
        w.submit(_trace(counted=False))          # dropped, no delta to lose
        w.submit(TraceRecorder())                # dropped, no run at all
        assert (w.dropped, w.dropped_runs) == (3, 1)
    finally:
        gate.set()
    assert w.drain(5.0)


class SpanSink(InMemorySink):
    def __init__(self):
        super().__init__()
        self.spans = []

    def emit_span(self, d):
        self.spans.append(d)


def test_packets_and_span_starts_carry_the_current_run():
    sink = SpanSink()
    cc = ContextInterceptor(agent_id="t", metrics_sink=sink)
    _set_current_run(RUN, 3)
    try:
        cc.intercept_value("some tool output " * 5, source="tool", name="Bash")
        cc._emit_span_start("11111111-2222-4333-8444-555555555555", "run", time.time(), None, "run", "c")
    finally:
        _set_current_run(None, None)
    p = sink.packets[-1]
    assert (p.run_id, p.turn_seq) == (RUN, 3)
    assert (sink.spans[-1]["run_id"], sink.spans[-1]["turn_seq"]) == (RUN, 3)
    assert _get_current_run() == (None, None)


def test_span_start_records_the_tool_use_id_in_metadata_and_no_turn_outside_a_request():
    import json
    sink = SpanSink()
    cc = ContextInterceptor(agent_id="t", metrics_sink=sink)
    cc._emit_span_start("11111111-2222-4333-8444-555555555555", "Bash", time.time(), None, "tool", "c",
                        tool_use_id="toolu_X")
    cc._emit_span_start("22222222-2222-4333-8444-555555555555", "run", time.time(), None, "run", "c")
    a, b = sink.spans[-2:]
    assert json.loads(a["metadata"])["tool_use_id"] == "toolu_X" and a["turn_seq"] is None
    assert "tool_use_id" not in json.loads(b["metadata"]) and "prompt" not in json.loads(b["metadata"])
    cc._emit_span_start("33333333-2222-4333-8444-555555555555", "run", time.time(), None, "run", "c",
                        prompt_preview="ship it")
    assert json.loads(sink.spans[-1]["metadata"])["prompt"] == "ship it"


def test_span_summary_carries_is_error_only_when_known():
    sink = SpanSink()
    cc = ContextInterceptor(agent_id="t", metrics_sink=sink)
    cc._emit_span_summary("11111111-2222-4333-8444-555555555555", "Bash", time.time(), 0.5, is_error=True)
    cc._emit_span_summary("11111111-2222-4333-8444-555555555555", "Bash", time.time(), 0.5)
    assert sink.spans[-2]["is_error"] is True and "is_error" not in sink.spans[-1]


class _Conn:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.log.append((" ".join(sql.split()), params))

    def commit(self):
        pass


class _Pool:
    def __init__(self):
        self.log = []

    def connection(self):
        return _Conn(self.log)


def test_prompt_store_writes_run_keys():
    pool = _Pool()
    store = PromptStore(pool)
    store.record_usage("sid", "c", "a", {"user": {"hash": "h1", "text": "t", "tokens": 1}}, run_id=RUN, turn_seq=2)
    store.record_ask_first({"mode": "shadow", "action": "passed", "run_id": RUN, "turn_seq": 2})
    usage = next(p for s, p in pool.log if "INTO cc_prompt_usage" in s)
    ask = next(p for s, p in pool.log if "INTO cc_ask_first_events" in s)
    assert RUN in usage and 2 in usage and RUN in ask and 2 in ask


def test_prompt_store_maps_empty_run_id_to_null():
    pool = _Pool()
    store = PromptStore(pool)
    store.record_usage("sid", "c", "a", {"user": {"hash": "h1", "text": "t", "tokens": 1}}, run_id="")
    store.record_ask_first({"mode": "shadow", "action": "passed", "run_id": ""})
    usage = next(p for s, p in pool.log if "INTO cc_prompt_usage" in s)
    ask = next(p for s, p in pool.log if "INTO cc_ask_first_events" in s)
    assert "" not in usage[-2:] and usage[-2] is None and ask[-2] is None


class _Store:
    def __init__(self):
        self.kw = []

    def record_usage(self, span_id, conversation_id, agent_id, parts, **kw):
        self.kw.append(kw)


def test_prompt_service_passes_run_keys_only_when_known():
    store = _Store()
    ps = PromptScoring(PromptScoringConfig(enabled=True), store, start=False)
    ps._score_if_new = lambda *a, **k: None
    p = {"user": {"text": "add a test", "hash": "h1", "tokens": 3}}
    ps.observe(p, "span-1", "conv", "agent", run_id=RUN, turn_seq=1)
    ps.observe(p, "span-2", "conv", "agent")
    while not ps._queue.empty():
        ps._queue.get_nowait()()
        ps._queue.task_done()
    assert store.kw == [{"run_id": RUN, "turn_seq": 1}, {}]


def test_delta_cold_start_on_a_model_is_not_a_miss():
    rec = usage_row("claude-opus-5-5", {"input_tokens": 10, "cache_read_input_tokens": 0,
                                        "cache_creation_input_tokens": 5000, "output_tokens": 7})
    cold = _trace(first_request=False, first_for_model=True)
    cold.usage_row = rec
    assert run_delta(cold, [])["cache_misses"] == 0
    warm = _trace(first_request=False, first_for_model=False)
    warm.usage_row = rec
    d = run_delta(warm, [])
    assert d["cache_misses"] == 1 and d["miss_cost_usd"] == d["cost_usd"] > 0


def test_retry_is_counted_on_the_run_and_flagged_on_the_usage_record_row():
    t = _trace(new_turn=False, retry=True)
    t.step("usage_record", "applied", "recorded")
    rows = t.rows()
    (usage,) = [r for r in rows if r["component"] == "usage_record"]
    import json as _json
    assert _json.loads(usage["detail"])["retry"] is True
    assert run_delta(t, rows)["retries"] == 1
    plain = _trace()
    plain.step("usage_record", "applied", "recorded")
    prow = [r for r in plain.rows() if r["component"] == "usage_record"][0]
    assert "retry" not in _json.loads(prow["detail"])
    assert run_delta(plain, [])["retries"] == 0


def test_delta_carries_the_agent_name_and_type():
    t = _trace(agent_name="Review report", agent_type="code-reviewer")
    d = run_delta(t, [])
    assert (d["agent_name"], d["agent_type"]) == ("Review report", "code-reviewer")
    assert (run_delta(_trace(), [])["agent_name"], run_delta(_trace(), [])["agent_type"]) == ("", "")


def test_guard_steps_do_not_count_as_safety_warnings():
    t = _trace()
    t.usage_row = usage_row("claude-opus-5-5", {"input_tokens": 10, "output_tokens": 1})
    t.step("runaway_guard", "warned", "session spend")
    t.step("cache_check", "blocked", "model switch")
    d = run_delta(t, t.rows(), now=t.started_at + 1)
    # a guard block marks the run blocked (G5); a guard warning is not a safety warning
    assert d["warned"] == 0 and d["blocked"] == 1 and d["errors"] == 0
    t.step("runaway_guard", "error", "boom")
    assert run_delta(t, t.rows(), now=t.started_at + 1)["errors"] == 1


def test_guard_blocked_request_counts_no_compression_and_no_request():
    """A request the guard blocked was never sent: no compression savings, no request/retry, no spend. Its turn
    still counts (the turn sequence advanced, and the guard's turn base reads cc_runs.turns)."""
    from context_compiler.trace_content import ContentRecord

    def traced(block_component=None):
        t = _trace(retry=True)
        t.content = [ContentRecord("p", "user", "m0", {"input_tokens": 1000}, "", "", "", "", 0, 400, False, "",
                                   input_tokens=1000)]
        if block_component:
            t.step(block_component, "blocked", "AgentQila guard: stop")
        return t
    sent = run_delta(traced(), [])
    assert sent["compression_tokens_saved"] == 600 and sent["requests"] == 1 and sent["retries"] == 1
    for comp in ("runaway_guard", "cache_check"):
        t = traced(comp)
        d = run_delta(t, t.rows())
        assert (d["compression_tokens_saved"], d["compression_tokens_added"], d["compression_usd_saved"]) == (0, 0, 0.0)
        assert d["requests"] == 0 and d["retries"] == 0 and d["turns"] == 1 and d["cost_usd"] == 0.0
    t = traced("response_scan")  # another component's block: the request was sent
    assert run_delta(t, t.rows())["requests"] == 1
