"""Advisor findings from tool decisions (spec Phase B Insights). Pure; rows from tool_decisions_store.fetch_decisions.

1. Safe allow-rule suggestion: a (tool, command class) approved >= 20 times over >= 3 days in the last week with no
   refusal, for which Rust's allow-rule policy (cc_telemetry::safety, through _core.telemetry_allow_entry) returns
   an entry. Severity from the time spent waiting. Fix: that exact permissions.allow entry, as a suggestion (never
   applied). This module never builds, widens or falls back to an entry of its own.
2. Repeated rejection: the same (tool, class) refused >= 3 times in one run (rule tool_repeated_rejection, per run,
   can be marked applied), or >= 5 times in the last week (rule tool_repeated_rejection_week, weekly, never marked
   applied: it is not in advisor.RULE_IDS). Severity: the cost of the turns that proposed it. Fix: a CLAUDE.md line or
   a permissions.deny entry.
3. Approval drag: daily wait on calls approved > 95 % of the time above 10 minutes. Fix: rule 1's suggestions where
   one exists.
Wait = gap_ms (previous response end -> request: approval + tool run + client time), split across the calls of one
request and capped per request. With no rows (tool decisions switched off or never recorded) there are no findings.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import timedelta, timezone

from context_compiler import _core
from context_compiler.advisor import evidence, finding, rank
from context_compiler.secret_redact import redact_secrets

ALLOW_MIN_APPROVALS = 20
ALLOW_MIN_DAYS = 3
REJECT_RUN_MIN = 3
REJECT_CROSS_MIN = 5
WEEK_DAYS = 7
DRAG_DAILY_MIN_S = 600.0
DRAG_APPROVAL_SHARE = 0.95
GAP_CAP_S = 900.0
TOP_TOOL_FIXES = 5
REFUSED = ("rejected_user", "denied_rule", "denied_hook")
REJECT_RULE = "tool_repeated_rejection"  # per run (advisor.RULES): in advisor.RULE_IDS, so it can be marked applied
REJECT_WEEK_RULE = "tool_repeated_rejection_week"  # weekly, across runs: never marked applied (decision 12)
WAIT_ASSUMPTION = ("Wait = time from the previous response to the request carrying the result (approval + tool run + "
                   "client time), split across calls approved together and capped at 15 min per request.")
REJECT_ASSUMPTION = ("Cost = the response that proposed each refused call (its cc_llm_usage row); calls whose "
                     "proposing request is unknown add no cost.")
DRAG_OVERLAP = ("This wait includes the wait counted by the allow-rule findings: do not add the two.")
ALLOW_REACH = ("The rule lets Claude run `{label}` with any arguments without asking, and relies on Claude Code's "
               "matching (shell redirection and environment-variable prefixes are outside AQ's control).")


def _key(r: dict) -> tuple:
    return str(r.get("tool") or ""), str(r.get("command_class") or "")


def _label(tool: str, cls: str) -> str:
    return cls if tool == "Bash" and cls else tool


def _day(r: dict):
    return r["created_at"].astimezone(timezone.utc).date()


def _waits(rows: list) -> list:
    """Seconds of wait per row: its request's gap split across the request's rows, capped at GAP_CAP_S."""
    per_request = Counter(r.get("request_id") for r in rows)
    return [min(float(r["gap_ms"]) / 1000.0, GAP_CAP_S) / per_request[r.get("request_id")]
            if r.get("gap_ms") is not None else 0.0 for r in rows]


def allow_entry(tool, cls):
    """The permissions.allow entry for a (tool, class), or None when it must never be suggested. The policy
    (allowlisted Bash classes, allowlisted tools, read-verb MCP tools) is defined once, in Rust next to the
    classifier: cc_telemetry::safety. Its answer is used as is."""
    return _core.telemetry_allow_entry(str(tool or ""), str(cls or ""))


def _ev(items: list, text) -> list:
    return [evidence("request", r.get("run_id"), text(r, w), request_id=r.get("request_id"))
            for r, w in sorted(items, key=lambda p: p[0]["created_at"], reverse=True) if r.get("run_id")]


def allow_rule_suggestions(rows: list, now) -> list:
    since = now - timedelta(days=WEEK_DAYS)
    rows = [r for r in rows or () if r["created_at"] >= since and r.get("client") == "claude_code"]
    approved, refused = defaultdict(list), set()
    for r, w in zip(rows, _waits(rows)):
        if r.get("outcome") in REFUSED:
            refused.add(_key(r))
        elif r.get("outcome") == "approved":
            approved[_key(r)].append((r, w))
    out = []
    for (tool, cls), items in approved.items():
        if (tool, cls) in refused or len(items) < ALLOW_MIN_APPROVALS:
            continue
        days = {_day(r) for r, _ in items}
        if len(days) < ALLOW_MIN_DAYS:
            continue
        entry = allow_entry(tool, cls)
        if entry is None:
            continue
        label = _md_label(tool, cls)
        out.append(finding(
            "tool_allow_rule", entry, f"Allow `{label}` without asking", occurrences=len(items),
            evidence_items=_ev(items, lambda r, w: f"approved `{label}` after {w:.0f} s"),
            time_lost_s=sum(w for _, w in items), assumption=WAIT_ASSUMPTION,
            fix=(f"You approved `{label}` {len(items)} times on {len(days)} days and never refused it. Add \"{entry}\" "
                 "to permissions.allow in ~/.claude/settings.json so Claude Code stops asking. "
                 + ALLOW_REACH.format(label=label) + " This is a suggestion: AQ never changes your settings."),
            snippet={"kind": "settings_allow", "path": "~/.claude/settings.json",
                     "content": json.dumps({"permissions": {"allow": [entry]}}, indent=2) + "\n",
                     "note": "Merge into the permissions.allow list of your Claude Code settings."}))
    return out


CATCH_ALL_CLASSES = ("other", "git other")
CATCH_ALL_TOOLS = ("", "unknown")
LABEL_MAX = 80


def _clean(raw: str) -> str:
    """No backticks, quotes, control characters or newlines; whitespace collapsed; capped at LABEL_MAX."""
    text = "".join(" " if not ch.isprintable() else ch for ch in str(raw or ""))
    text = " ".join(text.replace("`", "'").replace('"', "'").split())
    return text[:LABEL_MAX] + ("..." if len(text) > LABEL_MAX else "")


def _md_label(tool: str, cls: str) -> str:
    """The label for Markdown and settings text (_clean of the tool, or of the class for Bash)."""
    return _clean(_label(tool, cls))


def _catch_all(tool: str, cls: str) -> bool:
    """A class or tool that names no single command (the classifier's catch-alls): no advice can name it."""
    return tool in CATCH_ALL_TOOLS or (tool == "Bash" and (not cls or cls in CATCH_ALL_CLASSES))


def _turns(items: list) -> dict:
    """Refused rows by the request that carried them (one refusal turn each); rows without a request id stand
    alone. Calls refused together came from one proposing response."""
    by_req: dict = {}
    for i, r in enumerate(items):
        by_req.setdefault(r.get("request_id") or ("row", i), []).append(r)
    return by_req


def _rejection_finding(key: tuple, items: list, scope: str, rule: str = REJECT_RULE) -> dict:
    client, tool, cls = key
    label = _md_label(tool, cls)
    turns = _turns(items)
    # One proposing response per request: its cost is counted once, however many calls it proposed.
    priced = [next(r["proposal_usd"] for r in rs if r.get("proposal_usd") is not None)
              for rs in turns.values() if any(r.get("proposal_usd") is not None for r in rs)]
    n = len(turns)
    # Key parts cleaned like the label (raw tool names may hold control characters, which advisor._KEY_RE refuses),
    # and redacted as parse_advisor_action requires, so Mark applied always accepts a per-run key.
    disc = f"{_clean(tool)}:{_clean(cls)}" if cls else _clean(tool)
    if client != "claude_code":
        disc = f"{_clean(client) or 'unknown'}:{disc}"  # never merged across clients
    disc = redact_secrets(disc or "unknown")
    ev = _ev([(r, 0.0) for r in items], lambda r, w: f"`{label}` {r.get('outcome')}")
    head = f"Refused {n} times {scope}"
    if _catch_all(tool, cls):
        title = "Proposed commands keep being refused"
        fix = (f"Claude keeps proposing commands you refuse ({head.lower()}), but they fall in no single command "
               "class, so no rule can name them. See the examples for what was proposed.")
        snippet = None
    elif client != "claude_code":
        title = f"`{label}` keeps being refused"
        fix = (f"The agent proposed `{label}` and it was refused {n} times {scope}. Tell the agent in its own "
               "instructions not to propose it"
               + (" (for Codex, AGENTS.md)" if client == "codex" else "") + "; see the examples.")
        snippet = None
    else:
        deny = f"Bash({label}:*)" if tool == "Bash" else label  # escaped and capped, never the raw tool name
        title = f"`{label}` keeps being refused"
        fix = (f"The agent proposed `{label}` and it was refused {n} times {scope}. Add \"Do not run `{label}`; "
               f"ask first.\" to CLAUDE.md, or block it with \"{deny}\" in permissions.deny in ~/.claude/settings.json.")
        snippet = {"kind": "claude_md", "path": "CLAUDE.md", "content": f"- Do not run `{label}`; ask first.\n",
                   "note": f"Or add \"{deny}\" to permissions.deny in ~/.claude/settings.json."}
    return finding(rule, disc, title, occurrences=n, usd=sum(priced) if priced else None,
                   assumption=REJECT_ASSUMPTION, evidence_items=ev, fix=fix, snippet=snippet)


def _rkey(r: dict) -> tuple:
    return (str(r.get("client") or ""), *_key(r))


def repeated_rejections_in_runs(rows: list) -> list:
    """(client, tool, class) refused in >= REJECT_RUN_MIN distinct requests of one run. Rows without a run are
    left out here (they count only across runs)."""
    by_run = defaultdict(list)
    for r in rows or ():
        if r.get("outcome") in REFUSED and r.get("run_id"):
            by_run[(r["run_id"], *_rkey(r))].append(r)
    groups = defaultdict(list)
    for (_, *k), items in by_run.items():
        if len(_turns(items)) >= REJECT_RUN_MIN:
            groups[tuple(k)].extend(items)
    return [_rejection_finding(k, v, "in one session") for k, v in groups.items()]


def repeated_rejections_across_runs(rows: list, now) -> list:
    since = now - timedelta(days=WEEK_DAYS)
    groups = defaultdict(list)
    for r in rows or ():
        if r.get("outcome") in REFUSED and r["created_at"] >= since:
            groups[_rkey(r)].append(r)
    out = []
    for k, items in groups.items():
        by_run = defaultdict(list)
        for r in items:
            if r.get("run_id"):
                by_run[r["run_id"]].append(r)
        per_run = max((len(_turns(v)) for v in by_run.values()), default=0)
        if len(_turns(items)) >= REJECT_CROSS_MIN or per_run >= REJECT_RUN_MIN:
            out.append(_rejection_finding(k, items, f"in the last {WEEK_DAYS} days", REJECT_WEEK_RULE))
    return out


def approval_drag(rows: list, now) -> list:
    since = now - timedelta(days=WEEK_DAYS)
    rows = [r for r in rows or () if r["created_at"] >= since]
    totals = Counter(_key(r) for r in rows)
    approved = Counter(_key(r) for r in rows if r.get("outcome") == "approved")
    always = {k for k, n in totals.items() if approved[k] / n > DRAG_APPROVAL_SHARE}
    per_day, runs_day = defaultdict(float), defaultdict(Counter)
    for r, w in zip(rows, _waits(rows)):
        if r.get("outcome") == "approved" and _key(r) in always:
            per_day[_day(r)] += w
            if r.get("run_id"):
                runs_day[_day(r)][r["run_id"]] += w
    heavy = sorted((d for d, s in per_day.items() if s > DRAG_DAILY_MIN_S), reverse=True)
    if not heavy:
        return []
    ev = [evidence("run", runs_day[d].most_common(1)[0][0], f"{d.isoformat()}: {per_day[d] / 60:.0f} min waiting on "
                   "approvals") for d in heavy if runs_day[d]]
    # Point at allow rules only when allow_rule_suggestions shows one this week (its entries are Rust's).
    suggestible = bool(allow_rule_suggestions(rows, now))
    fix = ("Most of this wait is for calls you approve almost every time. "
           + ("Add the allow rules suggested under \"Allow ... without asking\" so Claude Code stops asking for the "
              "ones that are safe to allow." if suggestible else
              "No allow rule is suggested for them: none is safe to allow with any arguments, or there are not yet "
              "enough approvals to suggest one; approving them stays your call."))
    return [finding("approval_drag", "daily", "Waiting on approvals over 10 minutes a day", occurrences=len(heavy),
                    evidence_items=ev, time_lost_s=sum(per_day[d] for d in heavy),
                    assumption=WAIT_ASSUMPTION + " " + DRAG_OVERLAP, fix=fix)]


def run_findings(root: str, rows: list) -> list:
    """Findings for one run family (the run Advisor tab): repeated refusals within a run."""
    return repeated_rejections_in_runs(rows or [])


def weekly_findings(rows: list, now) -> list:
    """Findings over the last week (Overview "Top fixes this week" -> Tool approvals), ranked. The approval_drag
    finding's time_lost_s includes the allow-rule findings' time: show them side by side, never sum them."""
    rows = rows or []
    return rank(allow_rule_suggestions(rows, now) + repeated_rejections_across_runs(rows, now)
                + approval_drag(rows, now))


def to_top_fix(f: dict) -> dict:
    """A finding in advisor.aggregate's group shape (what TopFixesPanel renders). Weekly fixes are never marked
    applied (decision 12): `applied` stays None."""
    runs = list(dict.fromkeys(e["run_id"] for e in f.get("evidence") or () if e.get("run_id")))
    return {**{k: f.get(k) for k in ("key", "rule", "discriminator", "title", "fix", "assumption", "if_estimate",
                                      "snippet", "severity", "occurrences", "usd_saved_est", "time_lost_s")},
            "runs": [{"run_id": r, "title": "", "usd_saved_est": None, "time_lost_s": None} for r in runs[:20]],
            "runs_total": len(runs), "gaps": {}, "applied": None}
