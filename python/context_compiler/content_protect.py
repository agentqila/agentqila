"""The gate for text written to storage: stored content pairs, the proxy debug log.

The decision is Rust (`cc_safety::storage::protect_for_storage` via `_core.safety_protect_for_storage`): secrets are
always replaced one-way; PII is replaced one-way, or by keyed vault tokens when a vault is configured. This module
only does the I/O around it — the minted (token, value) pairs go into the vault encrypted by Rust `_core.encrypt` —
and fails closed: if the vault cannot take the values the pair is stored redacted instead; if the Rust gate itself
fails, nothing is stored. The raw original is never returned for storage.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple

from context_compiler import _core

logger = logging.getLogger(__name__)

CONTENT_VAULT_SCOPE = "cc_content"  # cc_pii_vault.conversation_id for tokens minted by content storage
REDACTION_FAILED = "[unavailable: redaction failed]"
_TOKEN_RE = re.compile(r"\b[A-Z][A-Z0-9_]*_[0-9a-f]{12}\b")


@dataclass(frozen=True)
class ProtectedPair:
    """A content pair made safe to store."""

    original: str
    compressed: str
    protection: str  # "redacted" | "tokenized" | "encrypted" | "sealed"
    restorable: bool  # the vault gives back the exact original


def _is_panic(e: BaseException) -> bool:
    """A Rust panic surfaced by pyo3 (`PanicException` derives from BaseException, so `except Exception` misses it).
    Matched by name so KeyboardInterrupt / SystemExit are never swallowed."""
    return type(e).__name__ == "PanicException"


class RestoreError(Exception):
    """A restore was refused; `reason` is a short machine-readable code."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def protect_text(text: str, *, strict: bool = False) -> str:
    """One-way: PII and secrets replaced by placeholders. Never raises; on failure returns REDACTION_FAILED, unless
    `strict`, where the failure propagates (for callers that overwrite stored data and must not write the marker)."""
    if not text:
        return text
    try:
        return _core.safety_protect_for_storage(text, None)[0]
    except BaseException as e:
        if not (isinstance(e, Exception) or _is_panic(e)):
            raise
        logger.warning("redaction failed (%s): text withheld", type(e).__name__)
        if strict:
            raise
        return REDACTION_FAILED


def _protect(original: str, compressed: str, key: Optional[str], store: Any) -> ProtectedPair:
    """Run the Rust gate on both texts, then encrypt each minted (token, value) pair into `store`.

    If encryption fails part-way, earlier ciphertexts stay in the store. That is harmless: they are ciphertext only
    and the tokens are deterministic, so a later retry writes the same entries. The caller then falls back to
    redaction, so nothing referencing them is stored.
    """
    o = _core.safety_protect_for_storage(original, key)
    c = o if compressed == original else _core.safety_protect_for_storage(compressed, key)
    if key is not None:
        for token, value in list(o[2]) + list(c[2]):
            if token not in store:
                store[token] = _core.encrypt(value)
    return ProtectedPair(original=o[0], compressed=c[0], protection=o[1], restorable=bool(o[4] and c[4]))


def protect_pair(original: str, compressed: str, *, vault_key: Optional[str] = None,
                 vault_store: Any = None, mode: str = "standard") -> Optional[ProtectedPair]:
    """The storable form of a content pair, or None when it must not be stored (the Rust gate failed).
    Standard: tokenized when both `vault_key` and `vault_store` are given and the vault can encrypt; redacted
    otherwise. Encrypted / Sealed (content privacy modes, `privacy_mode`): ciphertext only / a length-and-hash view
    only, no vault entry minted, never restorable; Encrypted without CC_ENCRYPTION_KEY stores nothing (None).
    `vault_store` needs `in`, `[]=` and `.get` (as `vault.PostgresVaultStore` has). Never returns the raw text."""
    if mode != "standard":
        from context_compiler import privacy_mode
        out = privacy_mode.protect_pair(original, compressed, mode, vault_key=vault_key)
        return None if out is None else ProtectedPair(original=out[0], compressed=out[1], protection=out[2],
                                                      restorable=False)
    key = vault_key if (vault_key and vault_store is not None) else None
    if key is not None:
        try:
            return _protect(original, compressed, key, vault_store)
        except BaseException as e:
            if not (isinstance(e, Exception) or _is_panic(e)):
                raise
            logger.warning("content vault unavailable (%s): storing redacted text", type(e).__name__)
    try:
        return _protect(original, compressed, None, None)
    except BaseException as e:
        if not (isinstance(e, Exception) or _is_panic(e)):
            raise
        logger.warning("content redaction failed (%s): pair not stored", type(e).__name__)
        return None


def restore_text(text: str, store: Any) -> Tuple[str, List[str]]:
    """Vault tokens back to their values. Returns (text, tokens the vault does not know); a token that is known but
    cannot be decrypted (wrong or missing CC_ENCRYPTION_KEY) raises RestoreError("decrypt_failed") — all or nothing,
    never a partly decrypted text.

    This deliberately does not reuse `vault.PiiVault.detokenize`: that swallows decrypt errors and leaves the token
    in place, so it does not fail closed; a restore must refuse instead.
    """
    unresolved: List[str] = []

    def sub(m: "re.Match") -> str:
        token = m.group(0)
        try:
            ciphertext = store.get(token)
        except Exception as e:
            raise RestoreError("store_unavailable") from e
        if ciphertext is None:
            unresolved.append(token)
            return token
        try:
            return _core.decrypt(ciphertext)
        except Exception as e:
            raise RestoreError("decrypt_failed") from e

    return _TOKEN_RE.sub(sub, text), unresolved


__all__ = ["CONTENT_VAULT_SCOPE", "REDACTION_FAILED", "ProtectedPair", "RestoreError", "protect_pair",
           "protect_text", "restore_text"]
