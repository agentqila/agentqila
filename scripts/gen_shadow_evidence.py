"""Generate dashboard/shadow_evidence.json (the Evidence column of 'What compression would save') from the matrix
evidence record docs/evidence/2026-11-05-compression-matrix-haiku/phase1.json. Counts, verdicts and defaults only.
Usage: python scripts/gen_shadow_evidence.py [--check]"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "docs/evidence/2026-11-05-compression-matrix-haiku/phase1.json"
OUT = ROOT / "python/context_compiler/dashboard/shadow_evidence.json"
TYPE_KINDS = {"J1": ["json"], "J2": ["json_records"], "H1": ["html"], "L1": ["log_repeats"], "L2": ["log_unique"],
              "T1": ["stack_trace"], "C1": ["code"], "G1": ["grep_hits"], "D1": ["diff"], "B1": ["table"],
              "P1": ["text", "document"], "P2": ["filler_prose"]}
TECHNIQUES = {"Z0": "whitespace_minify", "Z1": "json_toon", "Z2": "dedup", "Z3": "log_collapse", "Z4": "html_extract",
              "X1": "bm25_select"}


def build(src: Path = SRC) -> dict:
    d = json.loads(src.read_text(encoding="utf-8"))
    cells = {}
    for c in d["cells"]:
        kinds, tech = TYPE_KINDS.get(c["type"]), TECHNIQUES.get(c["technique"])
        if not kinds or not tech:
            continue
        p = c.get("paired") or {}
        for k in kinds:
            cells[f"{k}/{tech}"] = {"verdict": c["verdict"], "default": c["default"], "tasks": c["tasks"],
                                    "tokens_saved_pct": c["tokens_saved_pct"], "delta_points": p.get("delta_points")}
    return {"label": "SYNTHETIC tasks, one model (claude-haiku-5-5); evidence, not a measurement of real traffic",
            "source": "docs/evidence/2026-11-05-compression-matrix-haiku/phase1.json",
            "readme": "docs/evidence/2026-11-05-compression-matrix-haiku/README.md", "cells": cells}


if __name__ == "__main__":
    out = json.dumps(build(), indent=1, sort_keys=True) + chr(10)
    if "--check" in sys.argv:
        sys.exit(0 if OUT.read_text(encoding="utf-8") == out else 1)
    OUT.write_text(out, encoding="utf-8")
    print("wrote", OUT, len(json.loads(out)["cells"]), "cells")
