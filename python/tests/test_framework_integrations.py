"""Tests for agent framework integrations."""
from __future__ import annotations
from unittest.mock import MagicMock
from context_compiler import ContextInterceptor
from context_compiler.metrics.memory import InMemorySink


def test_strands_integration_imports():
    from context_compiler.integrations.strands import CCBedrockModel, CCStrandsAgent
    assert CCBedrockModel is not None
    assert CCStrandsAgent is not None


def test_langgraph_integration_imports():
    from context_compiler.integrations.langgraph import CCToolNode, CCChatModel
    assert CCToolNode is not None
    assert CCChatModel is not None


def test_crewai_integration_imports():
    from context_compiler.integrations.crewai import cc_wrap_tools, CCCrewTool
    assert cc_wrap_tools is not None


def test_autogen_integration_imports():
    from context_compiler.integrations.autogen import CCMessageFilter
    assert CCMessageFilter is not None


def test_llamaindex_integration_imports():
    from context_compiler.integrations.llamaindex import CCCallbackHandler, cc_wrap_retriever
    assert CCCallbackHandler is not None


def test_wrap_strands_method():
    cc = ContextInterceptor()
    model = cc.wrap_strands("anthropic.claude-sonnet-4-20250514")
    from context_compiler.integrations.strands import CCBedrockModel
    assert isinstance(model, CCBedrockModel)


def test_autogen_message_filter():
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink)
    from context_compiler.integrations.autogen import CCMessageFilter

    filt = CCMessageFilter(cc)
    sender = MagicMock()
    sender.name = "researcher"

    # Short message — no compression
    result = filt.before_send(sender, "hello", None, False)
    assert result == "hello"

    # Long message — compressed
    long_msg = "data point " * 100
    result = filt.before_send(sender, long_msg, None, False)
    assert isinstance(result, str)


def test_crewai_wrap_tools():
    sink = InMemorySink()
    cc = ContextInterceptor(level="O2", metrics_sink=sink)
    from context_compiler.integrations.crewai import cc_wrap_tools

    mock_tool = MagicMock()
    mock_tool.name = "test_tool"
    mock_tool._run.return_value = "result data " * 50

    wrapped = cc_wrap_tools([mock_tool], cc)
    assert len(wrapped) == 1
    result = wrapped[0]._run("query")
    assert isinstance(result, str)
    assert len(sink.packets) > 0
