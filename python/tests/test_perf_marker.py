"""Timing benchmarks are marked `perf` and left out of the default run (still runnable with -m perf)."""
import subprocess
import sys
from pathlib import Path

_PY = Path(__file__).resolve().parent.parent
PERF = ("test_guard.py::test_fingerprint_of_a_400kb_request_is_fast",
        "test_proxy_guard.py::test_guard_overhead_p50_under_2ms",
        "test_proxy_guard.py::test_guard_step_ab_added_p50_under_2ms",
        "test_proxy_guard.py::test_overhead_benchmark_restores_the_prior_gc_state")


def _collected(*args):
    out = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
                          "tests/test_guard.py", "tests/test_proxy_guard.py", *args],
                         cwd=_PY, capture_output=True, text=True, timeout=120).stdout
    return {line.strip().replace("\\", "/").split("tests/", 1)[-1] for line in out.splitlines() if "::" in line}


def test_perf_benchmarks_are_excluded_by_default_and_run_with_m_perf():
    default, perf = _collected(), _collected("-m", "perf")
    assert not set(PERF) & default and "test_guard.py::test_defaults_are_warn_only" in default
    assert set(PERF) <= perf and "test_guard.py::test_defaults_are_warn_only" not in perf
