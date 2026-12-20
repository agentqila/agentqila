"""Cache-miss guard: a thin host over the Rust `CacheGuard` (cc_rules::cache_guard).

Rust predicts the miss, names the cause, prices it and decides (warn / block / revert / confirmed). This module reads
the environment, calls it with the request bytes, and maps the outcome to the proxy's trace step, the refusal and the
content-free row for cc_cache_misses. Fail open: an error is a skipped step and the request goes out unchanged.

  CC_CACHE_MISS_ACTION     warn (default) | off | block_above_usd=N
  CC_CACHE_MISS_ALERT_USD  raise a guard event at or above this extra cost (default 1.0)
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Optional

from context_compiler import _core
from context_compiler.cost_tracker import DEFAULT_PRICING, MODEL_PRICING

logger = logging.getLogger("context_compiler.cache_guard")

ACTION_ENV = "CC_CACHE_MISS_ACTION"
ALERT_ENV = "CC_CACHE_MISS_ALERT_USD"
CONFIRM_HEADER = "X-CC-Confirm-Cache-Miss"
#: The fixed error code and status of a block.
BLOCK_CODE = "cache_miss_cost"
BLOCK_STATUS = 409
CAUSES = ("ours", "system_changed", "tools_changed", "model_changed", "ttl_expired", "history_edited",
          "breakpoint_moved", "first_request", "unknown")
#: Rust action -> the trace step's action.
STEP_ACTION = {"blocked": "blocked", "warned": "applied", "confirmed": "applied", "reverted": "applied",
               "kept": "applied", "allowed": "skipped", "off": "skipped", "none": "passed"}


def _prices_json() -> str:
    return json.dumps({"models": [[k, v] for k, v in MODEL_PRICING.items()], "default": DEFAULT_PRICING})


class Outcome(dict):
    """The Rust outcome (a dict of codes and numbers) with the mapping the proxy needs."""

    @property
    def blocked(self) -> bool:
        return self.get("action") == "blocked"

    @property
    def revert(self) -> bool:
        return bool(self.get("revert"))

    @property
    def predicted(self) -> bool:
        return bool(self.get("predicted"))

    @property
    def step_action(self) -> str:
        return STEP_ACTION.get(self.get("action") or "none", "passed")

    @property
    def note(self) -> str:
        cause = self.get("cause") or ""
        usd = self.get("est_usd")
        cost = f"extra ≈${usd:.2f}" if usd is not None else "extra cost unknown (model not priced)"
        tok = f"{int(self.get('prefix_tokens') or 0):,} tokens"
        verb = {"reverted": "original prefix sent instead", "kept": "recorded (not changed)",
                "blocked": "blocked: confirm to proceed", "confirmed": "confirmed by the caller",
                "warned": "warned", "allowed": "first request", "off": "guard off"}.get(self.get("action"), "")
        return f"predicted miss ({cause}): {tok}, {cost}; {verb}"

    def detail(self) -> dict:
        keys = ("cause", "action", "prefix_tokens", "tokens_estimated", "est_usd", "priced", "alert", "gap_s",
                "ttl_s", "ttl_1h", "policy")
        return {k: self.get(k) for k in keys}

    def row(self, run_id: Optional[str], root_run_id: Optional[str], request_id: Optional[str], conv: str,
            model: str) -> dict:
        """The cc_cache_misses row: ids, cause, numbers; never content."""
        return {"run_id": run_id, "root_run_id": root_run_id, "request_id": request_id, "conversation_id": conv,
                "model": model, "cause": self.get("cause"), "action": self.get("action"),
                "prefix_tokens": int(self.get("prefix_tokens") or 0), "est_usd": self.get("est_usd"),
                "priced": bool(self.get("priced")), "ttl_1h": bool(self.get("ttl_1h"))}


class CacheMissGuard:
    """One per proxy process."""

    def __init__(self, action: Optional[str] = None, alert_usd: Optional[float] = None):
        raw = os.environ.get(ACTION_ENV, "") if action is None else action
        self.config_error = ""
        try:
            alert = float(os.environ.get(ALERT_ENV, "") or 1.0) if alert_usd is None else float(alert_usd)
        except ValueError:
            alert, self.config_error = 1.0, f"{ALERT_ENV} is not a number"
        try:
            self._core = _core.CacheGuard(raw, alert, _prices_json())
        except ValueError as e:  # a bad setting never turns the guard into a blocker
            self.config_error = f"{ACTION_ENV}: {e}; using warn"
            logger.warning(self.config_error)
            self._core = _core.CacheGuard("warn", alert, _prices_json())

    @property
    def policy(self) -> str:
        return self._core.policy()

    def check(self, conv: str, sent: bytes, orig: Optional[bytes] = None, confirmed: bool = False,
              can_revert: bool = False, now: Optional[float] = None) -> Optional[Outcome]:
        """The outcome for the request about to be forwarded; None when the check failed (fail open)."""
        try:
            return Outcome(json.loads(self._core.check(conv, time.time() if now is None else now, sent, orig,
                                                       confirmed, can_revert)))
        except BaseException as e:  # a pyo3 PanicException is a BaseException
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            logger.warning("cache guard check failed, forwarding normally: %s", type(e).__name__)
            return None

    def stale_signal(self, conv: str, data: Any, now: Optional[float] = None) -> dict:
        """The cache state of the request as it will be sent (read only; Rust): {state: cold|warm|unknown, cause,
        from_piece, prefix_tokens, read_price, write_price, priced}. The stale-result truncation step acts on this,
        so the step and the miss guard never disagree about whether the cache is warm."""
        body = data if isinstance(data, (bytes, bytearray)) else json.dumps(data, separators=(",", ":")).encode()
        return json.loads(self._core.stale_signal(str(conv or ""), bytes(body), time.time() if now is None else now))

    def commit(self, conv: str) -> None:
        try:
            self._core.commit(conv)
        except Exception as e:
            logger.debug("cache guard commit failed: %s", type(e).__name__)

    def abandon(self, conv: str) -> None:
        try:
            self._core.abandon(conv)
        except Exception:
            pass

    def observe_usage(self, conv: str, model: str, read: int, write: int, write_1h: int = 0) -> Optional[dict]:
        """A response's usage: the miss it showed that was not predicted (cause `unknown`), if any."""
        try:
            got = self._core.observe_usage(conv, model, int(read or 0), int(write or 0), int(write_1h or 0))
            return json.loads(got) if got else None
        except Exception as e:
            logger.debug("cache guard usage not observed: %s", type(e).__name__)
            return None

    def stats(self) -> dict:
        try:
            return {**json.loads(self._core.stats()), "policy": self.policy}
        except Exception:
            return {}


def refusal_message(cause: str, usd: float, limit: float) -> str:
    return _core.CacheGuard.refusal_message(cause, float(usd), float(limit))


def confirmed(headers: Any) -> bool:
    """The caller sent `X-CC-Confirm-Cache-Miss: 1` (headers: a mapping or an iterable of pairs)."""
    items = headers.items() if hasattr(headers, "items") else headers
    return any(str(k).lower() == CONFIRM_HEADER.lower() and str(v).strip() == "1" for k, v in items)
