"""Attention-weighted compression — compress more aggressively where LLMs pay least attention.

Based on the "Lost in the Middle" research: LLMs attend most to the START and END
of context, with a U-shaped attention curve. Content in positions 30-70% gets
significantly less attention.

Strategy:
- Positions 0-20% (start): light compression, high fidelity
- Positions 20-40%: moderate compression
- Positions 40-60% (middle): aggressive compression (the "cold zone")
- Positions 60-80%: moderate compression
- Positions 80-100% (end): light compression, high fidelity

This optimizes the information-per-attention-unit across the entire context window.
"""
from __future__ import annotations
import math
from dataclasses import dataclass
from typing import List, Optional, Tuple


@dataclass
class AttentionZone:
    """A zone in the context window with its compression settings."""
    name: str
    start_pct: float
    end_pct: float
    compression_level: str  # O0, O1, O2, O3
    shorthand_level: str    # none, light, moderate, aggressive
    attention_weight: float  # 0-1, how much attention this zone gets
    description: str


# Default attention zones based on "Lost in the Middle" research
DEFAULT_ZONES = [
    AttentionZone("primacy", 0.0, 0.15, "O0", "light", 0.95, "High attention — system prompt, key instructions"),
    AttentionZone("early", 0.15, 0.30, "O1", "moderate", 0.75, "Good attention — recent important context"),
    AttentionZone("mid_early", 0.30, 0.45, "O2", "aggressive", 0.45, "Declining attention — compress more"),
    AttentionZone("cold_zone", 0.45, 0.65, "O2", "aggressive", 0.25, "Lowest attention — maximum compression"),
    AttentionZone("mid_late", 0.65, 0.80, "O1", "moderate", 0.55, "Attention recovering — moderate compression"),
    AttentionZone("recency", 0.80, 1.0, "O0", "light", 0.90, "High attention — recent turns, current query"),
]


def attention_curve(position_pct: float) -> float:
    """U-shaped attention weight for a given position in context (0-1).

    Based on empirical findings from "Lost in the Middle" (Liu et al., 2023).
    Returns attention weight 0-1 where 1 = full attention.
    """
    # U-shaped curve: high at edges, low in middle
    # Using cosine: cos(pi * x) maps [0,1] -> [1, -1, 1]
    # We shift and scale to get a U-shape between ~0.2 and ~1.0
    cos_val = math.cos(math.pi * position_pct)
    # Map from [-1, 1] to [0.2, 1.0]
    weight = 0.6 + 0.4 * abs(cos_val)
    # Extra boost for very start (primacy) and very end (recency)
    if position_pct < 0.05:
        weight = min(1.0, weight + 0.15)
    if position_pct > 0.95:
        weight = min(1.0, weight + 0.15)
    return round(weight, 3)


def get_zone(position_pct: float, zones: List[AttentionZone] = None) -> AttentionZone:
    """Get the attention zone for a given position in context."""
    zones = zones or DEFAULT_ZONES
    for zone in zones:
        if zone.start_pct <= position_pct < zone.end_pct:
            return zone
    return zones[-1]  # Default to last zone


class AttentionCompressor:
    """Apply position-aware compression based on attention curve.

    Usage:
        ac = AttentionCompressor(window_size=128000)

        # Compress content with position awareness
        result = ac.compress_at_position(text, position_tokens=50000)
        # Returns: {"text": compressed, "level": "O2", "zone": "cold_zone", ...}

        # Analyze full context for optimal compression
        plan = ac.plan_compression(pieces)
        # Returns compression plan for each piece based on position
    """

    def __init__(self, window_size: int = 128000, zones: List[AttentionZone] = None):
        self.window_size = window_size
        self.zones = zones or list(DEFAULT_ZONES)
        self._rust_available = False
        try:
            from context_compiler._core import dict_compress, shorthand_compress
            self._dict_compress = dict_compress
            self._shorthand_compress = shorthand_compress
            self._rust_available = True
        except ImportError:
            pass

    def compress_at_position(self, text: str, position_tokens: int) -> dict:
        """Compress text based on its position in the context window."""
        position_pct = position_tokens / max(self.window_size, 1)
        zone = get_zone(position_pct, self.zones)
        weight = attention_curve(position_pct)

        input_tokens = max(1, len(text) // 4)
        compressed = text

        # Apply compression based on zone settings
        if self._rust_available:
            if zone.compression_level in ("O1", "O2", "O3"):
                compressed = self._dict_compress(compressed)
            if zone.shorthand_level == "moderate":
                compressed = self._shorthand_compress(compressed)
            elif zone.shorthand_level == "aggressive":
                compressed = self._shorthand_compress(compressed)
            # For light shorthand, skip (keep full words for clarity)

        output_tokens = max(1, len(compressed) // 4)

        return {
            "text": compressed,
            "zone": zone.name,
            "level": zone.compression_level,
            "shorthand": zone.shorthand_level,
            "attention_weight": weight,
            "position_pct": round(position_pct * 100, 1),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "savings_pct": round((1 - output_tokens / max(input_tokens, 1)) * 100, 1),
        }

    def plan_compression(self, pieces: List[dict]) -> List[dict]:
        """Plan compression for a list of content pieces.

        Each piece: {"text": str, "tokens": int, "source_type": str}
        Returns: list with compression recommendations per piece.
        """
        cumulative = 0
        plan = []

        for piece in pieces:
            tokens = piece.get("tokens", max(1, len(piece.get("text", "")) // 4))
            position_pct = cumulative / max(self.window_size, 1)
            zone = get_zone(position_pct, self.zones)
            weight = attention_curve(position_pct)

            # Source type adjustments
            source = piece.get("source_type", "")
            if source == "system":
                # Never aggressively compress system prompt
                effective_level = "O0"
                effective_shorthand = "none"
            elif source == "user":
                # Light compression for user messages
                effective_level = min(zone.compression_level, "O1")
                effective_shorthand = "light"
            else:
                effective_level = zone.compression_level
                effective_shorthand = zone.shorthand_level

            plan.append({
                "source_type": source,
                "source_name": piece.get("source_name", ""),
                "tokens": tokens,
                "position_pct": round(position_pct * 100, 1),
                "zone": zone.name,
                "attention_weight": weight,
                "recommended_level": effective_level,
                "recommended_shorthand": effective_shorthand,
                "description": zone.description,
            })

            cumulative += tokens

        return plan

    def optimize_layout(self, pieces: List[dict]) -> List[dict]:
        """Reorder content pieces for optimal attention placement.

        Sandwich layout: high-relevance at start+end, low-relevance in middle.
        """
        scored = []
        for piece in pieces:
            relevance = piece.get("relevance", 0.5)
            source = piece.get("source_type", "")
            # Boost system/user
            if source == "system":
                relevance = max(relevance, 1.0)
            elif source == "user":
                relevance = max(relevance, 0.9)
            scored.append((relevance, piece))

        # Sort by relevance
        scored.sort(key=lambda x: -x[0])

        # Sandwich: high at start, high at end, low in middle
        n = len(scored)
        if n <= 2:
            return [p for _, p in scored]

        start = []
        end = []
        middle = []
        for i, (rel, piece) in enumerate(scored):
            if i < n // 3:
                start.append(piece)
            elif i < 2 * n // 3:
                middle.append(piece)
            else:
                end.append(piece)

        return start + middle + list(reversed(end))

    def attention_map(self, total_tokens: int, step: int = 1000) -> List[dict]:
        """Generate attention weight map for visualization."""
        points = []
        for pos in range(0, total_tokens, step):
            pct = pos / max(total_tokens, 1)
            zone = get_zone(pct, self.zones)
            points.append({
                "position": pos,
                "position_pct": round(pct * 100, 1),
                "attention_weight": attention_curve(pct),
                "zone": zone.name,
                "level": zone.compression_level,
            })
        return points

    def stats(self) -> dict:
        return {
            "window_size": self.window_size,
            "zones": [
                {"name": z.name, "range": f"{z.start_pct*100:.0f}-{z.end_pct*100:.0f}%",
                 "level": z.compression_level, "attention": z.attention_weight}
                for z in self.zones
            ],
            "rust_available": self._rust_available,
        }
