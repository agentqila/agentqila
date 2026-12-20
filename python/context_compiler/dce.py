"""Dead Context Elimination — remove content the LLM isn't using.

Analyzes LLM outputs to detect which input context was actually referenced.
Content that was sent but never used = dead context = safe to remove.

Like Dead Code Elimination in compilers: remove unreachable code.
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple


@dataclass
class ContextUsage:
    """Tracks whether a piece of context was used by the LLM."""
    source_name: str
    source_type: str
    tokens: int
    keywords: Set[str]
    referenced: bool = False
    reference_count: int = 0
    position_pct: float = 0.0  # Where in context (0-1)


class DeadContextEliminator:
    """Detect and eliminate dead context.

    Usage:
        dce = DeadContextEliminator()

        # Register what was sent
        dce.register("auth.py", content_of_auth, source_type="tool", tokens=500)
        dce.register("config.py", content_of_config, source_type="tool", tokens=300)

        # After LLM responds, check what it used
        dce.analyze_output(llm_response)

        # Get dead context
        dead = dce.get_dead()
        # → [{"source": "config.py", "tokens": 300, "reason": "not referenced in output"}]

        # Next call: exclude dead context
        alive = dce.get_alive_content()
    """

    def __init__(self, min_keyword_overlap: float = 0.1):
        self._inputs: Dict[str, ContextUsage] = {}
        self._min_overlap = min_keyword_overlap
        self._total_tokens_input = 0
        self._total_dead_tokens = 0

    def register(self, name: str, content: str, source_type: str = "tool",
                 tokens: int = 0, position_pct: float = 0.0) -> None:
        """Register content that was sent to the LLM."""
        if not tokens:
            tokens = max(1, len(content) // 4)
        keywords = self._extract_keywords(content)
        self._inputs[name] = ContextUsage(
            source_name=name, source_type=source_type,
            tokens=tokens, keywords=keywords,
            position_pct=position_pct,
        )
        self._total_tokens_input += tokens

    def analyze_output(self, output: str) -> Dict[str, bool]:
        """Analyze LLM output to determine which inputs were referenced."""
        output_keywords = self._extract_keywords(output)
        output_lower = output.lower()
        results = {}

        for name, usage in self._inputs.items():
            # Check 1: keyword overlap
            if usage.keywords and output_keywords:
                overlap = len(usage.keywords & output_keywords) / len(usage.keywords)
            else:
                overlap = 0

            # Check 2: direct mention of source name
            name_mentioned = name.lower().replace('.py', '').replace('.', '') in output_lower

            # Check 3: unique terms from this input appear in output
            unique_terms = usage.keywords - set().union(*(
                u.keywords for n, u in self._inputs.items() if n != name
            )) if len(self._inputs) > 1 else usage.keywords
            unique_overlap = len(unique_terms & output_keywords) / max(len(unique_terms), 1) if unique_terms else 0

            referenced = overlap >= self._min_overlap or name_mentioned or unique_overlap > 0.05
            usage.referenced = referenced
            usage.reference_count = len(usage.keywords & output_keywords)
            results[name] = referenced

        return results

    def get_dead(self) -> List[dict]:
        """Get content that was sent but not used."""
        dead = []
        for name, usage in self._inputs.items():
            if not usage.referenced:
                reason = "not referenced in LLM output"
                if usage.position_pct > 0.3 and usage.position_pct < 0.7:
                    reason += " (in cold zone — likely lost in the middle)"
                dead.append({
                    "source": name,
                    "source_type": usage.source_type,
                    "tokens": usage.tokens,
                    "reason": reason,
                    "position_pct": round(usage.position_pct * 100, 1),
                })
                self._total_dead_tokens += usage.tokens
        return dead

    def get_alive(self) -> List[str]:
        """Get names of content that WAS referenced."""
        return [name for name, u in self._inputs.items() if u.referenced]

    def _extract_keywords(self, text: str) -> Set[str]:
        """Extract significant keywords from text."""
        words = set()
        for w in re.findall(r'\b[a-zA-Z_][a-zA-Z0-9_]{2,}\b', text.lower()):
            if w not in ('the', 'and', 'for', 'that', 'this', 'with', 'from', 'are', 'was', 'has', 'have', 'been', 'not', 'but', 'can', 'will'):
                words.add(w)
        return words

    def recommendation(self) -> str:
        """Get optimization recommendation."""
        dead = self.get_dead()
        if not dead:
            return "All context is being used — no dead content detected."
        total_dead = sum(d["tokens"] for d in dead)
        return (
            f"Found {len(dead)} dead content piece(s) totaling {total_dead} tokens. "
            f"Removing them would save {round(total_dead / max(self._total_tokens_input, 1) * 100)}% of context. "
            f"Dead: {', '.join(d['source'] for d in dead)}"
        )

    def stats(self) -> dict:
        alive = [u for u in self._inputs.values() if u.referenced]
        dead = [u for u in self._inputs.values() if not u.referenced]
        return {
            "total_inputs": len(self._inputs),
            "alive": len(alive),
            "dead": len(dead),
            "alive_tokens": sum(u.tokens for u in alive),
            "dead_tokens": sum(u.tokens for u in dead),
            "dead_pct": round(sum(u.tokens for u in dead) / max(self._total_tokens_input, 1) * 100, 1),
            "recommendation": self.recommendation(),
        }
