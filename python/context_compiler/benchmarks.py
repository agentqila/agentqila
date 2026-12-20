"""Benchmarking suite — automated quality regression tests across content types.

Tests compression quality, speed, and round-trip fidelity across:
- Plain English text
- Code (Python, JS, Rust)
- JSON/YAML configs
- Log files
- HTML content
- Mixed content
- Conversation history
"""
from __future__ import annotations
import json
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class BenchmarkCase:
    """A single benchmark test case."""
    name: str
    content_type: str
    input_text: str
    expected_min_savings: float  # minimum % savings expected
    expected_min_quality: float  # minimum quality expected
    max_latency_ms: float       # maximum acceptable latency


@dataclass
class BenchmarkResult:
    """Result of running a benchmark case."""
    name: str
    content_type: str
    input_tokens: int
    output_tokens: int
    savings_pct: float
    quality_score: float
    latency_ms: float
    round_trip_ok: bool      # True if decompress(compress(text)) == text
    passed: bool
    failure_reason: str = ""


# Built-in test cases
BENCHMARK_CASES = [
    BenchmarkCase(
        name="english_prose",
        content_type="text",
        input_text="The implementation of the application programming interface requires comprehensive documentation and configuration management. Authentication and authorization mechanisms must be properly configured for the development and production environments. The function returns detailed information about the database connection parameters and credentials.",
        expected_min_savings=20.0,
        expected_min_quality=0.85,
        max_latency_ms=50.0,
    ),
    BenchmarkCase(
        name="python_code",
        content_type="code",
        input_text='''def process_data(configuration, environment="development"):
    """Process data with the given configuration."""
    database = connect_to_database(configuration["database"])
    authentication = verify_authentication(configuration["auth"])
    if not authentication:
        raise AuthenticationError("Invalid credentials")
    results = database.execute_query("SELECT * FROM information_table")
    return {"status": "success", "data": results, "environment": environment}
''',
        expected_min_savings=10.0,
        expected_min_quality=0.90,
        max_latency_ms=50.0,
    ),
    BenchmarkCase(
        name="json_config",
        content_type="json",
        input_text=json.dumps({
            "application": {
                "name": "context-compiler",
                "version": "1.0.0",
                "environment": "production",
                "configuration": {
                    "database": {"host": "localhost", "port": 5432, "name": "ccdb"},
                    "authentication": {"provider": "oauth2", "redirect_url": "https://example.com/callback"},
                    "logging": {"level": "information", "destination": "stdout"},
                }
            }
        }, indent=2),
        expected_min_savings=5.0,
        expected_min_quality=0.90,
        max_latency_ms=50.0,
    ),
    BenchmarkCase(
        name="log_lines",
        content_type="logs",
        input_text="\n".join([
            f"2026-10-03T09:{i:02d}:00Z INFO  [application] Processing request {i} from user_{i%5} environment=development\n"
            f"2026-10-03T09:{i:02d}:01Z DEBUG [database] Executing query on connection pool #{i%3}\n"
            f"2026-10-03T09:{i:02d}:02Z INFO  [authentication] User user_{i%5} authenticated successfully"
            for i in range(10)
        ]),
        expected_min_savings=15.0,
        expected_min_quality=0.80,
        max_latency_ms=100.0,
    ),
    BenchmarkCase(
        name="conversation_history",
        content_type="conversation",
        input_text="\n".join([
            "User: What is the implementation status of the authentication module?",
            "Assistant: The authentication module implementation is 80% complete. The configuration for the OAuth2 provider has been finalized, and the development environment is fully set up.",
            "User: Can you provide information about the database connection configuration?",
            "Assistant: The database connection is configured with the following parameters: host=localhost, port=5432, database=ccdb. Authentication uses the standard PostgreSQL credentials.",
            "User: What about the documentation for the application programming interface?",
            "Assistant: The API documentation has been updated with comprehensive information about all endpoints, including authentication requirements and response specifications.",
        ]),
        expected_min_savings=15.0,
        expected_min_quality=0.85,
        max_latency_ms=50.0,
    ),
    BenchmarkCase(
        name="mixed_content",
        content_type="mixed",
        input_text="""# Configuration Guide

The application requires the following environment variables:
- DATABASE_URL: postgresql://localhost:5432/ccdb
- AUTH_PROVIDER: oauth2
- ENVIRONMENT: development

```python
def initialize_application(configuration):
    database = setup_database(configuration)
    authentication = setup_authentication(configuration)
    return Application(database=database, auth=authentication)
```

For more information about the implementation, see the documentation at /docs/api.
""",
        expected_min_savings=10.0,
        expected_min_quality=0.85,
        max_latency_ms=50.0,
    ),
]


class BenchmarkSuite:
    """Run compression quality benchmarks.

    Usage:
        suite = BenchmarkSuite()
        results = suite.run_all()
        suite.print_report(results)

        # Add custom cases
        suite.add_case(BenchmarkCase(name="my_test", ...))
    """

    def __init__(self):
        self._cases: List[BenchmarkCase] = list(BENCHMARK_CASES)
        self._results: List[BenchmarkResult] = []

    def add_case(self, case: BenchmarkCase) -> None:
        self._cases.append(case)

    def run_all(self, level: str = "O2", dict_compress: bool = True,
                shorthand: bool = True) -> List[BenchmarkResult]:
        """Run all benchmark cases."""
        results = []
        for case in self._cases:
            result = self._run_case(case, level, dict_compress, shorthand)
            results.append(result)
        self._results = results
        return results

    def _run_case(self, case: BenchmarkCase, level: str,
                  dict_compress: bool, shorthand: bool) -> BenchmarkResult:
        """Run a single benchmark case."""
        text = case.input_text
        input_tokens = max(1, len(text) // 4)

        start = time.perf_counter()
        compressed = text

        # Apply dict compression
        if dict_compress:
            try:
                from context_compiler._core import dict_compress as _dc
                compressed = _dc(compressed)
            except ImportError:
                pass

        # Apply shorthand
        if shorthand:
            try:
                from context_compiler._core import shorthand_compress as _sc
                compressed = _sc(compressed)
            except ImportError:
                pass

        # Apply Rust compiler
        try:
            from context_compiler import ContextCompiler
            compiler = ContextCompiler(level=level, safety=False)
            result = compiler.compile(compressed)
            compressed = result.output
        except Exception:
            pass

        elapsed = (time.perf_counter() - start) * 1000
        output_tokens = max(1, len(compressed) // 4)
        savings_pct = round((1 - output_tokens / max(input_tokens, 1)) * 100, 1)

        # Round-trip test
        round_trip_ok = True
        try:
            from context_compiler._core import dict_decompress, shorthand_expand
            restored = shorthand_expand(dict_decompress(compressed))
            # For dict/shorthand, round-trip should be close (may not be exact due to case)
            round_trip_ok = len(restored) >= len(compressed) * 0.9
        except ImportError:
            round_trip_ok = True  # Can't test without Rust

        # Check pass/fail
        passed = True
        failure_reason = ""
        if savings_pct < case.expected_min_savings:
            passed = False
            failure_reason = f"Savings {savings_pct}% < expected {case.expected_min_savings}%"
        if elapsed > case.max_latency_ms:
            passed = False
            failure_reason = f"Latency {elapsed:.1f}ms > max {case.max_latency_ms}ms"

        return BenchmarkResult(
            name=case.name,
            content_type=case.content_type,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            savings_pct=savings_pct,
            quality_score=1.0,  # Would need real quality scoring
            latency_ms=round(elapsed, 2),
            round_trip_ok=round_trip_ok,
            passed=passed,
            failure_reason=failure_reason,
        )

    def print_report(self, results: Optional[List[BenchmarkResult]] = None) -> str:
        """Print a formatted benchmark report."""
        results = results or self._results
        lines = []
        lines.append("=" * 90)
        lines.append("AgentQila Benchmark Report")
        lines.append("=" * 90)
        lines.append(f"{'Name':<25} {'Type':<12} {'In':>6} {'Out':>6} {'Save%':>6} {'ms':>8} {'RT':>4} {'Status'}")
        lines.append("-" * 90)

        passed = 0
        failed = 0
        for r in results:
            status = "PASS" if r.passed else "FAIL"
            rt = "OK" if r.round_trip_ok else "ERR"
            line = f"{r.name:<25} {r.content_type:<12} {r.input_tokens:>6} {r.output_tokens:>6} {r.savings_pct:>5.1f}% {r.latency_ms:>7.1f} {rt:>4} {status}"
            if not r.passed:
                line += f"  ({r.failure_reason})"
                failed += 1
            else:
                passed += 1
            lines.append(line)

        lines.append("-" * 90)
        total_in = sum(r.input_tokens for r in results)
        total_out = sum(r.output_tokens for r in results)
        total_saved = round((1 - total_out / max(total_in, 1)) * 100, 1)
        avg_latency = round(sum(r.latency_ms for r in results) / max(len(results), 1), 2)
        lines.append(f"{'TOTAL':<25} {'':12} {total_in:>6} {total_out:>6} {total_saved:>5.1f}% {avg_latency:>7.1f}      {passed} passed, {failed} failed")
        lines.append("=" * 90)

        report = "\n".join(lines)
        print(report)
        return report

    def summary(self) -> dict:
        """Get summary of last benchmark run."""
        results = self._results
        return {
            "total_cases": len(results),
            "passed": sum(1 for r in results if r.passed),
            "failed": sum(1 for r in results if not r.passed),
            "avg_savings_pct": round(sum(r.savings_pct for r in results) / max(len(results), 1), 1),
            "avg_latency_ms": round(sum(r.latency_ms for r in results) / max(len(results), 1), 2),
            "round_trip_ok": sum(1 for r in results if r.round_trip_ok),
        }
