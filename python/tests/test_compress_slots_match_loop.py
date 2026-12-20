"""CT4 (C3 R3 wider context types, plan docs/superpowers/plans/2026-10-23-c3-r3-context-types.md): the proxy's
Anthropic compression loop (proxy/cc_proxy.py) stays as it is, and the Rust walker embedded hosts compress with
(`cc_compiler::request`, `_core.compress_items` over `cc_shape::compress_slots`) visits exactly the slots that loop
passes to `cc.intercept_value`, in its order, with the same source, name and task. Checked on every Anthropic body
of the corpora (the proxy goldens, the secret-coverage places) and on 200 generated Anthropic bodies, through the
live proxy."""
from __future__ import annotations

import json
import random

import pytest

import _leak_corpus as lc
import embedded_golden as eg
import proxy_session as ps
from context_compiler import _core
from context_compiler.interceptor import ContextInterceptor
from context_compiler.metrics.memory import InMemorySink
from context_compiler.trace import TraceWriter

if not hasattr(_core, "compress_items"):
    pytest.skip("core built without compress_items", allow_module_level=True)

REPLY_TEXT = ps.REPLY["content"][0]["text"]


def _at(body, path):
    cur = body
    for p in path:
        cur = cur[p]
    return cur


def rust_items(body):
    out = json.loads(_core.compress_items("anthropic", json.dumps(body)))
    task = out["task"]
    return [(_at(body, it["path"]), it["source"], it["name"], task if it["task"] else None) for it in out["items"]]


@pytest.fixture(scope="module")
def visited():
    """Send a body through the live proxy; the (text, source, name, task) of every intercept_value call its
    compression loop made, in order."""
    mp = pytest.MonkeyPatch()
    mod = ps.load_proxy("cc_proxy_ct4")
    cc = ContextInterceptor(level="O2", safety=True, compression_dict="english", dedup=True, guardrails=True,
                            redact_pii=False, on_secrets="pass", agent_id="claude-code", metrics_sink=InMemorySink(),
                            context_window=0, stable_history=True)
    s = ps.start(mod, mp, TraceWriter(ps.Sink()), cc=cc)
    mp.setattr(mod, "_safety_overrides", lambda policy: (False, "pass"))
    calls = []
    real = cc.intercept_value

    def spy(value, source="tool", name="", task=None, **kw):
        calls.append((value, source, name, task))
        return real(value, source=source, name=name, task=task, **kw)

    mp.setattr(cc, "intercept_value", spy)
    state = {"n": 0}

    def run(body):
        calls.clear()
        # tool names come from the tracker's memory of earlier requests: a fresh one reads them from this body only
        mp.setattr(mod, "tracker", mod.RunTracker(cc))
        status, _ = s.post(body)
        assert status == 200, status
        state["n"] += 1
        assert s.settle(state["n"])
        return [c for c in calls if c[0] != REPLY_TEXT]  # the reply's own recording is not the request loop
    yield run
    s.close()
    mp.undo()


def corpus_bodies():
    out = [(g["id"], g["request"]["body"]) for g in eg.load()["entries"] if g["family"] == "anthropic"]
    out += [(name, build(f"probe text {i}")) for i, (name, family, _, build) in enumerate(lc.PLACES)
            if family == "anthropic"]
    return out


def _text(rng, tag):
    words = ["deploy", "the", "service", "log", "error", "retry", "table", "schema", "user", "report", "Alpha", "7"]
    return f"{tag} " + " ".join(rng.choice(words) for _ in range(rng.randint(1, 30)))


def generated(seed):
    """A random Anthropic body: string or list system, string or block content, tool_use / tool_result pairs (string,
    list or empty content), Task sub-agents, images, documents, thinking, mid-conversation system messages."""
    rng = random.Random(seed)
    n = [0]

    def t():
        n[0] += 1
        return _text(rng, f"[g{seed}.{n[0]}]")
    body = {"model": "claude-sonnet-4-5", "max_tokens": 64, "messages": []}
    r = rng.random()
    if r < 0.4:
        body["system"] = t()
    elif r < 0.7:
        body["system"] = [{"type": "text", "text": t()}]
    elif r < 0.75:
        body["system"] = ""
    pending = []
    for i in range(rng.randint(2, 10)):
        role = rng.choice(["user", "assistant", "user", "assistant", "system"])
        if role == "user" and pending and rng.random() < 0.8:
            blocks = []
            for tid, name in pending:
                kind = rng.random()
                content = t() if kind < 0.6 else ([{"type": "text", "text": t()}] if kind < 0.8 else "")
                blocks.append({"type": "tool_result", "tool_use_id": tid, "content": content})
            if rng.random() < 0.5:
                blocks.append({"type": "text", "text": t()})
            pending = []
            body["messages"].append({"role": "user", "content": blocks})
            continue
        if rng.random() < 0.4:
            body["messages"].append({"role": role, "content": t()})
            continue
        blocks = []
        for _ in range(rng.randint(1, 3)):
            k = rng.random()
            if k < 0.45:
                blocks.append({"type": "text", "text": t()})
            elif k < 0.85 and role == "assistant":
                tid = f"toolu_{seed}_{i}_{len(blocks)}"
                name = rng.choice(["Bash", "Read", "Task", "Agent", "Grep"])
                inp = {"command": t()} if name not in ("Task", "Agent") else {"subagent_type": rng.choice(
                    ["explorer", "", None]), "description": t()}
                blocks.append({"type": "tool_use", "id": tid, "name": name, "input": inp})
                pending.append((tid, name))
            elif k < 0.9:
                blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBO"}})
            elif k < 0.95:
                blocks.append({"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": t()}})
            else:
                blocks.append({"type": "thinking", "thinking": t(), "signature": "sig"})
        body["messages"].append({"role": role, "content": blocks})
    if not body["messages"] or body["messages"][-1]["role"] != "user":
        body["messages"].append({"role": "user", "content": t()})
    return body


@pytest.mark.parametrize("name,body", corpus_bodies(), ids=[n for n, _ in corpus_bodies()])
def test_the_rust_slots_are_the_loops_slots_on_the_corpus(visited, name, body):
    want = rust_items(body)
    assert visited(body) == want, name


def test_the_rust_slots_are_the_loops_slots_on_200_generated_bodies(visited):
    seen_tools = 0
    for seed in range(200):
        body = generated(seed)
        want = rust_items(body)
        got = visited(body)
        assert got == want, (seed, json.dumps(body)[:600])
        seen_tools += sum(1 for w in want if w[1] in ("tool", "agent"))
    assert seen_tools > 40, "the generator must exercise tool results"
