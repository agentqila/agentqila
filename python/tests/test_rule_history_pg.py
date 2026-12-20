"""Exact encrypted policy revisions, with no fabricated pre-migration history."""
import json

import pytest
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import _core, rule_history, workflow_store

pytestmark = requires_postgres


def test_exact_revisions_are_encrypted_immutable_and_key_bound(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    from context_compiler import key_management, privacy_mode
    monkeypatch.setenv("CC_WORKFLOW_VERSION_KEY", "11" * 32)
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "22" * 32)
    monkeypatch.setenv("CC_PRIVACY_MODE", "standard")
    key_management.set_ring(None)
    privacy_mode.set_resolver(privacy_mode.PrivacyResolver())
    key = rule_history.configured_key()
    rule = {"id":"history_test", "name":"private alice@example.org policy", "on":"before_request",
            "when":{"metric":"request.max_tokens","op":">=","value":1},"then":[{"action":"warn"}]}
    with scratch_dsn("cc_rule_history") as dsn:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(SCHEMA_SQL)
            assert rule_history.record(conn, [rule], None) == 0
            ambient = key_management.CURRENT_ORG.set("org_foreign")
            try:
                assert rule_history.record(conn, [rule], key) == 1
                assert key_management.CURRENT_ORG.get() == "org_foreign"
            finally:
                key_management.CURRENT_ORG.reset(ambient)
            assert rule_history.record(conn, [rule], key) == 0
            revision = json.loads(_core.rules_revision(key, json.dumps(rule)))
            digest, token = conn.execute("SELECT digest,ciphertext FROM cc_rule_versions").fetchone()
            assert digest == revision["digest"] and token.startswith("ccenc2:")
            assert "private" not in token and "alice@example.org" not in token
            restored = workflow_store.open_sealed(token, "ws_default", "rule_revision/" + digest)
            assert restored == json.loads(revision["canonical"])
            with pytest.raises(workflow_store.Refused):
                workflow_store.open_sealed(token, "foreign", "rule_revision/" + digest)
            changed = {**rule, "name":"different policy", "version":1}
            assert rule_history.record(conn, [changed], key) == 1
            assert conn.execute("SELECT COUNT(*) FROM cc_rule_versions").fetchone()[0] == 2
            for statement in ("UPDATE cc_rule_versions SET rule_version=99", "UPDATE cc_rule_versions SET ciphertext=ciphertext||'tampered'", "DELETE FROM cc_rule_versions"):
                with pytest.raises(psycopg.Error, match="immutable_workflow_record"):
                    conn.execute(statement)
            assert json.loads(_core.rules_revision(bytes([3])*32, json.dumps(rule)))["digest"] != digest
            from scripts.sandbox_e2e.leakage import matrix
            assert matrix.classify("db", "cc_rule_versions.ciphertext") == "rule_history_ciphertext"
            assert matrix.classify("db", "cc_rule_versions.digest") == "rule_history_metadata"
            # A policy write cannot silently lose its history when encryption fails.
            from context_compiler import guard_store
            saved = guard_store.save_rule(conn, rule, "test-author")
            assert saved["version"] == 1
            monkeypatch.delenv("CC_ENCRYPTION_KEY")
            with pytest.raises(workflow_store.Refused, match="encryption_key_required"):
                guard_store.save_rule(conn, {**rule, "name":"blocked update"}, "test-author")
            assert conn.execute("SELECT version FROM cc_rules WHERE id=%s", (rule["id"],)).fetchone()[0] == 1
            monkeypatch.setenv("CC_ENCRYPTION_KEY", "22" * 32)
            guard_store.delete_rule(conn, rule["id"])
            assert guard_store.save_rule(conn, {**rule, "name":"recreated rule"}, "test-author")["version"] == 1
            assert conn.execute("SELECT COUNT(*) FROM cc_rule_versions WHERE rule_id=%s AND rule_version=1", (rule["id"],)).fetchone()[0] >= 3
            monkeypatch.setattr(privacy_mode, "current_mode", lambda workspace=None: "sealed")
            before = conn.execute("SELECT COUNT(*) FROM cc_rule_versions").fetchone()[0]
            assert rule_history.capture_status(key) == "sealed"
            assert rule_history.record(conn, [{**rule, "name":"sealed policy"}], key) == 0
            assert conn.execute("SELECT COUNT(*) FROM cc_rule_versions").fetchone()[0] == before
    key_management.set_ring(None)
    privacy_mode.set_resolver(privacy_mode.PrivacyResolver())
