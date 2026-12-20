"""Thin caller of the Rust anomaly baseline (crates/cc-baseline). No detection logic lives here.

Fails closed: when the core is missing, older than this module or answers another contract version, `status()` is
`"unavailable"` and `replay()` raises `BaselineUnavailable`; nothing is guessed in Python.
"""
from __future__ import annotations

import json
from typing import Any

CONTRACT = 3  # 1 = detector; 2 adds the incident lifecycle rules (lifecycle, trailing); 3 adds expectations and owner / escalation rules
GROUP_GAP_SECS = 6 * 3600


class BaselineUnavailable(RuntimeError):
    pass


def _core() -> Any:
    try:
        from context_compiler import _core as core
        if CONTRACT in list(core.baseline_contract()):
            return core
    except Exception:  # missing extension, missing function, wrong contract
        pass
    return None


def status() -> str:
    """"available", or "unavailable" when the loaded core does not answer this contract."""
    return "available" if _core() is not None else "unavailable"


def _need() -> Any:
    core = _core()
    if core is None:
        raise BaselineUnavailable("unavailable")
    return core


def catalogue() -> list[dict]:
    return json.loads(_need().baseline_catalogue())


def replay(series: str, history: list[dict], overrides: dict | None = None, scope: str = "") -> list[dict]:
    """The anomalies a setting would have raised over `history` (`[{t, value, count?}]`). ValueError with a fixed
    code (`bad_series`, `bad_history`, `bad_params`) on bad input."""
    return json.loads(_need().baseline_replay(series, scope, json.dumps(history), json.dumps(overrides or {})))


def signature(series: str, scope: str = "") -> str:
    return _need().baseline_signature(series, scope)


def group(anomalies: list[dict], gap_secs: int = GROUP_GAP_SECS) -> list[dict]:
    return json.loads(_need().baseline_group(json.dumps(anomalies), gap_secs))


def lifecycle(op: str, args: dict) -> dict:
    """An incident lifecycle rule from the core: `transition`, `decide`, `auto_resolve`, `severity` or `explain`.
    ValueError("bad_op" | "bad_args") on bad input."""
    return json.loads(_need().baseline_lifecycle(op, json.dumps(args)))


def trailing_in_baseline(series: str, history: list[dict], since: int, overrides: dict | None = None) -> int:
    """Judged buckets at the end of `history` inside the baseline since `since` (epoch seconds): the auto-resolve input."""
    return int(_need().baseline_trailing(series, json.dumps(history), json.dumps(overrides or {}), int(since)))


def expectations(op: str, args: dict) -> dict:
    """An expectation rule from the core: `normalise`, `evaluate`, `review` or `preview`. ValueError with the core's fixed
    code (`bad_op`, `bad_args`, or a refusal such as `bad_days`, `bad_cap`, `bad_window`, `reason_required`)."""
    return json.loads(_need().baseline_expectations(op, json.dumps(args)))
