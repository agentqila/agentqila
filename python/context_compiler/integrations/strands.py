"""AWS Strands Agents SDK integration.

Usage::

    from strands import Agent, tool
    from strands.models.bedrock import BedrockModel
    from context_compiler.integrations.strands import CCStrandsAgent

    cc = ContextInterceptor(guardrails=True)

    @tool
    @cc.intercept(source="tool")
    def search(query: str) -> str:
        return web_search(query)

    agent = CCStrandsAgent(
        interceptor=cc,
        model_id="anthropic.claude-sonnet-4-20250514",
        tools=[search],
    )
    response = agent("Analyze this codebase")

This is the local-mode path: it compresses tool outputs and applies guardrails in this process. In shared mode, with the
embedded runtime (``context_compiler.embedded.Runtime``), governance of a Strands application (the model calls, and a
check before each tool runs) is ``context_compiler.embedded_strands`` (``govern_agent``, ``govern_multi_agent``); see
docs/framework-middleware.md.
"""
from __future__ import annotations
import logging
from typing import Any, Callable, List, Optional

logger = logging.getLogger("context_compiler.integrations.strands")


class CCBedrockModel:
    """Wraps Strands BedrockModel to intercept all converse() calls via AQ.

    Falls back to raw BedrockModel if strands is not installed.
    """

    def __init__(self, interceptor: Any, model_id: str = "anthropic.claude-sonnet-4-20250514", **kwargs: Any):
        self._cc = interceptor
        self._model_id = model_id
        self._kwargs = kwargs
        self._model = None

    def _get_model(self) -> Any:
        if self._model is None:
            try:
                from strands.models.bedrock import BedrockModel
                self._model = BedrockModel(model_id=self._model_id, **self._kwargs)
            except ImportError:
                raise ImportError("strands-agents not installed. pip install strands-agents")
        return self._model

    def __getattr__(self, name: str) -> Any:
        return getattr(self._get_model(), name)

    def converse(self, **kwargs: Any) -> Any:
        """Intercept converse calls — compress messages via AQ."""
        model = self._get_model()

        # Intercept messages
        messages = kwargs.get("messages", [])
        processed = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", [])
            if isinstance(content, list):
                new_content = []
                for block in content:
                    if isinstance(block, dict) and "text" in block:
                        source = "tool" if role == "user" and "toolResult" in str(block) else (
                            "user_message" if role == "user" else "llm_response"
                        )
                        scanned = self._cc.intercept_value(block["text"], source=source, name="strands_msg")
                        new_content.append({**block, "text": str(scanned)})
                    elif isinstance(block, dict) and "toolResult" in block:
                        tr = block["toolResult"]
                        if "content" in tr and isinstance(tr["content"], list):
                            new_tr_content = []
                            for trb in tr["content"]:
                                if isinstance(trb, dict) and "text" in trb:
                                    compressed = self._cc.intercept_value(
                                        trb["text"], source="tool",
                                        name=tr.get("toolUseId", "strands_tool"),
                                    )
                                    new_tr_content.append({**trb, "text": str(compressed)})
                                else:
                                    new_tr_content.append(trb)
                            tr = {**tr, "content": new_tr_content}
                        new_content.append({"toolResult": tr})
                    else:
                        new_content.append(block)
                processed.append({**msg, "content": new_content})
            else:
                processed.append(msg)

        kwargs["messages"] = processed

        # Intercept system prompt
        system = kwargs.get("system", [])
        if system and isinstance(system, list):
            new_sys = []
            for block in system:
                if isinstance(block, dict) and "text" in block:
                    scanned = self._cc.intercept_value(block["text"], source="system_prompt", name="strands_system")
                    new_sys.append({**block, "text": str(scanned)})
                else:
                    new_sys.append(block)
            kwargs["system"] = new_sys

        return model.converse(**kwargs)


class CCStrandsAgent:
    """Convenience wrapper that creates a Strands Agent with AQ interception.

    Usage::
        agent = CCStrandsAgent(
            interceptor=cc,
            model_id="anthropic.claude-sonnet-4-20250514",
            tools=[search_tool, code_tool],
        )
        with cc.span("my-task"):
            response = agent("Analyze this")
    """

    def __init__(
        self,
        interceptor: Any,
        model_id: str = "anthropic.claude-sonnet-4-20250514",
        tools: list[Any] | None = None,
        system_prompt: str = "",
        **kwargs: Any,
    ):
        self._cc = interceptor
        self._model = CCBedrockModel(interceptor, model_id)
        self._tools = tools or []
        self._system_prompt = system_prompt
        self._kwargs = kwargs
        self._agent = None

    def _get_agent(self) -> Any:
        if self._agent is None:
            try:
                from strands import Agent
            except ImportError:
                raise ImportError("strands-agents not installed. pip install strands-agents")
            self._agent = Agent(
                model=self._model,
                tools=self._tools,
                system_prompt=self._system_prompt,
                **self._kwargs,
            )
        return self._agent

    def __call__(self, prompt: str, **kwargs: Any) -> Any:
        agent = self._get_agent()
        return agent(prompt, **kwargs)
