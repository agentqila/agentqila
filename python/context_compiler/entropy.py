"""Entropy-based compression level selection.

Measures content entropy to auto-select optimal compression level:
- High entropy (code, random data): light compression (information-dense, hard to compress)
- Medium entropy (prose, docs): moderate compression (redundant natural language)
- Low entropy (logs, configs): aggressive compression (highly repetitive patterns)

Uses Shannon entropy + pattern analysis for fast classification.
"""
from __future__ import annotations
import math
import re
from collections import Counter
from typing import Tuple


def shannon_entropy(text: str) -> float:
    """Calculate Shannon entropy in bits per character."""
    if not text:
        return 0.0
    counts = Counter(text)
    total = len(text)
    entropy = 0.0
    for count in counts.values():
        p = count / total
        if p > 0:
            entropy -= p * math.log2(p)
    return round(entropy, 3)


def word_entropy(text: str) -> float:
    """Calculate entropy at the word level."""
    words = text.lower().split()
    if not words:
        return 0.0
    counts = Counter(words)
    total = len(words)
    entropy = 0.0
    for count in counts.values():
        p = count / total
        if p > 0:
            entropy -= p * math.log2(p)
    return round(entropy, 3)


def repetition_ratio(text: str) -> float:
    """Measure how repetitive the text is (0 = unique, 1 = all repeated)."""
    lines = [l.strip() for l in text.split('\n') if l.strip()]
    if len(lines) <= 1:
        return 0.0
    unique = len(set(lines))
    return round(1.0 - unique / len(lines), 3)


def detect_content_type(text: str) -> str:
    """Detect content type from structure."""
    stripped = text.strip()
    if stripped.startswith('{') or stripped.startswith('['):
        return "json"
    if stripped.startswith('<') and '>' in stripped:
        return "html"
    if stripped.startswith('---') or ': ' in stripped[:200]:
        return "yaml"

    code_indicators = ['def ', 'function ', 'class ', 'import ', 'const ', 'let ', 'var ',
                       'fn ', 'pub ', 'struct ', 'impl ', '#include', 'package ']
    code_score = sum(1 for ind in code_indicators if ind in text[:500])
    if code_score >= 2:
        return "code"

    log_pattern = re.compile(r'\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}')
    if log_pattern.search(text[:500]):
        return "logs"

    return "text"


def analyze_entropy(text: str) -> dict:
    """Full entropy analysis with compression recommendation."""
    char_ent = shannon_entropy(text)
    w_ent = word_entropy(text)
    rep = repetition_ratio(text)
    content_type = detect_content_type(text)

    # Classify compressibility
    # High char entropy (>4.5) = hard to compress (code, random)
    # Medium (3.0-4.5) = moderate (prose)
    # Low (<3.0) = easy to compress (logs, repetitive)

    if char_ent > 4.5 or content_type == "code":
        compressibility = "low"
        recommended_level = "O1"
        shorthand = "light"
    elif char_ent > 3.0 and rep < 0.3:
        compressibility = "medium"
        recommended_level = "O2"
        shorthand = "moderate"
    else:
        compressibility = "high"
        recommended_level = "O2"
        shorthand = "aggressive"

    # Adjust for specific content types
    if content_type == "logs" and rep > 0.3:
        recommended_level = "O2"
        shorthand = "aggressive"
        compressibility = "high"
    elif content_type == "json":
        recommended_level = "O2"
        shorthand = "moderate"

    return {
        "char_entropy": char_ent,
        "word_entropy": w_ent,
        "repetition_ratio": rep,
        "content_type": content_type,
        "compressibility": compressibility,
        "recommended_level": recommended_level,
        "recommended_shorthand": shorthand,
        "unique_chars": len(set(text)),
        "total_chars": len(text),
        "unique_words": len(set(text.lower().split())),
        "total_words": len(text.split()),
    }


class EntropySelector:
    """Auto-select compression level based on content entropy.

    Usage:
        selector = EntropySelector()
        level, shorthand = selector.select("The implementation requires...")
        # -> ("O2", "moderate")

        level, shorthand = selector.select("def foo(): return bar()")
        # -> ("O1", "light")
    """

    def __init__(self):
        self._history: list = []

    def select(self, text: str) -> Tuple[str, str]:
        """Select optimal compression level for the content."""
        analysis = analyze_entropy(text)
        self._history.append(analysis)
        return analysis["recommended_level"], analysis["recommended_shorthand"]

    def stats(self) -> dict:
        if not self._history:
            return {"observations": 0}
        return {
            "observations": len(self._history),
            "avg_char_entropy": round(sum(h["char_entropy"] for h in self._history) / len(self._history), 3),
            "content_types": dict(Counter(h["content_type"] for h in self._history)),
            "compressibility": dict(Counter(h["compressibility"] for h in self._history)),
        }
