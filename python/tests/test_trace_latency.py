"""On-path cost of the execution trace stays inside the 5 ms p50 budget."""
import importlib.util
import statistics
import time
from pathlib import Path

import pytest

from context_compiler import ContextInterceptor
from context_compiler.metrics.memory import InMemorySink
from context_compiler.provider_policy import resolve_policy
from context_compiler.trace import TraceRecorder

HEADERS = [("anthropic-version", "2023-06-01"), ("User-Agent", "claude-cli/2.1.291 (external, cli)")]
LOG = "\n".join(f'INFO:     10.0.0.1:{5000 + i} - "GET /x HTTP/1.1" 200 OK' for i in range(40))


def _pieces():
    out = []
    for i in range(100):
        out.append(("llm_call", "user_message", f"please look at file {i} and fix the failing test"))
        out.append(("tool", "Bash", LOG + f"\nrun {i}"))
        out.append(("llm_call", "assistant", f"I checked file {i}; the assertion compares the wrong field."))
    return out


def _retry_once(measure, limit):
    """p50 checks get one retry (controller ruling F8); the threshold itself never moves."""
    value = measure()
    return value if value < limit else measure()


def test_policy_resolution_p50_under_half_a_millisecond():
    def measure():
        for _ in range(50):  # warm-up
            resolve_policy("claude-opus-5-5", "/v1/messages?beta=true", HEADERS, "You are Claude Code")
        ts = []
        for _ in range(300):
            t0 = time.perf_counter()
            resolve_policy("claude-opus-5-5", "/v1/messages?beta=true", HEADERS, "You are Claude Code")
            ts.append(time.perf_counter() - t0)
        return statistics.median(ts) * 1000

    assert _retry_once(measure, 0.5) < 0.5


def test_trace_steps_are_cheap():
    def measure():
        for _ in range(20):  # warm-up
            t = TraceRecorder()
            t.step("forward", "passed", "HTTP 200", duration_ms=1.0)
        per_request = []
        for _ in range(200):
            t0 = time.perf_counter()
            t = TraceRecorder()
            for _ in range(10):
                t.step("forward", "passed", "HTTP 200", duration_ms=1.0)
            per_request.append((time.perf_counter() - t0) * 1000)
        return statistics.median(per_request)

    assert _retry_once(measure, 0.5) < 0.5


def test_content_records_add_under_three_ms_for_300_pieces():
    cc = ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=True, agent_id="bench",
                            metrics_sink=InMemorySink())
    pieces = _pieces()

    def run(with_steps):
        cc._dedup_store.reset()
        steps = [] if with_steps else None
        t0 = time.perf_counter()
        for src, name, text in pieces:
            cc.intercept_value(text, source=src, name=name, steps=steps)
        return time.perf_counter() - t0

    run(True)
    run(False)  # warm up

    def measure():
        on, off = [], []
        # 7 repetitions x 300 calls each = 2,100 calls per mode behind each median (ruling F8).
        for _ in range(7):
            on.append(run(True))
            off.append(run(False))
        return (statistics.median(on) - statistics.median(off)) * 1000

    delta_ms = _retry_once(measure, 3.0)
    assert delta_ms < 3.0, f"steps= adds {delta_ms:.2f} ms per 300-piece request"


def _bench_module():
    path = Path(__file__).resolve().parents[2] / "demo" / "trace_bench.py"
    spec = importlib.util.spec_from_file_location("trace_bench_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("argv, expect", [
    (["--proxy", "http://localhost:8761"], "--upstream-is-fake"),
    (["--proxy", "http://example.com:8761", "--upstream-is-fake"], "not a loopback host"),
    (["--proxy", "https://localhost:8761", "--upstream-is-fake"], "not an http:// URL"),
])
def test_bench_replay_refuses_unsafe_targets(argv, expect, monkeypatch, capsys):
    bench = _bench_module()

    def no_network(*a, **k):
        raise AssertionError("replay must be refused before any request is built or sent")

    monkeypatch.setattr(bench, "_post", no_network)
    monkeypatch.setattr(bench, "load_requests", no_network)
    assert bench.main(argv) == 2
    assert expect in capsys.readouterr().err


def test_bench_replay_allows_loopback_with_opt_in():
    bench = _bench_module()
    assert bench.replay_refusal("http://localhost:8761", True) is None
    assert bench.replay_refusal("http://" + ".".join(["127", "0", "0", "1"]) + ":8761", True) is None
