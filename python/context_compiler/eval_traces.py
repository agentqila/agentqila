"""Production traces for outcome evaluation (plan 2026-11-07, Tasks 12 and 13).

A *trace* is one assistant answer the proxy stored (`cc_content` packet with source name `assistant_response`), with the
user message that preceded it in the same run and any retrieved (`rag`) packets before it. Content is stored text: under
the workspace's privacy mode it is redacted, tokenised, encrypted or sealed. Only readable (redacted or tokenised) content
is ever judged or promoted; sealed content has none, and encrypted content is skipped here (a later step may decrypt).

`TraceReader` is the seam: `PgTraceReader` reads the stored packets, `MemoryTraceReader` serves tests.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional, Sequence

from context_compiler import eval_datasets as ed
from context_compiler import eval_judge as ej

READABLE = ("redacted", "tokenized", "", None)
ANSWER_SOURCE = "assistant_response"
QUESTION_SOURCE = "user_message"


class PromoteRefused(Exception):
    """A promotion was refused. `code` is stable and content-free."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True)
class Trace:
    ref: str
    workspace_id: str = "default"
    client: str = ""
    agent: str = ""
    protection: Optional[str] = "redacted"
    input: str = ""
    output: str = ""
    context: tuple = ()
    created_at: Any = None

    @property
    def readable(self) -> bool:
        return self.protection in READABLE and bool(self.output)


class MemoryTraceReader:
    def __init__(self, traces: Iterable[Trace] = ()):
        self.traces = {t.ref: t for t in traces}

    def read(self, ref: str) -> Optional[Trace]:
        return self.traces.get(ref)

    def candidates(self, since: Any = None, limit: int = 10_000) -> list:
        rows = sorted(self.traces.values(), key=lambda t: (str(t.created_at), t.ref))
        return [t for t in rows if since is None or t.created_at is None or t.created_at >= since][:limit]


class PgTraceReader:
    """Stored packets of ONE workspace as traces. `connection()` yields a psycopg connection; a scoped checkout also has
    row level security, but every query here carries its own workspace predicate (a system connection must read only
    its own workspace too). A packet belongs to the workspace its run is attributed to (`cc_run_workspaces`, a run
    with no row is in `ws_default`); a packet with no run cannot be attributed and is skipped and counted
    (`skipped_no_run`). Packets are ordered by insertion id inside a run: the user message is the latest
    `user_message` before the answer, the context is the `rag` packets before it."""

    def __init__(self, connection: Callable, workspace_id: str = "default", context_limit: int = 20):
        self.connection, self.context_limit = connection, context_limit
        self.workspace_id = workspace_id
        self.skipped_no_run = 0

    @property
    def _ws(self) -> str:
        return "ws_default" if self.workspace_id in ("", "default") else self.workspace_id

    _IN_WS = "COALESCE((SELECT w.workspace_id FROM cc_run_workspaces w WHERE w.run_id = t.run_id), 'ws_default') = %s"
    _BASE = """SELECT c.packet_id::text, c.original_text, c.protection, t.id, t.run_id, t.agent_id, t.timestamp,
                      COALESCE(r.client, '')
               FROM cc_content c JOIN cc_telemetry t ON t.packet_id = c.packet_id
               LEFT JOIN cc_runs r ON r.run_id = t.run_id
               WHERE t.source_name = %s AND t.run_id IS NOT NULL AND """ + _IN_WS

    def read(self, ref: str) -> Optional[Trace]:
        with self.connection() as c:
            row = c.execute(self._BASE + " AND c.packet_id::text = %s", (ANSWER_SOURCE, self._ws, ref)).fetchone()
            if row is None:
                return None
            pid, out, prot, tid, run_id, agent, ts, client = row
            q = c.execute("""SELECT c.original_text FROM cc_content c JOIN cc_telemetry t ON t.packet_id = c.packet_id
                             WHERE t.source_name = %s AND t.run_id = %s AND t.id < %s AND """ + self._IN_WS + """
                             ORDER BY t.id DESC LIMIT 1""", (QUESTION_SOURCE, run_id, tid, self._ws)).fetchone()
            ctx = c.execute("""SELECT c.original_text FROM cc_content c JOIN cc_telemetry t ON t.packet_id = c.packet_id
                               WHERE t.source_type = 'rag' AND t.run_id = %s AND t.id < %s AND """ + self._IN_WS + """
                               ORDER BY t.id DESC LIMIT %s""", (run_id, tid, self._ws, self.context_limit)).fetchall()
        return Trace(pid, self.workspace_id, client, agent or "", prot, q[0] if q else "", out or "",
                     tuple(r[0] for r in reversed(ctx)), ts)

    def candidates(self, since: Any = None, limit: int = 10_000) -> list:
        sql = self._BASE + (" AND t.timestamp >= %s" if since is not None else "") + " ORDER BY t.id LIMIT %s"
        args = (ANSWER_SOURCE, self._ws) + ((since,) if since is not None else ()) + (limit,)
        with self.connection() as c:
            rows = c.execute(sql, args).fetchall()
            self.skipped_no_run = int(c.execute("""SELECT COUNT(*) FROM cc_content c JOIN cc_telemetry t ON t.packet_id = c.packet_id
                                                    WHERE t.source_name = %s AND t.run_id IS NULL""", (ANSWER_SOURCE,)).fetchone()[0])
        return [Trace(r[0], self.workspace_id, r[7], r[5] or "", r[2], "", "x" if r[2] in READABLE else "", (), r[6]) for r in rows]


# --------------------------------------------------------------------------- sampling and judging (Task 12)

DEFAULT_DAY_BUDGET_USD = 1.0


def client_limits_from_profiles() -> dict:
    """`{client: {"store_content": bool}}` for every client profile in force, as the proxy reads them (content is stored
    only when the profile says `content_storage: true`). The input `sample_and_judge` needs."""
    from context_compiler import client_profiles
    return {name: {"store_content": prof.get("content_storage") is True}
            for name, prof in client_profiles.effective().get("clients", {}).items()}


def sample_and_judge(reader, store, *, judge, workspace_id: str = "default", day: str, metrics: Sequence[str] = ("answer_relevancy",),
                     rate: float = 0.02, day_cap: int = 200, privacy_mode: str = "standard", workspace_settings: Optional[dict] = None,
                     client_limits: Optional[dict] = None, since: Any = None, budget_usd: Optional[float] = None,
                     day_budget_usd: Optional[float] = None, env: Optional[dict] = None) -> dict:
    """Judge a deterministic sample of today stored production traces, offline (never in the proxy request path).

    Order of events: the privacy gate for a live judge (before any content is read); Sealed means nothing is read; the day
    state (what was already judged today, so a second pass never judges a trace twice); Rust `sample_batch` picks the
    traces (hash of the trace id: replicas agree; default 2%, at least one per client and agent, at most 200 a day per
    workspace); each picked trace is read, skipped and counted when its stored content is not readable or its client
    profile keeps no content; the rest are judged by the same runner as any eval run (`run_id = prod-<day>-<set hash>`),
    with metrics that need data a trace lacks (retrieved chunk ids) reported as not measurable. Production content is
    not persisted by the run: no dataset rows, no output copies; scores carry the trace id, client and agent.
    `client_limits` maps each client to its profile limits and FAILS CLOSED: a client with no entry, or one that does not
    say `store_content: True`, is skipped and counted (build it with `client_limits_from_profiles()`). Sampled judging
    has a per-workspace per-day dollar cap (`day_budget_usd`, else `CC_EVAL_PROD_DAY_CAP_USD`, default 1.00 USD; zero or
    less turns it off): what the day has already spent (`prod-<day>-*` runs) is deducted, the run is capped to the rest,
    and nothing is listed or read once the day is used up."""
    from context_compiler import eval_runner as er
    settings = workspace_settings or {}
    out = {"candidates": 0, "selected": 0, "judged": 0, "skipped_no_content": 0, "skipped_no_run": 0, "run_id": None, "status": "none",
           "spend_usd": 0.0}
    if getattr(judge, "live", False):
        pol = getattr(judge, "policy", None)
        ej.judge_gate(pol.workspace_settings if pol else settings, pol.privacy_mode if pol else privacy_mode,
                      pol.client_limits if pol else {})
    if privacy_mode == "sealed":
        out["status"] = "sealed"
        return out
    cap = day_budget_usd if day_budget_usd is not None else er._float_env(env if env is not None else os.environ, "CC_EVAL_PROD_DAY_CAP_USD", DEFAULT_DAY_BUDGET_USD)
    remaining = None
    if cap > 0:
        remaining = cap - store.production_spend_today(day)
        if remaining <= 1e-12:
            out["status"] = "day_cap_reached"
            return out
    else:
        out["status"] = "day_cap_reached"  # a cap of zero or less is a switch: sampled judging is off
        return out
    cands = reader.candidates(since)
    out["candidates"] = len(cands)
    out["skipped_no_run"] = int(getattr(reader, "skipped_no_run", 0))
    today = store.production_today(day)
    judged_refs = {t[0] for t in today}
    limits = client_limits or {}
    usable, skipped = [], 0
    for t in cands:
        if t.ref in judged_refs:
            continue
        if not t.readable or limits.get(t.client, {}).get("store_content") is not True:
            skipped += 1
            continue
        usable.append(t)
    out["skipped_no_content"] = skipped
    picked = ed.rust("sample_batch", {"traces": [{"id": t.ref, "client": t.client, "agent": t.agent} for t in usable], "rate": rate,
                                      "day_cap": day_cap, "day_count": len(judged_refs), "done_groups": [list(g) for g in sorted({(t[1], t[2]) for t in today})]})["selected"]
    out["selected"] = len(picked)
    if not picked:
        return out
    by_ref = {t.ref: t for t in usable}
    items, outputs, tags = [], {}, {}
    for ref in picked:
        t = reader.read(ref)
        if t is None or not t.readable:
            out["skipped_no_content"] += 1
            continue
        items.append({"item_id": ref, "input": t.input or "(no user message stored)", "context": list(t.context)})
        outputs[ref] = {"output": t.output, "context": list(t.context)}
        tags[ref] = {"trace_ref": ref, "client": by_ref[ref].client, "agent": by_ref[ref].agent}
    if not items:
        return out
    ds = ed.from_items("production-sample", items, source="production")
    cfg = er.EvalConfig(dataset=ds, target=lambda item: outputs[item["item_id"]], judge=judge, metrics=list(metrics), workspace_id=workspace_id,
                        privacy_mode=privacy_mode, workspace_settings=settings,
                        budget_usd=min(budget_usd, remaining) if budget_usd is not None else remaining, env=env if env is not None else {},
                        run_id=f"prod-{day}-{ds.set_hash[:8]}", git_sha="", persist_dataset=False, store_outputs=False, item_tags=tags,
                        target_label="production")
    run_id = er.start_run(store, cfg)
    res = er.run(store, run_id, cfg)
    out.update(run_id=run_id, status=res["status"], judged=len(items), spend_usd=res["spend_usd"])
    return out


# --------------------------------------------------------------------------- promotion (Task 13)

def _audit(conn: Any, actor: str, action: str, resource_id: str, detail: dict) -> None:
    from context_compiler import cost_store
    cost_store._audit(conn, actor, action, resource_id, None, detail)


def promote(reader, trace_ref: str, dataset: ed.Dataset, viewer: dict, *, privacy_mode: str = "standard",
            audit: Optional[Callable] = None) -> dict:
    """Copy one stored production trace into `dataset` as a new item and return `{dataset, item_id, secrets_redacted}`.

    Refused (PromoteRefused, nothing written, nothing audited) unless the viewer has the `content` privilege
    (`viewer = {"actor": ..., "permissions": {...}}`), the privacy mode is not Sealed and the trace's stored content is
    readable. Every copied text goes through the secret guard (secrets replaced, count kept). The trace's answer is kept
    as `metadata.production_output`, NOT as the expected answer: a person sets `expected_output`. The new dataset has a
    new content-derived version; the old one is unchanged. Audited with ids and counts only."""
    if "content" not in set(viewer.get("permissions") or ()):
        raise PromoteRefused("content_privilege_required", "promoting stored content needs the content privilege")
    if privacy_mode == "sealed":
        raise PromoteRefused("promote_refused_sealed", "Sealed mode keeps no content to promote")
    trace = reader.read(trace_ref)
    if trace is None:
        raise PromoteRefused("trace_not_found")
    if trace.protection == "sealed":
        raise PromoteRefused("promote_refused_sealed", "this trace's content is sealed")
    if not trace.readable:
        raise PromoteRefused("trace_content_unreadable", "this trace's content is not stored in a readable form")
    item_id = "trace-" + trace.ref.replace("-", "")[:16]
    if any(i["item_id"] == item_id for i in dataset.items):
        raise PromoteRefused("already_in_dataset")
    secrets, scrubbed = 0, []
    for text in (trace.input, trace.output, *trace.context):
        s, n = ej.scrub(text)
        scrubbed.append(s)
        secrets += n
    item = {"item_id": item_id, "input": scrubbed[0] or "(no user message stored)",
            "metadata": {"promoted_from": trace.ref, "production_output": scrubbed[1], "client": trace.client, "agent": trace.agent,
                         "secrets_redacted": secrets}}
    if len(scrubbed) > 2:
        item["context"] = scrubbed[2:]
    try:
        new = ed.from_items(dataset.name, [*dataset.items, item], source=dataset.source)
    except ed.DatasetError as e:
        raise PromoteRefused("dataset_invalid", str(e)) from e
    if audit is not None:
        audit(viewer.get("actor", ""), "eval_promote_trace", f"{dataset.name}/{item_id}",
              {"trace": trace.ref, "from_version": dataset.version, "to_version": new.version, "secrets_redacted": secrets})
    return {"dataset": new, "item_id": item_id, "secrets_redacted": secrets}
