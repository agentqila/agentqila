"""Cross-Agent Context Sharing.

Export compressed context as a portable package that can be imported
into another agent without re-compression.
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field, asdict


@dataclass
class ContextPackage:
    """Portable compressed context artifact."""
    package_id: str
    source_agent_id: str
    span_id: str
    created_at: float
    entries: list[dict]  # [{packet_id, source_type, source_name, compressed_text, tokens, metadata}]
    total_tokens: int
    compression_summary: dict  # {original_tokens, compressed_tokens, ratio, pii_redacted}

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2)

    @classmethod
    def from_json(cls, data: str) -> "ContextPackage":
        return cls(**json.loads(data))

    def to_prompt(self) -> str:
        """Render as a prompt-ready string for the receiving agent."""
        parts = []
        for e in self.entries:
            parts.append(f"[{e['source_type']}/{e['source_name']}]\n{e['compressed_text']}")
        return "\n\n---\n\n".join(parts)


@dataclass
class ImportedContext:
    """What an agent kept from one governed import: only the released items (redacted or withheld where the
    decision said so), with their restrictions, and the decision that released them."""
    package_id: str
    source_agent_id: str
    verdict: str
    decision_id: str
    items: list[dict]

    @classmethod
    def from_decision(cls, decision: dict) -> "ImportedContext":
        record = decision["record"]
        return cls(package_id=record["package_id"], source_agent_id=record["sender"], verdict=decision["verdict"],
                   decision_id=record["decision_id"], items=list(decision["items"]))

    def to_prompt(self) -> str:
        """Render as a prompt-ready string for the receiving agent (same shape as ContextPackage.to_prompt)."""
        return "\n\n---\n\n".join(f"[{i['source_type']}/{i['source_name']}]\n{i['content']}" for i in self.items)


class ContextExporter:
    def __init__(self):
        self._entries: list[dict] = []
        self._derived: list[bool] = []  # per entry: did compilation change it (compressed_tokens < original)?
        self._total_original: int = 0
        self._total_compressed: int = 0
        self._pii_redacted: int = 0

    def record(self, packet_id: str, source_type: str, source_name: str,
               compressed_text: str, original_tokens: int, compressed_tokens: int,
               pii_count: int = 0):
        self._entries.append({
            "packet_id": packet_id,
            "source_type": source_type,
            "source_name": source_name,
            "compressed_text": compressed_text,
            "tokens": compressed_tokens,
        })
        self._derived.append(compressed_tokens < original_tokens)
        self._total_original += original_tokens
        self._total_compressed += compressed_tokens
        self._pii_redacted += pii_count

    def export(self, agent_id: str, span_id: str) -> ContextPackage:
        return ContextPackage(
            package_id=str(uuid.uuid4()),
            source_agent_id=agent_id,
            span_id=span_id,
            created_at=time.time(),
            entries=list(self._entries),
            total_tokens=self._total_compressed,
            compression_summary={
                "original_tokens": self._total_original,
                "compressed_tokens": self._total_compressed,
                "ratio": round(self._total_compressed / max(self._total_original, 1), 4),
                "pii_redacted": self._pii_redacted,
            },
        )

    def governed_items(self, labels=(), export: bool = True, original_content: bool = True) -> list[dict]:
        """The recorded entries as cc-handoff-gov items, every one carrying `labels` and the two permissions:
        `original_content` (may an unchanged original leave at all) and `export` (may a recipient pass it on)."""
        restrictions = {"labels": sorted(set(labels)), "original_content": bool(original_content),
                        "export": bool(export)}
        return [{"id": e["packet_id"], "source_type": e["source_type"], "source_name": e["source_name"],
                 "form": "derived" if derived else "original", "content": e["compressed_text"],
                 "restrictions": dict(restrictions), "parent_ids": [],
                 "transformations": ["compile"] if derived else [], "received_via": []}
                for e, derived in zip(self._entries, self._derived)]

    def reset(self):
        self._entries.clear()
        self._derived.clear()
        self._total_original = 0
        self._total_compressed = 0
        self._pii_redacted = 0
