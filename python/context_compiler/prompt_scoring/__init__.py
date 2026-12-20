"""Prompt scoring and the ask-first check (see docs/superpowers/specs/2026-10-09-prompt-scoring-design.md).

Names are imported lazily so `prompt_scoring.config` can be loaded without the
optional dependencies (httpx, psycopg) or a `_core` that has the prompt functions."""
from importlib import import_module

_EXPORTS = {
    "PromptScoringConfig": "config",
    "DeciderGate": "judges", "JudgeUnavailable": "judges", "OllamaJudge": "judges",
    "PromptScoring": "service", "effectiveness_score": "service",
    "AskFirst": "ask_first", "Verdict": "ask_first",
}
__all__ = list(_EXPORTS)


def __getattr__(name):
    if name not in _EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(f"{__name__}.{_EXPORTS[name]}"), name)
