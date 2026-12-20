"""Send a judge's threshold breach through the alert connectors it names (Integrations; connector core in Rust `cc-integrations`).

The judge body lists connector ids in `config.breach.connector_ids` (Rust validates the shape). This module only finds those
connectors (workspace or org scope, enabled, an `alert_*` kind), builds a CONTENT-FREE event (judge name, version, pass rate, sample
count; never an input, an output or a reason) and calls `integrations_core.deliver`, which uses Rust's envelope, egress check and retry
plan. Failure never reaches the scoring path: a breach that cannot be sent is a counted dead letter on the connector.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Optional

from context_compiler import integrations_core as ic
from context_compiler import integrations_store as istore


def breach_event(judge: dict, version: int, pass_rate: Optional[float], samples: int, min_pass_rate: float) -> dict:
    pct = lambda x: "n/a" if x is None else f"{round(float(x) * 100)}%"  # noqa: E731
    return {"class": "alert", "rule_id": f"judge:{judge['judge_id']}", "rule_name": f"Judge {judge.get('slug') or judge['judge_id']} below its minimum",
            "message": f"Judge {judge.get('slug') or judge['judge_id']} v{version}: pass rate {pct(pass_rate)} over {samples} samples, minimum {pct(min_pass_rate)}.",
            "matched": {"pass_rate": pass_rate, "samples": samples, "min_pass_rate": min_pass_rate}, "at": time.time()}


def notify_breach(conn: Any, ws: str, org_id: str, connector_ids: list, event: dict, *, env: Optional[dict] = None,
                  post: Callable = ic.post_once) -> list:
    """Deliver to each named connector the workspace may use. Returns one `{connector_id, delivered, error_class}` per attempt."""
    out = []
    if not ic.flag_on(env):
        return out
    for cid in list(connector_ids or [])[:5]:
        row = istore.get(conn, cid)
        if not row or not row["enabled"] or not str(row["kind"]).startswith("alert_"):
            out.append({"connector_id": cid, "delivered": False, "error_class": "not_available"})
            continue
        if row["scope_kind"] == "workspace" and row["workspace_id"] != ws or row["scope_kind"] == "org" and row["org_id"] != org_id:
            out.append({"connector_id": cid, "delivered": False, "error_class": "not_available"})
            continue
        res = ic.deliver(row["kind"], row["config"], event, failure_mode=row["failure_mode"], env=env, post=post, connector_id=cid)
        istore.record_result(conn, row, delivered=res["delivered"], error_class=res.get("error_class", ""), dead_letter=res.get("dead_letter"))
        out.append({"connector_id": cid, "delivered": res["delivered"], "error_class": res.get("error_class", "")})
    return out
