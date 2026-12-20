"""Shorthand Ledger — tracks which abbreviations AQ applied vs user-provided.

Only expands abbreviations that AQ introduced, not ones the user typed themselves.

Usage:
    ledger = ShorthandLedger()

    # Compress user input — ledger records what was abbreviated
    compressed, = ledger.compress("check the development environment configuration")
    # → "check the dev env config"
    # ledger knows: dev←development, env←environment, config←configuration

    # LLM responds with abbreviations
    response = "the auth config is in the env file"

    # Expand only AQ's abbreviations (not user's original ones)
    expanded = ledger.expand_response(response)
    # → "the auth configuration is in the environment file"
    # "auth" NOT expanded because user didn't write "authentication"
    # "config" expanded because AQ compressed "configuration"
    # "env" expanded because AQ compressed "environment"
"""
from __future__ import annotations
import re


class ShorthandLedger:
    """Tracks which abbreviations AQ applied per session."""

    def __init__(self):
        self._applied: dict[str, str] = {}  # abbreviation → original word
        self._user_abbreviations: set[str] = set()  # abbreviations user already used

        # Load shorthand entries
        try:
            from context_compiler._core import shorthand_compress, shorthand_expand
            self._rust_compress = shorthand_compress
            self._rust_expand = shorthand_expand
            self._has_rust = True
        except ImportError:
            self._has_rust = False

    def compress(self, text: str) -> str:
        """Compress text and record which abbreviations were applied."""
        if not self._has_rust or not text:
            return text

        # Detect abbreviations already in user's text
        from context_compiler.shorthand import ABBREVIATIONS
        text_words = set(text.lower().split())
        for abbrev in ABBREVIATIONS.values():
            if abbrev.lower() in text_words:
                self._user_abbreviations.add(abbrev.lower())

        # Compress
        compressed = self._rust_compress(text)

        # Diff to find what was abbreviated
        orig_words = text.lower().split()
        comp_words = compressed.lower().split()

        # Build mapping of what changed
        for verbose, abbrev in ABBREVIATIONS.items():
            if verbose.lower() in text.lower() and abbrev.lower() in compressed.lower():
                if abbrev.lower() not in self._user_abbreviations:
                    self._applied[abbrev.lower()] = verbose.lower()

        return compressed

    def expand_response(self, response: str) -> str:
        """Expand only abbreviations that AQ compressed (not user-provided ones)."""
        if not response or not self._applied:
            return response

        result = response
        # Sort by abbreviation length descending to avoid substring issues
        for abbrev, full in sorted(self._applied.items(), key=lambda x: len(x[0]), reverse=True):
            pattern = re.compile(r'\b' + re.escape(abbrev) + r'\b', re.IGNORECASE)
            result = pattern.sub(full, result)

        return result

    def reset(self):
        """Clear the ledger for a new session."""
        self._applied.clear()
        self._user_abbreviations.clear()

    @property
    def applied_count(self) -> int:
        return len(self._applied)

    @property
    def applied_abbreviations(self) -> dict[str, str]:
        return dict(self._applied)

    @property
    def user_abbreviations(self) -> set[str]:
        return set(self._user_abbreviations)
