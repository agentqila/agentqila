"""RuleActionRunner hands every submitted batch of firings to its telemetry callback exactly once, on its worker
thread; a failing callback (an Exception, a BaseException such as a binding panic) costs nothing (Review Focus 6)."""
import threading

import pytest

from context_compiler.rule_actions import RuleActionRunner, sanitize_channel
from context_compiler.telemetry_guard import ExportGuard
from context_compiler.telemetry_records import RecordingExporter

TEST_PANIC_TOKEN = "cc-telemetry: panic on the next guard call (tests only)"


def _firing(rule, trigger="before_request", outcome="done", actions=None):
    actions = actions if actions is not None else [{"action": "warn"}]
    return {"rule_id": rule, "rule_version": 1, "mode": "enforce", "trigger": trigger, "scope_key": "s",
            "matched": {}, "actions": actions, "action_outcomes": ["done"] * len(actions), "outcome": outcome}


class Pool:
    """Fake psycopg pool: counts firing INSERTs."""

    def __init__(self):
        self.inserts = 0

    def connection(self, timeout=None):
        pool = self

        class Conn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def transaction(self):
                return self

            def execute(self, sql, params=None):
                pool.inserts += sql.startswith("INSERT")
                return type("C", (), {"fetchone": lambda s: (1,), "rowcount": 1})()

            def commit(self):
                pass

            def rollback(self):
                pass

        return Conn()


def _notifying_runner(pool, telemetry, toasts):
    return RuleActionRunner(pool, lambda: {"d": sanitize_channel("d", "desktop", {})}, telemetry=telemetry,
                            rule_lookup=lambda rid: {"id": rid, "name": "Budget watch", "scope": "session"},
                            desktop=lambda t, b: toasts.append(b) or "done", start=True)


NOTIFY = [{"action": "notify", "channel": "d"}]


def test_runner_hands_every_batch_to_telemetry_once():
    got, threads = [], set()

    def tele(firings, ctx):
        got.append(([f["rule_id"] for f in firings], ctx.get("request_id")))
        threads.add(threading.current_thread().name)

    r = RuleActionRunner(None, lambda: {}, telemetry=tele, start=True)
    try:
        r.submit([], [_firing("a"), _firing("b", "tick")], {"run_id": "x", "request_id": "q1"})
        r.submit([], [_firing("c", outcome="applied")], {"request_id": "q2"})
        r.submit([], [], {"request_id": "q3"})  # nothing fired: not queued, not exported
        assert r.flush(5.0)
    finally:
        r.stop(1.0)
    assert got == [(["a", "b"], "q1"), (["c"], "q2")] and threads == {"cc-rule-actions"}


def test_a_failing_callback_never_costs_the_firing():
    def boom(firings, ctx):
        raise RuntimeError("exporter down")

    pool, toasts = Pool(), []
    r = _notifying_runner(pool, boom, toasts)
    try:
        r.submit([], [_firing("a", actions=NOTIFY)], {"run_id": None, "request_id": "q1"})
        assert r.flush(5.0)
    finally:
        r.stop(1.0)
    assert pool.inserts == 1 and r.write_failures == 0
    assert len(toasts) == 1  # the notification still went out


class Panic(BaseException):
    """Stands in for pyo3's PanicException, which is a BaseException (passes `except Exception`)."""


def test_a_base_exception_in_the_callback_keeps_the_worker_alive():
    calls = []

    def panics(firings, ctx):
        calls.append(1)
        raise Panic("rust panicked")

    pool, toasts = Pool(), []
    r = _notifying_runner(pool, panics, toasts)
    try:
        for i in range(3):  # one at a time: every later batch still reaches a live worker
            r.submit([], [_firing(f"r{i}", actions=NOTIFY)], {"request_id": f"q{i}"})
            assert r.flush(5.0)
        assert all(t.is_alive() for t in r._threads if t.name == "cc-rule-actions")
    finally:
        r.stop(1.0)
    assert len(calls) == 3 and pool.inserts == 3 and len(toasts) == 3 and r.write_failures == 0


def test_a_panic_in_the_binding_gives_empty_records_with_a_counted_drop():
    exp = RecordingExporter(ExportGuard("debug", bytes(range(32))))
    with pytest.raises(ValueError):
        exp.guard._arm_test_panic("not the token")
    exp.guard._arm_test_panic(TEST_PANIC_TOKEN)
    exp.record_firings([_firing("builtin.session_usd")], {"request_id": "q1"})  # never raises
    rec = exp.firings[0]
    assert rec["spans"] == [] and rec["logs"] == []
    assert [(m["name"], m["attrs"]) for m in rec["metrics"]] == [
        ("cc.otel.dropped", {"cc.signal": "log_attr", "cc.field": "records", "cc.reason": "panic"})]
    # the guard survives its poisoned lock: the next batch is whole
    exp.record_firings([_firing("builtin.session_usd")], {"request_id": "q2"})
    assert [m["name"] for m in exp.firings[1]["metrics"]] == ["cc.guard.firings", "cc.guard.actions"]
    exp.guard._arm_test_panic(TEST_PANIC_TOKEN)
    assert exp.guard.filter("metric_attr", {"cc.guard.mode": "enforce"}) == {}
    assert exp.guard.take_dropped() == [("metric_attr", "records", "panic", 1)]


def test_the_runner_survives_a_binding_panic_end_to_end():
    exp = RecordingExporter(ExportGuard("warn", bytes(range(32))))
    pool, toasts = Pool(), []
    r = _notifying_runner(pool, exp.record_firings, toasts)
    try:
        exp.guard._arm_test_panic(TEST_PANIC_TOKEN)
        r.submit([], [_firing("a", actions=NOTIFY)], {"request_id": "q1"})
        assert r.flush(5.0)
        r.submit([], [_firing("b", actions=NOTIFY)], {"request_id": "q2"})
        assert r.flush(5.0)
    finally:
        r.stop(1.0)
    assert pool.inserts == 2 and len(toasts) == 2
    assert len(exp.firings) == 2 and exp.firings[0]["logs"] == [] and exp.firings[1]["logs"]


def test_a_firings_job_dropped_from_a_full_queue_is_counted_as_not_exported():
    got = []
    r = RuleActionRunner(None, lambda: {}, telemetry=lambda f, c: got.append(f), queue_max=1, start=False)
    r.submit([], [_firing("a"), _firing("b")], {"request_id": "q1"})
    r.submit([], [_firing("c")], {"request_id": "q2"})  # the queue is full: the oldest job (2 firings) is dropped
    assert r.dropped == 1 and r.export_dropped == 2
    assert r.status()["export_dropped"] == 2
    r.stop()
