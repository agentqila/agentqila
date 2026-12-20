"""Local judges: Ollama for clarity and clarifying questions, Strands Decider
for a fast ambiguity verdict. Both are plain HTTP; nothing here calls a paid API."""
from __future__ import annotations

import json
import time

import httpx

CLARITY_SYSTEM = """You review prompts written for an AI agent. Report real problems only.
Return JSON only, in exactly this shape:
{"score": <0-100, 100 = perfectly clear>, "issues": [{"type": "contradiction|duplicate|vague|structure|missing", "quote": "<text copied exactly from the prompt>", "fix": "<one sentence>"}]}
contradiction: two instructions that cannot both be followed.
duplicate: the same rule stated more than once.
vague: an instruction the agent cannot act on without guessing.
structure: a long prompt that is hard to scan (no headings or lists).
missing: information the agent clearly needs but is not given.
At most 5 issues. Every "quote" must be copied exactly from the prompt."""

QUESTIONS_SYSTEM = """A user sent a request to an AI coding assistant. Decide whether the assistant can act on it without guessing. Use the assistant's previous reply as context: a short reply such as "yes" or "fix it" is clear when it answers that reply.
Return JSON only: {"clarity": <0-100>, "missing": ["<what is missing>"], "questions": ["<question to ask the user>"]}
At most 3 questions, specific to this request. Use empty lists when the request is clear."""

AMBIGUITY_QUESTION = "Is the user's new request ambiguous, or missing information the assistant needs to act on it?"
ISSUE_TYPES = {"contradiction", "duplicate", "vague", "structure", "missing"}
CHUNK_CHARS = 24_000  # ~6K tokens
CLARITY_BUDGET_MAX_S = 600.0  # clarity's total budget (timeout x chunks) never exceeds this


class JudgeUnavailable(Exception):
    """The judge could not give a valid answer (down, slow or malformed output)."""


class JudgeTimeout(JudgeUnavailable):
    """The judge was reachable but did not answer in time (HTTP timeout or deadline used up)."""


def _score(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
        raise ValueError(f"score out of range: {value!r}")
    return int(round(value))


def _chunks(text: str) -> list[str]:
    if len(text) <= CHUNK_CHARS:
        return [text]
    out, cur = [], ""
    for para in text.split("\n\n"):
        if cur and len(cur) + len(para) + 2 > CHUNK_CHARS:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        out.append(cur)
    return out


def chunk_count(text: str) -> int:
    """Number of judge calls clarity() makes for this text."""
    return len(_chunks(text))


def _str_list(value, limit: int) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"expected list, got {type(value).__name__}")
    return [s.strip() for s in value if isinstance(s, str) and s.strip()][:limit]


class OllamaJudge:
    def __init__(self, url: str, model: str, client: httpx.Client | None = None):
        self.url = url.rstrip("/")
        self.model = model
        self._client = client or httpx.Client(trust_env=False)
        self._now = time.monotonic

    def _chat(self, system: str, user: str, timeout: float, num_predict: int, validate, deadline: float | None = None):
        """POST /api/chat in JSON mode; retry only on parsing errors, not HTTP errors.
        With a `deadline` (a self._now() value), no attempt may run past it."""
        last = None
        for attempt in range(2):
            if deadline is not None:
                timeout = deadline - self._now()
                if timeout <= 0:
                    raise JudgeTimeout("judge deadline exceeded")
            try:
                r = self._client.post(f"{self.url}/api/chat", timeout=timeout, json={
                    "model": self.model, "stream": False, "format": "json",
                    "options": {"temperature": 0, "num_predict": num_predict, "num_ctx": 8192},
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                })
                r.raise_for_status()
                return validate(json.loads(r.json()["message"]["content"]))
            except (httpx.ConnectTimeout, httpx.PoolTimeout) as e:  # unreachable, not slow on this prompt
                raise JudgeUnavailable(str(e) or type(e).__name__) from e
            except httpx.TimeoutException as e:
                raise JudgeTimeout(str(e) or type(e).__name__) from e
            except httpx.HTTPError as e:
                raise JudgeUnavailable(str(e)) from e
            except (ValueError, KeyError, TypeError, AttributeError) as e:
                last = e
                if attempt == 1:
                    raise JudgeUnavailable(str(last)) from e

    def clarity(self, text: str, timeout: float = 60.0) -> dict:
        """Clarity score of a prompt. The total wall-time budget across all chunks is
        `timeout` x the number of chunks, capped at CLARITY_BUDGET_MAX_S."""
        chunks = _chunks(text)
        budget = min(timeout * len(chunks), CLARITY_BUDGET_MAX_S)
        deadline = self._now() + budget
        total, weighted, issues = 0, 0.0, []
        for chunk in chunks:
            def validate(out, chunk=chunk):
                score = _score(out["score"])
                kept = [
                    {"type": i["type"], "quote": i["quote"], "fix": str(i.get("fix", ""))}
                    for i in out.get("issues") or []
                    if isinstance(i, dict) and i.get("type") in ISSUE_TYPES
                    and isinstance(i.get("quote"), str) and i["quote"].strip() and i["quote"] in chunk
                ]
                return score, kept

            score, kept = self._chat(CLARITY_SYSTEM, chunk, budget, 1024, validate, deadline=deadline)
            if self._now() > deadline:
                raise JudgeTimeout(f"clarity judge took longer than {budget:g} s")
            total += len(chunk)
            weighted += score * len(chunk)
            issues.extend(kept)
        return {"score": int(round(weighted / max(total, 1))), "issues": issues}

    def questions(self, user: str, prev: str, timeout: float = 4.0) -> dict:
        prompt = f"Assistant's previous reply:\n{prev[-4000:]}\n\nUser's new request:\n{user}"

        def validate(out):
            return {"clarity": _score(out["clarity"]), "missing": _str_list(out.get("missing"), 5),
                    "questions": _str_list(out.get("questions"), 3)}

        return self._chat(QUESTIONS_SYSTEM, prompt, timeout, 300, validate)


class DeciderGate:
    def __init__(self, url: str, client: httpx.Client | None = None):
        self.url = url.rstrip("/")
        self._client = client or httpx.Client(trust_env=False)

    def p_ambiguous(self, user: str, prev: str, timeout: float = 1.0) -> float:
        state = f"Assistant's previous reply:\n{prev[-4000:]}\n\nUser's new request:\n{user}"
        try:
            r = self._client.post(f"{self.url}/v1/systemone", timeout=timeout, json={
                "state": state, "questions": {"ambiguous": {"type": "noul", "instructions": AMBIGUITY_QUESTION}}})
            r.raise_for_status()
            p = float(r.json()["answers"]["ambiguous"]["noul"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            raise JudgeUnavailable(str(e)) from e
        if not 0.0 <= p <= 1.0:
            raise JudgeUnavailable(f"probability out of range: {p}")
        return p
