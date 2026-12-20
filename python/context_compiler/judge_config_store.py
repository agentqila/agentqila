"""Storage for the governed, configurable part of a judge (design 2026-11-22): review stages and rollback, the organization
and workspace policy, saved test sets, the actions a judge took, threshold breaches and the reports built on them.

Rust decides (`_core.judge_op`): whether a step in the lifecycle is allowed and who may take it, what a policy allows, what a
verdict means, agreement with human labels, a threshold breach, the audit detail. This module reads and writes rows and
applies a decision Rust has already made; it never makes a model call and never stores judged text except the scrubbed
examples of a saved test set (refused unless content storage is on).
"""
from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from context_compiler import judge_store as js
from context_compiler.judge_store import JudgeError, op

MAX_SET_ITEMS = 200
MAX_TEXT = 8_000
POLICY_COLS = ("policy_id", "scope_kind", "scope_id", "org_id", "workspace_id", "policy", "rev", "updated_at", "updated_by")


# ---------------------------------------------------------------------------------------------------------------- policy

def get_policy_row(conn: Any, kind: str, scope_id: str) -> Optional[dict]:
    r = conn.execute(f"SELECT {', '.join(POLICY_COLS)} FROM cc_judge_policy WHERE scope_kind = %s AND scope_id = %s", (kind, scope_id)).fetchone()
    return js._row(POLICY_COLS, r) if r else None


def effective_policy(conn: Any, ws: str, org: str) -> dict:
    """The policy in force in a workspace, merged by Rust (the organization's values are ceilings; a workspace can tighten)."""
    o = get_policy_row(conn, "org", org) if org else None
    w = get_policy_row(conn, "workspace", ws)
    return op("effective_policy", {"org": (o or {}).get("policy") or {}, "workspace": (w or {}).get("policy") or {}})


def save_policy(conn: Any, kind: str, scope_id: str, org_id: str, workspace_id: Optional[str], policy: dict, rev: Optional[int], actor: str) -> dict:
    if kind not in ("org", "workspace"):
        raise JudgeError("bad_scope", 422)
    v = op("validate_policy", {"policy": policy})
    if not v["valid"]:
        raise JudgeError("invalid_policy", 422, v["errors"])
    cur = get_policy_row(conn, kind, scope_id)
    if cur is None:
        conn.execute("INSERT INTO cc_judge_policy (policy_id, scope_kind, scope_id, org_id, workspace_id, policy, updated_by) VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s)",
                     (js.new_id("jp"), kind, scope_id, org_id, workspace_id, json.dumps(policy), actor))
    else:
        if rev is not None and int(rev) != int(cur["rev"]):
            raise JudgeError("rev_conflict", 409, message="the policy changed since you loaded it")
        conn.execute("UPDATE cc_judge_policy SET policy = %s::jsonb, rev = rev + 1, updated_at = NOW(), updated_by = %s WHERE scope_kind = %s AND scope_id = %s",
                     (json.dumps(policy), actor, kind, scope_id))
    return get_policy_row(conn, kind, scope_id)  # type: ignore[return-value]


# ---------------------------------------------------------------------------------------------------------------- lifecycle

def rules_using_version(conn: Any, judge_id: str, version: int) -> list:
    """Enabled rules that run this exact version, directly or through a collection version."""
    rows = conn.execute("SELECT r.rule_id, r.name FROM cc_judge_rules r WHERE r.enabled AND ((r.target_kind = 'judge' AND r.target_id = %s AND r.target_version = %s) "
                        "OR (r.target_kind = 'collection' AND EXISTS (SELECT 1 FROM cc_judge_collection_versions v WHERE v.collection_id = r.target_id "
                        "AND v.version = r.target_version AND v.members @> jsonb_build_array(jsonb_build_object('kind','judge','id', %s::text, 'version', %s::int)))))",
                        (judge_id, version, judge_id, version)).fetchall()
    return [{"rule_id": a, "name": b} for a, b in rows]


_DENIED_403 = ("approver_required", "self_approval", "locked_by_org")


def _stage(conn: Any, judge_id: str, version: int, stage: str, actor: str) -> None:
    """Apply one step Rust allowed. `approved` freezes the version (state published); `active` pins it on the judge and retires the
    version that was active; `retired` clears the pin."""
    if stage == "in_review":
        conn.execute("UPDATE cc_judge_versions SET stage = 'in_review', submitted_by = %s, submitted_at = NOW() WHERE judge_id = %s AND version = %s", (actor, judge_id, version))
    elif stage == "draft":
        conn.execute("UPDATE cc_judge_versions SET stage = 'draft', submitted_by = '', submitted_at = NULL WHERE judge_id = %s AND version = %s", (judge_id, version))
    elif stage == "approved":
        v = js.get_version(conn, judge_id, version)
        h = js.validate_body(v["body"])  # type: ignore[index]
        conn.execute("UPDATE cc_judge_versions SET stage = 'approved', state = 'published', body_hash = %s, published_at = COALESCE(published_at, NOW()), "
                     "approved_by = %s, approved_at = NOW() WHERE judge_id = %s AND version = %s", (h, actor, judge_id, version))
    elif stage == "active":
        conn.execute("UPDATE cc_judge_versions SET stage = 'retired', retired_at = NOW() WHERE judge_id = %s AND stage = 'active' AND version <> %s", (judge_id, version))
        conn.execute("UPDATE cc_judge_versions SET stage = 'active', retired_at = NULL WHERE judge_id = %s AND version = %s", (judge_id, version))
        conn.execute("UPDATE cc_judges SET active_version = %s, rev = rev + 1 WHERE judge_id = %s", (version, judge_id))
    elif stage == "retired":
        conn.execute("UPDATE cc_judge_versions SET stage = 'retired', retired_at = NOW() WHERE judge_id = %s AND version = %s", (judge_id, version))
        conn.execute("UPDATE cc_judges SET active_version = NULL, rev = rev + 1 WHERE judge_id = %s AND active_version = %s", (judge_id, version))


def transition(conn: Any, judge_id: str, version: int, to: str, actor: str, *, policy: Optional[dict] = None, approver: bool = False) -> dict:
    """Move a version along draft > in_review > approved > active > retired. Rust decides whether it may (separation of duties, the
    review requirement, in-use, rollback eligibility); this applies it. Returns {version, rolled_back_rules}."""
    j = js.get_judge(conn, judge_id)
    v = js.get_version(conn, judge_id, version)
    if j is None or v is None:
        raise JudgeError("not_found", 404)
    if j["scope_kind"] == "system":
        raise JudgeError("read_only", 409, message="built-in judges are read-only: fork one")
    d = op("lifecycle", {"from": v["stage"], "to": to, "actor": actor, "authors": [x for x in (v["created_by"], v["edited_by"]) if x],
                         "approver": approver, "policy": policy or {}, "body": v["body"], "approved_before": bool(v["approved_by"]),
                         "in_use": bool(rules_using_version(conn, judge_id, version))})
    if not d["allowed"]:
        raise JudgeError(d["code"], 403 if d["code"] in _DENIED_403 else 409, message=d["message"])
    if to in ("in_review", "approved", "active") and v["stage"] in ("draft", "in_review"):
        js.validate_body(v["body"], policy)  # a policy that tightened since the draft was written still applies
    if to == "active" and v["stage"] == "retired":
        js.validate_body(v["body"], policy)
    old_active = j.get("active_version")
    repointed = 0
    for step in d.get("via") or [to]:
        _stage(conn, judge_id, version, step, actor)
    if d.get("rollback") and old_active and int(old_active) != version:
        repointed = conn.execute("UPDATE cc_judge_rules SET target_version = %s, rev = rev + 1, updated_at = NOW(), updated_by = %s "
                                 "WHERE target_kind = 'judge' AND target_id = %s AND target_version = %s", (version, actor, judge_id, int(old_active))).rowcount
    out = js.get_version(conn, judge_id, version)
    out["rolled_back_rules"] = repointed  # type: ignore[index]
    return out  # type: ignore[return-value]


def assert_usable(conn: Any, ws: str, org: str, rule: dict) -> None:
    """A workspace policy's enable list limits which inherited (system or organization) judges a rule may run; a judge the workspace
    owns is always usable. Rust decides (`usable`); a collection target is checked member by member at publish, not here."""
    if rule.get("target_kind") != "judge" or not rule.get("target_id"):
        return
    j = js.get_judge(conn, str(rule["target_id"]))
    if j is None:
        return
    pol = effective_policy(conn, ws, org)
    u = op("usable", {"slug": j["slug"], "scope_kind": j["scope_kind"], "policy": pol})
    if not u["usable"]:
        raise JudgeError("not_enabled_here", 409, message="this workspace's judge policy does not list this inherited judge as usable")


def history(conn: Any, judge_id: str) -> list:
    """Every version newest first with who did what, and the field-level change against the version before it."""
    rows = js.list_versions(conn, judge_id)
    bodies = {int(r[0]): r[1] for r in conn.execute("SELECT version, body FROM cc_judge_versions WHERE judge_id = %s", (judge_id,)).fetchall()}
    out = []
    for r in rows:
        prev = bodies.get(int(r["version"]) - 1)
        d = op("diff", {"before": prev, "after": bodies[int(r["version"])]}) if prev is not None else None
        out.append({**r, "changes": d["changes"] if d else [], "changed": bool(d and d["changed"])})
    return out


def diff_versions(conn: Any, judge_id: str, a: int, b: int) -> dict:
    va, vb = js.get_version(conn, judge_id, a), js.get_version(conn, judge_id, b)
    if va is None or vb is None:
        raise JudgeError("not_found", 404)
    return op("diff", {"before": va["body"], "after": vb["body"]})


# ---------------------------------------------------------------------------------------------------------------- test sets

def _clean_item(i: int, it: Any) -> dict:
    if not isinstance(it, dict):
        raise JudgeError("bad_items", 422, [{"item": i, "code": "bad_item"}])
    out = {"item_id": str(it.get("item_id") or f"item-{i + 1}")[:64]}
    for k in ("input", "response"):
        txt = str(it.get(k) or "")
        if len(txt) > MAX_TEXT:
            raise JudgeError("bad_items", 422, [{"item": i, "code": "too_long", "field": k}])
        out[k] = op("redact", {"text": txt, "pii": True})["text"]
    ctx = it.get("context") or []
    if not isinstance(ctx, list) or len(ctx) > 20:
        raise JudgeError("bad_items", 422, [{"item": i, "code": "bad_context"}])
    out["context"] = [op("redact", {"text": str(c)[:MAX_TEXT], "pii": True})["text"] for c in ctx]
    h = it.get("human")
    if h is not None:
        if isinstance(h, bool):
            out["human"] = h
        elif isinstance(h, (int, float)) and 0 <= float(h) <= 1:
            out["human"] = float(h)
        else:
            raise JudgeError("bad_items", 422, [{"item": i, "code": "bad_label"}])
    return out


def save_test_set(conn: Any, ws: str, judge_id: str, name: str, items: list, actor: str, store_content: Optional[bool], set_id: str = "") -> dict:
    """Scrubbed examples (secrets and PII replaced by markers) an admin pasted on purpose. Refused unless content storage is on."""
    if store_content is not True:
        raise JudgeError("content_storage_off", 409, message="saved test sets hold example text: turn content storage on for this workspace first")
    if not name.strip():
        raise JudgeError("bad_name", 422)
    if not isinstance(items, list) or not items or len(items) > MAX_SET_ITEMS:
        raise JudgeError("bad_items", 422, message=f"1 to {MAX_SET_ITEMS} items")
    clean = [_clean_item(i, it) for i, it in enumerate(items)]
    if set_id:
        n = conn.execute("UPDATE cc_judge_test_sets SET name = %s, items = %s::jsonb, judge_id = %s, rev = rev + 1 WHERE set_id = %s AND workspace_id = %s",
                         (name.strip()[:120], json.dumps(clean), judge_id, set_id, ws)).rowcount
        if not n:
            raise JudgeError("not_found", 404)
        sid = set_id
    else:
        sid = js.new_id("ts")
        conn.execute("INSERT INTO cc_judge_test_sets (set_id, workspace_id, judge_id, name, items, created_by) VALUES (%s,%s,%s,%s,%s::jsonb,%s)",
                     (sid, ws, judge_id, name.strip()[:120], json.dumps(clean), actor))
    return get_test_set(conn, ws, sid)  # type: ignore[return-value]


def get_test_set(conn: Any, ws: str, set_id: str) -> Optional[dict]:
    r = conn.execute("SELECT set_id, judge_id, name, items, rev, created_at, created_by FROM cc_judge_test_sets WHERE set_id = %s AND workspace_id = %s", (set_id, ws)).fetchone()
    return js._row(("set_id", "judge_id", "name", "items", "rev", "created_at", "created_by"), r) if r else None


def list_test_sets(conn: Any, ws: str, judge_id: str = "") -> list:
    q = "SELECT set_id, judge_id, name, jsonb_array_length(items), rev, created_at, created_by FROM cc_judge_test_sets WHERE workspace_id = %s"
    args: list = [ws]
    if judge_id:
        q += " AND (judge_id = %s OR judge_id = '')"
        args.append(judge_id)
    return [js._row(("set_id", "judge_id", "name", "items", "rev", "created_at", "created_by"), r) for r in conn.execute(q + " ORDER BY created_at DESC", tuple(args)).fetchall()]


def delete_test_set(conn: Any, ws: str, set_id: str) -> bool:
    return conn.execute("DELETE FROM cc_judge_test_sets WHERE set_id = %s AND workspace_id = %s", (set_id, ws)).rowcount > 0


def quality_of(results: list, items: list, threshold: float) -> dict:
    """Agreement of a judge with the human labels of a test set: Rust computes agreement, precision, recall, F1 and kappa."""
    by = {str(it.get("item_id")): it.get("human") for it in items}
    pairs = [{"judge": r["value"], "human": by[str(r["item_id"])]} for r in results if r.get("value") is not None and by.get(str(r["item_id"])) is not None]
    return op("calibration_quality", {"pairs": pairs, "threshold": threshold})


# ---------------------------------------------------------------------------------------------------------------- engine side

def record_outcome(conn: Any, ws: str, ex: dict, judge: dict, vers: dict, outcome: dict) -> int:
    """One row per action a finished execution asked for (flag, tag, alert). Content-free: ids, the verdict, the action, a tag."""
    n = 0
    for a in outcome.get("actions") or []:
        conn.execute("INSERT INTO cc_judge_action_log (workspace_id, execution_id, judge_id, judge_version, run_id, verdict, action, tag) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                     (ws, ex.get("execution_id"), judge["judge_id"], int(vers["version"]), ex.get("run_id"), outcome.get("verdict", ""), a,
                      (outcome.get("tag") or "") if a == "tag" else ""))
        n += 1
    return n


def pass_stats(conn: Any, ws: str, judge_id: str, version: Optional[int], since: datetime) -> dict:
    from context_compiler import eval_judging as ejs
    q = ("SELECT COUNT(*) FILTER (WHERE pass IS NOT NULL), COUNT(*) FILTER (WHERE pass), AVG(score) FROM cc_eval_scores "
         "WHERE workspace_id = %s AND judge_id = %s AND created_at >= %s")
    args: list = [ejs.eval_workspace(ws), judge_id, since]
    if version:
        q += " AND judge_version = %s"
        args.append(version)
    n, ok, avg = conn.execute(q, tuple(args)).fetchone()
    return {"n": int(n or 0), "passed": int(ok or 0), "pass_rate": (ok / n) if n else None, "mean_score": float(avg) if avg is not None else None}


def check_breach(conn: Any, ws: str, judge: dict, vers: dict, now: datetime) -> Optional[dict]:
    """After a score: has the judge's 24-hour pass rate fallen under its configured minimum? One row per judge version per day."""
    eff = op("effective", {"body": vers["body"]})
    b = eff.get("breach")
    if not b:
        return None
    st = pass_stats(conn, ws, judge["judge_id"], int(vers["version"]), now - timedelta(hours=24))
    r = op("breach", {"n": st["n"], "pass_rate": st["pass_rate"], "min_pass_rate": b.get("min_pass_rate"), "min_samples": b.get("min_samples")})
    if r["breach"]:
        new = conn.execute("INSERT INTO cc_judge_breaches (workspace_id, judge_id, judge_version, day, pass_rate, samples, min_pass_rate) VALUES (%s,%s,%s,%s,%s,%s,%s) "
                           "ON CONFLICT DO NOTHING", (ws, judge["judge_id"], int(vers["version"]), now.date(), st["pass_rate"], st["n"], b.get("min_pass_rate"))).rowcount
        if new and b.get("connector_ids"):  # first breach of the day only; sending can never break scoring
            try:
                from context_compiler import judge_alerts as ja
                org = (conn.execute("SELECT org_id FROM cc_workspaces WHERE workspace_id = %s", (ws,)).fetchone() or [""])[0]
                ja.notify_breach(conn, ws, org, b["connector_ids"], ja.breach_event(judge, int(vers["version"]), st["pass_rate"], st["n"], float(b.get("min_pass_rate") or 0)))
            except Exception:
                pass
    return r


def trend(conn: Any, ws: str, judge_id: str, days: int = 30, version: Optional[int] = None) -> list:
    from context_compiler import eval_judging as ejs
    days = max(1, min(int(days), 180))
    q = ("SELECT date_trunc('day', created_at)::date AS d, COUNT(*) FILTER (WHERE pass IS NOT NULL), COUNT(*) FILTER (WHERE pass), AVG(score) "
         "FROM cc_eval_scores WHERE workspace_id = %s AND judge_id = %s AND created_at >= %s")
    args: list = [ejs.eval_workspace(ws), judge_id, datetime.now(timezone.utc) - timedelta(days=days)]
    if version:
        q += " AND judge_version = %s"
        args.append(version)
    rows = conn.execute(q + " GROUP BY 1 ORDER BY 1", tuple(args)).fetchall()
    return [{"day": r[0].isoformat(), "scored": int(r[1]), "passed": int(r[2]), "pass_rate": (r[2] / r[1]) if r[1] else None,
             "mean_score": float(r[3]) if r[3] is not None else None} for r in rows]


def failures(conn: Any, ws: str, judge_id: str, limit: int = 100, version: Optional[int] = None) -> list:
    """Failed verdicts with the run they belong to. A reason appears only when it was stored (content storage on, standard privacy)."""
    from context_compiler import eval_judging as ejs
    q = ("SELECT COALESCE(trace_ref, run_id), item_id, judge_version, score, reason, created_at, execution_id FROM cc_eval_scores "
         "WHERE workspace_id = %s AND judge_id = %s AND pass = FALSE")
    args: list = [ejs.eval_workspace(ws), judge_id]
    if version:
        q += " AND judge_version = %s"
        args.append(version)
    rows = conn.execute(q + " ORDER BY created_at DESC LIMIT %s", (*args, max(1, min(int(limit), 500)))).fetchall()
    return [js._row(("run_id", "item_id", "judge_version", "score", "reason", "created_at", "execution_id"), r) for r in rows]


def verdicts(conn: Any, ws: str, judge_id: str, days: int = 14) -> list:
    """[{key, passed}] of one judge over the last days, keyed by the run or item it judged (for judge-versus-judge)."""
    from context_compiler import eval_judging as ejs
    rows = conn.execute("SELECT item_id, pass FROM cc_eval_scores WHERE workspace_id = %s AND judge_id = %s AND pass IS NOT NULL AND created_at >= %s",
                        (ejs.eval_workspace(ws), judge_id, datetime.now(timezone.utc) - timedelta(days=days))).fetchall()
    return [{"key": r[0], "passed": bool(r[1])} for r in rows]


def budget_facts(conn: Any, ws: str, org: str, judge_id: str, eff: dict, policy: dict, day: date, now: Optional[datetime] = None) -> dict:
    """The optional facts the Rust spend gate takes for a judge cap, an organization cap and a rate limit. A cap that applies but
    cannot be measured is left out of nothing: it is passed with the facts it needs, so a failure to read them denies the call."""
    f: dict = {}
    cap = eff.get("daily_cap_usd")
    pmax = policy.get("per_judge_cap_max_usd")
    cap = min([c for c in (cap, pmax) if c is not None], default=None)
    if cap is not None:
        s, r = conn.execute("SELECT COALESCE(SUM(settled_usd),0), COALESCE(SUM(reserved_usd),0) FROM cc_judge_spend_day WHERE workspace_id = %s AND day = %s AND judge_id = %s",
                            (ws, day, judge_id)).fetchone()
        f.update({"judge_cap_usd": float(cap), "judge_spent_usd": float(s), "judge_reserved_usd": float(r)})
    if policy.get("org_daily_cap_usd") is not None and org:
        s, r = conn.execute("SELECT COALESCE(SUM(d.settled_usd),0), COALESCE(SUM(d.reserved_usd),0) FROM cc_judge_spend_day d "
                            "JOIN cc_workspaces w ON w.workspace_id = d.workspace_id WHERE w.org_id = %s AND d.day = %s", (org, day)).fetchone()
        f.update({"org_cap_usd": float(policy["org_daily_cap_usd"]), "org_spent_usd": float(s), "org_reserved_usd": float(r)})
    if policy.get("rate_limit_per_min") is not None:
        at = now or datetime.now(timezone.utc)
        n = conn.execute("SELECT COUNT(*) FROM cc_judge_executions WHERE workspace_id = %s AND judge_id = %s AND finished_at > %s AND finished_at <= %s "
                         "AND state IN ('done','unscored','failed','dead')", (ws, judge_id, at - timedelta(minutes=1), at)).fetchone()[0]
        f.update({"rate_limit_per_min": float(policy["rate_limit_per_min"]), "calls_last_minute": float(n)})
    if policy.get("workspace_daily_cap_usd") is not None:
        f["ws_cap_usd_policy"] = float(policy["workspace_daily_cap_usd"])
    return f


def new_set_id() -> str:
    return "ts_" + uuid.uuid4().hex[:20]
