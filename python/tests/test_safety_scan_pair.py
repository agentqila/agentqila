"""The safety scan and the compressed bytes (C3 R3 wider context types Task 15, carried item 4).

The proxy compresses with the safety scan on (`ContextInterceptor(safety=True)`); embedded compresses with it off
(`compress_body`, CT21: the guard already ran in `pre`). The risk: a slot the scan treats differently (a block rule,
a finding) is compressed differently, so the same call forwards other bytes in the two placements.

What decides it:
- `cc_compiler::process` scans with `SafetyScanner::new()`, which has no block rules (they exist only in a
  `HotList`, which neither the proxy nor the compiler loads into that scanner), so the scan has nothing to block on;
- with `redact_pii` off the scan only counts: it never edits the text. (The proxy's interceptor sets `redact_pii`
  when the vault is off; embedded has already redacted or tokenised in `pre`, so the same text arrives.);
- the guardrails (prompt injection, secrets) decide before compression in both placements and replace the slot with
  the guard's marker, which compression skips.

These tests hold the first two to the data: `process` gives the same bytes with the scan on and off, over the 610-item
determinism corpus (55 items carry findings) and over every string of the new corpus entries, at every level. The
guardrail half is the paired corpus entry e25 (`test_embedded_golden.py`, `test_embedded_corpus.py`).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import embedded_golden as eg
from context_compiler import _core

ROOT = Path(__file__).resolve().parents[2]
CORPUS = ROOT / "crates" / "cc-compiler" / "tests" / "data" / "determinism_corpus.json"


def _both(text, source_type, source_name, level, dict_on, short_on, model, task):
    kw = dict(level=level, dict_compress_enabled=dict_on, shorthand_enabled=short_on, model=model, redact_pii=False,
              task=task)
    return (_core.process(text, source_type, source_name, safety_enabled=True, **kw),
            _core.process(text, source_type, source_name, safety_enabled=False, **kw))


def test_the_scan_never_changes_the_compressed_bytes_over_the_determinism_corpus():
    corpus = json.loads(CORPUS.read_text(encoding="utf-8"))
    differ, with_findings = [], 0
    for item in corpus["items"]:
        p = item["params"]
        on, off = _both(corpus["texts"][item["text"]], p["source_type"], p["source_name"], p["level"],
                        p["dict_compress_enabled"], p["shorthand_enabled"], p["model"], p["task"])
        with_findings += bool(on.get("secrets_count") or on.get("pii_count"))
        if on["output"] != off["output"]:
            differ.append(item["id"])
    assert len(corpus["items"]) >= 600 and with_findings >= 50, (len(corpus["items"]), with_findings)
    assert differ == [], differ


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


@pytest.mark.parametrize("level", ["O0", "O1", "O2", "O3"])
def test_the_scan_never_changes_the_bytes_of_any_string_of_the_new_entries(level):
    texts = sorted({s for e in eg.entries() for s in _strings(e["request"]["body"]) if len(s) > 20})
    assert any(eg.SECRET in t for t in texts) and any(eg.INJECTION_TEXT in t for t in texts)
    for text in texts:
        for source in (("tool", "search_docs"), ("llm_call", "user_message"), ("system", "system")):
            on, off = _both(text, source[0], source[1], level, True, True, "", "find the deploy key")
            assert on["output"] == off["output"], (level, source, text[:80])
