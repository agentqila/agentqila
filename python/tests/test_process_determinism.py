"""Cross-process determinism of `_core.process` (C3 R3 cache recovery, CR8).

A restarted proxy recompiles resent items and must send the bytes it sent before, so an item's output may depend only
on its input and parameters. Two fresh interpreters (different PYTHONHASHSEED and RAYON_NUM_THREADS; one processes
the corpus item by item, the other through the 8-thread `process_prefetch` first) run the committed corpus through
`_core.process` with no reuse scope after `process_cache_clear()`. Their outputs must be equal to each other and to
the golden digests `crates/cc-compiler/tests/determinism.rs` checks.

The golden digests are BLAKE3; the standard library has no BLAKE3, so `_blake3` below is a small pure-Python
implementation (checked against the published test vectors).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "crates" / "cc-compiler" / "tests" / "data"
CORPUS = DATA / "determinism_corpus.json"
GOLDEN = DATA / "determinism_golden.json"

_core = pytest.importorskip("context_compiler._core")

# ── BLAKE3 (unkeyed hash, 32-byte output) ─────────────────────────────────────

_IV = (0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A, 0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19)
_PERM = (2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8)
_CHUNK_START, _CHUNK_END, _PARENT, _ROOT = 1, 2, 4, 8
_M = 0xFFFFFFFF


def _compress(cv, m, counter: int, block_len: int, flags: int) -> list:
    s = list(cv) + list(_IV[:4]) + [counter & _M, (counter >> 32) & _M, block_len, flags]
    m = list(m)

    def g(a, b, c, d, x, y):
        s[a] = (s[a] + s[b] + x) & _M
        v = s[d] ^ s[a]
        s[d] = ((v >> 16) | (v << 16)) & _M
        s[c] = (s[c] + s[d]) & _M
        v = s[b] ^ s[c]
        s[b] = ((v >> 12) | (v << 20)) & _M
        s[a] = (s[a] + s[b] + y) & _M
        v = s[d] ^ s[a]
        s[d] = ((v >> 8) | (v << 24)) & _M
        s[c] = (s[c] + s[d]) & _M
        v = s[b] ^ s[c]
        s[b] = ((v >> 7) | (v << 25)) & _M

    for r in range(7):
        g(0, 4, 8, 12, m[0], m[1])
        g(1, 5, 9, 13, m[2], m[3])
        g(2, 6, 10, 14, m[4], m[5])
        g(3, 7, 11, 15, m[6], m[7])
        g(0, 5, 10, 15, m[8], m[9])
        g(1, 6, 11, 12, m[10], m[11])
        g(2, 7, 8, 13, m[12], m[13])
        g(3, 4, 9, 14, m[14], m[15])
        if r < 6:
            m = [m[i] for i in _PERM]
    return [s[i] ^ s[i + 8] for i in range(8)]


def _words(block: bytes) -> list:
    block = block.ljust(64, b"\0")
    return [int.from_bytes(block[i:i + 4], "little") for i in range(0, 64, 4)]


def _chunk_cv(chunk: bytes, counter: int, root: bool) -> list:
    blocks = [chunk[i:i + 64] for i in range(0, len(chunk), 64)] or [b""]
    cv = list(_IV)
    for i, block in enumerate(blocks):
        flags = (_CHUNK_START if i == 0 else 0) | (_CHUNK_END if i == len(blocks) - 1 else 0)
        if root and i == len(blocks) - 1:
            flags |= _ROOT
        cv = _compress(cv, _words(block), counter, len(block), flags)
    return cv


def _blake3(data: bytes) -> str:
    chunks = [data[i:i + 1024] for i in range(0, len(data), 1024)] or [b""]
    if len(chunks) == 1:
        cv = _chunk_cv(chunks[0], 0, True)
    else:
        cvs = [_chunk_cv(c, i, False) for i, c in enumerate(chunks)]

        def subtree(lo: int, hi: int, root: bool) -> list:
            if hi - lo == 1:
                return cvs[lo]
            left = 1 << ((hi - lo - 1).bit_length() - 1)  # the largest power of two below the chunk count
            block = subtree(lo, lo + left, False) + subtree(lo + left, hi, False)
            return _compress(_IV, block, 0, 64, _PARENT | (_ROOT if root else 0))

        cv = subtree(0, len(cvs), True)
    return b"".join(w.to_bytes(4, "little") for w in cv).hex()


def test_blake3_matches_the_published_vectors():
    assert _blake3(b"") == "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262"
    assert _blake3(b"abc") == "6437b3ac38465133ffb63b75273a8db548c558465d79db03fd359c6cd5bd9d85"
    # Official test vectors (input byte i is i % 251): one block, a full chunk, two chunks, a three-chunk tree.
    vectors = {
        1: "2d3adedff11b61f14c886e35afa036736dcd87a74d27b5c1510225d0f592e213",
        1024: "42214739f095a406f3fc83deb889744ac00df831c10daa55189b5d121c855af7",
        1025: "d00278ae47eb27b34faecf67b4fe263f82d5412916c1ffd97c8cb7fb814b8444",
        3072: "b98cb0ff3623be03326b373de6b9095218513e64f1ee2edd2525c7ad1e5cffd2",
    }
    for n, want in vectors.items():
        assert _blake3(bytes(i % 251 for i in range(n))) == want, n


# ── Two fresh interpreters ───────────────────────────────────────────────────

_CHILD = r"""
import json, sys
from context_compiler import _core

corpus = json.loads(open(sys.argv[1], encoding="utf-8").read())
out_path, mode = sys.argv[2], sys.argv[3]
texts = corpus["texts"]

def args(item):
    p = item["params"]
    return (texts[item["text"]], p["source_type"], p["source_name"], p["level"], p["dict_compress_enabled"],
            p["shorthand_enabled"], p["safety_enabled"], p["model"], p["redact_pii"], p["task"], None)

_core.process_cache_clear()
computed = _core.process_prefetch([args(i) for i in corpus["items"]], 8) if mode == "parallel" else 0
outputs, hits = {}, 0
for item in corpus["items"]:
    a = args(item)
    r = _core.process(a[0], a[1], a[2], level=a[3], dict_compress_enabled=a[4], shorthand_enabled=a[5],
                      safety_enabled=a[6], model=a[7], redact_pii=a[8], task=a[9], reuse_scope=None)
    outputs[item["id"]] = r["output"]
    hits += bool(r["from_cache"])
with open(out_path, "w", encoding="utf-8", newline="\n") as f:
    json.dump({"outputs": outputs, "prefetched": computed, "hits": hits}, f, ensure_ascii=False)
"""


def _run_child(tmp_path: Path, name: str, hash_seed: str, threads: str, mode: str) -> dict:
    out = tmp_path / f"{name}.json"
    env = dict(os.environ, PYTHONHASHSEED=hash_seed, RAYON_NUM_THREADS=threads, PYTHONUTF8="1")
    proc = subprocess.run([sys.executable, "-c", _CHILD, str(CORPUS), str(out), mode], env=env, cwd=str(tmp_path),
                          capture_output=True, text=True, timeout=600)
    assert proc.returncode == 0, f"{name} child failed:\n{proc.stdout}\n{proc.stderr}"
    return json.loads(out.read_text(encoding="utf-8"))


def test_two_fresh_interpreters_produce_the_golden_outputs(tmp_path):
    corpus = json.loads(CORPUS.read_text(encoding="utf-8"))
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert len(corpus["items"]) >= 300

    a = _run_child(tmp_path, "sequential", "0", "1", "sequential")
    b = _run_child(tmp_path, "parallel", "4242", "8", "parallel")
    n = len(corpus["items"])
    assert a["hits"] == 0, "the result cache was cleared and every item is distinct: nothing may come from it"
    assert b["prefetched"] == n and b["hits"] == n, "the parallel child's outputs must come from the 8-thread prefetch"

    differ = [i for i in a["outputs"] if a["outputs"][i] != b["outputs"].get(i)]
    assert not differ, f"{len(differ)} outputs differ between the two interpreters (first: {differ[:10]})"

    want = {g["id"]: (g["params"], g["output_blake3"]) for g in golden["items"]}
    assert set(want) == set(a["outputs"]), "the corpus and the golden list different items: regenerate the golden"
    for item in corpus["items"]:
        assert want[item["id"]][0] == item["params"], f"{item['id']}: corpus and golden parameters differ"
    changed = [i for i, text in a["outputs"].items() if _blake3(text.encode("utf-8")) != want[i][1]]
    assert not changed, (
        f"{len(changed)} outputs differ from the golden (first: {changed[:10]}): the Python binding and "
        "cargo test -p cc-compiler --test determinism disagree, or _core is stale (python python/dev_build_core.py)")
