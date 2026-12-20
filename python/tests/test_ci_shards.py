"""The CI shard split (scripts/ci_shard.py) covers every test file exactly once."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_shard  # noqa: E402

TOTAL = json.loads(ci_shard.CONFIG.read_text(encoding="utf-8"))["total"]


def _shards():
    return [ci_shard.shard_files(n, TOTAL) for n in range(1, TOTAL + 1)]


def test_every_test_file_is_in_exactly_one_shard():
    shards = _shards()
    flat = [f for s in shards for f in s]
    assert len(flat) == len(set(flat)), "a test file is in two shards"
    assert sorted(flat) == ci_shard.test_files(), "a test file is in no shard"


def test_every_shard_has_files():
    assert all(_shards()), "a shard is empty: pytest would exit 5"


def test_pins_name_existing_files_in_range():
    pins = json.loads(ci_shard.CONFIG.read_text(encoding="utf-8"))["pins"]
    assert set(pins) <= set(ci_shard.test_files())
    assert all(1 <= n <= TOTAL for n in pins.values())


def test_shards_union_equals_pytest_collection():
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "python/tests", "--collect-only", "-q", "-m", "perf or not perf",
         "-p", "no:cacheprovider"],
        cwd=ROOT, capture_output=True, text=True, timeout=600,
    ).stdout
    # pytest prints paths relative to its rootdir (python/)
    collected = {"python/" + ln.split("::")[0] for ln in out.splitlines() if "::" in ln}
    assigned = {f for s in _shards() for f in s}
    assert collected, "collection printed no tests"
    assert collected <= assigned, f"collected but unassigned: {sorted(collected - assigned)}"
    # Assigned files that collect no test (module-level skips) are harmless: they still run in their shard.
