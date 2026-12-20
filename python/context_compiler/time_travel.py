"""Context Time Travel -- rewind, expand, replay, diff for context snapshots.

Like ``git log`` for context: every compression step is recorded so you can
rewind to any point, expand compressed content back to the original, replay
the full timeline, or diff original vs. compressed.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class ContextSnapshot:
    step: int
    packet_id: str
    source_type: str
    source_name: str
    timestamp: float
    input_tokens: int
    output_tokens: int
    compression_ratio: float
    has_original: bool  # whether full text is available for restore


class TimeTraveler:
    """Records every compression event and allows rewinding / expanding."""

    def __init__(self) -> None:
        self._snapshots: list[ContextSnapshot] = []
        self._originals: dict[str, str] = {}   # packet_id -> original text
        self._compressed: dict[str, str] = {}   # packet_id -> compressed text

    # ------------------------------------------------------------------
    # Recording
    # ------------------------------------------------------------------

    def record(
        self,
        packet_id: str,
        source_type: str,
        source_name: str,
        original: str,
        compressed: str,
        input_tokens: int,
        output_tokens: int,
    ) -> None:
        """Record a snapshot at the current step."""
        step = len(self._snapshots)
        ratio = output_tokens / max(input_tokens, 1)
        self._snapshots.append(
            ContextSnapshot(
                step=step,
                packet_id=packet_id,
                source_type=source_type,
                source_name=source_name,
                timestamp=time.time(),
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                compression_ratio=ratio,
                has_original=True,
            )
        )
        self._originals[packet_id] = original
        self._compressed[packet_id] = compressed

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def rewind(self, step: int) -> list[ContextSnapshot]:
        """Get all snapshots up to and including *step*."""
        return [s for s in self._snapshots if s.step <= step]

    def expand(self, packet_id: str) -> str:
        """Get original (uncompressed) text for a packet."""
        return self._originals.get(packet_id, "")

    def replay(self, span_id: str = "") -> list[dict]:
        """Replay all steps as a timeline with full context at each point."""
        timeline: list[dict] = []
        for snap in self._snapshots:
            timeline.append({
                "step": snap.step,
                "packet_id": snap.packet_id,
                "source_type": snap.source_type,
                "source_name": snap.source_name,
                "timestamp": snap.timestamp,
                "input_tokens": snap.input_tokens,
                "output_tokens": snap.output_tokens,
                "compression_ratio": snap.compression_ratio,
                "original": self._originals.get(snap.packet_id, ""),
                "compressed": self._compressed.get(snap.packet_id, ""),
            })
        return timeline

    @property
    def timeline(self) -> list[ContextSnapshot]:
        """All recorded snapshots in order."""
        return list(self._snapshots)

    def diff(self, packet_id: str) -> dict:
        """Show what was changed: original vs compressed, what was pruned."""
        original = self._originals.get(packet_id, "")
        compressed = self._compressed.get(packet_id, "")
        orig_tokens = len(original.split()) if original else 0
        comp_tokens = len(compressed.split()) if compressed else 0
        pruned = orig_tokens - comp_tokens
        return {
            "original": original,
            "compressed": compressed,
            "pruned_tokens": max(pruned, 0),
            "kept_ratio": comp_tokens / max(orig_tokens, 1),
        }
