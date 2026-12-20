"""Content privacy modes (decision D9): narrow-only settings, encryption at rest, Sealed, and the canary test that
writes a known string through the proxy's storage path in each mode and looks for it in every text column."""
from __future__ import annotations

import pytest

from context_compiler import ContextInterceptor, _core, privacy_mode as pm
from context_compiler.content_protect import protect_pair
from _scratch_pg import requires_postgres, scratch_dsn

KEY = "ab" * 32
OTHER = "cd" * 32
CANARY = "ZEBRA-CANARY-7731 the Falcon account renewal terms are confidential"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("CC_PRIVACY_MODE", raising=False)
    monkeypatch.setenv("CC_ENCRYPTION_KEY", KEY)
    pm.set_resolver(None)
    yield
    pm.set_resolver(None)


# ── pure logic (the decisions are Rust's) ─────────────────────────────────────────────────────────────────────────

def test_effective_mode_is_narrow_only():
    assert pm.effective("encrypted", {}, "ws_a") == "encrypted"
    assert pm.effective("encrypted", {"ws_a": "sealed"}, "ws_a") == "sealed"
    assert pm.effective("encrypted", {"ws_a": "standard"}, "ws_a") == "encrypted"  # looser override never applies
    assert pm.effective("standard", {"ws_a": "sealed"}, "ws_b") == "standard"
    assert pm.effective("standard", {"ws_a": "sealed"}, None) == "sealed"  # unknown workspace: strictest in force


def test_protect_pair_encrypted_is_ciphertext_that_round_trips_only_with_the_key():
    p = protect_pair(CANARY, CANARY + " (compressed)", mode="encrypted")
    assert p.protection == "encrypted" and p.restorable is False
    assert CANARY not in p.original and "ZEBRA" not in p.original and "ZEBRA" not in p.compressed
    assert pm.decrypt(p.original) == CANARY and pm.decrypt(p.compressed) == CANARY + " (compressed)"
    with pytest.raises(ValueError):
        _core.privacy_decrypt(p.original, OTHER)


def test_encrypted_without_a_key_stores_nothing(monkeypatch):
    monkeypatch.delenv("CC_ENCRYPTION_KEY")
    assert protect_pair(CANARY, CANARY, mode="encrypted") is None


def test_protect_pair_sealed_keeps_no_text_and_mints_no_vault_entry():
    store = {}
    p = protect_pair(CANARY, CANARY, vault_key=OTHER, vault_store=store, mode="sealed")
    assert p.protection == "sealed" and p.restorable is False and store == {}
    assert "ZEBRA" not in p.original and p.original.startswith("[SEALED chars=")


def test_label_is_unchanged_in_standard_and_a_view_otherwise():
    assert pm.protect_label("hello", "standard") == "hello"
    assert "hello" not in pm.protect_label("hello", "encrypted") and pm.protect_label("hello", "sealed").startswith("[SEALED")


# ── through the proxy path into Postgres ──────────────────────────────────────────────────────────────────────────

class _Capture:
    def __init__(self):
        self.contents = []

    def emit(self, packet):
        pass

    def emit_content(self, **kw):
        self.contents.append(kw)


def _cc(sink):
    return ContextInterceptor(level="O2", safety=True, guardrails=False, store_content=True, agent_id="t",
                              metrics_sink=sink, context_window=0)


def _resolver(dsn):
    import psycopg
    pm.set_resolver(pm.PrivacyResolver(lambda: psycopg.connect(dsn), ttl=0.0))


def _set(dsn, scope, mode):
    import psycopg
    with psycopg.connect(dsn) as conn:
        pm.ensure_schema(conn)
        r = pm.apply_change(conn, scope=scope, requested=mode, actor="test")
        conn.commit()
    return r


def _canary_hits(dsn, needle):
    """Every table and text-like column in the database, counting rows that contain `needle`."""
    import psycopg
    hits = {}
    with psycopg.connect(dsn) as conn:
        cols = conn.execute("""SELECT table_name, column_name FROM information_schema.columns
                               WHERE table_schema = current_schema()
                                 AND data_type IN ('text', 'character varying', 'jsonb', 'json', 'ARRAY')""").fetchall()
        for t, c in cols:
            n = conn.execute(f'SELECT COUNT(*) FROM "{t}" WHERE "{c}"::text LIKE %s', (f"%{needle}%",)).fetchone()[0]
            if n:
                hits[f"{t}.{c}"] = n
    return hits


def _write_canary(dsn):
    from context_compiler.metrics.postgres import PostgresSink
    sink = PostgresSink(dsn)
    try:
        cc = _cc(sink)
        cc.intercept_value(CANARY, source="tool", name="Read")
        assert sink.flush(10.0)
    finally:
        sink.close()
    return cc


def _rows(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        return conn.execute("SELECT original_text, compressed_text, protection, restorable FROM cc_content").fetchall()


@requires_postgres
def test_canary_standard_stores_per_current_settings():
    with scratch_dsn() as dsn:
        _resolver(dsn)
        _write_canary(dsn)
        (o, c, protection, restorable), = _rows(dsn)
        assert "cc_content.original_text" in _canary_hits(dsn, "ZEBRA")  # the scan can see a plaintext canary
    assert protection == "redacted" and restorable is False
    assert "ZEBRA-CANARY-7731" in o  # a non-secret, non-PII text is stored as the gate allows (store_content is on)


@requires_postgres
def test_canary_encrypted_has_no_plaintext_and_round_trips_with_the_key():
    with scratch_dsn() as dsn:
        _set(dsn, "org", "encrypted")
        _resolver(dsn)
        cc = _write_canary(dsn)
        (o, c, protection, restorable), = _rows(dsn)
        assert _canary_hits(dsn, "ZEBRA") == {} and _canary_hits(dsn, "Falcon") == {}
    assert protection == "encrypted" and restorable is False
    assert o.startswith("ccenc1:") and pm.decrypt(o) == CANARY
    with pytest.raises(ValueError):
        _core.privacy_decrypt(o, OTHER)
    pair = next(iter(cc._content_store._store.values()))  # the in-memory store holds the protected pair too
    assert "ZEBRA" not in pair.original and "ZEBRA" not in pair.compressed


@requires_postgres
def test_canary_sealed_has_no_plaintext_and_no_way_to_restore():
    with scratch_dsn() as dsn:
        _set(dsn, "org", "sealed")
        _resolver(dsn)
        cc = _write_canary(dsn)
        (o, c, protection, restorable), = _rows(dsn)
        import psycopg
        with psycopg.connect(dsn) as conn:
            vault_rows = conn.execute("SELECT COUNT(*) FROM cc_pii_vault").fetchone()[0]
        assert _canary_hits(dsn, "ZEBRA") == {} and _canary_hits(dsn, "Falcon") == {}
    assert protection == "sealed" and restorable is False and o.startswith("[SEALED chars=")
    assert vault_rows == 0  # nothing to restore from
    with pytest.raises(ValueError):
        pm.decrypt(o)
    assert "ZEBRA" not in next(iter(cc._content_store._store.values())).original


@requires_postgres
def test_encrypted_without_key_stores_nothing_not_plaintext(monkeypatch):
    with scratch_dsn() as dsn:
        _set(dsn, "org", "encrypted")
        _resolver(dsn)
        monkeypatch.delenv("CC_ENCRYPTION_KEY")
        _write_canary(dsn)
        assert _rows(dsn) == [] and _canary_hits(dsn, "ZEBRA") == {}


@requires_postgres
def test_workspace_override_is_stricter_only_and_audit_inputs():
    with scratch_dsn() as dsn:
        _set(dsn, "org", "encrypted")
        with pytest.raises(pm.PrivacyChangeError) as e:
            _set(dsn, "ws_a", "standard")
        assert e.value.code == "below_floor" and "floor" in e.value.reason and e.value.status == 403
        assert _set(dsn, "ws_a", "sealed")["change"] == "tighten"
        assert _set(dsn, "ws_a", "encrypted")["change"] == "weaken"
        assert _set(dsn, "ws_a", "encrypted")["change"] == "same"
        _resolver(dsn)
        assert pm.current_mode("ws_a") == "encrypted" and pm.current_mode("ws_b") == "encrypted"
        _set(dsn, "ws_b", "sealed")
        assert pm.current_mode("ws_b") == "sealed" and pm.current_mode("ws_default") == "encrypted"


@requires_postgres
def test_stricter_applies_to_new_content_only():
    with scratch_dsn() as dsn:
        _resolver(dsn)
        _write_canary(dsn)  # Standard
        _set(dsn, "org", "sealed")
        from context_compiler.metrics.postgres import PostgresSink
        sink = PostgresSink(dsn)
        try:
            _cc(sink).intercept_value(CANARY + " second", source="tool", name="Read")
            assert sink.flush(10.0)
        finally:
            sink.close()
        prot = sorted(r[2] for r in _rows(dsn))
    assert prot == ["redacted", "sealed"]  # the first row was not touched


def test_run_delta_carries_the_mode_and_hides_the_title(monkeypatch):
    from types import SimpleNamespace
    from context_compiler import runs
    ctx = SimpleNamespace(run_id="11111111-1111-1111-1111-111111111111", parent_run_id=None, tool_use_id="",
                          session_id="s", title="ZEBRA-CANARY-7731 plan", first_request=True, new_turn=True,
                          retry=False, prompt_kind="", prompt_sender="", agent_name="", agent_type="")
    trace = SimpleNamespace(run=ctx, usage_row=None, policy={}, identity={"workspace": "ws_a"}, started_at=1.0,
                            model="m", run_id=ctx.run_id)
    pm.set_resolver(pm.PrivacyResolver(None))
    resolver = pm.get_resolver()
    resolver._cache = ("encrypted", {})
    resolver._at = 1e18
    d = runs.run_delta(trace, [])
    assert d is not None and d["privacy_mode"] == "encrypted" and "ZEBRA" not in d["title"]
    resolver._cache = ("standard", {})
    d = runs.run_delta(trace, [])
    assert d["privacy_mode"] == "standard" and d["title"] == "ZEBRA-CANARY-7731 plan"
