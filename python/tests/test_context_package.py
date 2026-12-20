"""Tests for cross-agent context sharing."""
from __future__ import annotations

import json
import pytest
from context_compiler.context_package import ContextPackage, ContextExporter
from context_compiler.interceptor import ContextInterceptor


SAMPLE_TEXT = (
    "The quick brown fox jumps over the lazy dog. "
    "This sentence provides additional context about the fox and the dog. "
    "Furthermore, we can observe that the relationship between these two "
    "animals is a classic example used in typography and testing. "
    "The fox is known for its agility while the dog prefers a more "
    "relaxed approach to life in the countryside."
)


class TestContextPackage:
    def test_export_creates_package(self):
        exporter = ContextExporter()
        exporter.record("pkt-1", "tool", "fetch_url", "compressed output", 100, 40, 0)
        exporter.record("pkt-2", "rag", "chunk_1", "compressed chunk", 200, 80, 2)

        package = exporter.export("agent-A", "span-123")

        assert isinstance(package, ContextPackage)
        assert package.source_agent_id == "agent-A"
        assert package.span_id == "span-123"
        assert len(package.entries) == 2
        assert package.total_tokens == 120  # 40 + 80
        assert package.entries[0]["packet_id"] == "pkt-1"
        assert package.entries[1]["source_type"] == "rag"

    def test_package_to_json_roundtrip(self):
        exporter = ContextExporter()
        exporter.record("pkt-1", "tool", "search", "result summary", 150, 60, 1)

        original = exporter.export("agent-B", "span-456")
        json_str = original.to_json()

        # Verify it's valid JSON
        parsed = json.loads(json_str)
        assert parsed["source_agent_id"] == "agent-B"

        # Roundtrip
        restored = ContextPackage.from_json(json_str)
        assert restored.package_id == original.package_id
        assert restored.source_agent_id == original.source_agent_id
        assert restored.span_id == original.span_id
        assert restored.total_tokens == original.total_tokens
        assert len(restored.entries) == len(original.entries)
        assert restored.compression_summary == original.compression_summary

    def test_package_to_prompt(self):
        exporter = ContextExporter()
        exporter.record("pkt-1", "tool", "fetch_url", "Page content here", 100, 50, 0)
        exporter.record("pkt-2", "rag", "doc_1", "Document excerpt", 80, 30, 0)

        package = exporter.export("agent-C", "span-789")
        prompt = package.to_prompt()

        assert "[tool/fetch_url]" in prompt
        assert "Page content here" in prompt
        assert "[rag/doc_1]" in prompt
        assert "Document excerpt" in prompt
        assert "---" in prompt  # separator between entries

    def test_compression_summary(self):
        exporter = ContextExporter()
        exporter.record("pkt-1", "tool", "t1", "out1", 100, 40, 3)
        exporter.record("pkt-2", "tool", "t2", "out2", 200, 60, 1)

        package = exporter.export("agent-D", "span-abc")

        summary = package.compression_summary
        assert summary["original_tokens"] == 300
        assert summary["compressed_tokens"] == 100
        assert summary["ratio"] == round(100 / 300, 4)
        assert summary["pii_redacted"] == 4

    def test_empty_export(self):
        exporter = ContextExporter()
        package = exporter.export("agent-E", "span-empty")

        assert len(package.entries) == 0
        assert package.total_tokens == 0
        assert package.compression_summary["original_tokens"] == 0
        assert package.compression_summary["compressed_tokens"] == 0
        assert package.compression_summary["ratio"] == 0.0
        assert package.to_prompt() == ""


class TestInterceptorContextSharing:
    def test_interceptor_export_import(self):
        cc = ContextInterceptor(level="O2", context_sharing=True)
        cc.intercept_value(SAMPLE_TEXT, source="tool", name="fetch")

        package = cc.export_context("span-1")
        assert isinstance(package, ContextPackage)
        assert len(package.entries) == 1
        assert package.source_agent_id == "default"

        # Import into another interceptor
        cc2 = ContextInterceptor(level="O2", context_sharing=True)
        cc2.import_context(package)
        assert len(cc2._imported_contexts) == 1
        assert cc2._imported_contexts[0].source_agent_id == "default"

    def test_feature_flag_in_features(self):
        cc = ContextInterceptor(context_sharing=True)
        assert cc.features["context_sharing"] is True

        cc2 = ContextInterceptor()
        assert cc2.features["context_sharing"] is False

    def test_export_without_flag_raises(self):
        cc = ContextInterceptor()
        with pytest.raises(RuntimeError, match="context_sharing is not enabled"):
            cc.export_context("span-1")
