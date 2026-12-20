"""Action Center, phase 1 (docs/superpowers/specs/2026-11-29-action-center.md): the thin Python side.

Rust decides everything (`cc_analytics::actions`, via `_core.actions_op`): admission (no evidence, no action), the one
ranker, the roll-ups, escalation, the state machine and the verification decision. This module only
  * shapes what the existing producers already computed into the action record (the adapters: no new analysis), each
    listing its evidence with a link to the detail page that shows the same figure, and
  * calls the core.

Adapters (each returns action dicts; a figure in an action is the producer's figure, copied, never recomputed):
  advisor finding / advisor group  -> advisor.py findings (cache misses and tool failure rates are advisor rules too:
                                      `cache_loss`, and `slow_tools` with an `errors:` discriminator)
  run signals                      -> GET /api/runs/{id}/signals nodes whose tone is watch or bad
  stuck alert                      -> stuck_alerts.list_alerts rows (open episodes)
  shadow tools                     -> tool_access_store.top_unregistered rows (cc_tool_access_minutes, outcome 'unregistered')
  registry findings                -> usage_registry.registry_actions (Rust builds the records: shadow tools / MCP servers /
                                      agents, unowned assets, registered but unused 30 days)
  guard limit                      -> guard firings per limit rule (session / spend limits), rows of the guard view
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable, Optional
from urllib.parse import quote

LEVELS = ("user", "workspace", "department", "org")
#: Evidence facts kept per action (the rest is one "see all" fact on the producer's page).
MAX_WHY = 6
MAX_INSTANCES = 20

# advisor rule -> action kind (the kind decides the ranking tier in Rust)
_QUALITY_RULES = frozenset({"retried_turns", "redone_agents", "prompt_rework", "low_score_waste", "tool_repeated_rejection",
                            "plan_churn", "plan_abandoned", "ran_past_plan"})
_CACHE_RULES = frozenset({"cache_loss", "cache_write_heavy"})


_ID_OK = re.compile(r"[^A-Za-z0-9._:@-]")


def action_id(prefix: str, key: Any) -> str:
    """A stable, URL-safe action key: `prefix:key` with anything outside [A-Za-z0-9._:@-] replaced, plus a short digest of
    the original when that changed it or it is long (two different keys never collapse into one)."""
    raw = f"{prefix}:{key}"
    safe = _ID_OK.sub("_", raw)
    if safe != raw or len(safe) > 200:
        safe = safe[:190] + "~" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
    return safe


def run_link(run_id: Any, tab: str = "", **q: Any) -> str:
    """The run page path, optionally on a tab with a filter (the dashboard's own `?tab=` values)."""
    parts = [f"tab={quote(tab)}"] if tab else []
    parts += [f"{k}={quote(str(v))}" for k, v in q.items() if v is not None]
    return f"/runs/{quote(str(run_id))}" + ("?" + "&".join(parts) if parts else "")


def _fact(label: str, link: str, value: Optional[float] = None) -> dict:
    return {"label": str(label)[:300], "link": link, "value": None if value is None else float(value)}


def _epoch_ms(v: Any) -> Optional[int]:
    if v is None:
        return None
    if hasattr(v, "timestamp"):
        return int(v.timestamp() * 1000)
    if isinstance(v, str):
        from datetime import datetime
        try:
            return int(datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            return None
    return int(float(v) * (1000 if float(v) < 1e11 else 1))


# ---- advisor ---------------------------------------------------------------------------------------------------------

def advisor_kind(rule: str, discriminator: str = "") -> str:
    if rule in _CACHE_RULES:
        return "cache_miss"
    if rule == "slow_tools":
        return "tool_failure" if str(discriminator).startswith("errors:") else "latency"
    if rule in _QUALITY_RULES:
        return "quality"
    return "cost"


def finding_assets(rule: str, discriminator: str) -> list:
    """The real asset a finding was detected in, when its discriminator names one (`slow_tools` is `slow:<tool>` or
    `errors:<tool>`); every other rule names none (never invented)."""
    if rule == "slow_tools" and ":" in str(discriminator):
        name = str(discriminator).split(":", 1)[1].strip()
        return [name] if name else []
    return []


def _advisor_evidence(f: dict, run_id: str) -> list:
    out = []
    for e in f.get("evidence") or ():
        rid = e.get("run_id") or run_id
        if e.get("kind") in ("turn", "request") and e.get("turn_seq") is not None:
            link = run_link(rid, "turns", turn=e["turn_seq"])
        elif e.get("kind") == "span":
            link = run_link(rid, "trace", span=e.get("span_id"))
        elif e.get("kind") == "rule":
            link = run_link(rid, "warnings")
        else:
            link = run_link(rid, "advisor")
        out.append(_fact(e.get("label") or e.get("kind") or "evidence", link))
        if len(out) >= MAX_WHY - 1:
            break
    total = int(f.get("evidence_total") or len(out))
    out.append(_fact(f"{total} evidence item(s) on the Advisor tab", run_link(run_id, "advisor"), total))
    return out


def from_advisor_finding(f: dict, run_id: str) -> dict:
    """One Advisor finding of a run (GET /api/runs/{id}/advisor). `impact.usd_per_week` IS `usd_saved_est`: the Advisor
    tab's figure, an estimate for this run (basis `run`), never rescaled."""
    rule, disc = f.get("rule") or "", f.get("discriminator") or ""
    usd = f.get("usd_saved_est")
    has_snippet = bool(f.get("snippet"))
    applied = f.get("applied") or None
    return {
        "id": action_id("advisor", f["key"]), "kind": advisor_kind(rule, disc), "title": f.get("title") or f["key"],
        "why": _advisor_evidence(f, run_id),
        "impact": {"usd_per_week": float(usd or 0.0), "risk": "none", "quality": 0.0, "confidence": 0.7 if f.get("if_estimate") else 0.85,
                   "basis": "run", "time_lost_s": f.get("time_lost_s")},
        "severity": f.get("severity") or "low", "urgency": 0.0,
        "fix": {"type": "config" if has_snippet else "decision", "target": run_link(run_id, "advisor"),
                "who": "user", "label": "Open the fix", "text": f.get("fix") or ""},
        "verify": {"metric": "estimated saving on the same rule", "scope": f"run:{run_id}", "expected": "down"},
        "instances": [], "detected_at": f"run:{run_id}", "owner_scope": "user", "escalates_to": "workspace",
        "assets": finding_assets(rule, disc),
        "_applied_at": (applied or {}).get("applied_at") if isinstance(applied, dict) else None,
    }


def from_advisor_group(g: dict) -> dict:
    """One group of advisor.aggregate (the Overview's "Top fixes this week"): `usd_saved_est` is already the week's sum."""
    runs = [r for r in (g.get("runs") or ()) if r.get("run_id")]
    first = runs[0]["run_id"] if runs else None
    why = []
    if first:
        why.append(_fact(f"{g.get('runs_total') or len(runs)} run(s) this week, {g.get('occurrences') or 0} occurrence(s)",
                         run_link(first, "advisor"), g.get("occurrences")))
    f = {"rule": g.get("rule"), "discriminator": g.get("discriminator")}
    return {
        "id": action_id("advisor", g["key"]), "kind": advisor_kind(f["rule"] or "", f["discriminator"] or ""),
        "title": g.get("title") or g["key"], "why": why,
        "impact": {"usd_per_week": float(g.get("usd_saved_est") or 0.0), "risk": "none", "quality": 0.0,
                   "confidence": 0.7 if g.get("if_estimate") else 0.85, "basis": "week", "time_lost_s": g.get("time_lost_s")},
        "severity": g.get("severity") or "low", "urgency": 0.0,
        "fix": {"type": "config" if g.get("snippet") else "decision", "target": run_link(first, "advisor") if first else "",
                "who": "user", "label": "Open the fix", "text": g.get("fix") or ""},
        "verify": {"metric": "estimated saving on the same rule", "scope": "workspace", "expected": "down"},
        "instances": [{"label": (r.get("title") or r["run_id"])[:120], "link": run_link(r["run_id"], "advisor"),
                       "usd_per_week": float(r.get("usd_saved_est") or 0.0)} for r in runs[:MAX_INSTANCES]],
        "detected_at": "workspace", "owner_scope": "user", "escalates_to": "workspace",
        "assets": finding_assets(f["rule"] or "", f["discriminator"] or ""),
        "_applied_at": (g.get("applied") or {}).get("applied_at") if isinstance(g.get("applied"), dict) else None,
    }


# ---- run signals -----------------------------------------------------------------------------------------------------

SIGNAL_TABS = {"quality": "quality", "safety": "warnings", "enforcement": "warnings", "cost": "cost", "incident": "incidents"}
SIGNAL_KIND = {"quality": "quality", "incident": "incident", "safety": "safety", "cost": "cost",
               "enforcement": "enforcement", "coverage": "coverage"}
#: Who owns the fix of a signal: guard rules, incidents and coverage are shared things (workspace); quality and cost
#: are the run owner's.
SIGNAL_OWNER = {"quality": ("user", "workspace"), "cost": ("user", "workspace"), "safety": ("workspace", "department"),
                "enforcement": ("workspace", "department"), "incident": ("workspace", "department"),
                "coverage": ("workspace", "department")}
SIGNAL_TITLE = {"quality": "Compression is costing quality on this run", "incident": "Incidents are linked to this run",
                "safety": "Secret, PII or moderation checks fired on this run", "cost": "Some turns of this run cost far more than the rest",
                "enforcement": "Guard rules fired on this run", "coverage": "Parts of this run are not covered by all three layers"}


def _sig_link(name: str, run_id: str, turn: Optional[int] = None) -> str:
    if name == "coverage":
        return "/governance/coverage"
    tab = SIGNAL_TABS.get(name, "")
    if turn is not None and name != "incident":
        return run_link(run_id, tab, turn=turn)
    return run_link(run_id, tab)


def from_run_signals(sig: dict, run_id: str) -> list:
    """Actions for the agent node's signals that are `watch` or `bad` (tones decided in Rust by run_signals). The
    evidence value IS the chip's value; the instances are the turn nodes that carry the same tone."""
    if not sig or not isinstance(sig.get("nodes"), list):
        return []
    nodes = {n.get("id"): n for n in sig["nodes"]}
    agent = nodes.get("agent")
    if not agent:
        return []
    out = []
    for name, s in (agent.get("signals") or {}).items():
        tone = s.get("tone")
        if tone not in ("watch", "bad") or not s.get("has_data") or name not in SIGNAL_KIND:
            continue
        severity = ("critical" if name in ("safety", "incident") else "high") if tone == "bad" else ("low" if name == "coverage" else "medium")
        turns = [n for nid, n in nodes.items() if str(nid).startswith("turn:")
                 and ((n.get("signals") or {}).get(name) or {}).get("tone") in ("watch", "bad")
                 and ((n.get("signals") or {}).get(name) or {}).get("has_data")]
        owner, up = SIGNAL_OWNER[name]
        value = s.get("value")
        out.append({
            "id": f"signal:{name}:{run_id}", "kind": SIGNAL_KIND[name], "title": SIGNAL_TITLE[name],
            "why": [_fact(s.get("detail") or f"{name} {tone}", _sig_link(name, run_id), value)],
            "impact": {"usd_per_week": 0.0, "risk": "high" if tone == "bad" and name in ("safety", "incident", "enforcement") else
                       ("medium" if name in ("safety", "incident", "enforcement") else "low"),
                       "quality": 0.0, "confidence": 0.9 if name in ("safety", "enforcement", "incident") else 0.7,
                       "basis": "unknown", "time_lost_s": None},
            "severity": severity, "urgency": 0.0,
            "fix": {"type": "link", "target": _sig_link(name, run_id), "who": owner, "label": "Open the evidence"},
            "verify": {"metric": f"{name} signal of the run", "scope": f"run:{run_id}", "expected": "up" if name in ("quality", "coverage") else "down"},
            "instances": [{"label": f"Turn {n.get('turn')}", "link": _sig_link(name, run_id, n.get("turn")), "usd_per_week": 0.0}
                          for n in turns[:MAX_INSTANCES]],
            "detected_at": f"run:{run_id}", "owner_scope": owner, "escalates_to": up,
        })
    return out


# ---- stuck, shadow tools, guard limits ---------------------------------------------------------------------------------

def from_stuck_alert(a: dict) -> dict:
    """One open stuck-alert episode (stuck_alerts.list_alerts row)."""
    rid = a.get("run_id") or a.get("root_run_id")
    quiet_min = int((a.get("quiet_s") or a.get("age_s") or 0) // 60)
    thr = int(a.get("threshold_min") or 0)
    what = {"tool": f"{a.get('tool') or 'tool'} call", "model": "model call"}.get(a.get("detector"), "agent")
    sev = a.get("severity") if a.get("severity") in ("info", "low", "medium", "high", "critical") else "high"
    thr_s = max(thr * 60, 1)
    return {
        "id": action_id("stuck", a["key"]), "kind": "stuck", "title": f"A {what} is stuck: no activity for {quiet_min} min",
        "why": [_fact(f"No activity for {quiet_min} min (alert threshold {thr} min)", run_link(rid, "trace"), quiet_min)],
        "impact": {"usd_per_week": 0.0, "risk": "medium", "quality": 0.0, "confidence": 0.8, "basis": "unknown", "time_lost_s": a.get("age_s")},
        "severity": sev, "urgency": min(1.0, float(a.get("age_s") or 0) / (thr_s * 3)),
        "fix": {"type": "link", "target": run_link(rid, "trace"), "who": "user", "label": "Open the run"},
        "verify": {"metric": "open stuck alerts on the run", "scope": f"run:{rid}", "expected": "down"},
        "instances": [], "detected_at": f"run:{rid}", "owner_scope": "user", "escalates_to": "workspace",
        "first_seen_ms": _epoch_ms(a.get("raised_at")),
    }


def from_shadow_tools(rows: Iterable[dict], days: int = 7) -> list:
    """Unregistered (shadow) tools seen in the window: tool_access_store.top_unregistered rows, one action per tool."""
    out = []
    for r in rows or ():
        tool, n = str(r.get("tool") or ""), int(r.get("count") or 0)
        if not tool or n <= 0:
            continue
        link = f"/guard/tools?tool={quote(tool)}&outcome=unregistered"
        out.append({
            "id": action_id("shadow_tool", tool), "kind": "shadow_tool", "title": f"{tool} is used but not registered",
            "why": [_fact(f"{n} call(s) in {days} days, {int(r.get('workspaces') or 0)} workspace(s)", link, n)],
            "impact": {"usd_per_week": 0.0, "risk": "medium", "quality": 0.0, "confidence": 0.9, "basis": "unknown", "time_lost_s": None},
            "severity": "medium", "urgency": 0.0,
            "fix": {"type": "decision", "target": "/account/tool-access", "who": "workspace", "label": "Register or withhold it"},
            "verify": {"metric": "unregistered calls of the tool", "scope": "workspace", "expected": "down"},
            "instances": [], "detected_at": "workspace", "owner_scope": "workspace", "escalates_to": "department",
            "assets": [tool],
        })
    return out


def from_guard_limits(rows: Iterable[dict], run_id: Optional[str] = None) -> list:
    """Session / spend limit firings: rows `{rule, warned, blocked, link?}` from the guard view (one per limit rule)."""
    out = []
    for r in rows or ():
        rule, w, b = str(r.get("rule") or ""), int(r.get("warned") or 0), int(r.get("blocked") or 0)
        if not rule or w + b <= 0:
            continue
        link = r.get("link") or (run_link(run_id, "warnings") if run_id else f"/guard?rule={quote(rule)}")
        out.append({
            "id": action_id("guard_limit", rule + (f":{run_id}" if run_id else "")), "kind": "guard_limit",
            "title": f"Limit {rule} fired {w + b} time(s)",
            "why": [_fact(f"{w} warned, {b} blocked", link, w + b)],
            "impact": {"usd_per_week": 0.0, "risk": "high" if b else "medium", "quality": 0.0, "confidence": 0.9, "basis": "unknown", "time_lost_s": None},
            "severity": "high" if b else "medium", "urgency": 0.0,
            "fix": {"type": "decision", "target": "/guard", "who": "workspace", "label": "Review the limit"},
            "verify": {"metric": "firings of the limit", "scope": f"run:{run_id}" if run_id else "workspace", "expected": "down"},
            "instances": [], "detected_at": f"run:{run_id}" if run_id else "workspace", "owner_scope": "workspace",
            "escalates_to": "department",
        })
    return out


# ---- the core --------------------------------------------------------------------------------------------------------

def _core_op(payload: dict, core: Any = None) -> dict:
    if core is None:
        from context_compiler import _core as core  # noqa: PLC0415
    return json.loads(core.actions_op(json.dumps(payload, default=str)))


def seed_applied(actions: list, states: dict) -> dict:
    """An advisor fix the user marked applied (cc_advisor_actions) counts as done unless an action state says otherwise."""
    out = dict(states)
    for a in actions:
        at = a.get("_applied_at")
        ms = _epoch_ms(at)
        if ms is not None and a["id"] not in out:
            out[a["id"]] = {"status": "done", "done_at_ms": ms, "version": 0}
    return out


def clean(actions: list) -> list:
    """The record Rust reads: private `_x` keys (producer hints) dropped."""
    return [{k: v for k, v in a.items() if not k.startswith("_")} for a in actions]


def rank(actions: list, *, level: str = "local", states: Optional[dict] = None, dismissals: Optional[dict] = None,
         now_ms: int, core: Any = None, meta: Optional[dict] = None) -> dict:
    """Rust's ranked list for a viewer (`cc_analytics::actions::rank`). `meta` is the stored extras by action id
    (`{verify_from, pilot, preview}`): the verify target, pilot and preview range come back filled on each action."""
    st = seed_applied(actions, states or {})
    out = _core_op({"op": "rank", "actions": clean(actions), "states": st, "dismissals": dismissals or {},
                    "viewer": {"level": level}, "now_ms": now_ms, "meta": meta or {}}, core)
    if not out.get("ok"):
        raise ValueError(out.get("refusal", {}).get("code", "bad_input"))
    return out["result"]


def transition(current: dict, action: dict, *, now_ms: int, actor: str, core: Any = None) -> dict:
    """Rust's decision on a state change: `{"ok": True, "from", "state"}` or `{"ok": False, "refusal": {"code"}}`."""
    return _core_op({"op": "transition", "current": current, **action, "now_ms": now_ms, "actor": actor}, core)


def pilot_step(current: dict, step: dict, *, now_ms: int, core: Any = None) -> dict:
    """Rust's decision on a pilot step (`pilot|promote|apply`): `{"ok": True, "from", "state", "view"}` or a refusal."""
    return _core_op({"op": "pilot", "current": current, **step, "now_ms": now_ms}, core)


def example_request(requests: list, scope: str, content_on: bool, core: Any = None) -> Optional[dict]:
    """Rust's before/after pair for the recorded request the fix changes most, or None."""
    out = _core_op({"op": "example_request", "requests": requests, "scope": scope, "content_on": bool(content_on)}, core)
    if not out.get("ok"):
        raise ValueError(out.get("refusal", {}).get("code", "bad_input"))
    return out.get("example")


def verification_pass(items: list, now_ms: int, core: Any = None) -> list:
    """Rust's 7-day pass (`cc_analytics::actions::verification_pass`): `items` are `{id, state, current, expected}` for
    actions marked done; returns the verdicts `{id, outcome: verified|did_not_help, before, after, change}`."""
    out = _core_op({"op": "verification_pass", "items": items, "now_ms": now_ms}, core)
    if not out.get("ok"):
        raise ValueError(out.get("refusal", {}).get("code", "bad_input"))
    return out["verdicts"]


def verify(before: Optional[float], after: Optional[float], expected: str = "down", usd_per_unit: float = 1.0, core: Any = None) -> dict:
    return _core_op({"op": "verify", "before": before, "after": after, "expected": expected, "usd_per_unit": usd_per_unit}, core)["result"]
