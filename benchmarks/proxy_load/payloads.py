"""Request bodies for the load test. Deterministic from a seed; every body carries a unique nonce so no layer can
answer a repeated request from a cache or dedupe it against the previous one."""
from __future__ import annotations

import json
import random

MODEL = "claude-sonnet-4-5"


def _rows(rng: random.Random, target_bytes: int) -> str:
    """JSON rows (a typical tool result: a list of records), about `target_bytes` long. Repetitive keys and values
    drawn from small sets, so a compressor has something to find."""
    rows, size, i = [], 2, 0
    while size < target_bytes:
        r = {"id": 100000 + i, "status": rng.choice(["active", "inactive", "pending"]),
             "region": rng.choice(["us-east-1", "eu-west-1", "ap-south-1"]),
             "owner": f"user{rng.randint(1, 40)}@example.com",
             "tags": rng.sample(["alpha", "beta", "gamma", "delta", "prod", "dev"], 3),
             "metrics": {"cpu": round(rng.random(), 3), "mem": round(rng.random(), 3), "errors": rng.randint(0, 3)},
             "note": "n/a"}
        s = json.dumps(r)
        rows.append(s)
        size += len(s) + 2
        i += 1
    return "[" + ", ".join(rows) + "]"


def small(rng: random.Random, nonce: str, stream: bool, openai: bool = False) -> dict:
    msgs = [{"role": "user", "content": f"[req {nonce}] What is the capital of France? Answer in one sentence."}]
    return _wrap(msgs, stream, openai)


def large(rng: random.Random, nonce: str, stream: bool, total_bytes: int = 120_000, tools: int = 4,
          openai: bool = False) -> dict:
    """A tool-heavy conversation: `tools` tool results of JSON rows, together about `total_bytes`."""
    msgs = [{"role": "user", "content": f"[req {nonce}] Summarise the inventory data you fetched."}]
    per = total_bytes // tools
    if openai:
        for k in range(tools):
            tid = f"call_{nonce}_{k}"
            msgs.append({"role": "assistant", "content": None, "tool_calls": [
                {"id": tid, "type": "function", "function": {"name": "query_inventory", "arguments": "{}"}}]})
            msgs.append({"role": "tool", "tool_call_id": tid, "content": _rows(rng, per)})
        msgs.append({"role": "user", "content": "Now summarise."})
        return _wrap(msgs, stream, True)
    for k in range(tools):
        tid = f"toolu_{nonce}_{k}"
        msgs.append({"role": "assistant", "content": [
            {"type": "text", "text": f"Fetching page {k}."},
            {"type": "tool_use", "id": tid, "name": "query_inventory", "input": {"page": k}}]})
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "content": _rows(rng, per)}]})
    msgs.append({"role": "user", "content": "Now summarise."})
    return _wrap(msgs, stream, False)


def bulk(rng: random.Random, nonce: str, stream: bool, total_bytes: int = 120_000, openai: bool = False,
         **_) -> dict:
    """One big plain-text user message (no tool results): the same size as `large` but nothing for the tool-result
    compressor to find. Isolates body size and parsing from compression."""
    words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet", "kilo", "lima"]
    text = " ".join(rng.choice(words) for _ in range(total_bytes // 6))
    return _wrap([{"role": "user", "content": f"[req {nonce}] Proofread this: {text}"}], stream, openai)


def _wrap(msgs, stream, openai):
    body = {"model": "gpt-4o-mini" if openai else MODEL, "max_tokens": 256, "messages": msgs}
    if stream:
        body["stream"] = True
    return body


def pool(kind: str, stream: bool, n: int = 16, seed: int = 20261206, openai: bool = False, **kw) -> list:
    """`n` distinct serialized bodies (bytes) of one kind."""
    rng = random.Random(seed)
    fn = {"small": small, "large": large, "bulk": bulk}[kind]
    return [json.dumps(fn(rng, f"{seed}-{i}", stream, openai=openai, **kw)).encode() for i in range(n)]
