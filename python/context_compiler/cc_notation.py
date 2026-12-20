"""AQ Notation — ultra-compact context encoding that LLMs understand natively.

Inspired by formats LLMs are trained on: DNS, paths, package names, JSON keys.
Uses dots, arrows, brackets, and symbols the LLM already knows.

Notation rules:
  subject.property.value       (object access — like JSON/code)
  subject: val1, val2          (key-value — like YAML)
  A -> B                       (relationship — like graphs)
  [N items]                    (count — like arrays)
  #tag                         (category — like hashtags)
  @location                    (context — like email)
  ~approximate                 (estimate — like math)
  !important                   (emphasis — like markdown)
  ?unknown                     (uncertain — like search)

Examples:
  "LangChain is a framework with 75000 stars created by Harrison Chase in 2022"
  → "LangChain: framework, stars=75k, by=Harrison.Chase@2022"

  "The authentication service in the production environment failed because the database connection timed out"
  → "auth.svc@prod.env: failed, cause=db.conn.timeout"

  "There are approximately 2500 users affected across 5 departments"
  → "affected: ~2.5k users, 5 depts"
"""
from __future__ import annotations
import re
import math


def _shorten_number(n: str) -> str:
    """Shorten numbers: 75000 → 75k, 2500000 → 2.5M."""
    try:
        val = float(n.replace(",", ""))
        if val >= 1_000_000_000:
            return f"{val/1e9:.1f}B".replace(".0B", "B")
        if val >= 1_000_000:
            return f"{val/1e6:.1f}M".replace(".0M", "M")
        if val >= 1_000:
            return f"{val/1e3:.1f}k".replace(".0k", "k")
        return n
    except ValueError:
        return n


def to_notation(text: str) -> str:
    """Convert natural language to AQ Notation.

    Strips English glue, converts to structured dot notation.
    LLMs understand this because it looks like code/config they were trained on.
    """
    if not text or len(text) < 30:
        return text

    result = text

    # Step 1: Shorten numbers
    result = re.sub(r'\b\d{1,3}(?:,\d{3})+\b', lambda m: _shorten_number(m.group()), result)
    result = re.sub(r'\b\d{4,}\b', lambda m: _shorten_number(m.group()), result)

    # Step 2: Convert relationships to arrows
    result = re.sub(r'\b(\w+)\s+(?:is|was)\s+(?:created|built|made|developed|founded)\s+by\s+', r'\1 -> by=', result)
    result = re.sub(r'\b(\w+)\s+(?:depends on|requires|needs)\s+(\w+)', r'\1 -> \2', result)
    result = re.sub(r'\b(\w+)\s+(?:connects to|communicates with)\s+(\w+)', r'\1 -> \2', result)
    result = re.sub(r'\b(\w+)\s+(?:failed|crashed|errored)\s+(?:because|due to)\s+', r'\1: failed, cause=', result)

    # Step 3: Convert "X is a Y" patterns to "X: Y"
    result = re.sub(r'\b(\w+)\s+is\s+(?:a|an|the)\s+(\w+)\b', r'\1: \2', result)

    # Step 4: Convert "with X" / "has X" to property notation
    result = re.sub(r'\bwith\s+(\d[\w.]*)\s+(\w+)', r'\2=\1', result)
    result = re.sub(r'\bhas\s+(\d[\w.]*)\s+(\w+)', r'\2=\1', result)

    # Step 5: Location/context with @
    result = re.sub(r'\bin\s+the\s+(\w+)\s+environment\b', r'@\1.env', result)
    result = re.sub(r'\bin\s+the\s+(\w+)\s+(?:department|dept)\b', r'@\1.dept', result)
    result = re.sub(r'\bin\s+(\w+)\s+(?:region|zone)\b', r'@\1', result)

    # Step 6: Standard abbreviations (tech terms)
    abbreviations = {
        "authentication": "auth",
        "authorization": "authz",
        "configuration": "config",
        "development": "dev",
        "environment": "env",
        "application": "app",
        "database": "db",
        "connection": "conn",
        "production": "prod",
        "infrastructure": "infra",
        "implementation": "impl",
        "approximately": "~",
        "management": "mgmt",
        "department": "dept",
        "information": "info",
        "repository": "repo",
        "service": "svc",
        "services": "svcs",
        "server": "srv",
        "servers": "srvs",
        "function": "fn",
        "parameter": "param",
        "parameters": "params",
        "organization": "org",
        "performance": "perf",
        "notification": "notif",
        "certificate": "cert",
        "permission": "perm",
        "permissions": "perms",
        "transaction": "txn",
        "requirement": "req",
        "requirements": "reqs",
    }
    for verbose, short in sorted(abbreviations.items(), key=lambda x: len(x[0]), reverse=True):
        result = re.sub(r'\b' + re.escape(verbose) + r'\b', short, result, flags=re.IGNORECASE)

    # Step 7: Remove articles and filler
    result = re.sub(r'\b(?:the|a|an)\s+', '', result, flags=re.IGNORECASE)
    result = re.sub(r'\b(?:that|which|who|whom)\s+', '', result, flags=re.IGNORECASE)
    result = re.sub(r'\b(?:is|are|was|were|been|being)\s+', '', result, flags=re.IGNORECASE)
    result = re.sub(r'\b(?:very|really|quite|just|simply|basically)\s+', '', result, flags=re.IGNORECASE)

    # Step 8: Dot notation for compound terms
    result = re.sub(r'(\w+)\s+(\w+)\s+(\w+)\s+(?:service|system|engine|module)\b',
                    r'\1.\2.\3', result, flags=re.IGNORECASE)
    result = re.sub(r'(\w+)\s+(?:service|system|engine|module)\b',
                    r'\1.svc', result, flags=re.IGNORECASE)

    # Step 9: Count notation
    result = re.sub(r'(\d[\d,.kMB]*)\s+(\w+)\s+(?:across|in|over)\s+(\d+)\s+(\w+)',
                    r'\1 \2 / \3 \4', result)

    # Step 10: Clean up
    result = re.sub(r'  +', ' ', result)
    result = re.sub(r'\s+([.,;:!?])', r'\1', result)
    result = re.sub(r'^\s*[.,;]\s*', '', result, flags=re.MULTILINE)
    lines = [l.strip() for l in result.split('\n') if l.strip()]
    result = '\n'.join(lines)

    if len(result) < len(text) * 0.95:
        return result
    return text


def from_notation(notation: str) -> str:
    """Expand AQ Notation back to natural language (best-effort)."""
    if not notation:
        return notation

    result = notation

    # Expand abbreviations
    expansions = {
        "auth": "authentication",
        "authz": "authorization",
        "config": "configuration",
        "dev": "development",
        "env": "environment",
        "app": "application",
        "db": "database",
        "conn": "connection",
        "prod": "production",
        "infra": "infrastructure",
        "impl": "implementation",
        "mgmt": "management",
        "dept": "department",
        "info": "information",
        "repo": "repository",
        "svc": "service",
        "srv": "server",
        "fn": "function",
        "param": "parameter",
        "params": "parameters",
        "org": "organization",
        "perf": "performance",
        "notif": "notification",
        "cert": "certificate",
        "perm": "permission",
        "perms": "permissions",
        "txn": "transaction",
        "req": "requirement",
        "reqs": "requirements",
    }

    for short, verbose in sorted(expansions.items(), key=lambda x: len(x[0]), reverse=True):
        result = re.sub(r'\b' + re.escape(short) + r'\b', verbose, result)

    # Expand @ notation
    result = re.sub(r'@(\w+)\.env', r'in the \1 environment', result)
    result = re.sub(r'@(\w+)\.dept', r'in the \1 department', result)
    result = re.sub(r'@(\w+)', r'in \1', result)

    # Expand arrows
    result = re.sub(r'(\w+)\s*->\s*by=', r'\1 was created by ', result)
    result = re.sub(r'(\w+)\s*->\s*(\w+)', r'\1 requires \2', result)

    # Expand property notation
    result = re.sub(r'(\w+)=(\S+)', r'\1 of \2', result)

    return result
