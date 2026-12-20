"""Semantic Shorthand — exploit LLM's human-like text understanding for compression.

LLMs understand abbreviations, truncated words, and missing vowels just like humans.
This module applies safe shorthand transformations that the LLM reads perfectly.

Levels:
  - light: standard abbreviations only (dev, env, config, auth)
  - moderate: + truncate long words + remove articles
  - aggressive: + remove vowels from common words
"""
from __future__ import annotations
import re


# Standard abbreviations every LLM understands
ABBREVIATIONS = {
    # Tech (every LLM trained on StackOverflow/GitHub)
    "development": "dev",
    "environment": "env",
    "configuration": "config",
    "authentication": "auth",
    "authorization": "authz",
    "documentation": "docs",
    "implementation": "impl",
    "application": "app",
    "applications": "apps",
    "infrastructure": "infra",
    "information": "info",
    "repository": "repo",
    "repositories": "repos",
    "directory": "dir",
    "directories": "dirs",
    "function": "fn",
    "functions": "fns",
    "parameter": "param",
    "parameters": "params",
    "argument": "arg",
    "arguments": "args",
    "variable": "var",
    "variables": "vars",
    "database": "db",
    "databases": "dbs",
    "administrator": "admin",
    "administration": "admin",
    "specification": "spec",
    "specifications": "specs",
    "dependency": "dep",
    "dependencies": "deps",
    "production": "prod",
    "demonstration": "demo",
    "temporary": "tmp",
    "utility": "util",
    "utilities": "utils",
    "library": "lib",
    "libraries": "libs",
    "maximum": "max",
    "minimum": "min",
    "average": "avg",
    "reference": "ref",
    "references": "refs",
    "operation": "op",
    "operations": "ops",
    "executable": "exec",
    "allocation": "alloc",
    "initialization": "init",
    "synchronization": "sync",
    "communication": "comm",
    "connection": "conn",
    "connections": "conns",
    "transaction": "txn",
    "transactions": "txns",
    "permission": "perm",
    "permissions": "perms",
    "certificate": "cert",
    "certificates": "certs",
    "generation": "gen",
    "evaluation": "eval",
    "notification": "notif",
    "notifications": "notifs",
    "destination": "dest",
    "organization": "org",
    "organizations": "orgs",
    "modification": "mod",
    "attribute": "attr",
    "attributes": "attrs",
    "properties": "props",
    "expression": "expr",
    "continuous": "cont",
    "integration": "integ",
    "deployment": "deploy",
    "kubernetes": "k8s",
    "management": "mgmt",
    "requirement": "req",
    "requirements": "reqs",
    "performance": "perf",
    "optimization": "optim",
    "description": "desc",
    "subscription": "sub",
    "subscriptions": "subs",
    "distribution": "distro",
    "comparison": "cmp",
    "combination": "combo",
    "experiment": "exp",
    "experiments": "exps",
    "calculation": "calc",
    "calculations": "calcs",
    "architecture": "arch",
    "microservices": "microsvc",
    "approximately": "~",
    "approximately": "~",

    # Business
    "management": "mgmt",
    "department": "dept",
    "government": "govt",
    "international": "intl",
    "established": "est",
    "manufacturing": "mfg",
    "professional": "prof",
    "association": "assoc",
    "incorporated": "inc",
    "corporation": "corp",
    "headquarters": "HQ",
    "representative": "rep",
    "representatives": "reps",
    "executive": "exec",
    "assistance": "assist",

    # Common
    "because": "bc",
    "without": "w/o",
    "something": "sth",
    "everything": "everything",
    "regarding": "re:",
    "between": "btwn",
    "through": "thru",
    "example": "ex",
    "number": "num",
    "numbers": "nums",
    "version": "ver",
    "message": "msg",
    "messages": "msgs",
    "response": "resp",
    "responses": "resps",
    "address": "addr",
    "addresses": "addrs",
    "previous": "prev",
    "following": "next",
    "different": "diff",
    "available": "avail",
    "necessary": "needed",
    "additional": "extra",
    "significant": "major",
    "temperature": "temp",
    "alternative": "alt",
    "alternatives": "alts",
    "recommend": "rec",
    "recommended": "rec'd",
    "continue": "cont",
    "continued": "cont'd",
    "received": "rec'd",
    "original": "orig",
    "standard": "std",
    "standards": "stds",
    "technical": "tech",
    "technology": "tech",
    "typically": "usually",
    "currently": "now",
    "immediately": "now",
    "previously": "before",
    "subsequently": "then",
    "frequently": "often",
    "occasionally": "sometimes",
    "approximately": "~",
    "specifically": "esp",
    "particularly": "esp",
}

# Articles and filler words safe to remove (LLM infers them)
REMOVABLE_WORDS = {
    "the", "a", "an",
    "very", "really", "quite", "rather", "somewhat",
    "just", "simply", "basically", "essentially", "actually", "literally",
    "however", "therefore", "furthermore", "moreover", "nevertheless",
    "accordingly", "consequently",
}


def compress_shorthand(text: str, level: str = "moderate") -> str:
    """Apply semantic shorthand compression.

    Levels:
      light: standard abbreviations only
      moderate: + remove articles + truncate 12+ char words
      aggressive: + remove filler words + vowel reduction on long words
    """
    if not text or len(text) < 20:
        return text

    result = text

    # Level 1: Standard abbreviations (always safe)
    for verbose, short in sorted(ABBREVIATIONS.items(), key=lambda x: len(x[0]), reverse=True):
        pattern = re.compile(r'\b' + re.escape(verbose) + r'\b', re.IGNORECASE)
        result = pattern.sub(short, result)

    if level in ("moderate", "aggressive"):
        # Level 2: Remove articles
        result = re.sub(r'\b(?:the|a|an)\s+', '', result, flags=re.IGNORECASE)

        # Level 2: Truncate very long words (12+ chars) not already abbreviated
        words = result.split()
        new_words = []
        for w in words:
            if len(w) > 12 and w.isalpha() and w.lower() not in ABBREVIATIONS.values():
                new_words.append(w[:8])  # keep first 8 chars
            else:
                new_words.append(w)
        result = ' '.join(new_words)

    if level == "aggressive":
        # Level 3: Remove filler words
        for filler in REMOVABLE_WORDS:
            result = re.sub(r'\b' + re.escape(filler) + r'\b\s*', '', result, flags=re.IGNORECASE)

        # Level 3: Remove vowels from words 6+ chars (keep first char)
        words = result.split()
        new_words = []
        for w in words:
            if len(w) >= 6 and w.isalpha():
                # Keep first char + consonants
                shortened = w[0] + re.sub(r'[aeiouAEIOU]', '', w[1:])
                if len(shortened) < len(w) * 0.85:  # only if meaningful savings
                    new_words.append(shortened)
                else:
                    new_words.append(w)
            else:
                new_words.append(w)
        result = ' '.join(new_words)

    # Clean up
    result = re.sub(r'  +', ' ', result)
    result = re.sub(r'\s+([.,;:!?])', r'\1', result)

    # Only return if actually shorter
    if len(result) < len(text) * 0.97:
        return result
    return text


def estimate_savings(text: str) -> dict:
    """Estimate savings at each shorthand level."""
    if not text:
        return {"light": 0, "moderate": 0, "aggressive": 0}

    orig_len = len(text)
    return {
        "light": round((1 - len(compress_shorthand(text, "light")) / orig_len) * 100, 1),
        "moderate": round((1 - len(compress_shorthand(text, "moderate")) / orig_len) * 100, 1),
        "aggressive": round((1 - len(compress_shorthand(text, "aggressive")) / orig_len) * 100, 1),
    }
