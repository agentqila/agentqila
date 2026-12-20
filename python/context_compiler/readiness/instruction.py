"""Instruction identity (task readiness B2), a thin wrapper over the Rust prompt extraction.

- version: the user prompt's hash from `_core.prompt_extract` (blake3 of the reminder-stripped typed text, 16 hex),
  so an edit or regeneration of the same turn is a new version and a resend of the same text is the same version.
- key: `_core.prompt_version("instruction", conversation \0 user_index)`: the conversation and the message index of
  the typed prompt (`user_index`, cc-observe extract.rs). The same turn edited keeps its key; a later turn has another.
"""
from __future__ import annotations

import json
from typing import Optional


def identity(conversation_id: str, prompts: Optional[dict]) -> Optional[tuple]:
    """(instruction_key, instruction_version), or None when the request has no typed prompt or the native extension
    predates `user_index` (then no readiness row is written)."""
    if not prompts or not prompts.get("user") or prompts.get("user_index") is None:
        return None
    from context_compiler._core import prompt_version
    key = json.loads(prompt_version("instruction", f"{conversation_id}\0{int(prompts['user_index'])}"))["hash"]
    return key, prompts["user"]["hash"]
