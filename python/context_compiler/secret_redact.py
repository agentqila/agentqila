"""Redact credentials from text before it is written anywhere persistent.

The guardrail blocks secrets from reaching the model, but the original text is
still stored (cc_content, the proxy's debug log). Without this, a token printed
once by a tool call is stored again on every turn, since Claude Code resends
the whole conversation each time.
"""
from __future__ import annotations

import re

# (kind, pattern, literals): a pattern can only match text containing one of its
# literals, so the regex is skipped when none is present. This keeps redaction cheap
# on the large, secret-free tool output that makes up most of what gets stored.
_PATTERNS = [
    ("anthropic", re.compile(r"sk-ant-[a-z]+\d*-[A-Za-z0-9_\-]{20,}"), ("sk-ant-",)),
    ("openai", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{32,}"), ("sk-",)),
    ("aws", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), ("AKIA",)),
    ("github", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"), ("ghp_", "gho_", "ghu_", "ghs_", "ghr_")),
]

# The value after an auth header name, whatever its format: covers Python
# dict reprs ('Authorization': 'Bearer ...'), JSON and raw "Name: value" lines.
_HEADER = re.compile(
    r"""(?ix)
    (\b(?:authorization|x-api-key|proxy-authorization)['"]?\s*[:=]\s*['"]?)
    (?:bearer\s+|basic\s+)?
    [^\s'",}]+
    """
)


def redact_secrets(text: str) -> str:
    """Replace API keys, tokens and auth header values with a marker."""
    if not text:
        return text
    for kind, rx, literals in _PATTERNS:
        if any(lit in text for lit in literals):
            text = rx.sub(f"[REDACTED:{kind}]", text)
    # Case-insensitive header names: str.lower() is an exact prefilter for ASCII text only
    # (the regex's Unicode case folding differs), so non-ASCII text always takes the regex.
    if text.isascii():
        low = text.lower()
        if "authorization" not in low and "x-api-key" not in low:
            return text
    return _HEADER.sub(lambda m: m.group(1) + "[REDACTED:auth]", text)
