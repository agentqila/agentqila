"""The trust label of a number, for API payloads. Nothing is decided here: `_core.trust_op("label", ...)` (Rust,
`cc_trust::labels`) maps the run's source and the metric to `proxy_observed`, `client_reported`,
`client_reported_unsigned`, `estimated` or `shadow_measured`, with flags that say why (`unpriced`, `counterfactual`, ...).
This module only reads the run's facts, calls it, and caches the answer (the same few inputs recur on every page).
"""
from __future__ import annotations

import json
from functools import lru_cache
from typing import Any, Optional

from context_compiler import _core

METRICS = ("tokens", "cost", "savings_tokens", "savings_usd")


@lru_cache(maxsize=256)
def _label(metric: str, path: Optional[str], signed: bool, estimated: bool, unpriced: bool, shadow: bool) -> str:
    return _core.trust_op("label", json.dumps({"metric": metric, "path": path, "signed": signed, "estimated": estimated,
                                               "unpriced": unpriced, "shadow_measured": shadow}))


def label(metric: str, path: Optional[str] = None, signed: bool = False, estimated: bool = False, unpriced: bool = False,
          shadow_measured: bool = False) -> dict:
    """`{label, flags, reason}` for one metric (Rust). A binding failure is the weakest label, never a stronger one."""
    try:
        return json.loads(_label(metric, path, bool(signed), bool(estimated), bool(unpriced), bool(shadow_measured)))
    except Exception:  # noqa: BLE001 - fail to the label that claims least
        return {"label": "estimated", "flags": ["label_unavailable"], "reason": ""}


def catalog() -> dict:
    """The labels with their short names and tooltips (what the shared badge shows)."""
    return json.loads(_core.trust_op("label_catalog", "{}"))


def for_run(run: dict, shadow_measured: bool = False) -> dict:
    """`{tokens, cost, savings}` labels of one run payload (the `path`, `ingest_trust` and spend fields it carries)."""
    path = run.get("path") if run.get("path") in ("proxy", "embedded", "gateway", "hybrid") else None
    signed = run.get("ingest_trust") == "signed"
    unpriced = int(run.get("total_unpriced_requests", run.get("unpriced_requests", 0)) or 0) > 0
    approx = bool(run.get("total_cost_approximate", run.get("cost_approximate", False)))
    return {
        "tokens": label("tokens", path, signed),
        "cost": label("cost", path, signed, estimated=approx, unpriced=unpriced),
        "savings": label("savings_usd", path, signed, shadow_measured=shadow_measured),
    }


@lru_cache(maxsize=64)
def _mix(metric: str, paths: tuple, estimated: bool) -> str:
    return _core.trust_op("label", json.dumps({"metric": metric, "paths": list(paths), "estimated": estimated}))


def for_paths(paths: Any, approximate: bool = False) -> dict:
    """`{tokens, cost, savings}` of a figure that adds up runs of several paths: as weak as the weakest path (Rust). Signing
    is not known per path here, so an embedded path counts as unsigned: the label never claims more than it can prove."""
    known = tuple(sorted({p if p in ("proxy", "embedded", "gateway", "hybrid") else "proxy" for p in (paths or ())}))
    try:
        return {"tokens": json.loads(_mix("tokens", known, False)),
                "cost": json.loads(_mix("cost", known, bool(approximate))),
                "savings": json.loads(_mix("savings_usd", known, False))}
    except Exception:  # noqa: BLE001 - fail to the label that claims least
        weak = {"label": "estimated", "flags": ["label_unavailable"], "reason": ""}
        return {"tokens": weak, "cost": weak, "savings": weak}
