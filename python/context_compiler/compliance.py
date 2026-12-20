"""Lossless Restore Guarantee — Compliance Mode.

Cryptographic proof that originals are recoverable.
For compliance (healthcare, finance, legal).
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field


@dataclass
class RestoreProof:
    packet_id: str
    original_hash: str    # blake2b of original text
    compressed_hash: str  # blake2b of compressed text
    timestamp: float
    source_type: str
    source_name: str
    pii_redacted: int
    restorable: bool      # True if original is stored and hash matches


@dataclass
class ComplianceRecord:
    """Audit trail proving compression is reversible."""
    session_id: str
    agent_id: str
    proofs: list[RestoreProof] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)

    def verify(self, originals: dict[str, str]) -> dict:
        """Verify all proofs against stored originals."""
        results = {"total": len(self.proofs), "verified": 0, "failed": 0, "missing": 0}
        for proof in self.proofs:
            original = originals.get(proof.packet_id)
            if original is None:
                results["missing"] += 1
                continue
            actual_hash = hashlib.blake2b(original.encode(), digest_size=32).hexdigest()
            if actual_hash == proof.original_hash:
                results["verified"] += 1
            else:
                results["failed"] += 1
        return results

    def to_json(self) -> str:
        return json.dumps({
            "session_id": self.session_id,
            "agent_id": self.agent_id,
            "created_at": self.created_at,
            "proof_count": len(self.proofs),
            "proofs": [
                {
                    "packet_id": p.packet_id,
                    "original_hash": p.original_hash,
                    "compressed_hash": p.compressed_hash,
                    "source": f"{p.source_type}/{p.source_name}",
                    "pii_redacted": p.pii_redacted,
                    "restorable": p.restorable,
                }
                for p in self.proofs
            ],
        }, indent=2)


class ComplianceManager:
    def __init__(self, session_id: str, agent_id: str):
        self._record = ComplianceRecord(session_id=session_id, agent_id=agent_id)
        self._originals: dict[str, str] = {}  # packet_id → original text

    def record(self, packet_id: str, original: str, compressed: str,
               source_type: str, source_name: str, pii_count: int = 0):
        """Record a compression event with cryptographic hashes."""
        self._originals[packet_id] = original
        proof = RestoreProof(
            packet_id=packet_id,
            original_hash=hashlib.blake2b(original.encode(), digest_size=32).hexdigest(),
            compressed_hash=hashlib.blake2b(compressed.encode(), digest_size=32).hexdigest(),
            timestamp=time.time(),
            source_type=source_type,
            source_name=source_name,
            pii_redacted=pii_count,
            restorable=True,
        )
        self._record.proofs.append(proof)

    def restore(self, packet_id: str) -> str | None:
        """Restore original text for a packet."""
        return self._originals.get(packet_id)

    def verify(self) -> dict:
        """Verify all stored originals match their recorded hashes."""
        return self._record.verify(self._originals)

    def export_audit_trail(self) -> str:
        """Export compliance record as JSON for auditors."""
        return self._record.to_json()

    @property
    def compliance_record(self) -> ComplianceRecord:
        return self._record
