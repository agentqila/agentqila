"""Semantic deduplication across turns.

Detects duplicate content across tool results within a span and replaces
repeated occurrences with short references, saving context window tokens.
"""
from __future__ import annotations

import hashlib


class ContentDedup:
    """Track seen content hashes and detect duplicates."""

    def __init__(self):
        self._seen: dict[str, tuple[str, str]] = {}

    def check(self, text: str, packet_id: str = "") -> str | None:
        """If text was seen before, return reference string. Otherwise register and return None."""
        h = hashlib.blake2b(text.encode(), digest_size=16).hexdigest()
        if h in self._seen:
            prev_id, summary = self._seen[h]
            stub = f"[Duplicate of earlier result: {summary}]"
            # A stub quotes up to 100 chars, so for short text it is longer than the
            # original; only replace when it actually shrinks.
            return stub if len(stub) < len(text) else None
        summary = text[:100].replace("\n", " ").strip()
        self._seen[h] = (packet_id, summary)
        return None

    def reset(self):
        """Clear all seen hashes (call on span start)."""
        self._seen.clear()
