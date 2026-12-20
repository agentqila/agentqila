#!/usr/bin/env python3
"""Cost Analysis Showcase — self-dogfooding compression across O0-O3 levels."""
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
    "Analyze AgentQila's own compression performance. "
    "Read 10 source files of varying types, compress each at O0 through O3, "
    "and produce a comparison report."
)


def _mock_run() -> dict:
    """Return realistic fake metrics for a cross-level compression analysis."""
    from context_compiler.metrics.base import TelemetryPacket
    import random

    packets = []

    # Simulate reading 10 source files
    file_types = [
        ("interceptor.py", 4500),
        ("guardrails.py", 3200),
        ("compiler.py", 5800),
        ("metrics/base.py", 1800),
        ("metrics/memory.py", 900),
        ("safety.py", 2600),
        ("manifest.py", 3400),
        ("dashboard.py", 6200),
        ("deep_agent.py", 4100),
        ("Cargo.toml", 1200),
    ]

    for fname, base_tokens in file_types:
        # read_file call
        input_t = base_tokens + random.randint(-200, 200)
        ratio = random.uniform(0.35, 0.60)
        packets.append(TelemetryPacket(
            agent_id="deep-agent",
            source_type="tool",
            source_name="read_file",
            input_tokens=input_t,
            output_tokens=int(input_t * ratio),
            compression_ratio=ratio,
            quality_score=random.uniform(0.94, 0.99),
            pii_count=0,
        ))

        # compress_text calls at each level (O0 through O3)
        for level_idx, level in enumerate(["O0", "O1", "O2", "O3"]):
            # Higher levels compress more aggressively
            level_ratio = max(0.05, 1.0 - (level_idx * 0.22) + random.uniform(-0.08, 0.08))
            compress_input = base_tokens + random.randint(-100, 100)
            compress_output = int(compress_input * level_ratio)
            # Quality degrades slightly at higher compression
            quality = min(0.99, 1.0 - (level_idx * 0.015) + random.uniform(-0.01, 0.01))
            packets.append(TelemetryPacket(
                agent_id="deep-agent",
                source_type="tool",
                source_name="compress_text",
                input_tokens=compress_input,
                output_tokens=compress_output,
                compression_ratio=level_ratio,
                quality_score=quality,
                pii_count=0,
            ))

    return {"packets": packets, "task": TASK}


def run(mock: bool = False) -> dict:
    """Run the cost analysis showcase. Returns metrics dict."""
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
        metrics_sink=broadcast, agent_id="showcase-cost-analysis",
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
        deep_agent.run_agent(TASK, max_steps=20)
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
