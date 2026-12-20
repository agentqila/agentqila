"""Model analytics (Cost > By model): SQL and pure shaping for GET /api/models/summary and /api/models/{model}/series.

Counts, costs and times only: no prompt or response content, no tool arguments. The SQL runs over `cc_llm_usage` rows
(alias `m`, window `m.created_at >= %(since)s`, relays left out as in every spend figure) and is bucketed in the database;
the cost of each (bucket, model) is priced by `context_compiler.spend` (the rules of every other figure, the Rust core).
The per-model totals of the summary come from `query_llm_usage` itself, so this view and the LLM spend panel agree.

Indexes used (no DDL here): `idx_llm_usage_created` (cc_llm_usage(created_at DESC), schema.sql) bounds every scan to the
window; `idx_llm_usage_request` (cc_llm_usage(request_id), schema.sql) serves the tool-decision join; `idx_trace_steps_request`
(cc_trace_steps(request_id, seq), schema.sql) serves the time-to-first-token lookup. The client and run-set sub-selects
(`run_id IN (...)`) use `idx_llm_usage_run` (run_id, created_at) only when the explicit `runs.apply_run_indexes` step has built it
(it is in `RUN_INDEX_STATEMENTS`, never in schema.sql); without it they scan the window by created_at, which the statement
timeout bounds.

Every read runs on ONE connection under the 10 s statement timeout (`_timebox`): the per-model totals are derived from the same
spend scan as the time series (the spend engine runs once), so they equal /api/llm-usage's per-model figures.

Notes on the figures:
- Top tools: a tool decision's `prev_request_id` is the request whose response proposed the call, and the join needs that usage
  row inside the window. A decision with no `prev_request_id`, or whose proposing call is older than the window, is not counted.
- Output tokens/s: measured = median of output tokens / (thinking + answer + tool-request ms) over calls with measured block
  timing, which reads slightly high (the first token of each block and the gaps between blocks are not in the time); estimated =
  output tokens / whole call latency, which reads low (latency includes the wait for the first token).
- A p95 (latency, context use, time to first token) is given only from MIN_SAMPLES (20) or more samples; below that it is null.
- Rows are per recorded model id: a dated id and a provider-prefixed id of the same model are separate rows.
"""
from __future__ import annotations

import re
from typing import Callable, Optional

from context_compiler.dashboard.series import RANGES

#: A model id accepted in the path (bound as a parameter, never formatted into SQL).
MODEL_RE = r"^[A-Za-z0-9_.:/@+-]{1,128}$"
MODEL_PATTERN = re.compile(MODEL_RE)
#: Bucket width in seconds per range: 24, 56 and 30 points (never more than MAX_POINTS).
BUCKET_S = {"24h": 3600, "7d": 10800, "30d": 86400}
MAX_POINTS = 120
#: A p95 from fewer samples than this is noise: it is withheld (null) and the page says "n < 20".
MIN_SAMPLES = 20
#: Models drawn one by one in the time charts; the rest fold into "other".
TOP_MODELS = 6
OTHER = "__other"
#: Upper edges (ms) of the latency histogram; the last bucket is "above the last edge".
LATENCY_EDGES_MS = (500, 1000, 2000, 4000, 8000, 16000, 32000, 64000)
TOOLS_SHOWN = 10
CLIENTS_SHOWN = 8
SEP = "\x1f"

_MEASURED = ("m.output_timing_basis = 'measured' AND m.thinking_ms IS NOT NULL AND m.answer_ms IS NOT NULL "
             "AND m.tool_request_ms IS NOT NULL")
_GEN_MS = "(m.thinking_ms + m.answer_ms + m.tool_request_ms)"
_SPLIT = "m.output_split_basis NOT IN ('', 'none')"
_TOTAL_IN = "(m.input_tokens + m.cache_read_tokens + m.cache_write_tokens)"


def bucket_expr(bucket_s: int) -> str:
    """Bucket start (unix seconds, UTC-aligned) of a usage row; the width is a whitelisted integer."""
    b = int(bucket_s)
    return f"(floor(extract(epoch FROM m.created_at) / {b}) * {b})::bigint"


#: One row per model: counts and the figures the core's model_stats does not carry.
EXTRAS_SQL = f"""SELECT m.model, COUNT(*),
  COUNT(*) FILTER (WHERE m.completion IN ('complete', 'incomplete', 'failed')),
  COUNT(*) FILTER (WHERE m.completion IN ('incomplete', 'failed')),
  COALESCE(SUM(m.thinking_tokens) FILTER (WHERE {_SPLIT}), 0), COALESCE(SUM(m.text_tokens) FILTER (WHERE {_SPLIT}), 0),
  COALESCE(SUM(m.tool_tokens) FILTER (WHERE {_SPLIT}), 0),
  COUNT(DISTINCT m.run_id), array_agg(DISTINCT COALESCE(r.client, '')),
  COUNT(*) FILTER (WHERE {_MEASURED} AND m.output_tokens > 0 AND {_GEN_MS} > 0),
  percentile_cont(0.5) WITHIN GROUP (ORDER BY m.output_tokens * 1000.0 / NULLIF({_GEN_MS}, 0))
      FILTER (WHERE {_MEASURED} AND m.output_tokens > 0 AND {_GEN_MS} > 0),
  COALESCE(SUM(m.output_tokens) FILTER (WHERE m.latency_ms > 0 AND m.output_tokens > 0), 0),
  COALESCE(SUM(m.latency_ms) FILTER (WHERE m.latency_ms > 0 AND m.output_tokens > 0), 0),
  AVG(m.latency_ms), AVG({_TOTAL_IN}), percentile_cont(0.95) WITHIN GROUP (ORDER BY {_TOTAL_IN}), MAX({_TOTAL_IN}),
  COUNT(m.latency_ms), percentile_cont(0.5) WITHIN GROUP (ORDER BY m.latency_ms),
  percentile_cont(0.95) WITHIN GROUP (ORDER BY m.latency_ms)
FROM cc_llm_usage m LEFT JOIN cc_runs r ON r.run_id = m.run_id
WHERE m.created_at >= %(since)s AND {{scope}} GROUP BY m.model"""

#: Time to first token: the proxy's upstream_ttfb_ms of the request's forward step (not a column of cc_llm_usage).
TTFT_SQL = """SELECT m.model, COUNT(t.v), percentile_cont(0.5) WITHIN GROUP (ORDER BY t.v),
       percentile_cont(0.95) WITHIN GROUP (ORDER BY t.v)
FROM cc_llm_usage m JOIN LATERAL (
    SELECT (f.detail->'timing'->>'upstream_ttfb_ms')::float8 AS v FROM cc_trace_steps f
    WHERE f.request_id = m.request_id AND f.component = 'forward'
      AND f.detail->'timing'->>'upstream_ttfb_ms' ~ '^[0-9]+(\\.[0-9]+)?$' ORDER BY f.seq DESC LIMIT 1) t ON TRUE
WHERE m.created_at >= %(since)s AND {scope} GROUP BY m.model"""

#: Latency percentiles per (bucket, model).
LATENCY_SERIES_SQL = """SELECT {b}, m.model, COUNT(m.latency_ms), percentile_cont(0.5) WITHIN GROUP (ORDER BY m.latency_ms),
       percentile_cont(0.95) WITHIN GROUP (ORDER BY m.latency_ms)
FROM cc_llm_usage m WHERE m.created_at >= %(since)s AND m.latency_ms IS NOT NULL AND {scope} GROUP BY 1, 2"""

#: Latency histogram of one model (CASE, not width_bucket(array): runs on every supported Postgres).
LATENCY_HIST_SQL = ("SELECT CASE " + " ".join(f"WHEN m.latency_ms < {e} THEN {i}" for i, e in enumerate(LATENCY_EDGES_MS))
                    + f" ELSE {len(LATENCY_EDGES_MS)} END AS b, COUNT(*) FROM cc_llm_usage m "
                    "WHERE m.created_at >= %(since)s AND m.latency_ms IS NOT NULL AND {scope} GROUP BY 1 ORDER BY 1")

#: The tools a model asked for: a decision's `prev_request_id` is the request whose response proposed the call.
TOOLS_SQL = """SELECT td.tool, COUNT(*) FROM cc_tool_decisions td JOIN cc_llm_usage m ON m.request_id = td.prev_request_id
WHERE td.created_at >= %(since)s AND m.created_at >= %(since)s AND td.tool <> '' AND {scope}
GROUP BY td.tool ORDER BY COUNT(*) DESC, td.tool LIMIT """ + str(TOOLS_SHOWN)


def series_key(bucket_s: int) -> str:
    """Spend key of the series read: bucket, client and agent type (one scan, sliced in Python)."""
    return f"{bucket_expr(bucket_s)}::text || chr(31) || COALESCE(r.client, '') || chr(31) || COALESCE(r.agent_type, '')"


def provider_family(model: str) -> tuple:
    """(provider, family) read from the model id; ('', '') when it names neither. Only what the id says: no guess."""
    m = (model or "").strip().lower()
    if not m:
        return "", ""
    tail = m.split("/")[-1]
    if "claude" in m:
        return "Anthropic", next((f for f in ("opus", "sonnet", "haiku", "fable", "mythos") if f in tail), "")
    if re.match(r"^(gpt|chatgpt|o[134](-|$))", tail):
        return "OpenAI", re.split(r"[-:]", tail)[0]
    if "gemini" in m or "gemma" in m:
        return "Google", "gemini" if "gemini" in m else "gemma"
    for key, provider in (("llama", "Meta"), ("mistral", "Mistral"), ("mixtral", "Mistral"), ("deepseek", "DeepSeek"),
                          ("qwen", "Alibaba"), ("grok", "xAI")):
        if key in m:
            return provider, key
    return "", ""


def _num(x) -> Optional[float]:
    return None if x is None else float(x)


def _share(part, whole) -> Optional[float]:
    return part / whole if whole else None


def models_from_spend(cells: dict) -> tuple:
    """(models, totals) in the shape of `query_llm_usage` (same keys, most calls first) from the spend cells, so the spend engine
    runs once per read and the figures equal the LLM spend panel's."""
    from context_compiler import spend as sp
    by_model = sp.merge(cells.values())["by_model"]
    keys = ("requests", "billed_requests", "input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens",
            "output_tokens", "cost", "cost_without_cache", "cache_savings", "cache_misses", "miss_cost_usd", "unpriced_requests",
            "approx_requests")
    totals = dict.fromkeys(keys, 0)
    models = []
    for model, t in sorted(by_model.items(), key=lambda kv: (-kv[1]["requests"], kv[0])):
        m = {"model": model, "requests": t["requests"], "billed_requests": t["billed_requests"],
             "input_tokens": t["input_tokens"], "cache_read_tokens": t["cache_read_tokens"],
             "cache_write_tokens": t["cache_write_tokens"], "cache_write_1h_tokens": t["cache_write_1h_tokens"],
             "output_tokens": t["output_tokens"], "cost": t["cost_usd"], "cost_without_cache": t["cost_without_cache"],
             "cache_savings": t["cache_savings"], "cache_misses": t["cache_misses"], "miss_cost_usd": t["miss_cost_usd"],
             "unpriced_requests": t["unpriced_requests"], "approx_requests": t["approx_requests"],
             "priced": not t["unpriced_requests"], "cost_approximate": t["approx_requests"] > 0}
        models.append(m)
        for k in keys:
            totals[k] += m[k]
    totals["cost_approximate"] = totals["approx_requests"] > 0
    all_input = totals["input_tokens"] + totals["cache_read_tokens"] + totals["cache_write_tokens"]
    totals["cache_hit_rate"] = totals["cache_read_tokens"] / all_input if all_input else 0.0
    return models, totals


def merge_extras(models: list, extras: list, ttft: list, price_known: Callable[[str], bool],
                 window: Callable[[str], Optional[int]]) -> list:
    """The summary rows: the `query_llm_usage` model entries plus the extras (reliability, mix, clients, speed, time to first
    token, context). Every unknown figure is None (shown as a dash), never 0."""
    ex = {(r[0] or ""): r for r in extras}
    tt = {(r[0] or ""): r for r in ttft}
    total_calls = sum(int(m.get("requests") or 0) for m in models)
    out = []
    for m in models:
        name = m.get("model") or ""
        provider, family = provider_family(name)
        calls = int(m.get("requests") or 0)
        unpriced_n = int(m.get("unpriced_requests") or 0)
        row = {
            "model": name, "provider": provider, "family": family, "calls": calls,
            "call_share": _share(calls, total_calls),
            "cost": m.get("cost"), "cost_approximate": bool(m.get("cost_approximate")),
            "unpriced_requests": unpriced_n,
            "price_state": "unpriced" if unpriced_n and unpriced_n >= calls else ("partly_unpriced" if unpriced_n else "priced"),
            "price_in_table": bool(price_known(name)),
            "spend_share": m.get("share"),
            "input_tokens": m.get("input_tokens"), "output_tokens": m.get("output_tokens"),
            "cache_read_tokens": m.get("cache_read_tokens"), "cache_write_tokens": m.get("cache_write_tokens"),
            "cache_hit_rate": m.get("cache_hit_rate"), "cache_savings": m.get("cache_savings"),
            "avg_cost_per_call": m.get("avg_cost_per_call"),
            "p50_ms": m.get("p50_ms"), "p95_ms": m.get("p95_ms"), "timed_requests": m.get("timed_requests"),
            "context_window": window(name),
            # always present (null when unknown): the extras-derived keys
            "avg_ms": None, "completion_known": None, "failed_calls": None, "failure_rate": None, "thinking_share": None,
            "tool_share": None, "split_tokens": None, "runs": None, "client_names": [], "clients": None,
            "context_avg_tokens": None, "context_p95_tokens": None, "context_max_tokens": None, "context_p95_pct": None,
            "tokens_per_s": None, "tokens_per_s_basis": None, "tokens_per_s_samples": 0, "p95_note": None, "context_note": None,
        }
        e = ex.get(name)
        if e is not None:
            (_m, _n, known, failed, th, tx, tl, runs, clients, meas_n, meas_tps, est_out, est_ms, avg_ms, ctx_avg,
             ctx_p95, ctx_max, lat_n, lat_p50, lat_p95) = e
            split = int(th) + int(tx) + int(tl)
            names = sorted(clients or [])
            row.update({
                "avg_ms": _num(avg_ms), "completion_known": int(known), "failed_calls": int(failed),
                "failure_rate": _share(int(failed), int(known)),
                "thinking_share": _share(int(th), split), "tool_share": _share(int(tl), split), "split_tokens": split,
                "runs": int(runs), "client_names": names[:CLIENTS_SHOWN], "clients": len(names),
                "context_avg_tokens": _num(ctx_avg), "context_max_tokens": _num(ctx_max),
                "context_p95_tokens": _num(ctx_p95) if int(_n) >= MIN_SAMPLES else None,
                "context_note": None if int(_n) >= MIN_SAMPLES else f"n < {MIN_SAMPLES}",
                "timed_requests": int(lat_n), "p50_ms": _num(lat_p50),
                "p95_ms": _num(lat_p95) if int(lat_n) >= MIN_SAMPLES else None,
                "p95_note": None if int(lat_n) >= MIN_SAMPLES else f"n < {MIN_SAMPLES}",
            })
            if int(meas_n) > 0 and meas_tps is not None:
                row.update({"tokens_per_s": float(meas_tps), "tokens_per_s_basis": "measured", "tokens_per_s_samples": int(meas_n)})
            elif int(est_ms) > 0:
                row.update({"tokens_per_s": int(est_out) * 1000.0 / int(est_ms), "tokens_per_s_basis": "estimated",
                            "tokens_per_s_samples": 0})
            else:
                row.update({"tokens_per_s": None, "tokens_per_s_basis": None, "tokens_per_s_samples": 0})
            win = row["context_window"]
            row["context_p95_pct"] = (row["context_p95_tokens"] / win) if win and row["context_p95_tokens"] is not None else None
        t = tt.get(name)
        if t is not None and int(t[1]) > 0:
            row.update({"ttft_p50_ms": float(t[2]), "ttft_p95_ms": float(t[3]) if int(t[1]) >= MIN_SAMPLES else None,
                        "ttft_samples": int(t[1])})
        else:
            row.update({"ttft_p50_ms": None, "ttft_p95_ms": None, "ttft_samples": 0})
        out.append(row)
    return out


def top_models(rows: list) -> list:
    """The models drawn one by one: the TOP_MODELS with the most calls."""
    return [r["model"] for r in sorted(rows, key=lambda r: (-r["calls"], r["model"]))[:TOP_MODELS]]


def bucket_starts(range_id: str, now_s: float) -> list:
    """The bucket starts (ms) of the window, oldest first (at most MAX_POINTS). A bucket with no calls is listed with no
    values: the charts show a gap, never a zero."""
    b = BUCKET_S[range_id]
    first = int((now_s - RANGES[range_id][0] * 3600) // b) * b
    last = int(now_s // b) * b
    return [t * 1000 for t in range(first, last + 1, b)][:MAX_POINTS]


def build_summary(range_id: str, now_s: float, rows: list, cells: dict, lat_rows: list, totals: dict) -> dict:
    """The summary body. `cells`: {key: Spend} of the spend scan keyed by `series_key`; `lat_rows`: LATENCY_SERIES_SQL rows."""
    top = top_models(rows)
    per_bucket: dict = {}
    for key, spend in cells.items():
        t = int(key.split(SEP, 1)[0]) * 1000
        slot = per_bucket.setdefault(t, {})
        for model, v in (spend.get("by_model") or {}).items():
            e = slot.setdefault(model if model in top else OTHER, {"cost": 0.0, "calls": 0})
            e["cost"] += float(v.get("cost_usd") or 0.0)
            e["calls"] += int(v.get("requests") or 0)
    p95: dict = {}
    for t, model, n, _p50, q95 in lat_rows:
        if model in top and q95 is not None and int(n) >= MIN_SAMPLES:
            p95.setdefault(int(t) * 1000, {})[model] = float(q95)
    points = []
    for t in bucket_starts(range_id, now_s):
        slot = per_bucket.get(t, {})
        points.append({"t": t, "spend": {k: round(v["cost"], 6) for k, v in slot.items()},
                       "calls": {k: v["calls"] for k, v in slot.items()}, "p95_ms": p95.get(t, {})})
    return {"range": range_id, "hours": RANGES[range_id][0], "bucket_s": BUCKET_S[range_id], "available": True,
            "models": rows, "totals": totals, "series": {"top": top, "other": OTHER, "points": points}}


def build_series(model: str, range_id: str, now_s: float, cells: dict, lat_rows: list, hist_rows: list, ctx: Optional[tuple],
                 window: Optional[int], tools: Optional[list], label: Callable[[str], Optional[str]]) -> dict:
    """The detail body of one model. `cells` as in build_summary; `ctx` = (avg, p95, max, samples) of total input tokens."""
    per_bucket: dict = {}
    by_client: dict = {}
    by_agent: dict = {}
    for key, spend in cells.items():
        bucket, client, agent = (key.split(SEP) + ["", ""])[:3]
        v = (spend.get("by_model") or {}).get(model)
        if not v:
            continue
        for acc, k in ((per_bucket, int(bucket) * 1000), (by_client, client), (by_agent, agent)):
            e = acc.setdefault(k, {"cost": 0.0, "calls": 0, "inp": 0, "cr": 0, "cw": 0, "unpriced": 0, "approx": 0})
            e["cost"] += float(v.get("cost_usd") or 0.0)
            e["calls"] += int(v.get("requests") or 0)
            e["inp"] += int(v.get("input_tokens") or 0)
            e["cr"] += int(v.get("cache_read_tokens") or 0)
            e["cw"] += int(v.get("cache_write_tokens") or 0)
            e["unpriced"] += int(v.get("unpriced_requests") or 0)
            e["approx"] += int(v.get("approx_requests") or 0)
    lat = {int(t) * 1000: (int(n), _num(a), _num(b)) for t, mdl, n, a, b in lat_rows if mdl == model}
    points = []
    for t in bucket_starts(range_id, now_s):
        e = per_bucket.get(t)
        n, p50, p95 = lat.get(t, (0, None, None))
        points.append({"t": t, "calls": e["calls"] if e else 0, "cost": round(e["cost"], 6) if e else None,
                       "cache_hit": _share(e["cr"], e["inp"] + e["cr"] + e["cw"]) if e else None,
                       "p50_ms": p50 if n else None, "p95_ms": p95 if n >= MIN_SAMPLES else None})

    def split(acc: dict) -> list:
        rows = [{"key": k, "calls": v["calls"], "cost": round(v["cost"], 6), "cost_approximate": v["approx"] > 0,
                 "unpriced_requests": v["unpriced"], "cache_hit": _share(v["cr"], v["inp"] + v["cr"] + v["cw"])}
                for k, v in acc.items()]
        return sorted(rows, key=lambda r: (-r["calls"], r["key"]))

    calls = sum(v["calls"] for v in per_bucket.values())
    cost = sum(v["cost"] for v in per_bucket.values())
    unpriced = sum(v["unpriced"] for v in per_bucket.values())
    edges = list(LATENCY_EDGES_MS)
    hist = {int(b): int(n) for b, n in hist_rows}
    histogram = [{"from_ms": (edges[i - 1] if i else 0), "to_ms": (edges[i] if i < len(edges) else None),
                  "calls": hist.get(i, 0)} for i in range(len(edges) + 1)]
    context = None
    if window or (ctx is not None and ctx[0] is not None):
        have = ctx is not None and ctx[0] is not None
        enough = have and int(ctx[3]) >= MIN_SAMPLES
        context = {"window": window, "avg_tokens": float(ctx[0]) if have else None, "samples": int(ctx[3]) if have else 0,
                   "p95_note": None if enough or not have else f"n < {MIN_SAMPLES}",
                   "p95_tokens": _num(ctx[1]) if enough else None, "max_tokens": _num(ctx[2]) if have else None,
                   "p95_pct": (float(ctx[1]) / window) if enough and window and ctx[1] is not None else None,
                   "max_pct": (float(ctx[2]) / window) if have and window and ctx[2] is not None else None}
    return {"model": model, "range": range_id, "hours": RANGES[range_id][0], "bucket_s": BUCKET_S[range_id], "available": True,
            "calls": calls, "cost": round(cost, 6), "unpriced_requests": unpriced,
            "cost_per_call": (cost / (calls - unpriced)) if calls - unpriced > 0 else None,
            "points": points, "latency_histogram": histogram,
            "by_client": [{**r, "label": label(r["key"]) or (r["key"] or "(unknown)")} for r in split(by_client)],
            "by_agent_type": [{**r, "label": r["key"] or "main agent"} for r in split(by_agent)],
            "context": context,
            "tools": ({"available": True, "rows": [{"tool": t, "calls": int(n)} for t, n in tools]} if tools is not None
                      else {"available": False, "reason": "tool decisions are not recorded on this install"})}


#: The per-model figures that add up into the "(hidden)" row of an aggregate-only summary.
FLOOR_FIELDS = ("calls", "cost", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                "cache_savings", "unpriced_requests")


def floored_summary(range_id: str, now_s: float, rows: list, cells: dict, lat_rows: list, totals: dict, triples: list,
                    min_size: int) -> dict:
    """`build_summary` for an `aggregate_only` workspace: only models behind at least `min_size` people are listed, the
    rest add up into one "(hidden)" row, the series are not returned, the
    totals are the unfloored totals. When no model may be shown the rows, the series values and the totals are empty."""
    from context_compiler import group_floor_wire as gfw
    shown, res = gfw.apply_to_rows(rows, "model", FLOOR_FIELDS, triples, min_size)
    if res["suppressed_all"]:
        body = build_summary(range_id, now_s, [], {}, [], dict.fromkeys(totals))
    else:
        body = build_summary(range_id, now_s, [], {}, [], totals)  # no time series in this mode
        body["models"] = sorted(shown, key=lambda r: (r["model"] == gfw.HIDDEN, -(r["calls"] or 0), r["model"]))
        body["totals"]["models"] = len(body["models"])
    # time series (and the "__other" line) are not returned: a bucket of few people is not a group (documented)
    body["series"] = {"top": [], "other": OTHER, "points": []}
    body["group_floor"] = {"min_group_size": int(min_size), "suppressed": bool(res["suppressed_all"])}
    return body
