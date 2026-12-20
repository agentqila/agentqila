#!/usr/bin/env python3
"""Code Audit Showcase — demonstrates safety scanning (PII, secrets, injection)."""
from __future__ import annotations
import sys
import os
from pathlib import Path

# Add project roots to path
sys.path.insert(0, str(Path(__file__).parent.parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).parent.parent))

from context_compiler.metrics.memory import InMemorySink
from context_compiler.metrics.broadcast import BroadcastSink
from demo.showcases.web_research import format_summary


TASK = (
    "Audit the AgentQila Python codebase for security issues: "
    "hardcoded secrets, PII patterns, unsafe eval/exec usage, and SQL injection risks."
)


def _mock_run() -> dict:
    """Return realistic fake metrics for a security audit run."""
    from context_compiler.metrics.base import TelemetryPacket
    import random

    packets = []
    # Phase 1: directory listing and structure discovery
    for _ in range(3):
        input_t = random.randint(800, 2500)
        ratio = random.uniform(0.4, 0.65)
        packets.append(TelemetryPacket(
            agent_id="deep-agent",
            source_type="tool",
            source_name="list_directory",
            input_tokens=input_t,
            output_tokens=int(input_t * ratio),
            compression_ratio=ratio,
            quality_score=random.uniform(0.95, 0.99),
            pii_count=0,
        ))

    # Phase 2: search for dangerous patterns
    search_patterns = [
        "eval", "exec", "subprocess", "hardcoded.*key",
        "password", "SQL.*inject", "os\\.system",
    ]
    for pat in search_patterns:
        input_t = random.randint(1500, 6000)
        ratio = random.uniform(0.25, 0.55)
        packets.append(TelemetryPacket(
            agent_id="deep-agent",
            source_type="tool",
            source_name="search_code",
            input_tokens=input_t,
            output_tokens=int(input_t * ratio),
            compression_ratio=ratio,
            quality_score=random.uniform(0.93, 0.98),
            pii_count=random.choice([0, 0, 1]),
        ))

    # Phase 3: read flagged files for detailed audit
    for _ in range(5):
        input_t = random.randint(3000, 12000)
        ratio = random.uniform(0.15, 0.45)
        pii = random.choice([0, 0, 1, 2, 3])
        packets.append(TelemetryPacket(
            agent_id="deep-agent",
            source_type="tool",
            source_name="read_file",
            input_tokens=input_t,
            output_tokens=int(input_t * ratio),
            compression_ratio=ratio,
            quality_score=random.uniform(0.90, 0.97),
            pii_count=pii,
        ))

    return {"packets": packets, "task": TASK}


def run(mock: bool = False) -> dict:
    """Run the code audit showcase. Returns metrics dict."""
    if mock:
        result = _mock_run()
        print(format_summary(result["packets"], result["task"]))
        return result

    # Check for API key
    if not os.environ.get("ANTHROPIC_API_KEY") and not os.environ.get("OPENAI_API_KEY"):
        print("Error: Set ANTHROPIC_API_KEY or OPENAI_API_KEY")
        return {"packets": [], "task": TASK, "error": "no_api_key"}

    # Fresh sink for this showcase
    sink = InMemorySink()
    sinks = [sink]

    dsn = os.environ.get("CC_METRICS_DSN", "")
    if dsn:
        try:
            from context_compiler.metrics.postgres import PostgresSink
            sinks.append(PostgresSink(dsn))
        except Exception:
            pass

    broadcast = BroadcastSink(sinks=sinks)

    from context_compiler import ContextInterceptor
    cc = ContextInterceptor(
        level="O2", safety=True, redact_pii=True,
        metrics_sink=broadcast, agent_id="showcase-code-audit",
        store_content=True,
    )

    # Patch deep_agent's aq instance
    from demo import deep_agent
    original_cc = deep_agent.cc
    original_sink = deep_agent._memory_sink
    deep_agent.cc = cc
    deep_agent._memory_sink = sink

    # Re-wrap tools
    from demo.deep_agent import TOOL_FUNCTIONS
    original_fns = {}
    raw_fns = {
        "read_file": deep_agent.read_file,
        "list_directory": deep_agent.list_directory,
        "search_code": deep_agent.search_code,
        "run_shell": deep_agent.run_shell,
        "run_python": deep_agent.run_python,
        "web_search": deep_agent.web_search,
        "fetch_url": deep_agent.fetch_url,
        "compress_text": deep_agent.compress_text,
    }
    for name, fn in raw_fns.items():
        original_fns[name] = TOOL_FUNCTIONS.get(name)
        TOOL_FUNCTIONS[name] = cc.intercept(fn, source="tool", name=name)

    try:
        deep_agent.run_agent(TASK, max_steps=15)
    except Exception as e:
        print(f"Showcase error: {e}")
    finally:
        # Restore
        deep_agent.cc = original_cc
        deep_agent._memory_sink = original_sink
        for name, fn in original_fns.items():
            if fn is not None:
                TOOL_FUNCTIONS[name] = fn

    packets = sink.packets
    summary = format_summary(packets, TASK)
    print(summary)

    return {"packets": packets, "task": TASK}


if __name__ == "__main__":
    mock = "--mock" in sys.argv
    run(mock=mock)
