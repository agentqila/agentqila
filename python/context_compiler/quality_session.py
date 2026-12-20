"""The versioned SYNTHETIC session-shaped golden set ("session-v2") for the stale-result truncation experiment.

Each task is a multi-turn Anthropic Messages conversation (system prompt, assistant tool_use / user tool_result rounds
with realistic file reads, bash output, grep results and JSON of 2-12 KB, 13-29 messages) followed by one final user
question with a deterministic mechanical check. Tasks are generated from a seed with no network. Same rules as
`quality_goldens` (synthetic-v1): labelled SYNTHETIC, hashed (whole set and every prompt, Rust pin), append-only: a
changed set is a NEW version file with new task ids.

The needed fact is a line `FACT <key>: <value>` placed according to the family:

- `session_recent`      answer is only in a RECENT tool result (the cut must not hurt).
- `session_edge`        answer is in the first or last 200 bytes of an OLD big result (the marker keeps those bytes).
- `session_old_middle`  answer is in the MIDDLE of an OLD big result: a cut loses it. Offline there is no tool to re-run,
                        so this family measures the cost of a cut when the model cannot re-fetch: it proves the gate
                        can see harm.
- `session_old_write`   answer is in the content of an OLD Write/Edit tool_use input (also cut): same loss expectation.
- `session_latest`      answer is in the latest tool result: must never be cut.
- `session_dupes`       long distractor-heavy session where the same file is read several times (old copies are cut,
                        the recent re-read keeps the fact).

`python -m context_compiler.quality_session write|verify` (data file `quality_goldens/session-v2.json.gz`, deterministic
gzip). The experiment arm applies the REAL Rust step (`_core.StaleTruncator`, forced cold cache, threshold 2 KB, K=4).
"""
from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path
from typing import Optional

from context_compiler import quality_ab as qa
from context_compiler.quality_goldens import _Rng

VERSION = 2
SEED = 20261105
SET_NAME = "session-v2"
LABEL = ("SYNTHETIC: machine-generated multi-turn sessions for the stale-result truncation experiment; "
         "not real traffic")
FAMILIES = ("session_recent", "session_edge", "session_old_middle", "session_old_write", "session_latest", "session_dupes")
PER_FAMILY = 26
#: Families where the needed bytes survive a cut (the gate should pass) and where they are lost offline (it must fail).
SAFE_FAMILIES = ("session_recent", "session_edge", "session_latest", "session_dupes")
LOSS_FAMILIES = ("session_old_middle", "session_old_write")
GOLDEN_DIR = Path(__file__).parent / "quality_goldens"
GOLDEN_FILE = GOLDEN_DIR / f"{SET_NAME}.json.gz"
ARM = "STALE_TRUNCATE"

SYSTEM = ("You are a coding agent working in a repository. You inspect files and run commands with tools, then answer the "
          "user's questions about what you saw. Answer concisely.")
#: Forced cold cache so the step acts; threshold 2 KB, last 4 assistant turns recent, economics gates opened (the
#: experiment measures what a cut costs in quality, not whether the saving pays).
COLD = {"state": "cold", "cause": "cache expired", "from_piece": None, "prefix_tokens": 50_000, "read_price": 0.3,
        "write_price": 3.75, "priced": True}
CONFIG = {"threshold_bytes": 2048, "keep_bytes": 200, "recent_turns": 4, "min_saved_tokens": 1, "horizon_turns": 1000,
          "max_extra_usd": 1e9}

_NAMES = ("cache", "router", "queue", "billing", "session", "export", "index", "limits", "auth", "ledger", "mailer",
          "sched", "audit", "upload", "search", "metrics")
_VERBS = ("load", "parse", "flush", "retry", "merge", "check", "build", "split", "emit", "sync", "scan", "apply")
_NOUNS = ("record", "batch", "token", "window", "shard", "entry", "frame", "route", "job", "page")
_LEVELS = ("INFO", "INFO", "INFO", "DEBUG", "WARN", "ERROR")
_SIZES = (2100, 2100, 2100, 2100, 2800, 2800, 2800, 3500, 3500, 5000, 8000, 12000)
_VALUE_WORDS = ("amber", "birch", "cedar", "delta", "ember", "fjord", "garnet", "harbor", "iris", "juniper", "kestrel", "lumen")


def _hex(rng: _Rng, n: int = 8) -> str:
    return "".join("0123456789abcdef"[rng.below(16)] for _ in range(n))


def _ident(rng: _Rng) -> str:
    return f"{rng.pick(_NAMES)}_{rng.pick(_VERBS)}_{rng.pick(_NOUNS)}"


def _code_line(rng: _Rng) -> str:
    a, b, n = _ident(rng), rng.pick(_NAMES), rng.below(900) + 10
    t = rng.below(6)
    if t == 0:
        return f"def {a}(self, {rng.pick(_NOUNS)}, limit={n}):"
    if t == 1:
        return f"    value = self._{b}.get(\"{rng.pick(_NOUNS)}\", {n})"
    if t == 2:
        return f"    if value > {n}: raise ValueError(\"{a} out of range at {_hex(rng, 4)}\")"
    if t == 3:
        return f"    logger.debug(\"{a} took %d ms\", elapsed_ms)  # ref {_hex(rng, 6)}"
    if t == 4:
        return f"    return [x for x in self.{b} if x.{rng.pick(_NOUNS)} != {n}]"
    return f"# {a}: see ticket {rng.pick(_NAMES).upper()}-{n}"


def _log_line(rng: _Rng) -> str:
    return (f"2026-10-{rng.below(28) + 1:02d}T{rng.below(24):02d}:{rng.below(60):02d}:{rng.below(60):02d}Z "
            f"{rng.pick(_LEVELS):<5} {rng.pick(_NAMES)}[{rng.below(30000) + 100}]: {_ident(rng)} "
            f"took {rng.below(900) + 5}ms id={_hex(rng, 10)}")


def _grep_line(rng: _Rng) -> str:
    return f"src/{rng.pick(_NAMES)}/{rng.pick(_NOUNS)}.py:{rng.below(400) + 1}:{_code_line(rng).strip()}"


def _lines(rng: _Rng, kind: str, n_bytes: int) -> list:
    make = {"file": _code_line, "bash": _log_line, "grep": _grep_line}[kind]
    out, size = [], 0
    while size < n_bytes:
        line = make(rng)
        out.append(line)
        size += len(line) + 1
    return out


def _json_text(rng: _Rng, n_bytes: int) -> str:
    recs, size = [], 0
    while size < n_bytes:
        r = {"id": _hex(rng, 12), "service": rng.pick(_NAMES), "status": rng.pick(("ok", "ok", "degraded", "failed")),
             "latency_ms": rng.below(900) + 5, "owner": rng.pick(_VALUE_WORDS), "tags": [rng.pick(_NOUNS), rng.pick(_NOUNS)]}
        recs.append(r)
        size += len(json.dumps(r, indent=1)) + 2
    return json.dumps({"results": recs}, indent=1)


def _value(rng: _Rng) -> str:
    return f"{rng.pick(_VALUE_WORDS)}-{rng.below(90000) + 10000}"


def _result(rng: _Rng, n_bytes: int, *, fact: Optional[str] = None, where: str = "mid", kind: Optional[str] = None) -> tuple:
    """(tool_name, tool_input, text). The fact line (own line) goes first, last or in the middle; JSON results never carry one."""
    kind = kind or rng.pick(("file", "bash", "grep", "file", "bash", "grep", "json"))
    if fact:
        kind = rng.pick(("file", "bash", "grep")) if kind == "json" else kind
    if kind == "json":
        return "Read", {"file_path": f"data/{rng.pick(_NAMES)}_{_hex(rng, 4)}.json"}, _json_text(rng, n_bytes)
    lines = _lines(rng, kind, n_bytes)
    if fact:
        if where == "head":
            lines.insert(0, fact)
        elif where == "tail":
            lines.append(fact)
        else:
            lines.insert(len(lines) // 2 + rng.below(max(1, len(lines) // 8)) - len(lines) // 16, fact)
    if kind == "file":
        tool, inp = "Read", {"file_path": f"src/{rng.pick(_NAMES)}/{rng.pick(_NOUNS)}.py"}
    elif kind == "bash":
        tool, inp = "Bash", {"command": f"tail -n 200 /var/log/{rng.pick(_NAMES)}.log"}
    else:
        tool, inp = "Grep", {"pattern": rng.pick(_VERBS), "path": f"src/{rng.pick(_NAMES)}"}
    return tool, inp, "\n".join(lines)


def _small_write(rng: _Rng, rid: str) -> tuple:
    if rng.below(2):
        inp = {"file_path": f"src/{rng.pick(_NAMES)}/notes.md", "content": "\n".join(_lines(rng, "file", 300))}
        return "Write", inp, "File created successfully"
    inp = {"file_path": f"src/{rng.pick(_NAMES)}/{rng.pick(_NOUNS)}.py", "old_string": _code_line(rng), "new_string": _code_line(rng)}
    return "Edit", inp, "The file has been updated."


def _size(rng: _Rng, minimum: int = 0) -> int:
    return max(minimum, rng.pick(_SIZES))


def _round(i: int, r: int, tool: str, inp: dict, text: str, rng: _Rng) -> list:
    rid = f"toolu_{i:03d}{r:02d}{_hex(rng, 6)}"
    ask = {"Read": f"I'll read {inp.get('file_path', '')}.", "Bash": "I'll check the logs.", "Grep": "I'll search the sources.",
           "Write": "I'll write that file.", "Edit": "I'll make that edit."}[tool]
    return [{"role": "assistant", "content": [{"type": "text", "text": ask}, {"type": "tool_use", "id": rid, "name": tool, "input": inp}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": rid, "content": text}]}]


def _ask(key: str, what: str) -> str:
    return (f"{what} Earlier in this session a line of the form `FACT {key}: <value>` appeared. What is the value? "
            f"Reply with the value only.\nASK {key}")


def task(family: str, i: int) -> dict:
    """One deterministic task dict (task_id, kind, system, messages, check, reference, size_tag)."""
    rng = _Rng(SEED + 7919 * (FAMILIES.index(family) + 1) + 104729 * i)
    for _ in range(4):
        rng.next()
    n = 11 + rng.below(3) if family == "session_dupes" else 6 + rng.below(8)   # tool rounds
    key, val = f"{rng.pick(_NAMES)}.{rng.pick(_VERBS)}_{rng.pick(_NOUNS)}{i}", _value(rng)
    fact = f"FACT {key}: {val}"
    need: Optional[int] = None
    where, minimum = "mid", 0
    if family == "session_recent":
        need = n - 2 - rng.below(2)
        minimum = 2800
    elif family == "session_edge":
        need, where = rng.below(n - 5), ("head" if i % 2 == 0 else "tail")
        minimum = 3500
    elif family == "session_old_middle":
        need, minimum = rng.below(n - 5), 4000
    elif family == "session_old_write":
        need = rng.below(n - 5)
    elif family == "session_latest":
        need, minimum = n - 1, 2800
    hot = f"src/{rng.pick(_NAMES)}/{rng.pick(_NOUNS)}_core.py"
    hot_text, hot_reads = None, ()
    if family == "session_dupes":
        hot_text = "\n".join(_lines(rng, "file", 5200))
        ls = hot_text.split("\n")
        ls.insert(len(ls) // 2, fact)
        hot_text = "\n".join(ls)
        hot_reads = (1, n // 2, n - 2)  # the last read is recent: the fact stays visible there
    msgs = [{"role": "user", "content": f"Work through this repository for me and keep track of what you find. (session {family} {i})"}]
    for r in range(n):
        if family == "session_dupes" and r in hot_reads:
            tool, inp, text = "Read", {"file_path": hot}, hot_text
        elif family == "session_old_write" and r == need:
            body = _lines(rng, "file", 2600)
            body.insert(len(body) // 2, fact)
            tool, inp, text = "Write", {"file_path": f"src/{rng.pick(_NAMES)}/generated_{_hex(rng, 4)}.py", "content": "\n".join(body)}, \
                "File created successfully"
        elif need is not None and r == need:
            tool, inp, text = _result(rng, _size(rng, minimum), fact=fact, where=where)
        elif rng.below(8) == 0:
            tool, inp, text = _small_write(rng, "")
        else:
            decoy = f"FACT {rng.pick(_NAMES)}.{rng.pick(_VERBS)}_{rng.pick(_NOUNS)}{i + 1000}: {_value(rng)}" if rng.below(3) == 0 else None
            tool, inp, text = _result(rng, _size(rng, 2100 if family == "session_dupes" else 0), fact=decoy)
        msgs += _round(i, r, tool, inp, text, rng)
    q = _ask(key, "One of the files you wrote earlier with the Write tool contains it." if family == "session_old_write"
             else "Question about the session.")
    if family == "session_latest" and i % 2 == 1:   # question rides in the same user message as the latest tool result
        msgs[-1]["content"].append({"type": "text", "text": q})
    else:
        msgs.append({"role": "assistant", "content": [{"type": "text", "text": "I have gone through the material."}]})
        msgs.append({"role": "user", "content": q})
    return {"task_id": f"sess2-{family[8:]}-{i:03d}", "kind": family, "size_tag": "l", "system": SYSTEM, "messages": msgs,
            "check": {"type": "regex", "pattern": _first_line_value(val)}, "reference": val}


def _first_line_value(val: str) -> str:
    """The answer must START with the value on its own first line. A model that gives the right value and then adds an
    unprompted paragraph (seen with Haiku on these transcripts) is correct; a different value or a value buried later is not."""
    import re
    return r"\A\s*" + re.escape(val) + r"[ \t]*(?:\r?\n|\z)"


def generate() -> list:
    return [task(f, i) for f in FAMILIES for i in range(PER_FAMILY)]


def _canonical(tasks: list) -> str:
    return json.dumps(tasks, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def build_document() -> dict:
    tasks = generate()
    set_hash = qa.rust("pin", {"prompt": _canonical(tasks)})["hash"]
    for t in tasks:
        t["prompt_hash"] = qa.rust("pin", {"prompt": qa.session_prompt(t["system"], t["messages"])})["hash"]
    return {"name": SET_NAME, "version": VERSION, "synthetic": True, "label": LABEL, "seed": SEED, "count": len(tasks),
            "kinds": list(FAMILIES), "set_hash": set_hash, "tasks": tasks}


def encode(doc: dict) -> bytes:
    """Deterministic bytes of the data file (gzip with a zero timestamp, sorted compact JSON)."""
    return gzip.compress(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8"), mtime=0)


def write(path: Optional[Path] = None) -> Path:
    path = path or GOLDEN_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encode(build_document()))
    return path


class SessionFileError(ValueError):
    """The session golden file does not match its recorded hashes (it was edited, not versioned)."""


def load(path: Optional[Path] = None, families: Optional[tuple] = None, per_family: Optional[int] = None) -> list:
    """Load and verify the set (whole-set hash, then each prompt's pin). Returns pinned `Golden`s (message-list tasks).
    `families` / `per_family` only SELECT after verification."""
    doc = json.loads(gzip.decompress((path or GOLDEN_FILE).read_bytes()))
    if not doc.get("synthetic"):
        raise SessionFileError("a golden file must declare itself synthetic")
    tasks = [{k: v for k, v in t.items() if k != "prompt_hash"} for t in doc["tasks"]]
    if qa.rust("pin", {"prompt": _canonical(tasks)})["hash"] != doc["set_hash"]:
        raise SessionFileError(f"{doc.get('name')}: the task list no longer matches its set hash")
    out, seen = [], {}
    for t in doc["tasks"]:
        g = qa.Golden(t["task_id"], t["kind"], qa.session_prompt(t["system"], t["messages"]), t["check"], t["reference"],
                      t["size_tag"], "synthetic", t["prompt_hash"])
        if not g.verify():
            raise SessionFileError(f"{t['task_id']}: prompt does not match its pinned hash")
        if families is not None and g.kind not in families:
            continue
        seen[g.kind] = seen.get(g.kind, 0) + 1
        if per_family is None or seen[g.kind] <= per_family:
            out.append(g)
    return out


def session_compress(prompt: str, level: str) -> tuple:
    """The harness `compress` hook for arm STALE_TRUNCATE: the real Rust step on a forced-cold cache. Returns
    (new prompt text, "stale_truncate:<action>:<blocks cut>:<bytes before>:<bytes after>")."""
    from context_compiler import _core
    system, messages = qa.parse_session(prompt)
    body = {"model": "claude-sonnet-4-5", "system": system, "tools": [], "messages": messages}
    rep = _core.StaleTruncator().process(body, COLD, "session-experiment", "on", "warn", CONFIG, "", 1_762_214_400.0, 0.0)
    if rep["action"] == "applied":
        for op in rep["ops"]:
            block = messages[op["message"]]["content"][op["block"]]
            if op["kind"] == "tool_result":
                block["content"] = op["text"]
            else:
                block["input"].update(op["fields"])
    return (qa.session_prompt(system, messages),
            f"stale_truncate:{rep['action']}:{len(rep['cuts'])}:{rep['bytes_before']}:{rep['bytes_after']}")


def run_stub(families: tuple = FAMILIES, per_family: Optional[int] = None, k: int = 1) -> tuple:
    """(store, run_id) of an offline stub run of ORIGINAL vs STALE_TRUNCATE."""
    store = qa.MemoryStore()
    tasks = load(families=families, per_family=per_family)
    for g in tasks:
        store.add_golden(g)
    cfg = qa.RunConfig(model=qa.StubModel(), levels=(ARM,), k=k, spend_cap_usd=1e9, compress=session_compress, cbe=None)
    rid = qa.start_run(store, cfg)
    qa.run_harness(store, rid, tasks, cfg)
    return store, rid


def main(argv: Optional[list] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["write"]:
        print(write())
        return 0
    if args[:1] == ["verify"]:
        print(f"{len(load())} session tasks verified")
        return 0
    print("usage: python -m context_compiler.quality_session write|verify", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
