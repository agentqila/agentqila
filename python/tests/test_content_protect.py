"""The Python side of the storage gate: vault I/O around the Rust decision, failing closed."""
from __future__ import annotations

import pytest

from context_compiler import _core
from context_compiler.content_protect import (REDACTION_FAILED, RestoreError, protect_pair, protect_text,
                                              restore_text)
from _leak_corpus import CORPUS, EMAIL, PII_ONLY, TEXT

KEY_E, KEY_V = "ab" * 32, "cd" * 32


def _clean(s: str) -> bool:
    return not any(v in s for v in CORPUS)


def test_protect_text_is_one_way():
    out = protect_text(TEXT)
    assert _clean(out) and "[EMAIL_1]" in out and "[REDACTED_SECRET_1]" in out
    assert protect_text("") == ""


def test_protect_pair_redacts_without_a_vault():
    p = protect_pair(TEXT, TEXT + " (compressed)")
    assert p.protection == "redacted" and p.restorable is False
    assert _clean(p.original) and _clean(p.compressed)


def test_protect_pair_tokenizes_into_the_vault_and_restores(monkeypatch):
    monkeypatch.setenv("CC_ENCRYPTION_KEY", KEY_E)
    store = {}
    p = protect_pair(PII_ONLY, PII_ONLY, vault_key=KEY_V, vault_store=store)
    assert p.protection == "tokenized" and p.restorable is True and EMAIL not in p.original
    assert store and all(EMAIL not in v for v in store.values())  # only ciphertext in the vault
    assert restore_text(p.original, store) == (PII_ONLY, [])


def test_secrets_never_reach_the_vault(monkeypatch):
    monkeypatch.setenv("CC_ENCRYPTION_KEY", KEY_E)
    store = {}
    p = protect_pair(TEXT, TEXT, vault_key=KEY_V, vault_store=store)
    assert p.protection == "tokenized" and p.restorable is False and _clean(p.original)
    restored, _ = restore_text(p.original, store)
    assert EMAIL in restored and not any(s in restored for s in CORPUS[2:])


def test_vault_failure_falls_back_to_redaction_never_raw(monkeypatch):
    monkeypatch.delenv("CC_ENCRYPTION_KEY", raising=False)  # the vault cannot encrypt
    store = {}
    p = protect_pair(TEXT, TEXT, vault_key=KEY_V, vault_store=store)
    assert p.protection == "redacted" and _clean(p.original) and store == {}


def test_redaction_failure_stores_nothing(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("scanner down")
    monkeypatch.setattr(_core, "safety_protect_for_storage", boom)
    assert protect_pair(TEXT, TEXT) is None
    assert protect_text(TEXT) == REDACTION_FAILED


def test_restore_fails_closed_on_a_wrong_key(monkeypatch):
    monkeypatch.setenv("CC_ENCRYPTION_KEY", KEY_E)
    store = {}
    p = protect_pair(PII_ONLY, PII_ONLY, vault_key=KEY_V, vault_store=store)
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "ef" * 32)
    with pytest.raises(RestoreError) as e:
        restore_text(p.original, store)
    assert e.value.reason == "decrypt_failed"


def test_unknown_tokens_are_reported_not_invented():
    assert restore_text("see EMAIL_0123456789ab here", {}) == ("see EMAIL_0123456789ab here", ["EMAIL_0123456789ab"])


def test_length_changing_lowercase_does_not_panic():
    t = "İ" * 5 + " I will kill you"
    assert protect_text(t) != REDACTION_FAILED
    assert protect_pair(t, t) is not None


def test_non_ascii_vault_key_is_a_value_error_not_a_panic():
    key = "a" + "é" * 31 + "a"  # 64 chars, more bytes
    with pytest.raises(ValueError):
        _core.safety_protect_for_storage("x", key)
    p = protect_pair(PII_ONLY, PII_ONLY, vault_key=key, vault_store={})
    assert p is not None and p.protection == "redacted" and EMAIL not in p.original


def test_a_rust_panic_fails_closed(monkeypatch):
    class PanicException(BaseException):  # same name/base as pyo3's
        pass

    def boom(*a, **k):
        raise PanicException("rust panic")
    monkeypatch.setattr(_core, "safety_protect_for_storage", boom)
    assert protect_text(TEXT) == REDACTION_FAILED
    assert protect_pair(TEXT, TEXT) is None
    assert protect_pair(TEXT, TEXT, vault_key=KEY_V, vault_store={}) is None


def test_keyboard_interrupt_still_propagates(monkeypatch):
    def boom(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(_core, "safety_protect_for_storage", boom)
    with pytest.raises(KeyboardInterrupt):
        protect_text(TEXT)


def test_url_credentials_never_stored_or_vaulted(monkeypatch):
    monkeypatch.setenv("CC_ENCRYPTION_KEY", KEY_E)
    t = "dsn postgres://bob:hunter2pass@db.example.com/app"
    store = {}
    p = protect_pair(t, t, vault_key=KEY_V, vault_store=store)
    assert "hunter2pass" not in p.original and p.restorable is False
    assert store == {}


def test_secret_glued_to_pii_is_redacted():
    t = "token=alice@example.com" + CORPUS[3]
    assert CORPUS[3] not in protect_text(t)


def test_store_failure_on_restore_is_store_unavailable():
    class Down:
        def get(self, k, d=None):
            raise ConnectionError("pg down")
    with pytest.raises(RestoreError) as e:
        restore_text("see EMAIL_0123456789ab", Down())
    assert e.value.reason == "store_unavailable"
