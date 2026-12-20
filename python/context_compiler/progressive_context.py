"""Progressive Context Loading — lazy-load context like streaming video.

Instead of stuffing 60K tokens into one call, send a compressed summary
first. If the LLM needs details, it requests specific content.

Like I-frames and P-frames in video:
- I-frame: full summary of all content (2K tokens)
- P-frame: detailed content for specific items (on demand)

Result: LLM sees only what it needs, not everything.
"""
from __future__ import annotations
import hashlib
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class ContentCard:
    """A compressed summary of a content piece with full content available on demand."""
    card_id: str
    source_type: str
    source_name: str
    summary: str           # 1-2 line summary
    summary_tokens: int
    full_content: str      # Original full content
    full_tokens: int
    keywords: List[str] = field(default_factory=list)

    @property
    def compression_ratio(self) -> float:
        return self.summary_tokens / max(self.full_tokens, 1)


class ProgressiveContextManager:
    """Manage progressive context loading for LLM calls.

    Usage:
        pcm = ProgressiveContextManager()

        # Register content (files, docs, RAG chunks)
        pcm.add("interceptor.py", content, source_type="tool",
                summary="Core interception layer with _process_result. 1300 lines. Uses Rust process().")
        pcm.add("wrapper.py", content2, source_type="tool",
                summary="LLM client wrapper. Patches OpenAI/Anthropic. 800 lines.")

        # Get summary context (small — send to LLM first)
        summary = pcm.get_summary_context()
        # → "Available files: interceptor.py (core interception, 1300 lines),
        #    wrapper.py (client wrapper, 800 lines), ..."

        # LLM responds: "I need to see interceptor.py"
        detail = pcm.get_detail("interceptor.py")
        # → Full file content

        # Stats
        print(pcm.savings())
        # → "Served 2K summary instead of 60K full. Detail requested for 1/10 files."
    """

    def __init__(self, summary_budget: int = 2000):
        self.summary_budget = summary_budget
        self._cards: Dict[str, ContentCard] = {}
        self._detail_requests: List[str] = []
        self._total_full_tokens = 0
        self._total_summary_tokens = 0

    def add(self, name: str, full_content: str, source_type: str = "tool",
            summary: str = "", keywords: List[str] = None) -> ContentCard:
        """Add content with optional summary. Auto-generates summary if not provided."""
        full_tokens = max(1, len(full_content) // 4)

        if not summary:
            summary = self._auto_summarize(name, full_content)

        summary_tokens = max(1, len(summary) // 4)
        card_id = hashlib.blake2b(name.encode(), digest_size=8).hexdigest()

        card = ContentCard(
            card_id=card_id, source_type=source_type, source_name=name,
            summary=summary, summary_tokens=summary_tokens,
            full_content=full_content, full_tokens=full_tokens,
            keywords=keywords or [],
        )
        self._cards[name] = card
        self._total_full_tokens += full_tokens
        self._total_summary_tokens += summary_tokens
        return card

    def get_summary_context(self) -> str:
        """Get compact summary of all registered content — send this to LLM first."""
        lines = ["Available content (request details by name if needed):"]
        for name, card in self._cards.items():
            lines.append(f"- {name}: {card.summary} [{card.full_tokens} tokens available]")
        return "\n".join(lines)

    def get_detail(self, name: str) -> str:
        """Get full content for a specific item — send only when LLM asks for it."""
        card = self._cards.get(name)
        if not card:
            # Fuzzy match
            for k, v in self._cards.items():
                if name.lower() in k.lower():
                    card = v
                    break
        if not card:
            return f"[Content not found: {name}]"
        self._detail_requests.append(name)
        return card.full_content

    def get_detail_multiple(self, names: List[str]) -> str:
        """Get full content for multiple items."""
        results = []
        for name in names:
            content = self.get_detail(name)
            results.append(f"=== {name} ===\n{content}")
        return "\n\n".join(results)

    def _auto_summarize(self, name: str, content: str) -> str:
        """Generate a brief summary from content."""
        lines = content.strip().splitlines()
        # Take first docstring or comment
        summary_parts = []
        for line in lines[:10]:
            stripped = line.strip()
            if stripped.startswith('"""') or stripped.startswith("'''"):
                doc = stripped.strip('"\'').strip()
                if doc:
                    summary_parts.append(doc)
                    break
            elif stripped.startswith('#'):
                summary_parts.append(stripped.lstrip('#').strip())
                break

        if not summary_parts:
            summary_parts.append(f"{len(lines)} lines")

        # Count key structures
        classes = sum(1 for l in lines if l.strip().startswith('class '))
        functions = sum(1 for l in lines if l.strip().startswith('def '))
        if classes or functions:
            summary_parts.append(f"{classes} classes, {functions} functions")

        return f"{name}: {'. '.join(summary_parts)}"

    def savings(self) -> dict:
        """Calculate savings from progressive loading."""
        detail_tokens = sum(
            self._cards[name].full_tokens
            for name in self._detail_requests
            if name in self._cards
        )
        actual_tokens = self._total_summary_tokens + detail_tokens
        avoided = self._total_full_tokens - actual_tokens

        return {
            "total_content_tokens": self._total_full_tokens,
            "summary_tokens": self._total_summary_tokens,
            "detail_requests": len(self._detail_requests),
            "detail_tokens": detail_tokens,
            "actual_tokens_sent": actual_tokens,
            "tokens_avoided": max(0, avoided),
            "savings_pct": round(max(0, avoided) / max(self._total_full_tokens, 1) * 100, 1),
            "content_items": len(self._cards),
            "items_fully_loaded": len(set(self._detail_requests)),
        }
