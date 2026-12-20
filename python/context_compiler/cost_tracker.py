"""Real cost tracking — maps token savings to actual $ saved per model.

Supports all major LLM providers with current pricing.
Tracks cumulative savings across spans and sessions.
"""
from __future__ import annotations
import time
from dataclasses import dataclass, field
from typing import Dict, Optional


# Pricing per 1M tokens (USD). ONE source of truth: cc-rules `data/prices.json` (`cc_rules::cost::BUNDLED_PRICES`),
# which every Rust cost gate (spend, budgets, the cache guard, the stale cost model) and the Node / WASM hosts read
# too; this module only loads it through the core (`_core.price_table()`), keeping the table's order (the fuzzy match
# depends on it) and the layout the callers know: {model: {input, output, cached_input[, cache_write]}}.
#
# Anthropic rows are from https://platform.claude.com/docs/en/about-claude/pricing (scripts/check_prices.py diffs the
# table against that page). cache_write is the 5-minute write price (1.25x input); 1-hour writes are 2x input
# (cc-rules CACHE_WRITE_1H_MULTIPLIER). Every model we may route to gets its own row: the family aliases price an
# unlisted model as the newest one. To change a price, edit that file and python/tests/data/price_table_golden.json
# (the golden test fails until both say the same), then rebuild the core.
def _load_prices() -> tuple:
    import json
    from context_compiler import _core
    table = json.loads(_core.price_table())
    return {name: price for name, price in table["models"]}, table["default"]


MODEL_PRICING, DEFAULT_PRICING = _load_prices()

# Context window (input tokens per request) of the models whose window we know. Context sizes from Anthropic's
# model overview, checked 2026-10-17: the Claude 5.x models below are 1M; the Claude 4.x models that are in the
# pricing table are 200k. Family aliases, claude-haiku-5-5 / claude-mythos-5 (not in the model list) and the 4.6+
# ids (window not confirmed here) are left out on purpose: context_window() returns None for them, and the
# dashboard shows the token count without a gauge rather than guessing a window.
MODEL_CONTEXT_WINDOW = {
    "claude-opus-5-5": 1_000_000,
    "claude-opus-5": 1_000_000,
    "claude-sonnet-5-5": 1_000_000,
    "claude-sonnet-5": 1_000_000,
    "claude-fable-5-1": 1_000_000,
    "claude-fable-5": 1_000_000,
    "claude-mythos-5-1": 1_000_000,
    "claude-opus-4-5": 200_000,
    "claude-opus-4-1": 200_000,
    "claude-opus-4": 200_000,
    "claude-sonnet-4-5": 200_000,
    "claude-sonnet-4": 200_000,
    "claude-haiku-4-5": 200_000,
}


def context_window(model: str) -> Optional[int]:
    """Context window of a model in tokens, or None when unknown. Matches the id exactly or with a date
    suffix (claude-opus-5-5-20261001); never fuzzy, so an unlisted model is never given a guessed window."""
    m = (model or "").strip().lower()
    if m in MODEL_CONTEXT_WINDOW:
        return MODEL_CONTEXT_WINDOW[m]
    base, _, tail = m.rpartition("-")
    if tail.isdigit() and len(tail) == 8 and base in MODEL_CONTEXT_WINDOW:
        return MODEL_CONTEXT_WINDOW[base]
    return None


def price_known(model: str, wire: Optional[str] = None) -> bool:
    """Whether the table prices this model (exactly or by the fuzzy match); never for an empty name. With `wire`
    (`anthropic`, `openai`, ...: plan 2026-11-08 S6) only that provider's rows count (cc_rules lookup_wire)."""
    # both modes use the core's boundary rule (plan 2026-11-08 review): `4` or `gpt-4o-transcribe` is never priced
    from context_compiler import _core
    return _core.price_lookup_wire(str(wire) if wire else None, model or "") is not None


def _lookup(model: str) -> Optional[dict]:
    """Twin of cc_rules::cost::Prices::lookup: exact name, else the fuzzy match where the longest key wins; None
    for an empty or unknown model (an empty name used to match every key, so it was priced as gpt-4o)."""
    model = model or ""
    if not model.strip():
        return None
    if model in MODEL_PRICING:
        return MODEL_PRICING[model]
    model_lower = model.lower()
    hits = [k for k in MODEL_PRICING if k and (k in model_lower or model_lower in k)]
    return MODEL_PRICING[max(reversed(hits), key=len)] if hits else None  # ties: the last, as in Rust


def get_pricing(model: str) -> dict:
    """Get pricing for a model. Fuzzy matches model names; an empty or unknown model gets DEFAULT_PRICING (the
    guard's conservative estimate). Dashboard spend never uses that default: it counts such rows as unpriced
    (context_compiler.spend)."""
    p = _lookup(model)
    return DEFAULT_PRICING if p is None else p


@dataclass
class CostEntry:
    """A single cost event."""
    model: str
    input_tokens: int
    output_tokens: int
    saved_tokens: int
    cost_without_cc: float  # $ without compression
    cost_with_cc: float     # $ with compression
    cost_saved: float       # $ saved
    cached_tokens: int = 0
    cache_savings: float = 0.0
    timestamp: float = field(default_factory=time.time)
    span_id: str = ""
    source_type: str = ""


class CostTracker:
    """Track real $ cost savings from context compression.

    Usage:
        tracker = CostTracker(model="gpt-4o")
        tracker.record(input_tokens=1000, output_tokens=600, saved_tokens=400)
        print(tracker.summary())
    """

    def __init__(self, model: str = "gpt-4o"):
        self.model = model
        self.pricing = get_pricing(model)
        self._entries: list[CostEntry] = []
        self._total_input = 0
        self._total_output = 0
        self._total_saved = 0
        self._total_cost_without = 0.0
        self._total_cost_with = 0.0
        self._total_cache_savings = 0.0

    def record(self, input_tokens: int, output_tokens: int, saved_tokens: int,
               cached_tokens: int = 0, span_id: str = "", source_type: str = "") -> CostEntry:
        """Record a compression event and calculate cost savings."""
        cost_without = (input_tokens / 1_000_000) * self.pricing["input"]
        cost_with = (output_tokens / 1_000_000) * self.pricing["input"]
        cost_saved = cost_without - cost_with

        cache_savings = 0.0
        if cached_tokens > 0:
            normal_cost = (cached_tokens / 1_000_000) * self.pricing["input"]
            cached_cost = (cached_tokens / 1_000_000) * self.pricing["cached_input"]
            cache_savings = normal_cost - cached_cost

        entry = CostEntry(
            model=self.model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            saved_tokens=saved_tokens,
            cost_without_cc=cost_without,
            cost_with_cc=cost_with,
            cost_saved=cost_saved,
            cached_tokens=cached_tokens,
            cache_savings=cache_savings,
            span_id=span_id,
            source_type=source_type,
        )
        self._entries.append(entry)
        self._total_input += input_tokens
        self._total_output += output_tokens
        self._total_saved += saved_tokens
        self._total_cost_without += cost_without
        self._total_cost_with += cost_with
        self._total_cache_savings += cache_savings
        return entry

    def summary(self) -> dict:
        """Get cost tracking summary."""
        total_cost_saved = self._total_cost_without - self._total_cost_with + self._total_cache_savings
        return {
            "model": self.model,
            "pricing": self.pricing,
            "total_input_tokens": self._total_input,
            "total_output_tokens": self._total_output,
            "total_saved_tokens": self._total_saved,
            "savings_pct": round((self._total_saved / max(self._total_input, 1)) * 100, 1),
            "cost_without_cc": round(self._total_cost_without, 6),
            "cost_with_cc": round(self._total_cost_with, 6),
            "cost_saved": round(total_cost_saved, 6),
            "cache_savings": round(self._total_cache_savings, 6),
            "total_events": len(self._entries),
            "cost_per_1k_tokens": round(self.pricing["input"] / 1000, 6),
            # Projections
            "projected_monthly_savings": round(total_cost_saved * 30 * 24 / max(self._elapsed_hours(), 1/60), 2),
        }

    def _elapsed_hours(self) -> float:
        if not self._entries:
            return 0.0
        first = self._entries[0].timestamp
        last = self._entries[-1].timestamp
        return max((last - first) / 3600, 1/3600)

    def per_span(self) -> dict:
        """Get cost breakdown by span."""
        spans: Dict[str, dict] = {}
        for e in self._entries:
            sid = e.span_id or "unknown"
            if sid not in spans:
                spans[sid] = {"input": 0, "output": 0, "saved": 0, "cost_saved": 0.0, "events": 0}
            spans[sid]["input"] += e.input_tokens
            spans[sid]["output"] += e.output_tokens
            spans[sid]["saved"] += e.saved_tokens
            spans[sid]["cost_saved"] += e.cost_saved
            spans[sid]["events"] += 1
        return spans
