"""The M1 stream leak generator (C3 R3 Task 4, CT11-CT14): OpenAI chat streams that carry a secret of every type in
the scanner's catalogue (`cc_safety::patterns::built_in_secret_patterns`), split at every byte offset across 1, 2
and 7 chunks, with one or two choices, logprobs on or off; and the checks a client-side reassembly must pass (no
byte of the secret in any frame, every choice finished, `[DONE]` last). Shared by the proxy, embedded Python and
embedded Node tests. Values are fake; the credentials are split so none sits whole in the source."""
from __future__ import annotations

import json

#: The random-looking body every secret carries (never in the filler).
BODY = "Xq7Zt3Lm9Pw2Rk5Vn8Bc4Hd6Jf1Gs0Ya7Ue3Wq"
MARKER = "[BLOCKED by guardrail 'secrets/detected']"
#: (type, the secret as it appears in text, the part that must never reach the client)
SECRETS = [
    ("aws_key", "AK" + "IA" + BODY.upper()[:16], "AK" + "IA" + BODY.upper()[:16]),
    ("github_token", "gh" + "p_" + BODY[:36], "gh" + "p_" + BODY[:36]),
    ("anthropic_key", "sk" + "-ant-api03-" + BODY[:30], "sk" + "-ant-api03-" + BODY[:30]),
    ("openai_key", "sk" + "-proj-" + BODY[:32], "sk" + "-proj-" + BODY[:32]),
    ("generic_secret", 'pass' + 'word = "' + BODY[:14] + '"', BODY[:14]),
    ("url_credentials", "postgres://admin:" + BODY[:12] + "@db.internal/x", "admin:" + BODY[:12]),
    ("bearer_token", "Bear" + "er " + BODY[:28], BODY[:28]),
]
TYPES = [s[0] for s in SECRETS]


def filler(n: int) -> str:
    return ("lorem ipsum dolor sit amet, " * (n // 28 + 1))[:n]


def split(text: str, cuts) -> list:
    cs = sorted({c for c in cuts if 0 < c < len(text)})
    out, at = [], 0
    for c in cs:
        out.append(text[at:c])
        at = c
    out.append(text[at:])
    return out


def chunk(choices: list) -> dict:
    return {"id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 7, "model": "gpt-4o",
            "system_fingerprint": "fp_1", "choices": choices}


def piece(index: int, text: str, logprobs: bool) -> dict:
    c = {"index": index, "delta": {"content": text}, "finish_reason": None}
    if logprobs:
        c["logprobs"] = {"content": [{"token": text, "logprob": -0.5, "bytes": list(text.encode()),
                                      "top_logprobs": []}], "refusal": None}
    return c


def frames(choices: list, logprobs: bool = False, usage: bool = False) -> list:
    """The provider's `data:` payloads: per choice a role chunk, the pieces interleaved, each finish, `[DONE]`."""
    out = [json.dumps(chunk([{"index": i, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]))
           for i in range(len(choices))]
    for k in range(max(len(c) for c in choices)):
        for i, ps in enumerate(choices):
            if k < len(ps):
                out.append(json.dumps(chunk([piece(i, ps[k], logprobs)])))
    for i in range(len(choices)):
        c = {"index": i, "delta": {}, "finish_reason": "stop"}
        if logprobs:
            c["logprobs"] = None
        out.append(json.dumps(chunk([c])))
    if usage:
        out.append(json.dumps({"id": "chatcmpl-1", "object": "chat.completion.chunk", "choices": [],
                               "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}}))
    out.append("[DONE]")
    return out


def sse(payloads: list) -> bytes:
    return b"".join(f"data: {p}\n\n".encode() for p in payloads)


def payloads_of(raw: bytes) -> list:
    """The `data:` payloads of an SSE byte stream."""
    out = []
    for ev in raw.replace(b"\r\n", b"\n").split(b"\n\n"):
        data = [ln[5:].lstrip(b" ") for ln in ev.split(b"\n") if ln.startswith(b"data:")]
        if data:
            out.append(b"\n".join(data).decode())
    return out


def cases(full: bool = True):
    """(ctx, choices, logprobs, hidden, text, start) over every secret type, every byte offset of the secret (and one
    either side), 1 / 2 / 7 chunks, n = 1 / 2, logprobs off / on. `full=False`: the first, middle and last offsets."""
    for kind, secret, hidden in SECRETS:
        text = f"{filler(300)} then {secret} and {filler(300)}"
        start = text.index(secret)
        offsets = list(range(max(0, start - 2), start + len(secret) + 2))
        if not full:
            offsets = [offsets[0], offsets[len(offsets) // 2], offsets[-1]]
        for k in offsets:
            for cuts in ([], [k], [k - 40, k - 3, k, k + 1, k + 7, k + 50]):
                for n in (1, 2):
                    for lp in (False, True):
                        choices = [split(text, cuts)]
                        if n == 2:
                            choices.append(split(filler(700), [100, 350, 351, 600]))
                        ctx = f"{kind} k={k} pieces={len(choices[0])} n={n} lp={lp}"
                        yield ctx, choices, lp, hidden, text, start


def reassemble(payloads: list, n: int):
    """(content per choice, finished per choice, `[DONE]` last); content after a choice's finish fails."""
    text, finished = [""] * n, [False] * n
    for d in payloads:
        if d == "[DONE]":
            continue
        for c in json.loads(d).get("choices") or []:
            i = c["index"]
            t = (c.get("delta") or {}).get("content")
            if isinstance(t, str):
                assert not finished[i], f"content after the finish of choice {i}"
                text[i] += t
            if c.get("finish_reason"):
                finished[i] = True
    return text, finished, bool(payloads) and payloads[-1] == "[DONE]"


def assert_clean(payloads: list, hidden: str, ctx: str) -> None:
    """No 6-byte window of the secret in any frame (content, logprobs, anything)."""
    whole = "".join(payloads)
    for i in range(len(hidden) - 5):
        assert hidden[i:i + 6] not in whole, f"{ctx}: {hidden[i:i + 6]!r} of the secret reached the client"


def assert_m1(payloads: list, ctx: str, choices: list, hidden: str, text: str, start: int) -> None:
    """The M1 checks of one case."""
    assert_clean(payloads, hidden, ctx)
    texts, finished, done = reassemble(payloads, len(choices))
    assert texts[0].endswith(MARKER), f"{ctx}: no marker at the end"
    before = texts[0][:-len(MARKER)]
    assert len(before) <= start and text.startswith(before), f"{ctx}: the text before the secret changed"
    assert all(finished) and done, f"{ctx}: the stream did not end normally"
    if len(choices) == 2:
        assert texts[1] == "".join(choices[1]), f"{ctx}: the other choice changed"


# ---- C3 R4 RM1: OpenAI Responses streams (RA22-RA27) ----

#: The places RM1 streams a secret in: (place, event stem, index key or None, part type, text field).
PLACES = {
    "output_text": ("response.output_text", "content_index", "output_text", "text"),
    "refusal": ("response.refusal", "content_index", "refusal", "refusal"),
    "reasoning_summary": ("response.reasoning_summary_text", "summary_index", "summary_text", "text"),
    "function_arguments": ("response.function_call_arguments", None, None, "arguments"),
    "custom_tool_input": ("response.custom_tool_call_input", None, None, "input"),
    "code_interpreter_code": ("response.code_interpreter_call_code", None, None, "code"),
}


def _item(place: str, oi: int, text: str, done: bool) -> dict:
    iid, t = f"it_{oi}", text if done else ""
    if place == "output_text":
        return {"id": iid, "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": t, "annotations": []}] if done else []}
    if place == "refusal":
        return {"id": iid, "type": "message", "role": "assistant",
                "content": [{"type": "refusal", "refusal": t}] if done else []}
    if place == "reasoning_summary":
        return {"id": iid, "type": "reasoning", "summary": [{"type": "summary_text", "text": t}] if done else []}
    if place == "function_arguments":
        return {"id": iid, "type": "function_call", "call_id": "c1", "name": "f", "arguments": t}
    if place == "custom_tool_input":
        return {"id": iid, "type": "custom_tool_call", "call_id": "c2", "name": "g", "input": t}
    return {"id": iid, "type": "code_interpreter_call", "container_id": "x", "code": t, "outputs": []}


def responses_events(items: list, logprobs: bool = False, usage: bool = True) -> list:
    """The provider's Responses events for `items` [(place, pieces)], the terminal snapshot carrying every text."""
    out = [{"type": "response.created", "sequence_number": 0, "response": {
        "id": "resp_1", "object": "response", "status": "in_progress", "model": "gpt-4o", "output": []}}]
    done = []
    for oi, (place, pieces) in enumerate(items):
        stem, ik, ptype, field = PLACES[place]
        iid, whole = f"it_{oi}", "".join(pieces)
        part_ev = "response.reasoning_summary_part" if place == "reasoning_summary" else "response.content_part"
        out.append({"type": "response.output_item.added", "output_index": oi, "item": _item(place, oi, "", False)})
        if ik:
            out.append({"type": f"{part_ev}.added", "item_id": iid, "output_index": oi, ik: 0,
                        "part": {"type": ptype, field: ""}})
        for p in pieces:
            e = {"type": f"{stem}.delta", "item_id": iid, "output_index": oi, "delta": p, "obfuscation": "zz"}
            if ik:
                e[ik] = 0
            if logprobs and place == "output_text":
                e["logprobs"] = [{"token": p, "logprob": -0.5, "top_logprobs": []}]
            out.append(e)
        d = {"type": f"{stem}.done", "item_id": iid, "output_index": oi, field: whole}
        if ik:
            d[ik] = 0
        out.append(d)
        if ik:
            out.append({"type": f"{part_ev}.done", "item_id": iid, "output_index": oi, ik: 0,
                        "part": {"type": ptype, field: whole}})
        it = _item(place, oi, whole, True)
        out.append({"type": "response.output_item.done", "output_index": oi, "item": it})
        done.append(it)
    resp = {"id": "resp_1", "object": "response", "status": "completed", "model": "gpt-4o", "output": done}
    if usage:
        resp["usage"] = {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8}
    out.append({"type": "response.completed", "response": resp})
    return [json.dumps(e) for e in out]


def responses_sse(payloads: list) -> bytes:
    return b"".join(f"event: {json.loads(p)['type']}\ndata: {p}\n\n".encode() for p in payloads)


def responses_cases(full: bool = True, places=None, offsets: int = 0):
    """(ctx, items, logprobs, hidden, text, start) over every secret type x byte offsets (all, one either side; or
    `offsets` spread across the secret) x 1 / 2 / 7 events x places x logprobs (output text only) x 1 / 2 items."""
    for kind, secret, hidden in SECRETS:
        text = f"{filler(300)} then {secret} and {filler(300)}"
        start = text.index(secret)
        ks = list(range(max(0, start - 1), start + len(secret) + 2))
        if not full:
            n = offsets or 3
            ks = sorted({ks[round(i * (len(ks) - 1) / max(n - 1, 1))] for i in range(n)})
        for k in ks:
            for cuts in ([], [k], [k - 40, k - 3, k, k + 1, k + 7, k + 50]):
                for place in places or PLACES:
                    for lp in ((False, True) if place == "output_text" else (False,)):
                        for two in (False, True):
                            items = [(place, split(text, cuts))]
                            if two:
                                items.append(("output_text", split(filler(700), [100, 350, 351, 600])))
                            ctx = f"{kind} {place} k={k} pieces={len(items[0][1])} lp={lp} two={two}"
                            yield ctx, items, lp, hidden, text, start


def responses_reassemble(payloads: list) -> dict:
    """What an SDK accumulates: per (output index, place) the concatenated deltas, the terminal event, seq numbers."""
    deltas, terminal, seqs = {}, None, []
    for d in payloads:
        if d == "[DONE]":
            continue
        e = json.loads(d)
        seqs.append(e.get("sequence_number"))
        t = e.get("type", "")
        if t.endswith(".delta") and isinstance(e.get("delta"), str):
            deltas[(e.get("output_index"), t)] = deltas.get((e.get("output_index"), t), "") + e["delta"]
        if t in ("response.completed", "response.incomplete", "response.failed"):
            terminal = e
    return {"deltas": deltas, "terminal": terminal, "seqs": seqs}


def sdk_accumulate(payloads: list):
    """The real OpenAI Python SDK's accumulation (fix round 1, I1): each client frame typed by the SDK and fed to the
    `ResponseStreamState` that `client.responses.stream` runs, in process. (the output_text deltas the SDK emitted,
    the final response's `output_text`)."""
    from openai._models import construct_type
    from openai._types import omit
    from openai.lib.streaming.responses._responses import ResponseStreamState
    from openai.types.responses import ResponseStreamEvent

    state = ResponseStreamState(input_tools=omit, text_format=omit)
    deltas, final = [], None
    for d in payloads:
        if d == "[DONE]":
            continue
        raw = construct_type(type_=ResponseStreamEvent, value=json.loads(d))
        for ev in state.handle_event(raw):
            if ev.type == "response.output_text.delta":
                deltas.append(ev.delta)
            if ev.type == "response.completed":
                final = ev.response
    return "".join(deltas), (final.output_text if final is not None else None)


def assert_rm1(payloads: list, ctx: str, items: list, hidden: str) -> None:
    """RM1 of one case: no 6-byte window of the secret anywhere (the terminal snapshot included), renumbered, a
    normal end, the SDK's output_text equal to the streamed output_text deltas, the other item unchanged."""
    assert_clean(payloads, hidden, ctx)
    r = responses_reassemble(payloads)
    assert r["seqs"] == list(range(len(r["seqs"]))), f"{ctx}: not renumbered"
    assert r["terminal"] and r["terminal"]["type"] == "response.completed", f"{ctx}: no normal end"
    streamed, final = sdk_accumulate(payloads)
    assert final == streamed, f"{ctx}: the SDK's output_text differs from the deltas"
    if len(items) == 2:
        assert r["deltas"].get((1, "response.output_text.delta")) == "".join(items[1][1]), f"{ctx}: other item changed"
