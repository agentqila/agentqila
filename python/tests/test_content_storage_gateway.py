"""Stored content never holds a corpus value: interceptor, in-memory store, PostgresSink, scratch cc_content."""
from __future__ import annotations

from context_compiler import ContextInterceptor
from context_compiler.content_protect import CONTENT_VAULT_SCOPE, restore_text
from _leak_corpus import CORPUS, EMAIL, PII_ONLY, TEXT
from _scratch_pg import requires_postgres, scratch_dsn

KEY_E, KEY_V = "ab" * 32, "cd" * 32


class RecordingSink:
    def __init__(self):
        self.contents = []

    def emit(self, packet):
        pass

    def emit_content(self, **kw):
        self.contents.append(kw)


def _cc(sink, **kw):
    return ContextInterceptor(level="O2", safety=True, guardrails=False, store_content=kw.pop("store_content", True),
                              agent_id="t", metrics_sink=sink, context_window=0, **kw)


def _clean(s: str) -> bool:
    return not any(v in s for v in CORPUS)


def test_stored_pair_never_holds_a_corpus_value():
    sink = RecordingSink()
    cc = _cc(sink)
    cc.intercept_value(TEXT, source="tool", name="Read")
    assert sink.contents
    for row in sink.contents:
        assert _clean(row["original"]) and _clean(row["compressed"])
        assert row["protection"] == "redacted" and row["restorable"] is False
        pair = cc._content_store.get(row["packet_id"])
        assert _clean(pair.original) and _clean(pair.compressed)


def test_store_content_off_stores_nothing():
    sink = RecordingSink()
    cc = _cc(sink, store_content=False)
    cc.intercept_value(TEXT, source="tool", name="Read")
    assert sink.contents == [] and cc._content_store is None


def test_vault_mode_stores_tokens_that_restore(monkeypatch):
    monkeypatch.setenv("CC_ENCRYPTION_KEY", KEY_E)
    sink, store = RecordingSink(), {}
    cc = _cc(sink, content_vault_key=KEY_V, content_vault_store=store)
    cc.intercept_value(PII_ONLY, source="tool", name="Read")
    row = sink.contents[0]
    assert row["protection"] == "tokenized" and row["restorable"] is True and EMAIL not in row["original"]
    assert restore_text(row["original"], store) == (PII_ONLY, [])


def test_vault_without_encryption_key_stores_redacted(monkeypatch):
    monkeypatch.delenv("CC_ENCRYPTION_KEY", raising=False)
    sink, store = RecordingSink(), {}
    _cc(sink, content_vault_key=KEY_V, content_vault_store=store).intercept_value(TEXT, source="tool", name="Read")
    assert sink.contents[0]["protection"] == "redacted" and _clean(sink.contents[0]["original"]) and store == {}


def test_gate_failure_stores_nothing(monkeypatch):
    from context_compiler import _core

    def boom(*a, **k):
        raise RuntimeError("scanner down")
    monkeypatch.setattr(_core, "safety_protect_for_storage", boom)
    sink = RecordingSink()
    cc = _cc(sink)
    cc.intercept_value(TEXT, source="tool", name="Read")
    assert sink.contents == [] and len(cc._content_store._store) == 0


def test_postgres_writer_protects_rows_that_arrive_unprotected():
    from context_compiler.metrics import postgres as pg
    row = {"packet_id": "p", "source_type": "tool", "source_name": "Read", "original": TEXT, "compressed": TEXT,
           "original_tokens": 1, "compressed_tokens": 1, "protection": None, "restorable": False}
    out = pg.PostgresSink._prepare([(pg._CONTENT, row)])[pg._CONTENT][0]
    assert out["protection"] == "redacted" and _clean(out["original"]) and _clean(out["compressed"])


@requires_postgres
def test_cc_content_rows_hold_no_corpus_value():
    import psycopg
    from context_compiler.metrics.postgres import PostgresSink
    with scratch_dsn() as dsn:
        sink = PostgresSink(dsn)
        try:
            _cc(sink).intercept_value(TEXT, source="tool", name="Read")
            assert sink.flush(10.0)
        finally:
            sink.close()
        with psycopg.connect(dsn) as conn:
            rows = conn.execute("SELECT original_text, compressed_text, protection, restorable FROM cc_content").fetchall()
    assert rows
    for original, compressed, protection, restorable in rows:
        assert _clean(original) and _clean(compressed) and protection == "redacted" and restorable is False


def _db_rows(dsn, sql):
    import psycopg
    with psycopg.connect(dsn) as conn:
        return conn.execute(sql).fetchall()


@requires_postgres
def test_tokenized_row_holds_tokens_and_vault_holds_only_ciphertext(monkeypatch):
    import re
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.vault import PostgresVaultStore
    monkeypatch.setenv("CC_ENCRYPTION_KEY", KEY_E)
    with scratch_dsn() as dsn:
        sink = PostgresSink(dsn)
        try:
            store = PostgresVaultStore(sink, CONTENT_VAULT_SCOPE)
            _cc(sink, content_vault_key=KEY_V, content_vault_store=store).intercept_value(
                PII_ONLY, source="tool", name="Read")
            assert sink.flush(10.0)
        finally:
            sink.close()
        rows = _db_rows(dsn, "SELECT original_text, compressed_text, protection, restorable FROM cc_content")
        vault = _db_rows(dsn, "SELECT token, encrypted_value FROM cc_pii_vault")
    assert len(rows) == 1
    original, compressed, protection, restorable = rows[0]
    assert protection == "tokenized" and restorable is True
    assert re.search(r"[A-Z_]+_[0-9a-f]{12}", original) and _clean(original) and _clean(compressed)
    assert vault and all(EMAIL not in v and v for _, v in vault)


@requires_postgres
def test_mixed_secret_and_pii_pair_is_not_restorable_and_vault_has_no_secret(monkeypatch):
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.vault import PostgresVaultStore
    from _leak_corpus import AWS, GITHUB, PASSWORD
    monkeypatch.setenv("CC_ENCRYPTION_KEY", KEY_E)
    with scratch_dsn() as dsn:
        sink = PostgresSink(dsn)
        try:
            store = PostgresVaultStore(sink, CONTENT_VAULT_SCOPE)
            _cc(sink, content_vault_key=KEY_V, content_vault_store=store).intercept_value(
                TEXT, source="tool", name="Read")
            assert sink.flush(10.0)
        finally:
            sink.close()
        rows = _db_rows(dsn, "SELECT original_text, compressed_text, protection, restorable FROM cc_content")
        vault = _db_rows(dsn, "SELECT token, encrypted_value FROM cc_pii_vault")
    assert len(rows) == 1
    original, compressed, protection, restorable = rows[0]
    # the gate tokenizes the PII (its tokens are in the vault) and redacts the secrets one-way, so the row is labelled
    # "tokenized" but is NOT restorable: the exact original is gone
    assert protection == "tokenized" and restorable is False
    assert _clean(original) and _clean(compressed)
    # a secret is never put in the vault (ciphertext cannot be inspected, so none may be minted for it)
    assert not any(s in t for s in (AWS, GITHUB, PASSWORD) for t, _ in vault)
    assert not vault or all(not t.startswith(("AWS", "GITHUB", "PASSWORD", "SECRET")) for t, _ in vault)


@requires_postgres
def test_unprotected_emit_is_redacted_by_the_writer():
    from context_compiler.metrics.postgres import PostgresSink
    with scratch_dsn() as dsn:
        sink = PostgresSink(dsn)
        try:
            sink.emit_content("00000000-0000-0000-0000-000000000001", "tool", "Read", TEXT, TEXT, 1, 1)
            assert sink.flush(10.0)
        finally:
            sink.close()
        rows = _db_rows(dsn, "SELECT original_text, compressed_text, protection, restorable FROM cc_content")
    assert len(rows) == 1
    original, compressed, protection, restorable = rows[0]
    assert _clean(original) and _clean(compressed) and protection == "redacted" and restorable is False


@requires_postgres
def test_schema_migrates_an_existing_cc_content_table_twice():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    old = """CREATE TABLE cc_content (
        packet_id UUID PRIMARY KEY, original_text TEXT NOT NULL, compressed_text TEXT NOT NULL,
        original_tokens INTEGER NOT NULL, compressed_tokens INTEGER NOT NULL,
        source_type VARCHAR(20) NOT NULL, source_name VARCHAR(255),
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"""
    with scratch_dsn() as dsn:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(old)
            conn.execute("INSERT INTO cc_content (packet_id, original_text, compressed_text, original_tokens, "
                         "compressed_tokens, source_type) VALUES (gen_random_uuid(), 'a', 'b', 1, 1, 'tool')")
            conn.execute(SCHEMA_SQL)
            conn.execute(SCHEMA_SQL)
            cols = {r[0] for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'cc_content'").fetchall()}
            row = conn.execute("SELECT protection, restorable FROM cc_content").fetchall()
    assert {"protection", "restorable"} <= cols
    assert row == [(None, False)]
