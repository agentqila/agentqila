"""Draft golden datasets from sampled production runs (evaluation v2, phase E3, part A).

Two honest tiers, decided by the evaluation-judging switch and its privacy gates (Rust, `eval_judging_effective`), never
re-derived here:

* `metadata`: an item is built from RECORDED STRUCTURE only: the tool-call sequence, the outcome, the error classes and
  counts, the plan counts when a plan was recorded, a size class of the input, and where it came from. The item holds no
  prompt and no answer text (its `input` is a small object saying so). Always available.
* `content`: the item also holds the user's request as its `input`, taken from the stored packets and scrubbed with the
  secret/PII scrub first. Only when the effective mode of the workspace is `content`; a client whose profile keeps no
  content, content that is not stored readable, Sealed mode, and any scrub failure skip the run (counted) and never
  fall back to the raw text. The answer is NOT copied: a person writes the expected answer.

Every item is a DRAFT (`cc_eval_item_reviews`) until a person approves it, and carries its provenance (run id, trace id,
when it was sampled, by whom, the filters). Sampling is deterministic (Rust `sample_batch`).
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional

from context_compiler import _core
from context_compiler import eval_datasets as ed
from context_compiler import eval_judge as ej
from context_compiler import eval_judging as ejs
from context_compiler import eval_review as rv

MAX_N = 200
MAX_CANDIDATES = 2000
MAX_HOURS = 24 * 90
TIERS = ("metadata", "content")
MAX_TOOLS = 60
#: Size classes of the tokens a run sent (a coarse bucket, never the count).
SIZE_CLASSES = ((2_000, "small"), (20_000, "medium"), (10 ** 12, "large"))


class TraceDatasetError(Exception):
    """A request refused before anything was written. `code` is stable; `reasons` are the exact blockers (Rust's)."""

    def __init__(self, code: str, status: int = 422, reasons: Optional[list] = None):
        super().__init__(code)
        self.code, self.status, self.reasons = code, status, reasons or []


def tier_gate(values: Mapping[str, str], privacy_mode: Optional[str], store_content: Optional[bool], ceiling: str,
              environ: Mapping[str, str]) -> dict:
    """The judging switch's answer for a workspace: `{mode, reasons, content_tier}`. Straight from Rust."""
    ctx = ejs.context(privacy_mode, store_content, ceiling, values, environ)
    eff = json.loads(_core.eval_judging_effective(json.dumps(dict(values)), json.dumps(ctx)))
    return {"mode": eff["mode"], "reasons": eff["reasons"], "content_tier": eff["mode"] == "content"}


def size_class(tokens: int) -> str:
    for bound, name in SIZE_CLASSES:
        if tokens < bound:
            return name
    return "large"


def item_id_for(run_id: str) -> str:
    return "run-" + hashlib.sha256(str(run_id).encode()).hexdigest()[:16]


def _ws_id(workspace: str) -> str:
    return "ws_default" if workspace in ("", "default") else workspace


_EVENTS = """
WITH ev AS (
  SELECT run_id,
         array_agg(fact->>'tool' ORDER BY ts, event_id) FILTER (WHERE type = 'tool' AND phase IN ('succeeded', 'failed')) AS tools,
         array_agg(fact->>'tool' ORDER BY ts, event_id) FILTER (WHERE type = 'tool' AND phase = 'failed') AS failed_tools,
         array_agg(COALESCE(fact->>'error_class', 'other') ORDER BY ts, event_id) FILTER (WHERE phase = 'failed') AS error_classes,
         COUNT(*) FILTER (WHERE phase = 'failed') AS failed_n,
         max(label) FILTER (WHERE type = 'agent') AS agent,
         max(label) FILTER (WHERE type = 'workflow') AS workflow,
         bool_or(type = 'workflow' AND phase = 'succeeded') AS wf_ok,
         bool_or(type = 'workflow' AND phase NOT IN ('started', 'succeeded')) AS wf_bad
  FROM cc_exec_events WHERE workspace_id = %s GROUP BY run_id)
SELECT r.run_id::text, COALESCE(r.client, ''), r.started_at, COALESCE(r.errors, 0), COALESCE(r.input_tokens, 0) + COALESCE(r.cache_read_tokens, 0),
       COALESCE(ev.tools, '{}'), COALESCE(ev.failed_tools, '{}'), COALESCE(ev.error_classes, '{}'), COALESCE(ev.failed_n, 0),
       COALESCE(ev.agent, ''), COALESCE(ev.workflow, ''), COALESCE(ev.wf_ok, FALSE), COALESCE(ev.wf_bad, FALSE)
FROM cc_runs r JOIN ev ON ev.run_id = r.run_id
WHERE r.started_at >= NOW() - make_interval(hours => %s)"""


def candidates(connection: Callable, workspace: str, *, hours: int, clients: Optional[list] = None, agent: str = "",
               failed_only: bool = False, hierarchy: Optional[dict] = None) -> list:
    """Recent runs of the workspace that recorded structure (execution events), newest first, as dicts."""
    sql, args = _EVENTS, [_ws_id(workspace), hours]
    if clients:
        sql += " AND r.client = ANY(%s)"
        args.append(list(clients))
    if hierarchy is not None:
        from context_compiler.eval_scope import run_hierarchy_predicate
        pred, pargs = run_hierarchy_predicate("r.run_id", hierarchy)
        sql += " AND " + pred
        args += pargs
    sql += " ORDER BY r.started_at DESC LIMIT %s"
    args.append(MAX_CANDIDATES)
    with connection() as c:
        rows = c.execute(sql, args).fetchall()
        plan_rows = {}
        if rows:
            for rid, items, done in c.execute(
                    "SELECT DISTINCT ON (run_id) run_id::text, items, completed FROM cc_plan_snapshots WHERE run_id = ANY(%s::uuid[]) "
                    "ORDER BY run_id, created_at DESC", ([r[0] for r in rows],)).fetchall():
                plan_rows[rid] = {"items": items, "completed": done}
    out = []
    for (rid, client, started, errors, tokens, tools, failed_tools, classes, failed_n, ag, wf, wf_ok, wf_bad) in rows:
        failed = bool(failed_n or wf_bad or errors)
        if agent and ag != agent:
            continue
        if failed_only and not failed:
            continue
        out.append({"run_id": rid, "client": client, "started_at": started, "agent": ag, "workflow": wf, "tools": [t for t in tools if t],
                    "failed_tools": [t for t in failed_tools if t], "error_classes": list(classes), "failed": failed,
                    "outcome": "failed" if failed else ("completed" if wf_ok else "unknown"), "tokens": int(tokens),
                    "plan": plan_rows.get(rid)})
    return out


def sample(cands: list, n: int) -> list:
    """The runs to draft: Rust's deterministic sampler (hash of the id, at least one per client and agent), at most `n`."""
    if len(cands) <= n:
        return cands
    res = ed.rust("sample_batch", {"traces": [{"id": c["run_id"], "client": c["client"], "agent": c["agent"]} for c in cands],
                                   "rate": min(1.0, n / len(cands)), "day_cap": n})
    chosen = set(res["selected"])
    return [c for c in cands if c["run_id"] in chosen][:n]


def metadata_item(c: dict, prov: dict) -> dict:
    """The content-free item of a recorded run."""
    tools = c["tools"][:MAX_TOOLS]
    meta = {"tier": "metadata", "outcome": c["outcome"], "tool_sequence": tools, "input_class": size_class(c["tokens"]), "client": c["client"],
            "agent": c["agent"], "workflow": c["workflow"], "provenance": prov,
            "errors": {"failed_steps": len(c["failed_tools"]), "failed_tools": sorted(set(c["failed_tools"]))[:MAX_TOOLS],
                       "classes": sorted(set(c["error_classes"]))[:20]}}
    if c.get("plan"):
        meta["plan"] = c["plan"]
    item = {"item_id": item_id_for(c["run_id"]),
            "input": {"recorded_run": True, "text_stored": False, "input_class": size_class(c["tokens"]),
                      "note": "no prompt text is kept in the metadata tier"},
            "expected_tools": [{"name": t} for t in tools], "expected_steps": len(tools) if tools else None,
            "tags": ["draft", "from-traces", "metadata-tier"] + (["failed-run"] if c["failed"] else []), "metadata": meta}
    return {k: v for k, v in item.items() if v is not None}


class ContentReader:
    """The stored text of one run (the first user message, the last answer) with its protection; one workspace only."""

    def __init__(self, connection: Callable, workspace: str):
        self.connection, self.ws = connection, _ws_id(workspace)

    def read(self, run_id: str) -> Optional[dict]:
        with self.connection() as c:
            row = c.execute("""SELECT c.original_text, c.protection, t.packet_id::text FROM cc_content c JOIN cc_telemetry t ON t.packet_id = c.packet_id
                               WHERE t.run_id = %s AND t.source_name = 'user_message' AND COALESCE((SELECT w.workspace_id FROM cc_run_workspaces w
                               WHERE w.run_id = t.run_id), 'ws_default') = %s ORDER BY t.id LIMIT 1""", (run_id, self.ws)).fetchone()
            ans = c.execute("""SELECT t.packet_id::text FROM cc_content c JOIN cc_telemetry t ON t.packet_id = c.packet_id
                               WHERE t.run_id = %s AND t.source_name = 'assistant_response' ORDER BY t.id DESC LIMIT 1""", (run_id,)).fetchone()
        if row is None:
            return None
        return {"text": row[0] or "", "protection": row[1], "trace_id": ans[0] if ans else row[2]}


def content_item(c: dict, base: dict, text: str, trace_id: str, secrets: int) -> dict:
    item = dict(base)
    item["input"] = text
    item["metadata"] = {**base["metadata"], "tier": "content", "secrets_redacted": secrets,
                        "provenance": {**base["metadata"]["provenance"], "trace_id": trace_id}}
    item["tags"] = [t for t in base["tags"] if t != "metadata-tier"] + ["content-tier"]
    return item


def draft_items(connection: Callable, workspace: str, *, tier: str, actor: str, hours: int, n: int, clients: Optional[list] = None,
                agent: str = "", failed_only: bool = False, hierarchy: Optional[dict] = None, client_limits: Optional[dict] = None,
                now: Optional[datetime] = None, skip_ids=frozenset()):
    """Sample runs and build their items in the given tier: `(candidates, picked, items, reviews, skipped)`. Nothing is stored.
    The content tier copies the user's request scrubbed, and only for a client whose profile keeps content (a client with no
    profile entry is treated as keeping none); the caller has already checked the judging gate."""
    now = now or datetime.now(timezone.utc)
    cands = candidates(connection, workspace, hours=hours, clients=clients, agent=agent, failed_only=failed_only, hierarchy=hierarchy)
    picked = sample(cands, n)
    skipped = {"already_in_dataset": 0, "no_content": 0, "client_keeps_no_content": 0, "scrub_failed": 0, "sealed_or_unreadable": 0}
    have = skip_ids
    reader = ContentReader(connection, workspace) if tier == "content" else None
    items, reviews = [], []
    for c in picked:
        iid = item_id_for(c["run_id"])
        if iid in have:
            skipped["already_in_dataset"] += 1
            continue
        prov = {"run_id": c["run_id"], "trace_id": None, "sampled_at": now.isoformat(), "sampled_by": actor, "tier": tier,
                "filters": {"hours": hours, "clients": clients or [], "agent": agent, "failed_only": bool(failed_only), "n": n}}
        item = metadata_item(c, prov)
        if tier == "content":
            if (client_limits or {}).get(c["client"], {}).get("store_content") is not True:
                skipped["client_keeps_no_content"] += 1  # fail closed: a client with no profile entry is treated as keeping none
                continue
            got = reader.read(c["run_id"])
            if got is None or not got["text"]:
                skipped["no_content"] += 1
                continue
            if got["protection"] not in ("redacted", "tokenized", "", None):
                skipped["sealed_or_unreadable"] += 1
                continue
            try:
                text, secrets = ej.scrub(got["text"])
            except ej.JudgeRefused:
                skipped["scrub_failed"] += 1
                continue
            item = content_item(c, item, text, got["trace_id"], secrets)
            prov = item["metadata"]["provenance"]
        items.append(item)
        reviews.append((item["item_id"], tier, prov))
    return cands, picked, items, reviews, skipped


def build(connection: Callable, store, workspace: str, *, name: str, tier: str, gate: dict, actor: str, hours: int = 168, n: int = 50,
          clients: Optional[list] = None, agent: str = "", failed_only: bool = False, hierarchy: Optional[dict] = None,
          client_limits: Optional[dict] = None, now: Optional[datetime] = None) -> dict:
    """Sample, build and store the draft dataset. Raises TraceDatasetError (nothing written) when the tier is not allowed."""
    if tier not in TIERS:
        raise TraceDatasetError("tier_invalid")
    name = (name or "").strip()
    if not name or len(name) > 120:
        raise TraceDatasetError("name_required")
    n = max(1, min(int(n), MAX_N))
    hours = max(1, min(int(hours), MAX_HOURS))
    if tier == "content" and not gate.get("content_tier"):
        raise TraceDatasetError("content_tier_not_allowed", 403, list(gate.get("reasons") or []) or [
            f"the evaluation judging switch is {gate.get('mode', 'off')}: content is only copied when it is content"])
    now = now or datetime.now(timezone.utc)
    existing = store.get_dataset(name)
    have = {i["item_id"] for i in existing.items} if existing else set()
    cands, picked, items, reviews, skipped = draft_items(connection, workspace, tier=tier, actor=actor, hours=hours, n=n, clients=clients,
                                                         agent=agent, failed_only=failed_only, hierarchy=hierarchy, client_limits=client_limits,
                                                         now=now, skip_ids=have)
    if not items:
        return {"name": name, "version": existing.version if existing else None, "items": 0, "added": 0, "tier": tier, "candidates": len(cands),
                "sampled": len(picked), "skipped": skipped, "dataset_items": len(existing.items) if existing else 0}
    merged = ed.from_items(name, [*(existing.items if existing else []), *items], source="production traces (draft)")
    if existing is not None:
        from dataclasses import replace
        merged = replace(merged, meta=existing.meta)
    store.put_dataset(merged, store.workspace_id)
    rv.add_drafts(store, name, reviews)
    return {"name": name, "version": merged.version, "items": len(merged), "added": len(items), "tier": tier, "candidates": len(cands),
            "sampled": len(picked), "skipped": skipped, "dataset_items": len(merged), "status": "draft"}
