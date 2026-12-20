"""The M6 types corpus: 12 items for each of four context types (diff, code, document, table / JSON record array),
each a tool result with the task the user asked and the needles (facts the task needs) that must survive. Every item
is over its type's default budget; `under_budget()` gives a small twin of each, which must see no lossy change.

Generation is deterministic (a fixed LCG, no `random`, no clock), so the corpus is the same on every run."""
from __future__ import annotations

import json

TYPES = ("diff", "code", "document", "table")
PER_TYPE = 12
#: Savings the plan asks for at O2, per type (fraction of the item's tokens), M6.
THRESHOLDS = {"diff": 0.30, "code": 0.40, "document": 0.50, "table": 0.60}
#: Default budgets in tokens (cc_compiler::budget): the table type's JSON record arrays take the tool default.
BUDGET_TOKENS = {"diff": 6000, "code": 4000, "document": 6000, "table": 2000}


class Rng:
    """A fixed linear congruential generator (the same sequence on every Python)."""

    def __init__(self, seed: int):
        self.s = (seed * 2654435761 + 12345) % 2**32

    def next(self, n: int) -> int:
        self.s = (self.s * 1664525 + 1013904223) % 2**32
        return (self.s >> 8) % n

    def pick(self, xs):
        return xs[self.next(len(xs))]


WORDS = ["alpha", "bravo", "cedar", "delta", "ember", "falcon", "garnet", "harbor", "indigo", "juniper", "kestrel",
         "lantern", "meadow", "nimbus", "orchid", "pebble", "quartz", "raven", "sierra", "tundra", "umber", "violet",
         "willow", "xenon", "yarrow", "zephyr"]


def word(r: Rng) -> str:
    return r.pick(WORDS)


# ---- diff ----

def _diff(k: int, scale: int, units: int = 0) -> dict:
    r = Rng(100 + k)
    files, needles = [], []
    n_files = 7 * scale // 10 + 1 if scale < 10 else 7
    out = []
    for f in range(n_files):
        path = f"src/{word(r)}/{word(r)}_{k}_{f}.py"
        out += [f"diff --git a/{path} b/{path}", f"index {1000 + f * 7:x}ab..{2000 + f * 11:x}cd 100644",
                f"--- a/{path}", f"+++ b/{path}"]
        start = 10 + r.next(50)
        ctx = units or (20 + 2 * k if scale >= 10 else 6)
        body = []
        add_line = f"    if retries_{k}_{f} > MAX_RETRIES_{k}_{f}:  # changed in diff {k}"
        del_line = f"    if retries_{k}_{f} > 3:"
        for j in range(ctx):
            body.append(f"     value_{j} = compute_{word(r)}(item, {r.next(900)})  # keeps the {word(r)} state in step")
        body += [f"-{del_line}", f"+{add_line}", f"+        raise RetryError('{word(r)} budget {k}-{f} spent')"]
        for j in range(ctx):
            body.append(f"     result_{j} = merge_{word(r)}(result, value_{j % 7}, {r.next(900)})  # tail of the block")
        n_old = sum(1 for b in body if b[0] in " -")
        n_new = sum(1 for b in body if b[0] in " +")
        out.append(f"@@ -{start},{n_old} +{start},{n_new} @@ def handler_{k}_{f}(item, result):")
        out += body
        needles += [add_line.strip(), del_line.strip()]
    if scale >= 10 and k % 3 == 0:
        out += ["diff --git a/package-lock.json b/package-lock.json", "index 3f2a1b0..9c8d7e6 100644",
                "--- a/package-lock.json", "+++ b/package-lock.json", "@@ -1,40 +1,40 @@"]
        out += [f'     "node_modules/pkg{j}": {{"version": "1.{j}.0"}},' if j % 5 else f'-    "node_modules/pkg{j}": {{"version": "0.{j}.0"}},\n+    "node_modules/pkg{j}": {{"version": "1.{j}.0"}},'
                for j in range(40)]
    task = f"What changed in handler_{k}_0 and why does it raise RetryError after the retries budget is spent?"
    return {"text": "\n".join(out) + "\n", "task": task, "needles": needles[:6], "tool": "Bash"}


# ---- code ----

def _code(k: int, scale: int, units: int = 0) -> dict:
    r = Rng(200 + k)
    n_funcs = units or (20 + k if scale >= 10 else 4)
    body_lines = 24 if scale >= 10 else 8
    lines = [f"\"\"\"module {k}: services for the {word(r)} pipeline.\"\"\"", "import os", "import json", ""]
    target = f"reconcile_ledger_{k}"
    needles = []
    for f in range(n_funcs):
        name = target if f == n_funcs // 2 else f"step_{word(r)}_{k}_{f}"
        lines.append(f"def {name}(payload, options=None):")
        for j in range(body_lines):
            lines.append(f"    stage_{j} = payload.get('{word(r)}_{j}', {r.next(900)})  # {word(r)} {word(r)} stage")
        if name == target:
            lines.insert(len(lines) - 3, f"    ledger_total_{k} = sum(row['amount'] for row in payload['rows'])")
            needles.append(f"ledger_total_{k} = sum(row['amount'] for row in payload['rows'])")
        lines += [f"    return stage_{body_lines - 1}", ""]
        needles.append(f"def {name}(payload, options=None):")
    numbered = [f"{i + 1:>6}\t{l}" for i, l in enumerate(lines)]
    task = f"Why does {target} give the wrong ledger total?"
    return {"text": "\n".join(numbered) + "\n", "task": task, "needles": needles, "tool": "Read"}


# ---- document ----

def _document(k: int, scale: int, units: int = 0) -> dict:
    r = Rng(300 + k)
    n_sections = units or (16 + k if scale >= 10 else 4)
    paras = 12 if scale >= 10 else 3
    out = [f"# Operations handbook {k}", ""]
    target = n_sections // 2
    heading_needle = fact_needle = ""
    for s in range(n_sections):
        title = f"Section {s}: {word(r)} {word(r)} procedure"
        if s == target:
            title = f"Section {s}: rotating the zebrakey{k} credential"
            heading_needle = f"## {title}"
        out += [f"## {title}", ""]
        for p in range(paras):
            sentence = " ".join(word(r) for _ in range(26)) + "."
            out += [f"{sentence} {' '.join(word(r) for _ in range(20))}.", ""]
        if s == target:
            fact_needle = f"Rotate zebrakey{k} every {30 + k} days and page the secrets team at extension {4400 + k}."
            out += [fact_needle, ""]
    task = f"How often do we rotate the zebrakey{k} credential and who gets paged?"
    return {"text": "\n".join(out), "task": task, "needles": [heading_needle, fact_needle], "tool": "Read"}


# ---- table (CSV for k < 6, a JSON record array for k >= 6) ----

def _table(k: int, scale: int, units: int = 0) -> dict:
    r = Rng(400 + k)
    rows = units or (1500 + 200 * k if scale >= 10 else 30)
    special = sorted({rows // 5, rows // 2 + k, rows - 7})
    token = f"cust{40000 + k}"
    needles = [token]
    if k < 6:
        lines = ["order_id,customer,sku,qty,amount,status"]
        for i in range(rows):
            cust = token if i in special else f"cust{10000 + r.next(9000)}"
            amount = f"{r.next(90000) / 100:.2f}"
            if i in special:
                amount = f"{7000 + i}.50"
                needles.append(f"{7000 + i}.50")
            lines.append(f"ord{100000 + i},{cust},sku{r.next(400)},{1 + r.next(9)},{amount},{r.pick(['shipped', 'late', 'open'])}")
        text = "\n".join(lines) + "\n"
        task = f"Which orders did {token} place and what did they cost?"
    else:
        recs = []
        for i in range(rows):
            cust = token if i in special else f"cust{10000 + r.next(9000)}"
            rec = {"id": 100000 + i, "customer": cust, "sku": f"sku{r.next(400)}", "qty": 1 + r.next(9),
                   "amount": r.next(90000) / 100, "status": r.pick(["shipped", "late", "open"]),
                   "notes": f"{word(r)} {word(r)}"}
            if i in special:
                rec["amount"] = float(f"{7000 + i}.5")
                needles.append(f"{7000 + i}.5")
            recs.append(rec)
        text = json.dumps(recs, indent=2)
        task = f"Which orders did {token} place and what did they cost?"
    return {"text": text, "task": task, "needles": needles, "tool": "Bash"}


_MAKERS = {"diff": _diff, "code": _code, "document": _document, "table": _table}


def items() -> list:
    """The 48 over-budget items: `{id, type, text, task, needles, tool}`."""
    out = []
    for t in TYPES:
        for k in range(PER_TYPE):
            it = _MAKERS[t](k, 10)
            out.append({"id": f"{t}-{k:02d}", "type": t, **it})
    return out


def under_budget() -> list:
    """A small twin of every item (well under its budget): no lossy pass may touch it."""
    out = []
    for t in TYPES:
        for k in range(PER_TYPE):
            it = _MAKERS[t](k, 1)
            out.append({"id": f"{t}-{k:02d}-small", "type": t, **it})
    return out


def sized(kind: str, nbytes: int, k: int = 0) -> dict:
    """An item of `kind` ("diff", "code", "document", "table", or "json" for a JSON record array) of at least
    `nbytes` bytes: the generator's size knob raised until the text is long enough (the same item every run)."""
    maker, kk = (_table, 6 + k % 6) if kind == "json" else (_MAKERS[kind], k)
    units = 8
    while True:
        it = maker(kk, 10, units)
        if len(it["text"].encode()) >= nbytes:
            return it
        units = units * 5 // 4 + 1


def request(item: dict, family: str = "anthropic") -> dict:
    """The tool loop that produced the item: the user's question, a tool call, the tool's result."""
    call = {"command": "run"} if item["tool"] == "Bash" else {"file_path": "/work/file"}
    if family == "anthropic":
        return {"model": "claude-sonnet-4-5", "max_tokens": 256, "messages": [
            {"role": "user", "content": item["task"]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": item["tool"], "input": call}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": item["text"]}]}]}
    return {"model": "gpt-4o", "messages": [
        {"role": "user", "content": item["task"]},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": item["tool"], "arguments": json.dumps(call)}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": item["text"]}]}
