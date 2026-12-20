#!/usr/bin/env python3
"""Web Research Showcase — demonstrates 70-95% compression on web content."""
from __future__ import annotations
import sys
import os
from pathlib import Path

# Add project roots to path
sys.path.insert(0, str(Path(__file__).parent.parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).parent.parent))

from context_compiler.metrics.memory import InMemorySink
from context_compiler.metrics.broadcast import BroadcastSink


TASK = (
    "Research and compare the top 5 Python LLM frameworks in 2026. "
    "For each, find: GitHub stars, key features, latest release, and primary use case. "
    "Search the web, fetch relevant pages, and produce a comparison table."
)


def format_summary(packets: list, task: str) -> str:
    """Format metrics into a human-readable summary."""
    if not packets:
        return "No interceptions recorded."

    total_input = sum(p.input_tokens for p in packets)
    total_output = sum(p.output_tokens for p in packets)
    total_saved = total_input - total_output
    total_pii = sum(p.pii_count for p in packets)
    avg_quality = sum(p.quality_score for p in packets) / len(packets)
    savings_pct = ((total_saved / max(total_input, 1)) * 100)

    # Estimate cost savings (Claude Sonnet input: $3/M tokens)
    cost_saved = (total_saved / 1_000_000) * 3.0

    lines = [
        f"{'=' * 50}",
        f"Showcase Results",
        f"{'=' * 50}",
        f"Task: {task[:80]}",
        f"Steps: {len(packets)}",
        f"Total input tokens: {total_input:,}",
        f"Total output tokens: {total_output:,}",
        f"Compression: {savings_pct:.1f}%",
        f"Avg quality: {avg_quality:.2f}",
        f"PII detected: {total_pii}",
        f"Estimated cost savings: ${cost_saved:.4f}",
        f"{'=' * 50}",
    ]

    # Per-source breakdown
    sources: dict = {}
    for p in packets:
        key = f"{p.source_type}/{p.source_name}"
        if key not in sources:
            sources[key] = {"count": 0, "input": 0, "output": 0, "pii": 0}
        sources[key]["count"] += 1
        sources[key]["input"] += p.input_tokens
        sources[key]["output"] += p.output_tokens
        sources[key]["pii"] += p.pii_count

    lines.append(f"\n{'Source':<30} {'Calls':>6} {'In':>10} {'Out':>10} {'Saved':>10}")
    lines.append(f"{'-'*30} {'-'*6} {'-'*10} {'-'*10} {'-'*10}")
    for src, s in sorted(sources.items(), key=lambda x: x[1]["input"], reverse=True):
        saved = s["input"] - s["output"]
        lines.append(f"{src:<30} {s['count']:>6} {s['input']:>10,} {s['output']:>10,} {saved:>10,}")

    return "\n".join(lines)


def _mock_run() -> dict:
    """Return realistic fake metrics for testing without API keys."""
    from context_compiler.metrics.base import TelemetryPacket
    import random

    packets = []
    for i in range(12):
        source_name = random.choice(["web_search", "fetch_url", "read_file"])
        input_t = random.randint(2000, 15000)
        ratio = random.uniform(0.05, 0.4) if source_name == "fetch_url" else random.uniform(0.3, 0.7)
        output_t = int(input_t * ratio)
        packets.append(TelemetryPacket(
            agent_id="deep-agent",
            source_type="tool",
            source_name=source_name,
            input_tokens=input_t,
            output_tokens=output_t,
            compression_ratio=ratio,
            quality_score=random.uniform(0.92, 0.99),
            pii_count=random.choice([0, 0, 0, 1]),
        ))
    return {"packets": packets, "task": TASK}


def run(mock: bool = False) -> dict:
    """Run the web research showcase. Returns metrics dict."""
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
        metrics_sink=broadcast, agent_id="showcase-web-research",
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
