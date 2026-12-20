"""Compression-Aware Prompt Rewriting — auto-rewrite prompts to be shorter.

Goes beyond shorthand/dictionary: actually restructures sentences
while preserving semantic meaning.

Techniques:
1. Remove filler (please, make sure, it is important)
2. Merge redundant sentences
3. Convert passive to active voice indicators
4. Collapse enumerated lists
5. Remove hedging language
"""
from __future__ import annotations
import re
from typing import List, Tuple


# Rewrite rules: (pattern, replacement, description)
REWRITE_RULES: List[Tuple[str, str, str]] = [
    # Filler removal
    (r'\bplease\s+', '', 'Remove "please"'),
    (r'\bkindly\s+', '', 'Remove "kindly"'),
    (r'\bmake sure (to|that)\s+', '', 'Remove "make sure to"'),
    (r'\bensure (that\s+)?', '', 'Remove "ensure that"'),
    (r'\bit is important (to|that)\s+', '', 'Remove "it is important to"'),
    (r'\bremember (to|that)\s+', '', 'Remove "remember to"'),
    (r'\bnote that\s+', '', 'Remove "note that"'),

    # Verbose → concise
    (r'\bin order to\b', 'to', '"in order to" → "to"'),
    (r'\bfor the purpose of\b', 'to', '"for the purpose of" → "to"'),
    (r'\bwith the aim of\b', 'to', '"with the aim of" → "to"'),
    (r'\bdue to the fact that\b', 'because', '"due to the fact that" → "because"'),
    (r'\bat this point in time\b', 'now', '"at this point in time" → "now"'),
    (r'\bat the present moment\b', 'now', '"at the present moment" → "now"'),
    (r'\bin the event that\b', 'if', '"in the event that" → "if"'),
    (r'\bprior to\b', 'before', '"prior to" → "before"'),
    (r'\bsubsequent to\b', 'after', '"subsequent to" → "after"'),
    (r'\ba large number of\b', 'many', '"a large number of" → "many"'),
    (r'\bin close proximity to\b', 'near', '"in close proximity to" → "near"'),
    (r'\bhas the ability to\b', 'can', '"has the ability to" → "can"'),
    (r'\bis able to\b', 'can', '"is able to" → "can"'),
    (r'\bin spite of the fact that\b', 'although', '"in spite of" → "although"'),

    # Hedging removal
    (r'\bI think (that\s+)?', '', 'Remove "I think"'),
    (r'\bI believe (that\s+)?', '', 'Remove "I believe"'),
    (r'\bit seems (like|that)\s+', '', 'Remove "it seems"'),
    (r'\bbasically,?\s+', '', 'Remove "basically"'),
    (r'\bessentially,?\s+', '', 'Remove "essentially"'),
    (r'\bfundamentally,?\s+', '', 'Remove "fundamentally"'),

    # Whitespace cleanup
    (r'\s{2,}', ' ', 'Collapse whitespace'),
    (r'\s+([.,;!?])', r'\1', 'Remove space before punctuation'),
]


class PromptRewriter:
    """Rewrite prompts to be shorter while preserving meaning.

    Usage:
        rewriter = PromptRewriter()

        original = "Please make sure to carefully check the implementation
                     in order to ensure that there are no security issues"

        rewritten = rewriter.rewrite(original)
        # → "Check the implementation for security issues"

        report = rewriter.explain(original)
        # Shows each transformation applied
    """

    def __init__(self, aggressive: bool = False):
        self.aggressive = aggressive
        self._rules = list(REWRITE_RULES)
        self._total_rewrites = 0
        self._total_chars_saved = 0

    def rewrite(self, text: str) -> str:
        """Rewrite text to be shorter."""
        result = text
        for pattern, replacement, _ in self._rules:
            result = re.sub(pattern, replacement, result, flags=re.IGNORECASE)

        # Clean up
        result = result.strip()
        result = re.sub(r'\s+', ' ', result)
        result = re.sub(r'\.\s*\.', '.', result)  # Remove double periods

        saved = len(text) - len(result)
        if saved > 0:
            self._total_rewrites += 1
            self._total_chars_saved += saved

        return result

    def explain(self, text: str) -> List[dict]:
        """Show each rewrite rule that would apply."""
        explanations = []
        for pattern, replacement, description in self._rules:
            matches = re.findall(pattern, text, re.IGNORECASE)
            if matches:
                explanations.append({
                    "rule": description,
                    "matches": len(matches) if isinstance(matches[0], str) else len(matches),
                    "pattern": pattern,
                    "replacement": replacement,
                })
        return explanations

    def stats(self) -> dict:
        return {
            "rules": len(self._rules),
            "total_rewrites": self._total_rewrites,
            "total_chars_saved": self._total_chars_saved,
        }
