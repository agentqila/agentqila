"""Prompt cache alignment -- optimize context layout for LLM prompt caching.

Anthropic: Explicit cache_control breakpoints. Cached input = 90% cheaper.
OpenAI: Automatic prefix caching. Cached input = 50% cheaper.
Google: Context caching API. Cached input = 75% cheaper.

Strategy: Keep stable content (system prompt, tool definitions, reference docs)
at the START of context so it gets cached. Dynamic content goes after.
"""
from __future__ import annotations
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class CacheSegment:
    """A segment of context that may be cached."""
    content: str
    tokens: int
    content_hash: str
    is_stable: bool        # True if content doesn't change between calls
    cache_eligible: bool   # True if positioned correctly for caching
    hit_count: int = 0
    miss_count: int = 0

    @property
    def hit_rate(self) -> float:
        total = self.hit_count + self.miss_count
        return self.hit_count / max(total, 1)


class CacheAligner:
    """Optimize context layout for prompt cache hits.

    Usage:
        aligner = CacheAligner(provider="anthropic")

        # Register stable content (cached across calls)
        aligner.register_stable("system_prompt", system_prompt)
        aligner.register_stable("tool_defs", tool_definitions)

        # Assemble context with cache-optimized layout
        context = aligner.assemble([
            ("system", system_prompt),
            ("tool_defs", tool_defs),
            ("history", conversation_history),  # dynamic
            ("user", current_query),            # dynamic
        ])

        # Track cache performance
        stats = aligner.stats()
    """

    # Cache discount rates by provider
    CACHE_DISCOUNTS = {
        "anthropic": 0.90,  # 90% cheaper for cached input
        "openai": 0.50,     # 50% cheaper
        "google": 0.75,     # 75% cheaper
    }

    def __init__(self, provider: str = "anthropic"):
        self.provider = provider
        self.discount = self.CACHE_DISCOUNTS.get(provider, 0.50)
        self._stable_hashes: Dict[str, str] = {}  # key -> hash of stable content
        self._segments: Dict[str, CacheSegment] = {}
        self._total_cache_hits = 0
        self._total_cache_misses = 0
        self._total_tokens_cached = 0
        # Prefix-freezing state used by align(): everything except the last
        # two messages is treated as a stable prefix that providers can cache.
        self._frozen_prefix: List[dict] = []
        self.prefix_hash: str = ""
        self.cache_hit_tokens: int = 0

    def align(self, messages: List[dict], system: str = "") -> List[dict]:
        """Freeze the stable message prefix so providers can cache it.

        The last two messages are the dynamic tail; everything before them is
        the prefix. Messages are returned unchanged. Only the prefix hash and
        cache-hit token count are tracked.
        """
        if len(messages) <= 2:
            self._frozen_prefix = []
            self.prefix_hash = ""
            self.cache_hit_tokens = 0
            return messages

        prefix = messages[:-2]
        digest = hashlib.blake2b(digest_size=16)
        digest.update(system.encode())
        digest.update(json.dumps(prefix, sort_keys=True, default=str).encode())
        new_hash = digest.hexdigest()

        self._frozen_prefix = prefix
        self.prefix_hash = new_hash
        self.cache_hit_tokens = sum(
            max(1, len(str(m.get("content", ""))) // 4) for m in prefix
        )
        return messages

    def register_stable(self, key: str, content: str) -> None:
        """Register content as stable (doesn't change between calls)."""
        h = hashlib.blake2b(content.encode(), digest_size=16).hexdigest()
        tokens = max(1, len(content) // 4)
        self._stable_hashes[key] = h
        self._segments[key] = CacheSegment(
            content=content, tokens=tokens, content_hash=h,
            is_stable=True, cache_eligible=True,
        )

    def check_cache(self, key: str, content: str) -> bool:
        """Check if content matches cached version (cache hit)."""
        h = hashlib.blake2b(content.encode(), digest_size=16).hexdigest()
        if key in self._stable_hashes and self._stable_hashes[key] == h:
            if key in self._segments:
                self._segments[key].hit_count += 1
                self._total_cache_hits += 1
                self._total_tokens_cached += self._segments[key].tokens
            return True
        self._total_cache_misses += 1
        if key in self._segments:
            self._segments[key].miss_count += 1
        return False

    def assemble(self, pieces: List[tuple]) -> List[dict]:
        """Assemble context with cache-optimized layout.

        Returns list of dicts with cache_control markers for Anthropic.
        Stable content goes first (cache-eligible), dynamic content after.
        """
        stable = []
        dynamic = []

        for key, content in pieces:
            is_stable = key in self._stable_hashes
            tokens = max(1, len(content) // 4)
            entry = {
                "key": key,
                "content": content,
                "tokens": tokens,
                "is_stable": is_stable,
                "cache_hit": self.check_cache(key, content) if is_stable else False,
            }
            if is_stable:
                if self.provider == "anthropic":
                    entry["cache_control"] = {"type": "ephemeral"}
                stable.append(entry)
            else:
                dynamic.append(entry)

        # Stable first (cached), dynamic after
        return stable + dynamic

    def estimate_savings(self, total_input_tokens: int) -> dict:
        """Estimate cost savings from caching."""
        cached_tokens = sum(s.tokens for s in self._segments.values() if s.hit_rate > 0.5)
        uncached_tokens = total_input_tokens - cached_tokens
        normal_cost = total_input_tokens  # normalized
        cached_cost = uncached_tokens + cached_tokens * (1 - self.discount)
        savings = normal_cost - cached_cost

        return {
            "provider": self.provider,
            "discount_rate": self.discount,
            "cached_tokens": cached_tokens,
            "uncached_tokens": uncached_tokens,
            "cache_hit_rate": round(self._total_cache_hits / max(self._total_cache_hits + self._total_cache_misses, 1) * 100, 1),
            "token_savings_pct": round(savings / max(normal_cost, 1) * 100, 1),
            "total_cache_hits": self._total_cache_hits,
            "total_cache_misses": self._total_cache_misses,
        }

    def stats(self) -> dict:
        segments = []
        for key, seg in self._segments.items():
            segments.append({
                "key": key,
                "tokens": seg.tokens,
                "is_stable": seg.is_stable,
                "hit_rate": round(seg.hit_rate * 100, 1),
                "hits": seg.hit_count,
                "misses": seg.miss_count,
            })
        return {
            "provider": self.provider,
            "segments": segments,
            "total_cache_hits": self._total_cache_hits,
            "total_tokens_cached": self._total_tokens_cached,
            **self.estimate_savings(sum(s.tokens for s in self._segments.values())),
        }
