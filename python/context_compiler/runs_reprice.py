"""Reprice cc_runs from cc_llm_usage: `cc-dashboard --reprice-runs [--apply] [--batch N]`.

cc_runs.cost_usd / cache_misses / miss_cost_usd are a write-time cache (the proxy adds each request's cost at the
prices and with the miss rule it had then). The dashboard never shows them; this recomputes them from the usage
rows with the current price table and the one miss rule (context_compiler.spend), so anything that still reads
the cache (sorting the Runs list, the guard's stored totals) agrees with the dashboard.

Dry run by default (reads only). Idempotent: a run whose stored values already match is not written. Bounded: runs
are read and written in batches of `batch` run ids, each batch its own transaction. A run with no usage rows is
left alone (its stored figure is all there is). Run it while the proxy is idle: a request finished between a
batch's read and its write is overwritten by the recomputed total (re-running fixes that too).
"""
from __future__ import annotations

from typing import Any, Callable, Optional

#: Cents: a stored cost within this of the recomputed one is not rewritten.
COST_TOLERANCE = 5e-7

_BATCH_IDS_SQL = """SELECT run_id, cost_usd, cache_misses, miss_cost_usd FROM cc_runs
WHERE (%(after)s::uuid IS NULL OR run_id > %(after)s::uuid) ORDER BY run_id LIMIT %(limit)s"""
_UPDATE_SQL = """UPDATE cc_runs SET cost_usd = %(cost)s, cache_misses = %(misses)s, miss_cost_usd = %(miss_cost)s
WHERE run_id = %(id)s::uuid"""


def plan_batch(conn, after: Optional[str], batch: int) -> tuple:
    """(changes, unpriced runs, last run id, runs read) for the next `batch` runs after `after`. A change is
    {run_id, old: (cost, misses, miss cost), new: (...)}."""
    from context_compiler import spend as sp
    rows = conn.execute(_BATCH_IDS_SQL, {"after": after, "limit": int(batch)}).fetchall()
    if not rows:
        return [], 0, None, 0
    ids = [str(r[0]) for r in rows]
    by = sp.spend(conn, sp.FAMILY_PRE, "m.run_id::text", {"ids": ids})
    changes, unpriced = [], 0
    for rid, cost, misses, miss_cost in rows:
        s = by.get(str(rid))
        if not s or not s["requests"]:
            continue  # no usage rows: keep the stored figure
        unpriced += 1 if s["unpriced_requests"] else 0
        old = (float(cost or 0.0), int(misses or 0), float(miss_cost or 0.0))
        new = (round(s["cost_usd"], 7), int(s["cache_misses"]), round(s["miss_cost_usd"], 7))
        if abs(old[0] - new[0]) > COST_TOLERANCE or old[1] != new[1] or abs(old[2] - new[2]) > COST_TOLERANCE:
            changes.append({"run_id": str(rid), "old": old, "new": new})
    return changes, unpriced, ids[-1], len(rows)


def reprice(connect: Callable[[], Any], apply: bool = False, batch: int = 500,
            out: Callable[[str], None] = print) -> dict:
    """Walks every cc_runs row in run-id order. `connect()` returns a psycopg connection (context manager).
    Returns {runs, changed, unpriced_runs, cost_before, cost_after, misses_before, misses_after, applied}."""
    batch = max(1, min(int(batch), 5000))
    tot = {"runs": 0, "changed": 0, "unpriced_runs": 0, "cost_before": 0.0, "cost_after": 0.0,
           "misses_before": 0, "misses_after": 0, "applied": bool(apply)}
    after = None
    while True:
        with connect() as conn:
            changes, unpriced, last, n = plan_batch(conn, after, batch)
            if not n:
                break
            if apply and changes:
                with conn.transaction():
                    for c in changes:
                        conn.execute(_UPDATE_SQL, {"id": c["run_id"], "cost": c["new"][0], "misses": c["new"][1],
                                                   "miss_cost": c["new"][2]})
        tot["runs"] += n
        tot["changed"] += len(changes)
        tot["unpriced_runs"] += unpriced
        for c in changes:
            tot["cost_before"] += c["old"][0]
            tot["cost_after"] += c["new"][0]
            tot["misses_before"] += c["old"][1]
            tot["misses_after"] += c["new"][1]
        after = last
    verb = "updated" if apply else "would update"
    out(f"cc_runs read: {tot['runs']}; {verb}: {tot['changed']} "
        f"(cost ${tot['cost_before']:.2f} -> ${tot['cost_after']:.2f}, "
        f"delta ${tot['cost_after'] - tot['cost_before']:+.2f}; "
        f"misses {tot['misses_before']} -> {tot['misses_after']}); runs with unpriced rows: {tot['unpriced_runs']}"
        + ("" if apply else "; dry run, nothing written (add --apply)"))
    return tot
