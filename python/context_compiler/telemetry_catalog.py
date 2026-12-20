"""Telemetry field catalog (spec Phase A), from the Rust core (crates/cc-telemetry, catalog.rs) through _core.

The catalog is the single source of truth for every value AgentQila may send outside Postgres. ExportGuard
enforces it and the data sheet is rendered from it, both in Rust. This module supplies the closed lists Python owns
(trace component ids and step actions) and offers read-only lookups. A field that is not listed never leaves.
"""
from __future__ import annotations

import json
from functools import lru_cache
from typing import Any, Optional

from context_compiler import _core
from context_compiler.trace import ACTIONS, COMPONENT_IDS

#: The host facts the Rust catalog is built from (its cc.component / cc.action enums).
FACTS_JSON = json.dumps({"components": list(COMPONENT_IDS), "actions": list(ACTIONS)})


@lru_cache(maxsize=1)
def catalog() -> dict:
    """The catalog as data: catalog_version, levels, fields, metrics, events, never_leaves, notification_channels."""
    return json.loads(_core.telemetry_catalog_json(FACTS_JSON))


def field(signal: str, name: str) -> Optional[dict]:
    return next((f for f in catalog()["fields"] if f["signal"] == signal and f["name"] == name), None)


def values(signal: str, name: str) -> tuple:
    f = field(signal, name)
    return tuple(f["values"]) if f else ()


CLIENTS = values("metric_attr", "cc.client")
TOOL_OUTCOMES = values("metric_attr", "cc.tool.outcome")
METRIC_NAMES = frozenset(m["name"] for m in catalog()["metrics"])


def bounded_tool(name: Any) -> str:
    """A tool name as exported: a built-in name, mcp:<server>, mcp:other or other."""
    return _core.telemetry_bounded_tool(name) if isinstance(name, str) else "other"
