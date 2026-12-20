"""Budget Marketplace -- per-category token budget enforcement.

Context categories compete for budget with configurable priorities.
When pressure rises, lowest-priority content gets compressed first.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class BudgetSlot:
    name: str           # "system", "tools", "history", "rag", "llm_call"
    priority: int       # 1=highest (protected), 5=lowest (compressed first)
    min_pct: float      # minimum % of window guaranteed
    max_pct: float      # maximum % allowed
    current_tokens: int = 0


class BudgetMarketplace:
    """Enforce per-category token budgets with priority-based compression."""

    DEFAULT_SLOTS = {
        "system": {"priority": 1, "min_pct": 5, "max_pct": 15},
        "llm_call": {"priority": 2, "min_pct": 10, "max_pct": 30},
        "tools": {"priority": 3, "min_pct": 20, "max_pct": 50},
        "rag": {"priority": 3, "min_pct": 5, "max_pct": 30},
        "history": {"priority": 4, "min_pct": 5, "max_pct": 40},
    }

    def __init__(self, context_window: int, slots: dict[str, dict] | None = None):
        self._window = context_window
        self._slots: dict[str, BudgetSlot] = {}
        config = slots if slots else self.DEFAULT_SLOTS
        for name, cfg in config.items():
            self._slots[name] = BudgetSlot(name=name, **cfg)

    def allocate(self, source_type: str, tokens: int) -> str:
        """Record token usage for a source. Returns compression recommendation."""
        slot = self._slots.get(source_type, self._slots.get("tools"))
        if slot is None:
            return "pass"
        slot.current_tokens += tokens
        max_tokens = int(self._window * slot.max_pct / 100)
        if slot.current_tokens > max_tokens:
            return "compress"  # over max allocation
        return "pass"

    def recommend_level(self, source_type: str) -> str:
        """Recommend compression level for a source based on budget pressure."""
        slot = self._slots.get(source_type, self._slots.get("tools"))
        if slot is None:
            return "O0"
        max_tokens = self._window * slot.max_pct / 100
        usage_pct = slot.current_tokens / max(max_tokens, 1)
        if usage_pct < 0.5:
            return "O0"
        if usage_pct < 0.8:
            return "O1"
        return "O2"

    def get_compression_order(self) -> list[str]:
        """Return source types in order of compression priority (lowest priority first)."""
        return [s.name for s in sorted(self._slots.values(), key=lambda s: -s.priority)]

    @property
    def allocations(self) -> dict[str, dict]:
        """Current budget state per slot."""
        return {
            name: {
                "priority": slot.priority,
                "current_tokens": slot.current_tokens,
                "max_tokens": int(self._window * slot.max_pct / 100),
                "usage_pct": round(
                    slot.current_tokens / max(self._window * slot.max_pct / 100, 1) * 100, 1
                ),
                "recommendation": self.recommend_level(name),
            }
            for name, slot in self._slots.items()
        }

    def reset(self):
        """Reset all token counts to zero."""
        for slot in self._slots.values():
            slot.current_tokens = 0
