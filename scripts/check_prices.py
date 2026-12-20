#!/usr/bin/env python3
"""Diff the price table (cost_tracker.MODEL_PRICING, loaded from cc-rules data/prices.json) against Anthropic's published price table. Read-only: it never edits anything.

    python scripts/check_prices.py                 # fetch the live pricing page
    python scripts/check_prices.py --file page.md  # or check a saved copy of it

Compares, per Claude model on the page: base input, 5-minute cache write, 1-hour cache write (must equal
input x CACHE_WRITE_1H_MULTIPLIER, which the engine applies), cache read and output. Also lists models on the page
that have no row of their own (they would be priced by family fallback). Exit 1 when anything differs.
The table's one source is crates/cc-rules/data/prices.json (cost_tracker loads it through the core). After fixing it,
update python/tests/data/price_table_golden.json to match, rebuild the core (cd python && python dev_build_core.py)
and restart the proxy.
"""
from __future__ import annotations

import argparse
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
from context_compiler.cost_tracker import MODEL_PRICING  # noqa: E402

PRICING_URL = "https://platform.claude.com/docs/en/about-claude/pricing.md"
CACHE_WRITE_1H_MULTIPLIER = 2.0  # crates/cc-rules/src/cost.rs
_ROW = re.compile(r"^\|\s*(Claude [^|]+?)\s*\|(.+)\|\s*$")
_MONEY = re.compile(r"\$([0-9]+(?:\.[0-9]+)?)\s*/\s*MTok")


def model_id(name: str) -> str:
    """'Claude Opus 5.5 ([limited availability](...))' -> 'claude-opus-5-5'."""
    name = re.sub(r"\(.*", "", name).strip()
    return name.lower().replace(".", "-").replace(" ", "-")


def page_prices(text: str) -> dict:
    """The model pricing table: the first block of rows with five $/MTok cells (input, 5m write, 1h write, read,
    output). Later tables on the page (batch, fast mode, long context) have fewer columns and are skipped."""
    out: dict = {}
    for line in text.splitlines():
        m = _ROW.match(line)
        if not m:
            continue
        cells = [_MONEY.search(c) for c in m.group(2).split("|")]
        if len(cells) != 5 or not all(cells):
            continue
        mid = model_id(m.group(1))
        if mid not in out:  # first table wins
            out[mid] = [float(c.group(1)) for c in cells]
    return out


def diff(page: dict, table: dict) -> list:
    problems = []
    for mid, (inp, w5, w1, read, outp) in sorted(page.items()):
        row = table.get(mid)
        if row is None:
            problems.append(f"{mid}: no row (page: input ${inp}, 5m write ${w5}, read ${read}, output ${outp})")
            continue
        ours = {"input": row["input"], "5m write": row.get("cache_write", row["input"] * 1.25),
                "1h write": row["input"] * CACHE_WRITE_1H_MULTIPLIER, "read": row["cached_input"],
                "output": row["output"]}
        theirs = {"input": inp, "5m write": w5, "1h write": w1, "read": read, "output": outp}
        for k, v in theirs.items():
            if abs(ours[k] - v) > 1e-9:
                problems.append(f"{mid}: {k} is ${ours[k]:g}, page says ${v:g}")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--file", help="a saved copy of the pricing page (markdown) instead of fetching it")
    args = ap.parse_args()
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    else:
        req = urllib.request.Request(PRICING_URL, headers={"User-Agent": "context-compiler-check-prices/1"})
        with urllib.request.urlopen(req, timeout=30) as r:
            text = r.read().decode("utf-8")
    page = page_prices(text)
    if not page:
        print("could not find the model pricing table on the page; its format may have changed")
        return 2
    problems = diff(page, MODEL_PRICING)
    for p in problems:
        print(p)
    print(f"{len(page)} models on the page, {len(problems)} difference(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
