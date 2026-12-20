"""The provider-cache recovery measure (C3 R3 cache recovery, Task 11; CR20).

- `PrefixCacheProvider` (the fake Anthropic upstream that reports cache reads by prefix identity) on hand-built
  prefixes: exact match, one changed byte at block k, the 20-block lookback edge, expiry (5 min / 1 h), model switch.
- The restart corpus generator is deterministic: its output's SHA-256 is pinned in data/restart_corpus.sha256.
- The measure itself (marked `slow`): the real proxy as a subprocess, restarted gracefully and by a crash after
  1.5 s idle, against a run without a restart, in local mode (file store) and shared mode (Postgres; skipped without
  CC_TEST_POSTGRES_DSN). Gates: `cache_read_tokens > 0` and a forwarded body byte-identical to the control on the
  first request after the restart, each in >= 95 % of conversations; the same harness with the checkpoint off stays
  <= 50 %, else the corpus does not exercise restart loss. A crash with no idle is printed, never gated.
"""
from __future__ import annotations

import copy
import hashlib
import json
import sys
from pathlib import Path

import pytest

from prefix_cache_provider import LOOKBACK, PrefixCache, block_tokens

ROOT = Path(__file__).resolve().parents[2]
MODEL = "claude-sonnet-4-5"


def _body(n_msgs=6, model=MODEL, ttl=None, sys_text="You are a helpful coding agent.", bp_last=True):
    """A request: one tool, a cached system block, `n_msgs` alternating text messages, the last one cached."""
    cc = {"type": "ephemeral", **({"ttl": ttl} if ttl else {})}
    msgs = []
    for i in range(n_msgs):
        msgs.append({"role": "user" if i % 2 == 0 else "assistant",
                     "content": [{"type": "text", "text": f"message number {i} " + "word " * (20 + i)}]})
    if bp_last:
        msgs[-1]["content"][-1]["cache_control"] = dict(cc)
    return {"model": model, "max_tokens": 64,
            "tools": [{"name": "Bash", "description": "Run a command", "input_schema": {"type": "object"}}],
            "system": [{"type": "text", "text": sys_text, "cache_control": dict(cc)}],
            "messages": msgs}


def _grow(body, extra=2):
    """The next request of the same conversation: the breakpoint moves to the new last message."""
    b = copy.deepcopy(body)
    for m in b["messages"]:
        for blk in m["content"]:
            blk.pop("cache_control", None)
    n = len(b["messages"])
    for i in range(n, n + extra):
        b["messages"].append({"role": "user" if i % 2 == 0 else "assistant",
                              "content": [{"type": "text", "text": f"message number {i} " + "word " * 20}]})
    b["messages"][-1]["content"][-1]["cache_control"] = {"type": "ephemeral"}
    return b


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _total(body):
    return sum(block_tokens(body))


def test_block_tokens_are_ceil_of_utf8_bytes_over_4():
    toks = block_tokens(_body(2))
    assert len(toks) == 1 + 1 + 2 and all(t > 0 for t in toks)
    one = {"model": MODEL, "messages": [{"role": "user", "content": "é"}]}
    # the block's serialisation is what is counted: ceil(bytes / 4)
    from prefix_cache_provider import blocks
    (raw, _), = [(b, ttl) for b, ttl in blocks(one)]
    assert block_tokens(one) == [-(-len(raw) // 4)]


def test_first_request_writes_and_reads_nothing_then_an_exact_repeat_reads_the_whole_cached_prefix():
    c = PrefixCache(clock=Clock())
    b = _body()
    u1 = c.request(b)
    assert u1["cache_read_input_tokens"] == 0
    assert u1["cache_creation_input_tokens"] == _total(b)  # the last block is a breakpoint: all of it is written
    assert u1["input_tokens"] == 0
    u2 = c.request(b)
    assert u2["cache_read_input_tokens"] == _total(b) and u2["cache_creation_input_tokens"] == 0


def test_the_next_turn_reads_the_previous_requests_prefix_and_writes_the_rest():
    c = PrefixCache(clock=Clock())
    b1 = _body()
    c.request(b1)
    b2 = _grow(b1)
    u = c.request(b2)
    assert u["cache_read_input_tokens"] == _total(b1)
    assert u["cache_creation_input_tokens"] == _total(b2) - _total(b1)


@pytest.mark.parametrize("k", [0, 1, 3, 6])
def test_one_changed_byte_at_block_k_reads_only_what_comes_before_it(k):
    c = PrefixCache(clock=Clock())
    b1 = _body()
    c.request(b1)
    b2 = _grow(b1)
    toks = block_tokens(b2)
    # blocks: 0 tool, 1 system, 2.. messages
    if k == 0:
        b2["tools"][0]["description"] = "Run a commanD"
    elif k == 1:
        b2["system"][0]["text"] = b2["system"][0]["text"][:-1] + "!"
    else:
        blk = b2["messages"][k - 2]["content"][0]
        blk["text"] = "X" + blk["text"][1:]
    u = c.request(b2)
    # only prefixes ending at a breakpoint were written: the system block (2 blocks) and b1's last message
    expect = sum(toks[:2]) if k >= 2 else 0
    assert u["cache_read_input_tokens"] == expect


def test_the_lookback_reaches_20_blocks_before_a_breakpoint_and_no_further():
    def conv(n_new):
        b = _body(n_msgs=4)
        c = PrefixCache(clock=Clock())
        c.request(b)  # writes the prefix ending at message 4 (block index 2 + 4 = 6 blocks)
        b2 = copy.deepcopy(b)
        b2["messages"][-1]["content"][-1].pop("cache_control")
        b2["system"][0].pop("cache_control")  # only the last block is a breakpoint now
        for i in range(n_new):
            b2["messages"].append({"role": "user" if (4 + i) % 2 == 0 else "assistant",
                                   "content": [{"type": "text", "text": f"m{i}"}]})
        b2["messages"][-1]["content"][-1]["cache_control"] = {"type": "ephemeral"}
        return c.request(b2)["cache_read_input_tokens"], _total(b)
    assert LOOKBACK == 20
    read, cached = conv(LOOKBACK)
    assert read == cached  # the stored prefix ends exactly 20 blocks before the breakpoint: found
    read, _ = conv(LOOKBACK + 1)
    assert read == 0  # 21 blocks before: out of reach


def test_entries_expire_after_their_ttl_and_a_read_refreshes_them():
    clock = Clock()
    c = PrefixCache(clock=clock)
    b = _body()
    c.request(b)
    clock.t += 299
    assert c.request(b)["cache_read_input_tokens"] == _total(b)  # inside 5 min, and refreshed
    clock.t += 299
    assert c.request(b)["cache_read_input_tokens"] == _total(b)
    clock.t += 301
    assert c.request(b)["cache_read_input_tokens"] == 0  # 5 min idle: gone

    c = PrefixCache(clock=clock)
    b = _body(ttl="1h")
    c.request(b)
    clock.t += 3599
    assert c.request(b)["cache_read_input_tokens"] == _total(b)
    clock.t += 3601
    assert c.request(b)["cache_read_input_tokens"] == 0


def test_another_model_never_reads_a_prefix_cached_for_this_one():
    c = PrefixCache(clock=Clock())
    b = _body()
    c.request(b)
    other = dict(b, model="claude-opus-4-5")
    assert c.request(other)["cache_read_input_tokens"] == 0
    assert c.request(b)["cache_read_input_tokens"] == _total(b)


def test_cache_control_markers_are_not_part_of_the_prefix_and_a_request_without_breakpoints_writes_nothing():
    c = PrefixCache(clock=Clock())
    b = _body()
    c.request(b)
    moved = copy.deepcopy(b)
    moved["system"][0]["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
    assert c.request(moved)["cache_read_input_tokens"] == _total(b)
    none = _body(bp_last=False)
    none["system"][0].pop("cache_control")
    c2 = PrefixCache(clock=Clock())
    u = c2.request(none)
    assert u == {"input_tokens": _total(none), "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    assert c2.request(none)["cache_read_input_tokens"] == 0


# ── the corpus ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_restart_corpus_is_the_pinned_one_and_has_the_planned_composition():
    import restart_harness as h
    gen = h.corpus_module()
    corpus = gen.generate()
    assert gen.digest(corpus) == gen.pinned()
    counts: dict = {}
    for c in corpus:
        counts[c["category"]] = counts.get(c["category"], 0) + 1
        assert c["restart_after"] >= 3 and len(c["requests"]) == c["restart_after"] + 1
        for p in c["requests"]:  # Claude Code's shape: a cached system block, tools, a cached last message
            assert p["tools"] and any("cache_control" in b for b in p["system"])
            assert "cache_control" in p["messages"][-1]["content"][-1]
    assert counts == {"long": 20, "tool_output": 10, "pii": 10, "pair": 8, "subagent": 4, "control": 8}
    for c in corpus:
        bands = [gen.band(p) for p in c["requests"]]
        if c["category"] in ("long", "pii", "pair"):  # the level changes between first sight and the restart
            assert bands[0] == "O0" and bands[-1] in ("O1", "O2"), (c["id"], bands)
        else:
            assert set(bands) == {"O0"}, (c["id"], bands)
    # every category that changes level ends at O2 (0.7 crossed): from there the compiler changes bytes (db07a09eb)
    assert sum(gen.band(c["requests"][-1]) == "O2" for c in corpus) == 38
    long_tools = [c for c in corpus if c["category"] == "tool_output"]
    assert all(max(len(b.get("content", "")) for m in c["requests"][1]["messages"] for b in m["content"]
                   if b.get("type") == "tool_result") > 6000 * 4 for c in long_tools)


def test_the_corpus_generator_gives_the_same_bytes_in_a_fresh_process():
    import subprocess
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "gen_restart_corpus.py"), "--check"],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr


# ── the measure (slow: the real proxy as a subprocess, several runs over the whole corpus) ───────────────────────

def _measure(tmp_path, pg_admin=""):
    import restart_harness as h
    m = h.measure(h.load_corpus(), tmp_path, pg_admin)
    report = h.format_report(m)
    print(report)
    (tmp_path / f"report-{m['mode']}.md").write_text(report, encoding="utf-8")
    # the control itself: every post-restart request reads its history from the cache
    assert m["control"]["read_rate"] == 1.0, report
    fails = h.gate_failures(m)
    assert not fails, "\n".join(fails) + "\n\n" + report
    return m


@pytest.mark.slow
def test_measure_local_mode(tmp_path):
    _measure(tmp_path)


@pytest.mark.slow
def test_measure_shared_mode(tmp_path):
    from _scratch_pg import POSTGRES_DSN
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    _measure(tmp_path, POSTGRES_DSN)
