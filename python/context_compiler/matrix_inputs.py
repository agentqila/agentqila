"""SYNTHETIC, seeded input generators per content type for the compression matrix (plan 2026-11-05, slices M1 and M3).

Each content type of `quality_goldens/matrix-spec.json` has two functions here: `units(type_id, rng, chars)` makes filler
units (a record, a log line, a function, a hunk, a paragraph ...) until the rendered text is about `chars` long, and
`assemble(type_id, units, rng)` renders them as the tool output the type stands for. The task generator (`matrix_tasks`)
inserts its own units (the needle, distractors) into the list before assembling, so the needed text sits at a known
place. No network, no standard-library random: the same seed gives the same bytes on every machine.
"""
from __future__ import annotations

import json
from typing import Optional

from context_compiler.quality_goldens import _Rng

CHARS_PER_TOKEN = 4
SIZE_TAGS = {"1k": 1000, "4k": 4000, "16k": 16000}

NAMES = ("cache", "router", "queue", "billing", "session", "export", "index", "limits", "auth", "ledger", "mailer",
         "sched", "audit", "upload", "search", "metrics")
VERBS = ("load", "parse", "flush", "retry", "merge", "check", "build", "split", "emit", "sync", "scan", "apply")
NOUNS = ("record", "batch", "token", "window", "shard", "entry", "frame", "route", "job", "page")
WORDS = ("amber", "birch", "cedar", "delta", "ember", "fjord", "garnet", "harbor", "iris", "juniper", "kestrel", "lumen")
LEVELS = ("INFO", "INFO", "INFO", "DEBUG", "WARN", "ERROR")
STATUSES = ("ok", "ok", "degraded", "failed", "pending", "refunded")
TEAMS = ("finance", "support", "platform", "logistics", "security", "research", "design", "legal", "sales", "payroll")
ARTEFACTS = ("budget", "roster", "backlog", "inventory", "forecast", "contract", "invoice", "schedule", "audit", "report")
PLACES = ("shared folder", "team wiki", "ticket queue", "weekly digest", "planning board", "archive", "dashboard", "handbook")
WHENS = ("every Monday", "each quarter", "twice a month", "before launch", "after each release", "at month end")
ADVERBS = ("really", "very", "just", "basically", "actually", "quite", "simply", "essentially")
OPENERS = ("Please note that", "Basically,", "As a matter of fact,", "It is important to note that", "Needless to say,")


def hexid(rng: _Rng, n: int = 8) -> str:
    return "".join("0123456789abcdef"[rng.below(16)] for _ in range(n))


def ident(rng: _Rng) -> str:
    return f"{rng.pick(NAMES)}_{rng.pick(VERBS)}_{rng.pick(NOUNS)}"


def word_code(rng: _Rng) -> str:
    return f"{rng.pick(WORDS)}-{rng.below(90000) + 10000}"


# --------------------------------------------------------------------------- units

def record(rng: _Rng) -> dict:
    """A JSON record. Every key is present in every record (a uniform array, the TOON target)."""
    return {"id": hexid(rng, 12), "service": rng.pick(NAMES), "status": rng.pick(STATUSES), "latency_ms": rng.below(900) + 5,
            "amount": rng.below(990) + 10, "owner": rng.pick(WORDS), "code": word_code(rng), "region": rng.pick(("eu", "us", "ap"))}


def log_line(rng: _Rng, ts: int) -> str:
    return (f"2026-10-{ts // 86400 % 28 + 1:02d}T{ts // 3600 % 24:02d}:{ts // 60 % 60:02d}:{ts % 60:02d}Z "
            f"{rng.pick(LEVELS):<5} {rng.pick(NAMES)}[{rng.below(30000) + 100}] - {ident(rng)} took {rng.below(900) + 5}ms id={hexid(rng, 10)}")


def repeat_burst(rng: _Rng, ts: int) -> str:
    """4 to 9 consecutive near-equal lines (a health-check loop, a retry loop, a run of successful requests): only the
    timestamp and a counter or path change. Half of the bursts are successful access-log lines, the shape the log
    collapser targets; the rest are heartbeats and retries it does not."""
    n, svc = rng.below(6) + 4, rng.pick(NAMES)
    kind = rng.below(2)
    msg = rng.pick(("heartbeat ok", "retrying connection to upstream", "waiting for lock", "cache refresh skipped", "poll returned no work"))
    out = []
    for i in range(n):
        t = ts + i
        stamp = f"2026-10-{t // 86400 % 28 + 1:02d}T{t // 3600 % 24:02d}:{t // 60 % 60:02d}:{t % 60:02d}Z"
        if kind == 0:
            out.append(f'{stamp} INFO  gateway[4121] - "GET /api/{svc}/{rng.below(900) + 10} HTTP/1.1" 200 {rng.below(90) + 3}ms')
        else:
            out.append(f"{stamp} INFO  {svc}[4121] - {msg} attempt={i + 1}")
    return chr(10).join(out)


def trace(rng: _Rng) -> str:
    """A Python traceback of 5 to 9 frames ending in an exception line."""
    frames = []
    for _ in range(rng.below(5) + 5):
        f = f"src/{rng.pick(NAMES)}/{rng.pick(NOUNS)}.py"
        frames.append(f'  File "/srv/app/{f}", line {rng.below(400) + 1}, in {ident(rng)}\n    {ident(rng)}({rng.pick(NOUNS)}, {rng.below(90) + 1})')
    exc = rng.pick(("KeyError", "ValueError", "TimeoutError", "RuntimeError"))
    return ("Traceback (most recent call last):\n" + "\n".join(frames)
            + f"\n{exc}: {ident(rng)} failed for request {hexid(rng, 12)}")


def function(rng: _Rng) -> str:
    """A small Python function: a docstring-free body of 4 to 9 lines."""
    a, b = ident(rng), rng.pick(NAMES)
    body = [f"    limit = self._{b}.get(\"{rng.pick(NOUNS)}\", {rng.below(900) + 10})",
            f"    if value > limit: raise ValueError(\"{a} out of range\")",
            f"    logger.debug(\"{a} took %d ms\", elapsed_ms)  # ref {hexid(rng, 6)}",
            f"    items = [x for x in self.{b} if x.{rng.pick(NOUNS)} != {rng.below(90) + 1}]",
            f"    total = sum(x.size for x in items) + {rng.below(90)}",
            f"    return total * {rng.below(8) + 2}"]
    n = rng.below(3) + 4
    return f"def {a}(self, value):\n" + "\n".join(body[:n - 1] + [body[-1]]) + "\n"


def grep_line(rng: _Rng) -> str:
    code = (f"    {ident(rng)}({rng.pick(NOUNS)}, {rng.below(900) + 10})", f"def {ident(rng)}(self, {rng.pick(NOUNS)}):",
            f"    # {ident(rng)}: see ticket {rng.pick(NAMES).upper()}-{rng.below(900) + 10}", f"{rng.pick(NAMES).upper()}_LIMIT = {rng.below(900) + 10}")
    return f"src/{rng.pick(NAMES)}/{rng.pick(NOUNS)}.py:{rng.below(400) + 1}:{rng.pick(code)}"


def file_diff(rng: _Rng) -> str:
    """The diff of one file: git header, index line, one or two hunks of small edits."""
    path = f"src/{rng.pick(NAMES)}/{rng.pick(NOUNS)}.py"
    out = [f"diff --git a/{path} b/{path}", f"index {hexid(rng, 7)}..{hexid(rng, 7)} 100644", f"--- a/{path}", f"+++ b/{path}"]
    for _ in range(rng.below(2) + 1):
        start = rng.below(300) + 1
        out.append(f"@@ -{start},6 +{start},7 @@ def {ident(rng)}(self):")
        out += [f"     {ident(rng)}({rng.below(90)})", f"     {ident(rng)}({rng.below(90)})",
                f"-    {rng.pick(NAMES).upper()}_LIMIT = {rng.below(90) + 10}",
                f"+    {rng.pick(NAMES).upper()}_LIMIT = {rng.below(90) + 100}",
                f"+    {ident(rng)}({rng.pick(NOUNS)})", f"     {ident(rng)}({rng.below(90)})", f"     return {rng.below(90)}"]
    return "\n".join(out)


def table_row(rng: _Rng) -> str:
    return f"{hexid(rng, 8)},{rng.pick(NAMES)},{rng.pick(STATUSES)},{rng.below(990) + 10},{rng.pick(WORDS)},{rng.pick(('eu', 'us', 'ap'))}"


TABLE_HEADER = "id,service,status,amount,owner,region"


def sentence(rng: _Rng, filler: bool = False) -> str:
    team, art, art2 = rng.pick(TEAMS), rng.pick(ARTEFACTS), rng.pick(ARTEFACTS)
    verb = rng.pick(("reviews", "updates", "files", "checks", "archives", "approves"))
    s = f"The {team} team {rng.pick(ADVERBS) + ' ' if filler else ''}{verb} the {art} {rng.pick(WHENS)} and stores the {art2} in the {rng.pick(PLACES)}."
    return f"{rng.pick(OPENERS)} {s[0].lower()}{s[1:]}" if filler and rng.below(2) == 0 else s


def paragraph(rng: _Rng, filler: bool = False) -> str:
    return " ".join(sentence(rng, filler) for _ in range(rng.below(3) + 3))


def html_block(rng: _Rng) -> str:
    """One <article> with a heading, paragraph, a link and sometimes a small table; attributes and classes carry no answer."""
    n = rng.below(900) + 100
    rows = "".join(f"<tr><td>{rng.pick(NAMES)}</td><td>{rng.below(900) + 10}</td></tr>" for _ in range(rng.below(3)))
    tbl = f'<table class="grid"><tr><th>service</th><th>count</th></tr>{rows}</table>' if rows else ""
    return (f'<article class="card c{n}" id="a{n}"><h2 class="title">{rng.pick(TEAMS).title()} {rng.pick(ARTEFACTS)}</h2>'
            f'<p class="body">{paragraph(rng)}</p><a class="more" href="/docs/{rng.pick(NAMES)}/{rng.pick(NOUNS)}" '
            f'data-track="{hexid(rng, 8)}">Read more</a>{tbl}</article>')


UNIT_SIZE = {"J1": lambda u: len(json.dumps(u, indent=2)) + 2, "J2": lambda u: len(json.dumps(u, separators=(",", ":"))) + 1}


def _size(type_id: str, u) -> int:
    return UNIT_SIZE[type_id](u) if type_id in UNIT_SIZE else len(u) + 1


def units(type_id: str, rng: _Rng, chars: int) -> list:
    """Filler units for `type_id` totalling about `chars` characters."""
    out, size, ts = [], 0, rng.below(80000)
    while size < chars:
        if type_id in ("J1", "J2"):
            u = record(rng)
        elif type_id == "L1":
            u = repeat_burst(rng, ts) if rng.below(2) == 0 else log_line(rng, ts)
        elif type_id == "L2":
            u = log_line(rng, ts)
        elif type_id == "T1":
            u = trace(rng)
        elif type_id == "C1":
            u = function(rng)
        elif type_id == "G1":
            u = grep_line(rng)
        elif type_id == "D1":
            u = file_diff(rng)
        elif type_id == "B1":
            u = table_row(rng)
        elif type_id == "H1":
            u = html_block(rng)
        elif type_id in ("P1", "P2"):
            u = paragraph(rng, filler=type_id == "P2")
        else:
            raise KeyError(f"no generator for content type {type_id}")
        out.append(u)
        size += _size(type_id, u)
        ts += rng.below(40) + 1
    return out


def assemble(type_id: str, us: list, rng: Optional[_Rng] = None) -> str:
    """Render units as the tool output of the content type."""
    if type_id == "J1":
        return json.dumps({"meta": {"source": "inventory-api", "count": len(us), "page": 1}, "results": us, "next": None}, indent=2)
    if type_id == "J2":
        return json.dumps(us, separators=(",", ":"))
    if type_id in ("L1", "L2", "G1"):
        return "\n".join(us)
    if type_id == "T1":
        return "\n\n".join(us)
    if type_id == "C1":
        lines = "\n".join(us).split("\n")
        return "\n".join(f"{i + 1:>6}\t{ln}" for i, ln in enumerate(lines))
    if type_id == "D1":
        return "\n".join(us)
    if type_id == "B1":
        return "\n".join([TABLE_HEADER] + list(us))
    if type_id == "H1":
        return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Status board</title>'
                '<style>body{font-family:sans-serif}.card{margin:8px}</style><script>window.__cfg={"v":1};</script></head>'
                '<body><nav class="top"><a href="/">Home</a><a href="/docs">Docs</a></nav><main>' + "".join(us)
                + '</main><footer class="foot">Generated report</footer></body></html>')
    if type_id in ("P1", "P2"):
        return "\n\n".join(us)
    raise KeyError(f"no generator for content type {type_id}")


def generate(type_id: str, size_tag: str, seed: int) -> str:
    """A needle-free input of the type at about `SIZE_TAGS[size_tag]` tokens."""
    rng = _Rng(seed * 7919 + sum(map(ord, type_id)) * 104729 + SIZE_TAGS[size_tag])
    for _ in range(4):
        rng.next()
    return assemble(type_id, units(type_id, rng, SIZE_TAGS[size_tag] * CHARS_PER_TOKEN), rng)


# --------------------------------------------------------------------------- sessions

TOOL_OF = {"J1": "Read", "J2": "Bash", "H1": "WebFetch", "L1": "Bash", "L2": "Bash", "T1": "Bash", "C1": "Read", "G1": "Grep",
           "D1": "Bash", "B1": "Read", "P1": "Read", "P2": "Read"}
SYSTEM = ("You answer questions about the output of tools you ran. Reply with the answer on the first line and nothing before it. "
          "You cannot run tools again.")


def tool_input(type_id: str, rng: _Rng) -> dict:
    tool = TOOL_OF[type_id]
    if tool == "Read":
        return {"file_path": f"src/{rng.pick(NAMES)}/{rng.pick(NOUNS)}.{'json' if type_id[0] == 'J' else 'py'}"}
    if tool == "Grep":
        return {"pattern": rng.pick(VERBS), "path": f"src/{rng.pick(NAMES)}"}
    if tool == "WebFetch":
        return {"url": f"https://status.example.test/{rng.pick(NAMES)}"}
    return {"command": f"tail -n 400 /var/log/{rng.pick(NAMES)}.log"}


def history_results(rng: _Rng, rounds: int, chars_each: int) -> list:
    """`rounds` filler tool results, each at least 2.1 KB so a stale cut could act on it: [(tool, input, text, type)]."""
    out = []
    for _ in range(rounds):
        t = rng.pick(("C1", "L2", "G1", "T1", "J1", "D1"))
        out.append((TOOL_OF[t], tool_input(t, rng), assemble(t, units(t, rng, max(2200, chars_each)), rng), t))
    return out


def session_messages(results: list, question: str) -> list:
    """Messages of a session: one assistant tool_use / user tool_result round per result, then an assistant turn and the
    final question. `results` entries are (tool, input, text, ...)."""
    msgs = [{"role": "user", "content": "Please run the tools you need and tell me what they show."}]
    for i, r in enumerate(results):
        rid = f"toolu_{i:03d}"
        msgs.append({"role": "assistant", "content": [{"type": "text", "text": "I'll run it."}, {"type": "tool_use", "id": rid, "name": r[0], "input": r[1]}]})
        msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": rid, "content": r[2]}]})
    msgs.append({"role": "assistant", "content": [{"type": "text", "text": "I have the output."}]})
    msgs.append({"role": "user", "content": question})
    return msgs
