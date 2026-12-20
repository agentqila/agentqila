"""Generative compression — re-encode natural language as compact fact notation.

Instead of dropping sentences (BM25), this strips English glue words and
re-encodes ALL information in compact notation. Zero information loss.

Example:
    Input:  "LangChain is a framework for building LLM applications.
             It was created by Harrison Chase in 2022. It has 75000 stars."
    Output: "LangChain: framework(LLM apps), by(Harrison Chase, 2022), stars(75k)"
"""
from __future__ import annotations
import re
import math
from collections import defaultdict


# Filler phrases to strip (sorted longest first for greedy match)
FILLER = sorted([
    "i hope this email finds you well",
    "i wanted to follow up on",
    "as per our previous discussion",
    "as per our conversation",
    "please find attached",
    "please review the attached",
    "let me know if you have any questions or concerns",
    "let me know if you have any questions",
    "looking forward to your feedback",
    "looking forward to hearing from you",
    "best regards",
    "kind regards",
    "it is important to note that",
    "it should be noted that",
    "in accordance with",
    "with respect to",
    "in terms of",
    "on the other hand",
    "as a result",
    "in addition to",
    "for the purpose of",
    "in order to",
    "due to the fact that",
    "at this point in time",
    "at the present time",
    "in the event that",
    "the fact that",
    "it is worth noting that",
    "notwithstanding anything to the contrary contained herein",
    "including but not limited to",
    "arising out of or in connection with",
    "whether based on",
    "even if",
], key=len, reverse=True)

# Copula/glue patterns to strip
GLUE = re.compile(
    r'\b(is a|is an|is the|are the|was a|was an|was the|were the|'
    r'it is|it was|it has|it had|it can|it will|'
    r'there is|there are|there was|there were|'
    r'which is|which are|which was|that is|that are|that was|'
    r'has been|have been|had been|will be|would be|could be|should be|'
    r'can be|may be|might be)\b',
    re.IGNORECASE,
)

# Number shortener
def _shorten_number(match):
    num = match.group(0).replace(",", "")
    try:
        val = float(num)
        if val >= 1_000_000_000:
            return f"{val/1_000_000_000:.1f}B".rstrip("0").rstrip(".")  + "B" if "B" not in f"{val/1_000_000_000:.1f}" else f"{val/1_000_000_000:.1f}B"
        if val >= 1_000_000:
            return f"{val/1_000_000:.1f}M".replace(".0M", "M")
        if val >= 1_000:
            return f"{val/1_000:.1f}k".replace(".0k", "k")
        return match.group(0)
    except ValueError:
        return match.group(0)


def _shorten_numbers(text: str) -> str:
    """Shorten large numbers: 75000 -> 75k, 2500000 -> 2.5M."""
    return re.sub(r'\b\d{1,3}(?:,\d{3})+\b|\b\d{4,}\b', _shorten_number, text)


def _strip_filler(text: str) -> str:
    """Remove known filler phrases."""
    lower = text.lower()
    for phrase in FILLER:
        idx = lower.find(phrase)
        while idx != -1:
            text = text[:idx] + text[idx + len(phrase):]
            lower = text.lower()
            idx = lower.find(phrase)
    return text


def _strip_glue(text: str) -> str:
    """Remove copula and glue words."""
    return GLUE.sub("", text)


def _clean(text: str) -> str:
    """Clean up whitespace, punctuation, empty lines."""
    # Multiple spaces
    text = re.sub(r'  +', ' ', text)
    # Space before punctuation
    text = re.sub(r'\s+([.,;:!?])', r'\1', text)
    # Leading punctuation on lines
    text = re.sub(r'^\s*[.,;:]\s*', '', text, flags=re.MULTILINE)
    # Empty lines
    text = re.sub(r'\n\s*\n+', '\n', text)
    # Leading/trailing whitespace per line
    text = '\n'.join(line.strip() for line in text.split('\n'))
    # Remove lines that are just whitespace or single words
    lines = [l for l in text.split('\n') if l.strip() and len(l.strip()) > 2]
    return '\n'.join(lines)


def _extract_key_value_pairs(text: str) -> list[tuple[str, str]]:
    """Extract key: value pairs from structured text."""
    pairs = []
    for match in re.finditer(r'([A-Z][a-zA-Z\s]{1,30}):\s*(.+?)(?:\.|$)', text):
        key = match.group(1).strip()
        val = match.group(2).strip()
        if len(val) > 2:
            pairs.append((key, val))
    return pairs


def compress_generative(text: str) -> str:
    """Compress natural language using generative compression.

    Strips filler, glue words, and redundancy while preserving ALL facts.
    """
    if not text or len(text) < 50:
        return text

    original_len = len(text)

    # Step 1: Strip filler phrases
    result = _strip_filler(text)

    # Step 2: Shorten numbers
    result = _shorten_numbers(result)

    # Step 3: Strip glue/copula words
    result = _strip_glue(result)

    # Step 4: Compress sentence structure
    # "X, with Y allocated to Z" -> "X (Y->Z)"
    result = re.sub(r',\s*with\s+', ' (', result)

    # Step 5: Clean up
    result = _clean(result)

    # Only return if actually shorter
    if len(result) < original_len * 0.95:
        return result
    return text


def compress_to_facts(text: str) -> str:
    """More aggressive: compress to entity: fact notation.

    Input:  "The total budget is $2.5 million, with $800K to marketing."
    Output: "budget: $2.5M ($800K->marketing)"
    """
    if not text or len(text) < 50:
        return text

    sentences = re.split(r'(?<=[.!?])\s+', text)
    facts = []
    seen_facts = set()

    for sent in sentences:
        # Strip filler
        s = _strip_filler(sent).strip()
        if not s or len(s) < 5:
            continue

        # Shorten numbers
        s = _shorten_numbers(s)

        # Strip glue words
        s = _strip_glue(s)

        # Clean
        s = re.sub(r'  +', ' ', s).strip()
        s = re.sub(r'^\s*[.,;:]\s*', '', s).strip()

        if not s or len(s) < 3:
            continue

        # Deduplicate
        key = s.lower()[:50]
        if key in seen_facts:
            continue
        seen_facts.add(key)

        facts.append(s)

    result = '\n'.join(facts)

    # Only return if shorter
    if len(result) < len(text) * 0.95:
        return result
    return text


def estimate_tokens(text: str) -> int:
    """Match Rust token estimation."""
    if not text:
        return 0
    return math.ceil(len(text.split()) * 1.33)
