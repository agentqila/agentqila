"""Datasets and human review (evaluation v2, phase E3): the review state of golden items, the claim rules of the review
queue, human labels with a reason, and the calibration view.

What is decided where:
* the maths is Rust's (`eval_runner.calibration` -> `eval_op("calibration")`: Cohen's kappa, raw agreement, the
  `too_few_labels` / `judge_ok` / `needs_human_review` status and the 30-label bar; the judge's own label of a score is
  `eval_op("judge_label")`). Inter-annotator agreement feeds the same Rust call with two people's labels;
* who may do what is the route table's permission (`content` to see and label, `write` to approve, `config` to create);
* this module keeps the new state (draft | approved | rejected per item, claims, skips, the per-dataset double-label
  switch) and the rules that need a lock: two reviewers never label the same cell twice unless the dataset says so.

An item with no review row is an approved golden (an imported or hand-written dataset has none). A dataset with a draft
or rejected item cannot start a run (`DraftItems`): approve or reject first, or run `usable_dataset(...)`.
"""
from __future__ import annotations

import csv
import io
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Sequence

from context_compiler import eval_datasets as ed
from context_compiler import eval_judge as ej
from context_compiler import eval_runner as er

CLAIM_MINUTES = 15
MAX_REASON = 200
MAX_BATCH = 200
GOLDEN, LABEL = "golden", "label"
STATUSES = ("draft", "approved", "rejected")
DOUBLE_LABELLERS = 2


class ReviewError(Exception):
    """A refused review action. `code` is stable and content-free; `status` the HTTP status."""

    def __init__(self, code: str, status: int = 409, message: str = ""):
        super().__init__(message or code)
        self.code, self.status = code, status


class DraftItems(ed.DatasetError):
    """A run was refused because the dataset still has items nobody approved."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ws(store) -> str:
    return store.workspace_id


# --------------------------------------------------------------------------- item review state

def statuses(store, name: str) -> dict:
    """item_id -> {status, tier, provenance, decided_by, decided_at, decision_reason} for one dataset name."""
    with store.connection() as c:
        rows = c.execute("SELECT item_id, status, tier, provenance, decided_by, decided_at, decision_reason FROM cc_eval_item_reviews "
                         "WHERE workspace_id = %s AND dataset_name = %s", (_ws(store), name)).fetchall()
    out = {}
    for iid, st, tier, prov, by, at, why in rows:
        out[iid] = {"status": st, "tier": tier, "provenance": prov if isinstance(prov, dict) else json.loads(prov or "{}"),
                    "decided_by": by, "decided_at": at.isoformat() if hasattr(at, "isoformat") else at, "decision_reason": why}
    return out


def blocked_items(store, ds: ed.Dataset) -> list:
    """Item ids of `ds` that are draft or rejected (never an item without a review row)."""
    if not hasattr(store, "connection"):
        return []
    st = statuses(store, ds.name)
    ids = {i["item_id"] for i in ds.items}
    return sorted(i for i, r in st.items() if i in ids and r["status"] != "approved")


def check_runnable(store, ds: ed.Dataset) -> None:
    """Raise DraftItems when a run would use items that are not approved (called by `eval_runner.start_run`)."""
    blocked = blocked_items(store, ds)
    if blocked:
        raise DraftItems(f"{len(blocked)} item(s) of dataset '{ds.name}' are draft or rejected; approve or reject them before a run",
                         [{"item_id": i, "code": "not_approved"} for i in blocked[:20]])


def usable_dataset(store, ds: ed.Dataset) -> ed.Dataset:
    """The approved subset of `ds` as its own (content-derived) version."""
    blocked = set(blocked_items(store, ds))
    if not blocked:
        return ds
    keep = [i for i in ds.items if i["item_id"] not in blocked]
    return replace(ed.from_items(ds.name, keep, source=ds.source), meta=ds.meta)


def add_drafts(store, name: str, rows: Sequence[tuple]) -> int:
    """Register `(item_id, tier, provenance)` as draft. An item that already has a state keeps it."""
    n = 0
    with store.connection() as c, c.transaction():
        for iid, tier, prov in rows:
            cur = c.execute("INSERT INTO cc_eval_item_reviews (workspace_id, dataset_name, item_id, status, tier, provenance) "
                            "VALUES (%s,%s,%s,'draft',%s,%s::jsonb) ON CONFLICT DO NOTHING", (_ws(store), name, iid, tier, json.dumps(prov)))
            n += cur.rowcount or 0
    return n


def decide(store, name: str, item_ids: Sequence[str], decision: str, actor: str, reason: str = "") -> dict:
    """Approve or reject items of a dataset. Only items that have a review row can be decided (an item with none is
    already an approved golden). Releases the claims on them."""
    if decision not in ("approved", "rejected"):
        raise ReviewError("decision_invalid", 422)
    ids = [str(i) for i in item_ids][:MAX_BATCH]
    if not ids:
        raise ReviewError("no_items", 422)
    reason = clean_reason(reason, required=False)
    ds = store.get_dataset(name)
    if ds is None:
        raise KeyError(name)
    present = {i["item_id"] for i in ds.items}
    with store.connection() as c, c.transaction():
        done = 0
        for iid in ids:
            if iid not in present:
                continue
            cur = c.execute("UPDATE cc_eval_item_reviews SET status=%s, decided_by=%s, decided_at=NOW(), decision_reason=%s "
                            "WHERE workspace_id=%s AND dataset_name=%s AND item_id=%s", (decision, actor[:255], reason, _ws(store), name, iid))
            done += cur.rowcount or 0
            c.execute("DELETE FROM cc_eval_review_claims WHERE workspace_id=%s AND mode=%s AND target=%s", (_ws(store), GOLDEN, f"{name}|{iid}"))
    return {"decided": done, "decision": decision}


def clean_reason(text: Any, required: bool = True) -> str:
    """One line, at most MAX_REASON characters, secrets replaced (the same secret guard as everything stored)."""
    line = " ".join(str(text or "").split())[:MAX_REASON]
    if required and not line:
        raise ReviewError("reason_required", 422)
    safe, _n = ej.scrub(line)
    return safe[:MAX_REASON]


# --------------------------------------------------------------------------- per-dataset settings

def double_label_on(store, dataset_name: str) -> bool:
    with store.connection() as c:
        row = c.execute("SELECT double_label FROM cc_eval_dataset_settings WHERE workspace_id=%s AND dataset_name=%s",
                        (_ws(store), dataset_name)).fetchone()
    return bool(row and row[0])


def set_double_label(store, dataset_name: str, on: bool, actor: str) -> None:
    if store.get_dataset(dataset_name) is None:
        raise KeyError(dataset_name)
    with store.connection() as c:
        c.execute("INSERT INTO cc_eval_dataset_settings (workspace_id, dataset_name, double_label, updated_by) VALUES (%s,%s,%s,%s) "
                  "ON CONFLICT (workspace_id, dataset_name) DO UPDATE SET double_label=EXCLUDED.double_label, updated_by=EXCLUDED.updated_by, "
                  "updated_at=NOW()", (_ws(store), dataset_name, bool(on), actor[:255]))


# --------------------------------------------------------------------------- claims

def _lock(c, store, mode: str, target: str) -> None:
    c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"eval-review/{_ws(store)}/{mode}/{target}",))


def _claims(c, store, mode: str, target: str, now: datetime) -> list:
    """Live rows on a target: (reviewer, state, reason). Expired claims are dropped first."""
    c.execute("DELETE FROM cc_eval_review_claims WHERE workspace_id=%s AND mode=%s AND target=%s AND state='claimed' AND expires_at < %s",
              (_ws(store), mode, target, now))
    return c.execute("SELECT reviewer, state, reason FROM cc_eval_review_claims WHERE workspace_id=%s AND mode=%s AND target=%s",
                     (_ws(store), mode, target)).fetchall()


def _labels_on(c, store, target: str) -> list:
    run_id, item_id, metric = target.split("|", 2)
    return [r[0] for r in c.execute("SELECT labeller FROM cc_eval_labels WHERE workspace_id=%s AND run_id=%s AND item_id=%s AND metric=%s",
                                    (_ws(store), run_id, item_id, metric)).fetchall()]


def _admit(c, store, mode: str, target: str, reviewer: str, double: bool, now: datetime) -> list:
    """Raise ReviewError unless `reviewer` may work on `target` now; returns the live claim rows. Call under the lock."""
    rows = _claims(c, store, mode, target, now)
    mine = {r[0]: r for r in rows}
    if reviewer in mine and mine[reviewer][1] == "skipped":
        raise ReviewError("skipped_by_you")
    assigned = [r for r in rows if r[1] == "assigned"]
    if assigned and reviewer not in {r[0] for r in assigned}:
        raise ReviewError("assigned_to_other")
    others = [r for r in rows if r[0] != reviewer and r[1] == "claimed"]
    if mode == LABEL:
        done = _labels_on(c, store, target)
        if reviewer in done:
            raise ReviewError("already_labelled_by_you")
        if (len(done) if double else 1 if done else 0) >= (DOUBLE_LABELLERS if double else 1):
            raise ReviewError("already_labelled")
        if len(done) + len(others) >= (DOUBLE_LABELLERS if double else 1):
            raise ReviewError("claimed_by_other")
    elif others:
        raise ReviewError("claimed_by_other")
    return rows


def claim(store, mode: str, target: str, reviewer: str, double: bool = False, now: Optional[datetime] = None) -> dict:
    """Hold `target` for CLAIM_MINUTES. Idempotent for the same reviewer (renews)."""
    now = now or _now()
    if mode not in (GOLDEN, LABEL) or not reviewer:
        raise ReviewError("claim_invalid", 422)
    with store.connection() as c, c.transaction():
        _lock(c, store, mode, target)
        _admit(c, store, mode, target, reviewer, double, now)
        exp = now + timedelta(minutes=CLAIM_MINUTES)
        c.execute("INSERT INTO cc_eval_review_claims (workspace_id, mode, target, reviewer, state, expires_at) VALUES (%s,%s,%s,%s,'claimed',%s) "
                  "ON CONFLICT (workspace_id, mode, target, reviewer) DO UPDATE SET state=CASE WHEN cc_eval_review_claims.state='assigned' "
                  "THEN 'assigned' ELSE 'claimed' END, expires_at=EXCLUDED.expires_at", (_ws(store), mode, target, reviewer, exp))
    return {"target": target, "reviewer": reviewer, "expires_at": exp.isoformat()}


def skip(store, mode: str, target: str, reviewer: str, reason: str) -> None:
    """The reviewer sets this item aside with a reason; it leaves their queue and frees their claim."""
    reason = clean_reason(reason)
    with store.connection() as c, c.transaction():
        _lock(c, store, mode, target)
        c.execute("INSERT INTO cc_eval_review_claims (workspace_id, mode, target, reviewer, state, reason) VALUES (%s,%s,%s,%s,'skipped',%s) "
                  "ON CONFLICT (workspace_id, mode, target, reviewer) DO UPDATE SET state='skipped', reason=EXCLUDED.reason, expires_at=NULL",
                  (_ws(store), mode, target, reviewer, reason))


def assign(store, mode: str, target: str, assignee: str, actor: str) -> None:
    """Reserve an item for one reviewer (no expiry). An empty assignee clears every assignment on it."""
    with store.connection() as c, c.transaction():
        _lock(c, store, mode, target)
        c.execute("DELETE FROM cc_eval_review_claims WHERE workspace_id=%s AND mode=%s AND target=%s AND state='assigned'", (_ws(store), mode, target))
        if assignee:
            c.execute("INSERT INTO cc_eval_review_claims (workspace_id, mode, target, reviewer, state, assigned_by) VALUES (%s,%s,%s,%s,'assigned',%s) "
                      "ON CONFLICT (workspace_id, mode, target, reviewer) DO UPDATE SET state='assigned', assigned_by=EXCLUDED.assigned_by, expires_at=NULL",
                      (_ws(store), mode, target, assignee[:255], actor[:255]))


def _claim_map(store, mode: str, now: datetime) -> dict:
    """target -> [(reviewer, state)] of live rows (expired claims left out)."""
    with store.connection() as c:
        rows = c.execute("SELECT target, reviewer, state FROM cc_eval_review_claims WHERE workspace_id=%s AND mode=%s "
                         "AND (state <> 'claimed' OR expires_at >= %s)", (_ws(store), mode, now)).fetchall()
    out: dict = {}
    for t, r, s in rows:
        out.setdefault(t, []).append((r, s))
    return out


def _visible_to(rows: list, me: str, double: bool, labelled: int = 0) -> bool:
    """Whether a target with live rows `rows` belongs in `me`'s queue."""
    mine = {r: s for r, s in rows}
    if mine.get(me) == "skipped":
        return False
    assigned = [r for r, s in rows if s == "assigned"]
    if assigned and me not in assigned:
        return False
    holders = [r for r, s in rows if s == "claimed" and r != me]
    return len(holders) + labelled < (DOUBLE_LABELLERS if double else 1) if holders else True


# --------------------------------------------------------------------------- queues

def _public_item(item: dict, review: dict, with_text: bool) -> dict:
    out = {"item_id": item["item_id"], "tier": review.get("tier", ""), "provenance": review.get("provenance", {}),
           "expected_tools": [t.get("name") for t in (item.get("expected_tools") or [])], "expected_steps": item.get("expected_steps"),
           "tags": item.get("tags") or [], "metadata": {k: v for k, v in (item.get("metadata") or {}).items() if k in
                                                          ("outcome", "errors", "plan", "tool_sequence", "input_class", "scenario", "perturbation")}}
    inp = item.get("input")
    if isinstance(inp, dict):
        out["input_structure"] = inp
    elif with_text:
        out["input"] = inp
    if with_text and item.get("expected_output"):
        out["expected_output"] = item["expected_output"]
    return out


def golden_queue(store, reviewer: str, dataset: str = "", limit: int = 50, now: Optional[datetime] = None) -> dict:
    """Draft items waiting for approval, newest dataset first, and the progress of the whole review."""
    now = now or _now()
    names = [dataset] if dataset else sorted({d["name"] for d in store.list_datasets()})
    claims = _claim_map(store, GOLDEN, now)
    queue, total = [], {"draft": 0, "approved": 0, "rejected": 0}
    for name in names:
        ds = store.get_dataset(name)
        if ds is None:
            continue
        st = statuses(store, name)
        items = {i["item_id"]: i for i in ds.items}
        double = False
        for iid, review in sorted(st.items()):
            if iid not in items:
                continue
            total[review["status"]] = total.get(review["status"], 0) + 1
            if review["status"] != "draft":
                continue
            if not _visible_to(claims.get(f"{name}|{iid}", []), reviewer, double):
                continue
            queue.append({"dataset": name, "version": ds.version, **_public_item(items[iid], review, True)})
    done = total["approved"] + total["rejected"]
    return {"mode": GOLDEN, "queue": queue[:max(1, min(limit, 200))], "progress": {"done": done, "total": done + total["draft"], **total}}


def label_queue(store, run_id: str, reviewer: str, privacy_mode: str = "standard", limit: int = 50, now: Optional[datetime] = None) -> dict:
    """Judged cells of a run waiting for this reviewer's label. The judge's score is NOT in an entry (it is revealed
    when the label is saved). Cells somebody else holds, or already labelled (unless the dataset double-labels), are left out."""
    now = now or _now()
    run = store.get_run(run_id)
    if run is None:
        raise KeyError(run_id)
    base = er.review_queue(store, run_id, privacy_mode=privacy_mode, labeller=reviewer, fraction=1.0, min_pairs=1, limit=MAX_BATCH)
    double = double_label_on(store, run["dataset_name"])
    claims = _claim_map(store, LABEL, now)
    with store.connection() as c:
        rows = c.execute("SELECT item_id, metric, COUNT(*) FROM cc_eval_labels WHERE workspace_id=%s AND run_id=%s GROUP BY item_id, metric",
                         (_ws(store), run_id)).fetchall()
    counts = {(i, m): int(n) for i, m, n in rows}
    queue = []
    for e in base["queue"]:
        n = counts.get((e["item_id"], e["metric"]), 0)
        if n >= (DOUBLE_LABELLERS if double else 1):
            continue
        target = f"{run_id}|{e['item_id']}|{e['metric']}"
        if not _visible_to(claims.get(target, []), reviewer, double, labelled=n):
            continue
        queue.append({**{k: e[k] for k in ("item_id", "metric", "input", "output", "expected_output", "context", "rubric_id", "rubric_version")},
                      "run_id": run_id, "target": target, "kind": er.label_kind(e["metric"]), "dataset": run["dataset_name"],
                      "labels_so_far": n})
    with store.connection() as c:
        mine = c.execute("SELECT COUNT(*) FROM cc_eval_labels WHERE workspace_id=%s AND run_id=%s AND labeller=%s", (_ws(store), run_id, reviewer)).fetchone()[0]
    out = {"mode": LABEL, "run_id": run_id, "double_label": double, "queue": queue[:max(1, min(limit, 200))],
           "progress": {"done": int(mine), "total": int(mine) + len(queue)}, "skipped_no_content": base.get("skipped_no_content", 0)}
    if base.get("reason"):
        out["reason"] = base["reason"]
    return out


def labelable_runs(store) -> list:
    """Runs with at least one judged cell (a judge model on the run), newest first, for the run picker."""
    return [{"run_id": r["run_id"], "dataset_name": r["dataset_name"], "dataset_version": r["dataset_version"], "judge_model": r["judge_model"],
             "target_label": r["target_label"] or ""} for r in store.list_runs() if r["judge_model"] and not str(r["run_id"]).startswith("prod-")]


def submit_label(store, run_id: str, item_id: str, metric: str, human_label: int, reason: str, reviewer: str,
                 now: Optional[datetime] = None) -> dict:
    """Save one person's label (with the required one-line reason) under the claim rules, then reveal the judge's answer.
    Everything happens in one transaction under the target's lock, so two reviewers can never both label a cell the
    dataset labels once."""
    now = now or _now()
    reason = clean_reason(reason)
    run = store.get_run(run_id)
    if run is None:
        raise KeyError(run_id)
    row = er.build_label_row(store, run_id, item_id, metric, human_label, reviewer, reason=reason)
    target = f"{run_id}|{item_id}|{metric}"
    double = double_label_on(store, run["dataset_name"])
    with store.connection() as c, c.transaction():
        _lock(c, store, LABEL, target)
        _admit(c, store, LABEL, target, reviewer, double, now)
        store.add_label(row, conn=c)
        c.execute("DELETE FROM cc_eval_review_claims WHERE workspace_id=%s AND mode=%s AND target=%s AND reviewer=%s", (_ws(store), LABEL, target, reviewer))
    score = next((s for s in store.list_scores(run_id) if s["item_id"] == item_id and s["metric"] == metric), {})
    return {"ok": True, "judge": {"label": row["judge_label"], "score": score.get("score"), "pass": score.get("pass"),
                                  "model": row["judge_model"], "reason": score.get("reason")},
            "human": human_label, "agrees": row["judge_label"] == human_label, "kind": row["kind"]}


def disagreements(store, run_id: str = "", limit: int = 50) -> dict:
    """Labels where the person and the judge differ, the largest gap first. Shows the judge's score and reason (content)."""
    with store.connection() as c:
        rows = c.execute("SELECT run_id, item_id, metric, kind, judge_label, human_label, labeller, judge_model, rubric_version, reason, created_at "
                         "FROM cc_eval_labels WHERE workspace_id=%s AND judge_label <> human_label AND (%s = '' OR run_id = %s) "
                         "ORDER BY ABS(judge_label - human_label) DESC, created_at DESC LIMIT %s",
                         (_ws(store), run_id, run_id, max(1, min(limit, 200)) * 4)).fetchall()
    visible = {r["run_id"] for r in store.list_runs()}
    out = []
    for rid, iid, metric, kind, jl, hl, who, model, ver, why, at in rows:
        if rid not in visible:
            continue
        out.append({"run_id": rid, "item_id": iid, "metric": metric, "kind": kind, "judge_label": jl, "human_label": hl, "gap": abs(jl - hl),
                    "labeller": who, "judge_model": model, "rubric_version": ver, "reason": why,
                    "created_at": at.isoformat() if hasattr(at, "isoformat") else at})
    out = out[:max(1, min(limit, 200))]
    return {"mode": "disagreements", "items": out}


def disagreement_detail(store, run_id: str, item_id: str, metric: str, privacy_mode: str = "standard") -> dict:
    """The content behind one disagreement: question, answer under test, reference, and what the judge said."""
    run = store.get_run(run_id)
    if run is None:
        raise KeyError(run_id)
    item = store.get_items(run_id).get(item_id)
    score = next((s for s in store.list_scores(run_id) if s["item_id"] == item_id and s["metric"] == metric), None)
    if item is None or score is None:
        raise KeyError("no such cell")
    out = store.get_output(run_id, item_id) or {}
    text = out.get("output") if er._readable(out.get("output")) and privacy_mode != "sealed" else None
    return {"run_id": run_id, "item_id": item_id, "metric": metric, "input": er._text(item.get("input", "")) if privacy_mode != "sealed" else None,
            "output": text, "expected_output": item.get("expected_output") if privacy_mode != "sealed" else None,
            "judge": {"score": score["score"], "pass": score["pass"], "reason": score.get("reason") if privacy_mode != "sealed" else None,
                      "model": score["judge_model"]}}


# --------------------------------------------------------------------------- calibration view

def calibration_view(store) -> dict:
    """Per (metric, rubric version, judge model): Rust's label count, kappa, raw agreement, confusion counts and status; and,
    for cells two people labelled, the agreement between the people (the same Rust call, one person's labels standing in
    for the judge's)."""
    labels = store.list_labels()
    rows = [{k: l[k] for k in ("metric", "rubric_version", "judge_model", "kind")} | {"judge": l["judge_label"], "human": l["human_label"]} for l in labels]
    base = er.rust("calibration", {"rows": rows})
    cells: dict = {}
    for l in labels:
        cells.setdefault((l["run_id"], l["item_id"], l["metric"]), []).append(l)
    pairs: dict = {}
    for ls in cells.values():
        if len(ls) < 2:
            continue
        ls = sorted(ls, key=lambda x: x["labeller"])
        a, b = ls[0], ls[1]
        pairs.setdefault((a["metric"], a["kind"]), []).append({"metric": a["metric"], "rubric_version": 0, "judge_model": "annotators",
                                                               "kind": a["kind"], "judge": a["human_label"], "human": b["human_label"]})
    inter = []
    for (_metric, _kind), rs in sorted(pairs.items()):
        res = er.rust("calibration", {"rows": rs})["groups"]
        for g in res:
            inter.append({"metric": g["metric"], "n": g["n"], "kappa": g.get("kappa"), "kappa_reason": g.get("kappa_reason"),
                          "raw_agreement": g.get("raw_agreement"), "status": g["status"], "confusion": g.get("confusion")})
    return {"groups": base["groups"], "min_labels": base["min_labels"], "kappa_bar": base["kappa_bar"], "inter_annotator": inter}


def labels_csv(store, run_id: str = "") -> str:
    """Every label as CSV: ids, metric, rubric, judge, both labels, labeller, reason, time. No question or answer text."""
    with store.connection() as c:
        rows = c.execute("SELECT run_id, item_id, metric, rubric_id, rubric_version, judge_model, kind, judge_label, human_label, labeller, "
                         "COALESCE(reason, ''), created_at FROM cc_eval_labels WHERE workspace_id=%s AND (%s = '' OR run_id = %s) "
                         "ORDER BY run_id, item_id, metric, labeller", (_ws(store), run_id, run_id)).fetchall()
    visible = {r["run_id"] for r in store.list_runs()}
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["run_id", "item_id", "metric", "rubric_id", "rubric_version", "judge_model", "kind", "judge_label", "human_label", "agree",
                "labeller", "reason", "created_at"])
    for r in rows:
        if r[0] not in visible:
            continue
        w.writerow([_cell(x) for x in (*r[:8], r[8], "yes" if r[7] == r[8] else "no", *r[9:11], r[11].isoformat() if hasattr(r[11], "isoformat") else r[11])])
    return buf.getvalue()


def _cell(v: Any) -> Any:
    """A spreadsheet must not run a label's reason as a formula."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v
