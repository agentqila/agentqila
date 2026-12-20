"""A/B testing compression strategies per agent in real-time.

Compare different compression configs on live traffic:
- Dict only vs dict+shorthand vs full pipeline
- O1 vs O2 vs O3
- With/without dedup
- Model-specific profiles
"""
from __future__ import annotations
import random
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class Strategy:
    name: str
    level: str = "O2"
    dict_compress: bool = True
    shorthand: bool = True
    dedup: bool = True
    description: str = ""


@dataclass
class ABResult:
    strategy_name: str
    input_tokens: int
    output_tokens: int
    savings_pct: float
    quality_score: float
    latency_ms: float
    timestamp: float = field(default_factory=time.time)


PRESET_STRATEGIES = {
    "full": Strategy("full", "O2", True, True, True, "Full pipeline: dict + shorthand + O2 + dedup"),
    "light": Strategy("light", "O1", True, True, False, "Light: dict + shorthand + O1, no dedup"),
    "dict-only": Strategy("dict-only", "O0", True, False, False, "Dictionary compression only"),
    "shorthand-only": Strategy("shorthand-only", "O0", False, True, False, "Shorthand abbreviation only"),
    "dedup-only": Strategy("dedup-only", "O0", False, False, True, "Dedup only, no compression"),
    "none": Strategy("none", "O0", False, False, False, "No compression (control group)"),
}


class ABTestManager:
    """Run A/B tests comparing compression strategies.

    Usage:
        ab = ABTestManager()
        ab.add_strategy("full", level="O2", dict=True, shorthand=True, dedup=True)
        ab.add_strategy("light", level="O1", dict=True, shorthand=True, dedup=False)

        # For each call, get the assigned strategy
        strategy = ab.get_strategy()  # Returns one randomly

        # Record the result
        ab.record(strategy.name, input_tokens=100, output_tokens=60, quality=1.0, latency=2.5)

        # Get comparison
        results = ab.compare()
    """

    def __init__(self, strategies: List[Strategy] = None):
        self._strategies: Dict[str, Strategy] = {}
        self._results: Dict[str, List[ABResult]] = {}
        if strategies:
            for s in strategies:
                self.add_strategy_obj(s)

    def add_strategy(self, name: str, level: str = "O2", dict_compress: bool = True,
                     shorthand: bool = True, dedup: bool = True, description: str = "") -> None:
        s = Strategy(name, level, dict_compress, shorthand, dedup, description)
        self.add_strategy_obj(s)

    def add_strategy_obj(self, s: Strategy) -> None:
        self._strategies[s.name] = s
        self._results[s.name] = []

    def load_presets(self, *names: str) -> None:
        for name in names:
            if name in PRESET_STRATEGIES:
                self.add_strategy_obj(PRESET_STRATEGIES[name])

    def get_strategy(self) -> Strategy:
        """Get a randomly assigned strategy for this call."""
        strategies = list(self._strategies.values())
        return random.choice(strategies) if strategies else PRESET_STRATEGIES["full"]

    def record(self, strategy_name: str, input_tokens: int, output_tokens: int,
               quality_score: float = 1.0, latency_ms: float = 0.0) -> None:
        savings = round((1 - output_tokens / max(input_tokens, 1)) * 100, 1)
        result = ABResult(
            strategy_name=strategy_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            savings_pct=savings,
            quality_score=quality_score,
            latency_ms=latency_ms,
        )
        if strategy_name not in self._results:
            self._results[strategy_name] = []
        self._results[strategy_name].append(result)

    def compare(self) -> List[dict]:
        comparison = []
        for name, results in self._results.items():
            if not results:
                continue
            avg_savings = sum(r.savings_pct for r in results) / len(results)
            avg_quality = sum(r.quality_score for r in results) / len(results)
            avg_latency = sum(r.latency_ms for r in results) / len(results)
            total_in = sum(r.input_tokens for r in results)
            total_out = sum(r.output_tokens for r in results)
            comparison.append({
                "strategy": name,
                "calls": len(results),
                "avg_savings_pct": round(avg_savings, 1),
                "avg_quality": round(avg_quality, 4),
                "avg_latency_ms": round(avg_latency, 2),
                "total_tokens_in": total_in,
                "total_tokens_out": total_out,
                "total_saved": total_in - total_out,
                "description": self._strategies.get(name, Strategy(name)).description,
            })
        comparison.sort(key=lambda x: -x["avg_savings_pct"])
        return comparison

    def winner(self) -> Optional[dict]:
        comp = self.compare()
        if not comp:
            return None
        # Winner = highest savings with quality >= 0.95
        qualified = [c for c in comp if c["avg_quality"] >= 0.95]
        return qualified[0] if qualified else comp[0]

    def summary(self) -> dict:
        return {
            "strategies": len(self._strategies),
            "total_calls": sum(len(r) for r in self._results.values()),
            "comparison": self.compare(),
            "winner": self.winner(),
        }
