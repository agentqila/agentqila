"""CrewAI integration — wraps tools for AQ interception.

Usage::

    from crewai import Agent, Task, Crew
    from context_compiler.integrations.crewai import cc_wrap_tools

    cc = ContextInterceptor(guardrails=True)

    tools = cc_wrap_tools([SearchTool(), CodeTool()], interceptor=cc)
    agent = Agent(role="researcher", tools=tools)
"""
from __future__ import annotations
import logging
from typing import Any, List

logger = logging.getLogger("context_compiler.integrations.crewai")


def cc_wrap_tools(tools: List[Any], interceptor: Any) -> List[Any]:
    """Wrap a list of CrewAI tools with AQ interception.

    Each tool's _run method is wrapped to compress + scan the output.
    """
    wrapped = []
    for tool in tools:
        wrapped.append(CCCrewTool(tool, interceptor))
    return wrapped


class CCCrewTool:
    """Wraps a CrewAI tool to intercept its output via AQ."""

    def __init__(self, tool: Any, interceptor: Any):
        self._tool = tool
        self._cc = interceptor

    def __getattr__(self, name: str) -> Any:
        return getattr(self._tool, name)

    def _run(self, *args: Any, **kwargs: Any) -> str:
        """Run the tool and intercept the result."""
        raw_result = self._tool._run(*args, **kwargs)
        compressed = self._cc.intercept_value(
            str(raw_result), source="tool",
            name=getattr(self._tool, "name", "crewai_tool"),
        )
        return str(compressed)

    def run(self, *args: Any, **kwargs: Any) -> str:
        """Public run method — delegates to _run."""
        return self._run(*args, **kwargs)
