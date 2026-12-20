"""The compression matrix as data (`quality_goldens/matrix-spec.json`) and the one function that applies a technique with the
REAL Rust pipeline (plan 2026-11-05, slices M1 and M3).

Every recipe is a thin call: `_core.process` (the call the proxy makes per item), or `_core.StaleTruncator` (the stale-result
step). Nothing is reimplemented here and nothing is rewritten by Python.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Optional

from context_compiler import quality_ab as qa

SPEC_FILE = Path(__file__).parent / "quality_goldens" / "matrix-spec.json"
#: Config of the stale step for the stale experiment (session_compress): the threshold and the economics gates are opened.
COLD = {"state": "cold", "cause": "cache expired", "from_piece": None, "prefix_tokens": 50_000, "read_price": 0.3,
        "write_price": 3.75, "priced": True}
_OPEN = {"keep_bytes": 200, "min_saved_tokens": 1, "horizon_turns": 1000, "max_extra_usd": 1e9}


@lru_cache(maxsize=1)
def spec() -> dict:
    return json.loads(SPEC_FILE.read_text(encoding="utf-8"))


def cells(code: Optional[str] = None) -> list:
    """[(type_id, technique_id, code)] of the cells with the given code ('F', 'c'), in type then technique order."""
    s = spec()
    out = []
    for t in s["types"]:
        for tech in s["technique_order"]:
            c = s["cells"][t][tech]
            if (code is None and c in ("F", "c")) or c == code:
                out.append((t, tech, c))
    return out


def tokens(text: str) -> int:
    """The Rust token estimate the pipeline itself uses."""
    from context_compiler import _core
    return int(_core.process(text, "tool", "x", "O0", False, False, False)["input_tokens"]) if text else 0


def _truncate(text: str, args: dict) -> tuple:
    """The stale step on a single block that sits in an old turn (one later assistant turn follows it)."""
    from context_compiler import _core
    body = {"model": "claude-sonnet-4-5", "system": "s", "tools": [], "messages": [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [{"type": "text", "text": "ok"}, {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "x"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": text}]},
        {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}, {"role": "user", "content": "q"}]}
    cfg = dict(_OPEN, threshold_bytes=args["threshold_bytes"], keep_bytes=args["keep_bytes"], recent_turns=args["recent_turns"])
    rep = _core.StaleTruncator().process(body, COLD, "matrix", "on", "warn", cfg, "", 1_762_214_400.0, 0.0)
    if rep["action"] == "applied" and rep["ops"]:
        return rep["ops"][0]["text"], {"method": "stale_truncate", "fired": True}
    return text, {"method": "stale_truncate", "fired": False}


def apply_text(tech: str, text: str, query: str = "") -> tuple:
    """(new text, info) of a technique on one text block. `info`: method, fired, extract/select/compile names."""
    from context_compiler import _core
    t = spec()["techniques"][tech]
    if t["recipe"] == "truncate":
        return _truncate(text, t["args"])
    if t["recipe"] != "process":
        raise ValueError(f"technique {tech} has no text recipe")
    a = t["args"]
    budgets = json.dumps(a["budgets"]) if a.get("budgets") else None
    r = _core.process(text, a["source_type"], "x", a["level"], a["dict"], a["shorthand"], False, "", False,
                      (query or None) if a.get("use_query") else None, None, budgets)
    out = r["output"]
    info = {"method": r["compression_method"], "extract": r["extract_applied"], "select": bool(r["select_applied"]),
            "fired": out != text}
    return out, info


def _tool_results(messages: list) -> list:
    return [b for m in messages if isinstance(m.get("content"), list) for b in m["content"]
            if b.get("type") == "tool_result" and isinstance(b.get("content"), str)]


def last_question(messages: list) -> str:
    last = messages[-1]["content"]
    if isinstance(last, str):
        return last
    return " ".join(b.get("text", "") for b in last if b.get("type") == "text")


def compress_prompt(prompt: str, tech: str, spans: Optional[list] = None) -> tuple:
    """The harness `compress` hook for one technique on a session-form task prompt. Returns (prompt, passes) where passes is
    `<tech>:<fired 0|1>:<bytes before>:<bytes after>` for the tool-result text. The question is never touched."""
    system, messages = qa.parse_session(prompt)
    t = spec()["techniques"][tech]
    blocks = _tool_results(messages)
    before = sum(len(b["content"]) for b in blocks)
    fired = 0
    if t["recipe"] == "session":
        from context_compiler import quality_session as qs
        new, passes = qs.session_compress(prompt, qs.ARM)
        after = sum(len(b["content"]) for b in _tool_results(qa.parse_session(new)[1]))
        return new, f"{tech}:{int(passes.split(':')[1] == 'applied')}:{before}:{after}"
    if t["recipe"] == "control":
        for b in blocks:
            for sp in spans or ():
                if sp in b["content"]:
                    b["content"] = b["content"].replace(sp, "", 1)
                    fired = 1
    else:
        q = last_question(messages)
        for b in blocks:
            b["content"], info = apply_text(tech, b["content"], q)
            fired |= int(info["fired"])
    after = sum(len(b["content"]) for b in blocks)
    return qa.session_prompt(system, messages), f"{tech}:{fired}:{before}:{after}"


# --------------------------------------------------------------------------- M1: savings through the real pipeline, no model

def _session_prompt_for(type_id: str, size_tag: str, seed: int) -> str:
    """A needle-free input of the type in the form tasks use (tool result in an old turn); K1 is a history of filler results."""
    from context_compiler import matrix_inputs as mi
    from context_compiler.quality_goldens import _Rng
    rng = _Rng(seed * 7919 + sum(map(ord, type_id)) * 104729 + mi.SIZE_TAGS[size_tag])
    for _ in range(4):
        rng.next()
    if type_id == "K1":
        rounds = 8
        results = mi.history_results(rng, rounds, mi.SIZE_TAGS[size_tag] * mi.CHARS_PER_TOKEN // rounds)
    else:
        results = [(mi.TOOL_OF[type_id], mi.tool_input(type_id, rng), mi.generate(type_id, size_tag, seed))]
    return qa.session_prompt(mi.SYSTEM, mi.session_messages(results, "What is the first line of the output?"))


def measure_savings(seeds: tuple = (1, 2, 3), sizes: tuple = ("1k", "4k", "16k"), only: Optional[list] = None) -> dict:
    """Savings of every (content type x technique) cell of the spec through the real Rust pipeline. No model, no network.
    Counts only: tokens and bytes before and after, how often the technique changed the text, whether the detector agrees
    with the generator's label, and the cost-weighted figures from the Rust `matrix_cost` op."""
    from context_compiler import _core, matrix_inputs as mi
    s = spec()
    rows, detect = [], {}
    for t, info in s["types"].items():
        if only and t not in only:
            continue
        agree = n = 0
        if t != "K1":
            for size in sizes:
                for seed in seeds:
                    n += 1
                    agree += int(_core.content_sub_kind(mi.generate(t, size, seed)) in info["detects"])
        for tech in s["technique_order"]:
            code = s["cells"][t][tech]
            if code not in ("F", "c"):
                continue
            acc = {"inputs": 0, "fired": 0, "tok_before": 0, "tok_after": 0, "bytes_before": 0, "bytes_after": 0, "by_size": {}}
            for size in sizes:
                for seed in seeds:
                    prompt = _session_prompt_for(t, size, seed)
                    new, passes = compress_prompt(prompt, tech)
                    before = "\n".join(b["content"] for b in _tool_results(qa.parse_session(prompt)[1]))
                    after = "\n".join(b["content"] for b in _tool_results(qa.parse_session(new)[1]))
                    tb, ta = tokens(before), tokens(after)
                    acc["inputs"] += 1
                    acc["fired"] += int(passes.split(":")[1])
                    acc["tok_before"] += tb
                    acc["tok_after"] += ta
                    acc["bytes_before"] += len(before)
                    acc["bytes_after"] += len(after)
                    bs = acc["by_size"].setdefault(size, [0, 0])
                    bs[0] += tb
                    bs[1] += ta
            cost = qa.rust("matrix_cost", {"tokens_orig": acc["tok_before"], "tokens_comp": acc["tok_after"]})
            pct = lambda a, b: round((a - b) / a * 100, 2) if a else 0.0  # noqa: E731
            rows.append({"type": t, "technique": tech, "cell": code, "inputs": acc["inputs"], "changed_inputs": acc["fired"],
                         "tokens_before": acc["tok_before"], "tokens_after": acc["tok_after"],
                         "tokens_saved_pct": pct(acc["tok_before"], acc["tok_after"]),
                         "bytes_saved_pct": pct(acc["bytes_before"], acc["bytes_after"]),
                         "saved_pct_by_size": {k: pct(v[0], v[1]) for k, v in acc["by_size"].items()},
                         "cost_saved_pct_fresh": cost["fresh_pct"], "cost_saved_pct_cached_prefix": cost["cached_prefix_pct"],
                         "lossless": s["techniques"][tech]["lossless"]})
        if t != "K1":
            detect[t] = {"inputs": n, "agree": agree, "expected": info["detects"]}
    return {"label": "SYNTHETIC matrix inputs, real Rust pipeline, savings only (no model, no quality)",
            "seeds": list(seeds), "sizes": list(sizes), "cells": rows, "detector_agreement": detect}
