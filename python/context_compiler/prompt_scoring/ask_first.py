"""Ask-first check: catch underspecified requests before they are sent.

Stage 1 is a fast ambiguity verdict from the Strands Decider; stage 2 asks
the local Ollama judge for a clarity score and questions. In shadow mode both
stages run off the request path and only record verdicts. In block mode a
flagged, unclear request is answered with clarifying questions instead of
being sent. Any judge error fails open.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field

from context_compiler.prompt_scoring.judges import JudgeUnavailable

INLINE_GATE_TIMEOUT = 1.0
INLINE_JUDGE_TIMEOUT = 4.0
BACKGROUND_TIMEOUT = 60.0
OVERRIDE = "!"


@dataclass
class Verdict:
    action: str  # passed | would_ask | asked | overridden | error
    p_ambiguous: float | None = None
    clarity: int | None = None
    questions: list = field(default_factory=list)
    latency_ms: float = 0.0


class AskFirst:
    def __init__(self, config, gate, judge):
        self.config = config
        self.gate = gate
        self.judge_model = judge
        self._last_asked: dict[str, str] = {}
        self._lock = threading.Lock()

    def judge(self, user: str, prev: str, inline: bool) -> Verdict:
        t0 = time.perf_counter()
        ms = lambda: (time.perf_counter() - t0) * 1000
        try:
            p = self.gate.p_ambiguous(user, prev, timeout=INLINE_GATE_TIMEOUT if inline else BACKGROUND_TIMEOUT)
        except JudgeUnavailable:
            return Verdict("error", latency_ms=ms())
        flagged = p >= self.config.ask_first_gate_threshold
        if inline and not flagged:
            return Verdict("passed", p_ambiguous=p, latency_ms=ms())
        try:
            q = self.judge_model.questions(user, prev, timeout=INLINE_JUDGE_TIMEOUT if inline else BACKGROUND_TIMEOUT)
        except JudgeUnavailable:
            return Verdict("error", p_ambiguous=p, latency_ms=ms())
        ask = flagged and q["clarity"] < self.config.ask_first_threshold and bool(q["questions"])
        action = ("asked" if inline else "would_ask") if ask else "passed"
        return Verdict(action, p, q["clarity"], q["questions"], ms())

    def is_override(self, conversation_id: str, user_hash: str, user_text: str) -> bool:
        if _strip(user_text)[1]:
            return True
        with self._lock:
            if self._last_asked.get(conversation_id) == user_hash:
                del self._last_asked[conversation_id]  # a resend overrides once
                return True
            return False

    def remember_asked(self, conversation_id: str, user_hash: str) -> None:
        with self._lock:
            self._last_asked[conversation_id] = user_hash
            if len(self._last_asked) > 10_000:
                self._last_asked.clear()


def _strip(text: str) -> tuple[str, bool]:
    stripped = text.lstrip()
    if not stripped.startswith(OVERRIDE):
        return text, False
    if not stripped[len(OVERRIDE):].strip():
        return text, False  # a bare "!" would leave empty text, which the API rejects
    lead = text[: len(text) - len(stripped)]
    return lead + stripped[len(OVERRIDE):], True


def strip_override(messages: list) -> bool:
    """Remove one leading `!` from typed text in every user message.

    Applied to the whole history on every request, so a message keeps the same
    bytes on every later turn and the prompt cache still hits. Returns whether
    the last user message carried the override.
    """
    last = False
    users = [m for m in messages if isinstance(m, dict) and m.get("role") == "user"]
    for i, m in enumerate(users):
        hit = False
        if isinstance(m.get("content"), str):
            m["content"], hit = _strip(m["content"])
        elif isinstance(m.get("content"), list):
            for b in m["content"]:
                if isinstance(b, dict) and b.get("type") == "text" and "<system-reminder>" not in b.get("text", ""):
                    b["text"], hit = _strip(b["text"])
                    break
        if i == len(users) - 1:
            last = hit
    return last


def reply_text(questions: list) -> str:
    lines = ["Before I start, a few questions so I get this right:"]
    lines += [f"{n}. {q}" for n, q in enumerate(questions, 1)]
    lines.append("")
    lines.append("(AgentQila asked this instead of sending your request. Reply with the details, "
                 "or start your message with ! to send it as it is.)")
    return "\n".join(lines)


def _message(model: str, text: str) -> dict:
    return {"id": f"msg_ccaskfirst_{uuid.uuid4().hex[:20]}", "type": "message", "role": "assistant",
            "model": model, "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 0, "output_tokens": 0}}


def json_reply(model: str, text: str) -> dict:
    return _message(model, text)


def sse_reply(model: str, text: str) -> bytes:
    msg = _message(model, text)
    start = {**msg, "content": [], "stop_reason": None}
    events = [
        ("message_start", {"type": "message_start", "message": start}),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                           "usage": {"output_tokens": 0}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    return b"".join(f"event: {name}\ndata: {json.dumps(obj)}\n\n".encode() for name, obj in events)
