"""DB-free unit tests for the offline dataset runner's row executors.

`_DashboardDB._execute_cbe_rows` / `_execute_compression_rows` never touch
`self` (no pool, no DSN), so they're called on an instance created via
`__new__` — bypassing `__init__` so no ConnectionPool is ever constructed.
No live Postgres is required.
"""
from context_compiler.dashboard.server import _DashboardDB


def _fresh_db():
    return _DashboardDB.__new__(_DashboardDB)


_CBE_ROWS = [
    (
        "The capital of France is Paris.",
        {"context": "France is a country in Europe. Its capital city is Paris.",
         "task": "What is the capital of France?"},
    ),
    (
        "Python lists are mutable; tuples are immutable.",
        {"context": "In Python, lists are mutable sequences while tuples are immutable sequences.",
         "task": "Explain the difference between lists and tuples in Python."},
    ),
    (
        "The function returns the sum of its two arguments.",
        {"context": "def add(a, b):\n    return a + b",
         "task": "What does add() do?"},
    ),
]


def test_execute_cbe_rows_scores_each_row():
    results, aggregate = _fresh_db()._execute_cbe_rows(_CBE_ROWS)
    assert len(results) == len(_CBE_ROWS)
    for r in results:
        assert "error" not in r, r.get("error")
        assert isinstance(r["overall_score"], float)
        assert 0.0 <= r["overall_score"] <= 1.0
    assert aggregate["cbe"]["row_count"] == len(_CBE_ROWS)
    assert aggregate["cbe"]["error_count"] == 0
    assert aggregate["avg_quality"] == aggregate["cbe"]["avg_overall"]
    # Policy engine is now always supplied (empty engine by default), so the
    # policy fields are real values rather than "never checked".
    assert aggregate["cbe"]["avg_policy_score"] is not None


def test_execute_cbe_rows_handles_missing_metadata():
    rows = [("Some response text with no metadata.", None)]
    results, aggregate = _fresh_db()._execute_cbe_rows(rows)
    assert len(results) == 1
    assert "error" not in results[0], results[0].get("error")
    assert 0.0 <= results[0]["overall_score"] <= 1.0
    assert aggregate["cbe"]["error_count"] == 0


def test_execute_cbe_rows_empty_dataset_no_crash():
    results, aggregate = _fresh_db()._execute_cbe_rows([])
    assert results == []
    assert aggregate["cbe"]["row_count"] == 0
    assert aggregate["cbe"]["error_count"] == 0
    assert aggregate["cbe"]["avg_overall"] is None
    # Regression guard: an empty run must NOT report perfect quality.
    assert aggregate["avg_quality"] == 0.0


def test_execute_cbe_rows_degenerate_all_errors_scores_zero_not_one(monkeypatch):
    from context_compiler import cbe

    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(cbe, "evaluate_for_storage", _boom)
    results, aggregate = _fresh_db()._execute_cbe_rows(_CBE_ROWS)
    assert len(results) == len(_CBE_ROWS)
    assert all(r["error"] == "boom" and r["overall_score"] is None for r in results)
    assert aggregate["cbe"]["error_count"] == len(_CBE_ROWS)
    assert aggregate["cbe"]["avg_overall"] is None
    # The exact bug: `_avg(...) or 1.0` reported a fully failed run as 1.0.
    assert aggregate["avg_quality"] == 0.0


def test_execute_compression_rows_unchanged():
    rows = [("Hello world. This is a trivial input for compression.", None)]
    results, aggregate = _fresh_db()._execute_compression_rows(rows, "O1")
    assert len(results) == 1
    assert set(aggregate.keys()) == {"avg_ratio", "avg_quality", "total_input", "total_output", "total_pii"}
    assert "cbe" not in aggregate
    assert set(results[0].keys()) == {"input_tokens", "output_tokens", "ratio", "quality", "pii_count", "latency_ms"}
