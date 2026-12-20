"""Latency budget of RunIdentity.resolve (the Rust tracker through the Python wrapper). Run with `-m perf`.

Same shape as the baseline recorded from the old Python tracker (fixtures/run_identity_perf_baseline.json):
steady state, one RunIdentity, 5 warm-ups, 200 resolves of the same 800-message request.
Budget: p50 <= the baseline p50 + 0.3 ms.
"""
import json
import statistics
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gen_run_identity_vectors as gen  # noqa: E402
from context_compiler import runs  # noqa: E402

BUDGET_MS = 0.3


@pytest.mark.perf
def test_resolve_latency_within_budget_of_the_python_baseline():
    base = json.loads(gen.PERF_PATH.read_text(encoding="utf-8"))
    req = gen.build_perf_request()
    ck = runs.conversation_key(req["messages"])
    ri = runs.RunIdentity()
    for _ in range(base["warmup"]):
        ri.resolve([], req, ck)
    times = []
    for _ in range(base["calls"]):
        t0 = time.perf_counter()
        ri.resolve([], req, ck)
        times.append((time.perf_counter() - t0) * 1000.0)
    times.sort()
    p50 = statistics.median(times)
    p95 = times[int(len(times) * 0.95) - 1]
    print(f"\nresolve p50 {p50:.3f} ms p95 {p95:.3f} ms (python baseline p50 {base['p50_ms']} p95 {base['p95_ms']})")
    assert p50 <= base["p50_ms"] + BUDGET_MS, f"p50 {p50:.3f} ms over budget {base['p50_ms'] + BUDGET_MS:.3f} ms"
