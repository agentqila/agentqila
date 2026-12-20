"""Rubric LLM judges for outcome evaluation (plan 2026-11-07, Task 5).

Judging sends content to a model, so it sits behind a gate that runs BEFORE any socket is opened:

1. `judge_gate`: Sealed mode never judges; the workspace must have opted in (`eval.judge_content = on`, default off);
   a client profile with content storage off narrows further.
2. Every text (input, output, reference, context) is scrubbed by the Rust privacy core
   (`_core.privacy_protect`, mode standard: secrets become `[REDACTED_SECRET_n]`, PII becomes `[KIND_n]`). If the
   scrub cannot run, nothing is sent (fail closed).

There is no default judge model and no baked-in key: a `HttpJudge` needs an explicit model, and a key only through
the NAME of an environment variable. The recommended route is a base URL that is the proxy, so the spend lands in
`cc_llm_usage` (`x-cc-harness: eval-judge`) and in that workspace's budgets. Parsing a reply into a score is Rust
(`eval_op("parse_rubric")`); this module never turns text into a number.
"""
from __future__ import annotations

import json
import math
import os
import time
import urllib.error
import urllib.request

from context_compiler import eval_net
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Protocol, Sequence

from context_compiler import _core

RUBRIC_DIR = Path(__file__).parent / "eval_rubrics"
HARNESS_HEADER = "eval-judge"
OPT_IN_SETTING = "eval.judge_content"
RETRY_STATUSES = (429, 500, 502, 503, 529)
MAX_ATTEMPTS = 5
#: Total seconds one judge call may take across its retries (5 x 60 s of timeouts must not add up).
ITEM_BUDGET_S = 90.0


class JudgeRefused(Exception):
    """Judging was refused before anything was sent. `code` is stable and content-free."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True)
class Rubric:
    id: str
    version: int
    prompt: str
    scale: str = "1-5"
    requires_expected: bool = False
    tool_calls: str = ""  # the redacted tool calls a judge definition may read (`{tool_calls}`); empty for every other rubric

    def render(self, *, input: str, output: str, expected: str = "", context: Sequence[str] = ()) -> str:
        """Fill the placeholders in ONE pass (a value that itself contains `{expected}` is not re-expanded)."""
        values = {"input": input, "output": output, "expected": expected, "context": "\n---\n".join(context), "tool_calls": self.tool_calls}
        out, i = [], 0
        while i < len(self.prompt):
            if self.prompt[i] == "{":
                j = self.prompt.find("}", i)
                key = self.prompt[i + 1:j] if j > i else ""
                if key in values:
                    out.append(values[key])
                    i = j + 1
                    continue
            out.append(self.prompt[i])
            i += 1
        return "".join(out)


def load_rubric(rubric_id: str, directory: Optional[Path] = None) -> Rubric:
    path = (directory or RUBRIC_DIR) / f"{rubric_id}.json"
    if not path.is_file() or Path(rubric_id).name != rubric_id:
        raise ValueError(f"unknown rubric '{rubric_id}'")
    d = json.loads(path.read_text(encoding="utf-8"))
    return Rubric(d["id"], int(d["version"]), d["prompt"], d.get("scale", "1-5"), bool(d.get("requires_expected", False)))


@dataclass
class JudgeReply:
    raw: str
    rubric_id: str = ""
    rubric_version: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    cost_known: bool = False
    latency_ms: float = 0.0
    secrets_redacted: int = 0
    #: content-free code when no reply text was obtained (`http_500`, `network`, ...); the score is then unscored
    error: Optional[str] = None
    #: the provider's own call receipt (empty for a stub or a provider that reports none): response id, the model the
    #: provider says answered, and its creation time when it reports one. Parity evidence only; never the reply text.
    response_id: str = ""
    response_model: str = ""
    response_at: str = ""


class RubricJudge(Protocol):
    name: str
    provider: str
    live: bool

    def score(self, rubric: Rubric, *, input: str, output: str, expected: str = "",
              context: Sequence[str] = ()) -> JudgeReply: ...


# --------------------------------------------------------------------------- the privacy gate

@dataclass(frozen=True)
class JudgePolicy:
    """The facts the gate decides on, taken from the workspace and the client profile of what is being judged."""
    workspace_settings: dict = field(default_factory=dict)
    privacy_mode: str = "standard"
    client_limits: dict = field(default_factory=dict)


def judge_gate(workspace_settings: dict, privacy_mode: str, client_limits: dict) -> None:
    """Raise JudgeRefused unless content may be sent to a judge. Sealed first, then the workspace opt-in, then the
    client profile; an unknown mode is refused (fail closed)."""
    if privacy_mode == "sealed":
        raise JudgeRefused("judge_refused_sealed", "Sealed mode never sends content to a judge")
    if privacy_mode not in ("standard", "encrypted"):
        raise JudgeRefused("judge_refused_mode", f"privacy mode '{privacy_mode}' is not recognised")
    if str((workspace_settings or {}).get(OPT_IN_SETTING, "off")).strip().lower() != "on":
        raise JudgeRefused("judge_content_off", f"set {OPT_IN_SETTING}=on to let this workspace send content to a judge")
    if (client_limits or {}).get("store_content") is False:
        raise JudgeRefused("client_store_content_off", "this client profile does not store content, so it is not judged")


def scrub(text: str) -> tuple[str, int]:
    """(text safe to send, secrets replaced). Raises JudgeRefused if the Rust privacy core cannot run."""
    if not text:
        return text, 0
    try:
        out, _mode, _pairs, secrets, _restorable = _core.privacy_protect(text, "standard", None, None)
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        raise JudgeRefused("secret_guard_unavailable", "the secret guard could not scan this text") from e
    return out, int(secrets)


# --------------------------------------------------------------------------- judges

class StubRubricJudge:
    """Deterministic, offline: 5 when the output equals the reference, 3 when it contains it (or, with no reference,
    when it is not empty), else 1. For tests and dry runs; it says nothing about quality."""
    name = "stub"
    provider = "stub"
    live = False

    def score(self, rubric: Rubric, *, input: str, output: str, expected: str = "",
              context: Sequence[str] = ()) -> JudgeReply:
        if rubric.id == "faithfulness_claims":
            claims = [c.strip() + "." for c in output.split(".") if c.strip()]
            return JudgeReply(json.dumps({"claims": claims}), rubric.id, rubric.version, cost_known=True)
        if rubric.id == "claim_support":
            hit = any(input.strip().rstrip(".").lower() in c.lower() for c in context)
            return JudgeReply(json.dumps({"verdict": "supported" if hit else "not_found", "reason": "stub"}), rubric.id,
                              rubric.version, cost_known=True)
        if rubric.id == "context_relevance":
            words = [w for w in input.lower().split() if len(w) > 3]
            s = 5 if words and any(w in " ".join(context).lower() for w in words) else 1
            return JudgeReply(json.dumps({"score": s, "reason": "stub"}), rubric.id, rubric.version, cost_known=True)
        if expected:
            s = 5 if output.strip() == expected.strip() else 3 if expected.strip().lower() in output.lower() else 1
        else:
            s = 3 if output.strip() else 1
        return JudgeReply(json.dumps({"score": s, "reason": "stub"}), rubric.id, rubric.version, cost_known=True)


def _join(base_url: str, tail: str) -> str:
    base = base_url.rstrip("/")
    return f"{base}/{tail}" if base.endswith("/v1") else f"{base}/v1/{tail}"


KEY_ENV_REFUSED = "credential_reference_not_allowed"


def key_env_allowed(name: Any) -> bool:
    """Whether a judge key may be read from this variable under Rust's model-credential rule (`CC_MODEL_SECRET_<NAME>`,
    or a name the operator listed in CC_MODEL_ENV_ALLOW; never one of the install's own variables)."""
    try:
        return isinstance(name, str) and bool(name) and bool(_core.eval_judging_validate("judge_key_env", name)[0])
    except Exception:  # noqa: BLE001 - a core that cannot decide allows nothing
        return False


def _operator_listed(url: str) -> Optional[str]:
    """The address of a judge URL that `eval_net` refused but the model-endpoint rule allows: on a shared install, a
    loopback or private host or range the operator listed in CC_MODEL_ENDPOINT_ALLOW (decided in Rust, the rule
    model-connection Test and Discover follow; `models_store.endpoint_pin`). None when it does not cover the URL."""
    if not os.environ.get("CC_MODEL_ENDPOINT_ALLOW", "").strip():
        return None  # no operator list: the judge keeps eval_net's rule exactly
    try:
        from context_compiler import models_store
        return models_store.endpoint_pin(url)
    except Exception:  # noqa: BLE001 - refused, or no core to decide: not listed
        return None


class InvalidPrice(ValueError):
    """A token price that is not a finite number, or is negative (`code` is `invalid_price`)."""
    code = "invalid_price"


class HttpJudge:
    """OpenAI-compatible (`api="openai"`) or Anthropic Messages (`api="anthropic"`) judge on a configurable base URL.
    `transport` (keyword-only) is TEST-ONLY: it replaces the network round trip and so skips `eval_net` by design. Prices
    must be finite and not negative (`InvalidPrice`); a price of 0 is allowed here for a LOCAL judge that costs nothing,
    but `eval_parity.run_live` and `eval parity --live` require both prices above zero. No default model; the key is read from the environment variable NAMED by `api_key_env` (empty for a local judge).

    WHO NAMED THE KEY VARIABLE decides `key_env_rule`. A name that can arrive from the dashboard, an API call or a
    stored record (a setting, a model connection) MUST be built with `key_env_rule=True`: the name is then held to the
    model-credential rule and refused with `credential_reference_not_allowed` before anything is read, so it can never
    name one of the install's own secrets. The default (False) is for a name only the OPERATOR can set, and is
    operator-trusted: the command line (`agentqila eval --judge-key-env`), the process environment
    (`CC_EVAL_JUDGE_KEY_ENV` of application evaluation) and the proxy's own configuration file
    (`prompt_scoring.readiness_judge.api_key_env` in cc.config.json)."""
    live = True

    def __init__(self, *, api: str, base_url: str, model: str, policy: JudgePolicy, api_key_env: str = "",
                 timeout: float = 60.0, price_in: float = 0.0, price_out: float = 0.0, max_tokens: int = 512,
                 sleep: Callable[[float], None] = time.sleep, environ: Optional[dict] = None,
                 clock: Callable[[], float] = time.monotonic, item_budget_s: float = ITEM_BUDGET_S,
                 key_env_rule: bool = False, transport: Optional[Callable[[urllib.request.Request, float], bytes]] = None):
        if api not in ("openai", "anthropic"):
            raise ValueError("api must be 'openai' or 'anthropic'")
        if not base_url or not model:
            raise ValueError("HttpJudge needs an explicit base_url and model (there is no default judge)")
        if api_key_env and key_env_rule and not key_env_allowed(api_key_env):
            raise ValueError(KEY_ENV_REFUSED)  # before the environment is read
        try:
            eval_net.check_url(base_url)  # http(s) only, never link-local or a metadata service
        except eval_net.NetRefused:
            if _operator_listed(base_url) is None:
                raise
        env = os.environ if environ is None else environ
        key = env.get(api_key_env, "") if api_key_env else ""
        if api_key_env and not key:
            raise ValueError(f"environment variable {api_key_env} is empty")
        self.api, self.base_url, self.name, self.provider = api, base_url, model, api
        #: replaces the network round trip (tests inject a fake provider); None means the hardened `eval_net` fetch
        self._transport = transport
        for pr in (price_in, price_out):
            if isinstance(pr, bool) or not isinstance(pr, (int, float)) or not math.isfinite(pr) or pr < 0:
                raise InvalidPrice("invalid_price: token prices must be finite numbers, zero or more (a negative or NaN price would break the spend cap)")
        self._key, self._timeout, self._price, self._max_tokens = key, timeout, (price_in, price_out), max_tokens
        self._sleep, self.policy = sleep, policy
        self.priced = any(self._price)
        self._clock, self._budget = clock, item_budget_s

    def estimate_cost(self, prompt_chars: int) -> float:
        """Upper estimate of one call, in dollars, for the spend reservation and the live-parity ceiling. Input is bounded
        at one token per TWO characters (rounded up): chars/3 is not a bound for CJK text, code or JSON, which can run
        near one token per character; `max_tokens` output tokens are priced at the output price. The dollar figure is
        rounded UP to a micro-dollar. 0.0 when no prices were given. A retried call that failed is not charged (providers
        do not bill 429/5xx replies)."""
        raw = math.ceil(max(prompt_chars, 0) / 2) * self._price[0] + self._max_tokens * self._price[1]
        return math.ceil(raw * 1e6 - 1e-9) / 1e6

    # -- request ---------------------------------------------------------------------------------
    def _request(self, prompt: str) -> urllib.request.Request:
        headers = {"content-type": "application/json", "x-cc-harness": HARNESS_HEADER}
        if self.api == "openai":
            url = _join(self.base_url, "chat/completions")
            body = {"model": self.name, "max_tokens": self._max_tokens, "temperature": 0,
                    "messages": [{"role": "user", "content": prompt}]}
            if self._key:
                headers["authorization"] = f"Bearer {self._key}"
        else:
            url = _join(self.base_url, "messages")
            body = {"model": self.name, "max_tokens": self._max_tokens,
                    "messages": [{"role": "user", "content": prompt}]}
            headers["anthropic-version"] = "2023-06-01"
            if self._key:
                headers["x-api-key"] = self._key
        return urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")

    @staticmethod
    def _fetch(req: urllib.request.Request, timeout: float) -> bytes:
        """`eval_net.fetch`; a URL it refuses is sent only when the operator's model-endpoint list covers it, pinned to
        the address that list was checked against (no second lookup; the every-mode rules still apply to it)."""
        try:
            return eval_net.fetch(req, timeout)
        except eval_net.NetRefused:
            pin = _operator_listed(req.full_url)
            if pin is None:
                raise
        return eval_net.fetch(req, timeout, pinned=[pin])

    def _send(self, req: urllib.request.Request) -> tuple[Optional[dict], Optional[str]]:
        """(parsed reply, None) or (None, error code). Transient statuses and network drops are retried with backoff,
        as `quality_ab.AnthropicProvider._post` does."""
        delay, err = 1.0, "network"
        deadline = self._clock() + self._budget
        for attempt in range(MAX_ATTEMPTS):
            left = deadline - self._clock()
            if left <= 0:
                return None, "time_budget"
            try:
                return json.loads((self._transport or self._fetch)(req, min(self._timeout, left))), None
            except eval_net.NetRefused:
                return None, "url_refused"
            except eval_net.NetError as e:
                return None, e.code
            except urllib.error.HTTPError as e:
                err = f"http_{e.code}"
                if e.code not in RETRY_STATUSES:
                    return None, err
            except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
                err = "network"
            except ValueError:
                return None, "bad_json"
            if attempt < MAX_ATTEMPTS - 1:
                if self._clock() + delay >= deadline:
                    return None, "time_budget"
                self._sleep(delay)
                delay = min(delay * 2, 20.0)
        return None, err

    def _text_and_usage(self, d: dict) -> tuple[str, int, int]:
        u = d.get("usage") or {}
        if self.api == "openai":
            msg = ((d.get("choices") or [{}])[0].get("message") or {}).get("content")
            return (msg if isinstance(msg, str) else ""), int(u.get("prompt_tokens", 0)), int(u.get("completion_tokens", 0))
        text = "".join(b.get("text", "") for b in d.get("content", []) if isinstance(b, dict) and b.get("type") == "text")
        return text, int(u.get("input_tokens", 0)), int(u.get("output_tokens", 0))

    def score(self, rubric: Rubric, *, input: str, output: str, expected: str = "",
              context: Sequence[str] = ()) -> JudgeReply:
        judge_gate(self.policy.workspace_settings, self.policy.privacy_mode, self.policy.client_limits)  # before any socket
        redacted = 0
        safe = []
        for t in (input, output, expected, *context):
            s, n = scrub(t)
            safe.append(s)
            redacted += n
        prompt = rubric.render(input=safe[0], output=safe[1], expected=safe[2], context=safe[3:])
        t0 = time.time()
        d, err = self._send(self._request(prompt))
        latency = (time.time() - t0) * 1000
        if d is None:
            return JudgeReply("", rubric.id, rubric.version, latency_ms=latency, secrets_redacted=redacted, error=err)
        text, ti, to = self._text_and_usage(d)
        priced = any(self._price)
        rid, rmodel, rat = d.get("id"), d.get("model"), d.get("created")
        return JudgeReply(text, rubric.id, rubric.version, ti, to, ti * self._price[0] + to * self._price[1], priced,
                          latency, redacted,
                          response_id=rid if isinstance(rid, str) else "", response_model=rmodel if isinstance(rmodel, str) else "",
                          response_at=str(rat) if isinstance(rat, (int, float, str)) and not isinstance(rat, bool) else "")
