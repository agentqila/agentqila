"""Multi-model compression profiles.

Different models handle compressed text differently:
- Large models (GPT-4o, Claude Opus) understand aggressive compression well
- Small models (GPT-4o-mini, Haiku) need gentler compression to maintain quality
- Local models (Ollama) vary widely

Profiles define compression strategy per model capability tier.
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Dict, Optional


@dataclass
class CompressionProfile:
    """Compression configuration for a model capability tier."""
    name: str
    description: str
    # Compression settings
    level: str                    # O0, O1, O2, O3
    dict_compress: bool           # Use dictionary compression
    shorthand_level: str          # "light", "moderate", "aggressive", "none"
    max_compression_ratio: float  # Don't compress beyond this (quality guard)
    min_quality: float            # Minimum quality score to accept
    # Context management
    context_reserve_pct: float    # Reserve this % of window for responses
    system_prompt_budget_pct: float  # Max % of window for system prompt
    # Features
    dedup: bool
    progressive: bool             # Progressive summarization for old context
    cache_alignment: bool         # Align for prompt caching


# Pre-defined profiles
PROFILES: Dict[str, CompressionProfile] = {
    "frontier": CompressionProfile(
        name="frontier",
        description="Large frontier models (GPT-4o, Claude Opus/Sonnet, Gemini Pro) — aggressive compression OK",
        level="O2",
        dict_compress=True,
        shorthand_level="aggressive",
        max_compression_ratio=0.3,  # Can compress to 30% of original
        min_quality=0.85,
        context_reserve_pct=25.0,
        system_prompt_budget_pct=15.0,
        dedup=True,
        progressive=True,
        cache_alignment=True,
    ),
    "mid": CompressionProfile(
        name="mid",
        description="Mid-tier models (GPT-4o-mini, Claude Haiku, Gemini Flash) — moderate compression",
        level="O1",
        dict_compress=True,
        shorthand_level="moderate",
        max_compression_ratio=0.5,  # Don't go below 50%
        min_quality=0.92,
        context_reserve_pct=30.0,
        system_prompt_budget_pct=10.0,
        dedup=True,
        progressive=False,
        cache_alignment=True,
    ),
    "small": CompressionProfile(
        name="small",
        description="Small/local models (Ollama, Phi, Gemma) — gentle compression only",
        level="O1",
        dict_compress=True,
        shorthand_level="light",
        max_compression_ratio=0.7,  # Very conservative
        min_quality=0.96,
        context_reserve_pct=35.0,
        system_prompt_budget_pct=8.0,
        dedup=True,
        progressive=False,
        cache_alignment=False,
    ),
    "none": CompressionProfile(
        name="none",
        description="No compression — passthrough mode for debugging",
        level="O0",
        dict_compress=False,
        shorthand_level="none",
        max_compression_ratio=1.0,
        min_quality=1.0,
        context_reserve_pct=20.0,
        system_prompt_budget_pct=20.0,
        dedup=False,
        progressive=False,
        cache_alignment=False,
    ),
}

# Model -> profile mapping
MODEL_PROFILE_MAP: Dict[str, str] = {
    # Frontier
    "gpt-4o": "frontier",
    "gpt-4-turbo": "frontier",
    "gpt-4.1": "frontier",
    "o3": "frontier",
    "o4-mini": "frontier",
    "claude-opus": "frontier",
    "claude-opus-4-20250514": "frontier",
    "claude-sonnet": "frontier",
    "claude-sonnet-4-20250514": "frontier",
    "gemini-2.5-pro": "frontier",
    # Mid
    "gpt-4o-mini": "mid",
    "gpt-4.1-mini": "mid",
    "gpt-4.1-nano": "mid",
    "o3-mini": "mid",
    "claude-haiku": "mid",
    "claude-haiku-3.5": "mid",
    "gemini-2.5-flash": "mid",
    "gemini-2.0-flash": "mid",
    # Small/local
    "ollama": "small",
    "local": "small",
    "phi": "small",
    "gemma": "small",
    "llama": "small",
}


def get_profile(model: str) -> CompressionProfile:
    """Get compression profile for a model. Fuzzy matches."""
    if model in MODEL_PROFILE_MAP:
        return PROFILES[MODEL_PROFILE_MAP[model]]
    # Fuzzy match
    model_lower = model.lower()
    for key, profile_name in MODEL_PROFILE_MAP.items():
        if key in model_lower or model_lower in key:
            return PROFILES[profile_name]
    # Default to mid tier
    return PROFILES["mid"]


def get_profile_by_name(name: str) -> CompressionProfile:
    """Get profile by tier name."""
    return PROFILES.get(name, PROFILES["mid"])


def list_profiles() -> list:
    """List all available profiles."""
    return [{"name": p.name, "description": p.description, "level": p.level} for p in PROFILES.values()]


def suggest_profile(model: str, context_window: int = 128000, avg_quality: float = 1.0) -> str:
    """Suggest best profile based on model + observed quality."""
    base = get_profile(model)
    # If quality is dropping, suggest less aggressive compression
    if avg_quality < 0.9 and base.name == "frontier":
        return "mid"
    if avg_quality < 0.85:
        return "small"
    return base.name
