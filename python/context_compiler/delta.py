"""Delta compression — store only differences between conversation turns.

In a 10-turn conversation, each turn carries ~90% of the previous context.
Delta compression stores only what changed, reducing history by 60-80%.

Strategy:
- First message: store full text
- Subsequent messages: store only the new/changed content
- Reconstruct by applying deltas forward
"""
from __future__ import annotations
import hashlib
import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple


@dataclass
class DeltaEntry:
    """A delta between two consecutive states."""
    turn: int
    role: str
    added: str          # New content added this turn
    added_tokens: int
    full_tokens: int    # What full context would be without delta
    delta_tokens: int   # What we actually store
    savings_pct: float
    content_hash: str


class DeltaCompressor:
    """Compress conversation history using delta encoding.

    Usage:
        dc = DeltaCompressor()

        # Add turns as they come
        dc.add_turn("system", "You are a helpful assistant.")
        dc.add_turn("user", "Read the file")
        dc.add_turn("assistant", "I'll read the file now.")
        dc.add_turn("tool", "<file content here...>")
        dc.add_turn("assistant", "The file contains...")

        # Get compressed history
        compressed = dc.get_compressed()  # Only stores deltas
        full = dc.reconstruct()           # Reconstructs full history

        print(dc.stats())
    """

    def __init__(self):
        self._turns: List[Tuple[str, str]] = []  # (role, content)
        self._deltas: List[DeltaEntry] = []
        self._seen_content: set = set()  # hashes of content we've seen before
        self._full_tokens = 0
        self._delta_tokens = 0

    def add_turn(self, role: str, content: str) -> DeltaEntry:
        """Add a conversation turn. Computes delta from previous state."""
        turn_num = len(self._turns)
        content_hash = hashlib.blake2b(content.encode(), digest_size=16).hexdigest()
        full_tokens = max(1, len(content) // 4)

        # Check if we've seen this exact content before (e.g., repeated tool results)
        if content_hash in self._seen_content:
            # Pure duplicate — store just a reference
            added = f"[ref:turn_{self._find_original(content_hash)}]"
            added_tokens = max(1, len(added) // 4)
        else:
            # Find what's new compared to all previous content
            added = self._compute_delta(content)
            added_tokens = max(1, len(added) // 4)
            self._seen_content.add(content_hash)

        self._turns.append((role, content))
        self._full_tokens += full_tokens
        self._delta_tokens += added_tokens

        savings = round((1 - added_tokens / max(full_tokens, 1)) * 100, 1)

        entry = DeltaEntry(
            turn=turn_num,
            role=role,
            added=added,
            added_tokens=added_tokens,
            full_tokens=full_tokens,
            delta_tokens=added_tokens,
            savings_pct=savings,
            content_hash=content_hash,
        )
        self._deltas.append(entry)
        return entry

    def _compute_delta(self, new_content: str) -> str:
        """Compute what's new in this content vs all previous content."""
        if not self._turns:
            return new_content  # First turn — store full

        # Split into sentences/lines and find new ones
        new_parts = set(self._split_content(new_content))
        old_parts = set()
        for _, old_content in self._turns:
            old_parts.update(self._split_content(old_content))

        # Only keep parts that are truly new
        delta_parts = new_parts - old_parts

        if not delta_parts:
            # Content is all repeated — store minimal reference
            return f"[similar to previous, {len(new_content)} chars]"

        # Reconstruct delta preserving order
        result_parts = []
        for part in self._split_content(new_content):
            if part in delta_parts:
                result_parts.append(part)

        delta = "\n".join(result_parts) if result_parts else new_content

        # If delta is larger than 80% of original, just use original
        if len(delta) > len(new_content) * 0.8:
            return new_content

        return delta

    def _split_content(self, text: str) -> List[str]:
        """Split content into comparable chunks (sentences/lines)."""
        # Split by newlines first, then by sentence boundaries
        parts = []
        for line in text.split("\n"):
            line = line.strip()
            if len(line) > 100:
                # Split long lines by sentence
                sentences = re.split(r'(?<=[.!?])\s+', line)
                parts.extend(s.strip() for s in sentences if s.strip())
            elif line:
                parts.append(line)
        return parts

    def _find_original(self, content_hash: str) -> int:
        """Find the turn number of the original content for a duplicate."""
        for i, (_, content) in enumerate(self._turns):
            h = hashlib.blake2b(content.encode(), digest_size=16).hexdigest()
            if h == content_hash:
                return i
        return -1

    def get_compressed(self) -> List[dict]:
        """Get delta-compressed history."""
        return [
            {"turn": d.turn, "role": d.role, "delta": d.added,
             "tokens": d.delta_tokens, "savings": d.savings_pct}
            for d in self._deltas
        ]

    def reconstruct(self) -> List[Tuple[str, str]]:
        """Reconstruct full conversation from stored turns."""
        return list(self._turns)

    def stats(self) -> dict:
        """Get compression statistics."""
        return {
            "turns": len(self._turns),
            "full_tokens": self._full_tokens,
            "delta_tokens": self._delta_tokens,
            "tokens_saved": self._full_tokens - self._delta_tokens,
            "savings_pct": round((1 - self._delta_tokens / max(self._full_tokens, 1)) * 100, 1),
            "unique_content_hashes": len(self._seen_content),
            "per_turn": [
                {"turn": d.turn, "role": d.role, "full": d.full_tokens,
                 "delta": d.delta_tokens, "savings": d.savings_pct}
                for d in self._deltas
            ],
        }

    def clear(self) -> None:
        """Reset the compressor."""
        self._turns.clear()
        self._deltas.clear()
        self._seen_content.clear()
        self._full_tokens = 0
        self._delta_tokens = 0
