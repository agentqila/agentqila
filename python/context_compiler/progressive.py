"""Progressive summarization — multi-resolution content summaries."""
from __future__ import annotations
import math
from dataclasses import dataclass
from typing import Any


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return math.ceil(len(text.split()) * 1.33)


@dataclass
class ContentLevels:
    full: str
    sections: str
    bullets: str
    headline: str
    token_counts: tuple[int, int, int, int]


class ProgressiveSummarizer:
    def __init__(self):
        self._store: dict[str, ContentLevels] = {}
        self._compilers: dict[str, Any] = {}

    def _get_compiler(self, level: str):
        if level not in self._compilers:
            from context_compiler._core import ContextCompiler
            self._compilers[level] = ContextCompiler(level=level, safety=True)
        return self._compilers[level]

    def summarize(self, text: str, packet_id: str) -> ContentLevels:
        o1 = self._get_compiler("O1").compile(text)
        o2 = self._get_compiler("O2").compile(text)
        first_sentence = text.split(".")[0].strip()[:150]
        headline = f"{first_sentence} [{_estimate_tokens(text)} tokens]"
        levels = ContentLevels(
            full=text,
            sections=o1.output,
            bullets=o2.output,
            headline=headline,
            token_counts=(
                _estimate_tokens(text),
                o1.stats.output_tokens,
                o2.stats.output_tokens,
                _estimate_tokens(headline),
            ),
        )
        self._store[packet_id] = levels
        return levels

    def get_level(self, packet_id: str, level: int) -> str:
        levels = self._store.get(packet_id)
        if not levels:
            return ""
        options = [levels.full, levels.sections, levels.bullets, levels.headline]
        return options[min(level, 3)]

    def select_level_for_age(self, turns_ago: int) -> int:
        if turns_ago <= 1: return 0
        if turns_ago <= 3: return 1
        if turns_ago <= 8: return 2
        return 3

    def has(self, packet_id: str) -> bool:
        return packet_id in self._store
