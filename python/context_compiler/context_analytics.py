"""Context Analytics — analyze, score, and optimize LLM context composition.

Patent-pending features:
1. Attention-optimized context layout (sandwich placement)
2. Context Efficiency Score (CES)
3. Semantic coverage gap detection
4. Position-weighted relevance scoring
5. Dead token prediction
6. Information density mapping
7. Temporal relevance decay
8. Context ROI calculation
"""
from __future__ import annotations
import math
import re
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ContentPiece:
    """A piece of content in the context window."""
    id: str
    text: str
    source_type: str       # "system", "tool", "history", "rag", "llm_call"
    source_name: str
    tokens: int
    relevance: float = 0.0  # 0-1, set by relevance scorer
    age_turns: int = 0       # how many turns ago
    position: int = 0        # current position in context
    is_compressed: bool = False


@dataclass
class AttentionProfile:
    """Predicted attention distribution across context positions."""
    weights: list[float]     # attention weight per position (0-1)
    hot_zones: list[tuple[int, int]]   # (start, end) ranges with high attention
    cold_zone: tuple[int, int]         # the "lost in the middle" range


@dataclass
class CoverageGap:
    """A semantic facet of the query not covered by context."""
    facet: str
    importance: float        # 0-1
    suggestion: str          # "Search for X" or "Add RAG chunk about Y"


@dataclass
class ContextAnalysis:
    """Complete context analytics result."""
    # Composition
    total_tokens: int = 0
    window_size: int = 128_000
    utilization_pct: float = 0.0
    by_source: dict = field(default_factory=dict)  # source_type -> {tokens, pct, count}

    # Scores
    efficiency_score: float = 0.0    # CES: 0-100
    attention_alignment: float = 0.0  # 0-1, how well placement matches attention curve
    redundancy_index: float = 0.0     # 0-1, fraction of redundant tokens
    avg_density: float = 0.0          # avg information density
    drift_score: float = 0.0          # 0-1, how far context has drifted from query

    # Coverage
    coverage_pct: float = 0.0
    gaps: list = field(default_factory=list)  # CoverageGap list

    # Dead tokens
    dead_token_count: int = 0
    dead_token_pct: float = 0.0

    # ROI
    cost_per_useful_token: float = 0.0
    potential_savings: int = 0         # tokens that could be removed
    potential_savings_pct: float = 0.0

    # Recommendations
    recommendations: list = field(default_factory=list)

    # Optimal layout
    optimal_order: list = field(default_factory=list)  # piece IDs in optimal order


class ContextComposer:
    """Analyzes and optimizes LLM context composition."""

    def __init__(self, window_size: int = 128_000, cost_per_1k_tokens: float = 0.003):
        self.window_size = window_size
        self.cost_per_1k = cost_per_1k_tokens

    # ── Attention Curve Model ────────────────────────────────────────

    def attention_curve(self, n_positions: int) -> list[float]:
        """Generate U-shaped attention weights for n positions.

        Based on "Lost in the Middle" research: LLMs attend most to
        the beginning and end, least to the middle.
        """
        if n_positions <= 0:
            return []
        if n_positions == 1:
            return [1.0]
        if n_positions == 2:
            return [1.0, 1.0]

        weights = []
        mid = n_positions / 2.0
        for i in range(n_positions):
            # U-shaped: high at edges, low in middle
            dist_from_edge = min(i, n_positions - 1 - i)
            dist_from_mid = abs(i - mid) / mid
            # Attention = base (0.3) + edge bonus (0.7 * distance from middle)
            w = 0.3 + 0.7 * dist_from_mid
            weights.append(round(min(1.0, w), 3))

        return weights

    def attention_profile(self, n_positions: int) -> AttentionProfile:
        """Compute full attention profile with hot/cold zones."""
        weights = self.attention_curve(n_positions)

        # Hot zones: first 20% and last 20%
        edge = max(1, n_positions // 5)
        hot_zones = [(0, edge), (n_positions - edge, n_positions)]

        # Cold zone: middle 40%
        cold_start = max(1, int(n_positions * 0.3))
        cold_end = min(n_positions - 1, int(n_positions * 0.7))
        cold_zone = (cold_start, cold_end)

        return AttentionProfile(weights=weights, hot_zones=hot_zones, cold_zone=cold_zone)

    # ── Relevance Scoring ────────────────────────────────────────────

    def score_relevance(self, piece: ContentPiece, query: str) -> float:
        """Score content relevance to query using BM25-like TF matching."""
        if not query or not piece.text:
            return 0.0

        query_terms = set(query.lower().split())
        text_lower = piece.text.lower()
        text_words = text_lower.split()

        if not query_terms or not text_words:
            return 0.0

        # Term frequency
        matches = sum(1 for w in text_words if w in query_terms)
        tf = matches / len(text_words)

        # Coverage: how many query terms appear
        covered = sum(1 for t in query_terms if t in text_lower)
        coverage = covered / len(query_terms)

        # Source type boost
        source_boost = {
            "tool": 1.2,
            "rag": 1.1,
            "llm_call": 0.8,
            "system": 0.5,
            "history": 0.6,
        }.get(piece.source_type, 1.0)

        # Age penalty
        age_penalty = 1.0 / (1.0 + piece.age_turns * 0.15)

        relevance = min(1.0, (tf * 0.4 + coverage * 0.6) * source_boost * age_penalty)
        return round(relevance, 3)

    # ── Information Density ──────────────────────────────────────────

    def info_density(self, text: str) -> float:
        """Estimate information density: useful facts per token."""
        if not text:
            return 0.0

        words = text.split()
        if not words:
            return 0.0

        # Count information-bearing tokens
        # Numbers, proper nouns (capitalized), technical terms, URLs
        info_tokens = 0
        for w in words:
            if re.match(r'\d', w):  # numbers
                info_tokens += 1
            elif w[0].isupper() and len(w) > 1:  # proper nouns
                info_tokens += 0.8
            elif len(w) > 8:  # long words tend to be technical
                info_tokens += 0.6
            elif re.match(r'https?://', w):  # URLs
                info_tokens += 1
            else:
                info_tokens += 0.2  # common words

        density = info_tokens / len(words)
        return round(min(1.0, density), 3)

    # ── Redundancy Detection ─────────────────────────────────────────

    def detect_redundancy(self, pieces: list[ContentPiece]) -> float:
        """Detect redundant content across pieces using word overlap."""
        if len(pieces) < 2:
            return 0.0

        word_sets = []
        for p in pieces:
            words = set(p.text.lower().split()[:200])  # cap for performance
            word_sets.append(words)

        total_overlap = 0
        total_comparisons = 0

        for i in range(len(word_sets)):
            for j in range(i + 1, len(word_sets)):
                if not word_sets[i] or not word_sets[j]:
                    continue
                intersection = len(word_sets[i] & word_sets[j])
                union = len(word_sets[i] | word_sets[j])
                if union > 0:
                    jaccard = intersection / union
                    total_overlap += jaccard
                    total_comparisons += 1

        if total_comparisons == 0:
            return 0.0

        return round(total_overlap / total_comparisons, 3)

    # ── Coverage Analysis ────────────────────────────────────────────

    def analyze_coverage(self, pieces: list[ContentPiece], query: str) -> tuple[float, list[CoverageGap]]:
        """Analyze how well context covers the query intent."""
        if not query:
            return 1.0, []

        # Extract query facets (key phrases / noun chunks)
        query_terms = [w for w in query.lower().split() if len(w) > 3]
        if not query_terms:
            return 1.0, []

        all_text = " ".join(p.text.lower() for p in pieces)

        covered = []
        gaps = []
        for term in query_terms:
            if term in all_text:
                covered.append(term)
            else:
                gaps.append(CoverageGap(
                    facet=term,
                    importance=0.7,
                    suggestion=f"Search for '{term}' to improve coverage",
                ))

        coverage = len(covered) / len(query_terms) if query_terms else 1.0
        return round(coverage, 3), gaps

    # ── Sandwich Placement (Optimal Layout) ──────────────────────────

    def optimal_layout(self, pieces: list[ContentPiece], query: str = "") -> list[ContentPiece]:
        """Reorder content using sandwich placement for optimal attention.

        Places highest-relevance content at start and end (high attention),
        lowest-relevance content in the middle (low attention zone).
        Based on "Lost in the Middle" research.
        """
        if len(pieces) <= 2:
            return pieces

        # Score relevance if query provided
        if query:
            for p in pieces:
                p.relevance = self.score_relevance(p, query)

        # Separate system prompt (always first) from rest
        system = [p for p in pieces if p.source_type == "system"]
        rest = [p for p in pieces if p.source_type != "system"]

        # Sort rest by relevance descending
        rest.sort(key=lambda p: p.relevance, reverse=True)

        # Sandwich placement: alternate start and end
        result = list(system)  # system always first
        left = []
        right = []

        for i, piece in enumerate(rest):
            if i % 2 == 0:
                left.append(piece)    # high relevance -> start
            else:
                right.append(piece)   # second highest -> end

        right.reverse()  # so highest of right group is at the very end
        result = result + left + right

        # Update positions
        for i, p in enumerate(result):
            p.position = i

        return result

    # ── Dead Token Detection ─────────────────────────────────────────

    def detect_dead_tokens(self, pieces: list[ContentPiece], query: str = "") -> int:
        """Estimate tokens predicted to receive negligible attention."""
        if not pieces:
            return 0

        profile = self.attention_profile(len(pieces))
        dead = 0

        for i, piece in enumerate(pieces):
            if i < len(profile.weights):
                attention = profile.weights[i]
                relevance = piece.relevance if piece.relevance > 0 else self.score_relevance(piece, query) if query else 0.5

                # Token is "dead" if low attention AND low relevance
                if attention < 0.4 and relevance < 0.3:
                    dead += piece.tokens

        return dead

    # ── Temporal Decay ───────────────────────────────────────────────

    def temporal_decay(self, age_turns: int) -> float:
        """Model how relevance decays with conversation age."""
        # Exponential decay: half-life of 4 turns
        return round(math.exp(-0.17 * age_turns), 3)

    # ── Full Analysis ────────────────────────────────────────────────

    def analyze(self, pieces: list[ContentPiece], query: str = "") -> ContextAnalysis:
        """Run complete context analytics on a set of content pieces."""
        analysis = ContextAnalysis(window_size=self.window_size)

        if not pieces:
            return analysis

        # Score relevance
        for p in pieces:
            if query:
                p.relevance = self.score_relevance(p, query)

        # Composition
        analysis.total_tokens = sum(p.tokens for p in pieces)
        analysis.utilization_pct = round(analysis.total_tokens / max(self.window_size, 1) * 100, 1)

        by_source = {}
        for p in pieces:
            src = p.source_type
            if src not in by_source:
                by_source[src] = {"tokens": 0, "count": 0, "avg_relevance": 0}
            by_source[src]["tokens"] += p.tokens
            by_source[src]["count"] += 1

        for src, data in by_source.items():
            data["pct"] = round(data["tokens"] / max(analysis.total_tokens, 1) * 100, 1)
            src_pieces = [p for p in pieces if p.source_type == src]
            data["avg_relevance"] = round(sum(p.relevance for p in src_pieces) / max(len(src_pieces), 1), 3)
        analysis.by_source = by_source

        # Attention alignment
        profile = self.attention_profile(len(pieces))
        alignment_sum = 0
        for i, p in enumerate(pieces):
            if i < len(profile.weights):
                # High relevance at high attention = good alignment
                alignment_sum += p.relevance * profile.weights[i]
        max_alignment = sum(sorted([p.relevance for p in pieces], reverse=True)[:len(pieces)]
                          [i] * w for i, w in enumerate(sorted(profile.weights, reverse=True)))
        analysis.attention_alignment = round(alignment_sum / max(max_alignment, 0.001), 3)

        # Redundancy
        analysis.redundancy_index = self.detect_redundancy(pieces)

        # Density
        densities = [self.info_density(p.text) for p in pieces]
        analysis.avg_density = round(sum(densities) / max(len(densities), 1), 3)

        # Coverage
        analysis.coverage_pct, analysis.gaps = self.analyze_coverage(pieces, query)

        # Dead tokens
        analysis.dead_token_count = self.detect_dead_tokens(pieces, query)
        analysis.dead_token_pct = round(analysis.dead_token_count / max(analysis.total_tokens, 1) * 100, 1)

        # Drift score (simple: fraction of pieces with <0.2 relevance)
        low_rel = sum(1 for p in pieces if p.relevance < 0.2)
        analysis.drift_score = round(low_rel / max(len(pieces), 1), 3)

        # ROI
        total_cost = (analysis.total_tokens / 1000) * self.cost_per_1k
        useful_tokens = analysis.total_tokens - analysis.dead_token_count
        analysis.cost_per_useful_token = round(total_cost / max(useful_tokens, 1) * 1000, 6)

        # Potential savings
        analysis.potential_savings = analysis.dead_token_count + int(analysis.total_tokens * analysis.redundancy_index * 0.5)
        analysis.potential_savings_pct = round(analysis.potential_savings / max(analysis.total_tokens, 1) * 100, 1)

        # CES = weighted composite
        analysis.efficiency_score = round(min(100, max(0,
            analysis.coverage_pct * 30 +
            (1 - analysis.redundancy_index) * 20 +
            analysis.attention_alignment * 20 +
            analysis.avg_density * 15 +
            (1 - analysis.drift_score) * 15
        )), 1)

        # Optimal order
        optimal = self.optimal_layout(list(pieces), query)
        analysis.optimal_order = [p.id for p in optimal]

        # Recommendations
        recs = []
        if analysis.dead_token_pct > 10:
            recs.append(f"Remove {analysis.dead_token_count:,} dead tokens ({analysis.dead_token_pct}% of context)")
        if analysis.redundancy_index > 0.3:
            recs.append(f"Deduplicate: {analysis.redundancy_index*100:.0f}% redundancy detected across sources")
        if analysis.coverage_pct < 0.7:
            missing = [g.facet for g in analysis.gaps[:3]]
            recs.append(f"Coverage gap: search for {', '.join(missing)}")
        if analysis.attention_alignment < 0.5:
            recs.append("Reorder context: high-relevance content is in the middle (low attention zone)")
        if analysis.drift_score > 0.5:
            recs.append(f"Context drift: {analysis.drift_score*100:.0f}% of content is off-topic")
        if analysis.utilization_pct > 80:
            recs.append(f"Context pressure: {analysis.utilization_pct}% full — compress or remove old history")
        if not recs:
            recs.append("Context is well-optimized")
        analysis.recommendations = recs

        return analysis

    # ── Compose Optimal Context ──────────────────────────────────────

    def compose(self, pieces: list[ContentPiece], query: str = "", budget: int = 0) -> list[ContentPiece]:
        """Compose optimal context: score, reorder, trim to budget.

        This is the main entry point — takes raw content pieces and returns
        an attention-optimized, budget-aware context layout.
        """
        if not pieces:
            return []

        # Score relevance
        for p in pieces:
            p.relevance = self.score_relevance(p, query)

        # Remove dead tokens (pieces with 0 relevance and high age)
        alive = [p for p in pieces if p.relevance > 0.05 or p.source_type == "system" or p.age_turns <= 1]

        # Reorder using sandwich placement
        optimized = self.optimal_layout(alive, query)

        # Trim to budget if specified
        if budget > 0:
            result = []
            total = 0
            for p in optimized:
                if total + p.tokens <= budget:
                    result.append(p)
                    total += p.tokens
                elif p.source_type == "system":
                    result.insert(0, p)  # always keep system prompt
                    total += p.tokens
            return result

        return optimized
