"""The M5 paired corpus: 30 conversations, each rendered in both shapes (Anthropic Messages and OpenAI Chat
Completions) from one description, so a slot in one shape has a twin in the other.

Sources, generated here (nothing on disk): ten conversations are `demo/trace_bench.py`'s synthetic transcript (a
test-running agent whose tool results are access-log blocks, one more step per turn), twenty are synthetic tool
loops over the old and the new types (JSON rows, logs, HTML, diffs, code reads, CSV tables). A conversation is
`(anthropic_body, openai_body)`."""
from __future__ import annotations

import json

from . import types_corpus as tc

N = 30
_SYSTEM = "You are a careful agent. Use the tools, then answer briefly and cite what you used."


def _rows_json(tag: str, n: int) -> str:
    return json.dumps([{"id": j, "name": f"{tag}-item-{j}", "status": "ok" if j % 3 else "late", "count": j * 7,
                        "owner": f"team-{j % 4}"} for j in range(n)], indent=2)


def _log(k: int, i: int) -> str:
    return "\n".join(f"[{t:04d}] INFO step {t} ok" if t % 7 else f"[{t:04d}] ERROR step {t} failed"
                     for t in range(200 + 10 * i + k))


def _html(k: int, i: int) -> str:
    return "<html><body>" + "".join(f"<div class='row'><p>Release note {k}-{i}-{n}: fixed bug {n}.</p></div>"
                                    for n in range(60)) + "</body></html>"


def _access_log(k: int, i: int) -> str:
    return "\n".join(f'INFO:     10.0.0.1:{5000 + j} - "GET /x HTTP/1.1" 200 OK' for j in range(40)) + f"\nrun {i}"


def _outputs(k: int):
    """The tool outputs of conversation k, three per conversation (one type each)."""
    if k < 10:  # trace_bench's synthetic transcript
        return [_access_log(k, i) for i in range(3)]
    kinds = [
        lambda i: _rows_json(f"k{k}t{i}", 30 + i),
        lambda i: _log(k, i),
        lambda i: _html(k, i),
        lambda i: tc._diff(k % 12, 10)["text"],
        lambda i: tc._code(k % 12, 10)["text"],
        lambda i: tc._table(k % 6, 10)["text"],
    ]
    return [kinds[(k + i) % len(kinds)](i) for i in range(3)]


def conversation(k: int) -> tuple:
    """Conversation k in both shapes: system prompt, user text, then three rounds of (assistant text + tool call,
    tool result), and the final question."""
    first = f"[pair {k}] Review the deployment and summarise what failed."
    ant = {"model": "claude-sonnet-4-5", "max_tokens": 256, "system": _SYSTEM,
           "messages": [{"role": "user", "content": first}]}
    oai = {"model": "gpt-4o", "messages": [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": first}]}
    for i, out in enumerate(_outputs(k)):
        tid = f"toolu_{k}_{i}"
        note = f"Checking part {i} of the deployment for pair {k}."
        ant["messages"] += [
            {"role": "assistant", "content": [{"type": "text", "text": note},
                                              {"type": "tool_use", "id": tid, "name": "Bash",
                                               "input": {"command": f"cat part{i}"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": out}]}]
        oai["messages"] += [
            {"role": "assistant", "content": note, "tool_calls": [
                {"id": tid, "type": "function",
                 "function": {"name": "Bash", "arguments": json.dumps({"command": f"cat part{i}"})}}]},
            {"role": "tool", "tool_call_id": tid, "content": out}]
    last = f"So for pair {k}, which steps failed and why?"
    ant["messages"].append({"role": "user", "content": last})
    oai["messages"].append({"role": "user", "content": last})
    return ant, oai


def pairs() -> list:
    return [conversation(k) for k in range(N)]


def anthropic_slots(body: dict) -> list:
    """The text slots of an Anthropic body, in order: the system string, string contents, text blocks and string
    tool results."""
    out = [body["system"]]
    for m in body["messages"]:
        c = m["content"]
        if isinstance(c, str):
            out.append(c)
        else:
            out += [x["text"] if x["type"] == "text" else x["content"] for x in c if x["type"] in ("text", "tool_result")]
    return out


def openai_slots(body: dict) -> list:
    """The text slots of an OpenAI body, in order: every non-empty string content."""
    return [m["content"] for m in body["messages"] if isinstance(m.get("content"), str) and m["content"]]


def tokens(text: str) -> float:
    """The estimate both shapes are measured with (the same one for both, so the ratio is exact)."""
    return len(text.encode("utf-8")) / 4
