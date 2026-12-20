"""Short-term and long-term memory for context management.

STM: Current conversation/span — recent tool results, LLM responses, user messages.
     Auto-evicts oldest entries when capacity is reached.
     Content here may already be compressed by AQ.

LTM: Cross-span persistent knowledge — key facts, tool patterns, user preferences.
     Stored as compact summaries. Survives span boundaries.
     Already compressed — skip re-compression.
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# Use Rust for heavy operations when available
try:
    from context_compiler._core import memory_ops as _rust_memory_ops
    _HAS_RUST = True
except ImportError:
    _HAS_RUST = False


def _fast_hash(content: str) -> str:
    """Fast content hash — uses Rust when available, fallback to Python blake2b."""
    if _HAS_RUST:
        result = _rust_memory_ops("hash", content, None)
        return result["hash"]
    return hashlib.blake2b(content.encode(), digest_size=16).hexdigest()


def _fast_estimate_tokens(content: str) -> int:
    """Token estimation — uses Rust cc-hir when available."""
    if _HAS_RUST:
        result = _rust_memory_ops("estimate", content, None)
        return result["tokens"]
    return max(1, len(content) // 4)


@dataclass
class MemoryEntry:
    """A single memory entry."""

    key: str
    content: str
    source_type: str  # tool, llm_call, rag, system, user
    source_name: str
    tokens: int
    timestamp: float = field(default_factory=time.time)
    is_compressed: bool = False  # True if AQ already compressed this
    compression_method: str = ""  # e.g. "dict+shorthand", "rust_o2"
    access_count: int = 0
    relevance_score: float = 1.0
    span_id: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def age_seconds(self) -> float:
        return time.time() - self.timestamp

    @property
    def content_hash(self) -> str:
        return _fast_hash(self.content)


class ShortTermMemory:
    """Current conversation memory — bounded, auto-evicting.

    Tracks recent context entries within a span. When capacity is reached,
    evicts lowest-relevance entries first. Entries are marked as already-compressed
    so the interceptor can skip re-compression.
    """

    def __init__(self, max_tokens: int = 32000, max_entries: int = 100):
        self.max_tokens = max_tokens
        self.max_entries = max_entries
        self._entries: List[MemoryEntry] = []
        self._total_tokens = 0

    def add(self, entry: MemoryEntry) -> Optional[List[MemoryEntry]]:
        """Add entry to STM. Returns evicted entries (if any) for potential LTM promotion.

        When full, the lowest relevance-per-age entries are evicted down to 90% of the limits in one sorted pass,
        not one linear scan per added entry (which made every add O(n) once the memory filled up)."""
        evicted = []
        if self._entries and (self._total_tokens + entry.tokens > self.max_tokens
                              or len(self._entries) >= self.max_entries):
            now = time.time()
            ranked = sorted(self._entries, key=lambda e: e.relevance_score / max(now - e.timestamp, 1))
            token_goal = max(self.max_tokens * 0.9 - entry.tokens, 0)
            count_goal = max(int(self.max_entries * 0.9) - 1, 0)
            drop = 0
            tokens, count = self._total_tokens, len(self._entries)
            while drop < len(ranked) and (tokens > token_goal or count > count_goal):
                tokens -= ranked[drop].tokens
                count -= 1
                drop += 1
            gone = {id(e) for e in ranked[:drop]}
            evicted = ranked[:drop]
            self._entries = [e for e in self._entries if id(e) not in gone]
            self._total_tokens = tokens

        self._entries.append(entry)
        self._total_tokens += entry.tokens
        return evicted if evicted else None

    def get_context(self, max_tokens: Optional[int] = None) -> List[MemoryEntry]:
        """Get entries for context injection, ordered by relevance then recency."""
        entries = sorted(
            self._entries, key=lambda e: (-e.relevance_score, e.timestamp)
        )
        if max_tokens is None:
            return entries
        result = []
        budget = max_tokens
        for e in entries:
            if e.tokens <= budget:
                result.append(e)
                budget -= e.tokens
                e.access_count += 1
        return result

    def find(self, key: str) -> Optional[MemoryEntry]:
        """Find entry by key."""
        for e in self._entries:
            if e.key == key:
                e.access_count += 1
                return e
        return None

    def clear(self) -> List[MemoryEntry]:
        """Clear STM, returning all entries for potential LTM promotion."""
        entries = list(self._entries)
        self._entries.clear()
        self._total_tokens = 0
        return entries

    @property
    def total_tokens(self) -> int:
        return self._total_tokens

    @property
    def entry_count(self) -> int:
        return len(self._entries)

    @property
    def utilization(self) -> float:
        return self._total_tokens / max(self.max_tokens, 1)

    def summary(self) -> dict:
        return {
            "entries": self.entry_count,
            "total_tokens": self._total_tokens,
            "max_tokens": self.max_tokens,
            "utilization_pct": round(self.utilization * 100, 1),
            "sources": {
                e.source_type: sum(
                    1 for x in self._entries if x.source_type == e.source_type
                )
                for e in self._entries
            },
        }


class LongTermMemory:
    """Persistent knowledge memory — survives across spans.

    Stores compact, already-compressed summaries of key facts.
    Content here is marked is_compressed=True so AQ skips re-compression.
    Entries are promoted from STM eviction or explicit storage.
    """

    def __init__(self, max_entries: int = 500, max_tokens: int = 50000):
        self.max_entries = max_entries
        self.max_tokens = max_tokens
        self._entries: Dict[str, MemoryEntry] = {}  # keyed by content_hash
        self._total_tokens = 0

    def promote(self, entry: MemoryEntry, summary: str = "") -> bool:
        """Promote an STM entry to LTM. Optionally compress further via summary."""
        content = summary if summary else entry.content
        tokens = _fast_estimate_tokens(content)

        ltm_entry = MemoryEntry(
            key=entry.key,
            content=content,
            source_type=entry.source_type,
            source_name=entry.source_name,
            tokens=tokens,
            timestamp=entry.timestamp,
            is_compressed=True,
            compression_method=entry.compression_method or "ltm_promotion",
            access_count=entry.access_count,
            relevance_score=entry.relevance_score,
            span_id=entry.span_id,
            metadata={
                **entry.metadata,
                "promoted_at": time.time(),
                "original_tokens": entry.tokens,
            },
        )

        h = ltm_entry.content_hash
        if h in self._entries:
            # Update access count but don't duplicate
            self._entries[h].access_count += 1
            return False

        # Evict if needed: the least accessed-per-age entries, down to 90% of the limits in one sorted pass
        if self._entries and (self._total_tokens + tokens > self.max_tokens
                              or len(self._entries) >= self.max_entries):
            now = time.time()
            ranked = sorted(self._entries, key=lambda k: self._entries[k].access_count
                            / max(now - self._entries[k].timestamp, 1))
            token_goal = max(self.max_tokens * 0.9 - tokens, 0)
            count_goal = max(int(self.max_entries * 0.9) - 1, 0)
            for k in ranked:
                if self._total_tokens <= token_goal and len(self._entries) <= count_goal:
                    break
                self._total_tokens -= self._entries[k].tokens
                del self._entries[k]

        self._entries[h] = ltm_entry
        self._total_tokens += tokens
        return True

    def store(
        self,
        key: str,
        content: str,
        source_type: str = "system",
        source_name: str = "ltm",
        relevance: float = 1.0,
        metadata: dict = None,
    ) -> MemoryEntry:
        """Directly store a fact in LTM (already compressed, skip AQ)."""
        tokens = _fast_estimate_tokens(content)
        entry = MemoryEntry(
            key=key,
            content=content,
            source_type=source_type,
            source_name=source_name,
            tokens=tokens,
            is_compressed=True,
            compression_method="direct_ltm",
            relevance_score=relevance,
            metadata=metadata or {},
        )
        h = entry.content_hash
        self._entries[h] = entry
        self._total_tokens += tokens
        return entry

    def recall(
        self,
        query: str = "",
        max_tokens: Optional[int] = None,
        source_filter: Optional[str] = None,
    ) -> List[MemoryEntry]:
        """Recall entries from LTM. Simple keyword match + relevance sort."""
        entries = list(self._entries.values())
        if source_filter:
            entries = [e for e in entries if e.source_type == source_filter]
        if query:
            q = query.lower()
            entries = [
                e for e in entries if q in e.content.lower() or q in e.key.lower()
            ]
        entries.sort(key=lambda e: -e.relevance_score)

        if max_tokens is None:
            for e in entries:
                e.access_count += 1
            return entries

        result = []
        budget = max_tokens
        for e in entries:
            if e.tokens <= budget:
                result.append(e)
                budget -= e.tokens
                e.access_count += 1
        return result

    def get_context(self, max_tokens: Optional[int] = None) -> List[MemoryEntry]:
        """Get all LTM entries for context injection."""
        return self.recall(max_tokens=max_tokens)

    @property
    def total_tokens(self) -> int:
        return self._total_tokens

    @property
    def entry_count(self) -> int:
        return len(self._entries)

    def summary(self) -> dict:
        entries = list(self._entries.values())
        return {
            "entries": len(entries),
            "total_tokens": self._total_tokens,
            "max_tokens": self.max_tokens,
            "avg_relevance": round(
                sum(e.relevance_score for e in entries) / max(len(entries), 1), 3
            ),
            "sources": {},
        }


class ContextMemoryManager:
    """Unified manager for STM + LTM with auto-promotion and context assembly.

    Usage:
        mem = ContextMemoryManager(stm_tokens=32000, ltm_tokens=50000)

        # Add content (interceptor calls this after compression)
        mem.add("tool_result_1", compressed_text, source_type="tool",
                source_name="read_file", tokens=150, is_compressed=True)

        # Get assembled context for LLM
        context = mem.get_context(budget=8000)

        # Check if content needs compression
        if mem.is_already_compressed(packet_id):
            skip_compression()
    """

    def __init__(
        self,
        stm_tokens: int = 32000,
        ltm_tokens: int = 50000,
        stm_max_entries: int = 100,
        ltm_max_entries: int = 500,
        auto_promote: bool = True,
    ):
        self.stm = ShortTermMemory(
            max_tokens=stm_tokens, max_entries=stm_max_entries
        )
        self.ltm = LongTermMemory(
            max_tokens=ltm_tokens, max_entries=ltm_max_entries
        )
        self.auto_promote = auto_promote
        self._compressed_hashes: set = set()  # Track what's been compressed

    def add(
        self,
        key: str,
        content: str,
        source_type: str,
        source_name: str,
        tokens: int,
        is_compressed: bool = False,
        compression_method: str = "",
        relevance: float = 1.0,
        span_id: str = "",
        metadata: dict = None,
    ) -> MemoryEntry:
        """Add content to STM. Evicted entries auto-promote to LTM."""
        entry = MemoryEntry(
            key=key,
            content=content,
            source_type=source_type,
            source_name=source_name,
            tokens=tokens,
            is_compressed=is_compressed,
            compression_method=compression_method,
            relevance_score=relevance,
            span_id=span_id,
            metadata=metadata or {},
        )

        if is_compressed:
            self._compressed_hashes.add(entry.content_hash)

        evicted = self.stm.add(entry)

        # Auto-promote evicted entries to LTM
        if evicted and self.auto_promote:
            for e in evicted:
                if e.access_count > 0 or e.relevance_score > 0.5:
                    self.ltm.promote(e)

        return entry

    def store_fact(
        self,
        key: str,
        fact: str,
        source_type: str = "system",
        relevance: float = 1.0,
    ) -> MemoryEntry:
        """Store a persistent fact directly in LTM (skips STM)."""
        return self.ltm.store(
            key, fact, source_type=source_type, relevance=relevance
        )

    def is_already_compressed(self, content: str) -> bool:
        """Check if content was already compressed by AQ (skip re-compression)."""
        h = _fast_hash(content)
        return h in self._compressed_hashes

    def mark_compressed(self, content: str) -> None:
        """Mark content as already compressed."""
        h = _fast_hash(content)
        self._compressed_hashes.add(h)

    def get_context(
        self, budget: Optional[int] = None, include_ltm: bool = True
    ) -> List[MemoryEntry]:
        """Assemble context from STM + LTM within token budget.

        Returns entries ordered: LTM facts first (persistent knowledge),
        then STM entries (recent context) — following sandwich placement.
        """
        ltm_budget = int(budget * 0.3) if budget else None
        stm_budget = int(budget * 0.7) if budget else None

        result = []
        if include_ltm:
            ltm_entries = self.ltm.get_context(max_tokens=ltm_budget)
            result.extend(ltm_entries)

        stm_entries = self.stm.get_context(max_tokens=stm_budget)
        result.extend(stm_entries)

        return result

    def recall(
        self, query: str, max_tokens: Optional[int] = None
    ) -> List[MemoryEntry]:
        """Search across both STM and LTM."""
        stm_results = [
            e
            for e in self.stm._entries
            if query.lower() in e.content.lower()
            or query.lower() in e.key.lower()
        ]
        ltm_results = self.ltm.recall(query, max_tokens=max_tokens)
        return stm_results + ltm_results

    def on_span_end(self) -> None:
        """Called when a span ends. Promotes important STM entries to LTM."""
        entries = self.stm.clear()
        for e in entries:
            # Promote frequently accessed or high-relevance entries
            if e.access_count >= 2 or e.relevance_score >= 0.8:
                self.ltm.promote(e)

    def summary(self) -> dict:
        return {
            "stm": self.stm.summary(),
            "ltm": self.ltm.summary(),
            "compressed_tracked": len(self._compressed_hashes),
            "total_tokens": self.stm.total_tokens + self.ltm.total_tokens,
        }
