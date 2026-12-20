"""Offline savings of every cell of the compression matrix through the real Rust pipeline (plan 2026-11-05, slice M1).

No model, no key, no network, no cost. Prints and writes counts only (tokens, bytes, percentages, detector agreement).
Usage: python scripts/quality_matrix_savings.py --out savings.json [--types J1,L1] [--seeds 3]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

from context_compiler import matrix_techniques as mt  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="quality_matrix_savings")
    ap.add_argument("--out", default="matrix-savings.json")
    ap.add_argument("--types", default="", help="comma list of content type ids (default all)")
    ap.add_argument("--seeds", type=int, default=3)
    a = ap.parse_args(argv)
    out = mt.measure_savings(seeds=tuple(range(1, a.seeds + 1)), only=[x for x in a.types.split(",") if x] or None)
    Path(a.out).write_text(json.dumps(out, indent=1) + chr(10), encoding="utf-8")
    for r in out["cells"]:
        print(f"{r['type']:3} {r['technique']:3} {r['cell']} tokens_saved={r['tokens_saved_pct']:6.2f}% changed={r['changed_inputs']}/{r['inputs']} "
              f"cost_cached_prefix={r['cost_saved_pct_cached_prefix']:7.2f}%")
    for t, d in out["detector_agreement"].items():
        print(f"detector {t}: {d['agree']}/{d['inputs']} label in {d['expected']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
