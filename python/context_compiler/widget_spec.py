"""Widget specs and the curated dashboards, decided in Rust (`cc_observe::widgets`). This module only parses the JSON
the core returns; it validates and normalises nothing itself."""
from __future__ import annotations

import json
from functools import lru_cache
from typing import Optional


def schema() -> dict:
    """Metrics (with dimensions, filters, chart types), widget kinds, bounds, the panel registry, windows."""
    from context_compiler import _core
    return _core_schema(_core)


@lru_cache(maxsize=1)
def _core_schema(core) -> dict:
    return json.loads(core.widget_schema())


def validate_widget(spec: dict, page: Optional[str] = None) -> dict:
    """{ok, errors: [{field, message}], spec} of one widget (spec is the normalised widget when ok)."""
    from context_compiler import _core
    return json.loads(_core.widget_validate(json.dumps(spec), page))


def validate_dashboard(spec, page: str) -> dict:
    """{ok, errors, spec} of a whole dashboard of `page`; `spec` is the normalised dashboard body (widgets, regions,
    filter_bar, footer, default_window) when ok. Anything else than an object is refused with a message."""
    from context_compiler import _core
    return json.loads(_core.dashboard_validate(json.dumps(spec), page))


@lru_cache(maxsize=1)
def _curated() -> tuple:
    from context_compiler import _core
    return tuple(json.loads(_core.curated_dashboards()))


def curated(page: Optional[str] = None) -> list:
    """The curated dashboards (read-only constants), all or those of one page."""
    return [json.loads(json.dumps(d)) for d in _curated() if page is None or d["page"] == page]


def curated_by_key(key: str) -> Optional[dict]:
    """One curated dashboard by key (`overview`, `control_tower`, `cost`), or None."""
    for d in _curated():
        if d["key"] == key:
            return json.loads(json.dumps(d))
    return None
