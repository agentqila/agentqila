"""Link-Time Optimization — optimize across the entire conversation, not per-call.

Tracks what's already in the LLM's context window across multiple calls.
If content was sent in Call 1, don't resend it in Call 2 — send only the delta.

Like LTO in compilers: optimizes across compilation units (calls).
"""
from __future__ import annotations
import hashlib
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set


@dataclass
class ContextSlot:
    """A piece of content currently in the LLM's context window."""
    content_hash: str
    source_type: str
    source_name: str
    tokens: int
    call_number: int        # Which call added this
    still_relevant: bool = True


class LinkTimeOptimizer:
    """Track what's in the LLM's context across calls, eliminate redundancy.

    Usage:
        lto = LinkTimeOptimizer()

        # Before each LLM call, check what's already known
        messages = [system_prompt, tool_result_1, tool_result_2, user_msg]
        optimized = lto.optimize(messages, call_number=2)
        # → system_prompt already sent in call 1 → replaced with "[ref:call1]"
        # → tool_result_1 already sent → removed entirely
        # → tool_result_2 is new → kept
        # → user_msg is new → kept
    """

    def __init__(self, max_history: int = 50):
        self._context: Dict[str, ContextSlot] = {}  # hash -> slot
        self._call_count = 0
        self._total_tokens_sent = 0
        self._total_tokens_saved = 0
        self._max_history = max_history

    def optimize(self, messages: List[dict], call_number: int = 0) -> List[dict]:
        """Optimize messages by removing content already in context."""
        self._call_count = call_number or self._call_count + 1
        optimized = []

        for msg in messages:
            role = msg.get("role", "")
            content = msg.get("content", "")

            if not content or not isinstance(content, str):
                optimized.append(msg)
                continue

            content_hash = hashlib.blake2b(content.encode(), digest_size=16).hexdigest()
            tokens = max(1, len(content) // 4)

            if content_hash in self._context:
                # Already in context — skip or replace with reference
                slot = self._context[content_hash]
                if role in ("system", "tool"):
                    # Replace with short reference
                    ref = f"[Already in context from call {slot.call_number}: {slot.source_name}]"
                    ref_tokens = max(1, len(ref) // 4)
                    self._total_tokens_saved += tokens - ref_tokens
                    optimized.append({**msg, "content": ref})
                else:
                    # Keep user/assistant messages (ordering matters)
                    optimized.append(msg)
                    self._total_tokens_sent += tokens
            else:
                # New content — add to context tracking
                self._context[content_hash] = ContextSlot(
                    content_hash=content_hash,
                    source_type=role,
                    source_name=msg.get("name", role),
                    tokens=tokens,
                    call_number=self._call_count,
                )
                optimized.append(msg)
                self._total_tokens_sent += tokens

        # Evict old entries
        if len(self._context) > self._max_history:
            oldest = sorted(self._context.values(), key=lambda s: s.call_number)
            for slot in oldest[:len(self._context) - self._max_history]:
                del self._context[slot.content_hash]

        return optimized

    def mark_irrelevant(self, content_hash: str) -> None:
        """Mark content as no longer relevant (LLM didn't use it)."""
        if content_hash in self._context:
            self._context[content_hash].still_relevant = False

    def get_context_state(self) -> List[dict]:
        """Get current context window state."""
        return [
            {"hash": s.content_hash[:12], "source": s.source_name,
             "tokens": s.tokens, "call": s.call_number, "relevant": s.still_relevant}
            for s in sorted(self._context.values(), key=lambda s: s.call_number)
        ]

    def stats(self) -> dict:
        active = [s for s in self._context.values() if s.still_relevant]
        return {
            "calls": self._call_count,
            "context_slots": len(self._context),
            "active_slots": len(active),
            "total_context_tokens": sum(s.tokens for s in self._context.values()),
            "active_tokens": sum(s.tokens for s in active),
            "total_tokens_sent": self._total_tokens_sent,
            "total_tokens_saved": self._total_tokens_saved,
            "savings_pct": round(self._total_tokens_saved / max(self._total_tokens_sent + self._total_tokens_saved, 1) * 100, 1),
        }
