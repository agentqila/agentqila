"""Warn async evaluation (task readiness R3, plan B5/B6/B8): off the request path, never injects anything.

One `Evaluator.assess` call per queued instruction version. In order:

1. Privacy: Sealed (or an unrecognised mode) sends nothing to any evaluator: verdict `unavailable`, reason
   `privacy_profile`. A remote destination (an HttpJudge, or a Decider/Ollama URL that is not loopback) also needs
   `eval_judge.judge_gate` (workspace opt-in, client profile content storage) and the Rust scrub.
2. Breaker (shared, B8): after a failure the evaluator is not called for 600 s, doubling to 7200 s; status
   `skipped_breaker`.
3. Budget (O2): a daily cost cap per workspace for priced evaluators; status `skipped_budget`.
4. The call: `eval_judge.HttpJudge` with the `task_readiness` rubric (reply parsed in Rust,
   `_core.readiness_parse_reply`), else the existing local Decider + Ollama (`AskFirst.judge`, tokens and cost 0).

Supersession: the request path notes each conversation's latest instruction (`Supersession.note`); a queued job for
an older one is finished as `obsolete` without a call. The flag `agent_acted_before_result` compares the time the
request was let through (it is never held in Warn async) with the completion time."""
from __future__ import annotations

import collections
import copy
import datetime
import ipaddress
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import urlparse

from context_compiler import eval_judge as ej
from context_compiler._core import prompt_version, readiness_parse_reply

COOLDOWN_S = 600.0
COOLDOWN_MAX_S = 7200.0
RUBRIC_ID = "task_readiness"
OBSOLETE = "obsolete"


@dataclass
class Assessment:
    verdict: str = "unavailable"
    status: str = "done"
    reason_codes: list = field(default_factory=list)
    questions: list = field(default_factory=list)
    destination: str = "local"
    model: Optional[str] = None
    config_id: Optional[str] = None
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    error: Optional[str] = None
    #: the AskFirst verdict when the local path ran (for the cc_ask_first_events history row), else None
    ask_verdict: object = None


class Breaker:
    """Shared evaluator breaker: closed until a failure, then open for a cooldown that doubles up to the max. When the
    cooldown ends it is half-open: one probe call is admitted, and the others are refused until that probe reports
    success (closed) or failure (open again, doubled)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, base_s: float = COOLDOWN_S,
                 max_s: float = COOLDOWN_MAX_S):
        self._clock, self._base, self._max = clock, base_s, max_s
        self._until, self._next = 0.0, base_s
        self._open = False  # a failure was seen and no success since
        self._probing = False
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            if not self._open:
                return True
            if self._probing or self._clock() < self._until:
                return False
            self._probing = True
            return True

    def failure(self) -> float:
        with self._lock:
            pause = self._next
            self._until = self._clock() + pause
            self._next = min(pause * 2, self._max)
            self._open, self._probing = True, False
            return pause

    def success(self) -> None:
        with self._lock:
            self._next = self._base
            self._open, self._probing = False, False

    def release(self) -> None:
        """An admitted call that never reached the evaluator (budget, refusal): the probe slot is free again."""
        with self._lock:
            self._probing = False

    def state(self) -> str:
        with self._lock:
            return "half_open" if self._probing else ("open" if self._open else "closed")


def _utc_today() -> str:
    return datetime.datetime.now(datetime.timezone.utc).date().isoformat()


class DailyBudget:
    """Evaluator spend per workspace and UTC day. One instance per proxy (kept across evaluator rebuilds), seeded at
    start from today's cc_readiness rows (`seed`). `reserve` checks and books an estimate in one step; `settle`
    replaces the estimate with the real cost."""

    def __init__(self, cap_usd: float, today: Callable[[], str] = _utc_today):
        self.cap, self._today = float(cap_usd), today
        self._spent: dict = {}
        self._lock = threading.Lock()

    def reserve(self, workspace: str, estimate: float) -> bool:
        with self._lock:
            k = (workspace, self._today())
            have = self._spent.get(k, 0.0)
            if have + float(estimate or 0.0) > self.cap:
                return False
            self._spent[k] = have + float(estimate or 0.0)
            return True

    def settle(self, workspace: str, estimate: float, actual: float) -> None:
        with self._lock:
            k = (workspace, self._today())
            self._spent[k] = max(0.0, self._spent.get(k, 0.0) - float(estimate or 0.0) + float(actual or 0.0))

    def seed(self, spent: dict) -> None:
        """{workspace: USD spent today} from the store (never lowers what is already booked in memory)."""
        with self._lock:
            day = self._today()
            for ws, usd in (spent or {}).items():
                k = (ws, day)
                self._spent[k] = max(self._spent.get(k, 0.0), float(usd or 0.0))


class Supersession:
    """Each conversation's latest instruction (key, version), noted on the request path (a dict write)."""

    def __init__(self, cap: int = 10_000):
        self._latest: collections.OrderedDict = collections.OrderedDict()
        self._cap = cap
        self._lock = threading.Lock()

    def note(self, conversation: str, token: tuple) -> None:
        with self._lock:
            self._latest[conversation] = token
            self._latest.move_to_end(conversation)
            while len(self._latest) > self._cap:  # least recently used first
                self._latest.popitem(last=False)

    def is_current(self, conversation: str, token: tuple) -> bool:
        with self._lock:
            return self._latest.get(conversation, token) == token


class Activity:
    """Per-conversation request counter: an instruction's job notes the count when it is queued; any later request
    of the same conversation (the agent's next step: a tool result, a follow-up) means the agent acted."""

    def __init__(self, cap: int = 10_000):
        self._n: collections.OrderedDict = collections.OrderedDict()
        self._cap = cap
        self._lock = threading.Lock()

    def note(self, conversation: str) -> int:
        with self._lock:
            self._n[conversation] = self._n.get(conversation, 0) + 1
            self._n.move_to_end(conversation)
            while len(self._n) > self._cap:  # least recently used first; an evicted one restarts (unknown)
                self._n.popitem(last=False)
            return self._n[conversation]

    def acted_since(self, conversation: str, seq: int):
        """True when a later request of the conversation was seen; None (unknown) otherwise."""
        with self._lock:
            return True if self._n.get(conversation, 0) > seq else None


def is_loopback(url: str) -> bool:
    """Strict: the literal name `localhost` (RFC 6761, resolved locally), 127.0.0.0/8 or ::1. Not 0.0.0.0, not an
    IPv4-mapped address, not any other name."""
    host = (urlparse(url).hostname or "").lower()
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.version == 6:
        return ip == ipaddress.IPv6Address("::1")
    return ip in ipaddress.IPv4Network("127.0.0.0/8")


def _internal_ip(ip) -> bool:
    if getattr(ip, "ipv4_mapped", None) is not None:
        return True
    if ip.is_loopback:
        return False  # loopback is the proxy or a local judge, never "internal" here
    return ip.is_link_local or ip.is_private or ip.is_unspecified or ip.is_reserved or ip.is_multicast


def private_or_internal(url: str) -> bool:
    """True for a link-local or metadata, RFC 1918, unique-local, unspecified, reserved, multicast or IPv4-mapped
    host. A literal is checked as written (a trailing dot stripped); a name is resolved now and refused when ANY of
    its addresses is internal, or when it does not resolve (fail closed). Checked when the judge is built (start or
    reload), so a name that is re-pointed later is not re-checked until then."""
    import socket
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    if not host:
        return True
    if host == "localhost":
        return False
    try:
        return _internal_ip(ipaddress.ip_address(host))
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return True
    for info in infos:
        try:
            if _internal_ip(ipaddress.ip_address(info[4][0].split("%")[0])):
                return True
        except ValueError:
            return True
    return False


class Evaluator:
    def __init__(self, cfg, ask_first=None, http_judge=None, breaker: Optional[Breaker] = None,
                 budget: Optional[DailyBudget] = None):
        self.cfg, self.ask_first, self.http = cfg, ask_first, http_judge
        self.breaker = breaker or Breaker()
        self.budget = budget or DailyBudget(getattr(cfg, "readiness_daily_cap_usd", 1.0))
        rj = getattr(cfg, "readiness_judge", None) or {}
        self.judge_content = str(rj.get("judge_content", "off"))
        if http_judge is not None:
            host = urlparse(http_judge.base_url).hostname or ""
            self.destination = "proxy" if is_loopback(http_judge.base_url) else f"remote:{host}"
            self.model = http_judge.name
        else:
            remote = [u for u in (cfg.judge_url, cfg.decider_url) if not is_loopback(u)]
            self.destination = f"remote:{urlparse(remote[0]).hostname}" if remote else "local"
            self.model = getattr(getattr(ask_first, "judge_model", None), "model", None) or cfg.judge_model
        self.config_id = self._config_id()

    def _config_id(self) -> str:
        """Hash of (rubric/system prompt version, model, destination, context fields): the model alone is not the
        config (B3). Rust hash (`prompt_version`)."""
        rubric = f"{RUBRIC_ID}@1" if self.http is not None else "ask_first@decider+ollama"
        return json.loads(prompt_version("readiness_config",
                                         f"{rubric}\0{self.model}\0{self.destination}\0instruction,tools,prev"))["hash"]

    def _base(self, **kw) -> Assessment:
        return Assessment(destination=self.destination, model=self.model, config_id=self.config_id, **kw)

    def assess(self, text: str, prev: str = "", tools=(), *, privacy_mode: str = "standard",
               client_limits: Optional[dict] = None, workspace: str = "") -> Assessment:
        limits = dict(client_limits or {})  # per call: never stored on the shared evaluator
        if privacy_mode not in ("standard", "encrypted"):
            return self._base(reason_codes=["privacy_profile"])
        remote = self.destination != "local"
        if remote:
            try:
                ej.judge_gate({ej.OPT_IN_SETTING: self.judge_content}, privacy_mode, limits)
            except ej.JudgeRefused as e:
                return self._base(reason_codes=["privacy_profile"], error=e.code)
        if not self.breaker.allow():
            return self._base(status="skipped_breaker")
        if self.http is not None:
            return self._assess_http(text, prev, tools, workspace, privacy_mode, limits)
        if remote:  # a remote Decider/Ollama URL gets scrubbed text only
            try:
                text, _ = ej.scrub(text)
                prev, _ = ej.scrub(prev)
            except ej.JudgeRefused as e:
                self.breaker.release()
                return self._base(reason_codes=["privacy_profile"], error=e.code)
        return self._assess_local(text, prev)

    def _assess_local(self, text: str, prev: str) -> Assessment:
        v = self.ask_first.judge(text, prev, inline=False)
        if v.action == "error":
            self.breaker.failure()
            return self._base(latency_ms=v.latency_ms, error="judge_unavailable", ask_verdict=v)
        self.breaker.success()
        verdict = "needs_clarification" if v.action == "would_ask" else "ready"
        return self._base(verdict=verdict, questions=list(v.questions)[:3] if verdict != "ready" else [],
                          latency_ms=v.latency_ms, ask_verdict=v)

    def _assess_http(self, text: str, prev: str, tools, workspace: str, privacy_mode: str,
                     limits: dict) -> Assessment:
        # Minimal context (B5): the instruction, JSON-escaped in the data block, and the tool names as a JSON list
        # with angle brackets escaped (a tool name can never close the block). prev_assistant only for a short
        # reply-to-reply, its last 1000 characters.
        names = json.dumps([str(t) for t in tools]).replace("<", "\\u003c").replace(">", "\\u003e")
        context = [names] if tools else []
        if prev and len(text) < 200:
            context.append("Previous assistant reply (data): " + json.dumps(prev[-1000:]).replace("<", "\\u003c"))
        rubric = ej.load_rubric(RUBRIC_ID)
        estimate = (self.http.estimate_cost(len(rubric.prompt) + len(json.dumps(text)) + sum(len(c) for c in context))
                    if self.http.priced else 0.0)
        if self.http.priced and not self.budget.reserve(workspace, estimate):
            self.breaker.release()
            return self._base(status="skipped_budget")
        judge = copy.copy(self.http)  # this call's policy (privacy mode, client profile); the gate runs in score()
        judge.policy = ej.JudgePolicy({ej.OPT_IN_SETTING: self.judge_content}, privacy_mode, limits)
        try:
            reply = judge.score(rubric, input=json.dumps(text), output="", context=context)
        except ej.JudgeRefused as e:
            self.budget.settle(workspace, estimate, 0.0)
            self.breaker.release()
            return self._base(reason_codes=["privacy_profile"], error=e.code)
        self.budget.settle(workspace, estimate, reply.cost_usd)
        base = dict(tokens_in=reply.tokens_in, tokens_out=reply.tokens_out, cost_usd=reply.cost_usd,
                    latency_ms=reply.latency_ms)
        if reply.error:
            self.breaker.failure()
            return self._base(error=reply.error, **base)
        self.breaker.success()
        p = json.loads(readiness_parse_reply(reply.raw))
        if p["verdict"] == "unavailable":
            return self._base(error=p.get("error"), **base)
        return self._base(verdict=p["verdict"], reason_codes=p["reason_codes"], questions=p["questions"], **base)
