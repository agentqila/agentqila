"""Knowledge Cards — distill and share knowledge across agents.

When Agent A reads 15 files and learns facts, distill into compact
"knowledge cards" that Agent B can use without re-reading the files.

Like flash cards for agents — maximum knowledge, minimum tokens.
"""
from __future__ import annotations
import hashlib
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class KnowledgeCard:
    card_id: str
    topic: str
    facts: List[str]           # Key facts learned
    source_files: List[str]    # Where the knowledge came from
    source_agent: str          # Which agent created it
    token_count: int           # How many tokens in the card
    original_tokens: int       # How many tokens were in the source material
    created_at: float = field(default_factory=time.time)
    used_by: List[str] = field(default_factory=list)  # Agents that consumed this
    confidence: float = 1.0    # How confident (based on source quality)

    @property
    def compression_ratio(self) -> float:
        return self.token_count / max(self.original_tokens, 1)

    def to_prompt(self) -> str:
        """Convert card to a prompt-injectable string."""
        lines = [f"[Knowledge: {self.topic}]"]
        for fact in self.facts:
            lines.append(f"- {fact}")
        lines.append(f"[Source: {', '.join(self.source_files[:3])}]")
        return "\n".join(lines)


class KnowledgeStore:
    """Store and retrieve knowledge cards across agents.

    Usage:
        store = KnowledgeStore()

        # Agent A learns things
        card = store.create_card(
            topic="Authentication Architecture",
            facts=[
                "Uses OAuth2 with JWT tokens",
                "Token expiry: 24 hours",
                "DB config via environment variables",
                "No hardcoded credentials found",
            ],
            source_files=["auth.py", "config.py", "middleware.py"],
            source_agent="security-auditor",
            original_tokens=15000,
        )
        # Card: 50 tokens instead of 15000

        # Agent B needs the same knowledge
        cards = store.query("authentication")
        context = store.to_context(cards)
        # → 50 tokens of distilled knowledge instead of reading 3 files
    """

    def __init__(self):
        self._cards: Dict[str, KnowledgeCard] = {}
        self._topic_index: Dict[str, List[str]] = {}  # topic_word -> [card_ids]

    def create_card(self, topic: str, facts: List[str],
                    source_files: List[str] = None,
                    source_agent: str = "",
                    original_tokens: int = 0,
                    confidence: float = 1.0) -> KnowledgeCard:
        """Create a new knowledge card."""
        card_text = f"{topic}\n" + "\n".join(facts)
        token_count = max(1, len(card_text) // 4)
        card_id = hashlib.blake2b(f"{topic}:{source_agent}".encode(), digest_size=8).hexdigest()

        card = KnowledgeCard(
            card_id=card_id, topic=topic, facts=facts,
            source_files=source_files or [], source_agent=source_agent,
            token_count=token_count, original_tokens=original_tokens or token_count * 10,
            confidence=confidence,
        )
        self._cards[card_id] = card

        # Index by topic words
        for word in topic.lower().split():
            if len(word) > 3:
                if word not in self._topic_index:
                    self._topic_index[word] = []
                self._topic_index[word].append(card_id)

        return card

    def query(self, query: str, agent_id: str = "", top_n: int = 5) -> List[KnowledgeCard]:
        """Find relevant knowledge cards."""
        query_words = set(w.lower() for w in query.split() if len(w) > 3)
        scores: Dict[str, float] = {}

        for word in query_words:
            for card_id in self._topic_index.get(word, []):
                scores[card_id] = scores.get(card_id, 0) + 1

        # Sort by relevance score
        ranked = sorted(scores.items(), key=lambda x: -x[1])[:top_n]
        cards = []
        for card_id, _ in ranked:
            card = self._cards.get(card_id)
            if card:
                if agent_id:
                    card.used_by.append(agent_id)
                cards.append(card)

        return cards

    def to_context(self, cards: List[KnowledgeCard], max_tokens: int = 2000) -> str:
        """Convert cards to injectable context string."""
        parts = []
        tokens_used = 0
        for card in cards:
            if tokens_used + card.token_count > max_tokens:
                break
            parts.append(card.to_prompt())
            tokens_used += card.token_count
        return "\n\n".join(parts) if parts else "[No relevant knowledge found]"

    def get_card(self, card_id: str) -> Optional[KnowledgeCard]:
        return self._cards.get(card_id)

    def list_cards(self) -> List[dict]:
        return [
            {"card_id": c.card_id, "topic": c.topic, "facts": len(c.facts),
             "tokens": c.token_count, "original": c.original_tokens,
             "ratio": round(c.compression_ratio, 3),
             "source_agent": c.source_agent, "used_by": len(c.used_by)}
            for c in self._cards.values()
        ]

    def stats(self) -> dict:
        cards = list(self._cards.values())
        total_card_tokens = sum(c.token_count for c in cards)
        total_original = sum(c.original_tokens for c in cards)
        return {
            "total_cards": len(cards),
            "total_card_tokens": total_card_tokens,
            "total_original_tokens": total_original,
            "compression_ratio": round(total_card_tokens / max(total_original, 1), 3),
            "tokens_saved": total_original - total_card_tokens,
            "savings_pct": round((1 - total_card_tokens / max(total_original, 1)) * 100, 1),
            "unique_topics": len(self._topic_index),
            "total_uses": sum(len(c.used_by) for c in cards),
        }
