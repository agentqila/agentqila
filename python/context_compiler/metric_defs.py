"""The shared headline-figure definitions, read from Rust (`cc_observe::metric_defs`) and turned into the SQL the
views use. The unit, the window anchor and the label are decided in Rust; nothing here chooses them.

Every view (Overview, Control Tower, Cost, Application usage) builds its run window with `root_window(since)` and
labels its tiles with `definition(key)`, so one definition answers "what is a run" everywhere."""
from __future__ import annotations

import json
from functools import lru_cache
from typing import Optional

#: SQL column of each Rust anchor. The only place an anchor meets a column name.
_ANCHOR_COLUMN = {"root_started_at": "started_at", "usage_created_at": "created_at", "step_created_at": "created_at",
                  "eval_score_created_at": "created_at", "judge_exec_created_at": "created_at"}


@lru_cache(maxsize=1)
def _all() -> dict:
    from context_compiler import _core
    return {d["key"]: d for d in json.loads(_core.metric_definitions())}


def definition(key: str) -> dict:
    """{key, label, unit, anchor, includes_children, tooltip} of one headline figure (KeyError on an unknown key)."""
    return dict(_all()[key])


def definitions(*keys: str) -> dict:
    """{key: definition} of the given keys (all when none)."""
    return {k: definition(k) for k in (keys or _all())}


def anchor_column(key: str) -> str:
    """The timestamp column the figure's window is measured on."""
    return _ANCHOR_COLUMN[_all()[key]["anchor"]]


def root_runs_window_sql(key: str = "runs", since: str = "%(since)s", alias: str = "") -> str:
    """`(SELECT run_id FROM cc_runs WHERE <root> AND <anchor> >= since)`: the top-level runs inside the window. The
    window is the ROOT's, so a family belongs to the window its root started in."""
    a = f"{alias}." if alias else ""
    return f"(SELECT {a}run_id FROM cc_runs {alias} WHERE {root_window_predicate(alias, since, None, key)})"


def root_window_predicate(alias: str, since: str = "%(since)s", until: Optional[str] = None, key: str = "runs") -> str:
    """The ROOT-window predicate on `alias` (a cc_runs row): a top-level run that started in the window. The one text
    `root_runs_window_sql` and the widget queries share, so a window is always measured on the root."""
    if _all()[key]["anchor"] != "root_started_at":
        raise ValueError(f"{key} is not anchored on a root run")
    col = anchor_column(key)
    a = f"{alias}." if alias else ""
    hi = f" AND {a}{col} < {until}" if until else ""
    return f"{a}parent_run_id IS NULL AND {a}{col} >= {since}{hi}"


def family_in_window_sql(key: str = "runs", since: str = "%(since)s") -> str:
    """WHERE-clause body selecting every run (root and sub-agents) of the families whose root is in the window."""
    return f"COALESCE(parent_run_id, run_id) IN {root_runs_window_sql(key, since)}"


def tile(key: str, value, **extra) -> dict:
    """A figure with its definition: {value, label, unit, anchor, includes_children, tooltip, **extra}."""
    d = definition(key)
    return {"value": value, "label": d["label"], "unit": d["unit"], "anchor": d["anchor"],
            "includes_children": d["includes_children"], "tooltip": d["tooltip"], **extra}


def definition_or_none(key: str) -> Optional[dict]:
    """`definition`, or None for a key the catalogue does not have."""
    d = _all().get(key)
    return dict(d) if d is not None else None


def supported(metric: str, dimension: Optional[str] = None, filter_key: Optional[str] = None) -> bool:
    """Whether the catalogue offers `metric`, split by `dimension` and narrowed by `filter_key` (each optional). The
    matrix is Rust data (dimensions, filters); nothing here decides it."""
    d = _all().get(metric)
    if d is None:
        return False
    if dimension is not None and dimension not in d["dimensions"]:
        return False
    return filter_key is None or filter_key in d["filters"]


def sql_for(metric: str, window: Optional[dict] = None, dimension: str = "none", filters: Optional[dict] = None,
            scoped: bool = False) -> str:
    """The SQL of one catalogue metric for a window and a dimension, built from its anchor (metric_sql)."""
    from context_compiler import metric_sql
    return metric_sql.sql_for(metric, window, dimension, filters, scoped)


def optional_definition(key: str) -> Optional[dict]:
    """`definition`, or None when the compiled core predates it (the UI then shows its own default label)."""
    try:
        return definition(key)
    except Exception:
        return None
