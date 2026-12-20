"""Metrics sink protocol and telemetry packet types."""
from __future__ import annotations
import uuid
import time
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable, List, Optional


@dataclass
class TelemetryPacket:
    """A single interception event — safe to transmit (no raw content)."""
    packet_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    agent_id: str = "default"
    environment: str = "development"
    timestamp: float = field(default_factory=time.time)

    # Source
    source_type: str = "llm_call"  # llm_call | tool | mcp | rag | memory
    source_name: str = ""
    span_id: str = ""
    request_id: str = ""  # proxied request this packet belongs to (execution trace)
    run_id: str = ""                  # run (Claude Code session / subagent) this packet belongs to
    turn_seq: Optional[int] = None    # session turn of that request

    # Compression
    input_tokens: int = 0
    output_tokens: int = 0
    compression_ratio: float = 1.0
    quality_score: float = 1.0
    latency_ms: float = 0.0

    # Safety
    pii_count: int = 0
    pii_types: List[str] = field(default_factory=list)
    pii_redacted: bool = False
    secrets_count: int = 0
    blocked: bool = False

    # Content moderation
    safety_score: float = 1.0         # 1.0 = clean, 0.0 = unsafe
    moderation_flags: List[str] = field(default_factory=list)  # ["profanity", "harassment"]

    # Guardrails
    guardrail_triggered: bool = False
    guardrail_action: str = ""
    guardrail_rule: str = ""

    # Quality sub-scores
    completeness: float = 1.0         # fraction of key entities preserved
    redundancy_removed: float = 0.0   # fraction of duplicate content removed
    structure_preserved: float = 1.0  # structural elements (functions, classes) intact

    # Token estimation provenance
    token_estimation_method: str = "word_count_1.33x"

    # Session/user grouping (Phoenix/Langfuse-style)
    session_id: str = ""
    user_id: str = ""


@dataclass
class InterceptionMeta:
    """Metadata attached to intercepted results."""
    input_tokens: int = 0
    output_tokens: int = 0
    compression_ratio: float = 1.0
    pii_detected: int = 0
    pii_redacted: bool = False
    guardrail_passed: bool = True
    latency_ms: float = 0.0
    source: str = ""
    name: str = ""


@runtime_checkable
class MetricsSink(Protocol):
    """Interface for metrics backends."""

    def emit(self, packet: TelemetryPacket) -> None:
        """Record a telemetry packet."""
        ...

    def flush(self) -> None:
        """Flush any buffered packets."""
        ...

    def close(self) -> None:
        """Release resources."""
        ...
