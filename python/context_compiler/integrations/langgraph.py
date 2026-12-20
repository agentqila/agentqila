"""LangGraph integration — wraps ToolNode to intercept all tool outputs.

Usage::

    from langgraph.graph import StateGraph
    from context_compiler.integrations.langgraph import CCToolNode

    cc = ContextInterceptor(guardrails=True)

    tools = [search_tool, code_tool]
    graph = StateGraph(AgentState)
    graph.add_node("agent", agent_node)
    graph.add_node("tools", CCToolNode(tools, interceptor=cc))

This is the local-mode path: it compresses tool outputs and applies guardrails in this process. In shared mode, with the
embedded runtime (``context_compiler.embedded.Runtime``), governance of a LangChain / LangGraph application (the model
calls, and a check before each tool runs) is ``context_compiler.embedded_langchain`` (``GovernedMiddleware``,
``govern_chat_model``, ``governed_tool_node``); see docs/framework-middleware.md.
"""
from __future__ import annotations
import logging
from typing import Any

logger = logging.getLogger("context_compiler.integrations.langgraph")


class CCToolNode:
    """Wraps LangGraph's ToolNode to intercept all tool outputs via AQ.

    Drop-in replacement for ToolNode — same interface, adds compression + guardrails.
    """

    def __init__(self, tools: list[Any], interceptor: Any):
        self._cc = interceptor
        self._tools = tools
        self._tool_node = None

    def _get_node(self) -> Any:
        if self._tool_node is None:
            try:
                from langgraph.prebuilt import ToolNode
            except ImportError:
                raise ImportError("langgraph not installed. pip install agentqila[langgraph]")
            self._tool_node = ToolNode(self._tools)
        return self._tool_node

    def __call__(self, state: Any) -> Any:
        """Execute tools and intercept results via AQ."""
        node = self._get_node()
        result = node(state)

        # Intercept tool messages in the result
        if isinstance(result, dict) and "messages" in result:
            processed_messages = []
            for msg in result["messages"]:
                if hasattr(msg, "content") and isinstance(msg.content, str):
                    compressed = self._cc.intercept_value(
                        msg.content, source="tool",
                        name=getattr(msg, "name", "langgraph_tool"),
                    )
                    # Create new message with compressed content
                    try:
                        from langchain_core.messages import ToolMessage
                        new_msg = ToolMessage(
                            content=str(compressed),
                            tool_call_id=getattr(msg, "tool_call_id", ""),
                            name=getattr(msg, "name", ""),
                        )
                        processed_messages.append(new_msg)
                    except ImportError:
                        processed_messages.append(msg)
                else:
                    processed_messages.append(msg)
            result = {**result, "messages": processed_messages}

        return result


class CCChatModel:
    """Wraps a LangChain ChatModel to intercept all LLM calls via AQ.

    Usage::
        from langchain_openai import ChatOpenAI
        model = CCChatModel(ChatOpenAI(model="gpt-4o"), interceptor=cc)
    """

    def __init__(self, model: Any, interceptor: Any):
        self._model = model
        self._cc = interceptor

    def __getattr__(self, name: str) -> Any:
        return getattr(self._model, name)

    def invoke(self, input: Any, **kwargs: Any) -> Any:
        """Intercept invoke — compress input messages."""
        if isinstance(input, list):
            processed = []
            for msg in input:
                if hasattr(msg, "content") and isinstance(msg.content, str) and len(msg.content) > 200:
                    source = "system_prompt" if getattr(msg, "type", "") == "system" else "user_message"
                    compressed = self._cc.intercept_value(msg.content, source=source, name="langchain_msg")
                    try:
                        new_msg = msg.copy()
                        new_msg.content = str(compressed)
                        processed.append(new_msg)
                    except Exception:
                        processed.append(msg)
                else:
                    processed.append(msg)
            input = processed

        result = self._model.invoke(input, **kwargs)

        # Scan response
        if hasattr(result, "content") and isinstance(result.content, str):
            self._cc.intercept_value(result.content, source="llm_response", name="langchain_response")

        return result
