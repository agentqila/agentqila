"""The scaling demo's G7 and G9 gate functions fail when their property is broken (no Postgres needed)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scale import scenarios  # noqa: E402


def _run(k, n, seconds, **counts):
    return scenarios.CorpusRun(f"k{k}", k, {i: (200, "", "x") for i in range(n)}, {}, {}, seconds, {}, 0, 0,
                               {"_settled": True, **counts})


def _g7(other_rows, late):
    base = _run(1, 3000, 60, cc_telemetry=8676, cc_content=8676)
    other = _run(3, 3000, 60, cc_telemetry=other_rows, cc_content=other_rows, _writethrough_late=late)
    return scenarios.gate_g7(base, other).passed


def test_g7_is_exact_unless_late_write_throughs_account_for_the_excess():
    assert _g7(8676, 0)
    assert not _g7(8682, 0)              # +6 rows nothing accounts for: a record-once defect
    assert not _g7(8860, 3)              # +184 rows against 3 late write-throughs: a defect
    assert _g7(8682, 2)                  # +6 within two counted late write-throughs
    assert not _g7(8670, 50)             # fewer rows than k = 1 never passes


def _g9(monkeypatch, p95_1, p95_k, secs_1, secs_k, cpus):
    monkeypatch.setattr(scenarios, "added_ms", lambda run, identity=None: [p95_1 if run.k == 1 else p95_k] * 40)
    return scenarios.gate_g9(_run(1, 3000, secs_1), _run(3, 3000, secs_k), cpus=cpus)


def test_g9_strict_on_a_machine_that_holds_the_deployment(monkeypatch):
    assert _g9(monkeypatch, 20.0, 21.0, 30, 30, cpus=8).passed
    assert not _g9(monkeypatch, 20.0, 40.0, 30, 30, cpus=8).passed   # 2x on an idle machine is a regression


def test_g9_relative_on_a_constrained_runner_and_still_fails_a_regression(monkeypatch):
    g = _g9(monkeypatch, 649.0, 1208.0, 66, 78, cpus=2)              # the 2-vCPU CI numbers
    assert g.passed and g.detail["constrained"]
    assert not _g9(monkeypatch, 649.0, 3000.0, 66, 78, cpus=2).passed  # several-fold: contention
    assert not _g9(monkeypatch, 649.0, 900.0, 66, 150, cpus=2).passed  # throughput collapse
