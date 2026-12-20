"""Context budget tracker — monitors where tokens go in the context window."""
from __future__ import annotations
import threading
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class BudgetSlot:
    """Token usage for one source category."""
    source: str  # system_prompt, user_message, conversation_history, tool, llm_response
    raw_tokens: int = 0  # before compression
    compressed_tokens: int = 0  # after compression
    savings: int = 0
    count: int = 0  # number of items in this slot


@dataclass
class BudgetSnapshot:
    """Full context budget state at a point in time."""
    model_limit: int = 128000
    slots: dict[str, BudgetSlot] = field(default_factory=dict)

    @property
    def total_raw(self) -> int:
        return sum(s.raw_tokens for s in self.slots.values())

    @property
    def total_compressed(self) -> int:
        return sum(s.compressed_tokens for s in self.slots.values())

    @property
    def total_savings(self) -> int:
        return self.total_raw - self.total_compressed

    @property
    def budget_used_pct(self) -> float:
        return (self.total_compressed / max(self.model_limit, 1)) * 100

    @property
    def available_tokens(self) -> int:
        return max(0, self.model_limit - self.total_compressed)

    @property
    def pressure(self) -> str:
        """Budget pressure level: low, medium, high, critical."""
        pct = self.budget_used_pct
        if pct < 50:
            return "low"
        elif pct < 75:
            return "medium"
        elif pct < 90:
            return "high"
        else:
            return "critical"

    @property
    def alerts(self) -> list[str]:
        """Generate alerts based on budget state."""
        alerts = []
        pct = self.budget_used_pct
        if pct > 90:
            alerts.append(f"CRITICAL: Context {pct:.0f}% full — {self.available_tokens:,} tokens remaining. Aggressive compression needed.")
        elif pct > 75:
            alerts.append(f"HIGH: Context {pct:.0f}% full — consider compressing history.")

        # Check if any single source dominates
        if self.total_compressed > 0:
            for name, slot in self.slots.items():
                slot_pct = (slot.compressed_tokens / self.total_compressed) * 100
                if slot_pct > 60:
                    alerts.append(f"{name} using {slot_pct:.0f}% of context ({slot.compressed_tokens:,} tokens). Consider compression.")

        # Check for truncation risk on tool results
        tool_slot = self.slots.get("tool")
        if tool_slot and tool_slot.raw_tokens > self.model_limit * 0.5:
            alerts.append(f"Tool results ({tool_slot.raw_tokens:,} raw tokens) exceed 50% of model limit. AQ compression essential.")

        return alerts

    def to_dict(self) -> dict:
        return {
            "model_limit": self.model_limit,
            "total_raw": self.total_raw,
            "total_compressed": self.total_compressed,
            "total_savings": self.total_savings,
            "budget_used_pct": round(self.budget_used_pct, 1),
            "available_tokens": self.available_tokens,
            "pressure": self.pressure,
            "alerts": self.alerts,
            "slots": {
                name: {
                    "raw_tokens": slot.raw_tokens,
                    "compressed_tokens": slot.compressed_tokens,
                    "savings": slot.savings,
                    "count": slot.count,
                    "pct_of_context": round((slot.compressed_tokens / max(self.total_compressed, 1)) * 100, 1),
                }
                for name, slot in self.slots.items()
            },
        }


class BudgetTracker:
    """Tracks context budget across a span/session. Thread-safe."""

    MODEL_LIMITS = {
        "gpt-4o": 128000,
        "gpt-4o-mini": 128000,
        "gpt-4.1": 1000000,
        "gpt-4.1-mini": 1000000,
        "claude-sonnet-4-20250514": 200000,
        "claude-haiku-4-5-20241001": 200000,
        "claude-opus-4-20250514": 200000,
        "claude-3-5-haiku-20241022": 200000,
    }

    def __init__(self, model: str = "gpt-4o-mini"):
        self._lock = threading.Lock()
        self._model = model
        self._limit = self.MODEL_LIMITS.get(model, 128000)
        self._slots: dict[str, BudgetSlot] = {}

    def record(self, source: str, raw_tokens: int, compressed_tokens: int) -> None:
        """Record token usage for a source category."""
        with self._lock:
            if source not in self._slots:
                self._slots[source] = BudgetSlot(source=source)
            slot = self._slots[source]
            slot.raw_tokens += raw_tokens
            slot.compressed_tokens += compressed_tokens
            slot.savings += (raw_tokens - compressed_tokens)
            slot.count += 1

    def snapshot(self) -> BudgetSnapshot:
        """Get current budget state."""
        with self._lock:
            snap = BudgetSnapshot(model_limit=self._limit)
            snap.slots = dict(self._slots)
            return snap

    def reset(self) -> None:
        """Reset for a new span/session."""
        with self._lock:
            self._slots.clear()
