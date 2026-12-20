"""Multi-Pass Optimization — keep compressing until no more savings.

Like GCC -O3: runs multiple optimization passes until convergence.
Each pass applies a different compression technique.

Pass order:
1. Dictionary compression (phrase patterns)
2. Shorthand abbreviation (word-level)
3. Schema compression (JSON keys)
4. Repetition collapse (line-level)
5. If still saving > 1%, repeat from pass 1
"""
from __future__ import annotations
import time
from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class PassResult:
    pass_name: str
    pass_number: int
    input_tokens: int
    output_tokens: int
    savings_pct: float
    latency_ms: float


class MultiPassOptimizer:
    """Run multiple compression passes until convergence.

    Usage:
        mpo = MultiPassOptimizer(max_iterations=3, min_savings=1.0)
        result = mpo.optimize(text)
        print(f"Compressed in {result['iterations']} passes: {result['savings_pct']}%")
    """

    def __init__(self, max_iterations: int = 3, min_savings: float = 1.0):
        self.max_iterations = max_iterations
        self.min_savings = min_savings  # Stop if pass saves less than this %
        self._history: List[List[PassResult]] = []

    def optimize(self, text: str, level: str = "O2") -> dict:
        """Run multi-pass optimization on text."""
        original = text
        original_tokens = max(1, len(text) // 4)
        current = text
        all_passes = []
        iteration = 0

        for iteration in range(1, self.max_iterations + 1):
            iteration_start = time.perf_counter()
            pre_tokens = max(1, len(current) // 4)
            made_progress = False

            # Pass 1: Dictionary compression
            try:
                from context_compiler._core import dict_compress
                before = len(current)
                current = dict_compress(current)
                after = len(current)
                tokens_after = max(1, len(current) // 4)
                savings = round((1 - tokens_after / max(pre_tokens, 1)) * 100, 1)
                if before != after:
                    made_progress = True
                    all_passes.append(PassResult("dict", iteration, pre_tokens, tokens_after, savings, 0))
                    pre_tokens = tokens_after
            except ImportError:
                pass

            # Pass 2: Shorthand compression
            try:
                from context_compiler._core import shorthand_compress
                before = len(current)
                current = shorthand_compress(current)
                after = len(current)
                tokens_after = max(1, len(current) // 4)
                savings = round((1 - tokens_after / max(pre_tokens, 1)) * 100, 1)
                if before != after:
                    made_progress = True
                    all_passes.append(PassResult("shorthand", iteration, pre_tokens, tokens_after, savings, 0))
                    pre_tokens = tokens_after
            except ImportError:
                pass

            # Pass 3: Schema compression (for JSON)
            try:
                from context_compiler._core import schema_compress
                before = len(current)
                compressed = schema_compress(current)
                if len(compressed) < before:
                    current = compressed
                    tokens_after = max(1, len(current) // 4)
                    savings = round((1 - tokens_after / max(pre_tokens, 1)) * 100, 1)
                    made_progress = True
                    all_passes.append(PassResult("schema", iteration, pre_tokens, tokens_after, savings, 0))
                    pre_tokens = tokens_after
            except ImportError:
                pass

            elapsed = (time.perf_counter() - iteration_start) * 1000

            # Check if we should continue
            total_savings = round((1 - len(current) / max(len(original), 1)) * 100, 1)
            if not made_progress:
                break

        final_tokens = max(1, len(current) // 4)
        total_savings = round((1 - final_tokens / max(original_tokens, 1)) * 100, 1)

        self._history.append(all_passes)

        return {
            "output": current,
            "original_tokens": original_tokens,
            "final_tokens": final_tokens,
            "tokens_saved": original_tokens - final_tokens,
            "savings_pct": total_savings,
            "iterations": iteration,
            "passes": [{"name": p.pass_name, "iteration": p.pass_number, "in": p.input_tokens, "out": p.output_tokens, "savings": p.savings_pct} for p in all_passes],
            "converged": not made_progress,
        }

    def stats(self) -> dict:
        total_runs = len(self._history)
        total_passes = sum(len(h) for h in self._history)
        return {
            "total_runs": total_runs,
            "total_passes": total_passes,
            "avg_passes_per_run": round(total_passes / max(total_runs, 1), 1),
        }
