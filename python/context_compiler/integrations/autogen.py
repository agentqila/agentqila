"""Microsoft AutoGen integration — message filter for AQ interception.

Usage::

    from autogen import AssistantAgent, UserProxyAgent
    from context_compiler.integrations.autogen import CCMessageFilter

    cc = ContextInterceptor(guardrails=True)

    assistant = AssistantAgent("assistant", llm_config=llm_config)
    user_proxy = UserProxyAgent("user", code_execution_config={"work_dir": "coding"})

    # Register AQ as a message filter
    cc_filter = CCMessageFilter(cc)
    assistant.register_hook("process_message_before_send", cc_filter.before_send)
"""
from __future__ import annotations
import logging
from typing import Any, Optional

logger = logging.getLogger("context_compiler.integrations.autogen")


class CCMessageFilter:
    """AutoGen message hook that runs AQ on messages before they're sent.

    Register with agent.register_hook("process_message_before_send", filter.before_send)
    """

    def __init__(self, interceptor: Any):
        self._cc = interceptor

    def before_send(self, sender: Any, message: Any, recipient: Any, silent: bool) -> Any:
        """Hook called before a message is sent between agents."""
        if isinstance(message, str):
            if len(message) > 200:
                compressed = self._cc.intercept_value(
                    message, source="tool",
                    name=f"autogen_{getattr(sender, 'name', 'agent')}",
                )
                return str(compressed)
        elif isinstance(message, dict) and "content" in message:
            content = message["content"]
            if isinstance(content, str) and len(content) > 200:
                compressed = self._cc.intercept_value(
                    content, source="tool",
                    name=f"autogen_{getattr(sender, 'name', 'agent')}",
                )
                message = {**message, "content": str(compressed)}
        return message

    def on_tool_response(self, response: str, tool_name: str = "tool") -> str:
        """Intercept a tool response before it enters the conversation."""
        compressed = self._cc.intercept_value(response, source="tool", name=f"autogen_{tool_name}")
        return str(compressed)
