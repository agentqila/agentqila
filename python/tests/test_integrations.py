"""Tests for cloud provider integrations."""
from __future__ import annotations
import json
import pytest
from unittest.mock import MagicMock, patch
from context_compiler import ContextInterceptor
from context_compiler.metrics.memory import InMemorySink


def test_bedrock_wrapper_import():
    from context_compiler.integrations.aws import BedrockWrapper
    assert BedrockWrapper is not None


def test_google_wrapper_import():
    from context_compiler.integrations.google import GoogleWrapper
    assert GoogleWrapper is not None


def test_wrap_bedrock_method():
    cc = ContextInterceptor()
    mock_client = MagicMock()
    wrapped = cc.wrap_bedrock(mock_client)
    from context_compiler.integrations.aws import BedrockWrapper
    assert isinstance(wrapped, BedrockWrapper)


def test_wrap_google_method():
    cc = ContextInterceptor()
    mock_client = MagicMock()
    wrapped = cc.wrap_google(mock_client)
    from context_compiler.integrations.google import GoogleWrapper
    assert isinstance(wrapped, GoogleWrapper)


def test_bedrock_converse_intercepts_messages():
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", safety=True, metrics_sink=sink)

    mock_client = MagicMock()
    mock_client.converse.return_value = {
        "output": {"message": {"role": "assistant", "content": [{"text": "response"}]}},
    }

    wrapped = cc.wrap_bedrock(mock_client)
    wrapped.converse(
        modelId="anthropic.claude-3-sonnet",
        messages=[{
            "role": "user",
            "content": [{"text": "Hello " * 50}],
        }],
    )

    # Should have intercepted the user message
    assert len(sink.packets) > 0
    assert any(p.source_type == "user_message" for p in sink.packets)


def test_bedrock_converse_intercepts_tool_results():
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", safety=True, metrics_sink=sink)

    mock_client = MagicMock()
    mock_client.converse.return_value = {
        "output": {"message": {"role": "assistant", "content": [{"text": "response"}]}},
    }

    wrapped = cc.wrap_bedrock(mock_client)
    wrapped.converse(
        modelId="anthropic.claude-3-sonnet",
        messages=[{
            "role": "user",
            "content": [{
                "toolResult": {
                    "toolUseId": "tool_123",
                    "content": [{"text": "Large tool output " * 100}],
                }
            }],
        }],
    )

    assert any(p.source_type == "tool" for p in sink.packets)


def test_bedrock_passthrough_non_intercepted():
    cc = ContextInterceptor()
    mock_client = MagicMock()
    mock_client.list_foundation_models.return_value = {"models": []}

    wrapped = cc.wrap_bedrock(mock_client)
    result = wrapped.list_foundation_models()

    mock_client.list_foundation_models.assert_called_once()


def test_google_generate_content_intercepts():
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", safety=True, metrics_sink=sink)

    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = "Generated response"
    mock_client.models.generate_content.return_value = mock_response

    wrapped = cc.wrap_google(mock_client)
    wrapped.models.generate_content(
        model="gemini-2.0-flash",
        contents="Analyze this code " * 50,
    )

    assert any(p.source_type == "user_message" for p in sink.packets)
