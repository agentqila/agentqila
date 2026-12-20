#!/usr/bin/env python3
"""Run all showcases sequentially and produce aggregate report."""
from __future__ import annotations
import sys
import os
from pathlib import Path

# Add project roots to path
sys.path.insert(0, str(Path(__file__).parent.parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).parent.parent))

from demo.showcases import web_research, code_audit, cost_analysis
from demo.showcases.web_research import format_summary


def main():
    mock = "--mock" in sys.argv
    results = {}

    for name, showcase in [("Web Research", web_research), ("Code Audit", code_audit), ("Cost Analysis", cost_analysis)]:
        print(f"\n{'#' * 60}")
        print(f"# {name}")
        print(f"{'#' * 60}\n")
        try:
            results[name] = showcase.run(mock=mock)
        except Exception as e:
            print(f"[{name} FAILED]: {e}")
            results[name] = {"packets": [], "error": str(e)}

    # Aggregate
    all_packets = []
    for r in results.values():
        all_packets.extend(r.get("packets", []))

    print(f"\n{'#' * 60}")
    print(f"# AGGREGATE")
    print(f"{'#' * 60}")
    print(format_summary(all_packets, "All showcases combined"))


if __name__ == "__main__":
    main()
