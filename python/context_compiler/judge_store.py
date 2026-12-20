"""Storage of judges, their versions, rules and metric collections (design 2026-11-21).

Rust decides (`_core.judge_op`): what a valid judge version is and its hash, what a valid rule or member list is, who
may see an object on the scope ladder. This module reads and writes the rows and enforces the lifecycle (a published
version is frozen, optimistic `rev` on rules and collections, archive is refused while an enabled rule uses the judge).
It never makes a model call and never stores judged text: a prompt is configuration (secret-scrubbed on save).
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Optional

from context_compiler import _core

RUBRIC_DIR = Path(__file__).parent / "eval_rubrics"
JUDGE_COLS = ("judge_id", "slug", "name", "description", "scope_kind", "scope_id", "org_id", "workspace_id", "owner", "status",
              "latest_version", "rev", "created_at", "created_by", "active_version")
VERSION_COLS = ("judge_id", "version", "state", "body", "body_hash", "notes", "created_at", "created_by", "published_at", "stage", "edited_by",
                "submitted_by", "submitted_at", "approved_by", "approved_at", "retired_at")
RULE_COLS = ("rule_id", "name", "scope_kind", "scope_id", "org_id", "workspace_id", "enabled", "trigger", "sample_pct", "filters",
             "target_kind", "target_id", "target_version", "daily_cap_usd", "priority", "rev", "state", "created_at", "created_by",
             "updated_at", "updated_by")
COLL_COLS = ("collection_id", "slug", "name", "description", "scope_kind", "scope_id", "org_id", "workspace_id", "owner",
             "latest_version", "status", "rev", "created_at", "created_by")


class JudgeError(Exception):
    """A refusal with a stable code, an HTTP status and optional field errors (all content-free)."""

    def __init__(self, code: str, status: int = 422, errors: Optional[list] = None, message: str = ""):
        super().__init__(message or code)
        self.code, self.status, self.errors = code, status, errors or []


def op(name: str, payload: dict) -> dict:
    return json.loads(_core.judge_op(name, json.dumps(payload, default=str)))


def stub_allowed() -> bool:
    """The `stub` provider writes fake scores and never calls a model: it exists for tests and dry runs, so it is offered and
    accepted only when CC_JUDGES_ALLOW_STUB is set (never in a normal install)."""
    import os
    return os.environ.get("CC_JUDGES_ALLOW_STUB", "").strip().lower() in ("1", "true", "yes", "on")


def schema() -> dict:
    s = op("schema", {})
    # the scopes a workspace admin may create at (org and department objects are read-only here until an org-admin route exists)
    s["creatable_scope_kinds"] = [k for k in s["scope_kinds"] if k in ("workspace", "application", "agent")]
    if not stub_allowed():
        s["providers"] = [p for p in s["providers"] if p != "stub"]
    return s


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def _row(cols: tuple, r: Any) -> dict:
    d = dict(zip(cols, r))
    for k, v in list(d.items()):
        if hasattr(v, "isoformat"):
            d[k] = v.isoformat()
        elif type(v).__name__ == "Decimal":
            d[k] = float(v)
    return d


def scrub_body(body: dict) -> dict:
    """The prompt is configuration, but a pasted secret must not be stored: every secret becomes a redaction marker."""
    from context_compiler.eval_judge import JudgeRefused, scrub
    out = dict(op("normalize_body", {"body": body})["body"]) if isinstance(body, dict) else {}
    if isinstance(out.get("prompt"), str):
        try:
            out["prompt"] = scrub(out["prompt"])[0]
        except JudgeRefused as e:
            raise JudgeError("secret_guard_unavailable", 503, message="the secret guard could not scan the criteria") from e
    return out


def validate_body(body: dict, policy: Optional[dict] = None) -> str:
    """The hash of a valid body; JudgeError with the field errors otherwise. With an effective `policy` (the organization's
    ceilings as a workspace sees them) Rust also checks the allowlists, the webhook rule and the cap ceiling."""
    r = op("validate_version", {"body": body})
    if r["valid"] and body.get("provider") == "stub" and not stub_allowed():
        raise JudgeError("invalid_version", 422, [{"field": "provider", "code": "bad_provider", "message": "Pick a provider from the list."}])
    if not r["valid"]:
        raise JudgeError("invalid_version", 422, r["errors"])
    if policy is not None:
        p = op("check_policy", {"body": body, "policy": policy})
        if not p["ok"]:
            raise JudgeError("policy_refused", 422, p["errors"])
    return r["hash"]


# ---------------------------------------------------------------------------------------------------------- built-ins

def builtin_body(d: dict) -> Optional[dict]:
    """The body of a built-in judge from a rubric file, or None when the rubric is not a single-call 0-1 judge on live
    traffic (reference-needing and multi-call rubrics are not seeded)."""
    if d.get("scale") != "1-5" or d.get("requires_expected"):
        return None
    prompt = d["prompt"]
    evidence = [e for ph, e in (("{input}", "input"), ("{output}", "response"), ("{context}", "retrieval_context")) if ph in prompt]
    if "{expected}" in prompt or not evidence:
        return None
    return {"prompt": prompt, "scale": "ordinal_1_5", "evidence": evidence, "provider": "default", "model": "", "labels": [],
            "rubric_version": int(d["version"])}


def seed_builtins(conn: Any) -> int:
    """Idempotent: one read-only system judge `sys:<rubric id>` per usable rubric file, version 1 published."""
    n = 0
    for f in sorted(RUBRIC_DIR.glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        body = builtin_body(d)
        if body is None:
            continue
        jid = f"sys:{d['id']}"
        h = validate_body(body)
        cur = conn.execute("INSERT INTO cc_judges (judge_id, slug, name, description, scope_kind, scope_id, org_id, owner, status, latest_version) "
                           "VALUES (%s, %s, %s, %s, 'system', '', '', 'system', 'active', 1) ON CONFLICT DO NOTHING",
                           (jid, d["id"], d["id"].replace("_", " ").capitalize(), "Built-in judge from the metric library.", ))
        if cur.rowcount:
            conn.execute("INSERT INTO cc_judge_versions (judge_id, version, state, stage, approved_by, approved_at, body, body_hash, published_at) "
                         "VALUES (%s, 1, 'published', 'active', 'system', NOW(), %s::jsonb, %s, NOW()) ON CONFLICT DO NOTHING", (jid, json.dumps(body), h))
            conn.execute("UPDATE cc_judges SET active_version = 1 WHERE judge_id = %s", (jid,))
            n += 1
    return n


# ---------------------------------------------------------------------------------------------------------- judges

def get_judge(conn: Any, judge_id: str) -> Optional[dict]:
    r = conn.execute(f"SELECT {', '.join(JUDGE_COLS)} FROM cc_judges WHERE judge_id = %s", (judge_id,)).fetchone()
    return _row(JUDGE_COLS, r) if r else None


def get_version(conn: Any, judge_id: str, version: int) -> Optional[dict]:
    r = conn.execute(f"SELECT {', '.join(VERSION_COLS)} FROM cc_judge_versions WHERE judge_id = %s AND version = %s", (judge_id, version)).fetchone()
    return _row(VERSION_COLS, r) if r else None


LIST_VERSION_COLS = ("version", "state", "body_hash", "notes", "created_at", "created_by", "published_at", "stage", "edited_by", "submitted_by",
                     "submitted_at", "approved_by", "approved_at", "retired_at")


def list_versions(conn: Any, judge_id: str) -> list:
    rows = conn.execute(f"SELECT {', '.join(LIST_VERSION_COLS)} FROM cc_judge_versions WHERE judge_id = %s ORDER BY version DESC", (judge_id,)).fetchall()
    return [_row(LIST_VERSION_COLS, r) for r in rows]


def list_judges(conn: Any, viewer: dict, status: str = "") -> list:
    """The judges the viewer may see (Rust decides per row), narrowest scope first; a narrower slug shadows a wider one."""
    sql = f"SELECT {', '.join(JUDGE_COLS)} FROM cc_judges" + (" WHERE status = %s" if status else "") + " ORDER BY slug, scope_kind"
    rows = [_row(JUDGE_COLS, r) for r in conn.execute(sql, (status,) if status else ()).fetchall()]
    vis = [r for r in rows if op("scope_visible", {"object": r, "viewer": viewer})["visible"]]
    best: dict = {}
    for r in vis:
        rank = op("scope_visible", {"object": r, "viewer": viewer})["rank"]
        cur = best.get(r["slug"])
        if cur is None or rank > cur[0]:
            best[r["slug"]] = (rank, r)
    shadowed = {r["judge_id"] for r in vis} - {v[1]["judge_id"] for v in best.values()}
    return [{**r, "system": r["scope_kind"] == "system", "shadowed": r["judge_id"] in shadowed} for r in vis]


def create_judge(conn: Any, *, name: str, slug: str, description: str, scope_kind: str, scope_id: str, org_id: str,
                 workspace_id: Optional[str], owner: str, body: dict, actor: str, policy: Optional[dict] = None) -> dict:
    if scope_kind == "system":
        raise JudgeError("bad_scope", 422, message="system judges are built in")
    if policy is not None and scope_kind != "org" and op("can_shadow", {"slug": slug, "policy": policy})["allowed"] is False:
        raise JudgeError("locked_by_org", 409, message="your organization locked this judge: it cannot be overridden in a workspace")
    body = scrub_body(body)
    h = validate_body(body, policy)
    jid = new_id("j")
    try:
        conn.execute("INSERT INTO cc_judges (judge_id, slug, name, description, scope_kind, scope_id, org_id, workspace_id, owner, "
                     "latest_version, created_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s)",
                     (jid, slug, name, description, scope_kind, scope_id, org_id, workspace_id, owner, actor))
    except Exception as e:  # a unique violation (same slug at the same scope) or a CHECK on the slug
        if "unique" in str(e).lower() or "duplicate" in str(e).lower():
            raise JudgeError("slug_taken", 409, message="a judge with this slug exists at this scope") from e
        raise JudgeError("bad_judge", 422, message="the name or slug is not valid") from e
    conn.execute("INSERT INTO cc_judge_versions (judge_id, version, state, stage, body, body_hash, created_by, edited_by) VALUES (%s, 1, 'draft', 'draft', %s::jsonb, %s, %s, %s)",
                 (jid, json.dumps(body), h, actor, actor))
    return get_judge(conn, jid)  # type: ignore[return-value]


def update_draft(conn: Any, judge_id: str, version: int, body: dict, actor: str, policy: Optional[dict] = None) -> dict:
    v = get_version(conn, judge_id, version)
    if v is None:
        raise JudgeError("not_found", 404)
    if v["state"] != "draft":
        raise JudgeError("version_frozen", 409, message="a published version cannot be edited: make a new draft")
    if v["stage"] == "in_review":
        raise JudgeError("in_review", 409, message="a version in review cannot be edited: withdraw it first")
    body = scrub_body(body)
    h = validate_body(body, policy)
    conn.execute("UPDATE cc_judge_versions SET body = %s::jsonb, body_hash = %s, edited_by = %s WHERE judge_id = %s AND version = %s",
                 (json.dumps(body), h, actor, judge_id, version))
    return get_version(conn, judge_id, version)  # type: ignore[return-value]


def new_draft(conn: Any, judge_id: str, from_version: int, actor: str) -> dict:
    j = get_judge(conn, judge_id)
    v = get_version(conn, judge_id, from_version)
    if j is None or v is None:
        raise JudgeError("not_found", 404)
    if j["scope_kind"] == "system":
        raise JudgeError("read_only", 409, message="built-in judges are read-only: fork one")
    n = int(conn.execute("UPDATE cc_judges SET latest_version = latest_version + 1, rev = rev + 1 WHERE judge_id = %s RETURNING latest_version",
                         (judge_id,)).fetchone()[0])
    conn.execute("INSERT INTO cc_judge_versions (judge_id, version, state, stage, body, body_hash, created_by, edited_by) VALUES (%s, %s, 'draft', 'draft', %s::jsonb, %s, %s, %s)",
                 (judge_id, n, json.dumps(v["body"]), v["body_hash"], actor, actor))
    return get_version(conn, judge_id, n)  # type: ignore[return-value]


def publish(conn: Any, judge_id: str, version: int, actor: str, policy: Optional[dict] = None, approver: bool = False) -> dict:
    """The one-step path: a draft goes straight to approved and active when no review is required (Rust says so from the policy
    and the judge's kind); otherwise it is refused with `review_required` and the review route is the way."""
    v = get_version(conn, judge_id, version)
    if v is None:
        raise JudgeError("not_found", 404)
    if v["state"] == "published":
        return v
    from context_compiler import judge_config_store as cs
    return cs.transition(conn, judge_id, version, "active", actor, policy=policy or {}, approver=approver)


def rules_using_judge(conn: Any, judge_id: str) -> list:
    """Enabled rules that run this judge directly or through a collection version."""
    rows = conn.execute("SELECT r.rule_id, r.name FROM cc_judge_rules r WHERE r.enabled AND ((r.target_kind = 'judge' AND r.target_id = %s) "
                        "OR (r.target_kind = 'collection' AND EXISTS (SELECT 1 FROM cc_judge_collection_versions v WHERE v.collection_id = r.target_id "
                        "AND v.version = r.target_version AND v.members @> jsonb_build_array(jsonb_build_object('kind','judge','id', %s::text)))))",
                        (judge_id, judge_id)).fetchall()
    return [{"rule_id": a, "name": b} for a, b in rows]


def patch_judge(conn: Any, judge_id: str, rev: int, changes: dict) -> dict:
    j = get_judge(conn, judge_id)
    if j is None:
        raise JudgeError("not_found", 404)
    if j["scope_kind"] == "system":
        raise JudgeError("read_only", 409, message="built-in judges are read-only: fork one")
    if int(j["rev"]) != int(rev):
        raise JudgeError("rev_conflict", 409, message="the judge changed since you loaded it")
    if changes.get("status") == "archived":
        users = rules_using_judge(conn, judge_id)
        if users:
            raise JudgeError("in_use", 409, users, "an enabled rule uses this judge")
    sets, args = [], []
    for k in ("name", "owner", "description", "status"):
        if k in changes:
            if k == "status" and changes[k] not in ("active", "archived"):
                raise JudgeError("bad_status", 422)
            sets.append(f"{k} = %s")
            args.append(changes[k])
    if sets:
        conn.execute(f"UPDATE cc_judges SET {', '.join(sets)}, rev = rev + 1 WHERE judge_id = %s", (*args, judge_id))
    return get_judge(conn, judge_id)  # type: ignore[return-value]


def fork(conn: Any, judge_id: str, *, slug: str, name: str, scope_kind: str, scope_id: str, org_id: str, workspace_id: Optional[str],
         owner: str, actor: str) -> dict:
    j = get_judge(conn, judge_id)
    if j is None:
        raise JudgeError("not_found", 404)
    v = get_version(conn, judge_id, int(j["latest_version"]))
    return create_judge(conn, name=name, slug=slug, description=f"Forked from {j['slug']} v{v['version']}.", scope_kind=scope_kind,  # type: ignore[index]
                        scope_id=scope_id, org_id=org_id, workspace_id=workspace_id, owner=owner, body=v["body"], actor=actor)  # type: ignore[index]


# ---------------------------------------------------------------------------------------------------------- rules

def get_rule(conn: Any, rule_id: str) -> Optional[dict]:
    r = conn.execute(f"SELECT {', '.join(RULE_COLS)} FROM cc_judge_rules WHERE rule_id = %s", (rule_id,)).fetchone()
    return _row(RULE_COLS, r) if r else None


def list_rules(conn: Any, viewer: dict) -> list:
    rows = [_row(RULE_COLS, r) for r in conn.execute(f"SELECT {', '.join(RULE_COLS)} FROM cc_judge_rules ORDER BY created_at DESC").fetchall()]
    return [r for r in rows if op("scope_visible", {"object": r, "viewer": viewer})["visible"]]


def _target_ok(conn: Any, rule: dict) -> None:
    if rule["target_kind"] == "judge":
        v = get_version(conn, rule["target_id"], int(rule["target_version"]))
        j = get_judge(conn, rule["target_id"])
        if v is None or j is None or v["state"] != "published" or j["status"] != "active" or v.get("stage") == "retired":
            raise JudgeError("bad_target", 422, [{"field": "target", "code": "not_published", "message": "Pick a published version of an active judge."}])
    else:
        r = conn.execute("SELECT v.state, c.status FROM cc_judge_collection_versions v JOIN cc_judge_collections c USING (collection_id) "
                         "WHERE v.collection_id = %s AND v.version = %s", (rule["target_id"], int(rule["target_version"]))).fetchone()
        if r is None or r[0] != "published" or r[1] != "active":
            raise JudgeError("bad_target", 422, [{"field": "target", "code": "not_published", "message": "Pick a published version of an active collection."}])


def create_rule(conn: Any, rule: dict, actor: str, preview_cost_per_day: Optional[float] = None) -> dict:
    v = op("validate_rule", {"rule": rule, "preview_cost_per_day": preview_cost_per_day})
    if not v["valid"]:
        raise JudgeError("invalid_rule", 422, v["errors"])
    _target_ok(conn, rule)
    rid = new_id("r")
    conn.execute("INSERT INTO cc_judge_rules (rule_id, name, scope_kind, scope_id, org_id, workspace_id, enabled, trigger, sample_pct, filters, "
                 "target_kind, target_id, target_version, daily_cap_usd, priority, created_by, updated_by) "
                 "VALUES (%s,%s,%s,%s,%s,%s,FALSE,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s)",
                 (rid, rule["name"], rule["scope_kind"], rule.get("scope_id", ""), rule.get("org_id", ""), rule.get("workspace_id"),
                  rule["trigger"], rule["sample_pct"], json.dumps(rule.get("filters") or {}), rule["target_kind"], rule["target_id"],
                  rule["target_version"], rule["daily_cap_usd"], int(rule.get("priority", 0)), actor, actor))
    return get_rule(conn, rid)  # type: ignore[return-value]


def update_rule(conn: Any, rule_id: str, rev: int, changes: dict, actor: str, preview_cost_per_day: Optional[float] = None) -> dict:
    cur = get_rule(conn, rule_id)
    if cur is None:
        raise JudgeError("not_found", 404)
    if int(cur["rev"]) != int(rev):
        raise JudgeError("rev_conflict", 409, message="the rule changed since you loaded it")
    merged = {**cur, **{k: v for k, v in changes.items() if k in ("name", "sample_pct", "filters", "daily_cap_usd", "priority", "target_kind",
                                                                      "target_id", "target_version", "trigger")}}
    v = op("validate_rule", {"rule": merged, "preview_cost_per_day": preview_cost_per_day})
    if not v["valid"]:
        raise JudgeError("invalid_rule", 422, v["errors"])
    _target_ok(conn, merged)
    conn.execute("UPDATE cc_judge_rules SET name=%s, sample_pct=%s, filters=%s::jsonb, daily_cap_usd=%s, priority=%s, target_kind=%s, target_id=%s, "
                 "target_version=%s, trigger=%s, rev = rev + 1, updated_at = NOW(), updated_by = %s WHERE rule_id = %s",
                 (merged["name"], merged["sample_pct"], json.dumps(merged.get("filters") or {}), merged["daily_cap_usd"], int(merged.get("priority", 0)),
                  merged["target_kind"], merged["target_id"], merged["target_version"], merged["trigger"], actor, rule_id))
    return get_rule(conn, rule_id)  # type: ignore[return-value]


def set_enabled(conn: Any, rule_id: str, enabled: bool, actor: str, *, clear_pause: bool = False) -> dict:
    cur = get_rule(conn, rule_id)
    if cur is None:
        raise JudgeError("not_found", 404)
    if enabled:
        _target_ok(conn, cur)
    # a rule paused by a cap stays paused when it is switched on again until someone resumes it on purpose
    state = {} if (enabled and clear_pause) else (cur["state"] or {})
    conn.execute("UPDATE cc_judge_rules SET enabled = %s, state = %s::jsonb, rev = rev + 1, updated_at = NOW(), updated_by = %s WHERE rule_id = %s",
                 (enabled, json.dumps(state), actor, rule_id))
    return get_rule(conn, rule_id)  # type: ignore[return-value]


def delete_rule(conn: Any, rule_id: str) -> bool:
    return conn.execute("DELETE FROM cc_judge_rules WHERE rule_id = %s", (rule_id,)).rowcount > 0


# ---------------------------------------------------------------------------------------------------------- collections

def get_collection(conn: Any, collection_id: str) -> Optional[dict]:
    r = conn.execute(f"SELECT {', '.join(COLL_COLS)} FROM cc_judge_collections WHERE collection_id = %s", (collection_id,)).fetchone()
    return _row(COLL_COLS, r) if r else None


def get_collection_version(conn: Any, collection_id: str, version: int) -> Optional[dict]:
    cols = ("collection_id", "version", "state", "members", "body_hash", "created_at", "created_by")
    r = conn.execute(f"SELECT {', '.join(cols)} FROM cc_judge_collection_versions WHERE collection_id = %s AND version = %s", (collection_id, version)).fetchone()
    return _row(cols, r) if r else None


def list_collections(conn: Any, viewer: dict) -> list:
    rows = [_row(COLL_COLS, r) for r in conn.execute(f"SELECT {', '.join(COLL_COLS)} FROM cc_judge_collections ORDER BY slug").fetchall()]
    return [r for r in rows if op("scope_visible", {"object": r, "viewer": viewer})["visible"]]


def _check_members(conn: Any, members: list) -> None:
    v = op("validate_members", {"members": members})
    if not v["valid"]:
        raise JudgeError("invalid_members", 422, v["errors"])
    for i, m in enumerate(members):
        if m["kind"] == "judge":
            jv = get_version(conn, m["id"], int(m["version"]))
            if jv is None or jv["state"] != "published":
                raise JudgeError("invalid_members", 422, [{"member": i, "code": "not_published", "message": "A judge member must be a published version."}])


def create_collection(conn: Any, *, name: str, slug: str, description: str, scope_kind: str, scope_id: str, org_id: str,
                      workspace_id: Optional[str], owner: str, members: list, actor: str) -> dict:
    if scope_kind == "system":
        raise JudgeError("bad_scope", 422)
    _check_members(conn, members)
    cid = new_id("c")
    try:
        conn.execute("INSERT INTO cc_judge_collections (collection_id, slug, name, description, scope_kind, scope_id, org_id, workspace_id, owner, "
                     "latest_version, created_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s)",
                     (cid, slug, name, description, scope_kind, scope_id, org_id, workspace_id, owner, actor))
    except Exception as e:
        if "unique" in str(e).lower() or "duplicate" in str(e).lower():
            raise JudgeError("slug_taken", 409) from e
        raise JudgeError("bad_collection", 422) from e
    conn.execute("INSERT INTO cc_judge_collection_versions (collection_id, version, state, members, body_hash, created_by) VALUES (%s, 1, 'draft', %s::jsonb, %s, %s)",
                 (cid, json.dumps(members), op("hash_version", {"body": members})["hash"], actor))
    return get_collection(conn, cid)  # type: ignore[return-value]


def update_collection_draft(conn: Any, collection_id: str, version: int, members: list) -> dict:
    v = get_collection_version(conn, collection_id, version)
    if v is None:
        raise JudgeError("not_found", 404)
    if v["state"] != "draft":
        raise JudgeError("version_frozen", 409)
    _check_members(conn, members)
    conn.execute("UPDATE cc_judge_collection_versions SET members = %s::jsonb, body_hash = %s WHERE collection_id = %s AND version = %s",
                 (json.dumps(members), op("hash_version", {"body": members})["hash"], collection_id, version))
    return get_collection_version(conn, collection_id, version)  # type: ignore[return-value]


def new_collection_draft(conn: Any, collection_id: str, from_version: int, actor: str) -> dict:
    v = get_collection_version(conn, collection_id, from_version)
    if v is None:
        raise JudgeError("not_found", 404)
    n = int(conn.execute("UPDATE cc_judge_collections SET latest_version = latest_version + 1, rev = rev + 1 WHERE collection_id = %s RETURNING latest_version",
                         (collection_id,)).fetchone()[0])
    conn.execute("INSERT INTO cc_judge_collection_versions (collection_id, version, state, members, body_hash, created_by) VALUES (%s,%s,'draft',%s::jsonb,%s,%s)",
                 (collection_id, n, json.dumps(v["members"]), v["body_hash"], actor))
    return get_collection_version(conn, collection_id, n)  # type: ignore[return-value]


def publish_collection(conn: Any, collection_id: str, version: int) -> dict:
    v = get_collection_version(conn, collection_id, version)
    if v is None:
        raise JudgeError("not_found", 404)
    if v["state"] == "published":
        return v
    _check_members(conn, v["members"])
    conn.execute("UPDATE cc_judge_collection_versions SET state = 'published' WHERE collection_id = %s AND version = %s", (collection_id, version))
    return get_collection_version(conn, collection_id, version)  # type: ignore[return-value]


def expand_collection(conn: Any, collection_id: str, version: int) -> dict:
    """{judges: [{judge_id, version, slug, pass_bar, weight}], free_metrics: [...]} of a collection version (Rust splits it)."""
    v = get_collection_version(conn, collection_id, version)
    if v is None:
        raise JudgeError("not_found", 404)
    ids = [m["id"] for m in v["members"] if m["kind"] == "judge"]
    slugs = {r[0]: r[1] for r in conn.execute("SELECT judge_id, slug FROM cc_judges WHERE judge_id = ANY(%s)", (ids,)).fetchall()} if ids else {}
    return op("expand", {"members": v["members"], "slugs": slugs})
