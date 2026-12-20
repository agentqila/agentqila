"""Which runs are active: the proxy's /__cc_status `active` list reduced to a per-root-run map.

Pure. The dashboard reads the proxy status (server._proxy_status) and the Runs list attaches
`active: {expires_in_s, recache_usd}` to each root run whose run id is in the map, `None` otherwise.
Content-free: only ids, seconds and dollars.
"""
from __future__ import annotations

from typing import Any, Optional

#: Entries kept from the proxy's list (the proxy already caps it at 50).
MAX_ACTIVE = 200


def reduce_active(raw: Any) -> list:
    """The proxy's `active` list whitelisted to {root_run_id, expires_in_s, recache_usd}; bad entries dropped."""
    out = []
    for a in (raw if isinstance(raw, list) else [])[:MAX_ACTIVE]:
        if not isinstance(a, dict):
            continue
        root = str(a.get("root_run_id") or a.get("run_id") or "")
        if not root:
            continue
        try:
            left = max(int(a.get("expires_in_s") or 0), 0)
            usd = round(max(float(a.get("recache_usd") or 0.0), 0.0), 4)
        except (TypeError, ValueError):
            continue
        out.append({"root_run_id": root, "expires_in_s": left, "recache_usd": usd})
    return out


def active_by_run(status: Any) -> Optional[dict]:
    """{root run id: {expires_in_s, recache_usd}} from the reduced proxy status (several warm conversations of one
    session: the longest remaining time, the summed re-cache cost). None when the proxy is unreachable, so the
    caller can show one notice instead of a badge per row."""
    if not isinstance(status, dict) or not status.get("reachable"):
        return None
    m: dict = {}
    for a in reduce_active(status.get("active")):
        cur = m.get(a["root_run_id"])
        if cur is None:
            m[a["root_run_id"]] = {"expires_in_s": a["expires_in_s"], "recache_usd": a["recache_usd"]}
        else:
            cur["expires_in_s"] = max(cur["expires_in_s"], a["expires_in_s"])
            cur["recache_usd"] = round(cur["recache_usd"] + a["recache_usd"], 4)
    return m


def attach_active(runs: list, status: Any) -> str:
    """Set run["active"] on each run; returns 'ok' or 'unavailable' (the proxy could not be read)."""
    m = active_by_run(status)
    for r in runs:
        r["active"] = None if m is None else m.get(r["run_id"])
    return "unavailable" if m is None else "ok"
