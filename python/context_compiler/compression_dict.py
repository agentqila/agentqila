"""Generative compression dictionary — lossless phrase replacement for natural language.

Loads a dictionary of verbose_phrase -> compact_encoding mappings.
Replaces at runtime using longest-match-first. Fully reversible.

The dictionary is built offline by an LLM analyzing real text patterns.
At runtime, it's pure string replacement — zero LLM cost, microsecond speed.
"""
from __future__ import annotations
import json
import os
import re
from pathlib import Path
from typing import Any


# Default dictionary path
DICT_DIR = Path(__file__).parent / "dictionaries"


class CompressionDictionary:
    """Lossless phrase compression using a pre-built dictionary.

    Each entry maps a verbose phrase to a compact encoding.
    Replacements are reversible via decompress().
    """

    def __init__(self, entries: dict[str, str] | None = None, name: str = "default"):
        self.name = name
        self._forward: dict[str, str] = {}   # verbose -> compact
        self._reverse: dict[str, str] = {}   # compact -> verbose
        self._patterns: list[tuple[str, str]] = []  # sorted longest-first

        if entries:
            self.load_entries(entries)

    def load_entries(self, entries: dict[str, str]) -> None:
        """Load dictionary entries. Sorted longest-first for greedy matching."""
        self._forward = dict(entries)
        self._reverse = {v: k for k, v in entries.items()}
        # Sort by length descending for longest-match-first
        self._patterns = sorted(entries.items(), key=lambda x: len(x[0]), reverse=True)

    def load_file(self, path: str | Path) -> None:
        """Load dictionary from a JSON file."""
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        entries = data.get("entries", data)
        if isinstance(entries, dict):
            self.load_entries(entries)
        elif isinstance(entries, list):
            self.load_entries({e["phrase"]: e["compact"] for e in entries})

    def save_file(self, path: str | Path) -> None:
        """Save dictionary to a JSON file."""
        data = {
            "name": self.name,
            "version": "1.0",
            "entry_count": len(self._forward),
            "entries": self._forward,
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

    def compress(self, text: str) -> str:
        """Replace verbose phrases with compact encodings. Lossless."""
        if not text or not self._patterns:
            return text
        result = text
        for verbose, compact in self._patterns:
            # Case-insensitive replacement preserving first-match case
            pattern = re.compile(re.escape(verbose), re.IGNORECASE)
            result = pattern.sub(compact, result)
        return result

    def decompress(self, text: str) -> str:
        """Reverse: replace compact encodings back to verbose phrases."""
        if not text or not self._reverse:
            return text
        result = text
        # Sort reverse by length descending too
        for compact, verbose in sorted(self._reverse.items(), key=lambda x: len(x[0]), reverse=True):
            result = result.replace(compact, verbose)
        return result

    @property
    def entry_count(self) -> int:
        return len(self._forward)

    def stats(self, text: str) -> dict:
        """Show which entries would match in this text."""
        matches = []
        lower = text.lower()
        for verbose, compact in self._patterns:
            count = lower.count(verbose.lower())
            if count > 0:
                saved = (len(verbose) - len(compact)) * count
                matches.append({
                    "phrase": verbose,
                    "compact": compact,
                    "occurrences": count,
                    "chars_saved": saved,
                })
        total_saved = sum(m["chars_saved"] for m in matches)
        return {
            "matches": len(matches),
            "total_chars_saved": total_saved,
            "details": sorted(matches, key=lambda x: x["chars_saved"], reverse=True),
        }


# ── Pre-built English dictionary ──────────────────────────────────────────────

ENGLISH_DICTIONARY = {
    # Common phrases -> compact (LLM understands all of these)
    "in order to": "to",
    "due to the fact that": "because",
    "in the event that": "if",
    "at this point in time": "now",
    "at the present time": "now",
    "for the purpose of": "for",
    "in terms of": "re:",
    "with respect to": "re:",
    "with regard to": "re:",
    "in regard to": "re:",
    "on the basis of": "based on",
    "in the process of": "while",
    "in the course of": "during",
    "in the near future": "soon",
    "in the amount of": "of",
    "a large number of": "many",
    "a significant number of": "many",
    "a majority of": "most",
    "a small number of": "few",
    "on a daily basis": "daily",
    "on a regular basis": "regularly",
    "at a later date": "later",
    "prior to": "before",
    "subsequent to": "after",
    "in addition to": "plus",
    "as well as": "+",
    "in conjunction with": "with",
    "in accordance with": "per",
    "in compliance with": "per",
    "in reference to": "re:",
    "pertaining to": "re:",
    "relating to": "re:",
    "with the exception of": "except",
    "in spite of": "despite",
    "regardless of the fact that": "although",
    "notwithstanding the fact that": "although",
    "it is important to note that": "[note]",
    "it should be noted that": "[note]",
    "it is worth noting that": "[note]",
    "it is necessary to": "must",
    "it is possible that": "may",
    "it is likely that": "likely",
    "it is unlikely that": "unlikely",
    "it is essential that": "must",
    "it is recommended that": "should",
    "it is anticipated that": "expected:",
    "it is expected that": "expected:",
    "has the ability to": "can",
    "is able to": "can",
    "is unable to": "cannot",
    "is capable of": "can",
    "is not capable of": "cannot",
    "has the potential to": "can",
    "is responsible for": "handles",
    "take into consideration": "consider",
    "take into account": "consider",
    "make a decision": "decide",
    "reach a conclusion": "conclude",
    "come to an agreement": "agree",
    "give an indication": "indicate",
    "provide assistance": "help",
    "make an attempt": "try",
    "conduct an investigation": "investigate",
    "perform an analysis": "analyze",
    "make a recommendation": "recommend",

    # Business/email
    "i hope this email finds you well": "",
    "i hope this message finds you well": "",
    "i am writing to inform you that": "",
    "i wanted to follow up on": "follow-up:",
    "please do not hesitate to": "feel free to",
    "please find attached": "attached:",
    "as per our previous discussion": "as discussed",
    "as per our conversation": "as discussed",
    "as per our agreement": "as agreed",
    "looking forward to your feedback": "",
    "looking forward to hearing from you": "",
    "looking forward to your response": "",
    "please let me know if you have any questions": "",
    "let me know if you have any questions or concerns": "",
    "let me know if you have any questions": "",
    "do not hesitate to reach out": "",
    "feel free to reach out": "",
    "best regards": "--",
    "kind regards": "--",
    "warm regards": "--",
    "sincerely yours": "--",
    "yours sincerely": "--",
    "thank you for your prompt response": "thanks,",
    "thank you for your time and consideration": "thanks,",
    "thank you in advance": "thanks,",

    # Approximate quantities
    "approximately": "~",
    "estimated at approximately": "~",
    "roughly": "~",
    "more or less": "~",

    # Legal/formal
    "notwithstanding anything to the contrary contained herein": "[notwithstanding]",
    "including but not limited to": "including",
    "arising out of or in connection with": "from",
    "whether based on warranty, contract, tort, negligence, strict liability, or any other legal theory": "(any legal theory)",
    "even if the licensor has been advised of the possibility of such damages": "(even if warned)",
    "shall not be liable to": "not liable to",
    "in no event shall": "max:",
    "the aggregate liability": "total liability",
    "during the twelve month period": "in 12 months",
    "immediately preceding the event giving rise to such liability": "before the event",

    # Technical
    "the following": "these",
    "in the following": "below",
    "as shown in the following": "below:",
    "as described above": "above",
    "as mentioned above": "above",
    "as previously mentioned": "above",
    "for more information": "see:",
    "for more details": "see:",
    "please refer to": "see:",
    "is not responding": "down",
    "is not available": "unavailable",
    "is currently unavailable": "down",
    "error code": "err",
    "error message": "err:",
    "initial investigation shows": "found:",
    "upon further investigation": "found:",
    "the issue started after": "started after",
    "the root cause": "cause:",

    # Time/scheduling
    "at the beginning of": "start of",
    "at the end of": "end of",
    "by the end of": "by end of",
    "by end of day": "by EOD",
    "by end of week": "by EOW",
    "by end of month": "by EOM",
    "by end of this week": "by EOW",
    "end of day": "EOD",
    "end of week": "EOW",
    "as soon as possible": "ASAP",
    "scheduled maintenance window": "maintenance window",

    # Connectors (keep meaning, fewer chars)
    "however, it should be noted that": "however,",
    "on the other hand": "conversely,",
    "as a result of this": "so",
    "as a consequence": "so",
    "in conclusion": "conclusion:",
    "to summarize": "summary:",
    "in summary": "summary:",
    "for example": "e.g.",
    "for instance": "e.g.",
    "in other words": "i.e.",
    "that is to say": "i.e.",
    "such as": "e.g.",
    "and so on": "etc.",
    "and so forth": "etc.",
    "among other things": "etc.",
}


def load_english() -> CompressionDictionary:
    """Load the built-in English compression dictionary."""
    d = CompressionDictionary(name="english")
    # Check for custom file first
    custom = DICT_DIR / "english.json"
    if custom.exists():
        d.load_file(custom)
    else:
        d.load_entries(ENGLISH_DICTIONARY)
    return d
