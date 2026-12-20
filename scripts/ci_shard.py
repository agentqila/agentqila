"""Deterministic split of the Python test files across CI shards.

    python scripts/ci_shard.py N M      # prints the test files of shard N (1-based) of M, one per line

Every python/tests/**/test_*.py file belongs to exactly one shard. python/tests/ci_shards.json pins the heavy files
("pins": path -> shard); every other file goes to a shard by a stable hash of its path, over the shards that pin
nothing exclusive ("reserved": shards that only receive pinned files). Splitting is by file, so a test never moves
between shards unless its file does, and nothing is dropped: python/tests/test_ci_shards.py proves it.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "python" / "tests"
CONFIG = TESTS / "ci_shards.json"


def test_files() -> list[str]:
    return sorted(p.relative_to(ROOT).as_posix() for p in TESTS.rglob("test_*.py"))


def assignment(total: int) -> dict[str, int]:
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    pins: dict[str, int] = cfg["pins"]
    reserved = set(cfg.get("reserved", []))
    open_shards = [n for n in range(1, total + 1) if n not in reserved]
    files = test_files()
    unknown = [p for p in pins if p not in files]
    if unknown:
        raise SystemExit(f"ci_shards.json pins files that do not exist: {unknown}")
    out: dict[str, int] = {}
    for f in files:
        if f in pins:
            out[f] = pins[f]
        else:
            h = int(hashlib.sha1(f.encode()).hexdigest(), 16)
            out[f] = open_shards[h % len(open_shards)]
        if not 1 <= out[f] <= total:
            raise SystemExit(f"{f} is assigned to shard {out[f]}, outside 1..{total}")
    return out


def shard_files(index: int, total: int) -> list[str]:
    return [f for f, n in assignment(total).items() if n == index]


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: ci_shard.py N M")
    for f in shard_files(int(sys.argv[1]), int(sys.argv[2])):
        print(f)
