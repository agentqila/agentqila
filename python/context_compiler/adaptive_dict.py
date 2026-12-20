"""Adaptive dictionary — learns new compression patterns from runtime data.

Monitors content flowing through the interceptor and identifies
frequently repeated phrases that aren't in the static dictionary.
Adds them dynamically for future compression.

Uses a frequency + length score to decide which phrases to add:
  score = frequency * len(phrase) * (1 - existing_coverage)
"""
from __future__ import annotations
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


@dataclass
class LearnedEntry:
    """A dynamically learned dictionary entry."""
    phrase: str
    abbreviation: str
    frequency: int
    score: float
    learned_at: float = field(default_factory=time.time)
    times_applied: int = 0


class AdaptiveDictionary:
    """Learn and apply dynamic compression patterns.

    Usage:
        ad = AdaptiveDictionary(min_frequency=3, min_phrase_length=15)

        # Feed content to learn patterns
        ad.observe("The Kubernetes deployment configuration requires...")
        ad.observe("Check the Kubernetes deployment configuration for...")
        ad.observe("Update the Kubernetes deployment configuration with...")

        # Now it learned "Kubernetes deployment configuration" -> "k8s deploy config"
        compressed = ad.compress("The Kubernetes deployment configuration is ready")
        # -> "The k8s deploy config is ready"

        # Integrate with static dictionary
        new_entries = ad.export_entries()
    """

    def __init__(self, min_frequency: int = 3, min_phrase_length: int = 12,
                 max_entries: int = 200, ngram_range: Tuple[int, int] = (2, 5)):
        self.min_frequency = min_frequency
        self.min_phrase_length = min_phrase_length
        self.max_entries = max_entries
        self.ngram_range = ngram_range
        self._phrase_counts: Counter = Counter()
        self._learned: Dict[str, LearnedEntry] = {}
        self._lock = threading.Lock()
        self._observations = 0
        # Known abbreviations for common tech terms
        self._abbreviation_map = {
            "kubernetes": "k8s",
            "configuration": "config",
            "implementation": "impl",
            "authentication": "auth",
            "authorization": "authz",
            "environment": "env",
            "development": "dev",
            "production": "prod",
            "application": "app",
            "infrastructure": "infra",
            "deployment": "deploy",
            "management": "mgmt",
            "performance": "perf",
            "documentation": "docs",
            "information": "info",
            "notification": "notif",
            "repository": "repo",
            "dependency": "dep",
            "database": "db",
            "connection": "conn",
            "function": "fn",
            "parameter": "param",
            "directory": "dir",
            "certificate": "cert",
            "administrator": "admin",
            "specification": "spec",
            "description": "desc",
            "reference": "ref",
            "middleware": "mw",
            "temporary": "tmp",
        }

    def observe(self, text: str) -> None:
        """Observe content and extract potential compression patterns."""
        with self._lock:
            self._observations += 1
            # Extract n-grams
            words = text.lower().split()
            for n in range(self.ngram_range[0], min(self.ngram_range[1] + 1, len(words) + 1)):
                for i in range(len(words) - n + 1):
                    phrase = " ".join(words[i:i+n])
                    if len(phrase) >= self.min_phrase_length:
                        self._phrase_counts[phrase] += 1

            # Check if any phrases crossed the frequency threshold
            self._update_learned()

    def _update_learned(self) -> None:
        """Promote frequent phrases to learned entries."""
        for phrase, count in self._phrase_counts.most_common(self.max_entries * 2):
            if count < self.min_frequency:
                break
            if phrase in self._learned:
                self._learned[phrase].frequency = count
                continue
            if len(self._learned) >= self.max_entries:
                # Evict lowest-score entry
                if self._learned:
                    worst = min(self._learned.values(), key=lambda e: e.score)
                    score = count * len(phrase)
                    if score <= worst.score:
                        continue
                    del self._learned[worst.phrase]

            abbreviation = self._generate_abbreviation(phrase)
            score = count * len(phrase)
            self._learned[phrase] = LearnedEntry(
                phrase=phrase,
                abbreviation=abbreviation,
                frequency=count,
                score=score,
            )

    def _generate_abbreviation(self, phrase: str) -> str:
        """Generate a compact abbreviation for a phrase."""
        words = phrase.split()
        abbrev_words = []
        for word in words:
            if word in self._abbreviation_map:
                abbrev_words.append(self._abbreviation_map[word])
            elif len(word) > 6:
                # Truncate long words
                abbrev_words.append(word[:4])
            else:
                abbrev_words.append(word)
        return " ".join(abbrev_words)

    def compress(self, text: str) -> str:
        """Apply learned patterns to compress text."""
        result = text
        with self._lock:
            # Sort by phrase length descending (longest match first)
            sorted_entries = sorted(self._learned.values(), key=lambda e: -len(e.phrase))
            for entry in sorted_entries:
                if entry.phrase in result.lower():
                    # Case-insensitive replace
                    pattern = re.compile(re.escape(entry.phrase), re.IGNORECASE)
                    result = pattern.sub(entry.abbreviation, result)
                    entry.times_applied += 1
        return result

    def decompress(self, text: str) -> str:
        """Reverse learned compression."""
        result = text
        with self._lock:
            # Sort by abbreviation length descending (avoid substring conflicts)
            sorted_entries = sorted(self._learned.values(), key=lambda e: -len(e.abbreviation))
            for entry in sorted_entries:
                if entry.abbreviation in result:
                    pattern = re.compile(re.escape(entry.abbreviation), re.IGNORECASE)
                    result = pattern.sub(entry.phrase, result)
        return result

    def export_entries(self) -> List[Tuple[str, str]]:
        """Export learned entries as (phrase, abbreviation) pairs for static dict."""
        with self._lock:
            return [(e.phrase, e.abbreviation) for e in
                    sorted(self._learned.values(), key=lambda e: -e.score)]

    def stats(self) -> dict:
        with self._lock:
            return {
                "observations": self._observations,
                "unique_phrases_tracked": len(self._phrase_counts),
                "learned_entries": len(self._learned),
                "max_entries": self.max_entries,
                "top_entries": [
                    {"phrase": e.phrase, "abbrev": e.abbreviation,
                     "frequency": e.frequency, "times_applied": e.times_applied}
                    for e in sorted(self._learned.values(), key=lambda e: -e.score)[:10]
                ],
            }

    def summary(self) -> str:
        """Human-readable summary."""
        s = self.stats()
        lines = [f"Adaptive Dictionary: {s['learned_entries']}/{s['max_entries']} entries from {s['observations']} observations"]
        for entry in s["top_entries"][:5]:
            lines.append(f"  '{entry['phrase']}' -> '{entry['abbrev']}' (freq={entry['frequency']}, applied={entry['times_applied']})")
        return "\n".join(lines)
