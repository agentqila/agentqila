"""Run Advisor: ranked fixes with an estimated $ value (or time lost), each linked to its evidence.

Spec: docs/superpowers/specs/2026-10-12-run-advisor-design.md. Pure: the dashboard reads the rows
(dashboard/server.py: _DashboardDB._advisor_inputs) and this module builds GET /api/runs/{run_id}/advisor
and the Overview's "Top fixes this week" (aggregate).

A finding: {key, rule, discriminator, title, severity, occurrences, usd_saved_est, usd_per_occurrence,
time_lost_s, if_estimate, assumption, fix, snippet, evidence[], evidence_total, gaps{}}. key = rule + ":" +
discriminator: stable across runs (the Overview groups by it; applied fixes are stored under it).
Evidence: {kind: turn|request|run|span|rule (a guard rule's advisor_note firing; run_id/request_id of the firing), run_id, turn_seq, request_id, span_id, label}.
Every text field passes through redact_secrets. Rules that lack the data they need add a gap
({rule, reason}) instead of a finding.
"""
from __future__ import annotations

import json
import posixpath
import re
from datetime import datetime, timedelta
from typing import Any, Optional

from context_compiler.cost_tracker import get_pricing
from context_compiler.llm_usage import (RECOMMENDATIONS, cache_ttl, cache_write_prices, cost_of, cost_parts,
                                        is_miss, miss_cause,
                                        wrote_1h)
from context_compiler.run_timeline import _ts
from context_compiler.secret_redact import redact_secrets

RULE_IDS = ("cache_loss", "strong_subagents", "redone_agents", "retried_turns", "slow_tools", "repeated_reads",
            "cache_write_heavy", "tool_repeated_rejection", "plan_churn", "plan_abandoned", "ran_past_plan",
            "serial_subagents", "costly_subagent_type", "prompt_rework", "low_score_waste")
HIGH_USD, MEDIUM_USD = 5.0, 1.0
HIGH_TIME_S, MEDIUM_TIME_S = 600.0, 120.0
SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}
#: $ findings below this are noise and dropped by analyze (time-only findings are kept).
MIN_USD = 0.01
MAX_EVIDENCE = 20
TEXT_LEN = 400
LABEL_LEN = 160


def _text(s: Any, n: int = TEXT_LEN) -> str:
    return redact_secrets(str(s if s is not None else ""))[:n]


def _usd(x: float) -> str:
    return f"${x:.2f}" if x >= 0.01 else ("<$0.01" if x > 0 else "$0")


def severity_for(usd: Optional[float] = None, time_s: Optional[float] = None) -> str:
    """high >= $5, medium >= $1, else low; time-only findings: high >= 10 min, medium >= 2 min."""
    if usd is not None:
        return "high" if usd >= HIGH_USD else "medium" if usd >= MEDIUM_USD else "low"
    t = float(time_s or 0.0)
    return "high" if t >= HIGH_TIME_S else "medium" if t >= MEDIUM_TIME_S else "low"


def finding_key(rule: str, discriminator: str) -> str:
    return f"{rule}:{_text(discriminator, 200)}"


def evidence(kind: str, run_id: Any, label: Any, turn_seq: Optional[int] = None, request_id: Any = None,
             span_id: Any = None) -> dict:
    return {"kind": kind, "run_id": str(run_id) if run_id else None, "turn_seq": turn_seq,
            "request_id": str(request_id) if request_id else None, "span_id": str(span_id) if span_id else None,
            "label": _text(label, LABEL_LEN)}


def finding(rule: str, discriminator: str, title: str, *, occurrences: int, evidence_items, fix: str,
            usd: Optional[float] = None, time_lost_s: Optional[float] = None, assumption: str = "",
            snippet: Optional[dict] = None, if_estimate: bool = False, gaps: Optional[dict] = None) -> dict:
    items = list(evidence_items)
    n = int(occurrences)
    return {"key": finding_key(rule, discriminator), "rule": rule, "discriminator": _text(discriminator, 200),
            "title": _text(title, 200), "severity": severity_for(usd, time_lost_s), "occurrences": n,
            # 6 decimals, like the requests' cost_usd: a finding priced from one cheap request keeps its exact cost.
            "usd_saved_est": round(usd, 6) if usd is not None else None,
            "usd_per_occurrence": round(usd / n, 6) if usd is not None and n else None,
            "time_lost_s": round(time_lost_s, 2) if time_lost_s is not None else None,
            "if_estimate": bool(if_estimate), "assumption": _text(assumption), "fix": _text(fix, 1000),
            "snippet": snippet, "evidence": items[:MAX_EVIDENCE], "evidence_total": len(items),
            "gaps": dict(gaps or {})}


def rank(findings) -> list:
    return sorted(findings, key=lambda f: (SEVERITY_RANK.get(f["severity"], 2), -(f["usd_saved_est"] or 0.0),
                                           -(f["time_lost_s"] or 0.0), f["key"]))


def totals(findings) -> dict:
    return {"findings": len(findings),
            "usd_saved_est": round(sum(f["usd_saved_est"] or 0.0 for f in findings), 6),
            "time_lost_s": round(sum(f["time_lost_s"] or 0.0 for f in findings), 2)}


def _usage_calls(requests) -> dict:
    """(run_id, conversation) -> that conversation's requests with usage, in time order, each with `time`
    (datetime). A run can carry several proxy conversations (e.g. a side request next to the main one): each is
    its own cache sequence. `conversation` is "" when unknown."""
    out: dict = {}
    for r in requests or ():
        t = _ts(r.get("created_at"))
        if not r.get("has_usage") or t is None or not r.get("run_id"):
            continue
        out.setdefault((str(r["run_id"]), str(r.get("conversation") or "")), []).append(
            {**r, "time": t, "model": r.get("model") or "",
             "cache_write_1h_tokens": int(r.get("cache_write_1h_tokens") or 0)})
    for calls in out.values():
        calls.sort(key=lambda c: c["time"])
    return out


def _main_calls(root: str, requests) -> list:
    """The root run's main conversation (the one with the most calls), in time order."""
    convs = [calls for (rid, _), calls in _usage_calls(requests).items() if rid == root]
    return max(convs, key=len) if convs else []


def _cause_key(cause: str) -> str:
    """The cause's canonical key (llm_usage.RECOMMENDATIONS), else its text up to the first ":"."""
    return next((k for k in RECOMMENDATIONS if cause.startswith(k)), cause.split(":")[0])


# ── rule 1: cache loss ──

CACHE_TITLES = {
    "cache expired": "Cache expired during idle pauses",
    "model changed": "Model switches re-cached the conversation",
    "proxy restarted": "Proxy restarts re-cached the conversation",
    "system prompt or tools changed": "System prompt or tools changed mid-session",
    "conversation history changed": "Earlier messages were re-sent differently",
}
CACHE_ASSUMPTION = ("Saving = the re-written cached prefix x (cache write price - cache read price); "
                    "a hit would still have written the new turn's tokens. Misses are counted per proxy "
                    "conversation (each one's first call is a cold start), so counts can differ from the Health "
                    "tab, which counts cold starts per run.")


def miss_extra_usd(prev: Optional[dict], cur: dict) -> float:
    """What a cache miss cost over a hit: the prefix the previous call had cached, re-written instead of read."""
    if prev is None:
        return 0.0
    prefix = min(int(cur["cache_write_tokens"]), int(prev["cache_read_tokens"]) + int(prev["cache_write_tokens"]))
    if prefix <= 0:
        return 0.0
    cw = max(int(cur["cache_write_tokens"]), 1)
    w5, w1 = cache_write_prices(cur["model"])
    share_1h = min(int(cur.get("cache_write_1h_tokens") or 0), cw) / cw
    write = (1 - share_1h) * w5 + share_1h * w1
    return max(prefix * (write - get_pricing(cur["model"])["cached_input"]) / 1e6, 0.0)


def _turn_txt(t) -> str:
    return f"turn {t}" if t else "before the first turn"


def _at_turn(t) -> str:
    """"at turn N", or "before the first turn" (requests before a run's first prompt, e.g. a resumed session's)."""
    return f"at turn {t}" if t else "before the first turn"


def _cache_fix(key: str, worst: dict) -> str:
    t = worst["turn_seq"]
    turn = _at_turn(t)
    mins = worst["ttl"] // 60
    if key == "cache expired":
        return (f"You paused {worst['gap_s'] / 60:.0f} min {f'before turn {t}' if t else 'before the first turn'}; "
                f"the cache lasts {mins} min. Resume within "
                f"{mins} min, or start a fresh session (with a short summary) after a long break.")
    detail = worst["cause"].split(":", 1)[1].strip() if ":" in worst["cause"] else ""
    tail = RECOMMENDATIONS.get(key, "").format(duration=f"{mins} minutes")
    if key == "model changed":
        return f"The model switched {turn} ({detail}). {tail}"
    if key == "system prompt or tools changed":
        return f"{turn[0].upper() + turn[1:]} the system prompt or tool list changed. {tail}"
    return f"First seen {turn}. {tail}"


def rule_cache_loss(root: str, requests: list, restarts: list) -> list:
    """Cache misses by cause (llm_usage.miss_cause), each run's conversation on its own; cold starts excluded.

    Retried requests are skipped (rule 4 prices them in full, so counting their miss here would count them
    twice), as are misses with no earlier call in the run (a restart's first call: nothing to price)."""
    groups: dict = {}
    for (rid, _conv), calls in _usage_calls(requests).items():
        prev, uses_1h = None, False
        for c in calls:
            ttl = cache_ttl(uses_1h)
            cause = miss_cause(prev, c, restarts or [], ttl)
            if cause and prev is not None and not c.get("retry"):
                key = _cause_key(cause)
                usd = miss_extra_usd(prev, c)
                g = groups.setdefault(key, [])
                g.append({"run_id": rid, "request_id": c.get("request_id"), "turn_seq": c.get("turn_seq"), "usd": usd,
                          "gap_s": (c["time"] - prev["time"]).total_seconds(), "ttl": ttl,
                          "cause": cause})
            uses_1h = uses_1h or wrote_1h(c)
            prev = c
    out = []
    for key, items in groups.items():
        items.sort(key=lambda i: -i["usd"])
        # Older usage rows have no request id: their evidence is the turn.
        ev = [evidence("request" if i["request_id"] else "turn", i["run_id"], f"{_usd(i['usd'])} · {i['cause']}",
                       turn_seq=i["turn_seq"], request_id=i["request_id"]) for i in items]
        out.append(finding("cache_loss", key, CACHE_TITLES.get(key, key), occurrences=len(items), evidence_items=ev,
                           usd=sum(i["usd"] for i in items), fix=_cache_fix(key, items[0]),
                           assumption=CACHE_ASSUMPTION))
    return out


# ── rule 4: retried turns ──

#: Prompt-scoring clarity issue kinds (prompt_scoring.judges ISSUE_TYPES plus the rules' duplicates).
GAP_KINDS = ("vague", "missing", "contradiction", "structure", "duplicate")
#: A CLAUDE.md line per gap kind, suggested when the gap recurs in GAP_RECUR turns.
CLAUDE_MD_LINES = {
    "vague": "When a request is ambiguous about scope or target, ask one short clarifying question before changing files.",
    "missing": "Before starting a task, restate the goal, the files involved and how the result will be verified; ask when one is unknown.",
    "contradiction": "When instructions conflict, name the conflict and ask which one wins before acting.",
    "structure": "For multi-step requests, list the steps you will take and confirm them before starting.",
}
GAP_RECUR = 3


def claude_md_snippet(gaps: dict) -> Optional[dict]:
    lines = [CLAUDE_MD_LINES[k] for k in GAP_KINDS if k in CLAUDE_MD_LINES and int(gaps.get(k, 0)) >= GAP_RECUR]
    if not lines:
        return None
    return {"kind": "claude_md", "path": "CLAUDE.md", "content": "".join(f"- {line}\n" for line in lines),
            "note": "Add to the project's CLAUDE.md (or ~/.claude/CLAUDE.md for every project)."}


def rule_retried_turns(root: str, requests: list, prompts: dict) -> list:
    """Retried requests (the same prompt re-sent), priced; explained by the turns' prompt-scoring gaps."""
    retried = [r for r in requests or () if r.get("retry")]
    if not retried:
        return []
    gaps: dict = {}
    for p in (prompts or {}).values():
        for k in {f.get("kind") for f in p.get("findings") or () if f.get("kind") in GAP_KINDS}:
            gaps[k] = gaps.get(k, 0) + 1
    by_turn: dict = {}
    for r in retried:
        by_turn.setdefault((str(r.get("run_id") or root), r.get("turn_seq") or 0), []).append(r)
    ev, lacks = [], []
    # The root run's turns first; prompts (turn_seq -> scored prompt) are the root run's, so a subagent's turn
    # gets none.
    for rid, t in sorted(by_turn, key=lambda k: (k[0] != str(root), k[0], -k[1])):  # newest turn first
        rs, p = by_turn[(rid, t)], ((prompts or {}).get(t) or {}) if rid == str(root) else {}
        label = f"{_turn_txt(t).capitalize()}: {len(rs)} retried · {_usd(sum(float(r.get('cost_usd') or 0) for r in rs))}"
        if p.get("score") is not None:
            label += f" · prompt clarity {p['score']}"
        if p.get("text"):
            label += f" · “{_text(p['text'], 60)}”"  # redact first, then cut: a cut key would escape redaction
        ev.append(evidence("turn", rid, label, turn_seq=t))
        for f in p.get("findings") or ():
            if f.get("kind") in GAP_KINDS:
                lacks.append(f"turn {t}: {f.get('message') or f['kind']}" + (f" ({f['fix']})" if f.get("fix") else ""))
    for r in reversed(retried):  # newest first (retried is in time order)
        ev.append(evidence("request", r.get("run_id") or root, f"retried request · {_usd(float(r.get('cost_usd') or 0))}",
                           turn_seq=r.get("turn_seq"), request_id=r.get("request_id")))
    fix = "The same prompt was sent again (a retry after an error or an interrupted answer). "
    lacks = list(dict.fromkeys(lacks))  # one line per distinct gap (a turn's prompt can repeat a finding)
    fix += ("What the retried prompts lacked: " + "; ".join(lacks[:5]) + "." if lacks else
            "No prompt-quality findings for these turns (not scored, or no gaps found).")
    return [finding("retried_turns", "retry", "Retried requests", occurrences=len(retried), evidence_items=ev,
                    usd=sum(float(r.get("cost_usd") or 0.0) for r in retried), fix=fix,
                    assumption="Saving = the cost of the retried requests (that work was done twice). Caveat: an "
                               "identical prompt typed again may also be counted as a retry on sessions recorded "
                               "before Oct 12, 2026.",
                    snippet=claude_md_snippet(gaps), gaps=gaps)]


# ── rule 2: costly subagents on a strong model ──

#: One step down per top-tier family: Fable -> Opus, Opus -> Sonnet (price check via get_pricing).
STEP_DOWN = {"fable": ("claude-opus-5-5", "opus"), "opus": ("claude-sonnet-5-5", "sonnet")}
STRONG_FAMILIES = tuple(STEP_DOWN)
CHEAPER_MODEL, CHEAPER_ALIAS = STEP_DOWN["opus"]
READ_ONLY_TOOLS = frozenset({"Read", "Grep", "Glob", "WebFetch", "WebSearch", "LS", "NotebookRead", "TodoWrite"})
WRITE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
#: Review/search-like words, whole words only ("refine" or "finding" do not match).
_LIGHT = re.compile(r"\b(review(?:s|er|ers|ing)?|search(?:es|ing)?|explor(?:e|er|es|ing|ation)|research(?:es|ing)?|"
                    r"audit(?:s|or|ing)?|inspect(?:s|ion|ing)?|look ?up|find|scan(?:s|ning)?|"
                    r"summar(?:y|ies|ize|ise|izing|ising))\b", re.IGNORECASE)
_LIGHT_BASE = (("review", "review"), ("research", "research"), ("search", "search"), ("explor", "explore"),
               ("audit", "audit"), ("inspect", "inspect"), ("look", "lookup"), ("find", "find"), ("scan", "scan"),
               ("summar", "summarize"))
UNTYPED = "untyped"
#: Claude Code subagent file (.claude/agents/<name>.md): YAML front matter, then the agent's system prompt.
#: Format verified 2026-10-12 against https://code.claude.com/docs/en/sub-agents : `name` and `description`
#: required; `tools` optional, comma-separated, omitted = inherits every tool; `model` optional, accepts the
#: aliases sonnet/opus/haiku/fable, a full model id or inherit; the body is the system prompt. A project agent
#: named like a built-in (e.g. Explore) overrides it, so the snippet uses a distinct "<kind>-<alias>" name.
#: The same page lists a per-invocation `model` parameter, which takes precedence over the definition's.
AGENT_FILE = "---\nname: {name}\ndescription: {description}\n{tools}model: {model}\n---\n\n{prompt}\n"


def step_down(model: Any) -> Optional[tuple]:
    """(model id, alias) one price step below a Fable/Opus model, else None."""
    m = str(model or "").lower()
    for family, (cheaper, alias) in STEP_DOWN.items():
        if family in m and get_pricing(m)["input"] > get_pricing(cheaper)["input"]:
            return cheaper, alias
    return None


def is_strong(model: Any) -> bool:
    return step_down(model) is not None


def _slug(s: Any) -> str:
    # Redact first: a slug lowercases and re-joins the text, so a secret pattern would no longer match it.
    return re.sub(r"[^a-z0-9]+", "-", _text(s).lower()).strip("-")[:40].strip("-")


def _light_kind(agent_type: str, agent_name: str) -> str:
    """The agent type when it reads review/search-like, else the base of the matching word of the Task
    description, else ""."""
    if agent_type and _LIGHT.search(agent_type):
        return agent_type
    m = _LIGHT.search(agent_name or "")
    if not m:
        return ""
    w = m.group(1).lower()
    return next((base for prefix, base in _LIGHT_BASE if w.startswith(prefix)), w)


def agent_definition(agent_type: str, model_alias: str, tools=None) -> dict:
    """A copyable subagent definition running this kind of task on `model_alias`; `tools` (read-only tool
    names) restricts it, None inherits every tool."""
    base = _slug(agent_type) or "light-agent"
    name = f"{base}-{model_alias}"
    read_only = bool(tools) and set(tools) <= READ_ONLY_TOOLS
    prompt = ("You are a read-only helper. Search and read the code to answer the request; do not edit files. "
              "Reply with a concise summary that cites file paths and line numbers." if read_only else
              "You are a focused helper for well-scoped tasks. Keep changes small and reply with a concise summary.")
    content = AGENT_FILE.format(
        name=name, description=f"Use for {base.replace('-', ' ')} tasks that do not need the strongest model.",
        tools=f"tools: {', '.join(sorted(tools))}\n" if tools else "", model=model_alias, prompt=prompt)
    return {"kind": "agent_definition", "path": f".claude/agents/{name}.md", "content": content,
            "note": f"Save it, then spawn these tasks with subagent_type “{name}”. Check the results on a few tasks "
                    "before relying on it."}


def _strong_groups(children: list, tool_names: dict, exclude=()):
    """({(slug, step down): group}, runs on a strong model whose tools were not recorded) for rule 2."""
    groups: dict = {}
    unknown = 0
    skip = set(exclude or ())
    for c in children or ():
        if not c.get("tool_use_id") or c["run_id"] in skip:
            continue
        down = step_down(c.get("model"))
        if down is None:
            continue
        tools = set((tool_names.get(c["run_id"]) or {}).keys())
        if not tools:
            unknown += 1
            continue
        if tools & WRITE_TOOLS:
            continue
        light = _light_kind(c.get("agent_type") or "", c.get("agent_name") or "")
        read_only = tools <= READ_ONLY_TOOLS
        if not read_only and not light:
            continue
        label = (c.get("agent_type") or light) if read_only else light
        slug = _slug(label) or UNTYPED
        g = groups.setdefault((slug, down), {"label": _text(label, 60) or UNTYPED, "runs": [], "tools": set(),
                                             "all_ro": True})
        g["runs"].append(c)
        g["tools"] |= tools
        g["all_ro"] = g["all_ro"] and read_only
    return groups, unknown


def _cheaper_cost(c: dict, cheaper_model: str) -> float:
    return cost_of(cheaper_model, int(c.get("input_tokens") or 0), int(c.get("output_tokens") or 0),
                   int(c.get("cache_read_tokens") or 0), int(c.get("cache_write_tokens") or 0),
                   int(c.get("cache_write_1h_tokens") or 0))["cost"]


def strong_run_ids(children: list, tool_names: dict, exclude=()) -> set:
    """run_ids rule 2 prices (a saving above zero): their whole bill is in rule 2's actual - cheaper estimate."""
    groups, _ = _strong_groups(children, tool_names, exclude)
    return {c["run_id"] for (_, (cheaper, _)), g in groups.items() for c in g["runs"]
            if float(c.get("cost_usd") or 0.0) - _cheaper_cost(c, cheaper) > 0}


def rule_strong_subagents(children: list, tool_names: dict, exclude=()):
    """Subagent runs on Fable/Opus with recorded tools and no edits, whose tools were all read-only or whose
    type/name is review/search-like. Runs in `exclude` (redone attempts, priced by rule 3) are skipped; runs
    without recorded tools are never flagged (a gap)."""
    groups, unknown = _strong_groups(children, tool_names, exclude)
    out = []
    for (slug, (cheaper_model, alias)), g in groups.items():
        rows = []
        for c in g["runs"]:
            actual = float(c.get("cost_usd") or 0.0)
            cheaper = _cheaper_cost(c, cheaper_model)
            rows.append((max(actual - cheaper, 0.0), actual, cheaper, c))
        rows.sort(key=lambda r: -r[0])
        ev = [evidence("run", c["run_id"], f"{c.get('agent_name') or c.get('title') or c['run_id'][:8]} · "
                                           f"{c.get('model')} · {_usd(a)} → {_usd(ch)} on {alias.capitalize()}")
              for _, a, ch, c in rows]
        models = ", ".join(sorted({str(c.get("model")) for c in g["runs"]}))
        how = "only read and searched" if g["all_ro"] else "are review/search tasks by name"
        typed = slug != UNTYPED
        disc = slug if alias == CHEAPER_ALIAS else f"{slug}-{alias}"
        fix = f"{len(rows)} “{g['label']}” subagent run(s) {how} but ran on {models}. "
        fix += (f"Define a {alias.capitalize()} agent for this kind of task (snippet) and spawn them with it." if typed
                else f"Spawn them with model “{alias}” (the Task tool's per-call model), or give them a subagent type.")
        out.append(finding(
            "strong_subagents", disc, f"“{g['label']}” subagents ran on a top-tier model", occurrences=len(rows),
            evidence_items=ev, usd=sum(r[0] for r in rows), if_estimate=True, fix=fix,
            assumption=f"If {alias.capitalize()} does this work as well: the same tokens at {cheaper_model} prices "
                       f"(cache reads and writes included). Read-only = only {', '.join(sorted(READ_ONLY_TOOLS))} calls.",
            snippet=agent_definition(slug, alias, g["tools"] if g["all_ro"] else None) if typed else None))
    gaps = ([{"rule": "strong_subagents",
              "reason": f"{unknown} subagent run(s) on a top-tier model: tools not recorded, so their work could not "
                        "be classified (never flagged on the name alone)."}] if unknown else [])
    return out, gaps


# ── rule 3: redone agents ──

#: An earlier attempt shorter than this share of the kept attempt "ended early".
REDO_SHORT_RATIO = 0.2
#: A redo starts within this long after the earlier attempt ended; attempts further apart are separate tasks that
#: reuse a Task description (e.g. "Re-review final fix wave" of another feature days later).
REDO_WINDOW_S = 1800.0


def _norm_name(s: Any) -> str:
    # Redact before lowercasing: a lowercased secret may no longer match its pattern.
    return " ".join(_text(s, 10_000).lower().split())[:200]


def _redo_reason(e: dict, last: dict, status: dict, names: dict) -> Optional[str]:
    """Why an earlier attempt was redone: a reason, "" (it wasn't), or None (edits unknown: can't tell)."""
    if status.get(e["run_id"]) == "failed":
        return "failed"
    ld = float(last.get("duration_s") or 0.0)
    if ld > 0 and float(e.get("duration_s") or 0.0) < REDO_SHORT_RATIO * ld:
        return "ended early"
    mine, kept = names.get(e["run_id"]) or {}, names.get(last["run_id"]) or {}
    if not mine or not kept:
        return None
    return "made no edits" if not set(mine) & WRITE_TOOLS and set(kept) & WRITE_TOOLS else ""


def _redo_clusters(timed: list) -> list:
    """Attempts (sorted by start) split where the next one starts more than REDO_WINDOW_S after all earlier ones
    of its cluster ended."""
    out, end = [], None
    for c in timed:
        st = _ts(c["started_at"])
        if end is None or (st - end).total_seconds() > REDO_WINDOW_S:
            out.append([])
            end = None
        out[-1].append(c)
        e = _ts(c["ended_at"])
        end = e if end is None or e > end else end
    return out


def _redo_scan(children: list, agent_status: dict, tool_names: dict):
    """[(name, runs, wasted[(run, reason, kept)])] for each redone task (runs: the attempts of its clusters with a
    redo), and gap counters."""
    groups: dict = {}
    n = {"unnamed": 0, "untimed": 0, "unknown": 0}
    for c in children or ():
        if not c.get("tool_use_id"):
            continue
        name = _norm_name(c.get("agent_name"))
        if name:
            groups.setdefault(name, []).append(c)
        else:
            n["unnamed"] += 1
    out = []
    for name, runs in groups.items():
        if len(runs) < 2:
            continue
        timed = [c for c in runs if _ts(c.get("started_at")) is not None and _ts(c.get("ended_at")) is not None]
        n["untimed"] += len(runs) - len(timed)
        if len(timed) < 2:
            continue
        timed.sort(key=lambda c: (_ts(c["started_at"]), c["run_id"]))
        runs, wasted = [], []
        for cluster in _redo_clusters(timed):
            last, mine = cluster[-1], []
            for i, e in enumerate(cluster[:-1]):
                end = _ts(e["ended_at"])
                if any(_ts(r["started_at"]) < end for r in cluster[i + 1:]):
                    continue  # ran alongside a later attempt: parallel work, not a redo
                why = _redo_reason(e, last, agent_status or {}, tool_names or {})
                if why is None:
                    n["unknown"] += 1
                elif why:
                    mine.append((e, why, last))
            if mine:
                runs += cluster
                wasted += mine
        if wasted:
            out.append((name, runs, wasted))
    return out, n


def redone_run_ids(children: list, agent_status: dict, tool_names: dict) -> set:
    """run_ids of the earlier attempts rule 3 prices as redone (rule 2 skips them: no double counting)."""
    return {e["run_id"] for _, _, wasted in _redo_scan(children, agent_status, tool_names)[0] for e, _, _ in wasted}


def rule_redone_agents(children: list, agent_status: dict, tool_names: dict):
    """Subagent runs with the same Task description where an earlier attempt, not overlapping any later one,
    failed, ended early or made no edits while the kept (latest) attempt did."""
    redone, n = _redo_scan(children, agent_status, tool_names)
    out = []
    for name, runs, wasted in redone:
        ev = []
        for i, (e, why, kept) in enumerate(wasted):
            ev.append(evidence("run", e["run_id"], f"attempt {why} · {_usd(float(e.get('cost_usd') or 0))}"))
            if i == len(wasted) - 1 or wasted[i + 1][2] is not kept:  # each cluster's kept attempt after its redos
                ev.append(evidence("run", kept["run_id"], f"kept attempt · {float(kept.get('duration_s') or 0):.0f}s"))
        last = wasted[-1][2]
        reasons = ", ".join(sorted({w for _, w, _ in wasted}))
        out.append(finding(
            "redone_agents", name, f"Agent “{_text(last.get('agent_name'), 120)}” was redone", occurrences=len(wasted),
            evidence_items=ev, usd=sum(float(e.get("cost_usd") or 0.0) for e, _, _ in wasted),
            fix=f"The task ran {len(runs)} times; {len(wasted)} earlier attempt(s): {reasons}. Give the agent a clearer "
                "brief (goal, files, what done looks like) or a time limit so the first attempt completes.",
            assumption="Saving = the cost of the earlier attempts that were redone."))
    gaps = []
    if n["unnamed"]:
        gaps.append({"rule": "redone_agents",
                     "reason": f"{n['unnamed']} subagent run(s) have no Task description (names not recorded for these "
                               "subagents): redone attempts among them can't be matched."})
    if n["untimed"]:
        gaps.append({"rule": "redone_agents",
                     "reason": f"{n['untimed']} subagent run(s) lack a start or end time: not checked for redos."})
    if n["unknown"]:
        gaps.append({"rule": "redone_agents",
                     "reason": f"{n['unknown']} earlier attempt(s): tools not recorded, so whether they made edits "
                               "could not be checked."})
    return out, gaps


# ── rule 5: slow or failing tools ──

SLOW_P95_MS = 30_000.0
SLOW_MIN_CALLS = 3
ERROR_RATE = 0.2
ERROR_MIN_TRACKED = 5
#: A run with at least SHORT_MIN_CALLS timed tool calls, none longer than SHORT_MAX_MS, gets a gap: real sessions
#: have some slow calls (tests, builds), so this usually means durations were not measured from issue to result.
SHORT_MIN_CALLS = 20
SHORT_MAX_MS = 5_000.0
SLOW_FIX = {
    "Bash": "Command heads are not recorded for these calls (commands not on the allow-list, shell wrappers or chains "
            "without a nameable part, older runs, or fewer than 3 calls per command), so the slow commands can't be named "
            "(generic advice): scope test and "
            "build commands to the part you changed, add timeouts, and run long jobs in the background. "
            "p95 is {p95:.0f}s.",
}
SLOW_FIX_DEFAULT = ("{name} calls are slow (p95 {p95:.0f}s; generic advice): open the slowest calls below; repeated "
                    "slow calls of the same kind can usually be narrowed or done once and reused.")


SLOW_HEAD_MIN_CALLS = 3
SLOW_HEAD_TOP = 3
#: What a stored head may look like before the advisor echoes it: 1-2 short lower-case allow-list-style tokens.
_SAFE_HEAD = re.compile(r"^[a-z0-9][a-z0-9._+-]*( [a-z0-9][a-z0-9._-]*)?$")
SLOW_HEAD_MAX_LEN = 40
SLOW_HEADS_FIX = ("Slowest {name} commands: {heads}. Scope them to the part you changed, add timeouts, and run "
                  "long jobs in the background.")


def _slow_heads_fix(name: str, tool_head_stats: list):
    """Head-aware slow-tool text, or None. Rows are (name, head, calls, p50 ms, p95 ms, errors); a head seen in
    fewer than 3 calls, or a stored value joined with ' ; ' (several commands), is skipped."""
    rows = []
    for row in tool_head_stats or ():
        n, head, calls, _p50, p95 = row[:5]
        head = str(head or "").strip()
        if (str(n) != name or not head or len(head) > SLOW_HEAD_MAX_LEN or not _SAFE_HEAD.match(head)
                or "--" in head or p95 is None or int(calls or 0) < SLOW_HEAD_MIN_CALLS):
            continue
        rows.append((float(p95), head, int(calls)))
    if not rows:
        return None
    rows.sort(key=lambda r: -r[0])
    heads = ", ".join(f"{h} (p95 {p / 1000:.0f}s, {c} calls)" for p, h, c in rows[:SLOW_HEAD_TOP])
    return SLOW_HEADS_FIX.format(name=name, heads=heads)


def rule_slow_tools(root: str, tool_stats: list, slowest: list, untimed: int = 0, tool_head_stats: list = None):
    """Tools with p95 >= 30 s (>= 3 calls) or an error rate > 20 % of tracked calls (>= 5 tracked). Time lost,
    not $: the slowest calls' time beyond the median; failed calls x the median."""
    slow_by: dict = {}
    for name, sid, turn, ms, _start, rid in slowest or ():
        slow_by.setdefault(str(name), []).append((str(sid), turn, float(ms or 0.0), str(rid) if rid else root))
    out, any_tracked = [], False
    for name, calls, _open, p50, p95, _mx, errors, tracked in tool_stats or ():
        name, calls, tracked, errors = str(name), int(calls or 0), int(tracked or 0), int(errors or 0)
        med = float(p50 or 0.0)
        any_tracked = any_tracked or tracked > 0
        spans = sorted(slow_by.get(name, []), key=lambda s: -s[2])
        if calls >= SLOW_MIN_CALLS and p95 is not None and float(p95) >= SLOW_P95_MS and spans:
            ev = [evidence("span", rid, f"{ms / 1000:.0f}s" + (f" · turn {turn}" if turn else ""), turn_seq=turn,
                           span_id=sid) for sid, turn, ms, rid in spans]
            out.append(finding(
                "slow_tools", f"slow:{name}", f"Slow {name} calls", occurrences=len(spans), evidence_items=ev,
                time_lost_s=sum(max(ms - med, 0.0) for _, _, ms, _ in spans) / 1000,
                fix=(name == "Bash" and _slow_heads_fix(name, tool_head_stats))
                    or SLOW_FIX.get(name, SLOW_FIX_DEFAULT).format(name=name, p95=float(p95) / 1000),
                assumption="Time lost = how much the slowest calls (at most 10) took beyond this tool's median. "
                           "Time, not tokens: no $ estimate."))
        if tracked >= ERROR_MIN_TRACKED and errors / tracked > ERROR_RATE:
            out.append(finding(
                "slow_tools", f"errors:{name}", f"{name} calls often fail", occurrences=errors,
                evidence_items=[evidence("run", root, f"{errors} of {tracked} tracked {name} calls failed")],
                time_lost_s=errors * med / 1000,
                fix=f"{errors / tracked:.0%} of tracked {name} calls failed (generic advice): open the failed calls "
                    "on the Timeline; a recurring error usually means a wrong path, a missing permission or a "
                    "flaky command.",
                assumption="Rate over calls whose error status was recorded. Time lost = failed calls x the "
                           "median call (each had to be redone)."))
    gaps = ([] if any_tracked or not tool_stats else
            [{"rule": "slow_tools", "reason": "Tool error status was not recorded for this run (older data): "
                                              "failure rates were not checked."}])
    timed = sum(int(row[1] or 0) for row in tool_stats or ())
    longest = max((float(row[5]) for row in tool_stats or () if row[5] is not None), default=None)
    if timed >= SHORT_MIN_CALLS and longest is not None and longest < SHORT_MAX_MS:
        gaps.append({"rule": "slow_tools", "reason": f"No tool call of {timed} took over {SHORT_MAX_MS / 1000:.0f}s: "
                                                     "tool durations may not be recorded correctly for this session."})
    if untimed:
        gaps.append({"rule": "slow_tools", "reason": f"{untimed} tool call(s) from older data have no turn: their "
                                                     "recorded times are not per call, so they were not checked."})
    return out, gaps


# ── rule 6: repeated large reads across agents ──

REPEAT_READERS = 3


def _in_window(t: Any, window) -> bool:
    """Whether time `t` falls in window (start, end); an open end reaches now, no window keeps everything."""
    if not window:
        return True
    ts, start, end = _ts(t), _ts(window[0]), _ts(window[1]) if window[1] else None
    if ts is None or start is None:
        return ts is not None or start is None
    return start <= ts and (end is None or ts <= end)


def rule_repeated_reads(root: str, report: Optional[dict], agent_runs: dict, blended: Optional[float],
                        window=None) -> list:
    """Files the transcript shows loaded by >= 3 agents (handoff report: written by one agent, read by others).
    Saving = the repeat loads (every reader after the first) x the session's blended input price. One Claude Code
    session (one transcript) can span several runs: only reads inside this run family's `window` (start, end) count."""
    rep = report or {}
    handoffs = [h for h in (rep.get("report") or {}).get("handoffs") or () if isinstance(h, dict)]
    labels = {a.get("id"): a.get("label") for a in (rep.get("session") or {}).get("agents") or () if isinstance(a, dict)}
    files: dict = {}
    for h in sorted(handoffs, key=lambda h: str(h.get("read_time") or "")):
        f, r = str(h.get("file") or ""), str(h.get("reader") or "")
        if f and r and _in_window(h.get("read_time"), window):
            files.setdefault(f, {}).setdefault(r, int(h.get("tokens") or 0))
    price = float(blended or 0.0)
    out = []
    for f, readers in files.items():
        if len(readers) < REPEAT_READERS:
            continue
        order = list(readers.items())
        repeat = sum(t for _, t in order[1:])
        ev = [evidence("run", agent_runs.get(a) or root, f"{labels.get(a) or a} read it · {t:,} tokens") for a, t in order]
        name = posixpath.basename(f.replace("\\", "/")) or f
        out.append(finding(
            "repeated_reads", f, f"“{name}” loaded by many agents", occurrences=len(order) - 1, evidence_items=ev,
            usd=repeat * price / 1e6,
            fix=f"{len(order)} agents each loaded {name} ({repeat + order[0][1]:,} tokens in all). Pass a short "
                "summary or brief in the Task prompt instead, or have one agent read it and hand on what matters.",
            assumption=f"Saving = tokens of the repeat loads x this session's blended input price (${price:.2f}/M). "
                       "Only files an agent wrote in this session are traced (transcript handoffs)."))
    return out


def add_repeated_reads(payload: dict, report: Optional[dict], agent_runs: dict, reason: str, window=None) -> dict:
    """A copy of an analysis payload with rule 6 added (or its gap when there is no transcript report); `window`:
    the run family's (start, end), see rule_repeated_reads."""
    out = {**payload, "findings": list(payload["findings"]), "gaps": list(payload["gaps"])}
    if report is None:
        out["gaps"].append({"rule": "repeated_reads", "reason": reason})
        return out
    if out.get("blended_input_usd_per_mtok") is None:
        out["gaps"].append({"rule": "repeated_reads", "reason": "No usage recorded for this run: repeated reads "
                                                                  "could not be priced."})
        return out
    new = [f for f in rule_repeated_reads(out["run_id"], report, agent_runs or {}, out.get("blended_input_usd_per_mtok"),
                                          window)
           if f["usd_saved_est"] is None or f["usd_saved_est"] >= MIN_USD]
    out["findings"] = rank(out["findings"] + new)
    out["totals"] = totals(out["findings"])
    return out


# ── rule 7: long sessions dominated by cache writes ──

WRITE_SHARE = 0.40
CONTEXT_THRESHOLD = 150_000
COMPACTED_TOKENS = 20_000


def rule_cache_write_heavy(root: str, requests: list) -> list:
    """Cache writes > 40 % of the family's cost and the main conversation's context past 150k tokens: the turn
    where /compact (or a fresh session) would have paid off, and an estimate of what it would have saved."""
    total = write = 0.0
    for r in requests or ():
        if r.get("has_usage"):
            p = cost_parts(r.get("model") or "", int(r.get("input_tokens") or 0), int(r.get("output_tokens") or 0),
                           int(r.get("cache_read_tokens") or 0), int(r.get("cache_write_tokens") or 0),
                           int(r.get("cache_write_1h_tokens") or 0))
            total += sum(p.values())
            write += p["cache_write"]
    if total <= 0 or write / total <= WRITE_SHARE:
        return []
    main = [{**c, **{k: int(c.get(k) or 0) for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens")}}
            for c in _main_calls(root, requests)]
    ctx = [c["input_tokens"] + c["cache_read_tokens"] + c["cache_write_tokens"] for c in main]
    pivot = next((i for i, n in enumerate(ctx) if n >= CONTEXT_THRESHOLD), None)
    if pivot is None:
        return []
    # No double counting: rule 1 prices every later cache miss (its re-written prefix) and rule 4 prices retried
    # requests in full, so their writes are left out here; only the hit-path writes of a growing context remain.
    after = [c for c in main[pivot + 1:] if not c.get("retry") and not is_miss(c)]
    writes_after = sum(cost_parts(c["model"], 0, 0, 0, c["cache_write_tokens"],
                                  int(c.get("cache_write_1h_tokens") or 0))["cache_write"] for c in after)
    ratio = min(1.0, COMPACTED_TOKENS / ctx[pivot])
    p = main[pivot]
    t = p.get("turn_seq")
    return [finding(
        "cache_write_heavy", "session", "Long session dominated by cache writes", occurrences=len(after),
        evidence_items=[evidence("turn", root, f"context {ctx[pivot]:,} tokens {_at_turn(t)}", turn_seq=t),
                        evidence("request", root, "first request past the threshold", turn_seq=t,
                                 request_id=p.get("request_id"))],
        usd=writes_after * (1 - ratio),
        fix=f"Cache writes were {write / total:.0%} of this session's cost and the context passed "
            f"{CONTEXT_THRESHOLD // 1000}k tokens {_at_turn(t)}. Run /compact there, or start a fresh session "
            "with a short summary, so later turns re-cache a much smaller context.",
        assumption=f"Estimate: assumes /compact shrinks the context to about {COMPACTED_TOKENS // 1000}k tokens and "
                   "later cache writes shrink in proportion.")]


# ── analysis ──

def blended_input_price(requests: list) -> Optional[float]:
    """$/M input tokens actually paid across the requests (uncached input, cache reads and writes together;
    llm_usage.input_spend, the price behind compression_usd_saved)."""
    from context_compiler.llm_usage import input_spend
    usd, tokens = input_spend([r for r in requests or () if r.get("has_usage")])
    return round(usd / tokens * 1e6, 4) if tokens else None


def rule_note_findings(root: str, rows: Any) -> list:
    """Info findings from guard rules' advisor_note actions: rows (rule_id, rule name, actions, created_at,
    request_id, run_id) of enforced firings. One finding per (rule, note text), counting its occurrences."""
    groups: dict = {}
    for rule_id, name, actions, created_at, request_id, run_id in rows or ():
        if isinstance(actions, str):
            try:
                actions = json.loads(actions)
            except ValueError:
                continue
        for a in actions or ():
            if isinstance(a, dict) and a.get("action") == "advisor_note" and str(a.get("text") or "").strip():
                g = groups.setdefault((str(rule_id), _text(a["text"])), [])
                g.append(evidence("rule", run_id, f"{name}", request_id=request_id))
    out = []
    for (rule_id, text), items in groups.items():
        name = _text(next((n for r, n, *_ in rows if str(r) == rule_id), rule_id), 80)
        f = finding("rule_note", f"{rule_id}:{text[:80]}", name, occurrences=len(items), evidence_items=items, fix=text)
        f["severity"] = "info"
        out.append(f)
    return out


def _priced_runs(x: dict) -> set:
    """Child runs whose whole bill another rule already prices: redone attempts (rule 3, their full cost) and
    strong-model children rule 2 flags (actual - cheaper over their whole bill). Rules 1 and 4 skip these runs'
    requests rather than subtract: a miss or retry inside them is already part of that run's priced cost."""
    kids, names, status = x.get("children") or [], x.get("tool_names") or {}, x.get("agent_status") or {}
    redone = redone_run_ids(kids, status, names)
    return redone | strong_run_ids(kids, names, redone)


def _unpriced(x: dict) -> list:
    skip = x.get("_priced_runs") or set()
    return [r for r in x["requests"] if str(r.get("run_id")) not in skip] if skip else x["requests"]


def _r_cache_loss(x: dict):
    if not any(r.get("has_usage") for r in x["requests"]):
        return [], [{"rule": "cache_loss", "reason": "No usage recorded for this run: cache misses could not be checked."}]
    missing = sum(1 for r in x["requests"] if not r.get("has_usage"))
    gaps = [{"rule": "cache_loss", "reason": f"{missing} request{'s' if missing != 1 else ''} without usage not analysed."}
            ] if missing else []
    unid = int(x.get("unidentified_usage") or 0)
    if unid:
        gaps.append({"rule": "cache_loss", "reason": f"{unid} usage row(s) from older data have no request id: "
                                                     "analysed, with their turn as evidence."})
    return rule_cache_loss(x["run"]["run_id"], _unpriced(x), x.get("restarts") or []), gaps


def _r_retried_turns(x: dict):
    gaps = []
    if x["requests"] and not any(r.get("traced") for r in x["requests"]):
        gaps.append({"rule": "retried_turns", "reason": "Retries are detected from trace rows; none were recorded for this run."})
    return rule_retried_turns(x["run"]["run_id"], _unpriced(x), x.get("prompts") or {}), gaps


def _r_strong_subagents(x: dict):
    kids, names = x.get("children") or [], x.get("tool_names") or {}
    return rule_strong_subagents(kids, names, redone_run_ids(kids, x.get("agent_status") or {}, names))


def _r_redone_agents(x: dict):
    return rule_redone_agents(x.get("children") or [], x.get("agent_status") or {}, x.get("tool_names") or {})


def _r_slow_tools(x: dict):
    return rule_slow_tools(x["run"]["run_id"], x.get("tool_stats") or [], x.get("slowest") or [],
                           int(x.get("untimed_tools") or 0), x.get("tool_head_stats") or [])


def _r_cache_write_heavy(x: dict):
    return rule_cache_write_heavy(x["run"]["run_id"], x["requests"]), []


def _r_tool_decisions(x: dict):
    from context_compiler.advisor_tool_decisions import run_findings  # lazy: that module imports this one
    return run_findings(x["run"]["run_id"], x.get("tool_decisions") or []), []


# ── planning and prompt-outcome rules (thresholds are Rust: cc_rules::plan_shape, cc_analytics delegation and
#    prompt_outcome; these rules only word the findings; structure only, never a plan item or prompt title) ──

#: plan_shape divergence code -> rule id.
PLAN_RULES = {"replan_churn": "plan_churn", "abandoned": "plan_abandoned", "ran_past_plan": "ran_past_plan"}
PLAN_TITLES = {"plan_churn": "The plan was rewritten many times", "plan_abandoned": "The run ended with plan items left",
               "ran_past_plan": "Work went on after the plan was finished"}
PLAN_FIXES = {
    "plan_churn": "The plan changed shape again and again. Split the task into smaller ones, or plan in plan mode first.",
    "plan_abandoned": "The run ended with plan items still pending. If they were dropped on purpose, remove them from "
                      "the plan; if not, restate them in the next prompt.",
    "ran_past_plan": "Work continued, and cost money, after every plan item was marked done. Close the task, or add the "
                     "new work to the plan before going on.",
}
#: A sub-agent type name that is safe to show: short words of letters (an optional 1-2 digit suffix) joined by - or _. Anything
#: else (a Task description, a token, a long identifier) is shown as "(unnamed type)", never copied.
_SAFE_TYPE = re.compile(r"[A-Za-z]{1,16}[0-9]{0,2}(?:[-_][A-Za-z]{1,16}[0-9]{0,2}){0,3}")


#: First words that mark a credential (sk-..., ghp_..., xoxb-...): a label starting with one is never shown.
_CREDENTIAL_WORDS = frozenset({"sk", "pk", "rk", "ghp", "gho", "ghs", "ghu", "github", "glpat", "xox", "xoxa", "xoxb",
                               "xoxp", "xoxr", "xoxs", "akia", "eyj", "bearer", "token", "secret", "password", "key"})


def _safe_type_name(label: str) -> bool:
    """Whether a sub-agent type name may be shown: short plain words, none of them a credential marker."""
    if not _SAFE_TYPE.fullmatch(label) or redact_secrets(label) != label:
        return False
    first = re.split(r"[-_]", label.lower())[0]
    return first not in _CREDENTIAL_WORDS and not first.startswith(("akia", "eyj", "xox"))


def _int(v) -> int:
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return 0


def _plan_counts(rule: str, body: dict) -> str:
    """Integers only, from the plan body's metrics and last snapshot."""
    if rule == "plan_churn":
        return f": {_int((body.get('metrics') or {}).get('replans'))} re-plans"
    if rule == "plan_abandoned":
        snaps = [x for x in body.get("snapshots") or () if _int(x.get("items"))]
        if snaps:
            return f": {_int(snaps[-1].get('completed'))} of {_int(snaps[-1].get('items'))} done at the end"
    return ""


def _plan_findings(root: str, plans: list) -> list:
    by_rule: dict = {}
    for b in plans:
        for d in b.get("divergence") or ():
            rule = PLAN_RULES.get(d.get("code"))
            if rule:
                by_rule.setdefault(rule, []).append((b, d))
    out = []
    for rule, items in by_rule.items():
        # Labels are fixed words and integers read from the plan metrics. The divergence `detail` string is NOT copied:
        # it is counts-only by construction (cc_rules::plan_shape, assert_detail_clean), and not relying on that keeps
        # any text out of a finding.
        ev = [evidence("run", b.get("run_id"), ("main run" if not b.get("parent_run_id") else "sub-agent")
                       + _plan_counts(rule, b)) for b, d in items]
        out.append(finding(rule, "plan", PLAN_TITLES[rule], occurrences=len(items), evidence_items=ev,
                           fix=PLAN_FIXES[rule],
                           assumption="Counted from the plan snapshots the proxy recorded (counts only, matched by "
                                      "position); no dollar saving is estimated."))
    return out


def _r_planning(x: dict):
    """plan_churn, plan_abandoned, ran_past_plan, serial_subagents, costly_subagent_type, prompt_rework and
    low_score_waste from x["planning"] (built by the dashboard: plan bodies, type statistics, Rust signals). Rules
    that need plan snapshots give a gap row ("plan not recorded") when the run family has none."""
    pl = x.get("planning") or {}
    if not pl.get("available"):
        return [], []
    root = x["run"]["run_id"]
    found, gaps = [], []
    plans = pl.get("plans") or []
    if not any(b.get("recorded") for b in plans):
        gaps.append({"rule": "plan_churn", "reason": "Plan not recorded for this run: plan_churn, plan_abandoned and "
                                                     "ran_past_plan need plan snapshots, which the proxy has not "
                                                     "captured here."})
    else:
        found += _plan_findings(root, plans)
    sig = pl.get("signals") or {}
    serial = sig.get("serial") or []
    lost = sum(max(0, int(g.get("serial_ms") or 0) - int(g.get("longest_ms") or 0)) for g in serial) / 1000.0
    if serial and lost > 0:
        ev = [evidence("run", g.get("parent_run_id"), f"{g.get('serial_children')} of {g.get('siblings')} sub-agents "
                       "ran one after another") for g in serial]
        found.append(finding("serial_subagents", "serial", "Sub-agents ran one after another",
                             occurrences=len(serial), evidence_items=ev, time_lost_s=lost,
                             fix="These sub-agents ran one after another. If they do not depend on each other, spawn "
                                 "them in one turn to run in parallel.",
                             assumption="Time saved = the serial children's summed time minus the longest of them "
                                        "(what they would take together); the proxy cannot tell whether they depended "
                                        "on each other."))
    for t in pl.get("types") or []:
        if t.get("flag") != "costly_for_results":
            continue
        label = str(t.get("label") or "")
        safe = label if _safe_type_name(label) else ""
        found.append(finding("costly_subagent_type", safe or "unnamed", "A sub-agent type costs a lot for what it returned",
                             occurrences=int(t.get("runs") or 0),
                             evidence_items=[evidence("run", root, f"{safe or '(unnamed type)'}: {t.get('runs')} runs, "
                                                      f"{_usd(float(t.get('total_cost') or 0.0))} in total")],
                             fix=f"{'This' if safe else 'A'} sub-agent type costs much more than the others in this run, "
                                 "for what it gave back. Narrow its prompt, or run it on a cheaper model.",
                             snippet=agent_definition(safe, CHEAPER_ALIAS) if safe else None,
                             assumption="Judged against the other sub-agent types of this run family; no dollar saving "
                                        "is estimated."))
    rework = sig.get("rework_turns") or []
    if rework:
        found.append(finding("prompt_rework", "rework", "Follow-ups came right after the reply", occurrences=len(rework),
                             evidence_items=[evidence("turn", root, f"Turn {t}: the next prompt came quickly", turn_seq=t)
                                             for t in rework],
                             fix="The follow-up came fast after the reply; check whether the first prompt said what "
                                 "done looks like.",
                             assumption="A suspected signal only: the proxy cannot see intent or satisfaction."))
    low = sig.get("low_score_waste_turns") or []
    if low:
        found.append(finding("low_score_waste", "low_score", "Low-clarity prompts were followed by the most waste",
                             occurrences=len(low),
                             evidence_items=[evidence("turn", root, f"Turn {t}: low clarity score, high waste index",
                                                      turn_seq=t) for t in low],
                             fix="Prompts scored under 40 for clarity were followed by the most waste in this run. "
                                 "State the goal, the files involved and what done looks like.",
                             assumption="Waste index = a rank of cost, tool errors, repeated calls, cache misses and "
                                        "quick follow-ups among this run's prompts; it is not a quality score."))
    elif sig.get("low_clarity_turns") and not sig.get("waste_index_known"):
        gaps.append({"rule": "low_score_waste", "reason": "Some prompts scored low for clarity, but a waste index needs "
                                                           "at least 20 prompts in this run."})
    return found, gaps


#: Rules over the DB inputs, in order (rule 6 needs the transcript and runs per view: add_repeated_reads).
RULES = (_r_cache_loss, _r_strong_subagents, _r_redone_agents, _r_retried_turns, _r_slow_tools, _r_cache_write_heavy,
         _r_tool_decisions, _r_planning)


def analyze(inputs: dict) -> dict:
    """Findings of one run family from its DB inputs (see module docstring), ranked."""
    run = inputs["run"]
    found, gaps = [], []
    x = {**inputs, "_priced_runs": _priced_runs(inputs)}
    for rule in RULES:
        f, g = rule(x)
        found += f
        gaps += g
    found = rank([f for f in found if f["usd_saved_est"] is None or f["usd_saved_est"] >= MIN_USD])
    found += rule_note_findings(run["run_id"], inputs.get("rule_notes"))  # rule-authored notes, after the ranked ones
    children = inputs.get("children") or []
    return {"run_id": run["run_id"], "findings": found, "gaps": gaps, "partial": bool(inputs.get("truncated")),
            "totals": totals(found), "blended_input_usd_per_mtok": blended_input_price(inputs["requests"]),
            "session": {"session_id": run.get("session_id") or "", "is_subagent": bool(run.get("parent_run_id")),
                        "window": inputs.get("window"),
                        "tool_runs": {c["tool_use_id"]: c["run_id"] for c in children if c.get("tool_use_id")}}}


# ── applied fixes ──

_KEY_RE = re.compile(r"([a-z_]{1,32}):([^\x00-\x1f\x7f]{1,200})")
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def parse_advisor_action(body: Any):
    """POST /api/advisor/actions body -> fields for _DashboardDB.set_advisor_action, or a fixed error message."""
    if not isinstance(body, dict):
        return "body must be a JSON object"
    key = body.get("finding_key")
    m = _KEY_RE.fullmatch(key) if isinstance(key, str) else None
    if not m or m.group(1) not in RULE_IDS or redact_secrets(key) != key:  # keys are stored redacted only
        return "invalid finding_key"
    applied = body.get("applied", True)
    if not isinstance(applied, bool):
        return "applied must be true or false"
    run_id = body.get("run_id")
    if run_id is not None and not (isinstance(run_id, str) and _UUID_RE.fullmatch(run_id)):
        return "invalid run id"
    note = body.get("note", "")
    if not isinstance(note, str) or len(note) > 500:
        return "note must be a string of at most 500 characters"
    return {"finding_key": key, "rule": m.group(1), "discriminator": m.group(2), "applied": applied,
            "run_id": run_id.lower() if run_id else None, "note": redact_secrets(note)[:500]}


# ── weekly aggregate (Overview "Top fixes this week") ──

TOP_FIXES = 5
WEEK_DAYS = 7
AGG_RUN_LINKS = 20


#: Per-run rules the Overview shows in its Tool approvals list (tool_fixes: the weekly cross-run finding covers the
#: same refusals), so they are left out of the Top fixes groups: one place per finding. Before/after for a key marked
#: applied is still reported under "applied".
TOOL_FIX_RULES = frozenset({"tool_repeated_rejection"})

#: Rules whose findings are measured in time lost (slow and failing tools); every other rule is priced in USD.
SECONDS_RULES = frozenset({"slow_tools"})


def value_unit(key: str) -> tuple:
    """(finding field, unit) of a finding key, from its rule: one unit per key, never mixed."""
    if key.split(":", 1)[0] in SECONDS_RULES:
        return "time_lost_s", "seconds"
    return "usd_saved_est", "usd"


def before_after(key: str, applied_at: datetime, scanned: list, now: datetime) -> dict:
    """Per-week value of one finding key in scanned runs started before vs after applied_at. Not controlled:
    other changes in the same weeks count too. The unit comes from the key's rule. A matching finding without a
    value in that unit (e.g. no price) is missing, not 0: it is counted in `missing_before`/`missing_after`, and a
    period whose matching findings all lack a value is None. With no matching finding in any scanned run both
    are None (nothing observed to compare); with matches in only one period the other reads 0. `after_per_week`
    is None until the fix has been applied for a day (and for an applied_at in the future); `before_per_week`
    is None with no scanned run before applied_at."""
    field, unit = value_unit(key)
    end = min(applied_at, now)
    starts = []
    acc = {"before": [0.0, 0, 0], "after": [0.0, 0, 0]}  # [sum of known values, findings, findings missing a value]
    for item in scanned or ():
        st = _ts(item.get("started_at"))
        if st is None:
            continue
        starts.append(st)
        for f in item.get("findings") or ():
            if f.get("key") != key:
                continue
            a = acc["before" if st < applied_at else "after"]
            a[1] += 1
            if f.get(field) is None:
                a[2] += 1
            else:
                a[0] += float(f[field])
    before_days = (end - min(starts)).total_seconds() / 86400 if starts else 0.0
    after_days = (now - applied_at).total_seconds() / 86400
    seen = acc["before"][1] + acc["after"][1]

    def per_week(period: str, days: float):
        total, n, missing = acc[period]
        if not seen or (n and missing == n):
            return None
        return round(total / max(days, 1.0) * 7, 2)

    return {"unit": unit,
            "before_per_week": per_week("before", before_days) if before_days > 0 else None,
            "after_per_week": per_week("after", after_days) if after_days >= 1.0 else None,
            "before_days": round(max(before_days, 0.0), 1), "after_days": round(max(after_days, 0.0), 1),
            "missing_before": acc["before"][2], "missing_after": acc["after"][2],
            "label": "before/after, not controlled"}


def aggregate(scanned: list, actions: dict, now: datetime) -> dict:
    """Top fixes over the runs started in the last week (grouped by finding key), and before/after for every
    applied fix over all scanned runs. scanned: [{run_id, title, started_at, findings}]."""
    week_start = now - timedelta(days=WEEK_DAYS)
    groups: dict = {}
    titles: dict = {}
    for item in scanned or ():
        st = _ts(item.get("started_at"))
        for f in item.get("findings") or ():
            titles.setdefault(f["key"], f.get("title") or f["key"])
            if st is None or st < week_start or f.get("rule") in TOOL_FIX_RULES:
                continue
            g = groups.get(f["key"])
            if g is None:
                g = groups[f["key"]] = {
                    **{k: f.get(k) for k in ("key", "rule", "discriminator", "title", "fix", "assumption", "if_estimate",
                                             "snippet")},
                    "occurrences": 0, "usd_saved_est": None, "time_lost_s": None, "runs": [], "runs_total": 0, "gaps": {}}
            g["occurrences"] += int(f.get("occurrences") or 0)
            if f.get("usd_saved_est") is not None:
                g["usd_saved_est"] = (g["usd_saved_est"] or 0.0) + float(f["usd_saved_est"])
            if f.get("time_lost_s") is not None:
                g["time_lost_s"] = (g["time_lost_s"] or 0.0) + float(f["time_lost_s"])
            g["runs_total"] += 1
            if len(g["runs"]) < AGG_RUN_LINKS:
                g["runs"].append({"run_id": item["run_id"], "title": _text(item.get("title"), 200),
                                  "usd_saved_est": f.get("usd_saved_est"), "time_lost_s": f.get("time_lost_s")})
            for k, n in (f.get("gaps") or {}).items():
                g["gaps"][k] = g["gaps"].get(k, 0) + int(n)
    fixes = []
    for g in groups.values():
        g["usd_saved_est"] = round(g["usd_saved_est"], 4) if g["usd_saved_est"] is not None else None
        g["time_lost_s"] = round(g["time_lost_s"], 1) if g["time_lost_s"] is not None else None
        g["severity"] = severity_for(g["usd_saved_est"], g["time_lost_s"])
        if g["rule"] == "retried_turns":
            g["snippet"] = claude_md_snippet(g["gaps"]) or g["snippet"]
        g["applied"] = (actions or {}).get(g["key"])
        fixes.append(g)
    applied = []
    for key, a in (actions or {}).items():
        at = _ts(a.get("applied_at"))
        if at is not None:
            applied.append({"finding_key": key, "title": titles.get(key, key), "applied_at": a["applied_at"],
                            "note": a.get("note") or "", "before_after": before_after(key, at, scanned, now)})
    return {"fixes": rank(fixes)[:TOP_FIXES], "applied": applied, "week_start": week_start.isoformat()}
