"""Python wrapper for CBE (Compression-Based Evaluation).

Exposes `_core.cbe_evaluate`'s result with attribute-style access over its
JSON breakdown, per the CBE design spec's own Python API example:
`result.groundedness.score`, `result.tool_validation.findings`, etc.
Fields for categories not computed by the current `cbe_evaluate` surface
(reliability/compliance/multi_agent/temporal) are `None`, not missing
attributes — check with `is None`, don't assume every category exists.
"""
from __future__ import annotations
import json
from typing import Any, Optional

try:
    from context_compiler._core import (
        RollingManifest, cbe_evaluate as _cbe_evaluate,
        PolicyEngine, PolicyCheckResult,
    )
except ImportError as e:
    raise ImportError(
        "context_compiler._core.cbe_evaluate is not available — build the "
        "Rust extension first (`python -m maturin develop` from the python/ "
        "directory)."
    ) from e


class _AttrDict:
    """Recursively wraps a dict/list so nested JSON reads like attributes.
    Missing keys return None rather than raising, since not every CBE
    category is computed on every call (see module docstring)."""

    def __init__(self, data: Any):
        self._data = data

    def __getattr__(self, name: str):
        if not isinstance(self._data, dict):
            return None
        value = self._data.get(name)
        if isinstance(value, dict):
            return _AttrDict(value)
        if isinstance(value, list):
            return [_AttrDict(v) if isinstance(v, dict) else v for v in value]
        return value

    def __repr__(self):
        return repr(self._data)


class CbeResult:
    """Wraps a `_core.CbeEvaluation`, exposing both the fast scalar getters
    (`overall_score`, `latency_us`, ...) and the full nested breakdown via
    attribute access (e.g. `result.tool_validation.score`)."""

    def __init__(self, inner):
        self._inner = inner
        self._breakdown = _AttrDict(json.loads(inner.to_json()))

    @property
    def overall_score(self) -> float:
        return self._inner.overall_score

    @property
    def signal_count(self) -> int:
        return self._inner.signal_count

    @property
    def latency_us(self) -> int:
        return self._inner.latency_us

    def __getattr__(self, name: str):
        # Scalar properties above are found by Python before __getattr__
        # is ever called; this only runs for anything else, delegating to
        # the full JSON breakdown (groundedness, hallucination, relevancy,
        # tool_validation, safety, and None for not-yet-computed categories).
        return getattr(self._breakdown, name)


def evaluate(
    manifest: "RollingManifest",
    context: str,
    task: str,
    response: str,
    tool_calls_json: Optional[str] = None,
    allowed_tools: Optional[list] = None,
    guardrail_engine=None,
) -> CbeResult:
    """Run CBE evaluation and return an attribute-accessible result.

    See `_core.cbe_evaluate`'s docstring for parameter details.
    """
    inner = _cbe_evaluate(
        manifest, context, task, response,
        tool_calls_json, allowed_tools, guardrail_engine,
    )
    return CbeResult(inner)


def evaluate_for_storage(
    context: str,
    task: str,
    response: str,
    tool_calls_json: Optional[str] = None,
    allowed_tools: Optional[list] = None,
    guardrail_engine=None,
    policy_engine: Optional["PolicyEngine"] = None,
    content_free: bool = False,
) -> dict:
    """Run CBE evaluation (and, if `policy_engine` is supplied, a policy
    check) and return one flat, JSON-safe dict ready to write to Postgres.

    Used by BOTH the live proxy (proxy/cc_proxy.py) and the offline dataset
    runner (dashboard/server.py's execute_run) — this is the one place the
    "run CBE + policy, shape the result for storage" logic lives, so it
    doesn't drift between the two callers.

    Always uses an empty `RollingManifest()` — no caller of this function
    threads a real compiled manifest through yet. With no provenance the
    hallucination check is NOT MEASURED: `hallucination_score` is None and
    the overall score is reweighted over groundedness and relevancy (both
    lexical word-overlap heuristics, not correctness).

    `content_free`: keep nothing derived from the evaluated text (the proxy with
    content storage off): the breakdown is `cc_observe::cbe::content_free_breakdown`
    (scores, counts, flags, labels) and policy violations keep rule and severity
    without the matched text.
    """
    manifest = RollingManifest()
    result = evaluate(
        manifest, context, task, response,
        tool_calls_json, allowed_tools, guardrail_engine,
    )

    out = {
        "overall_score": result.overall_score,
        "groundedness_score": result.groundedness.score if result.groundedness else None,
        # None when not measured (no provenance: this path always has an empty manifest)
        "hallucination_score": (result.hallucination.score
                                if result.hallucination and result.hallucination.measured else None),
        "relevancy_score": result.relevancy.score if result.relevancy else None,
        "signal_count": result.signal_count,
        "latency_us": result.latency_us,
        "policy_score": None,
        "policy_violations": [],
        "breakdown": json.loads(result._inner.to_json_content_free() if content_free else result._inner.to_json()),
    }

    if policy_engine is not None:
        check: "PolicyCheckResult" = policy_engine.check(response)
        out["policy_score"] = check.score
        out["policy_violations"] = [
            {"rule_name": v.rule_name, "matched_text": v.matched_text, "severity": v.severity}
            for v in check.violations
        ]

    # Replies that only warn on secrets reach here unblocked; never store a secret
    # in matched text or the breakdown.
    from context_compiler.secret_redact import redact_secrets
    out["policy_violations"] = [
        {**v, "matched_text": "" if content_free else redact_secrets(v["matched_text"] or "")}
        for v in out["policy_violations"]
    ]
    out["breakdown"] = json.loads(redact_secrets(json.dumps(out["breakdown"])))
    return out


__all__ = ["CbeResult", "evaluate", "evaluate_for_storage", "RollingManifest", "PolicyEngine"]
