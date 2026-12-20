"""Profile-Guided Optimization — use runtime data to optimize compression.

Learns from real agent behavior across many runs:
- Which content types compress well? Increase compression level.
- Which system prompts are stable? Cache them.
- Which tools produce large results? Compress aggressively.
- Which content is read but never used? Skip it.

Like PGO in compilers: real data drives optimization decisions.
"""
from __future__ import annotations
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class SourceProfile:
    """Compression profile learned from runtime data for a source."""
    source_key: str          # "tool/read_file", "system/system_prompt"
    call_count: int = 0
    avg_input_tokens: float = 0.0
    avg_output_tokens: float = 0.0
    avg_savings_pct: float = 0.0
    avg_quality: float = 1.0
    avg_latency_ms: float = 0.0
    content_stable: bool = False  # True if content rarely changes
    recommended_level: str = "O2"
    recommended_skip: bool = False  # True if content is always dead


class ProfileGuidedOptimizer:
    """Learn optimal compression settings from runtime data.

    Usage:
        pgo = ProfileGuidedOptimizer()

        # Record observations from each interception
        pgo.record("tool/read_file", input_tokens=500, output_tokens=300,
                   quality=1.0, latency_ms=2.5)

        # After many observations, get recommendations
        recs = pgo.recommend()
        # → [
        #     {"source": "tool/read_file", "action": "increase_compression",
        #      "reason": "avg savings 40% with quality 1.0 — room for more"},
        #     {"source": "system/system_prompt", "action": "cache",
        #      "reason": "content unchanged across 95% of calls"},
        #   ]
    """

    def __init__(self, min_observations: int = 5):
        self.min_observations = min_observations
        self._profiles: Dict[str, SourceProfile] = {}
        self._content_hashes: Dict[str, Counter] = defaultdict(Counter)  # source -> {hash: count}
        self._observations: Dict[str, List[dict]] = defaultdict(list)

    def record(self, source_key: str, input_tokens: int, output_tokens: int,
               quality: float = 1.0, latency_ms: float = 0.0,
               content_hash: str = "") -> None:
        """Record an observation for a source."""
        obs = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "savings_pct": round((1 - output_tokens / max(input_tokens, 1)) * 100, 1),
            "quality": quality,
            "latency_ms": latency_ms,
            "timestamp": time.time(),
        }
        self._observations[source_key].append(obs)
        if content_hash:
            self._content_hashes[source_key][content_hash] += 1

        # Update profile
        observations = self._observations[source_key]
        n = len(observations)
        profile = self._profiles.get(source_key, SourceProfile(source_key=source_key))
        profile.call_count = n
        profile.avg_input_tokens = sum(o["input_tokens"] for o in observations) / n
        profile.avg_output_tokens = sum(o["output_tokens"] for o in observations) / n
        profile.avg_savings_pct = sum(o["savings_pct"] for o in observations) / n
        profile.avg_quality = sum(o["quality"] for o in observations) / n
        profile.avg_latency_ms = sum(o["latency_ms"] for o in observations) / n

        # Check content stability
        hashes = self._content_hashes[source_key]
        if hashes:
            most_common_count = hashes.most_common(1)[0][1]
            profile.content_stable = most_common_count / max(n, 1) > 0.8

        self._profiles[source_key] = profile

    def recommend(self) -> List[dict]:
        """Get optimization recommendations based on observed data."""
        recs = []

        for key, profile in self._profiles.items():
            if profile.call_count < self.min_observations:
                continue

            # Cache stable content
            if profile.content_stable and profile.avg_input_tokens > 50:
                recs.append({
                    "source": key,
                    "action": "cache",
                    "impact": "high",
                    "reason": f"Content unchanged in {round(profile.call_count * 0.8)}/{profile.call_count} calls — cache for {round(profile.avg_input_tokens)} token savings per call",
                    "tokens_per_call": round(profile.avg_input_tokens),
                })

            # Increase compression if quality is perfect
            if profile.avg_quality >= 0.99 and profile.avg_savings_pct < 30:
                recs.append({
                    "source": key,
                    "action": "increase_compression",
                    "impact": "medium",
                    "reason": f"Quality {profile.avg_quality:.3f} with only {profile.avg_savings_pct:.0f}% savings — room for more aggressive compression",
                    "current_savings": profile.avg_savings_pct,
                })

            # Skip compression on tiny content
            if profile.avg_input_tokens < 20:
                recs.append({
                    "source": key,
                    "action": "skip_compression",
                    "impact": "low",
                    "reason": f"Avg {profile.avg_input_tokens:.0f} tokens — compression overhead exceeds benefit",
                    "tokens_per_call": round(profile.avg_input_tokens),
                })

            # Alert on quality degradation
            if profile.avg_quality < 0.9:
                recs.append({
                    "source": key,
                    "action": "reduce_compression",
                    "impact": "high",
                    "reason": f"Quality {profile.avg_quality:.3f} below threshold — reduce compression level",
                    "current_quality": profile.avg_quality,
                })

        recs.sort(key=lambda r: {"high": 0, "medium": 1, "low": 2}.get(r["impact"], 3))
        return recs

    def get_profile(self, source_key: str) -> Optional[SourceProfile]:
        return self._profiles.get(source_key)

    def get_optimal_level(self, source_key: str) -> str:
        """Get the optimal compression level for a source based on data."""
        profile = self._profiles.get(source_key)
        if not profile or profile.call_count < self.min_observations:
            return "O2"  # Default
        if profile.avg_quality < 0.9:
            return "O1"  # Quality issues — use lighter compression
        if profile.avg_quality >= 0.99 and profile.avg_savings_pct > 20:
            return "O2"  # Good savings + quality — keep current
        if profile.avg_input_tokens < 20:
            return "O0"  # Too small to compress
        return "O2"

    def stats(self) -> dict:
        profiles = list(self._profiles.values())
        return {
            "sources_profiled": len(profiles),
            "total_observations": sum(p.call_count for p in profiles),
            "stable_sources": sum(1 for p in profiles if p.content_stable),
            "avg_savings": round(sum(p.avg_savings_pct for p in profiles) / max(len(profiles), 1), 1),
            "recommendations": len(self.recommend()),
        }
