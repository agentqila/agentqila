"""Microsoft Semantic Kernel integration.

Usage::

    from semantic_kernel import Kernel
    from semantic_kernel.connectors.ai.open_ai import AzureChatCompletion
    from context_compiler.integrations.semantic_kernel import cc_wrap_service

    cc = ContextInterceptor(guardrails=True)

    service = AzureChatCompletion(deployment_name="gpt-4o", endpoint="...", api_key="...")
    wrapped = cc_wrap_service(service, cc)

    kernel = Kernel()
    kernel.add_service(wrapped)
"""
from __future__ import annotations
import logging
from typing import Any
logger = logging.getLogger("context_compiler.integrations.semantic_kernel")


class CCSKChatService:
    """Wraps a Semantic Kernel ChatCompletion service with AQ interception."""

    def __init__(self, service: Any, interceptor: Any):
        self._service = service
        self._cc = interceptor

    def __getattr__(self, name: str) -> Any:
        return getattr(self._service, name)

    async def get_chat_message_contents(self, chat_history: Any, settings: Any = None, **kwargs: Any) -> Any:
        """Intercept chat completion — compress history, scan PII."""
        # Compress large messages in chat history
        if hasattr(chat_history, 'messages'):
            for msg in chat_history.messages:
                if hasattr(msg, 'content') and isinstance(msg.content, str) and len(msg.content) > 200:
                    role = getattr(msg, 'role', 'user')
                    source = "system_prompt" if str(role) == "system" else (
                        "tool" if str(role) == "tool" else "user_message"
                    )
                    compressed = self._cc.intercept_value(msg.content, source=source, name="sk_message")
                    msg.content = str(compressed)

        result = await self._service.get_chat_message_contents(chat_history, settings, **kwargs)

        # Scan response
        if result:
            for msg in result:
                if hasattr(msg, 'content') and isinstance(msg.content, str):
                    self._cc.intercept_value(msg.content, source="llm_response", name="sk_response")

        return result

    async def get_streaming_chat_message_contents(self, chat_history: Any, settings: Any = None, **kwargs: Any) -> Any:
        """Intercept streaming — compress input, pass through stream."""
        if hasattr(chat_history, 'messages'):
            for msg in chat_history.messages:
                if hasattr(msg, 'content') and isinstance(msg.content, str) and len(msg.content) > 200:
                    role = getattr(msg, 'role', 'user')
                    source = "system_prompt" if str(role) == "system" else "user_message"
                    compressed = self._cc.intercept_value(msg.content, source=source, name="sk_message")
                    msg.content = str(compressed)

        return self._service.get_streaming_chat_message_contents(chat_history, settings, **kwargs)


def cc_wrap_service(service: Any, interceptor: Any) -> CCSKChatService:
    """Wrap a Semantic Kernel chat service with AQ interception."""
    return CCSKChatService(service, interceptor)
