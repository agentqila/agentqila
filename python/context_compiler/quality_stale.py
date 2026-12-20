"""Offline "long conversation, stale tool result" task families for the quality A/B harness (plan
docs/superpowers/plans/2026-11-04-stale-result-truncation.md).

SYNTHETIC and OFFLINE: the tasks are machine-made transcripts and the model is the harness's deterministic stub, which
answers `ASK <key>` from the `FACT <key>: <value>` lines it finds in the prompt. So a score below 100 can only come
from the truncation removing the line the answer needs. This is evidence about the MECHANISM (what the marker keeps,
what it drops, that recent content is untouched), NOT about how any real model behaves. A real-model run through the
harness (Sonnet / Haiku, owner key) is required before CC_STALE_TRUNCATE=on is enabled anywhere.

The level under test is "STALE": the transcript is parsed back into an Anthropic messages body and run through the
Rust step (`_core.StaleTruncator`, a cold cache) exactly as the proxy would; the result is rendered as text again.
Families (12 tasks each, deterministic):

- `stale_recent`    the needed fact is in the latest tool result: must stay solved (never cut).
- `stale_old_head`  the needed fact is in the first or last 200 bytes of an OLD big result: the marker keeps it, stays solved.
- `stale_refetch`   the needed fact was in an old big result that got cut, and the conversation then re-ran the tool (the
                    marker's instruction), so the fact is in a recent result: stays solved.
- `stale_old_needed` the needed fact is in the MIDDLE of an old big result and never re-fetched: the answer is lost;
                    this is the regression the gate must detect.
"""
from __future__ import annotations

import hashlib
import json
import sys
from typing import Optional

from context_compiler import quality_ab as qa

LEVEL = "STALE"
FAMILIES = ("stale_recent", "stale_old_head", "stale_refetch", "stale_old_needed")
PER_FAMILY = 12
OLD_ROUNDS = 8           # tool rounds in each conversation (the last 4 assistant turns are recent)
RESULT_BYTES = 5000
#: Families whose answer must survive the truncation (the gate passes on them) and the one it must catch.
SAFE_FAMILIES = ("stale_recent", "stale_old_head", "stale_refetch")
REGRESSION_FAMILY = "stale_old_needed"

COLD = {"state": "cold", "cause": "cache expired", "from_piece": None, "prefix_tokens": 50_000, "read_price": 0.3,
        "write_price": 3.75, "priced": True}
CONFIG = {"max_extra_usd": 0.0}


def _filler(seed: str, n: int) -> list:
    """Lines of hex words (no FACT / ASK lines), about n bytes."""
    out, size, k = [], 0, 0
    while size < n:
        line = " ".join(hashlib.sha256(f"{seed}:{k}:{j}".encode()).hexdigest()[:10] for j in range(6))
        out.append(line)
        size += len(line) + 1
        k += 1
    return out


def _result_text(seed: str, fact: Optional[tuple], where: str) -> str:
    """A big tool result; `fact` (key, value) is placed at the start, the middle or the end (own line)."""
    lines = _filler(seed, RESULT_BYTES)
    if fact:
        line = f"FACT {fact[0]}: {fact[1]}"
        if where == "head":
            lines.insert(0, line)
        elif where == "tail":
            lines.append(line)
        else:
            lines.insert(len(lines) // 2, line)
    return "\n".join(lines)


def conversation(family: str, i: int) -> tuple:
    """(messages, answer): one deterministic conversation for the family and index."""
    key, val = f"stale{i}-{family[6:9]}", f"value-{i * 11 + 5}"
    where = {"stale_old_head": "head" if i % 2 == 0 else "tail"}.get(family, "mid")
    msgs = [{"role": "user", "content": f"Go through the project files and remember the facts. (task {family} {i})"}]
    for r in range(OLD_ROUNDS):
        fact = (key, val) if (r == 1 and family != "stale_recent") else None
        msgs.append({"role": "assistant", "content": [{"type": "tool_use", "id": f"toolu_{i}_{r}", "name": "Read",
                                                       "input": {"file_path": f"src/file{r}.py"}}]})
        text = _result_text(f"{family}:{i}:{r}", fact, where)
        if family == "stale_recent" and r == OLD_ROUNDS - 1:
            text = _result_text(f"{family}:{i}:{r}", (key, val), "mid")
        msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"toolu_{i}_{r}", "content": text}]})
    if family == "stale_refetch":  # the model re-ran the Read tool as the marker says: the fact is in the latest result
        msgs[-1]["content"][0]["content"] = _result_text(f"{family}:{i}:again", (key, val), "mid")
    msgs.append({"role": "assistant", "content": [{"type": "text", "text": "I have read the files."}]})
    msgs.append({"role": "user", "content": f"Answer with the value only.\nASK {key}"})
    return msgs, val


# --------------------------------------------------------------------------- text form (what the stub model reads)

def render(messages: list) -> str:
    """Messages as a transcript. Structure lines start with `<<`; content never does."""
    out = []
    for m in messages:
        c = m["content"]
        if isinstance(c, str):
            out += [f"<<{m['role']}>>", c, "<<end>>"]
            continue
        for b in c:
            if b["type"] == "text":
                out += [f"<<{m['role']}>>", b["text"], "<<end>>"]
            elif b["type"] == "tool_use":
                out += [f"<<tool_use id={b['id']} name={b['name']}>>", json.dumps(b["input"], sort_keys=True), "<<end>>"]
            else:
                out += [f"<<tool_result id={b['tool_use_id']}>>", b["content"], "<<end>>"]
    return "\n".join(out)


def parse(text: str) -> list:
    """Inverse of `render` (one block per message; consecutive same-role blocks stay separate messages)."""
    msgs, lines, i = [], text.strip(chr(10)).split("\n"), 0
    while i < len(lines):
        head = lines[i]
        assert head.startswith("<<"), head
        j = i + 1
        while lines[j] != "<<end>>":
            j += 1
        body = "\n".join(lines[i + 1:j])
        tag = head[2:-2]
        if tag in ("user", "assistant"):
            msgs.append({"role": tag, "content": [{"type": "text", "text": body}]})
        elif tag.startswith("tool_use"):
            attrs = dict(p.split("=", 1) for p in tag.split()[1:])
            msgs.append({"role": "assistant", "content": [{"type": "tool_use", "id": attrs["id"], "name": attrs["name"],
                                                           "input": json.loads(body)}]})
        else:
            attrs = dict(p.split("=", 1) for p in tag.split()[1:])
            msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": attrs["id"], "content": body}]})
        i = j + 1
    return msgs


def stale_compress(prompt: str, level: str) -> tuple:
    """The harness `compress` hook for level STALE: the real Rust step on a cold cache, then back to text."""
    from context_compiler import _core
    body = {"model": "claude-sonnet-4-5", "system": "x", "tools": [], "messages": parse(prompt)}
    rep = _core.StaleTruncator().process(body, COLD, "stale-harness", "on", "warn", CONFIG, "", 1_762_214_400.0, 0.0)
    if rep["action"] == "applied":
        for op in rep["ops"]:
            block = body["messages"][op["message"]]["content"][op["block"]]
            if op["kind"] == "tool_result":
                block["content"] = op["text"]
            else:
                block["input"].update(op["fields"])
    return render(body["messages"]), f"stale_truncate:{rep['action']}:{len(rep['cuts'])}"


# --------------------------------------------------------------------------- tasks and run

def goldens(families: tuple = FAMILIES, per_family: int = PER_FAMILY) -> list:
    out = []
    for fam in families:
        for i in range(per_family):
            msgs, val = conversation(fam, i)
            out.append(qa.make_golden(f"stale1-{fam[6:]}-{i:03d}", fam, render(msgs) + "\n", check={"type": "exact", "expected": val},
                                      reference=val, size_tag="l"))
    return out


def run(families: tuple, k: int = 1) -> tuple:
    """(store, run_id) of an offline stub run of the given families at level STALE."""
    store = qa.MemoryStore()
    tasks = goldens(families)
    for g in tasks:
        store.add_golden(g)
    cfg = qa.RunConfig(model=qa.StubModel(), levels=(LEVEL,), k=k, spend_cap_usd=1.0, compress=stale_compress, cbe=None)
    rid = qa.start_run(store, cfg)
    qa.run_harness(store, rid, tasks, cfg)
    return store, rid


def evaluate(tolerance: float = 2.0) -> dict:
    """The offline gate on both groups. `safe` must pass (recent content stays solved); `regression` must FAIL (an answer
    that needs an old truncated result is detected)."""
    out = {"label": "SYNTHETIC offline stub run; says nothing about a real model", "tolerance_points": tolerance}
    for name, fams in (("safe", SAFE_FAMILIES), ("regression", (REGRESSION_FAMILY,))):
        store, rid = run(fams)
        g = qa.gate(store, rid, [LEVEL], tolerance)
        out[name] = {"families": list(fams), "gate_pass": g["pass"], "gate": g}
    out["detected"] = out["safe"]["gate_pass"] and not out["regression"]["gate_pass"]
    return out


def main(argv: Optional[list] = None) -> int:
    res = evaluate()
    print(json.dumps({k: (v if k in ("label", "detected", "tolerance_points") else
                          {"families": v["families"], "gate_pass": v["gate_pass"]}) for k, v in res.items()}, indent=2))
    return 0 if res["detected"] else 1


if __name__ == "__main__":
    sys.exit(main())
