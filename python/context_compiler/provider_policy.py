"""Provider/client policy for one request (Rust cc-policy via _core.policy_resolve).

Later phases read their switches from the returned dict: auto_cache,
cache_pricing, history_byte_stable, model_routing, pii_redaction, secrets_block.
Fail-open: if the native call is missing or fails, a conservative fallback is
returned (everything off except history_byte_stable and the two safety rules,
which stay on) with the reason in "warnings".
"""
from __future__ import annotations

import json
from typing import Any, Iterable

RULES = ("cache_pricing", "history_byte_stable", "reminder_extraction", "compact_advice",
         "handoff_tracking", "ask_first", "auto_cache", "model_routing", "pii_redaction", "secrets_block")

# Rules that keep their protective default when the policy is unavailable.
_SAFE_WHEN_UNKNOWN = ("history_byte_stable", "pii_redaction", "secrets_block")


def _fallback(model: str, reason: str) -> dict:
    return {"provider": "generic", "client": "unknown", "model": model,
            "rules": {r: r in _SAFE_WHEN_UNKNOWN for r in RULES}, "modes": {"auto_cache": "off"},
            "pricing": None, "warnings": [f"policy unavailable: {reason}"]}


def resolve_policy(model: str, path: str, headers: Iterable, system_prefix: str = "",
                   overrides: Any = None) -> dict:
    """Policy dict for one request. Never raises (except KeyboardInterrupt/SystemExit)."""
    try:
        from context_compiler._core import policy_resolve
        pairs = [(str(k), str(v)) for k, v in headers]
        return json.loads(policy_resolve(model or "", path or "", pairs, (system_prefix or "")[:400],
                                         json.dumps(overrides)))
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as e:  # pyo3 PanicException derives from BaseException
        return _fallback(model or "", type(e).__name__)


def policy_on(policy: dict | None, rule: str) -> bool:
    """Whether `rule` is on in a policy dict; False for anything malformed."""
    try:
        return bool(((policy or {}).get("rules") or {}).get(rule, False))
    except Exception:
        return False
