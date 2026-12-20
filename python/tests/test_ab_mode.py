"""Tests for A/B mode — compressed vs passthrough comparison."""
from __future__ import annotations
from context_compiler.interceptor import ContextInterceptor
from context_compiler.metrics.memory import InMemorySink


def test_ab_mode_emits_both_variants():
    """A/B mode emits both A (compressed) and B (passthrough) packets."""
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink, ab_mode=True, context_window=0)

    html = "<html><body>" + '<nav><a href="/">Home</a></nav>' * 30 + "<main>Content here.</main></body></html>"
    cc.intercept_value(html, source="tool", name="fetch_url")

    # Should have 2 packets: A (compressed, agent_id) and B (passthrough, agent_id/B)
    assert len(sink.packets) == 2
    a_pkt = [p for p in sink.packets if "/B" not in p.agent_id][0]
    b_pkt = [p for p in sink.packets if "/B" in p.agent_id][0]

    # B is passthrough: ratio = 1.0
    assert b_pkt.compression_ratio == 1.0
    assert b_pkt.input_tokens == b_pkt.output_tokens


def test_ab_results_recorded():
    """A/B results list records per-interception comparison."""
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink, ab_mode=True, context_window=0)

    cc.intercept_value("hello world " * 50, source="tool", name="test1")
    cc.intercept_value("data data " * 100, source="tool", name="test2")

    results = cc.ab_results
    assert len(results) == 2
    assert results[0]["source"] == "tool/test1"
    assert results[1]["source"] == "tool/test2"
    assert "a_tokens" in results[0]
    assert "b_tokens" in results[0]
    assert "savings_pct" in results[0]


def test_ab_summary():
    """ab_summary() returns aggregate comparison."""
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink, ab_mode=True, context_window=0)

    cc.intercept_value("test content " * 30, source="tool", name="t1")

    s = cc.ab_summary()
    assert s["tests"] == 1
    assert s["a_label"] == "compressed"
    assert s["b_label"] == "passthrough"
    assert "savings_pct" in s


def test_ab_mode_off_no_b_packets():
    """Without ab_mode, only A packets are emitted."""
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink, ab_mode=False, context_window=0)

    cc.intercept_value("hello world " * 50, source="tool", name="test")

    assert len(sink.packets) == 1
    assert "/B" not in sink.packets[0].agent_id
    assert len(cc.ab_results) == 0


def test_ab_reset():
    """ab_reset() clears results."""
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink, ab_mode=True, context_window=0)

    cc.intercept_value("content " * 50, source="tool", name="t")
    assert len(cc.ab_results) == 1

    cc.ab_reset()
    assert len(cc.ab_results) == 0


def test_ab_in_features():
    """ab_mode appears in features dict."""
    cc = ContextInterceptor(ab_mode=True)
    assert cc.features["ab_mode"] is True

    cc2 = ContextInterceptor(ab_mode=False)
    assert cc2.features["ab_mode"] is False
