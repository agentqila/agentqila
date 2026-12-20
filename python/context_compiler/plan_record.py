"""The thin writer of `cc_plan_snapshots`: the structure of a plan tool call (counts and status codes), never its text.

What a snapshot is comes from Rust (`cc_rules::plan_shape` through `_core.plan_snapshot`); this module only runs the
INSERT. Fail open: an old core without the binding, an unknown tool, malformed input or a database error returns False,
and a debug log names the exception TYPE only (never its message, which could carry input). The proxy (`proxy/cc_proxy.py::_plan_record`) calls `snapshot` and queues the row through the Postgres sink."""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

log = logging.getLogger("context_compiler.plan_record")

INSERT_SQL = ("INSERT INTO cc_plan_snapshots (run_id, span_id, turn_seq, tool, kind, items, pending, in_progress, "
              "completed, other, statuses) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)")

#: The same INSERT with named parameters: the batch writer's rows are dicts (NUL stripping, per-workspace queue).
INSERT_NAMED_SQL = ("INSERT INTO cc_plan_snapshots (run_id, span_id, turn_seq, tool, kind, items, pending, in_progress, "
                    "completed, other, statuses) VALUES (%(run_id)s::uuid, %(span_id)s::uuid, %(turn_seq)s, %(tool)s, "
                    "%(kind)s, %(items)s, %(pending)s, %(in_progress)s, %(completed)s, %(other)s, %(statuses)s)")


def row_of(snap: dict, run_id: str, span_id: Optional[str] = None, turn_seq: Optional[int] = None) -> dict:
    """The sink row (INSERT_NAMED_SQL's parameters) of a snapshot: counts and status codes only."""
    return {"run_id": run_id, "span_id": span_id, "turn_seq": turn_seq, "tool": snap["tool"], "kind": snap["kind"],
            "items": snap["items"], "pending": snap["pending"], "in_progress": snap["in_progress"],
            "completed": snap["completed"], "other": snap["other"], "statuses": [int(x) for x in snap["statuses"]]}


def snapshot(tool_name: str, input: Any) -> Optional[dict]:
    """The counts-only snapshot of a plan tool call, or None (unknown tool, bad shape, or a core without the binding)."""
    try:
        from context_compiler import _core
        raw = _core.plan_snapshot(tool_name, input if isinstance(input, str) else json.dumps(input))
        return None if raw is None else json.loads(raw)
    except Exception as exc:  # old core (AttributeError), bad input, anything: no snapshot
        log.debug("plan snapshot unavailable: %s", type(exc).__name__)
        return None


def record(conn_or_writer: Any, run_id: str, span_id: Optional[str], turn_seq: Optional[int], tool_name: str,
           input: Any) -> bool:
    """Store one snapshot through `conn_or_writer.execute(sql, params)`. True when a row was written; never raises."""
    snap = snapshot(tool_name, input)
    if snap is None:
        return False
    try:
        conn_or_writer.execute(INSERT_SQL, (
            run_id, span_id, turn_seq, snap["tool"], snap["kind"], snap["items"], snap["pending"],
            snap["in_progress"], snap["completed"], snap["other"], list(snap["statuses"])))
        return True
    except Exception as exc:
        log.debug("plan snapshot not stored: %s", type(exc).__name__)
        return False
