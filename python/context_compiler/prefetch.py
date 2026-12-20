"""Predictive Prefetching — pre-compress content the agent will likely need.

Learns from agent behavior patterns:
- "This agent reads interceptor.py in 80% of runs → pre-cache it"
- "After reading file A, agent usually reads file B → prefetch B"

Eliminates compression latency for predictable content.
"""
from __future__ import annotations
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


@dataclass
class PrefetchEntry:
    key: str
    compressed: str
    tokens: int
    hit_count: int = 0
    created_at: float = field(default_factory=time.time)


class PredictivePrefetcher:
    """Learn access patterns and pre-compress likely-needed content.

    Usage:
        pf = PredictivePrefetcher()

        # Record what the agent accesses each run
        pf.record_access("run-1", "interceptor.py")
        pf.record_access("run-1", "wrapper.py")
        pf.record_access("run-2", "interceptor.py")
        pf.record_access("run-2", "memory.py")
        pf.record_access("run-3", "interceptor.py")

        # Get predictions for next run
        predictions = pf.predict_next()
        # → ["interceptor.py" (100%), "wrapper.py" (33%), "memory.py" (33%)]

        # Pre-compress predicted content
        pf.prefetch("interceptor.py", compressed_content, tokens=500)

        # Check cache before compressing
        cached = pf.get_cached("interceptor.py")
        if cached: use cached  # Skip compression entirely
    """

    def __init__(self, min_frequency: float = 0.3, max_cache: int = 100):
        self.min_frequency = min_frequency
        self.max_cache = max_cache
        self._access_history: Dict[str, List[str]] = defaultdict(list)  # run_id -> [keys]
        self._frequency: Counter = Counter()
        self._sequences: Dict[str, Counter] = defaultdict(Counter)  # key -> {next_key: count}
        self._cache: Dict[str, PrefetchEntry] = {}
        self._total_runs = 0
        self._cache_hits = 0
        self._cache_misses = 0

    def record_access(self, run_id: str, key: str) -> None:
        """Record that a key was accessed in a run."""
        history = self._access_history[run_id]
        if key not in history:
            self._frequency[key] += 1
        # Record sequence (what comes after what)
        if history:
            prev = history[-1]
            self._sequences[prev][key] += 1
        history.append(key)

        if run_id not in self._access_history:
            self._total_runs += 1

    def end_run(self, run_id: str) -> None:
        """Mark a run as complete — updates total run count."""
        self._total_runs = len(self._access_history)

    def predict_next(self, current_key: str = "", top_n: int = 5) -> List[dict]:
        """Predict what the agent will need next."""
        predictions = []

        if current_key and current_key in self._sequences:
            # Sequence-based prediction
            total = sum(self._sequences[current_key].values())
            for next_key, count in self._sequences[current_key].most_common(top_n):
                prob = count / max(total, 1)
                if prob >= self.min_frequency:
                    predictions.append({
                        "key": next_key,
                        "probability": round(prob, 2),
                        "method": "sequence",
                        "cached": next_key in self._cache,
                    })

        # Frequency-based prediction (fallback)
        if not predictions:
            for key, count in self._frequency.most_common(top_n):
                prob = count / max(self._total_runs, 1)
                if prob >= self.min_frequency:
                    predictions.append({
                        "key": key,
                        "probability": round(prob, 2),
                        "method": "frequency",
                        "cached": key in self._cache,
                    })

        return predictions

    def prefetch(self, key: str, compressed: str, tokens: int) -> None:
        """Store pre-compressed content in cache."""
        if len(self._cache) >= self.max_cache:
            # Evict least-hit entry
            least = min(self._cache, key=lambda k: self._cache[k].hit_count)
            del self._cache[least]
        self._cache[key] = PrefetchEntry(key=key, compressed=compressed, tokens=tokens)

    def get_cached(self, key: str) -> Optional[str]:
        """Get pre-compressed content if cached."""
        entry = self._cache.get(key)
        if entry:
            entry.hit_count += 1
            self._cache_hits += 1
            return entry.compressed
        self._cache_misses += 1
        return None

    def stats(self) -> dict:
        return {
            "total_runs": self._total_runs,
            "unique_keys": len(self._frequency),
            "cached_entries": len(self._cache),
            "cache_hits": self._cache_hits,
            "cache_misses": self._cache_misses,
            "hit_rate": round(self._cache_hits / max(self._cache_hits + self._cache_misses, 1) * 100, 1),
            "top_accessed": [{"key": k, "count": v, "pct": round(v / max(self._total_runs, 1) * 100)}
                           for k, v in self._frequency.most_common(5)],
        }
