"""Generate the restart corpus for the provider-cache recovery measure (C3 R3 cache recovery, Task 11; CR20).

60 Claude-Code-shaped conversations (system prompt with skills and CLAUDE.md, tools, `cache_control` on the system
block and on the last message, tool_use / tool_result loops, subagents). Each conversation is a list of full request
bodies (the Messages API is stateless: every request resends the whole history), a restart point `restart_after`
(>= 3 requests are sent before the restart) and exactly one request after it.

Composition (the categories the measure reports):
- `long` (20): the adaptive level changes between items' first sight and the restart. Model claude-sonnet-4-5 (a
  200k window; the proxy's level is size // 4 against it): all cross 0.4 and
  0.7 (O0 -> O1 -> O2: the compiler changes bytes from O2 up), with parallel tool calls and a subagent (Task) result on the way.
- `tool_output` (10): a tool output over 6,000 tokens (query-focused selection) followed by new user turns, so the
  task changes after the output was first compiled.
- `pii` (10): names, e-mails, phones, card and account numbers in user turns and tool output (the vault tokenizes
  them with a fixed key); these also cross 0.4 and 0.7.
- `pair` (8): 4 pairs sharing a first message (and so the proxy's derived conversation key); these also cross 0.4 and 0.7.
- `subagent` (4): a subagent's own conversation (its system prompt, a tool subset, the parent's task as first turn).
- `control` (8): short, no level change.

Seeded and standard library only. The corpus is not committed (tens of MB); the SHA-256 of its canonical JSON is
(`python/tests/data/restart_corpus.sha256`).

Usage:
    python scripts/gen_restart_corpus.py              # prints the summary and the SHA-256
    python scripts/gen_restart_corpus.py --check      # exit 1 when the SHA-256 differs from the pinned one
    python scripts/gen_restart_corpus.py --write-sha  # pins the current SHA-256
"""
from __future__ import annotations

import hashlib
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHA_FILE = ROOT / "python" / "tests" / "data" / "restart_corpus.sha256"
SEED = 20261023
MODEL = "claude-sonnet-4-5"
WINDOW = 200_000
KB = 1024

WORDS = (
    "request response handler cache prefix token session module config runtime worker queue thread lock buffer "
    "stream parser schema migration database index query table column record batch commit rollback retry timeout "
    "deadline latency throughput metric counter gauge histogram trace span event log level warning error failure "
    "network socket connection pool client server proxy upstream gateway route endpoint header payload body "
    "authentication authorization token secret key credential permission role policy rule engine guard budget "
    "workspace project catalog namespace scope identity principal tenant organisation member admin owner viewer "
    "compiler pipeline stage pass optimizer frontend backend middle lowering emission digest checksum signature "
    "file directory path snapshot journal record header footer offset length magic version revision compat "
    "test fixture assertion mock fake stub harness corpus sample seed golden regression benchmark profile "
    "dashboard panel chart widget layout theme component state store action reducer selector effect hook "
    "deploy release build artifact package bundle image container cluster node replica shard partition leader "
    "user customer order invoice payment refund shipment address region currency price discount coupon cart"
).split()

TOPICS = {
    "auth": "authentication login password token session expiry refresh oauth redirect callback cookie".split(),
    "database": "database migration schema index query postgres transaction deadlock vacuum replica".split(),
    "cache": "cache eviction ttl prefix hit miss warm cold invalidation checkpoint restore".split(),
    "network": "network socket timeout retry backoff connection proxy upstream tls handshake latency".split(),
    "ui": "dashboard panel chart layout theme render component button modal tooltip accessibility".split(),
    "billing": "invoice payment refund currency price discount coupon subscription charge receipt".split(),
    "build": "build compile linker artifact wheel bundle release version toolchain cargo maturin".split(),
    "tests": "test fixture assertion flaky timeout regression coverage harness mock snapshot".split(),
}

TASKS = {
    "auth": "Why do users get logged out after the token refresh? Find the session expiry bug in the auth flow.",
    "database": "The migration deadlocks on the replica: look at the schema change and the transaction order.",
    "cache": "Cache hits dropped after the restart; check the checkpoint restore and the eviction path.",
    "network": "Requests to the upstream time out under load; look at the retry backoff and connection pool.",
    "ui": "The dashboard panel renders the chart twice; find the component that re-renders on theme change.",
    "billing": "Refunds are charged in the wrong currency; trace the invoice and payment conversion.",
    "build": "The release build fails at the linker step; check the toolchain version and the wheel bundle.",
    "tests": "The regression suite is flaky on CI; find the fixture that leaks state between tests.",
}

FIRST_NAMES = "Alice Bruno Chen Divya Emeka Fatima Gustavo Hana Ivan Julia Kofi Lena Mateo Nadia Omar Priya".split()
LAST_NAMES = "Okafor Lindqvist Tanaka Moreau Haddad Kowalski Fernandes Novak Mensah Rossi Iyer Schmidt".split()


class Gen:
    def __init__(self, rng: random.Random):
        self.rng = rng
        self.n_ids = 0

    # ── text ──
    def sentence(self, topic=None, filler=False):
        r = self.rng
        n = r.randint(8, 18)
        pool = WORDS + (TOPICS[topic] * 4 if topic else [])
        words = [r.choice(pool) for _ in range(n)]
        # A filler opener: the compiler only changes what it gains tokens on (db07a09eb: no gain is the exact input
        # bytes), and dropping filler is a gain from O2 up and none below, so the level an item is first met at
        # decides its bytes and a restart without the checkpoint really changes them.
        opener = r.choice(("In order to ",) if filler else
                          ("", "", "In order to ", "Please note that ", "It is important to note that "))
        head = opener + words[0] if opener else words[0].capitalize()
        return head + " " + " ".join(words[1:]) + r.choice(".....?")

    def prose(self, n_bytes, topic=None):
        out, size = [], 0
        while size < n_bytes:
            para = " ".join(self.sentence(topic) for _ in range(self.rng.randint(3, 7)))
            out.append(para)
            size += len(para) + 2
        return "\n\n".join(out)

    def code(self, n_bytes):
        r = self.rng
        lines, size, i = [], 0, 0
        while size < n_bytes:
            name = f"{r.choice(WORDS)}_{r.choice(WORDS)}"
            args = ", ".join(r.sample(WORDS, r.randint(1, 3)))
            block = [f"def {name}({args}):", f'    """{self.sentence()}"""']
            for _ in range(r.randint(3, 9)):
                a, b = r.sample(WORDS, 2)
                block.append(f"    {a} = {b}.get({r.randint(0, 99)}) or {r.choice(WORDS)}({a!r})" if r.random() < .5
                             else f"    if {a} is None:\n        raise ValueError('{a} missing for {b}')")
            block.append(f"    return {r.choice(WORDS)}\n")
            for ln in "\n".join(block).split("\n"):
                i += 1
                lines.append(f"{i:6d}\t{ln}")
                size += len(lines[-1]) + 1
        return "\n".join(lines)

    def log(self, n_bytes, topic=None):
        r = self.rng
        lines, size = [], 0
        while size < n_bytes:
            ts = f"2026-10-{r.randint(1, 22):02d}T{r.randint(0, 23):02d}:{r.randint(0, 59):02d}:{r.randint(0, 59):02d}Z"
            lvl = r.choice(["INFO", "INFO", "INFO", "DEBUG", "WARN", "ERROR"])
            line = f"{ts} {lvl} {r.choice(WORDS)}.{r.choice(WORDS)}: {self.sentence(topic)}"
            lines.append(line)
            size += len(line) + 1
        return "\n".join(lines)

    def grep(self, n_bytes):
        r = self.rng
        lines, size = [], 0
        while size < n_bytes:
            line = f"src/{r.choice(WORDS)}/{r.choice(WORDS)}.py:{r.randint(1, 900)}:    {self.sentence()}"
            lines.append(line)
            size += len(line) + 1
        return "\n".join(lines)

    def json_rows(self, n_bytes):
        r = self.rng
        rows, size = [], 0
        while size < n_bytes:
            row = {"id": len(rows) + 1, "name": f"{r.choice(WORDS)}-{r.randint(1, 999)}",
                   "status": r.choice(["ok", "late", "failed", "pending"]), "count": r.randint(0, 5000),
                   "owner": f"team-{r.choice(WORDS)}"}
            rows.append(row)
            size += len(json.dumps(row)) + 4
        return json.dumps(rows, indent=2)

    def person(self):
        r = self.rng
        first, last = r.choice(FIRST_NAMES), r.choice(LAST_NAMES)
        return {"name": f"{first} {last}", "email": f"{first.lower()}.{last.lower()}@example{r.randint(1, 9)}.com",
                "phone": f"+1 415 555 {r.randint(1000, 9999)}", "card": r.choice(
                    ["4111 1111 1111 1111", "5555 5555 5555 4444", "4012 8888 8888 1881"]),
                "ssn": f"{r.randint(100, 899)}-{r.randint(10, 99)}-{r.randint(1000, 9999)}"}

    def pii_text(self, n_bytes):
        out, size = [], 0
        while size < n_bytes:
            p = self.person()
            line = (f"Customer {p['name']} <{p['email']}> called from {p['phone']} about order "
                    f"{self.rng.randint(10000, 99999)}; card on file {p['card']}, SSN {p['ssn']}. {self.sentence()}")
            out.append(line)
            size += len(line) + 1
        return "\n".join(out)

    def tool_id(self):
        self.n_ids += 1
        return "toolu_01" + "".join(self.rng.choice("ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz0123456789")
                                    for _ in range(22))

    # ── Claude Code shapes ──
    def system(self, ttl):
        cc = {"type": "ephemeral", **({"ttl": "1h"} if ttl == "1h" else {})}
        skills = "\n".join(f"- {self.rng.choice(WORDS)}-{self.rng.choice(WORDS)}: {self.sentence()}" for _ in range(12))
        main = ("You are an interactive CLI tool that helps users with software engineering tasks. "
                + self.prose(10 * KB) + "\n\nThe following skills are available:\n" + skills
                + "\n\n# claudeMd\nContents of CLAUDE.md (project instructions):\n" + self.prose(14 * KB)
                + f"\n\n<env>\nWorking directory: /home/dev/{self.rng.choice(WORDS)}\nPlatform: linux\n"
                  f"Today's date: 2026-10-{self.rng.randint(1, 22):02d}\n</env>")
        return [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."},
                {"type": "text", "text": main, "cache_control": cc}]

    def subagent_system(self, ttl):
        cc = {"type": "ephemeral", **({"ttl": "1h"} if ttl == "1h" else {})}
        return [{"type": "text", "text": "You are an agent for Claude Code, Anthropic's official CLI for Claude. "
                 "Given the user's message, use the tools available to complete the task. " + self.prose(4 * KB)
                 + "\n\n# claudeMd\n" + self.prose(6 * KB), "cache_control": cc}]

    def tools(self, names=("Bash", "Read", "Edit", "Write", "Grep", "Glob", "Task", "TodoWrite", "WebFetch")):
        out = []
        for n in names:
            props = {p: {"type": "string", "description": self.sentence()}
                     for p in self.rng.sample(["command", "file_path", "pattern", "path", "prompt", "content",
                                               "old_string", "new_string", "url", "description"], 3)}
            out.append({"name": n, "description": self.prose(self.rng.randint(2, 4) * KB),
                        "input_schema": {"type": "object", "properties": props, "required": list(props)[:1],
                                         "additionalProperties": False}})
        return out

    def first_user(self, task):
        """The first turn; unique per conversation (the proxy derives the conversation key from it: only the
        `pair` category shares one, by reusing the same first turn)."""
        r = self.rng
        where = f"/home/dev/{r.choice(WORDS)}-{r.choice(WORDS)}-{r.randint(1, 9999)}"
        return {"role": "user", "content": [
            {"type": "text", "text": "<system-reminder>\nAs you answer the user's questions, you can use the "
                                     "following context:\n# currentDate\nToday's date is 2026-10-23.\n"
                                     "</system-reminder>"},
            {"type": "text", "text": f"{task} I'm working in {where}. {self.sentence(filler=True)}"}]}

    def tool_output(self, kind, n_bytes, topic=None):
        if kind == "code":
            return "Read", {"file_path": f"/home/dev/src/{self.rng.choice(WORDS)}.py"}, self.code(n_bytes)
        if kind == "log":
            return "Bash", {"command": f"journalctl -u {self.rng.choice(WORDS)} --since today",
                            "description": "Read the service log"}, self.log(n_bytes, topic)
        if kind == "grep":
            return "Grep", {"pattern": self.rng.choice(WORDS), "path": "src"}, self.grep(n_bytes)
        if kind == "json":
            return "Bash", {"command": f"cat data/{self.rng.choice(WORDS)}.json"}, self.json_rows(n_bytes)
        if kind == "pii":
            return "Bash", {"command": "psql -c 'select * from support_calls limit 200'"}, self.pii_text(n_bytes)
        if kind == "task":
            return "Task", {"description": f"Investigate {self.rng.choice(WORDS)}", "prompt": self.sentence(),
                            "subagent_type": "general-purpose"}, self.prose(n_bytes, topic)
        return "Read", {"file_path": f"/home/dev/docs/{self.rng.choice(WORDS)}.md"}, self.prose(n_bytes, topic)

    def tool_step(self, calls):
        """One assistant message with parallel tool calls and the user message with their results.
        `calls`: [(kind, n_bytes, topic)]."""
        asst = [{"type": "text", "text": self.sentence(filler=True)}]  # filler: the level this is first met at decides its bytes
        results = []
        for kind, n, topic in calls:
            name, inp, out = self.tool_output(kind, n, topic)
            tid = self.tool_id()
            asst.append({"type": "tool_use", "id": tid, "name": name, "input": inp})
            results.append({"type": "tool_result", "tool_use_id": tid, "content": out})
        return [{"role": "assistant", "content": asst}, {"role": "user", "content": results}]

    def user_turn(self, text):
        return [{"role": "assistant", "content": [{"type": "text", "text": self.prose(600)}]},
                {"role": "user", "content": [{"type": "text", "text": text}]}]


def _payload(system, tools, messages, ttl, stream=False):
    msgs = json.loads(json.dumps(messages))
    cc = {"type": "ephemeral", **({"ttl": "1h"} if ttl == "1h" else {})}
    msgs[-1]["content"][-1]["cache_control"] = cc
    body = {"model": MODEL, "max_tokens": 32000, "system": system, "tools": tools, "messages": msgs}
    if stream:
        body["stream"] = True
    return body


def body_bytes(payload) -> bytes:
    """The request body as the harness sends it."""
    return json.dumps(payload, ensure_ascii=False).encode()


def band(payload) -> str:
    """The proxy's adaptive level for this request: size // 4 against the model's 200k window."""
    p = (len(body_bytes(payload)) // 4) / WINDOW
    return "O0" if p < 0.4 else ("O1" if p < 0.7 else "O2")


def _size(messages) -> int:
    return len(json.dumps(messages, ensure_ascii=False))


def _grow(g: Gen, messages, target, kinds, topic=None, max_calls=8, max_one=20 * KB):
    """One parallel tool step that brings the messages' JSON size to about `target` bytes."""
    need = max(target - _size(messages), 2 * KB)
    n = min(max_calls, max(1, -(-need // max_one)))
    per = need // n
    calls = [(g.rng.choice(kinds), max(KB, int(per * 0.92)), topic) for _ in range(n)]
    return messages + g.tool_step(calls)


def _conversation(cid, category, system, tools, steps, restart_after, ttl):
    """`steps`: the message list of each request (the requests resend history: each extends the previous)."""
    assert len(steps) == restart_after + 1 and restart_after >= 3
    for a, b in zip(steps, steps[1:]):
        assert b[:len(a)] == a, "a request must resend the previous one's history"
    stream = category in ("long", "subagent")
    return {"id": cid, "category": category, "restart_after": restart_after,
            "requests": [_payload(system, tools, m, ttl, stream=stream and i % 2 == 1) for i, m in enumerate(steps)]}


def _growing(g, system, tools, first, r, targets, kinds, topic=None):
    """r + 1 requests; request i's body is about targets[i] bytes (request 0: the first message only)."""
    base = len(body_bytes({"model": MODEL, "max_tokens": 32000, "system": system, "tools": tools, "messages": []}))
    steps = [[first]]
    for t in targets[1:]:
        steps.append(_grow(g, steps[-1], t - base, kinds, topic))
    assert len(steps) == r + 1
    return steps


def generate(seed: int = SEED) -> list:
    rng = random.Random(seed)
    g = Gen(rng)
    out = []
    topics = list(TASKS)

    # long (20): the adaptive level changes between an item's first sight and the restart
    for i in range(20):
        ttl = "1h" if i % 2 == 0 else "5m"
        system, tools = g.system(ttl), g.tools()
        topic = topics[i % len(topics)]
        r = 3 + i % 3
        both = True  # O1 no longer changes bytes (prose gains start at O2, db07a09eb), so every long one ends at O2
        post = rng.randint(600, 680) * KB if both else rng.randint(380, 520) * KB
        first_req = len(body_bytes(_payload(system, tools, [g.first_user(TASKS[topic])], ttl)))
        targets = [first_req] + [first_req + (post - first_req) * (k + 1) // r for k in range(r)]
        kinds = ["code", "log", "grep", "json", "doc", "code", "task"]
        steps = _growing(g, system, tools, g.first_user(TASKS[topic]), r, targets, kinds, topic)
        conv = _conversation(f"long-{i + 1:02d}", "long", system, tools, steps, r, ttl)
        bands = [band(p) for p in conv["requests"]]
        assert bands[0] == "O0" and bands[-1] == ("O2" if both else "O1"), (conv["id"], bands)
        if both:
            assert "O1" in bands[1:-1], (conv["id"], bands)
        out.append(conv)

    # tool_output (10): a tool output over 6,000 tokens, then new user turns (the task changes)
    for i in range(10):
        ttl = "5m" if i % 3 else "1h"
        system, tools = g.system(ttl), g.tools()
        t1, t2, t3 = rng.sample(topics, 3)
        r = 4 + i % 2
        kind = ["doc", "log"][i % 2]
        msgs = [g.first_user(TASKS[t1])]
        steps = [msgs]
        msgs = msgs + g.tool_step([(kind, rng.randint(40, 70) * KB, t1)])  # > 6,000 tokens of non-code tool output
        steps.append(msgs)
        msgs = msgs + g.user_turn(TASKS[t2])  # the task changes
        steps.append(msgs)
        msgs = msgs + g.tool_step([("grep", 3 * KB, t2)])
        steps.append(msgs)
        if r == 5:
            msgs = msgs + g.user_turn("Now also check: " + TASKS[t3])
            steps.append(msgs)
        steps.append(msgs + g.user_turn("One more thing. " + TASKS[rng.choice(topics)]))
        out.append(_conversation(f"tool-{i + 1:02d}", "tool_output", system, tools, steps, r, ttl))

    # pii (10): PII under the vault, crossing 0.4
    for i in range(10):
        ttl = "5m" if i % 2 else "1h"
        system, tools = g.system(ttl), g.tools()
        p = g.person()
        first = g.first_user(f"Customer {p['name']} ({p['email']}, {p['phone']}) says their refund for card "
                             f"{p['card']} never arrived. " + TASKS["billing"])
        r = 3
        first_req = len(body_bytes(_payload(system, tools, [first], ttl)))
        post = rng.randint(600, 680) * KB  # to O2: the first level at which the compiler changes an item
        targets = [first_req] + [first_req + (post - first_req) * (k + 1) // r for k in range(r)]
        steps = _growing(g, system, tools, first, r, targets, ["pii", "pii", "log", "json", "code"], "billing")
        conv = _conversation(f"pii-{i + 1:02d}", "pii", system, tools, steps, r, ttl)
        assert band(conv["requests"][0]) == "O0" and band(conv["requests"][-1]) == "O2", conv["id"]
        out.append(conv)

    # pair (8): 4 pairs sharing a first message (the same derived conversation key), crossing 0.4
    for i in range(4):
        ttl = "5m"
        system, tools = g.system(ttl), g.tools()
        topic = topics[(i * 3) % len(topics)]
        first = g.first_user(TASKS[topic])
        for side in "ab":
            r = 3
            first_req = len(body_bytes(_payload(system, tools, [first], ttl)))
            post = rng.randint(600, 680) * KB  # to O2: the first level at which the compiler changes an item
            targets = [first_req] + [first_req + (post - first_req) * (k + 1) // r for k in range(r)]
            steps = _growing(g, system, tools, first, r, targets, ["code", "log", "grep", "doc"], topic)
            conv = _conversation(f"pair-{i + 1}{side}", "pair", system, tools, steps, r, ttl)
            assert band(conv["requests"][-1]) == "O2", conv["id"]
            out.append(conv)

    # subagent (4): a subagent's own conversation
    for i in range(4):
        ttl = "5m"
        system, tools = g.subagent_system(ttl), g.tools(("Bash", "Read", "Grep", "Glob"))
        topic = topics[(i * 5 + 1) % len(topics)]
        first = {"role": "user", "content": [{"type": "text", "text": "Investigate this for the parent agent and "
                                              "report the findings: " + TASKS[topic]}]}
        r = 3 + i % 2
        msgs = [first]
        steps = [msgs]
        for _ in range(r):
            msgs = msgs + g.tool_step([(rng.choice(["code", "grep", "log"]), rng.randint(3, 9) * KB, topic)
                                       for _ in range(rng.randint(1, 3))])
            steps.append(msgs)
        out.append(_conversation(f"subagent-{i + 1}", "subagent", system, tools, steps, r, ttl))

    # control (8): short, no level change
    for i in range(8):
        ttl = "5m" if i % 2 else "1h"
        system, tools = g.system(ttl), g.tools()
        topic = topics[i % len(topics)]
        r = 3
        msgs = [g.first_user(TASKS[topic])]
        steps = [msgs]
        for _ in range(r):
            msgs = msgs + g.tool_step([(rng.choice(["code", "grep", "log", "doc"]), rng.randint(1, 4) * KB, topic)])
            steps.append(msgs)
        conv = _conversation(f"control-{i + 1}", "control", system, tools, steps, r, ttl)
        assert {band(p) for p in conv["requests"]} == {"O0"}, conv["id"]
        out.append(conv)

    assert len(out) == 60
    firsts: dict = {}
    for c in out:
        firsts.setdefault(json.dumps(c["requests"][0]["messages"][0], sort_keys=True), []).append(c["id"])
    shared = sorted(ids for ids in firsts.values() if len(ids) > 1)
    assert shared == [[f"pair-{i}a", f"pair-{i}b"] for i in range(1, 5)], shared  # only the pairs share one
    return out


def digest(corpus: list) -> str:
    return hashlib.sha256(json.dumps(corpus, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def pinned() -> str:
    return SHA_FILE.read_text(encoding="utf-8").split()[0]


def main(argv) -> int:
    corpus = generate()
    sha = digest(corpus)
    if "--write-sha" in argv:
        SHA_FILE.parent.mkdir(parents=True, exist_ok=True)
        SHA_FILE.write_text(sha + "  restart corpus (scripts/gen_restart_corpus.py, seed %d)\n" % SEED,
                            encoding="utf-8")
    if "--check" in argv:
        ok = sha == pinned()
        print("ok" if ok else f"differs: {sha} != {pinned()}")
        return 0 if ok else 1
    cats: dict = {}
    for c in corpus:
        cats.setdefault(c["category"], []).append(c)
    for cat, convs in cats.items():
        sizes = [len(body_bytes(c["requests"][-1])) for c in convs]
        print(f"{cat:12s} {len(convs):2d} conversations, post-restart body {min(sizes) // KB}-{max(sizes) // KB} KiB, "
              f"bands {sorted({'>'.join(band(p) for p in c['requests']) for c in convs})[:3]}")
    total = sum(len(body_bytes(p)) for c in corpus for p in c["requests"])
    print(f"total {total / KB / KB:.1f} MiB over {sum(len(c['requests']) for c in corpus)} requests")
    print(sha)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
