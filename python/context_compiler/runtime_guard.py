"""In-process guard for apps that call a model directly: ContextInterceptor(rules=...) and cc_wrap(client, rules=...).

The decisions AND the host chores come from Rust: `_core.JsonEngine` (cc_rules::host::JsonEngine) reads tool results
from the body, applies request edits (all or nothing), keeps pending checks, counts turns when the app does not, and
decides the throttle/slot-wait policy. This module is the thin host around it: it sleeps the waits the engine asks
for, raises GuardBlocked before anything is sent, and hands record/notify actions to RuleActionRunner (no database
here: notifications and status-line notices only; tags, advisor notes and audits are not stored).

Fail open: an engine error leaves the request unchanged; the error is on the decision (`error`) and logged. The only
exception a request ever sees from here is GuardBlocked."""
from __future__ import annotations

import json
import math
import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from context_compiler import _core
from context_compiler.rule_actions import RuleActionRunner

logger = logging.getLogger("context_compiler.runtime_guard")

#: Bound on slot polls (the engine ends every wait within 60 s of its clock; this only guards a frozen clock).
MAX_SLOT_POLLS = 100_000
#: Tracked runs / requests / turns kept by the engine.
MAX_TRACKED = 10_000
#: Edit outcomes that change the request (cc_rules::edit::applies).
APPLIES = ("done", "done (turn)")
#: Outcome recorded for an edit that was planned but not sent because the throttle wait failed.
WAIT_FAILED = "failed: wait error"
_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
               "cache_creation", "server_tool_use")


class GuardBlocked(Exception):
    """A guard rule blocked the request; it was not sent. `message` is "AgentQila guard: <reason> — <how>";
    `decision` is the RuntimeDecision (its `outcome` is the engine's)."""

    def __init__(self, message: str, decision: Any = None):
        super().__init__(message)
        self.message = message
        self.decision = decision


@dataclass
class RuntimeDecision:
    body: dict                      # the request to send (replaced in place when a rule changed it)
    request_id: str = ""
    run_id: str = ""
    root_run_id: str = ""
    warnings: list = field(default_factory=list)
    firings: list = field(default_factory=list)
    waited_s: float = 0.0
    error: Optional[str] = None     # the engine failed: the request goes out unchanged
    outcome: Optional[dict] = None  # the engine's final before_request output (a slot answer's when it waited)
    block: Optional[str] = None     # the block message (GuardBlocked was raised)


class GuardedRequest(tuple):
    """`(system, messages)` as intercept_request always returned (unpack it the same way), plus the `model` and
    `max_tokens` to send — a rule may have switched or capped them — and the guard's decision (`guard`)."""

    def __new__(cls, system: Any, messages: list, *, model: Optional[str] = None, max_tokens: Optional[int] = None,
                guard: Optional[RuntimeDecision] = None):
        t = super().__new__(cls, (system, messages))
        t.model, t.max_tokens, t.guard = model, max_tokens, guard
        return t


def rules_from(value: Any, config: Optional[dict] = None) -> list:
    """Rules from `rules=`: True → cc.config.json "rules"; a path → a JSON file (a list or {"rules": [...]}); a list →
    itself."""
    if value is True:
        rules = (config or {}).get("rules") or []
    elif isinstance(value, (str, Path)):
        loaded = json.loads(Path(value).read_text(encoding="utf-8"))
        rules = loaded.get("rules", []) if isinstance(loaded, dict) else loaded
    else:
        rules = value or []
    if not isinstance(rules, list):
        raise ValueError('rules must be a list of rule objects (or {"rules": [...]})')
    return rules


def _plain(v: Any) -> Any:
    """A JSON-able view of an SDK object (pydantic model, plain object); json.dumps `default`."""
    if hasattr(v, "model_dump"):
        try:
            return v.model_dump()
        except Exception:
            pass
    if hasattr(v, "__dict__"):
        return {k: x for k, x in vars(v).items() if not k.startswith("_")}
    return str(v)


def _usage_dict(usage: Any) -> dict:
    """A provider's usage (dict, pydantic model, or plain object) as a dict."""
    if usage is None:
        return {}
    if isinstance(usage, dict):
        return usage
    if hasattr(usage, "model_dump"):
        try:
            return usage.model_dump()
        except Exception:
            pass
    return {k: getattr(usage, k) for k in _USAGE_KEYS if getattr(usage, k, None) is not None}


def _dumps(v: Any) -> str:
    return json.dumps(v, default=_plain, ensure_ascii=False, separators=(",", ":"))


def _err(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"


def _content_of(content: Any, family: str) -> Any:
    """The reply content the engine reads: a list of blocks / choices; for `openai_responses` the Response object
    itself (a dict, or an SDK model dumped to one)."""
    if family == "openai_responses":
        if content is not None and not isinstance(content, dict) and callable(getattr(content, "model_dump", None)):
            content = content.model_dump(mode="json")
        return content if isinstance(content, dict) else {}
    return list(content or [])


class RuntimeGuard:
    """The guard for one app process (thread-safe: the engine is). One instance per interceptor.

    The engine's built-in rules always run next to `rules`, as in the proxy: spend warnings (session $20, subagent
    $5, day $100), session turns (200), tool loops (3 repeats), no progress (5 consecutive tool errors) and cache
    loss ($1), plus their `.block` twins (off: no threshold) and `builtin.stopped`. To turn one off or retune it,
    pass a rule with its id, e.g. `{"id": "builtin.session_usd", "enabled": false, ...}` or a new `value`
    (`json.loads(guard.engine.rules())` lists them in their full shape). `builtin.stopped` blocks sessions stopped
    from the dashboard; without a database nothing stops a session here, so it never fires."""

    def __init__(self, rules: Optional[list] = None, channels: Optional[dict] = None, *, client: str = "runtime",
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], Any] = time.sleep,
                 runner: Any = None, max_tracked: int = MAX_TRACKED):
        self.client = client
        self._clock, self._sleep = clock, sleep
        self.engine = _core.JsonEngine(int(max_tracked))
        self.engine.load_rules(_dumps(list(rules or [])))  # ValueError on an invalid set: the app learns at once
        self.channels = dict(channels or {})
        by_id = {r.get("id"): r for r in json.loads(self.engine.rules())}
        self.runner = runner if runner is not None else RuleActionRunner(
            None, lambda: self.channels, rule_lookup=by_id.get)
        self._tick_threads: list = []
        self._tick_lock = threading.Lock()

    # ── before the request ──
    def before(self, body: dict, *, run_id: str, root_run_id: Optional[str] = None, turn_seq: Optional[int] = None,
               starts_turn: Optional[bool] = None, conv: str = "main", request_id: Optional[str] = None,
               subagent_type: str = "", family: str = "anthropic") -> RuntimeDecision:
        """The check before `body` is sent: sleeps any throttle wait, raises GuardBlocked on a block, otherwise
        returns the decision (its `body` is the request to send). `turn_seq` / `starts_turn` None: the engine
        counts the run's turns from the body (a turn starts at a user message with text and no tool results).
        `family`: `openai_chat` reads an OpenAI chat body (its turn start and `tool` messages, C3 R3 CT18);
        `openai_responses` an OpenAI Responses body (`input`: a turn starts at a user message, its tool outputs are
        the results, C3 R4 RA37 / RA38).
        Warnings are logged (logger "context_compiler.runtime_guard") and listed on the decision."""
        root = root_run_id or run_id
        seen: dict = {}  # the engine's request id once it has one: a host-layer failure after that releases it
        try:
            return self._before(body, run_id, root, turn_seq, starts_turn, conv, request_id, subagent_type, seen,
                                family)
        except GuardBlocked:
            raise
        except Exception as e:  # fail open: anything unexpected in the host layer sends the request unchanged
            logger.warning("guard failed, sending unchanged: %s", _err(e))
            rid = seen.get("rid") or request_id or ""
            if seen.get("rid"):
                self.done(run_id, root, seen["rid"])
            return RuntimeDecision(body=body, request_id=rid, run_id=run_id, root_run_id=root, error=_err(e))

    def _before(self, body: dict, run_id: str, root: str, turn_seq: Optional[int], starts_turn: Optional[bool],
                conv: str, request_id: Optional[str], subagent_type: str, seen: dict,
                family: str = "anthropic") -> RuntimeDecision:
        ctx = {"run_id": run_id, "root_run_id": root, "turn_seq": turn_seq, "starts_turn": starts_turn,
               "conv": conv, "client": self.client, "subagent_type": subagent_type or None,
               "request_id": request_id, "now": float(self._clock())}
        if family != "anthropic":
            ctx["family"] = family
        try:
            out = json.loads(self.engine.before_request(_dumps(ctx), _dumps(body)))
        except Exception as e:  # fail open
            logger.warning("guard check failed, sending unchanged: %s", _err(e))
            return RuntimeDecision(body=body, request_id=request_id or "", run_id=run_id, root_run_id=root,
                                   error=_err(e))
        rid = str(out.get("request_id") or request_id or "")
        seen["rid"] = rid
        base = {"run_id": run_id, "root_run_id": root}
        for t in out.get("tool_results") or ():
            self._record(t, {**base, "request_id": None})
        d = RuntimeDecision(body=body, request_id=rid, run_id=run_id, root_run_id=root, outcome=out)
        if out.get("block"):
            self._blocked(d, out, self._block_message(out))
        final, poll = out, None
        throttle = out.get("throttle") or {}
        try:
            if throttle.get("wait_ms"):
                d.waited_s = int(throttle["wait_ms"]) / 1000
                self._sleep(d.waited_s)
            if throttle.get("slot_wait"):
                poll, slept = self._slot_wait(run_id, root, rid)
                d.waited_s += slept
                final = poll.get("outcome") or out
        except Exception as e:  # a failing wait: send the request as it was (fail open)
            logger.warning("rule wait failed, sending unchanged: %s", _err(e))
            d.error = _err(e)
            self._unsent_edits(out, WAIT_FAILED)
            # the engine's pending check (or queued wait) assumed the edited body: drop it; the response's usage
            # then counts spend only
            self.done(run_id, root, rid)
            d.firings = list(out.get("firings") or [])
            self._record(out, {**base, "request_id": rid})
            return d
        d.outcome = final
        if poll is not None and poll.get("block"):
            self._blocked(d, final, str(poll["block"]), poll)
        new_body = final.get("request")
        if new_body is not None and not isinstance(new_body, dict):
            raise TypeError(f"engine returned a {type(new_body).__name__} request, not an object")
        warnings = [str(f.get("message")) for f in self._findings(final) if f.get("action") == "warn"]
        if poll is not None and poll.get("over") == "warn" and poll.get("message"):
            if str(poll["message"]) not in warnings:
                warnings.append(str(poll["message"]))
        d.warnings, d.firings = warnings, list(final.get("firings") or [])
        if new_body is not None:  # last: nothing after this can fail and leave a half-replaced body
            body.clear()
            body.update(new_body)
        for w in warnings:
            logger.warning("%s", w)
        self._record(final, {**base, "request_id": rid}, poll)
        return d

    @staticmethod
    def _unsent_edits(out: dict, outcome: str) -> None:
        """Marks the outcome's planned edits (and their firing slots) as not applied, so the recorded firings match
        the unedited request that is sent."""
        firings = out.get("firings") or []
        for e in out.get("edits") or ():
            if e.get("outcome") not in APPLIES:
                continue
            e["outcome"] = outcome
            i = int(e.get("action_index") or 0)
            for f in firings:
                if f.get("rule_id") == e.get("rule_id") and f.get("mode") == "enforce":
                    oc = f.get("action_outcomes") or []
                    if 0 <= i < len(oc):
                        oc[i] = outcome

    def _slot_wait(self, run_id: str, root: str, rid: str) -> tuple:
        """Polls the engine for a queued subagent slot, sleeping what it says, until it answers go or over:
        (the final answer, seconds slept)."""
        slept = 0.0
        for _ in range(MAX_SLOT_POLLS):
            p = json.loads(self.engine.slot_wait(run_id, root, rid, float(self._clock())))
            if p.get("state") != "wait":
                return p, slept
            s = int(p.get("wait_ms") or 0) / 1000
            self._sleep(s)
            slept += s
        raise RuntimeError("slot wait did not end (is the clock frozen?)")

    @staticmethod
    def _findings(out: dict) -> list:
        return list(((out.get("guard") or {}).get("findings")) or [])

    @staticmethod
    def _block_message(out: dict) -> str:
        b = (out.get("guard") or {}).get("block") or {}
        if b.get("message"):
            return str(b["message"])
        rid = (out.get("block") or {}).get("rule_id") or "a rule"
        return f"AgentQila guard: blocked by rule '{rid}' — change or turn off the rule on the Safety page"

    def _blocked(self, d: RuntimeDecision, out: dict, message: str, poll: Optional[dict] = None) -> None:
        d.outcome, d.block, d.firings = out, message, list(out.get("firings") or [])
        self._record(out, {"run_id": d.run_id, "root_run_id": d.root_run_id, "request_id": d.request_id}, poll)
        self.done(d.run_id, d.root_run_id, d.request_id)
        raise GuardBlocked(message, d)

    def _record(self, out: dict, ctx: dict, poll: Optional[dict] = None) -> None:
        """Hands an outcome's firings to the action runner (notify, status line). A deferred block applied again
        (`applied`) was recorded when it fired, so it is skipped."""
        try:
            firings = [f for f in out.get("firings") or () if f.get("outcome") != "applied"]
            if not firings:
                return
            findings = self._findings(out)
            msgs = {f.get("kind"): f.get("message") for f in findings}
            usd = {f.get("kind"): f.get("usd") for f in findings}
            if poll is not None and poll.get("rule_id") and poll.get("message"):
                msgs[poll["rule_id"]] = poll["message"]
            self.runner.submit(out.get("actions"), firings, {**ctx, "messages": msgs, "usd": usd})
        except Exception as e:
            logger.warning("rule actions not run: %s", _err(e))

    # ── after the response ──
    def after(self, usage: Any, *, request_id: Optional[str] = None, run_id: Optional[str] = None,
              root_run_id: Optional[str] = None, model: Optional[str] = None, content: Any = None,
              family: str = "anthropic") -> Optional[dict]:
        """A response's usage (spend, cache state, after_response rules) and the tool calls in its `content`
        (response content blocks: dicts or SDK objects; `family` `openai_chat`: the reply's `choices`, whose
        `message.tool_calls` are noted; `openai_responses`: the Response object, whose function calls are noted and
        whose provider-executed built-in calls count as one call each, RA38). Releases the request. Returns the engine's outcome (with
        `tool_calls`), or None without a run or on an engine error."""
        if not run_id:
            return None
        root = root_run_id or run_id
        ctx = {"run_id": run_id, "root_run_id": root, "request_id": request_id or "", "model": model,
               "client": self.client, "usage": _usage_dict(usage), "content": _content_of(content, family),
               "now": float(self._clock())}
        if family != "anthropic":
            ctx["family"] = family
        out = None
        try:
            out = json.loads(self.engine.after_response(_dumps(ctx)))
            rec = {"run_id": run_id, "root_run_id": root, "request_id": request_id}
            self._record(out, rec)
            for t in out.get("tool_calls") or ():
                self._record(t, rec)
        except Exception as e:
            logger.warning("guard usage not recorded: %s", _err(e))
        finally:
            if request_id:
                self.done(run_id, root, request_id)
        return out

    def done(self, run_id: str, root_run_id: Optional[str], request_id: str) -> None:
        """A request ended (with or without usage: stream, error, block): its slot and pending check are released."""
        try:
            self.engine.request_done(run_id, root_run_id or run_id, request_id)
        except Exception as e:
            logger.warning("guard release failed: %s", _err(e))

    # ── tick ──
    def start_tick(self, interval_s: float = 30.0) -> Callable[[], None]:
        """Runs the engine's tick every `interval_s` on a daemon thread, so `on: tick` rules (e.g. the
        idle-warm-cache template) fire. Returns stop(). No thread exists unless this is called."""
        if (isinstance(interval_s, bool) or not isinstance(interval_s, (int, float))
                or not math.isfinite(interval_s) or interval_s <= 0):
            raise ValueError("interval_s must be a positive, finite number of seconds")
        stop_ev = threading.Event()

        def loop() -> None:
            while not stop_ev.wait(interval_s):
                try:
                    self._record(json.loads(self.engine.tick(float(self._clock()))),
                                 {"run_id": None, "root_run_id": None, "request_id": None})
                except Exception as e:
                    logger.warning("guard tick failed: %s", _err(e))

        t = threading.Thread(target=loop, name="cc-rule-tick", daemon=True)

        def stop() -> None:
            stop_ev.set()
            if t is not threading.current_thread():
                t.join(timeout=5)
            with self._tick_lock:
                if stop in self._tick_threads:
                    self._tick_threads.remove(stop)

        with self._tick_lock:
            self._tick_threads.append(stop)
        t.start()
        return stop

    def notices(self) -> list:
        """Latest status-line notices, newest first: [{rule, message, at}]."""
        return self.runner.notices()

    def close(self) -> None:
        """Stop the tick threads, flush queued record/notify work (up to 5 s) and stop the runner's threads.
        Create one guard per process and close it on shutdown."""
        for stop in list(self._tick_threads):
            stop()
        self.runner.flush(5.0)
        self.runner.stop(timeout=5.0)
