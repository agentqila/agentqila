"""Background prompt scoring: one daemon thread, a bounded queue, scores
stored once per prompt version. Nothing here runs on the request path except
`observe`, which only records usage and enqueues work."""
from __future__ import annotations

import json
import logging
import math
import queue
import threading
import time

from context_compiler._core import prompt_score_rules
from context_compiler.cost_tracker import get_pricing
from context_compiler.prompt_scoring.judges import JudgeTimeout, JudgeUnavailable, chunk_count
from context_compiler.secret_redact import redact_secrets

logger = logging.getLogger("context_compiler.prompt_scoring")
KINDS = ("system", "domain", "user")
OTHER = {"system": "domain", "domain": "system", "user": ""}
QUEUE_SIZE = 1000
EFFECTIVENESS_EVERY_S = 600
SEEN_MAX = 10_000
JUDGE_COOLDOWN_S = 600       # first pause after the clarity judge fails
JUDGE_COOLDOWN_MAX_S = 7200  # the pause doubles on consecutive failures up to this
TOO_LARGE = {"severity": "info", "kind": "judge", "message": "Too large for the local judge", "quote": None,
             "fix": ""}
DEFAULT_PRICING_MODEL = "claude-opus"  # used when the request's model is unknown


def _usd(x: float) -> str:
    """Dollar amount: 4 decimals from a cent up, 4 significant digits below that."""
    if x <= 0:
        return "$0"
    if x >= 0.01:
        return f"${x:.4f}"
    decimals = 3 - math.floor(math.log10(x))
    return "$" + f"{x:.{decimals}f}".rstrip("0").rstrip(".")


def cost_findings(kind: str, tokens: int, churn: int, model: str) -> list[dict]:
    """Info findings with the dollar cost per turn (and per re-cache when the prompt churns).
    System/domain sit in the cached prefix (cache-read price); the user prompt is new input."""
    name = model or DEFAULT_PRICING_MODEL
    price = get_pricing(name)
    cached = kind in ("system", "domain")
    per_m = price.get("cached_input", price["input"]) if cached else price["input"]
    label = "cache read" if cached else "input"
    out = [{"severity": "info", "kind": "cost", "quote": None, "fix": "",
            "message": f"{_usd(tokens * per_m / 1e6)} per turn ({tokens:,} tokens × ${per_m:g}/M {label}, {name})"}]
    if cached and churn > 0:  # a new user prompt every turn is normal, not a re-cache
        write = price.get("cache_write", price["input"] * 1.25)
        each = tokens * write / 1e6
        out.append({"severity": "info", "kind": "cost", "quote": None, "fix": "",
                    "message": f"Each re-cache costs {_usd(each)} ({tokens:,} tokens × ${write:g}/M cache write); "
                               f"{churn} re-cache(s) cost {_usd(each * churn)}"})
    return out


def effectiveness_score(mean: float, baseline: float) -> int:
    return int(max(0, min(100, round(50 + (mean - baseline) * 250))))


class PromptScoring:
    def __init__(self, config, store, judge=None, gate=None, context_window: int = 1_000_000, start: bool = True):
        self.config = config
        self.store = store
        self.judge = judge
        self.gate = gate
        self.context_window = context_window
        self._queue: queue.Queue = queue.Queue(maxsize=QUEUE_SIZE)
        self._seen: set[str] = set()
        self._seen_lock = threading.Lock()
        # Judge cooldown: after a JudgeUnavailable the judge is not called again until
        # _cooldown_until; versions scored meanwhile stay in _seen and wait in _retry.
        self._now = time.monotonic
        self._cooldown_until = 0.0
        self._next_cooldown_s = JUDGE_COOLDOWN_S
        self._pause_reason = ""
        self._failures = 0
        self._retry: set[str] = set()
        # Versions whose clarity call timed out over several chunks: never judged again
        # (until restart), so one huge prompt can't keep the judge in cooldown for everyone.
        self._too_large: set[str] = set()
        self._stop = threading.Event()
        self._thread = None
        if start:
            self._thread = threading.Thread(target=self._run, name="prompt-scoring", daemon=True)
            self._thread.start()

    # ── request path ──

    def observe(self, prompts: dict, span_id: str, conversation_id: str, agent_id: str, model: str = "",
                run_id: str | None = None, turn_seq: int | None = None) -> None:
        """Cheap and never raises: copies the parts and enqueues one job; redaction,
        usage recording and scoring decisions all happen on the worker thread."""
        try:
            parts = {}
            for kind in KINDS:
                p = prompts.get(kind)
                if p:
                    parts[kind] = {"text": p["text"], "hash": p["hash"], "tokens": p["tokens"]}
            if not parts:
                return
            from context_compiler import privacy_mode
            mode = privacy_mode.current_mode()  # the request's mode, read here: the worker thread has no request
            self.submit(lambda: self._process(parts, span_id, conversation_id, agent_id, model, run_id, turn_seq, mode))
        except Exception:
            logger.warning("prompt observe failed", exc_info=True)

    def _process(self, raw_parts: dict, span_id: str, conversation_id: str, agent_id: str, model: str = "",
                 run_id: str | None = None, turn_seq: int | None = None, mode: str = "standard") -> None:
        parts = {k: {**p, "text": redact_secrets(p["text"])} for k, p in raw_parts.items()}
        if mode != "standard":  # Encrypted: ciphertext of the text; Sealed: a length-and-hash view (privacy_mode)
            from context_compiler import privacy_mode
            stored = {k: {**p, "text": privacy_mode.protect_text(p["text"], mode)} for k, p in parts.items()}
        else:
            stored = parts
        try:
            if span_id:
                # Run keys only when known, so stores without them keep working.
                kw = {"run_id": run_id, "turn_seq": turn_seq} if run_id else {}
                self.store.record_usage(span_id, conversation_id, agent_id, stored, **kw)
            else:  # no span (SDK call outside cc.span()): cc_prompt_usage.span_id is a UUID
                self.store.record_versions(agent_id, stored)
        except Exception:
            logger.warning("prompt usage not recorded", exc_info=True)
            return
        with self._seen_lock:
            if self._retry and not self._cooling_down():
                self._seen -= self._retry
                self._retry.clear()
            if len(self._seen) > SEEN_MAX:
                self._seen.clear()
                self._retry.clear()
                self._too_large.clear()
            new = [k for k, p in parts.items() if p["hash"] not in self._seen]
            self._seen.update(parts[k]["hash"] for k in new)
        for kind in new:
            other_kind = OTHER[kind]
            other_text = parts[other_kind]["text"] if other_kind in parts else ""
            self._score_if_new(kind, parts[kind], other_text, other_kind, model)

    def submit(self, fn) -> bool:
        # The worker has no request: carry the submitting request's client-profile privacy floor into the job, so
        # every capture the job makes (usage, judge scores, readiness records) reads the same mode. Only the floor
        # is carried, not the workspace: a judge call with no workspace keeps the strictest-anywhere mode.
        from context_compiler import privacy_mode
        floor = privacy_mode.CURRENT_CLIENT_FLOOR.get()

        def job():
            tok = privacy_mode.CURRENT_CLIENT_FLOOR.set(floor)
            try:
                return fn()
            finally:
                privacy_mode.CURRENT_CLIENT_FLOOR.reset(tok)
        try:
            self._queue.put_nowait(job)
            return True
        except queue.Full:
            logger.warning("prompt scoring queue full; dropped a job")
            return False

    # ── worker ──

    def _run(self) -> None:
        last_eff = 0.0
        while not self._stop.is_set():
            try:
                fn = self._queue.get(timeout=1.0)
            except queue.Empty:
                fn = None
            if fn is not None:
                try:
                    fn()
                except Exception:
                    logger.warning("prompt scoring job failed", exc_info=True)
                finally:
                    self._queue.task_done()
            if time.monotonic() - last_eff > EFFECTIVENESS_EVERY_S:
                last_eff = time.monotonic()
                try:
                    self.refresh_effectiveness()
                except Exception:
                    logger.warning("effectiveness refresh failed", exc_info=True)

    def _score_if_new(self, kind, part, other_text, other_kind, model: str = "") -> None:
        h = part["hash"]
        try:
            done = (self.store.clarity_scored([h]) if self.judge is not None
                    else self.store.scored_hashes([h]))
            if h in done:
                return
            complete = self.score_version(kind, part, other_text, other_kind, model)
        except Exception:
            logger.warning("prompt scoring failed", exc_info=True)
            with self._seen_lock:  # unexpected error: let the next request try again
                self._seen.discard(h)
            return
        if not complete:
            with self._seen_lock:  # judge down or cooling down: retry once the cooldown ends
                self._retry.add(h)

    def judge_status(self, epoch=time.time) -> dict:
        """The clarity judge's circuit breaker for /__cc_status: paused or not, until when (epoch seconds), why
        (`timeouts` or `unavailable`), failures since start, and the model and per-chunk budget in use. No text."""
        left = max(0.0, self._cooldown_until - self._now())
        paused = left > 0
        return {"configured": self.judge is not None, "paused": paused,
                "paused_until": int(epoch() + left) if paused else None, "reason": self._pause_reason if paused else "",
                "failures": self._failures, "model": getattr(self.judge, "model", ""),
                "timeout_s": float(getattr(self.config, "judge_timeout_s", 120.0))}

    def _cooling_down(self) -> bool:
        return self._now() < self._cooldown_until

    def _judge_failed(self, err) -> None:
        pause = self._next_cooldown_s
        self._cooldown_until = self._now() + pause
        self._next_cooldown_s = min(pause * 2, JUDGE_COOLDOWN_MAX_S)
        self._pause_reason = "timeouts" if isinstance(err, JudgeTimeout) else "unavailable"
        self._failures += 1
        logger.warning("clarity judge unavailable (%s); not calling it again for %d s", err, pause)

    def score_version(self, kind: str, part: dict, other_text: str, other_kind: str, model: str = "") -> bool:
        """Scores and saves one version. Returns False when the judge was unavailable or
        cooling down (clarity is saved as null and the version is retried later).
        `model` is the request's model, used only to price the cost findings."""
        text = part["text"]
        churn = self.store.churn(part["hash"])
        rules = json.loads(prompt_score_rules(kind, text, other_text, other_kind, self.context_window, churn))
        for dim in rules["dimensions"]:
            if dim["dimension"] == "cost_cache":
                dim["findings"] += cost_findings(kind, int(part["tokens"]), int(churn or 0), model)
        clarity = {"dimension": "clarity", "score": None, "findings": list(rules["clarity_findings"])}
        judge_model = ""
        complete = True
        if self.judge is not None:
            if part["hash"] in self._too_large:
                clarity["findings"].append(dict(TOO_LARGE))
            elif self._cooling_down():
                complete = False
            else:
                try:
                    out = self.judge.clarity(text, timeout=float(getattr(self.config, "judge_timeout_s", 120.0)))
                    clarity["score"] = out["score"]
                    clarity["findings"] += [
                        {"severity": "bad" if i["type"] == "contradiction" else "warn", "kind": i["type"],
                         "message": i["type"].capitalize(), "quote": i["quote"], "fix": i["fix"]}
                        for i in out["issues"]]
                    judge_model = getattr(self.judge, "model", "")
                    self._next_cooldown_s = JUDGE_COOLDOWN_S
                except JudgeTimeout as e:
                    chunks = chunk_count(text)
                    if chunks > 1:
                        self._too_large.add(part["hash"])
                        clarity["findings"].append(dict(TOO_LARGE))
                        logger.warning("clarity judge timed out on a %d-chunk prompt (%s); not judging it again",
                                       chunks, e)
                    else:
                        self._judge_failed(e)
                        complete = False
                except JudgeUnavailable as e:
                    self._judge_failed(e)
                    complete = False
        self.store.save_scores(part["hash"], rules["dimensions"] + [clarity], judge_model)
        return complete

    def refresh_effectiveness(self) -> int:
        rows = self.store.effectiveness_rows(min_runs=5)
        for hash_, runs, mean, base in rows:
            score = effectiveness_score(float(mean), float(base))
            self.store.save_scores(hash_, [{"dimension": "effectiveness", "score": score, "findings": [{
                "severity": "info" if score >= 50 else "warn", "kind": "effectiveness",
                "message": f"Runs using this version score {float(mean):.2f} on quality vs {float(base):.2f} average ({runs} runs)",
                "quote": None, "fix": "" if score >= 50 else "Compare with a better-scoring version of this prompt."}]}], "")
        return len(rows)

    def drain(self, timeout: float = 10.0) -> None:
        end = time.monotonic() + timeout
        while self._queue.unfinished_tasks and time.monotonic() < end:
            time.sleep(0.02)

    def close(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
