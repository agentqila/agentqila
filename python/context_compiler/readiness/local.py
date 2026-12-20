"""Readiness Local mode (task readiness B4), a thin wrapper over the Rust checks (`_core.readiness_local_checks`,
crates/cc-rules/src/readiness.rs). Only the inputs the proxy has today are passed: the instruction text and the
tool names the request offers. Tool policy, catalog bindings, workflow fields, budget and environment are not wired
yet (R4 settings / G1-G2), so those checks report `unknown` / `not_configured`, which never block."""
from __future__ import annotations

import json
import time
from typing import Optional


def run_checks(instruction: str, data: Optional[dict] = None) -> Optional[dict]:
    """{"results": [...], "verdict": ..., "latency_ms": ...}, or None with a native extension from before R2."""
    try:
        from context_compiler._core import readiness_local_checks
    except ImportError:
        return None
    tools = [t.get("name") for t in ((data or {}).get("tools") or []) if isinstance(t, dict) and t.get("name")]
    t0 = time.perf_counter()
    out = json.loads(readiness_local_checks(json.dumps({"instruction": instruction, "tools": tools})))
    out["latency_ms"] = (time.perf_counter() - t0) * 1000
    return out
