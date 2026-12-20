"""Generate the cross-process determinism corpus for `cc_compiler::process_uncached`.

The corpus feeds two checks (C3 R3 cache recovery, decision CR8): `crates/cc-compiler/tests/determinism.rs` compares
every item's output digest with the committed golden (`determinism_golden.json`), and
`python/tests/test_process_determinism.py` runs it through `_core.process` in two fresh interpreters. A restarted
proxy recompiles resent items and must send the same bytes, so the output may depend only on the input and the
parameters: never on hash seeds, iteration order, time or thread count.

Composition: prose, code, JSON, HTML, logs, CSV, tool output over 6,000 tokens with three tasks each, PII-bearing text
with `redact_pii` on and off, every source / name the proxy uses, levels O0-O3, dictionary / shorthand on and off.

Seeded and standard library only: the same script always writes the same file.

Usage:
    python scripts/gen_determinism_corpus.py            # writes crates/cc-compiler/tests/data/determinism_corpus.json
    python scripts/gen_determinism_corpus.py --check    # exit 1 when the committed file differs
"""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "crates" / "cc-compiler" / "tests" / "data" / "determinism_corpus.json"
SEED = 20261023

# (source_type, source_name) pairs the proxy and the interceptor send (proxy/cc_proxy.py, interceptor.py).
SOURCES = [
    ("system", "system_prompt"),
    ("system", "system"),
    ("system", "skills"),
    ("llm_call", "user_message"),
    ("llm_call", "assistant_response"),
    ("llm_call", "user"),
    ("llm_call", "assistant"),
    ("tool", "Bash"),
    ("tool", "Read"),
    ("tool", "Grep"),
    ("tool", "Glob"),
    ("tool", "WebFetch"),
    ("tool", "Edit"),
    ("tool", "tool"),
    ("tool", "mcp__github__get_issue"),
    ("agent", "Task"),
    ("vault_fallback", "vault_fallback"),
    ("history", "history"),
]
LEVELS = ["O0", "O1", "O2", "O3"]
MODELS = ["claude-sonnet-4-5", "claude-opus-4-1", "gpt-4o", ""]

WORDS = (
    "proxy cache request response conversation token budget compiler level history prompt model provider "
    "service database replica workspace pipeline output input digest key scope session agent tool result "
    "message system user assistant query index schema table column row record batch queue worker thread "
    "latency throughput error warning retry timeout limit quota policy rule guard trace span metric "
    "deployment release version branch commit review test fixture corpus golden revision checkpoint"
).split()
NAMES = ["Alice", "Bob", "Carol", "Dmitri", "Esther", "Farid", "Grace", "Hiro", "Ines", "Jamal"]
# Wordy phrases the English dictionary rewrites.
WORDY = ["in order to", "due to the fact that", "at this point in time", "a large number of", "in accordance with",
         "for the purpose of", "has the ability to", "as mentioned above", "in addition to", "at the present time"]
TERMS = ["Postgres", "Redis", "Kafka", "the proxy", "the dashboard", "BLAKE3", "the vault", "the guard", "S3", "MLflow"]


def sentence(r: random.Random, n: int | None = None) -> str:
    n = n or r.randint(6, 18)
    words = [r.choice(WORDS) for _ in range(n)]
    words[0] = words[0].capitalize()
    if r.random() < 0.3:
        words.insert(r.randint(1, len(words) - 1), r.choice(NAMES))
    if r.random() < 0.2:
        words.insert(r.randint(1, len(words) - 1), str(r.randint(1, 99999)))
    if r.random() < 0.3:
        words.insert(r.randint(1, len(words) - 1), r.choice(WORDY))
    return " ".join(words) + r.choice([".", ".", ".", "!", "?"])


def structured_sentence(r: random.Random) -> str:
    """Sentences the semantic and knowledge-graph passes extract structure from."""
    t, u = r.choice(TERMS), r.choice(TERMS)
    return r.choice([
        f"We decided to use {t} for the {r.choice(WORDS)} layer.",
        f"The goal is to {r.choice(['ship', 'cut', 'measure', 'cache', 'verify'])} the {r.choice(WORDS)}.",
        f"The {r.choice(WORDS)} must never {r.choice(['log', 'store', 'leak', 'drop'])} the {r.choice(WORDS)}.",
        f"The {r.choice(WORDS)} must always {r.choice(['verify', 'flush', 'retry', 'sign'])} the {r.choice(WORDS)}.",
        f"{r.choice(NAMES)} manages {r.choice(NAMES)}. {r.choice(NAMES)} works on {t}.",
        f"{t} depends on {u}.",
        f"{r.choice(WORDS).upper()}_{r.choice(WORDS).upper()} = {r.randint(1, 5000)}",
        f"Because the {r.choice(WORDS)} was too slow, we added {t}.",
        f"Retry is {r.randint(1, 9)}. Retry is {r.randint(10, 20)}.",
        f"See https://docs.example.com/{r.choice(WORDS)}/{r.choice(WORDS)}/{r.randint(1000, 9999)}/reference.html for details.",
        f"Read [the {r.choice(WORDS)} guide](https://example.org/guides/{r.choice(WORDS)}-{r.choice(WORDS)}/index.html) first.",
    ])


def prose(r: random.Random) -> str:
    paras = []
    for _ in range(r.randint(1, 7)):
        parts = [structured_sentence(r) if r.random() < 0.35 else sentence(r) for _ in range(r.randint(1, 8))]
        paras.append(" ".join(parts))
    text = "\n\n".join(paras)
    if r.random() < 0.3:  # repeated phrases, exact duplicate paragraphs (dedup, repetition collapse)
        dup = paras[0]
        text += "\n\n" + dup + "\n\n" + dup
    if r.random() < 0.25:
        text = "# " + sentence(r, 4).rstrip(".!?") + "\n\n" + text
    if r.random() < 0.2:
        rows = [{"id": i, "name": r.choice(NAMES), "role": r.choice(WORDS), "active": r.random() < 0.5} for i in range(r.randint(2, 6))]
        text += "\n\nResponse:\n" + json.dumps(rows, indent=2)
    if r.random() < 0.15:
        text += "\n\n- " + "\n- ".join(sentence(r, 5) for _ in range(r.randint(2, 6)))
    return text


def code(r: random.Random) -> str:
    lang = r.choice(["python", "rust", "js"])
    fns = []
    for i in range(r.randint(1, 6)):
        a, b = r.choice(WORDS), r.choice(WORDS)
        if lang == "python":
            fns.append(f"def {a}_{b}_{i}(self, {a}, {b}=None):\n    \"\"\"{sentence(r, 8)}\"\"\"\n"
                       f"    if {b} is None:\n        {b} = {{}}\n    for item in {a}:\n        {b}[item.key] = item.value\n"
                       f"    return {b}\n")
        elif lang == "rust":
            fns.append(f"/// {sentence(r, 8)}\npub fn {a}_{b}_{i}({a}: &[u32], {b}: usize) -> Option<u32> {{\n"
                       f"    let mut total = 0u32;\n    for x in {a}.iter().take({b}) {{\n        total = total.wrapping_add(*x);\n    }}\n"
                       f"    if total == 0 {{ None }} else {{ Some(total) }}\n}}\n")
        else:
            fns.append(f"// {sentence(r, 8)}\nexport function {a}{b.capitalize()}{i}({a}, {b}) {{\n"
                       f"  const out = [];\n  for (const x of {a}) {{\n    if (x.{b}) out.push(x.id);\n  }}\n  return out;\n}}\n")
    if r.random() < 0.4:
        fns.append(fns[0])  # duplicated function (code dedup)
    header = {"python": "import os\nimport sys\n\n", "rust": "use std::collections::BTreeMap;\n\n", "js": "'use strict';\n\n"}[lang]
    text = header + "\n".join(fns)
    if r.random() < 0.3:
        text = f"Here is the change:\n\n```{lang}\n{text}```\n\n{sentence(r)}"
    return text


def json_doc(r: random.Random) -> str:
    kind = r.randint(0, 3)
    if kind == 0:
        keys = r.sample(WORDS, r.randint(3, 9))
        rows = [{k: (r.randint(0, 999) if r.random() < 0.4 else r.choice(WORDS)) for k in keys} for _ in range(r.randint(2, 30))]
        return json.dumps(rows, indent=r.choice([None, 2]))
    if kind == 1:
        cfg = {r.choice(WORDS): {r.choice(WORDS): r.randint(0, 100), "enabled": r.random() < 0.5,
                                 "tags": r.sample(WORDS, 3)} for _ in range(r.randint(2, 8))}
        return json.dumps(cfg, indent=2)
    if kind == 2:
        return json.dumps({"results": [{"id": f"{r.getrandbits(64):016x}", "score": round(r.random(), 4),
                                        "text": sentence(r)} for _ in range(r.randint(3, 15))], "total": r.randint(10, 500)})
    return json.dumps([r.choice(WORDS) for _ in range(r.randint(3, 40))])


def html_doc(r: random.Random) -> str:
    body = "".join(f"<div class=\"c{i}\"><h2>{sentence(r, 4)}</h2><p>{sentence(r)}</p>"
                   f"<a href=\"https://example.com/{r.choice(WORDS)}\">{r.choice(WORDS)}</a></div>" for i in range(r.randint(2, 20)))
    nav = "<nav><ul>" + "".join(f"<li><a href=\"/{w}\">{w}</a></li>" for w in r.sample(WORDS, 6)) + "</ul></nav>"
    return ("<!doctype html><html><head><title>" + sentence(r, 3) + "</title><script>var t = " + str(r.randint(0, 9))
            + ";</script><style>p{color:#333}</style></head><body>" + nav + body + "<footer>&copy; 2026</footer></body></html>")


def log_doc(r: random.Random, lines: int | None = None) -> str:
    out = []
    t = 1_760_000_000
    for i in range(lines or r.randint(4, 120)):
        t += r.randint(0, 3)
        lvl = r.choices(["INFO", "DEBUG", "WARN", "ERROR"], [10, 5, 2, 1])[0]
        hh, mm, ss = (t // 3600) % 24, (t // 60) % 60, t % 60
        kind = r.randint(0, 5)
        if kind == 0:
            msg = f"Downloading package {r.choice(WORDS)}-{r.randint(1, 9)}.{r.randint(0, 20)}... {r.choice([10, 50, 90, 100])}%"
        elif kind == 1:
            msg = f"request {r.getrandbits(48):012x} served in {r.randint(1, 900)}ms"
        elif kind == 2:
            msg = f"worker {r.randint(1, 8)} picked job {r.randint(10000, 99999)}"
        elif kind == 3 and lvl in ("WARN", "ERROR"):
            msg = f"{r.choice(['failed', 'error', 'warning'])}: {sentence(r, 6)}"
        else:
            msg = sentence(r, 7)
        out.append(f"2026-10-23T{hh:02d}:{mm:02d}:{ss:02d}Z {lvl} {msg}")
    if r.random() < 0.3:
        out.append("test result: FAILED. 41 passed; 1 failed")
    return "\n".join(out)


def build_doc(r: random.Random) -> str:
    """Build, test and access-log output with runs of progress noise (log collapse on tool output)."""
    out = []
    for _ in range(r.randint(2, 5)):
        kind = r.randint(0, 3)
        n = r.randint(3, 25)
        if kind == 0:
            out += [f"   Compiling {r.choice(WORDS)}-{r.choice(WORDS)} v{r.randint(0, 3)}.{r.randint(0, 40)}.{r.randint(0, 9)}" for _ in range(n)]
        elif kind == 1:
            out += [f"tests/test_{r.choice(WORDS)}.py::test_{r.choice(WORDS)}_{i} PASSED" for i in range(n)]
        elif kind == 2:
            out += [f"Collecting {r.choice(WORDS)}=={r.randint(1, 9)}.{r.randint(0, 30)}" for _ in range(n)]
        else:
            out += [f'127.0.0.1 - - "GET /api/{r.choice(WORDS)}/{r.randint(1, 999)} HTTP/1.1" 200 {r.randint(10, 9999)}' for _ in range(n)]
        if r.random() < 0.5:
            out.append(f"error: {sentence(r, 6)}")
    return "\n".join(out) + ("\n" if r.random() < 0.5 else "")


def messy_doc(r: random.Random) -> str:
    """Prose with irregular whitespace and repeated lines (what the compiler's lossless passes remove)."""
    lines = []
    for _ in range(r.randint(4, 30)):
        words = sentence(r).split(" ")
        line = "".join(w + " " * r.choice([1, 1, 2, 3, 5]) for w in words).rstrip() + " " * r.choice([0, 0, 2, 4])
        lines.append(("\t" if r.random() < 0.2 else "") + line)
        if r.random() < 0.3:
            lines.append(line)
        lines += [""] * r.choice([0, 1, 1, 2, 4])
    return "\n".join(lines)


def csv_doc(r: random.Random) -> str:
    cols = r.sample(WORDS, r.randint(3, 7))
    sep = r.choice([",", "\t", "|"])
    rows = [sep.join(cols)]
    for _ in range(r.randint(2, 40)):
        rows.append(sep.join(str(r.randint(0, 999)) if r.random() < 0.5 else r.choice(WORDS) for _ in cols))
    if r.random() < 0.3:
        rows.append(rows[1])
    return "\n".join(rows)


def luhn_number(r: random.Random) -> str:
    digits = [4] + [r.randint(0, 9) for _ in range(14)]
    total = 0
    for i, d in enumerate(reversed(digits)):
        d2 = d * 2 if i % 2 == 0 else d
        total += d2 - 9 if d2 > 9 else d2
    digits.append((10 - total % 10) % 10)
    s = "".join(map(str, digits))
    return " ".join(s[i:i + 4] for i in range(0, 16, 4))


def pii_doc(r: random.Random) -> str:
    who = r.choice(NAMES)
    parts = [
        sentence(r),
        f"Contact {who} at {who.lower()}.{r.choice(WORDS)}@example.com or {r.choice(NAMES).lower()}@corp.example.org.",
        f"Phone: ({r.randint(201, 989)}) {r.randint(200, 999)}-{r.randint(1000, 9999)}.",
        f"SSN {r.randint(100, 665)}-{r.randint(10, 99)}-{r.randint(1000, 9999)} is on file.",
        f"Card {luhn_number(r)} was charged.",
        f"Server at 10.{r.randint(0, 255)}.{r.randint(0, 255)}.{r.randint(1, 254)} answered.",
        sentence(r),
    ]
    r.shuffle(parts)
    if r.random() < 0.3:
        parts.append("key AKIAIOSFODNN7EXAMPLE in env")
    return " ".join(parts) if r.random() < 0.5 else "\n".join(parts)


def big_tool_output(r: random.Random, kind: int) -> str:
    """Tool output well over 6,000 tokens (BM25 selection fires with a task)."""
    if kind == 0:
        return log_doc(r, 520)
    if kind == 1:
        secs = []
        for s in range(36):
            secs.append(f"## {sentence(r, 4).rstrip('.!?')}\n\n" + " ".join(
                structured_sentence(r) if r.random() < 0.2 else sentence(r) for _ in range(12)))
        return "\n\n".join(secs)
    if kind == 2:
        return "\n".join(f"src/{r.choice(WORDS)}/{r.choice(WORDS)}_{i}.rs:{r.randint(1, 900)}: {sentence(r)}" for i in range(420))
    return json.dumps([{"id": i, "title": sentence(r, 5), "body": sentence(r, 20), "state": r.choice(["open", "closed"])}
                       for i in range(150)], indent=2)


TASKS = [
    "find why the proxy cache misses after a restart",
    "list every error and warning about the database replica",
    "which worker timed out and what was the retry policy",
]


def params(r: random.Random, source: tuple[str, str], **over) -> dict:
    p = {
        "source_type": source[0],
        "source_name": source[1],
        "level": r.choice(LEVELS),
        "dict_compress_enabled": r.random() < 0.5,
        "shorthand_enabled": r.random() < 0.5,
        "safety_enabled": r.random() < 0.85,
        "redact_pii": False,
        "task": None,
        "model": r.choice(MODELS),
    }
    p.update(over)
    return p


# ── Context kinds (C3 R3 CT23, CT29): diffs, tables, documents and their near misses ─────────────────────────────

def diff_doc(r: random.Random, files: int = 3, generated: bool = False) -> str:
    out = []
    for f in range(files):
        path = "package-lock.json" if generated and f == 0 else f"src/{r.choice(WORDS)}/{r.choice(WORDS)}_{f}.py"
        out += [f"diff --git a/{path} b/{path}",
                f"index {r.randint(10**6, 10**7 - 1):x}..{r.randint(10**6, 10**7 - 1):x} 100644",
                f"--- a/{path}", f"+++ b/{path}"]
        for _ in range(r.randint(1, 3)):
            start = r.randint(1, 400)
            out.append(f"@@ -{start},9 +{start},10 @@ def {r.choice(WORDS)}():")
            out += [f" {sentence(r, 6)}" for _ in range(3)]
            out += [f"-    {sentence(r, 5)}", f"+    {sentence(r, 5)}", f"+    {sentence(r, 5)}"]
            out += [f" {sentence(r, 6)}" for _ in range(3)]
    return "\n".join(out) + "\n"


def md_doc(r: random.Random, sections: int = 5) -> str:
    parts = [f"# {sentence(r, 4).rstrip('.!?')}"]
    for _ in range(sections):
        parts.append(f"## {sentence(r, 3).rstrip('.!?')}\n\n" + " ".join(sentence(r) for _ in range(r.randint(3, 8))))
    return "\n\n".join(parts)


def pipe_table(r: random.Random) -> str:
    cols = r.sample(WORDS, 4)
    rows = ["| " + " | ".join(cols) + " |", "|" + "|".join(["---"] * 4) + "|"]
    for _ in range(r.randint(8, 30)):
        rows.append("| " + " | ".join(str(r.randint(0, 999)) if r.random() < 0.5 else r.choice(WORDS) for _ in cols) + " |")
    return "\n".join(rows)


def pipe_cell_table(r: random.Random) -> str:
    """A CSV whose command column holds shell pipelines: every cell has a `|`, which a sampled (Markdown pipe) table
    must write as `\\|` (C3 R3 Task 15)."""
    rows = ["id,cmd,status"]
    for i in range(320):
        cmd = f"{r.choice(WORDS)} {r.choice(WORDS)}_{i} | {r.choice(WORDS)} | wc -l"
        rows.append(f'{i},"{cmd}",{r.choice(["ok", "retry", "failed"])}')
    return "\n".join(rows)


def kinds_items(r: random.Random, add_text, add_item) -> None:
    """Twelve items of the new kinds, appended after every older item so their ids, parameters and random draws
    do not move."""
    def p(source, **over):
        return params(r, source, **over)

    d1 = add_text("diff", diff_doc(r))
    d2 = add_text("diff", diff_doc(r, 4, generated=True))
    m1 = add_text("doc", md_doc(r, 6))
    m2 = add_text("doc", md_doc(r, 12))
    t1 = add_text("table", "\n".join(f"{w},{r.randint(0, 99)},{r.choice(WORDS)}" for w in r.sample(WORDS, 20)))
    t2 = add_text("table", pipe_table(r))
    t3 = add_text("table", "\n".join("\t".join([r.choice(WORDS)] + [str(r.randint(0, 999)) for _ in range(3)]) for _ in range(25)))
    # near misses: none of these is a diff, table or document
    n1 = add_text("near", "---\ntitle: " + sentence(r, 4) + "\ntags: [a, b]\n---\nSome text without headings. " + sentence(r))
    n2 = add_text("near", "def patch(text):\n    marker = '@@ -1,2 +1,2 @@'\n    return text.replace(marker, '')\n\n"
                          "class Hunk:\n    header = '@@'\n")
    n3 = add_text("near", "\n".join(f"{w}={r.randint(0, 999)}" for w in r.sample(WORDS, 12)))
    big_diff = add_text("diff", diff_doc(r, 60, generated=True))
    big_doc = add_text("doc", md_doc(r, 60))
    add_item(d1, p(("tool", "Bash"), level="O2"))
    add_item(d2, p(("llm_call", "user"), level="O1"))
    add_item(m1, p(("llm_call", "user_message"), level="O2"))
    add_item(m2, p(("tool", "WebFetch"), level="O3"))
    add_item(t1, p(("tool", "Read"), level="O2"))
    add_item(t2, p(("tool", "Bash"), level="O1"))
    add_item(t3, p(("tool", "Grep"), level="O2"))
    add_item(n1, p(("llm_call", "user"), level="O2"))
    add_item(n2, p(("tool", "Read"), level="O2"))
    add_item(n3, p(("tool", "Bash"), level="O1"))
    add_item(big_diff, p(("tool", "Bash"), task=TASKS[0], dict_compress_enabled=False, shorthand_enabled=False))
    add_item(big_doc, p(("tool", "Read"), task=TASKS[1], dict_compress_enabled=False, shorthand_enabled=False))
    # Task 15: a table over its budget whose cells hold `|` (drawn last, so no earlier item moves)
    pipes = add_text("table", pipe_cell_table(r))
    add_item(pipes, p(("tool", "Bash"), level="O2", task=TASKS[2], dict_compress_enabled=False, shorthand_enabled=False))


def build() -> dict:
    r = random.Random(SEED)
    texts: dict[str, str] = {}
    items: list[dict] = []

    def add_text(prefix: str, text: str) -> str:
        tid = f"{prefix}-{len(texts):03d}"
        texts[tid] = text
        return tid

    def add_item(tid: str, p: dict) -> None:
        items.append({"id": f"i{len(items):04d}", "text": tid, "params": p})

    gens = [("prose", prose, 60), ("code", code, 30), ("json", json_doc, 30), ("html", html_doc, 16),
            ("log", log_doc, 30), ("csv", csv_doc, 12), ("build", build_doc, 14), ("messy", messy_doc, 24)]
    tool_sources = [s for s in SOURCES if s[0] in ("tool", "agent")]
    prose_sources = [s for s in SOURCES if s[0] not in ("tool", "agent")]
    for prefix, gen, n in gens:
        for k in range(n):
            tid = add_text(prefix, gen(r))
            # Two parameter sets per text: one walks the levels and sources in turn (full coverage), one is random.
            pool = tool_sources if prefix == "build" else prose_sources if prefix == "messy" else SOURCES
            src = pool[(len(items) + k) % len(pool)]
            add_item(tid, params(r, src, level=LEVELS[k % 4], dict_compress_enabled=k % 2 == 0,
                                 shorthand_enabled=(k // 2) % 2 == 0))
            add_item(tid, params(r, r.choice(SOURCES)))

    # Every source / name at every level with dictionary and shorthand both ways, on one prose and one log text.
    pivot_prose = add_text("prose", "\n\n".join(prose(r) for _ in range(3)))
    pivot_log = add_text("log", log_doc(r, 60))
    for i, src in enumerate(SOURCES):
        for tid in (pivot_prose, pivot_log):
            on = i % 2 == 0
            add_item(tid, params(r, src, level=LEVELS[i % 4], dict_compress_enabled=on, shorthand_enabled=on))
            add_item(tid, params(r, src, level=LEVELS[(i + 1) % 4], dict_compress_enabled=not on, shorthand_enabled=not on))

    # Oversized tool output, three tasks each (and once with no task).
    for kind in range(4):
        for copy in range(2):
            tid = add_text("big", big_tool_output(r, kind))
            src = [("tool", "Bash"), ("tool", "Read"), ("tool", "WebFetch"), ("agent", "Task")][(kind + copy) % 4]
            for task in TASKS:
                add_item(tid, params(r, src, task=task, dict_compress_enabled=False, shorthand_enabled=False))
            add_item(tid, params(r, src, task=None, level="O0"))

    # PII-bearing text with redact_pii on and off (safety on; once more with safety off).
    for _ in range(16):
        tid = add_text("pii", pii_doc(r))
        src = r.choice(SOURCES)
        add_item(tid, params(r, src, redact_pii=True, safety_enabled=True))
        add_item(tid, params(r, src, redact_pii=False, safety_enabled=True))
        if r.random() < 0.4:
            add_item(tid, params(r, src, redact_pii=True, safety_enabled=False))

    # Edge cases.
    for text in ["", "   \n\t ", "ok", "é漢字🙂 — unicode, ünïcödé and RTL שלום.", "a\n" * 50,
                 "\r\n".join(sentence(r) for _ in range(10))]:
        tid = add_text("edge", text)
        for level in LEVELS:
            add_item(tid, params(r, r.choice(SOURCES), level=level))

    kinds_items(r, add_text, add_item)

    return {
        "about": "Cross-process determinism corpus (C3 R3 CR8). Generated by scripts/gen_determinism_corpus.py; "
                 "do not edit by hand.",
        "seed": SEED,
        "texts": texts,
        "items": items,
    }


def render(corpus: dict) -> str:
    return json.dumps(corpus, ensure_ascii=False, indent=1, sort_keys=False) + "\n"


def main(argv: list[str]) -> int:
    out = render(build())
    if "--check" in argv:
        current = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if current != out:
            print(f"{OUT} is out of date: run python scripts/gen_determinism_corpus.py", file=sys.stderr)
            return 1
        return 0
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(out, encoding="utf-8", newline="\n")
    corpus = json.loads(out)
    print(f"wrote {OUT.relative_to(ROOT)}: {len(corpus['items'])} items over {len(corpus['texts'])} texts, "
          f"{len(out.encode()) // 1024} KiB")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
