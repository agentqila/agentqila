"""Workspace budgets (C3 R2 slice 4): a thin wrapper over the budget book in Rust (crates/cc-rules/src/budget.rs,
bound as `_core.BudgetBook`). It decides nothing: it sends JSON text, reads the answers, and turns every failure into
a fixed answer that is never an exception.

- `Book.check` always returns a well-formed verdict. When the binding fails (an engine error, a poisoned book or an
  answer that does not read), the verdict is spec 5.2 step 4 with the last loaded fail mode (`open` before any load):
  `allow` / `budget_unknown` or `unavailable` / `budget_unavailable`. Steps 1 and 3 still hold: a workspace the last
  load gave no budget answers `allow` / `no_budget`, and a (workspace, period) this book already answered
  `block` / `budget_exhausted` stays blocked (known exhaustion never fails open). What a book that never loaded a set
  answers, and what a time that is not a finite number means, budget.rs decides (the fail mode, keeping a known
  exhaustion; charge and set_shared refuse such a time); this wrapper only passes a non-number time as NaN.
- Mutators answer `{"ok": True, ...}` or `{"ok": False, "error": <fixed code>}`; `Book.broken` says the binding
  answered `engine_error` (the book is poisoned: the host builds a new one).
"""
from __future__ import annotations

import calendar
import json
import math
import time
from typing import Any, Optional

from context_compiler import _core
from context_compiler import spend as _spend

ENGINE_ERROR = "engine_error"
FAIL_MODES = ("open", "closed")
#: The (action, reason) pairs a verdict can carry (budget.rs, spec 5.2).
PAIRS = {
    ("allow", "no_budget"), ("allow", "within"), ("allow", "budget_unknown"),
    ("warn", "budget_warning"), ("warn", "budget_exceeded"), ("warn", "department_budget_exceeded"),
    ("block", "budget_exhausted"), ("block", "department_budget_exceeded"),
    ("unavailable", "budget_unavailable"),
}
#: Reasons the host reports once per (workspace, period) (`first`).
REPORTED_ONCE = ("budget_warning", "budget_exceeded", "budget_exhausted", "budget_unknown", "budget_unavailable",
                 "department_budget_exceeded")
#: Bound on the remembered `first` keys (a few per budgeted workspace and month).
MAX_REPORTED = 100_000
_STATUS_INTS = ("forecast_micros", "unpriced_requests", "unflushed_micros")


def _int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _finite(v: Any) -> Optional[float]:
    """An amount the binding can take as an integer: a finite int or float (not a bool), else None (structural only;
    rules.js `finite`, the same rule)."""
    if _num(v) and math.isfinite(v):
        return float(v)
    return None


def _time(v: Any) -> float:
    """`now` as the float the binding takes: a number as is, anything else (None, text, a bool) as NaN. budget.rs
    decides what a time that is not a finite number means (rules.js `time`, the same rule)."""
    try:
        return float(v) if _num(v) else math.nan
    except OverflowError:
        return math.inf


def _well_formed(v: Any) -> bool:
    """A verdict as budget.rs writes it: a known (action, reason) pair, ids as text, numbers as numbers."""
    return (isinstance(v, dict) and (v.get("action"), v.get("reason")) in PAIRS
            and isinstance(v.get("workspace"), str) and isinstance(v.get("period"), str)
            and _int(v.get("spent_micros")) and _int(v.get("limit_micros")) and _num(v.get("pct"))
            and _num(v.get("resets_at_s")) and (v.get("stale_s") is None or _num(v.get("stale_s")))
            and isinstance(v.get("first"), bool))


def _well_formed_status(v: Any) -> bool:
    # forecast_micros is null when budget.rs has no time to extrapolate from
    return (_well_formed(v) and all(_int(v.get(k)) for k in _STATUS_INTS if k != "forecast_micros")
            and (v.get("forecast_micros") is None or _int(v.get("forecast_micros")))
            and v.get("enforce") in (None, "warn", "block") and (v.get("warn_pct") is None or _int(v.get("warn_pct"))))


def _text(value: Any) -> Optional[str]:
    """JSON text for a binding argument: a str as is, anything else dumped; None when it cannot be."""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value)
    except (TypeError, ValueError):
        return None


def _decode(raw: Any) -> Any:
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _error(exc: BaseException) -> str:
    return ENGINE_ERROR if isinstance(exc, RuntimeError) else "invalid"


def prices_json() -> str:
    """The current price table (what `Book.set_prices` takes; the same table the dashboard prices usage with)."""
    return _spend.prices_json()


def _period_fallback(now: float) -> dict:
    """period_of without the binding (used only when the binding fails): the UTC calendar month of `now`."""
    try:
        t = time.gmtime(max(0.0, float(now)))
    except (OverflowError, ValueError, TypeError, OSError):
        t = time.gmtime(0)
    y, m = t.tm_year, t.tm_mon
    start = calendar.timegm((y, m, 1, 0, 0, 0))
    end = calendar.timegm((y + 1, 1, 1, 0, 0, 0) if m == 12 else (y, m + 1, 1, 0, 0, 0))
    return {"key": f"{y:04d}-{m:02d}", "start_s": float(start), "end_s": float(end)}


def period_of(now: float) -> dict:
    """The budget period containing `now`: `{key: "YYYY-MM", start_s, end_s}` (UTC calendar month)."""
    try:
        p = _decode(_core.budget_period_of(float(now)))
    except Exception:  # noqa: BLE001 - any binding failure falls back
        p = None
    if isinstance(p, dict) and isinstance(p.get("key"), str) and _num(p.get("start_s")) and _num(p.get("end_s")):
        return p
    return _period_fallback(now)


def forecast_of(spent_micros: int, now: float) -> Optional[int]:
    """The linear run-rate to the end of `now`'s period (micro-dollars); None when the binding fails or refuses the
    time."""
    spent = _finite(spent_micros)
    if spent is None:
        return None
    try:
        out = _core.budget_forecast_of(int(spent), _time(now))
    except Exception:  # noqa: BLE001
        return None
    return out if _int(out) else None


def usd_to_micros(value: Any) -> Optional[int]:
    """A decimal dollar amount as text (`"500.00"`, at most 2 decimals, 0 < amount <= $10,000,000) as micro-dollars;
    None for anything else (budget.rs decides)."""
    if not isinstance(value, str):
        return None
    try:
        out = _core.budget_usd_to_micros(value)
    except Exception:  # noqa: BLE001
        return None
    return out if _int(out) and out > 0 else None


def refusal_message(verdict: Any, workspace_name: str) -> str:
    """The client-facing message for a verdict (built in Rust from ids and numbers and the sanitized name); a fixed
    message naming the reason when the binding fails."""
    reason = verdict.get("reason") if isinstance(verdict, dict) else None
    try:
        text = _text(verdict)
        out = _core.budget_refusal_message(text, str(workspace_name)) if text is not None else None
    except Exception:  # noqa: BLE001
        out = None
    if isinstance(out, str) and out:
        return out
    if reason not in {r for _, r in PAIRS}:
        reason = "budget_unknown"
    return f"AgentQila: {reason}."


def _fallback(workspace: str, now: float, fail: str, budgeted: Optional[bool], exhausted: Optional[dict]) -> dict:
    """Spec 5.2 steps 1, 3 and 4 without the binding."""
    p = period_of(now)
    v = {"workspace": workspace, "period": p["key"], "spent_micros": 0, "limit_micros": 0, "pct": 0.0,
         "resets_at_s": p["end_s"], "stale_s": None, "first": False}
    if exhausted is not None:
        v.update({k: exhausted[k] for k in ("spent_micros", "limit_micros", "pct")})
        v.update(action="block", reason="budget_exhausted")
    elif budgeted is False:
        v.update(action="allow", reason="no_budget")
    elif fail == "closed":
        v.update(action="unavailable", reason="budget_unavailable")
    else:
        v.update(action="allow", reason="budget_unknown")
    return v


def status_of(budget: Optional[dict], spent_micros: int, now: float, fail: str = "open", stale: bool = False) -> dict:
    """Status for pages from a database total (`budget` is `{workspace, limit_usd, warn_pct, enforce}` or None).
    Always a well-formed status: when the binding fails or refuses the budget, the fail-mode answer with null numbers
    (`budget_unknown` / `budget_unavailable`)."""
    fail = fail if fail in FAIL_MODES else "open"
    spent = _finite(spent_micros)
    try:
        out = None if spent is None else _decode(
            _core.budget_status_of(_text(budget) or "", int(spent), _time(now), fail, bool(stale)))
    except Exception:  # noqa: BLE001
        out = None
    if _well_formed_status(out):
        return out
    ws = budget.get("workspace") if isinstance(budget, dict) and isinstance(budget.get("workspace"), str) else ""
    v = _fallback(ws, now, fail, None, None)
    v.update({k: None for k in _STATUS_INTS}, enforce=None, warn_pct=None)
    return v


class Book:
    """One replica's budget book. Never raises: see the module docs for the answers on failure."""

    def __init__(self) -> None:
        self._core = _core.BudgetBook()
        self._fail = "open"
        self._budgeted: Optional[set] = None  # workspaces of the last successful load (None: never loaded)
        self._exhausted: dict = {}  # (workspace, period) -> the block verdict's numbers
        self._reported: set = set()  # (workspace, period, reason) already answered with `first` (core or fallback)
        self.broken = False

    @property
    def fail(self) -> str:
        """The fail mode of the last successful load (`open` before any)."""
        return self._fail

    def carry_reported(self, old: "Book") -> None:
        """Take over what `old` (the book this one replaces) already reported, so `first` stays once per replica and
        (workspace, period, reason) across an engine error and a rebuild."""
        self._reported |= set(old._reported)

    def _first(self, v: dict) -> dict:
        """`first` at most once per (workspace, period, reason) for this book and the ones it replaced, whether the
        core or the fallback answered it."""
        if v.get("first") and v.get("reason") in REPORTED_ONCE:
            key = (v.get("workspace"), v.get("period"), v.get("reason"))
            if key in self._reported:
                v["first"] = False
            else:
                if len(self._reported) >= MAX_REPORTED:
                    self._reported.clear()
                self._reported.add(key)
        return v

    def _mutate(self, call, *args) -> dict:
        try:
            return {"ok": True, "value": call(*args)}
        except Exception as exc:  # noqa: BLE001
            code = _error(exc)
            if code == ENGINE_ERROR:
                self.broken = True
            return {"ok": False, "error": code}

    def load(self, book: Any) -> dict:
        """Replace the budgets and fail mode: `{"ok": True, "count": n}`; on an invalid set the previous one stays
        (`{"ok": False, "error": "invalid" | "engine_error"}`)."""
        text = _text(book)
        if text is None:
            return {"ok": False, "error": "invalid"}
        r = self._mutate(self._core.load, text)
        if not r["ok"]:
            return r
        doc = _decode(text) or {}
        self._fail = doc.get("fail") if doc.get("fail") in FAIL_MODES else "open"
        self._budgeted = {b.get("workspace") for b in doc.get("budgets") or [] if isinstance(b, dict)}
        return {"ok": True, "count": r["value"]}

    def set_prices(self, prices: Any) -> dict:
        """Replace the price table (`prices_json()`)."""
        text = _text(prices)
        if text is None:
            return {"ok": False, "error": "invalid"}
        r = self._mutate(self._core.set_prices, text)
        return {"ok": True} if r["ok"] else r

    def charge(self, workspace: str, model: str, usage: Any, now: float, family: str = "") -> dict:
        """Price one reply's usage into the unflushed delta: `{"ok": True, "micros": n}`. `family` (RA32): the usage's
        family when the caller knows it (`anthropic`, `openai_chat`, `openai_responses`); "" detects the shape."""
        text = _text(usage)
        if text is None:
            return {"ok": False, "error": "invalid"}
        r = self._mutate(self._core.charge, str(workspace), str(model or ""), text, _time(now), str(family or ""))
        return {"ok": True, "micros": r["value"]} if r["ok"] else r

    def take_deltas(self) -> list:
        """The unflushed deltas for a flush `[{workspace, period, micros, requests}]`; `[]` when the book is broken."""
        try:
            out = _decode(self._core.take_deltas())
        except Exception:  # noqa: BLE001
            out = None
        if isinstance(out, list):
            return out
        self.broken = True
        return []

    def restore_deltas(self, deltas: Any) -> dict:
        """Put deltas back after a failed flush."""
        text = _text(deltas)
        if text is None:
            return {"ok": False, "error": "invalid"}
        r = self._mutate(self._core.restore_deltas, text)
        return {"ok": True} if r["ok"] else r

    def set_shared(self, shared: Any, now: float) -> dict:
        """Replace the shared totals with the read that follows a flush (`{"periods", "totals"}`)."""
        text = _text(shared)
        if text is None:
            return {"ok": False, "error": "invalid"}
        r = self._mutate(self._core.set_shared, text, _time(now))
        return {"ok": True} if r["ok"] else r

    def _fallback(self, workspace: str, now: float) -> dict:
        budgeted = None if self._budgeted is None else workspace in self._budgeted
        if not math.isfinite(_time(now)):
            # no period without a time: the latest period this book saw the workspace blocked in still blocks
            mine = sorted(k for k in self._exhausted if k[0] == workspace)
            exhausted = self._exhausted[mine[-1]] if mine else None
        else:
            exhausted = self._exhausted.get((workspace, period_of(now)["key"]))
        return _fallback(workspace, now, self._fail, budgeted, exhausted)

    def check(self, workspace: str, now: float) -> dict:
        """The verdict for one request of `workspace` (always well-formed; see the module docs)."""
        workspace = str(workspace)
        try:
            v = _decode(self._core.check(workspace, _time(now)))
        except Exception:  # noqa: BLE001
            v = None
        if v is None or (isinstance(v, dict) and v.get("error") == ENGINE_ERROR):
            self.broken = True
        if _well_formed(v):
            # Remember only what the core answered last for this (workspace, period): a block it returned, dropped
            # when it answers anything else (a raised limit or a switch to warn unblocks in the core, so here too).
            key = (workspace, v["period"])
            if v["action"] == "block":
                self._exhausted[key] = {k: v[k] for k in ("spent_micros", "limit_micros", "pct")}
            else:
                self._exhausted.pop(key, None)
            return self._first(v)
        v = self._fallback(workspace, now)
        v["first"] = v["reason"] in REPORTED_ONCE
        return self._first(v)

    def status(self, workspace: str, now: float) -> dict:
        """The status for pages (always well-formed; the fail-mode answer with null numbers on failure)."""
        workspace = str(workspace)
        try:
            v = _decode(self._core.status(workspace, _time(now)))
        except Exception:  # noqa: BLE001
            v = None
        if _well_formed_status(v):
            return v
        v = self._fallback(workspace, now)
        v.update({k: None for k in _STATUS_INTS}, enforce=None, warn_pct=None)
        return v
