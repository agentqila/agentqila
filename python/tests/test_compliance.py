"""Tests for Lossless Restore Guarantee (Compliance Mode)."""
from __future__ import annotations

import hashlib
import json

import pytest

from context_compiler.compliance import ComplianceManager, ComplianceRecord, RestoreProof
from context_compiler.interceptor import ContextInterceptor


# ---------------------------------------------------------------------------
# Unit tests for ComplianceManager
# ---------------------------------------------------------------------------

class TestComplianceManager:
    def _make_manager(self) -> ComplianceManager:
        return ComplianceManager(session_id="sess-1", agent_id="agent-1")

    def test_record_creates_proof_with_hashes(self):
        mgr = self._make_manager()
        original = "The quick brown fox jumps over the lazy dog."
        compressed = "Fox jumps dog."
        mgr.record("pkt-1", original, compressed, "tool", "search", pii_count=0)

        proof = mgr.compliance_record.proofs[0]

        assert proof.packet_id == "pkt-1"
        expected_orig_hash = hashlib.blake2b(original.encode(), digest_size=32).hexdigest()
        expected_comp_hash = hashlib.blake2b(compressed.encode(), digest_size=32).hexdigest()
        assert proof.original_hash == expected_orig_hash
        assert proof.compressed_hash == expected_comp_hash
        assert proof.source_type == "tool"
        assert proof.source_name == "search"
        assert proof.pii_redacted == 0
        assert proof.restorable is True

    def test_restore_returns_original(self):
        mgr = self._make_manager()
        original = "Sensitive patient data: John Doe, DOB 1990-01-15"
        mgr.record("pkt-2", original, "Patient data redacted", "rag", "medical_record", pii_count=2)

        restored = mgr.restore("pkt-2")
        assert restored == original

    def test_verify_all_pass(self):
        mgr = self._make_manager()
        mgr.record("pkt-a", "original-a", "compressed-a", "tool", "t1")
        mgr.record("pkt-b", "original-b", "compressed-b", "tool", "t2")
        mgr.record("pkt-c", "original-c", "compressed-c", "mcp", "m1")

        result = mgr.verify()
        assert result == {"total": 3, "verified": 3, "failed": 0, "missing": 0}

    def test_verify_detects_tampering(self):
        mgr = self._make_manager()
        mgr.record("pkt-x", "real original", "compressed", "tool", "fetch")

        # Tamper with the stored original
        mgr._originals["pkt-x"] = "tampered content"

        result = mgr.verify()
        assert result["failed"] == 1
        assert result["verified"] == 0

    def test_export_audit_trail_json(self):
        mgr = self._make_manager()
        mgr.record("pkt-1", "orig1", "comp1", "tool", "search", pii_count=1)
        mgr.record("pkt-2", "orig2", "comp2", "rag", "chunk", pii_count=0)

        trail = mgr.export_audit_trail()
        data = json.loads(trail)

        assert data["session_id"] == "sess-1"
        assert data["agent_id"] == "agent-1"
        assert data["proof_count"] == 2
        assert len(data["proofs"]) == 2
        assert data["proofs"][0]["packet_id"] == "pkt-1"
        assert data["proofs"][0]["source"] == "tool/search"
        assert data["proofs"][0]["pii_redacted"] == 1
        assert data["proofs"][0]["restorable"] is True
        assert "original_hash" in data["proofs"][0]
        assert "compressed_hash" in data["proofs"][0]


# ---------------------------------------------------------------------------
# Integration via ContextInterceptor
# ---------------------------------------------------------------------------

class TestComplianceViaInterceptor:
    def test_compliance_via_interceptor(self):
        cc = ContextInterceptor(
            level="O2",
            safety=False,
            compliance_mode=True,
            session_id="sess-int",
            agent_id="agent-int",
        )

        text = "A large block of text that should be compressed by the context compiler pipeline."
        result = cc.intercept_value(text, source="tool", name="big_tool")

        # Compliance should have recorded one proof
        audit = cc.verify_compliance()
        assert audit is not None
        assert audit["total"] == 1
        assert audit["verified"] == 1
        assert audit["failed"] == 0

        # Export audit trail
        trail = cc.export_audit_trail()
        assert trail is not None
        data = json.loads(trail)
        assert data["proof_count"] == 1

        # Restore: get original back
        pkt_id = data["proofs"][0]["packet_id"]
        restored = cc.restore(pkt_id)
        assert restored == text

    def test_disabled_returns_none(self):
        cc = ContextInterceptor(
            level="O2",
            safety=False,
            compliance_mode=False,
        )

        cc.intercept_value("some text", source="tool", name="t")

        assert cc.verify_compliance() is None
        assert cc.export_audit_trail() is None
        assert cc.restore("any-id") is None

    def test_compliance_in_features(self):
        cc = ContextInterceptor(compliance_mode=True, safety=False)
        assert cc.features["compliance_mode"] is True

        cc2 = ContextInterceptor(compliance_mode=False, safety=False)
        assert cc2.features["compliance_mode"] is False
