"""LLM spend from cc_llm_usage rows: SQL that groups the rows in the database, priced by cc_rules::spend.

The one source of every dashboard cost, request count and cache-miss count (see cc_rules::spend for the rules):
Python only builds the SQL and passes the sums to Rust, which prices each (key, model, miss) group with that
model's price from the current table. Scopes:

- a run family (lifetime): rows whose run_id is in the family (`family_pre`);
- a window: rows created at or after `since` (`window_pre` + `window_post`); the miss rule still sees the
  earlier rows of every conversation in the window, so a window figure and the run figures agree.
"""
from __future__ import annotations

import json
from typing import Any, Iterable

from context_compiler import _core

_SQL = _core.spend_sql()
#: Usage rows written before this instant have no 1-hour write split: totals that include one are approximate.
SPLIT_RECORDED_FROM = _SQL["split_recorded_from"]


def prices_json() -> str:
    """The current price table (cost_tracker.MODEL_PRICING), as cc_rules::cost::Prices::from_json reads it."""
    from context_compiler.cost_tracker import DEFAULT_PRICING, MODEL_PRICING
    return json.dumps({"models": [[k, v] for k, v in MODEL_PRICING.items()], "default": DEFAULT_PRICING})


def flagged_cte(pre: str, prefix: str = "", unpriced: bool = False) -> str:
    """`WITH n AS (...), m AS (...)`: normalized usage rows selected by `pre` (a WHERE clause on cc_llm_usage u,
    which must select whole conversations) with the miss / approx / billed flags. `prefix` is an existing
    `WITH ...` list to extend (the span-tree scope)."""
    n = (f"n AS (SELECT u.id, u.created_at, u.run_id, u.turn_seq, u.request_id, u.span_id, u.latency_ms, "
         f"COALESCE(u.model, '') AS model, "
         + ("COALESCE(u.unpriced, FALSE) AS unpriced, " if unpriced else "")
         + f"{_SQL['normalized']} FROM cc_llm_usage u WHERE {pre})")
    m = (f"m AS (SELECT n.*, {_SQL['miss']} AS miss, {_SQL['approx']} AS approx, {_SQL['billed']} AS billed "
         f"FROM n WINDOW {_SQL['window']})")
    return (prefix.rstrip() + ",\n" if prefix.strip() else "WITH ") + n + ",\n" + m + "\n"


#: Rows of the family `%(ids)s` (run ids).
FAMILY_PRE = "u.run_id = ANY(%(ids)s::uuid[])"
#: Every conversation with a row in the window `%(since)s`, plus the unattributed rows in it. Written as one semi-join (a row
#: with no run takes a stand-in id that the subquery also returns, and the second conjunct keeps only its rows inside the
#: window) and not as `run_id IN (subquery) OR (run_id IS NULL AND ...)`: Postgres cannot turn an IN under an OR into a join, so
#: it hashes the subquery only while it fits work_mem (about 100,000 conversations at 4 MB) and beyond that rescans it for every
#: usage row, a plan that ran for minutes on a 21-day window of 60,000 runs. Same rows, measured equal (600,000 usage rows:
#: 21 days in 1.3 s instead of not finishing; 24 h in the same 0.2 s).
_NO_RUN = "'ffffffff-ffff-4fff-bfff-ffffffffffff'::uuid"
WINDOW_PRE = (f"(COALESCE(u.run_id, {_NO_RUN}) IN (SELECT w.run_id FROM cc_llm_usage w WHERE w.created_at >= %(since)s "
              f"AND w.run_id IS NOT NULL UNION ALL SELECT {_NO_RUN}) AND (u.run_id IS NOT NULL OR u.created_at >= %(since)s))")
#: A flagged row `m` that is not a relay (C3 R3 G15): the inner proxy of a AQ -> gateway -> AQ relay records usage the
#: outer request already charged (`cc_request_gateways.relay_of`), so every window total counts the relay once.
#: `cc_request_gateways` is a catalog table, created by the dashboard in both install modes.
NOT_RELAY = ("NOT EXISTS (SELECT 1 FROM cc_request_gateways rg WHERE rg.request_id = m.request_id::text "
             "AND rg.relay_of IS NOT NULL)")
#: Rows in the window (relays left out).
WINDOW_POST = "m.created_at >= %(since)s AND " + NOT_RELAY
#: The family root of a row (join `LEFT JOIN cc_runs r ON r.run_id = m.run_id`); NULL when unattributed.
ROOT_KEY = "COALESCE(r.parent_run_id, r.run_id)::text"


def group_sql(cte: str, key: str, post: str = "TRUE", join: str = "", unpriced: bool = False) -> str:
    """Per (key, model, miss[, unpriced]) sums of the flagged rows that pass `post`. `unpriced` (the cte must have
    been built with it): rows the proxy recorded unpriced form their own groups, never priced (plan 2026-11-08)."""
    return (cte + f"""SELECT {key} AS key, m.model, m.miss, COUNT(*), COUNT(*) FILTER (WHERE m.billed),
       COUNT(*) FILTER (WHERE m.approx), COALESCE(SUM(m.inp), 0), COALESCE(SUM(m.cr), 0), COALESCE(SUM(m.cw), 0),
       COALESCE(SUM(m.cw1h), 0), COALESCE(SUM(m.out), 0)""" + (", m.unpriced" if unpriced else "") + f"""
FROM m {join} WHERE {post} GROUP BY 1, 2, 3""" + (", 12" if unpriced else ""))


def groups_of(rows: Iterable) -> list:
    """group_sql rows as cc_rules::spend::Group dicts."""
    out = []
    for r in rows or ():
        key, model, miss, n, billed, approx, inp, cr, cw, cw1h, o = r[:11]
        out.append({"key": "" if key is None else str(key), "model": model or "", "miss": bool(miss),
                    "unpriced": bool(r[11]) if len(r) > 11 else False,
                    "requests": int(n or 0), "billed": int(billed or 0), "approx": int(approx or 0),
                    "input_tokens": int(inp or 0), "cache_read_tokens": int(cr or 0),
                    "cache_write_tokens": int(cw or 0), "cache_write_1h_tokens": int(cw1h or 0),
                    "output_tokens": int(o or 0)})
    return out


def price(groups: list) -> dict:
    """{key: Spend} (cc_rules::spend::usage_cost): totals, cost parts, requests, billed requests, misses, miss
    cost, unpriced and approximate rows, and the same per model under by_model."""
    if not groups:
        return {}
    return json.loads(_core.spend_usage_cost(prices_json(), json.dumps(groups)))


_UNPRICED_COLUMN = None


def has_unpriced(conn) -> bool:
    """Whether cc_llm_usage has the `unpriced` column (plan 2026-11-08 S6), read once per process."""
    global _UNPRICED_COLUMN
    if _UNPRICED_COLUMN is None:
        try:
            _UNPRICED_COLUMN = bool(conn.execute(
                "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
                "AND table_name = 'cc_llm_usage' AND column_name = 'unpriced'").fetchall())
        except Exception:
            return False
    return _UNPRICED_COLUMN


def spend(conn, pre: str, key: str, params: dict, post: str = "TRUE", join: str = "", prefix: str = "") -> dict:
    """Runs group_sql over the flagged rows and prices it: {key: Spend}."""
    up = has_unpriced(conn)
    rows = conn.execute(group_sql(flagged_cte(pre, prefix, unpriced=up), key, post, join, unpriced=up),
                        params).fetchall()
    return price(groups_of(rows))


def empty() -> dict:
    """The Spend of no rows."""
    return {"requests": 0, "billed_requests": 0, "cache_misses": 0, "miss_cost_usd": 0.0, "unpriced_requests": 0,
            "approx_requests": 0, "input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
            "cache_write_1h_tokens": 0, "output_tokens": 0, "total_input_tokens": 0, "cost_input": 0.0,
            "cost_cache_read": 0.0, "cost_cache_write": 0.0, "cost_output": 0.0, "cost_usd": 0.0,
            "cost_without_cache": 0.0, "cache_savings": 0.0, "approximate": False, "by_model": {}}


def merge(spends: Iterable[dict]) -> dict:
    """Sum of Spend dicts (they are additive: every field is a sum over rows)."""
    out = empty()
    for s in spends:
        if not s:
            continue
        for k, v in s.items():
            if k == "by_model":
                for model, t in v.items():
                    acc = out["by_model"].setdefault(model, {})
                    for kk, vv in t.items():
                        acc[kk] = acc.get(kk, 0) + vv
            elif k == "approximate":
                out[k] = out[k] or bool(v)
            else:
                out[k] = out.get(k, 0) + v
    return out


def models_used(s: dict | None) -> list:
    """[{model, requests, cost_usd}] of a Spend, most requests first."""
    return sorted(({"model": m, "requests": int(t.get("requests", 0)), "cost_usd": round(t.get("cost_usd", 0.0), 6)}
                   for m, t in ((s or {}).get("by_model") or {}).items()), key=lambda x: (-x["requests"], x["model"]))


def row_misses(calls: list) -> list:
    """The miss rule over calls in time order (dicts with run_id, model, t (unix s) and the token keys)."""
    return json.loads(_core.spend_misses(json.dumps(calls))) if calls else []


def as_run_fields(s: dict | None) -> dict[str, Any]:
    """The cc_runs-shaped fields of a Spend (overriding the stored, write-time values) plus the new ones."""
    s = s or empty()
    return {"cost_usd": round(s["cost_usd"], 6), "cache_misses": int(s["cache_misses"]),
            "miss_cost_usd": round(s["miss_cost_usd"], 6), "input_tokens": int(s["input_tokens"]),
            "cache_read_tokens": int(s["cache_read_tokens"]), "cache_write_tokens": int(s["cache_write_tokens"]),
            "cache_write_1h_tokens": int(s["cache_write_1h_tokens"]), "output_tokens": int(s["output_tokens"]),
            "llm_requests": int(s["requests"]), "billed_requests": int(s["billed_requests"]),
            "unpriced_requests": int(s["unpriced_requests"]), "cost_approximate": bool(s["approximate"]),
            "models_used": models_used(s)}
