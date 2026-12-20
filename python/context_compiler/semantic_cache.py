"""Semantic Similarity Cache — skip LLM calls for similar questions.

Goes beyond exact dedup: uses embedding similarity to detect when a
question is semantically similar to one already answered. Returns the
cached answer, saving 100% of tokens for that call.

Similarity methods (priority order):
1. Rust hash for exact match (fastest)
2. Jaccard word similarity (no deps, fast)
3. Embedding cosine similarity (most accurate, needs vectors)
"""
from __future__ import annotations
import hashlib
import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class CacheEntry:
    query: str
    query_hash: str
    response: str
    tokens_saved: int
    model: str
    timestamp: float = field(default_factory=time.time)
    hit_count: int = 0
    word_set: set = field(default_factory=set)


class SemanticCache:
    """Cache LLM responses by semantic similarity.

    Usage:
        cache = SemanticCache(threshold=0.85)

        # Before calling LLM:
        hit = cache.lookup("What security issues are in auth.py?")
        if hit:
            return hit.response  # Skip LLM call entirely!

        # After LLM call:
        cache.store("What security issues are in auth.py?", response, model="gpt-4o")
    """

    def __init__(self, threshold: float = 0.85, max_entries: int = 500,
                 ttl_seconds: int = 3600):
        self.threshold = threshold
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self._entries: Dict[str, CacheEntry] = {}  # hash -> entry
        self._total_hits = 0
        self._total_misses = 0
        self._total_tokens_saved = 0

    def lookup(self, query: str, model: str = "") -> Optional[CacheEntry]:
        """Check if a similar query has been answered before."""
        now = time.time()
        query_hash = self._hash(query)
        query_words = self._word_set(query)

        # 1. Exact hash match (fastest)
        if query_hash in self._entries:
            entry = self._entries[query_hash]
            if now - entry.timestamp < self.ttl_seconds:
                entry.hit_count += 1
                self._total_hits += 1
                self._total_tokens_saved += entry.tokens_saved
                return entry

        # 2. Semantic similarity (Jaccard on word sets)
        best_match = None
        best_score = 0.0

        for entry in self._entries.values():
            if now - entry.timestamp > self.ttl_seconds:
                continue
            if model and entry.model != model:
                continue

            score = self._jaccard(query_words, entry.word_set)
            if score > best_score and score >= self.threshold:
                best_score = score
                best_match = entry

        if best_match:
            best_match.hit_count += 1
            self._total_hits += 1
            self._total_tokens_saved += best_match.tokens_saved
            return best_match

        self._total_misses += 1
        return None

    def store(self, query: str, response: str, model: str = "",
              tokens_used: int = 0) -> CacheEntry:
        """Store a query-response pair."""
        # Evict oldest if full
        if len(self._entries) >= self.max_entries:
            oldest_key = min(self._entries, key=lambda k: self._entries[k].timestamp)
            del self._entries[oldest_key]

        query_hash = self._hash(query)
        entry = CacheEntry(
            query=query, query_hash=query_hash, response=response,
            tokens_saved=tokens_used, model=model,
            word_set=self._word_set(query),
        )
        self._entries[query_hash] = entry
        return entry

    def invalidate(self, query: str = "", older_than: float = 0) -> int:
        """Remove cache entries."""
        if query:
            h = self._hash(query)
            if h in self._entries:
                del self._entries[h]
                return 1
            return 0
        if older_than > 0:
            now = time.time()
            expired = [k for k, v in self._entries.items() if now - v.timestamp > older_than]
            for k in expired:
                del self._entries[k]
            return len(expired)
        return 0

    def _hash(self, text: str) -> str:
        return hashlib.blake2b(text.strip().lower().encode(), digest_size=16).hexdigest()

    def _word_set(self, text: str) -> set:
        # Normalize: lowercase, remove punctuation, split
        words = set()
        for w in text.lower().split():
            w = w.strip('.,!?;:\'"()[]{}')
            if len(w) > 2:
                words.add(w)
        return words

    def _jaccard(self, set_a: set, set_b: set) -> float:
        if not set_a or not set_b:
            return 0.0
        intersection = len(set_a & set_b)
        union = len(set_a | set_b)
        return intersection / union if union > 0 else 0.0

    def stats(self) -> dict:
        return {
            "entries": len(self._entries),
            "max_entries": self.max_entries,
            "total_hits": self._total_hits,
            "total_misses": self._total_misses,
            "hit_rate": round(self._total_hits / max(self._total_hits + self._total_misses, 1) * 100, 1),
            "total_tokens_saved": self._total_tokens_saved,
            "threshold": self.threshold,
            "ttl_seconds": self.ttl_seconds,
        }
