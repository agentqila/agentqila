"""Tests for context lineage tracking."""
from __future__ import annotations
from context_compiler.lineage import LineageTracker, LineageNode


def test_ingest_creates_node():
    tracker = LineageTracker()
    node = tracker.ingest("pkt-1", "tool", "fetch_url", "agent-1", "span-1", 5000, 5000)
    assert node.packet_id == "pkt-1"
    assert node.origin == "tool/fetch_url"
    assert node.original_tokens == 5000
    assert "ingested" in node.transformations


def test_record_transformation():
    tracker = LineageTracker()
    tracker.ingest("pkt-1", "tool", "fetch_url", "agent-1", "span-1", 5000, 5000)
    tracker.record_transformation("pkt-1", "compressed", tokens_after=1500, level="O2")
    tracker.record_transformation("pkt-1", "redacted", tokens_after=1490, pii_count=2)

    node = tracker.get("pkt-1")
    assert node.current_tokens == 1490
    assert node.transformations == ["ingested", "compressed", "redacted"]
    assert node.compression_chain == "tool/fetch_url → compressed → redacted"


def test_parent_child_linking():
    tracker = LineageTracker()
    tracker.ingest("pkt-parent", "tool", "fetch_url", "agent-1", "span-1", 5000, 500)
    tracker.ingest("pkt-child", "tool", "summarize", "agent-2", "span-2", 500, 100, parent_packet_id="pkt-parent")

    parent = tracker.get("pkt-parent")
    child = tracker.get("pkt-child")
    assert "pkt-child" in parent.children
    assert child.parent == "pkt-parent"


def test_trace_back():
    tracker = LineageTracker()
    tracker.ingest("root", "rag", "doc", "a1", "s1", 10000, 10000)
    tracker.ingest("mid", "tool", "compress", "a1", "s1", 10000, 2000, parent_packet_id="root")
    tracker.ingest("leaf", "tool", "export", "a2", "s2", 2000, 500, parent_packet_id="mid")

    chain = tracker.trace_back("leaf")
    assert len(chain) == 3
    assert chain[0].packet_id == "root"
    assert chain[2].packet_id == "leaf"


def test_trace_forward():
    tracker = LineageTracker()
    tracker.ingest("root", "tool", "fetch", "a1", "s1", 5000, 5000)
    tracker.ingest("child1", "tool", "compress", "a1", "s1", 5000, 1000, parent_packet_id="root")
    tracker.ingest("child2", "tool", "export", "a2", "s2", 5000, 800, parent_packet_id="root")

    descendants = tracker.trace_forward("root")
    assert len(descendants) == 3
    ids = [n.packet_id for n in descendants]
    assert "root" in ids
    assert "child1" in ids
    assert "child2" in ids


def test_summary():
    tracker = LineageTracker()
    tracker.ingest("p1", "tool", "fetch_url", "a1", "s1", 5000, 1000)
    tracker.ingest("p2", "tool", "read_file", "a1", "s1", 3000, 3000)
    tracker.ingest("p3", "rag", "chunk", "a1", "s1", 2000, 500)

    s = tracker.summary()
    assert s["total_nodes"] == 3
    assert s["total_original_tokens"] == 10000
    assert s["total_current_tokens"] == 4500
    assert s["savings_pct"] == 55.0


def test_to_graph():
    tracker = LineageTracker()
    tracker.ingest("p1", "tool", "fetch", "a1", "s1", 5000, 5000)
    tracker.ingest("p2", "tool", "compress", "a1", "s1", 5000, 1000, parent_packet_id="p1")

    graph = tracker.to_graph()
    assert len(graph["nodes"]) == 2
    assert len(graph["edges"]) >= 1


def test_missing_packet_returns_none():
    tracker = LineageTracker()
    assert tracker.get("nonexistent") is None


def test_reset_clears():
    tracker = LineageTracker()
    tracker.ingest("p1", "tool", "fetch", "a1", "s1", 100, 100)
    assert len(tracker.nodes) == 1
    tracker.reset()
    assert len(tracker.nodes) == 0


def test_transformation_on_missing_packet_is_noop():
    tracker = LineageTracker()
    tracker.record_transformation("ghost", "compressed", tokens_after=100)
    assert tracker.get("ghost") is None
