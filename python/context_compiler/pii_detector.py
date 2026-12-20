"""Lightweight PII type detector — identifies what types of PII are present."""
from __future__ import annotations
import re
from dataclasses import dataclass


@dataclass
class PIIDetection:
    pii_type: str       # email, phone, ssn, credit_card, api_key, ip_address
    matched: str        # the matched text
    start: int          # character offset
    end: int


PII_PATTERNS = [
    ("email", re.compile(r'\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b')),
    ("phone", re.compile(r'\b(?:\+?1[-.\s]?)?\(?[2-9]\d{2}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b')),
    ("phone_intl", re.compile(r'\b\+[1-9]\d{6,14}\b')),
    ("ssn", re.compile(r'\b\d{3}-\d{2}-\d{4}\b')),
    ("credit_card", re.compile(r'\b(?:\d[ -]*?){13,19}\b')),
    ("ip_address", re.compile(r'\b(?:25[0-5]|2[0-4]\d|[01]?\d\d?)(?:\.(?:25[0-5]|2[0-4]\d|[01]?\d\d?)){3}\b')),
    ("aws_key", re.compile(r'\bAKIA[0-9A-Z]{16}\b')),
    ("github_token", re.compile(r'\bghp_[a-zA-Z0-9]{36}\b')),
    ("openai_key", re.compile(r'\bsk-[a-zA-Z0-9]{20,}\b')),
    ("generic_secret", re.compile(r'(?i)(?:password|secret|token|api_key)\s*[=:]\s*["\'][^"\']{4,}["\']')),
]


def detect_pii(text: str) -> list[PIIDetection]:
    """Detect all PII in text with types and positions."""
    results = []
    for pii_type, pattern in PII_PATTERNS:
        for m in pattern.finditer(text):
            results.append(PIIDetection(
                pii_type=pii_type,
                matched=m.group(),
                start=m.start(),
                end=m.end(),
            ))
    # Sort by position
    results.sort(key=lambda d: d.start)
    return results


def get_pii_types(text: str) -> list[str]:
    """Get unique PII types found in text."""
    detections = detect_pii(text)
    return sorted(set(d.pii_type for d in detections))


def highlight_pii(text: str) -> str:
    """Return text with PII wrapped in [TYPE: value] markers for display."""
    detections = detect_pii(text)
    if not detections:
        return text
    # Build highlighted text from right to left to preserve offsets
    result = text
    for d in reversed(detections):
        result = result[:d.start] + f"[{d.pii_type.upper()}: {d.matched}]" + result[d.end:]
    return result
