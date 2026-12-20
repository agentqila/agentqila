"""Context lineage — track the origin, transformations, and destination of every piece of context."""
from __future__ import annotations
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class LineageEvent:
    """A single transformation in a content's lifecycle."""
    event_type: str       # "ingested", "compressed", "redacted", "deduped", "summarized", "exported", "delivered"
    timestamp: float = field(default_factory=time.time)
    detail: dict = field(default_factory=dict)


@dataclass
class LineageNode:
    """Tracks the full lifecycle of one piece of content."""
    packet_id: str
    origin: str             # "tool/fetch_url", "rag/chunk_1", "llm_call/user_message"
    source_type: str
    source_name: str
    agent_id: str
    span_id: str
    original_tokens: int = 0
    current_tokens: int = 0
    events: list[LineageEvent] = field(default_factory=list)
    children: list[str] = field(default_factory=list)   # packet_ids derived from this
    parent: str = ""                                     # packet_id this was derived from

    def add_event(self, event_type: str, **detail) -> None:
        self.events.append(LineageEvent(event_type=event_type, detail=detail))

    @property
    def transformations(self) -> list[str]:
        return [e.event_type for e in self.events]

    @property
    def compression_chain(self) -> str:
        """Human-readable transformation chain."""
        parts = [self.origin]
        for e in self.events:
            if e.event_type == "ingested":
                continue
            parts.append(e.event_type)
        return " → ".join(parts)


class LineageTracker:
    """Tracks context lineage across an entire session."""

    def __init__(self):
        self._nodes: dict[str, LineageNode] = {}  # packet_id → node

    def ingest(
        self,
        packet_id: str,
        source_type: str,
        source_name: str,
        agent_id: str,
        span_id: str,
        original_tokens: int,
        current_tokens: int,
        parent_packet_id: str = "",
    ) -> LineageNode:
        """Record a new content ingestion."""
        node = LineageNode(
            packet_id=packet_id,
            origin=f"{source_type}/{source_name}",
            source_type=source_type,
            source_name=source_name,
            agent_id=agent_id,
            span_id=span_id,
            original_tokens=original_tokens,
            current_tokens=current_tokens,
            parent=parent_packet_id,
        )
        node.add_event("ingested", tokens=original_tokens)
        self._nodes[packet_id] = node

        # Link parent → child
        if parent_packet_id and parent_packet_id in self._nodes:
            self._nodes[parent_packet_id].children.append(packet_id)

        return node

    def record_transformation(
        self,
        packet_id: str,
        event_type: str,
        tokens_after: int = 0,
        **detail: Any,
    ) -> None:
        """Record a transformation on existing content."""
        node = self._nodes.get(packet_id)
        if node is None:
            return
        node.add_event(event_type, tokens_after=tokens_after, **detail)
        if tokens_after > 0:
            node.current_tokens = tokens_after

    def get(self, packet_id: str) -> LineageNode | None:
        """Get lineage for a specific packet."""
        return self._nodes.get(packet_id)

    def trace_back(self, packet_id: str) -> list[LineageNode]:
        """Trace lineage back to the root origin."""
        chain = []
        current = packet_id
        visited = set()
        while current and current not in visited:
            visited.add(current)
            node = self._nodes.get(current)
            if node is None:
                break
            chain.append(node)
            current = node.parent
        return list(reversed(chain))

    def trace_forward(self, packet_id: str) -> list[LineageNode]:
        """Trace all descendants of a content piece."""
        result = []
        queue = [packet_id]
        visited = set()
        while queue:
            pid = queue.pop(0)
            if pid in visited:
                continue
            visited.add(pid)
            node = self._nodes.get(pid)
            if node:
                result.append(node)
                queue.extend(node.children)
        return result

    def summary(self) -> dict:
        """Summary statistics for the lineage graph."""
        total = len(self._nodes)
        by_source = {}
        total_original = 0
        total_current = 0
        transformations = {}

        for node in self._nodes.values():
            by_source[node.origin] = by_source.get(node.origin, 0) + 1
            total_original += node.original_tokens
            total_current += node.current_tokens
            for t in node.transformations:
                transformations[t] = transformations.get(t, 0) + 1

        return {
            "total_nodes": total,
            "by_source": by_source,
            "total_original_tokens": total_original,
            "total_current_tokens": total_current,
            "savings_pct": round((1 - total_current / max(total_original, 1)) * 100, 1),
            "transformations": transformations,
        }

    @property
    def nodes(self) -> list[LineageNode]:
        return list(self._nodes.values())

    def to_graph(self) -> dict:
        """Export as a graph structure for visualization."""
        nodes = []
        edges = []
        for node in self._nodes.values():
            nodes.append({
                "id": node.packet_id,
                "label": node.origin,
                "tokens": node.current_tokens,
                "transformations": node.transformations,
            })
            if node.parent:
                edges.append({"from": node.parent, "to": node.packet_id})
            for child in node.children:
                edges.append({"from": node.packet_id, "to": child})
        return {"nodes": nodes, "edges": edges}

    def reset(self):
        self._nodes.clear()
