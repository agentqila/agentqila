"""Automated prompt optimization — analyze prompts and recommend improvements.

Based on observed compression patterns, suggests:
- Redundant instructions to remove
- Verbose phrases to shorten
- Repeated content to deduplicate
- Optimal prompt structure for cache hits
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List


@dataclass
class OptimizationRecommendation:
    category: str       # "redundancy", "verbosity", "structure", "caching", "dedup"
    severity: str       # "high", "medium", "low"
    message: str
    current_tokens: int
    potential_tokens: int
    savings_pct: float
    example_before: str = ""
    example_after: str = ""


class PromptOptimizer:
    """Analyze prompts and recommend optimizations.

    Usage:
        optimizer = PromptOptimizer()
        recs = optimizer.analyze(system_prompt)
        optimizer.print_report(recs)
    """

    def __init__(self):
        self._seen_prompts: List[dict] = []

    def analyze(self, text: str, source_type: str = "system") -> List[OptimizationRecommendation]:
        recs = []
        tokens = max(1, len(text) // 4)

        # 1. Check verbosity
        verbose_patterns = [
            (r'\b(please|kindly|would you|could you)\b', "Remove politeness markers — LLMs don't need them"),
            (r'\b(make sure to|ensure that|it is important to|remember to)\b', "Simplify imperative phrases"),
            (r'\b(in order to|for the purpose of|with the aim of)\b', "Replace with 'to'"),
            (r'\b(at this point in time|at the present moment)\b', "Replace with 'now'"),
            (r'\b(due to the fact that|owing to the fact that)\b', "Replace with 'because'"),
        ]
        for pattern, suggestion in verbose_patterns:
            matches = re.findall(pattern, text, re.IGNORECASE)
            if matches:
                savings = len(matches) * 3  # ~3 tokens per match
                recs.append(OptimizationRecommendation(
                    category="verbosity", severity="medium",
                    message=f"{suggestion} ({len(matches)} instances)",
                    current_tokens=tokens, potential_tokens=tokens - savings,
                    savings_pct=round(savings / tokens * 100, 1),
                ))

        # 2. Check for repeated instructions
        sentences = [s.strip() for s in re.split(r'[.!?\n]', text) if s.strip()]
        seen = {}
        for s in sentences:
            key = s.lower()[:50]
            seen[key] = seen.get(key, 0) + 1
        repeats = {k: v for k, v in seen.items() if v > 1}
        if repeats:
            repeat_tokens = sum(len(k) // 4 * (v - 1) for k, v in repeats.items())
            recs.append(OptimizationRecommendation(
                category="redundancy", severity="high",
                message=f"{len(repeats)} repeated instruction(s) — remove duplicates",
                current_tokens=tokens, potential_tokens=tokens - repeat_tokens,
                savings_pct=round(repeat_tokens / tokens * 100, 1),
            ))

        # 3. Check prompt length
        if tokens > 500:
            recs.append(OptimizationRecommendation(
                category="structure", severity="low",
                message=f"System prompt is {tokens} tokens — consider splitting into cached (stable) and dynamic parts",
                current_tokens=tokens, potential_tokens=tokens,
                savings_pct=0,
            ))

        # 4. Check for cache optimization
        if source_type == "system" and tokens > 100:
            recs.append(OptimizationRecommendation(
                category="caching", severity="medium",
                message="Place stable instructions first for prompt cache hits (up to 90% cheaper)",
                current_tokens=tokens, potential_tokens=int(tokens * 0.1),
                savings_pct=90.0,
            ))

        # 5. Check for shorthand opportunities
        try:
            from context_compiler._core import shorthand_compress
            compressed = shorthand_compress(text)
            if len(compressed) < len(text) * 0.9:
                saved = (len(text) - len(compressed)) // 4
                recs.append(OptimizationRecommendation(
                    category="verbosity", severity="high",
                    message=f"AQ shorthand can save {saved} tokens automatically",
                    current_tokens=tokens, potential_tokens=tokens - saved,
                    savings_pct=round(saved / tokens * 100, 1),
                    example_before=text[:80],
                    example_after=compressed[:80],
                ))
        except ImportError:
            pass

        # Sort by potential savings
        recs.sort(key=lambda r: -r.savings_pct)
        return recs

    def print_report(self, recs: List[OptimizationRecommendation]) -> str:
        lines = ["Prompt Optimization Report", "=" * 40]
        total_savings = 0
        for r in recs:
            lines.append(f"\n[{r.severity.upper()}] {r.category}: {r.message}")
            lines.append(f"  Potential: {r.savings_pct}% savings")
            if r.example_before:
                lines.append(f"  Before: {r.example_before}")
                lines.append(f"  After:  {r.example_after}")
            total_savings += r.savings_pct
        lines.append(f"\nTotal potential savings: {min(total_savings, 95)}%")
        report = "\n".join(lines)
        print(report)
        return report

    def summary(self) -> dict:
        return {"prompts_analyzed": len(self._seen_prompts)}
