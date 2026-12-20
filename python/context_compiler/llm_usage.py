"""Cost of a real LLM call, from the usage numbers the provider returns.

Anthropic reports three kinds of input: tokens read from the prompt cache
(`cache_read_input_tokens`, billed at a fraction of input price), tokens
written to it (`cache_creation_input_tokens`, billed at a premium) and the rest
(`input_tokens`, full price). For agents that resend their whole conversation
every turn, the cache is usually where most of the money is saved.
"""
from __future__ import annotations

import json
from datetime import timedelta

from context_compiler.cost_tracker import get_pricing


#: Price multipliers on input for writes to the 5-minute and the 1-hour cache.
CACHE_WRITE_5M_MULTIPLIER = 1.25
CACHE_WRITE_1H_MULTIPLIER = 2.0


def cache_write_prices(model: str) -> tuple:
    """($/M for 5-minute cache writes, $/M for 1-hour cache writes) for a model."""
    p = get_pricing(model)
    return (p.get("cache_write", p["input"] * CACHE_WRITE_5M_MULTIPLIER),
            p["input"] * CACHE_WRITE_1H_MULTIPLIER)


def cost_of(model: str, input_tokens: int, output_tokens: int,
            cache_read: int = 0, cache_write: int = 0, cache_write_1h: int = 0) -> dict:
    """Actual cost, cost if nothing were cached, and the difference (USD).

    `cache_write` is the total written to the cache; `cache_write_1h` is the
    part of it that went to the 1-hour cache (2x input). The rest is priced as
    5-minute writes (1.25x input), which is also how rows recorded before the
    1-hour split was stored (cache_write_1h = 0) are priced.
    """
    p = get_pricing(model)
    # cost_parts is the one place the per-token prices are applied.
    cost = sum(cost_parts(model, input_tokens, output_tokens, cache_read, cache_write, cache_write_1h).values())
    without = ((input_tokens + cache_read + cache_write) * p["input"] + output_tokens * p["output"]) / 1e6
    return {"cost": cost, "cost_without_cache": without, "cache_savings": without - cost}


def priced_cost(model: str, input_tokens: int, output_tokens: int, cache_read: int = 0, cache_write: int = 0,
                cache_write_1h: int = 0, *, wire=None, unpriced: bool = False):
    """cost_of for a recorded call, or None when it has no price (plan 2026-11-08): the proxy recorded it unpriced,
    or the model is not in the table for that wire (or, without a wire, by the boundary rule). Every cost computed
    from usage tokens goes through here, so an unpriced call is never charged the default price."""
    from context_compiler.cost_tracker import price_known
    if unpriced or not price_known(model or "", wire=wire or None):
        return None
    return cost_of(model or "", int(input_tokens or 0), int(output_tokens or 0), int(cache_read or 0),
                   int(cache_write or 0), int(cache_write_1h or 0))


def row_cost(row: dict):
    """priced_cost of a usage row dict (its model, token columns, `upstream_wire` and `unpriced` when present): the
    USD cost, or None when unpriced."""
    r = row or {}
    c = priced_cost(str(r.get("model") or ""), r.get("input_tokens"), r.get("output_tokens"),
                    r.get("cache_read_tokens"), r.get("cache_write_tokens"), r.get("cache_write_1h_tokens"),
                    wire=r.get("upstream_wire"), unpriced=bool(r.get("unpriced")))
    return None if c is None else c["cost"]


def cost_parts(model: str, input_tokens: int, output_tokens: int,
               cache_read: int = 0, cache_write: int = 0, cache_write_1h: int = 0) -> dict:
    """Actual cost split into uncached input, cache reads, cache writes and output (USD); cost_of's cost
    is their sum."""
    p = get_pricing(model)
    w5_price, w1_price = cache_write_prices(model)
    w1 = min(max(int(cache_write_1h or 0), 0), cache_write)
    return {"input": input_tokens * p["input"] / 1e6, "cache_read": cache_read * p["cached_input"] / 1e6,
            "cache_write": ((cache_write - w1) * w5_price + w1 * w1_price) / 1e6,
            "output": output_tokens * p["output"] / 1e6}


def total_input(input_tokens, cache_read=0, cache_write=0) -> int:
    """Input-side tokens of a call ("Total input (incl. cache)"): uncached input + cache reads + cache writes.
    `cache_write` already includes the 1-hour part, so it is not added again. Never includes output."""
    return sum(max(int(v or 0), 0) for v in (input_tokens, cache_read, cache_write))


#: The per-kind token fields of a cc_llm_usage row (cache_write_1h_tokens is the 1-hour part of cache_write_tokens).
TOKEN_KIND_KEYS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens", "output_tokens")


def token_kinds(model: str, input_tokens: int, output_tokens: int, cache_read: int = 0, cache_write: int = 0,
                cache_write_1h: int = 0) -> dict:
    """The four LLM token kinds of one call (or a sum of calls of one model) kept apart, the labelled input
    total, and the cost of each kind (cost_parts)."""
    vals = [max(int(v or 0), 0) for v in (input_tokens, cache_read, cache_write, cache_write_1h, output_tokens)]
    inp, cr, cw, cw1h, out = vals
    cw1h = min(cw1h, cw)
    parts = cost_parts(model or "", inp, out, cr, cw, cw1h)
    return {"input_tokens": inp, "cache_read_tokens": cr, "cache_write_tokens": cw, "cache_write_1h_tokens": cw1h,
            "output_tokens": out, "total_input_tokens": total_input(inp, cr, cw),
            "cost_input": parts["input"], "cost_cache_read": parts["cache_read"],
            "cost_cache_write": parts["cache_write"], "cost_output": parts["output"]}


def add_token_kinds(acc: dict, kinds: dict) -> dict:
    """Adds one token_kinds result into `acc` (in place; missing keys start at 0) and returns it."""
    for k, v in kinds.items():
        acc[k] = acc.get(k, 0) + v
    return acc


def input_spend(usages) -> tuple:
    """(input-side USD, input-side tokens) over usage rows (dicts with model and the cc_llm_usage token keys):
    uncached input, cache reads and cache writes, priced by cost_parts per row's own model."""
    usd, tokens = 0.0, 0
    for u in usages or ():
        if not u:
            continue
        k = token_kinds(str(u.get("model") or ""), u.get("input_tokens"), 0, u.get("cache_read_tokens"),
                        u.get("cache_write_tokens"), u.get("cache_write_1h_tokens"))
        usd += k["cost_input"] + k["cost_cache_read"] + k["cost_cache_write"]
        tokens += k["total_input_tokens"]
    return usd, tokens


def blended_input_price(usages) -> float:
    """USD per input token actually paid over usage rows (input_spend usd / tokens); 0.0 without input. The one
    price the AQ compression $ estimate uses (trace.compression_of -> cc_runs.compression_usd_saved)."""
    usd, tokens = input_spend(usages)
    return usd / tokens if tokens else 0.0


def context_fill(model: str, input_tokens, cache_read=0, cache_write=0) -> dict:
    """How full the context window was on one LLM call: its total input (uncached + cache read + cache write)
    against the model's window (cost_tracker.context_window). window/pct are None for a model whose window is
    not known, so the caller shows the number without a gauge. pct can exceed 100 (e.g. a 1M-context beta)."""
    from context_compiler.cost_tracker import context_window
    tokens = total_input(input_tokens, cache_read, cache_write)
    window = context_window(model)
    return {"model": model or "", "tokens": tokens, "window": window,
            "pct": round(tokens / window * 100, 1) if window else None}


#: Anthropic's default cache lifetime. A gap longer than this between calls
#: lets the cache expire, so the next call has to rewrite it.
CACHE_TTL_SECONDS = 300
#: Lifetime of the 1-hour cache (used by Claude Code), once a conversation writes to it.
CACHE_TTL_1H_SECONDS = 3600


def wrote_1h(call: dict | None) -> bool:
    """Whether a call wrote to the 1-hour cache."""
    return bool(call) and (call.get("cache_write_1h_tokens") or 0) > 0


def cache_ttl(uses_1h: bool) -> int:
    """Cache lifetime in seconds: 1 hour once the conversation wrote to the 1-hour cache, else 5 minutes."""
    return CACHE_TTL_1H_SECONDS if uses_1h else CACHE_TTL_SECONDS


def is_miss(call: dict) -> bool:
    """A call that wrote more of its prompt to the cache than it read from it."""
    return call["cache_write_tokens"] > call["cache_read_tokens"]


CAUSE_RESTARTED = "proxy restarted: new AQ code changed the bytes sent for earlier turns"
CAUSE_HISTORY_CHANGED = ("conversation history changed: the system prompt still hit, but an earlier "
                         "message or tool result was sent differently (rewritten by AQ, or edited/cleared by the client)")
CAUSE_SYSTEM_CHANGED = "system prompt or tools changed (e.g. CLAUDE.md, a skill, MCP tools or settings edited)"


def cause_model_changed(prev_model: str, model: str) -> str:
    return f"model changed: {prev_model} → {model}, and caches are per model"


def cause_expired(gap_s: float, ttl: int) -> str:
    return f"cache expired: {gap_s / 60:.0f} min idle (cache lasts {ttl // 60} min)"


def recache_usd(model: str, tokens: int, uses_1h: bool) -> float:
    """USD to write `tokens` of prompt to the cache again instead of reading them from it: write price (1-hour
    price when the conversation uses the 1-hour cache, else 5-minute) minus the cache-read price."""
    p = get_pricing(model)
    w5, w1 = cache_write_prices(model)
    return max(int(tokens or 0), 0) * ((w1 if uses_1h else w5) - p["cached_input"]) / 1e6


def advice_for(cause: str, ttl: int = CACHE_TTL_SECONDS) -> str:
    """The RECOMMENDATIONS text for a cause ("" if none), with the cache duration filled in."""
    for prefix, text in RECOMMENDATIONS.items():
        if cause.startswith(prefix):
            return text.format(duration=f"{ttl // 60} minutes")
    return ""


def miss_cause(prev: dict | None, cur: dict, restarts: list, ttl: int | None = None) -> str | None:
    """Most likely reason `cur` missed the cache, or None if it hit.

    `prev` is the previous call in the same conversation; `restarts` are the
    times the proxy was (re)started. The cache only hits when the start of
    the request is byte-identical to what was stored, so the cause is
    whatever changed that start. `ttl` is the cache lifetime in seconds;
    by default 1 hour if `prev` wrote to the 1-hour cache, else 5 minutes
    (callers that know about earlier calls pass it, see `cache_ttl`).
    """
    if ttl is None:
        ttl = cache_ttl(wrote_1h(prev))
    if not is_miss(cur):
        return None
    return _cause(prev, cur, restarts, ttl)


def _cause(prev: dict | None, cur: dict, restarts: list, ttl: int) -> str:
    """miss_cause's attribution for a call already known to be a miss."""
    if prev is None:
        # The proxy tracks conversations in memory, so a restart makes an
        # ongoing conversation look new. A "first call" right after one is
        # the restart's miss, not a genuine warm-up.
        if any(timedelta(0) <= cur["time"] - r <= timedelta(minutes=10) for r in restarts):
            return CAUSE_RESTARTED
        return "first call: cache warm-up"
    if cur["model"] != prev["model"]:
        return cause_model_changed(prev["model"], cur["model"])
    gap = (cur["time"] - prev["time"]).total_seconds()
    if any(prev["time"] < r <= cur["time"] for r in restarts):
        return CAUSE_RESTARTED
    if gap > ttl:
        return cause_expired(gap, ttl)
    if cur["cache_read_tokens"] > 0:
        return CAUSE_HISTORY_CHANGED
    return CAUSE_SYSTEM_CHANGED


#: What the user can do about each kind of cache miss, keyed by cause prefix.
RECOMMENDATIONS = {
    "proxy restarted": "Restart the AQ proxy between sessions, not in the middle of one: "
                       "each restart forces the whole conversation to be cached again.",
    # {duration} is filled in from the misses: 5 minutes, or 60 for the 1-hour cache.
    "cache expired": "The cache lasts {duration}. After a longer pause the next turn re-caches "
                     "everything; for long breaks, starting a fresh session is cheaper than resuming a long one.",
    "model changed": "Avoid switching models mid-conversation: each model has its own cache, "
                     "so the switch re-caches the full history.",
    "system prompt or tools changed": "Edit CLAUDE.md, skills, MCP servers and settings between sessions; "
                                      "a change mid-session invalidates the entire cache.",
    "conversation history changed": "An earlier message or tool result was sent differently. In long sessions "
                                    "the client may clear old tool results; use /compact or start a new session "
                                    "at a natural break. If it repeats without that, report it: AQ may be rewriting history.",
}


def recommendations(causes: dict, misses: list) -> list:
    """One recommendation per miss cause, most expensive first."""
    out = []
    for cause, n in causes.items():
        if cause in RECOMMENDATIONS:
            mine = [m for m in misses if m["cause"].startswith(cause)]
            cost = sum(m["cost"] for m in mine)
            ttls = sorted({m.get("ttl", CACHE_TTL_SECONDS) for m in mine}) or [CACHE_TTL_SECONDS]
            duration = " or ".join(f"{t // 60}" for t in ttls) + " minutes"
            out.append({"cause": cause, "misses": n, "cost": round(cost, 4),
                        "advice": RECOMMENDATIONS[cause].format(duration=duration)})
    return sorted(out, key=lambda r: -r["cost"])


def cache_health(calls: list, restarts: list) -> dict:
    """Misses, their causes and cost, and an ok/warning status for one conversation.

    `calls` are in time order. Cold starts don't count as misses; warning
    means a miss happened that AQ could not attribute to an expected event.
    Once any call writes to the 1-hour cache, later gaps are judged against 1 hour.
    Calls that carry a "miss" flag (the dashboard's one rule, cc_rules::spend: computed in SQL from the stored
    rows) are misses exactly when flagged; only the cause is worked out here, against the previous call on the
    same model. Without the flag the older cache_write > cache_read heuristic decides.
    """
    misses, prev, uses_1h = [], None, False
    prev_by_model: dict = {}
    for c in calls:
        ttl = cache_ttl(uses_1h)
        if "miss" in c:
            p = prev_by_model.get(c.get("model"))
            cause = _cause(p, c, restarts, ttl) if c["miss"] else None
            if cause and cause.startswith("first call"):
                cause = CAUSE_SYSTEM_CHANGED  # its earlier call is outside the rows read
        else:
            cause = miss_cause(prev, c, restarts, ttl)
        prev_by_model[c.get("model")] = c
        if cause and not cause.startswith("first call"):
            misses.append({**c, "cause": cause, "ttl": ttl,
                           "cost": cost_of(c["model"], c["input_tokens"], c.get("output_tokens", 0),
                                           c["cache_read_tokens"], c["cache_write_tokens"],
                                           c.get("cache_write_1h_tokens") or 0)["cost"]})
        uses_1h = uses_1h or wrote_1h(c)
        prev = c
    unexpected = [m for m in misses if not m["cause"].startswith(("proxy restarted", "cache expired"))]
    causes = {}
    for m in misses:
        key = m["cause"].split(":")[0]
        causes[key] = causes.get(key, 0) + 1
    return {
        "misses": len(misses),
        "miss_cost": sum(m["cost"] for m in misses),
        "unexpected_misses": len(unexpected),
        "top_cause": max(causes, key=causes.get) if causes else None,
        "causes": causes,
        "recommendations": recommendations(causes, misses),
        "status": "warning" if unexpected else "ok",
    }


_ZERO_ROW = {"input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "cache_write_1h_tokens": 0,
             "output_tokens": 0}
_FAMILIES = ("anthropic", "openai_chat", "openai_responses")


def usage_row(model: str, usage: dict, family: str = "") -> dict:
    """Normalize a provider `usage` object into a cc_llm_usage row. The mapping is Rust's alone
    (`cc_rules::cost::UsageRow::from_usage_family`, bound as `_core.usage_row`, C3 R4 RA32); this only converts.
    `tests/fixtures/usage_rows.json` is the conformance check on Rust, Python and Node.

    `family` is `anthropic`, `openai_chat` or `openai_responses` when the caller knows it; empty (or another name)
    detects the shape. Anthropic: `cache_write_tokens` is the total cache creation, `cache_write_1h_tokens` the 1-hour
    part. OpenAI chat and Responses: the reported input includes the cached part, so input = reported - cached and
    cache read = cached (`prompt_tokens_details` / `input_tokens_details.cached_tokens`); output is the reported output
    (Responses reasoning tokens are already inside it). A usage that is not an object is an all-zero row.
    """
    from context_compiler import _core

    model = model or ""
    if not isinstance(usage, dict):
        return {"model": model, **_ZERO_ROW}
    fam = family if family in _FAMILIES else ""
    text = json.dumps(usage, default=lambda _o: None)
    row = json.loads(_core.usage_row(fam, str(model), text))
    row["model"] = model
    return row


_SPLIT_NONE = {"thinking_tokens": 0, "text_tokens": 0, "tool_tokens": 0, "output_split_basis": "none"}


def output_split(family: str, usage: dict, blocks: dict) -> dict:
    """A call's output tokens split into thinking, acting (tool) and answering (text). The split is Rust's alone
    (`cc_rules::output_split`, bound as `_core.split_output`); this only converts. `blocks` holds the byte counts
    `thinking`, `text`, `tool` and the flag `thinking_seen`. A usage that is not an object gives zeros, basis `none`."""
    from context_compiler import _core

    if not isinstance(usage, dict):
        return dict(_SPLIT_NONE)
    b = blocks if isinstance(blocks, dict) else {}
    return json.loads(_core.split_output(str(family or ""), json.dumps(usage, default=lambda _o: None),
                                         json.dumps(b, default=lambda _o: None)))


def harness_of(user_agent: str) -> str:
    """The calling harness label of a User-Agent (`claude-code`, `codex`, `sdk`, ... or `other`); never the raw value."""
    from context_compiler import _core

    return _core.classify_harness(user_agent if isinstance(user_agent, str) else "")
