"""Context window packing -- bin-packing algorithm to optimally fill the context window.

Instead of just appending content sequentially, this packer:
1. Scores each content piece by relevance * information_density
2. Uses a modified first-fit-decreasing bin-packing algorithm
3. Respects ordering constraints (system prompt first, user query last)
4. Maximizes useful information per token
"""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import List, Optional, Tuple


@dataclass
class ContentItem:
    """An item to pack into the context window."""
    id: str
    text: str
    tokens: int
    source_type: str    # system, user, tool, rag, history, assistant
    relevance: float = 1.0  # 0-1
    priority: int = 0       # Higher = must include. 0 = optional
    compressible: bool = True
    compressed_text: str = ""
    compressed_tokens: int = 0
    metadata: dict = field(default_factory=dict)


@dataclass
class PackResult:
    """Result of packing content into a context window."""
    items: List[ContentItem]
    total_tokens: int
    window_size: int
    utilization_pct: float
    items_included: int
    items_dropped: int
    dropped_items: List[str]  # IDs of dropped items
    tokens_wasted: int        # Unfilled space


class ContextPacker:
    """Pack content into context window optimally.

    Usage:
        packer = ContextPacker(window_size=128000, reserve_pct=20)

        packer.add("sys", system_prompt, tokens=500, source_type="system", priority=10)
        packer.add("query", user_query, tokens=50, source_type="user", priority=9)
        packer.add("tool1", tool_result, tokens=2000, source_type="tool", relevance=0.9)
        packer.add("tool2", tool_result2, tokens=5000, source_type="tool", relevance=0.3)
        packer.add("history", old_history, tokens=10000, source_type="history", relevance=0.5)

        result = packer.pack()
        # Includes sys, query, tool1 at full size; tool2 compressed; history maybe dropped
    """

    def __init__(self, window_size: int = 128000, reserve_pct: float = 20.0):
        self.window_size = window_size
        self.reserve_pct = reserve_pct
        self._budget = int(window_size * (1 - reserve_pct / 100))
        self._items: List[ContentItem] = []

    def add(self, id: str, text: str, tokens: int = 0, source_type: str = "tool",
            relevance: float = 1.0, priority: int = 0, compressible: bool = True,
            compressed_text: str = "", compressed_tokens: int = 0) -> None:
        """Add a content item to the packing queue."""
        if tokens == 0:
            tokens = max(1, len(text) // 4)
        if compressed_tokens == 0 and compressed_text:
            compressed_tokens = max(1, len(compressed_text) // 4)

        self._items.append(ContentItem(
            id=id, text=text, tokens=tokens, source_type=source_type,
            relevance=relevance, priority=priority, compressible=compressible,
            compressed_text=compressed_text, compressed_tokens=compressed_tokens,
        ))

    def pack(self) -> PackResult:
        """Pack items into the context window using priority + relevance scoring."""
        # Sort: mandatory items first (by priority desc), then by score
        mandatory = [i for i in self._items if i.priority > 0]
        optional = [i for i in self._items if i.priority == 0]

        mandatory.sort(key=lambda x: -x.priority)
        # Score optional items: relevance * density (tokens per char)
        for item in optional:
            density = item.tokens / max(len(item.text), 1)
            item.metadata["_pack_score"] = item.relevance * (1 + density)
        optional.sort(key=lambda x: -x.metadata.get("_pack_score", 0))

        included = []
        dropped = []
        remaining = self._budget

        # Phase 1: Include all mandatory items
        for item in mandatory:
            tokens_to_use = item.tokens
            if tokens_to_use > remaining and item.compressed_tokens > 0:
                tokens_to_use = item.compressed_tokens
            if tokens_to_use <= remaining:
                included.append(item)
                remaining -= tokens_to_use
            else:
                dropped.append(item.id)

        # Phase 2: Fill with optional items (try compressed first if tight)
        for item in optional:
            if item.tokens <= remaining:
                included.append(item)
                remaining -= item.tokens
            elif item.compressed_tokens > 0 and item.compressed_tokens <= remaining:
                included.append(item)
                remaining -= item.compressed_tokens
            else:
                dropped.append(item.id)

        total_tokens = self._budget - remaining

        # Reorder for optimal layout: system first, user last, rest by relevance
        ordered = self._reorder(included)

        return PackResult(
            items=ordered,
            total_tokens=total_tokens,
            window_size=self.window_size,
            utilization_pct=round(total_tokens / self.window_size * 100, 1),
            items_included=len(included),
            items_dropped=len(dropped),
            dropped_items=dropped,
            tokens_wasted=remaining,
        )

    def _reorder(self, items: List[ContentItem]) -> List[ContentItem]:
        """Reorder items for optimal attention placement."""
        system = [i for i in items if i.source_type == "system"]
        user = [i for i in items if i.source_type == "user"]
        rest = [i for i in items if i.source_type not in ("system", "user")]
        # System first, then rest by relevance, user query last
        rest.sort(key=lambda x: -x.relevance)
        return system + rest + user

    def stats(self) -> dict:
        return {
            "window_size": self.window_size,
            "budget": self._budget,
            "reserve_pct": self.reserve_pct,
            "items_queued": len(self._items),
            "total_queued_tokens": sum(i.tokens for i in self._items),
        }
