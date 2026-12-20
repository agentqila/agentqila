"""Prompt scoring settings (the "prompt_scoring" key of cc.config.json)."""
from __future__ import annotations

import json
from dataclasses import dataclass, field, fields
from pathlib import Path

ASK_FIRST_MODES = ("off", "shadow", "block", "local")  # local: task readiness R2 (Rust checks only)


@dataclass
class PromptScoringConfig:
    enabled: bool = False
    judge_url: str = "http://localhost:11435"
    judge_model: str = "hf.co/apus-ailab/APUS-OpenJev-v1-4B-GGUF:Q8_0"
    #: Time budget of one clarity judge call per chunk (seconds). The local 4B model needs well over a minute on a long
    #: prompt while the machine is busy; 60 s timed out so often that few prompts were ever scored.
    judge_timeout_s: float = 120.0
    decider_url: str = "http://localhost:8770"
    ask_first: str = "off"
    ask_first_gate_threshold: float = 0.8
    ask_first_threshold: int = 25
    domain_prompts: dict = field(default_factory=dict)
    #: Task readiness R3: an optional HTTP evaluator for Warn async ({api, base_url, model, api_key_env, price_in,
    #: price_out, judge_content}); empty = the local Decider + Ollama. judge_content "on" opts in to sending text.
    readiness_judge: dict = field(default_factory=dict)
    #: Daily evaluator spend cap per workspace (USD), for priced evaluators.
    readiness_daily_cap_usd: float = 1.0

    @classmethod
    def load(cls, path) -> "PromptScoringConfig":
        """Reads cc.config.json; any missing or wrongly typed value falls back to its default."""
        try:
            top = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            top = {}
        raw = top.get("prompt_scoring") if isinstance(top, dict) else None
        if not isinstance(raw, dict):
            raw = {}
        defaults = cls()
        kwargs = {}
        for f in fields(cls):
            if f.name in raw and _valid(raw[f.name], getattr(defaults, f.name)):
                kwargs[f.name] = raw[f.name]
        cfg = cls(**kwargs)
        if cfg.ask_first not in ASK_FIRST_MODES:
            cfg.ask_first = "off"
        return cfg


#: instance setting -> PromptScoringConfig field (Settings > Configuration; env var > UI value > cc.config.json > default)
INSTANCE_FIELDS = {"CC_CLARITY_JUDGE_URL": "judge_url", "CC_CLARITY_JUDGE_MODEL": "judge_model",
                   "CC_CLARITY_JUDGE_TIMEOUT_S": "judge_timeout_s"}


def apply_instance_settings(cfg: "PromptScoringConfig", stored: dict, env: dict) -> list:
    """Overlay the clarity judge's instance settings on `cfg` (Rust resolves; a value still at its registry default leaves
    what cc.config.json said). Returns the fields it changed."""
    from context_compiler import _core
    changed = []
    for name, field_name in INSTANCE_FIELDS.items():
        r = _core.instance_setting_resolve(name, env.get(name), stored.get(name))
        if r["source"] == "default":
            continue
        value = float(r["value"]) if field_name == "judge_timeout_s" else r["value"]
        setattr(cfg, field_name, value)
        changed.append(field_name)
    return changed


def _valid(value, default) -> bool:
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, (int, float)):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if isinstance(default, str):
        return isinstance(value, str)
    if isinstance(default, dict):
        return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())
    return False
