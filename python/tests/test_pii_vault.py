"""Tests for context_compiler.vault.PiiVault — deterministic PII
tokenization + reversible detokenization."""
import os
import uuid

import pytest

from context_compiler.vault import PiiVault, PostgresVaultStore

KEY = "7" * 64  # 64 hex chars = 32 bytes

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")  # test-only: never the product database variable
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")


@pytest.fixture(autouse=True)
def _encryption_key(monkeypatch):
    # PiiVault.tokenize/tokenize_fpt call _core.encrypt() to store the
    # reversible original, which needs CC_ENCRYPTION_KEY set — self-contained
    # here so these tests don't depend on the shell environment.
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "9" * 64)


def test_tokenize_is_deterministic():
    vault = PiiVault(vault_key=KEY)
    t1 = vault.tokenize("email", "alice@example.com")
    t2 = vault.tokenize("email", "alice@example.com")
    assert t1 == t2


def test_tokenize_round_trips_through_detokenize():
    vault = PiiVault(vault_key=KEY)
    token = vault.tokenize("email", "alice@example.com")
    text = f"Please contact {token} about the invoice."
    assert vault.detokenize(text) == "Please contact alice@example.com about the invoice."


def test_different_values_get_different_tokens():
    vault = PiiVault(vault_key=KEY)
    t1 = vault.tokenize("email", "alice@example.com")
    t2 = vault.tokenize("email", "bob@example.com")
    assert t1 != t2


def test_unknown_token_left_unchanged():
    vault = PiiVault(vault_key=KEY)
    assert vault.detokenize("Contact EMAIL_deadbeefcafe about this.") == "Contact EMAIL_deadbeefcafe about this."


def test_different_keys_produce_different_tokens_for_same_value():
    v1 = PiiVault(vault_key=KEY)
    v2 = PiiVault(vault_key="9" * 64)
    assert v1.tokenize("email", "alice@example.com") != v2.tokenize("email", "alice@example.com")


def test_requires_64_char_hex_key():
    with pytest.raises(ValueError):
        PiiVault(vault_key="too-short")


def test_store_is_pluggable_and_shared():
    shared_store: dict = {}
    writer = PiiVault(vault_key=KEY, store=shared_store)
    token = writer.tokenize("email", "alice@example.com")

    reader = PiiVault(vault_key=KEY, store=shared_store)
    assert reader.detokenize(token) == "alice@example.com"


def test_fpt_token_preserves_shape():
    vault = PiiVault(vault_key=KEY)
    token = vault.tokenize_fpt("ssn", "123-45-6789")
    assert len(token) == len("123-45-6789")
    assert token[3] == "-" and token[6] == "-"
    assert token != "123-45-6789"


def test_fpt_round_trips_through_detokenize():
    vault = PiiVault(vault_key=KEY)
    token = vault.tokenize_fpt("email", "alice@example.com")
    text = f"Please reach out to {token} today."
    assert vault.detokenize(text) == "Please reach out to alice@example.com today."


def test_fpt_and_plain_tokens_coexist_in_the_same_text():
    vault = PiiVault(vault_key=KEY)
    plain = vault.tokenize("ssn", "123-45-6789")
    fpt = vault.tokenize_fpt("email", "alice@example.com")
    text = f"SSN on file: {plain}. Email: {fpt}."
    assert vault.detokenize(text) == "SSN on file: 123-45-6789. Email: alice@example.com."


def test_tokenize_text_round_trips_through_detokenize():
    vault = PiiVault(vault_key=KEY)
    tokenized = vault.tokenize_text("Please contact alice@example.com about the order.")
    assert "alice@example.com" not in tokenized
    assert vault.detokenize(tokenized) == "Please contact alice@example.com about the order."


def test_tokenize_text_no_pii_is_unchanged():
    vault = PiiVault(vault_key=KEY)
    text = "Nothing sensitive in this sentence at all."
    assert vault.tokenize_text(text) == text


def test_tokenize_text_plain_shape_when_not_format_preserving():
    vault = PiiVault(vault_key=KEY)
    tokenized = vault.tokenize_text("Email: alice@example.com", format_preserving=False)
    assert "EMAIL_" in tokenized


@requires_postgres
def test_postgres_vault_store_round_trip():
    from context_compiler.metrics.postgres import PostgresSink

    conversation_id = f"test-vault-{uuid.uuid4().hex[:8]}"
    sink = PostgresSink(POSTGRES_DSN)
    try:
        vault = PiiVault(vault_key=KEY, store=PostgresVaultStore(sink, conversation_id))
        token = vault.tokenize("email", "alice@example.com")
        text = f"Please reach out to {token} today."
        assert vault.detokenize(text) == "Please reach out to alice@example.com today."

        # A second PiiVault instance scoped to the SAME conversation_id
        # (simulating a later request in the same conversation hitting a
        # different process) can still reverse the token.
        reloaded = PiiVault(vault_key=KEY, store=PostgresVaultStore(sink, conversation_id))
        assert reloaded.detokenize(token) == "alice@example.com"
    finally:
        import psycopg
        conn = psycopg.connect(POSTGRES_DSN)
        conn.execute("DELETE FROM cc_pii_vault WHERE conversation_id = %s", (conversation_id,))
        conn.commit()
        conn.close()


@requires_postgres
def test_postgres_vault_store_scoped_per_conversation():
    from context_compiler.metrics.postgres import PostgresSink

    conv_a = f"test-vault-a-{uuid.uuid4().hex[:8]}"
    conv_b = f"test-vault-b-{uuid.uuid4().hex[:8]}"
    sink = PostgresSink(POSTGRES_DSN)
    try:
        vault_a = PiiVault(vault_key=KEY, store=PostgresVaultStore(sink, conv_a))
        token = vault_a.tokenize("email", "alice@example.com")

        # conv_b's vault never minted this token, so it must not reverse it
        # even though it's the same underlying Postgres table.
        vault_b = PiiVault(vault_key=KEY, store=PostgresVaultStore(sink, conv_b))
        assert vault_b.detokenize(token) == token
    finally:
        import psycopg
        conn = psycopg.connect(POSTGRES_DSN)
        conn.execute("DELETE FROM cc_pii_vault WHERE conversation_id IN (%s, %s)", (conv_a, conv_b))
        conn.commit()
        conn.close()
