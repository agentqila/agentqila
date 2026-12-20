#!/usr/bin/env python3
"""Run one demo on a throwaway AgentQila stack and print the figures read back from the dashboard.

    python examples/run_demo.py --list
    python examples/run_demo.py python-openai            # keyless: the labelled scripted provider
    python examples/run_demo.py python-openai --live     # the real provider, with YOUR key in the environment

See examples/README.md. Needs a source checkout, Docker (or --dsn of a throwaway Postgres server), and the packages named
in the demo's requirements.txt. Nothing touches ~/.context-compiler or the live dashboard and proxy.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "_common"))

import registry  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("name", nargs="?", help="the demo (see --list)")
    ap.add_argument("--list", action="store_true", help="list the demos and what each needs")
    ap.add_argument("--live", action="store_true", help="use the real provider with your own key (spends money; never printed)")
    ap.add_argument("--dsn", default=None, help="admin DSN of a throwaway Postgres server (default CC_DEMO_DSN, else a Docker container)")
    ap.add_argument("--python", default=None, help="the interpreter that runs the demo script (default: this one)")
    ap.add_argument("--no-baseline", action="store_true", help="skip the run without AgentQila")
    ap.add_argument("--keep", action="store_true", help="wait before tearing the stack down, so you can open the dashboard")
    ap.add_argument("--json", action="store_true", help="also print the read-back figures as JSON")
    args = ap.parse_args(argv)
    if args.list or not args.name:
        print(registry.listing())
        return 0 if args.list else 2
    demo = registry.DEMOS.get(args.name)
    if demo is None:
        print(f"unknown demo {args.name!r}; run with --list")
        return 2
    import harness
    return registry.RUNNERS[demo["kind"]](harness, demo, args)


if __name__ == "__main__":
    sys.exit(main())
