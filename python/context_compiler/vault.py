"""Deterministic PII tokenization + a reversible vault.

Pairs with `SafetyScanner`'s one-way redaction (see `guardrails/`): that
path destroys the original value. This path is for the opposite need —
send a stand-in to an LLM, get a stand-in back in its response, then
substitute the real value back in before a human reads it. The token for a
given value is always the same (same key, same value -> same token), so
the LLM can still reason about identity/coreference ("this token appears
three times") without ever seeing the real value.

Two separate keys, on purpose:
- `CC_VAULT_KEY` derives the deterministic token (`_core.tokenize_pii`) —
  one-way, a MAC, never used to decrypt anything.
- `CC_ENCRYPTION_KEY` is the existing AES-256-GCM key (`_core.encrypt`/
  `_core.decrypt`) used only to store the original value at rest,
  reversibly, in the vault.

`PiiVault.detokenize` only reverses tokens *this instance* has seen via
`tokenize` (or that were preloaded into its `store`) — it has no way to
invert a token it never minted.
"""
from __future__ import annotations
import logging
import os
import re
from pathlib import Path
from typing import Any, Optional, Tuple

from context_compiler._core import (
    restore_text as _restore_text,
    tokenize_pii as _tokenize_pii,
    tokenize_pii_fpt as _tokenize_pii_fpt,
    scan_and_tokenize as _scan_and_tokenize,
    encrypt,
    decrypt,
)


logger = logging.getLogger("context_compiler.vault")

#: Every PII type the scanner detects (cc_safety::patterns::built_in_pii_patterns).
ALL_PII_TYPES = ("email", "phone_us", "phone_intl", "ssn", "credit_card", "ipv4")
#: Coding clients (Claude Code): phone and IPv4 patterns match constants, versions and 127.0.0.1 in code
#: (cc_safety::restore::DEFAULT_VAULT_TYPES).
CODING_PII_TYPES = ("email", "ssn", "credit_card")
KEY_PATH_ENV = "CC_VAULT_KEY_PATH"


def default_vault_key_path() -> Path:
    env = os.environ.get(KEY_PATH_ENV, "").strip()
    return Path(env) if env else Path.home() / ".context-compiler" / "vault.key"


def request_vault_key() -> Tuple[Optional[str], str]:
    """(64-hex key or None, where it came from) for the proxy's request vault.

    `CC_VAULT=0` turns the vault off. `CC_VAULT_KEY` (64 hex) wins; otherwise the key file
    (`CC_VAULT_KEY_PATH`, default ~/.context-compiler/vault.key) is read or created owner-only, the way the
    telemetry and handoff keys are. Without a usable key the vault is off and the proxy says so."""
    if os.environ.get("CC_VAULT", "").strip() == "0":
        return None, "off (CC_VAULT=0)"
    env = os.environ.get("CC_VAULT_KEY", "").strip()
    if env:
        if re.fullmatch(r"[0-9a-fA-F]{64}", env):
            return env.lower(), "CC_VAULT_KEY"
        logger.warning("CC_VAULT_KEY is not 64 hex characters: the PII vault is off")
        return None, "off (CC_VAULT_KEY invalid)"
    from context_compiler.telemetry_guard import load_or_create_key
    path = default_vault_key_path()
    key = load_or_create_key(path)
    if key is None:
        return None, f"off (key file {path} unusable)"
    return key.hex(), f"key file {path}"


def vault_types_for(client: Optional[str]) -> Tuple[str, ...]:
    """PII types the request vault tokenizes for a client: `CC_VAULT_TYPES` (comma list) when set, else the coding
    set for Claude Code and every type for other clients."""
    env = [t.strip() for t in os.environ.get("CC_VAULT_TYPES", "").split(",") if t.strip()]
    if env:
        return tuple(t for t in env if t in ALL_PII_TYPES)
    return CODING_PII_TYPES if client == "claude_code" else ALL_PII_TYPES


class PiiVault:
    """Tokenize PII deterministically, and detokenize it back later.

    `store` defaults to a plain in-memory dict (token -> AES-GCM ciphertext
    of the original value), which is enough for a single long-lived
    process (e.g. `proxy/cc_proxy.py`'s module-level singletons). Pass any
    object implementing `__contains__`, `__setitem__`, `get`, and `keys`
    for persistence across restarts/processes — see `PostgresVaultStore`
    below.
    """

    def __init__(self, vault_key: Optional[str] = None, store: Optional[Any] = None):
        self._vault_key = vault_key or os.environ.get("CC_VAULT_KEY", "")
        if len(self._vault_key) != 64:
            raise ValueError(
                "CC_VAULT_KEY must be 64 hex characters (32 bytes) — "
                "set the env var or pass vault_key explicitly."
            )
        self._store: Any = store if store is not None else {}

    def tokenize(self, pii_type: str, value: str) -> str:
        """Return the deterministic token for `value` (`TYPE_<hex>` shape),
        remembering how to reverse it. Calling this again with the same
        `value` returns the same token without writing to the store a
        second time."""
        token = _tokenize_pii(pii_type, value, self._vault_key)
        if token not in self._store:
            self._store[token] = encrypt(value)
        return token

    def tokenize_fpt(self, pii_type: str, value: str) -> str:
        """Format-preserving variant of `tokenize`: the token has the same
        length and character-class shape as `value` (an SSN tokenizes to
        something still shaped like `###-##-####`, an email to something
        still shaped like `name@domain.tld`) instead of the `TYPE_hex`
        shape — for sending to systems that validate the field's format.
        Reversed the same way, through `detokenize`."""
        token = _tokenize_pii_fpt(pii_type, value, self._vault_key)
        if token not in self._store:
            self._store[token] = encrypt(value)
        return token

    def tokenize_text(self, text: str, format_preserving: bool = True) -> str:
        """Scan `text` for PII and replace every match with a deterministic
        token in one pass (`_core.scan_and_tokenize`), storing each
        `token -> encrypted(value)` pair so `detokenize` can reverse them
        later. Text with no PII is returned unchanged. Secrets are left
        untouched — see the Rust doc comment on `scan_and_tokenize` for why
        (the existing `on_secrets="block"` guardrail needs to see them)."""
        tokenized, pairs = _scan_and_tokenize(text, self._vault_key, format_preserving)
        for token, value in pairs:
            if token not in self._store:
                self._store[token] = encrypt(value)
        return tokenized

    def detokenize(self, text: str) -> str:
        """Replace every known token in `text` with its original value.
        A token this vault never minted (or whose entry was evicted) is
        left as-is — detokenization never raises on unknown input.

        Matches on the literal token strings this vault has minted (via
        `tokenize`/`tokenize_fpt`) rather than a fixed regex: format
        -preserving tokens (`tokenize_fpt`) have no distinctive shape to
        pattern-match on — they're deliberately indistinguishable from
        real data — so only "is this exact string a token I minted?"
        works for both token kinds uniformly.
        """
        return self.detokenize_with_stats(text)[0]

    def detokenize_with_stats(self, text: str) -> Tuple[str, dict]:
        """`detokenize` plus counts: `restored`, `unresolved` (`TYPE_<hex>` tokens it never minted) and
        `undecryptable` (entries whose ciphertext no longer decrypts, e.g. after a key rotation). An undecryptable
        token stays as the token; it is never replaced with anything else. Matching is Rust
        (`cc_safety::restore`); this only decrypts the entries."""
        pairs, bad = [], 0
        for token in self._store.keys():
            ciphertext = self._store.get(token)
            if ciphertext is None:
                continue
            try:
                pairs.append((token, decrypt(ciphertext)))
            except Exception:
                bad += 1
        if bad:
            logger.warning("vault: %d entr%s could not be decrypted; those tokens stay as tokens",
                           bad, "y" if bad == 1 else "ies")
        out, restored, unresolved = _restore_text(text, pairs)
        return out, {"restored": restored, "unresolved": unresolved, "undecryptable": bad}


def vault_conversation_id(workspace: Optional[str], conversation_id: str) -> str:
    """The `cc_pii_vault.conversation_id` of a vault scope in `workspace` (C3 R3 SO24): `<workspace_id>/<scope>` in
    shared mode, so one workspace's restore never reads a token another workspace minted (and the tenant role sees a
    workspace's rows by that prefix); the scope as is in local mode (workspace "": today's rows, unchanged)."""
    ws = str(workspace or "")
    return f"{ws}/{conversation_id}" if ws else conversation_id


class PostgresVaultStore:
    """`PiiVault` store backed by `cc_pii_vault`, scoped to one
    `conversation_id` (per the schema.sql comment on that table: keeping
    conversations' minted tokens apart means `detokenize` on one
    conversation's response can never reverse a token minted by a
    different one).

    Built from any object exposing `vault_put`/`vault_contains`/
    `vault_get`/`vault_keys` (`PostgresSink`'s own signature) rather than
    importing `PostgresSink` directly, so this module doesn't require
    psycopg to be installed just to define the class.
    """

    def __init__(self, sink: Any, conversation_id: str, fallback: Optional[str] = None):
        """`fallback`: a scope `get` also reads for a token this one lacks (read-only: a workspace's restore reads
        rows written before SO24's prefix, which belong to no workspace; writes and `keys` stay in this scope)."""
        self._sink = sink
        self._conversation_id = conversation_id
        self._fallback = fallback if fallback and fallback != conversation_id else None

    @property
    def conversation_id(self) -> str:
        return self._conversation_id

    def for_workspace(self, workspace: Optional[str]) -> "PostgresVaultStore":
        """This scope inside `workspace` (`vault_conversation_id`); itself for workspace "" (local mode)."""
        if not workspace:
            return self
        return PostgresVaultStore(self._sink, vault_conversation_id(workspace, self._conversation_id))

    @classmethod
    def restoring(cls, sink: Any, conversation_id: str, workspace: Optional[str]) -> "PostgresVaultStore":
        """The store a restore of `workspace`'s row reads: that workspace's scope, then the unprefixed legacy rows
        (never another workspace's). Workspace None / "" (local mode, an unattributed row): the legacy scope only."""
        if not workspace:
            return cls(sink, conversation_id)
        return cls(sink, vault_conversation_id(workspace, conversation_id), fallback=conversation_id)

    def __contains__(self, token: str) -> bool:
        return self._sink.vault_contains(self._conversation_id, token)

    def __setitem__(self, token: str, encrypted_value: str) -> None:
        self._sink.vault_put(self._conversation_id, token, encrypted_value)

    def get(self, token: str, default: Optional[str] = None) -> Optional[str]:
        value = self._sink.vault_get(self._conversation_id, token)
        if value is None and self._fallback is not None:
            value = self._sink.vault_get(self._fallback, token)
        return value if value is not None else default

    def keys(self):
        return self._sink.vault_keys(self._conversation_id)


__all__ = ["ALL_PII_TYPES", "CODING_PII_TYPES", "PiiVault", "PostgresVaultStore", "request_vault_key",
           "vault_conversation_id", "vault_types_for"]
