"""Resumable outcome-evaluation runner (plan 2026-11-07, Task 6).

    cfg = EvalConfig(dataset=ds, target=RecordedTarget("out.jsonl"), judge=judge, metrics=["answer_correctness"], ...)
    run_id = start_run(store, cfg)
    result = run(store, run_id, cfg)          # {"status": "complete" | "capped" | "failed", ...}; safe to call again
    rep = report(store, run_id, baseline=...)  # aggregates, comparisons and the gate: all numbers come from Rust

Rules this module keeps:
* Judging is behind `eval_judge.judge_gate` (checked up front for a live judge, before the target is even called) and
  the judge scrubs every text itself. A reference check (`metric == "reference_check"`) needs no judge and sends nothing.
* Spend: the run's cap comes from Rust `budget` (CC_EVAL_RUN_CAP_USD default $5, CC_EVAL_MONTH_CAP_USD default $50);
  before each judge call the estimated cost is reserved and a call that could pass the cap is not made (`capped`).
* A score row that lacks judge, rubric, dataset or cost fields is refused by the store (E3).
* Outputs and judge reasons are content: stored through the privacy core, and not at all in Sealed mode or for a client
  profile with content storage off. Scores are always stored.
* Resumable: an output or score that exists is never recomputed or re-charged.
"""
from __future__ import annotations

import importlib
import json
import re
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from context_compiler import eval_judge as ej
from context_compiler import eval_net
from context_compiler.eval_datasets import Dataset, DatasetHashMismatch, rust

REFERENCE_CHECK = "reference_check"
DEFAULT_RUN_CAP_USD = 5.0
DEFAULT_MONTH_CAP_USD = 50.0
DEFAULT_SEED = 20_261_107
REASON_CHARS = 200
#: Retrieval metrics from ids (no judge, nothing sent anywhere): metric name -> key of the Rust `retrieval` result.
RETRIEVAL_METRICS = {"context_precision": "precision", "context_recall": "recall", "mrr": "mrr", "ndcg": "ndcg"}
#: Claim-level metrics: one two-step judge pass (extract claims, one verdict per claim) feeds both.
CLAIM_METRICS = ("faithfulness", "hallucination")
CLAIM_RUBRIC_ID = "faithfulness_claims+claim_support"
JUDGED_PRECISION = "context_precision_judged"
JUDGE_REQUIRED = CLAIM_METRICS + (JUDGED_PRECISION,)
MAX_JUDGED_CHUNKS = 30
#: Agent metrics computed from tool calls and step counts (no judge, nothing sent anywhere).
TOOL_METRICS = ("tool_call_correctness", "trajectory_match", "step_efficiency")
TOOL_JUDGE = ("tool_match", "local", "", 1)
RETRIEVAL_JUDGE = ("retrieval_ids", "local", "retrieval_ids", 1)
#: Library metrics that no judge scores (see eval_metric_library): metric -> (judge name, provider)
LOCAL_METRICS = {"json_correctness": ("json_schema", "local")}
SCORE_REQUIRED = ("judge_model", "judge_provider", "rubric_id", "rubric_version", "dataset_id", "dataset_version", "cost_usd")


class StoreError(ValueError):
    """A write the store refuses (an incomplete score row)."""


class JudgeNotConfigured(ValueError):
    """A judged metric was asked for with no judge. `code` is stable (callers branch on it, not on the message)."""
    code = "judge_unavailable"


class BudgetBlocked(ValueError):
    """The run was refused before any call: the cap is not positive or the month's eval budget is used up."""


# --------------------------------------------------------------------------- targets

def _normalise_reply(r: Any) -> dict:
    """A target's reply as {output, context, context_ids, tool_calls, steps}; text alone is just the output."""
    if isinstance(r, str):
        return {"output": r}
    if isinstance(r, dict):
        out = r.get("output", r.get("actual_output", r.get("answer", r.get("response", ""))))
        return {"output": out if isinstance(out, str) else json.dumps(out), "context": r.get("context") or r.get("retrieval_context"),
                "context_ids": r.get("context_ids"), "tool_calls": r['tool_calls'] if 'tool_calls' in r else r.get("tools_called"),
                "steps": r.get("steps"), "loop_detected": r.get("loop_detected")}
    raise TypeError("a target must return text or an object with 'output'")


class CallableTarget:
    """`pkg.mod:function` (or a callable) called with the item input; returns text or {output, context, ...}."""
    kind = "callable"

    def __init__(self, fn: "str | Callable"):
        if isinstance(fn, str):
            mod, _, name = fn.partition(":")
            if not mod or not name:
                raise ValueError("a callable target is 'package.module:function'")
            self.label, self.fn = fn, getattr(importlib.import_module(mod), name)
        else:
            self.label, self.fn = getattr(fn, "__name__", "callable"), fn

    def __call__(self, item: dict) -> dict:
        return _normalise_reply(self.fn(item["input"]))


class HttpTarget:
    """POST {"item_id", "input"} to the user's endpoint; the reply is text or the same object shape."""
    kind = "http"

    def __init__(self, url: str, timeout: float = 60.0, headers: Optional[dict] = None):
        eval_net.check_url(url)  # http(s) only, never link-local or a metadata service
        self.label, self.url, self.headers = url, url, dict(headers or {})
        self.timeout = min(timeout, ej.ITEM_BUDGET_S)  # the same total budget as one judge call

    def __call__(self, item: dict) -> dict:
        req = urllib.request.Request(self.url, data=json.dumps({"item_id": item["item_id"], "input": item["input"]}).encode(),
                                     headers={"content-type": "application/json", **self.headers}, method="POST")
        body = eval_net.fetch(req, self.timeout).decode("utf-8", "replace")  # no redirects, reply capped at 1 MiB
        try:
            return _normalise_reply(json.loads(body))
        except ValueError:
            return _normalise_reply(body)


class RecordedTarget:
    """A JSONL of outputs recorded elsewhere ({item_id, output, context?, context_ids?, tool_calls?, steps?}). Makes no
    target calls: we only score."""
    kind = "recorded"

    def __init__(self, path):
        self.label, self.rows = str(path), {}
        for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except ValueError as e:
                raise ValueError(f"{Path(path).name}: line {n} is not valid JSON") from e
            if not isinstance(r, dict) or not isinstance(r.get("item_id"), str):
                raise ValueError(f"{Path(path).name}: line {n} needs a string item_id")
            self.rows[r["item_id"]] = r

    def __call__(self, item: dict) -> dict:
        if item["item_id"] not in self.rows:
            raise KeyError("no recorded output for this item")
        return _normalise_reply(self.rows[item["item_id"]])


# --------------------------------------------------------------------------- config

@dataclass
class EvalConfig:
    dataset: Dataset
    target: Any
    judge: Optional[Any] = None
    metrics: Sequence[str] = ()
    thresholds: dict = field(default_factory=dict)
    budget_usd: Optional[float] = None
    target_label: str = ""
    target_config: dict = field(default_factory=dict)
    workspace_id: str = "default"
    privacy_mode: str = "standard"
    workspace_settings: dict = field(default_factory=dict)
    client_limits: dict = field(default_factory=dict)
    run_id: Optional[str] = None
    env: Optional[dict] = None
    git_sha: Optional[str] = None
    #: a live judge with no prices cannot be held to the cap: it is refused unless the caller says so
    allow_unmetered: bool = False
    #: tool_call_correctness mode: exact | subset | ordered
    tool_mode: str = "subset"
    #: cut-off for context precision / nDCG (None = the whole retrieved list)
    k: Optional[int] = None
    #: production sampling (eval_traces): the items are production content, so the dataset rows and the output copies
    #: are not persisted; only scores (with their trace_ref, client and agent from `item_tags`) are
    persist_dataset: bool = True
    store_outputs: bool = True
    #: the registry prompt the target used (Task 9): `prompt_meta` keys only (ids, version, label, hash; never text),
    #: recorded in the run's target_config["prompt"] and shown by the gate as `prompt_version`
    prompt: Optional[dict] = None
    item_tags: dict = field(default_factory=dict)
    #: Authenticated application selection. None preserves the CLI runner's existing contract.
    application_metrics: Optional[dict] = None
    judge_unavailable_code: str = 'judge_not_configured'
    evaluation_deadline: Optional[float] = None


def _env(cfg: EvalConfig) -> dict:
    return os.environ if cfg.env is None else cfg.env


def _float_env(env, name: str, default: float) -> float:
    try:
        v = float(env.get(name, ""))
        return v if v > 0 else default
    except ValueError:
        return default


def limits(env: Optional[dict] = None) -> dict:
    env = os.environ if env is None else env
    return {"run_cap_usd": _float_env(env, "CC_EVAL_RUN_CAP_USD", DEFAULT_RUN_CAP_USD),
            "month_cap_usd": _float_env(env, "CC_EVAL_MONTH_CAP_USD", DEFAULT_MONTH_CAP_USD)}


_PROMPT_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_PROMPT_LABEL = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_PROMPT_HASH = re.compile(r"^[0-9a-f]{1,128}$")


def prompt_meta(p: Any) -> Optional[dict]:
    """The registry prompt fields an eval run or a trace view may carry: `prompt_id`, `prompt_version` (a positive
    int), `prompt_label` (or None) and `prompt_hash`; anything else (a template, rendered text) is dropped. None when
    `p` names no valid prompt."""
    if not isinstance(p, dict):
        return None
    pid, ver, label, h = p.get("prompt_id"), p.get("prompt_version"), p.get("prompt_label"), p.get("prompt_hash")
    if not (isinstance(pid, str) and _PROMPT_ID.match(pid) and type(ver) is int and 0 < ver < 2 ** 31):
        return None
    return {"prompt_id": pid, "prompt_version": ver,
            "prompt_label": label if isinstance(label, str) and _PROMPT_LABEL.match(label) else None,
            "prompt_hash": h if isinstance(h, str) and _PROMPT_HASH.match(h) else ""}


def prompt_version_text(rec: Any) -> str:
    """`<prompt_id> v<N> (<label>)` of a run record's target_config["prompt"], "" without one."""
    tc = rec.get("target_config") if isinstance(rec, dict) else None
    m = prompt_meta((tc or {}).get("prompt") if isinstance(tc, dict) else None)
    if m is None:
        return ""
    return f"{m['prompt_id']} v{m['prompt_version']}" + (f" ({m['prompt_label']})" if m["prompt_label"] else "")


def target_config_of(cfg: "EvalConfig") -> dict:
    """The run's stored target_config: the caller's, plus `prompt` (prompt_meta) when the config names one."""
    out = dict(cfg.target_config or {})
    m = prompt_meta(cfg.prompt)
    if m is not None:
        out["prompt"] = m
    else:
        out.pop("prompt", None)
    return out


def detect_git_sha(env: Optional[dict] = None) -> str:
    env = os.environ if env is None else env
    if env.get("GITHUB_SHA"):
        return env["GITHUB_SHA"].strip()
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _is_live(cfg: EvalConfig) -> bool:
    return bool(cfg.judge is not None and getattr(cfg.judge, "live", False))


def _metrics(cfg: EvalConfig) -> list:
    if cfg.metrics:
        return list(cfg.metrics)
    base = [REFERENCE_CHECK] if any(i.get("check") for i in cfg.dataset.items) else []
    return base + (["answer_correctness"] if cfg.judge is not None else [])


def _store_content(cfg: EvalConfig) -> bool:
    return cfg.privacy_mode != "sealed" and cfg.client_limits.get("store_content") is not False


def _protect_context(cfg: EvalConfig, context) -> Optional[list]:
    """Retrieved documents are content like the output: each chunk goes through the privacy core (secrets replaced,
    ciphertext in Encrypted) and none is stored in Sealed mode or for a client profile with content storage off."""
    if not context or not _store_content(cfg) or not isinstance(context, list):
        return None
    return [_protect(cfg, c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)) for c in context]


def _tool_names_only(calls) -> Optional[list]:
    """Tool calls as stored: names and argument KEYS only (argument values are content and are never stored)."""
    if not isinstance(calls, list):
        return None
    return [{"name": c.get("name"), "arg_keys": sorted(c["args"]) if isinstance(c.get("args"), dict) else []}
            for c in calls if isinstance(c, dict)]


def _neutralise(texts: Sequence[str]) -> list:
    """Chunks and claims with the judge prompts' fence markers broken up (Rust), so data cannot close its own fence."""
    return rust("neutralise", {"texts": [t if isinstance(t, str) else json.dumps(t) for t in texts]})["texts"]


def _protect(cfg: EvalConfig, text: Optional[str]) -> Optional[str]:
    """A content column's value under the workspace's mode: None when content may not be stored."""
    if text is None or not _store_content(cfg):
        return None
    from context_compiler import privacy_mode
    return privacy_mode.protect_text(text, cfg.privacy_mode)


# --------------------------------------------------------------------------- stores

class MemoryStore:
    """In-memory store (CLI default, tests). Same surface as `PgStore`."""

    def __init__(self, workspace_id: str = "default", namespace_id: str = "ns_unassigned"):
        self.workspace_id = workspace_id
        self.namespace_id = namespace_id
        self.datasets, self.runs, self.outputs, self.scores, self.labels = {}, {}, {}, {}, {}
        self._lock = threading.Lock()

    def _mine(self, run_id: str) -> bool:
        r = self.runs.get(run_id)
        return r is not None and r["workspace_id"] == self.workspace_id

    def put_dataset(self, ds: Dataset, workspace_id: str) -> None:
        with self._lock:
            self.datasets.setdefault((workspace_id, ds.name, ds.version), replace(ds, meta={
                **ds.meta, "namespace_id": ds.meta.get("namespace_id", self.namespace_id)}))

    def create_run(self, run: dict) -> None:
        with self._lock:
            dataset = self.datasets.get((run["workspace_id"], run["dataset_name"], run["dataset_version"]))
            namespace = dataset.meta.get("namespace_id", self.namespace_id) if dataset else self.namespace_id
            self.runs.setdefault(run["run_id"], {**run, "namespace_id": namespace, "budget_month": datetime.now(timezone.utc).strftime("%Y-%m")})

    def reserve_cost(self, run_id: str, estimate: float, month_cap: float) -> Optional[float]:
        with self._lock:
            month = datetime.now(timezone.utc).strftime("%Y-%m")
            run = self.runs[run_id]
            used = sum(r["spend_usd"] for r in self.runs.values()
                       if r["workspace_id"] == self.workspace_id and r.get("budget_month") == month)
            if run.get("budget_month") != month or run["spend_usd"] + estimate > run["spend_cap_usd"] or used + estimate > month_cap:
                return None
            run["spend_usd"] += estimate
            return run["spend_usd"]

    def settle_cost(self, run_id: str, delta: float) -> float:
        with self._lock:
            self.runs[run_id]["spend_usd"] += delta
            return self.runs[run_id]["spend_usd"]

    def get_run(self, run_id: str) -> Optional[dict]:
        return dict(self.runs[run_id]) if self._mine(run_id) else None

    def update_run(self, run_id: str, **kw) -> None:
        with self._lock:
            self.runs[run_id].update(kw)

    def month_spent_usd(self, workspace_id: str) -> float:
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        return sum(r["spend_usd"] for r in self.runs.values()
                   if r["workspace_id"] == workspace_id == self.workspace_id and r.get("budget_month") == month)

    def get_output(self, run_id: str, item_id: str) -> Optional[dict]:
        return self.outputs.get((run_id, item_id)) if self._mine(run_id) else None

    def add_output(self, run_id: str, item_id: str, row: dict) -> None:
        with self._lock:
            self.outputs.setdefault((run_id, item_id), dict(row))

    def has_score(self, run_id: str, item_id: str, metric: str) -> bool:
        return (run_id, item_id, metric) in self.scores

    def add_score(self, run_id: str, row: dict) -> None:
        _check_score_row(row)
        with self._lock:
            self.scores.setdefault((run_id, row["item_id"], row["metric"]), dict(row))

    def list_scores(self, run_id: str) -> list:
        return [dict(v) for (rid, _i, _m), v in sorted(self.scores.items()) if rid == run_id and self._mine(run_id)]

    def production_spend_today(self, day: str) -> float:
        return sum(r["spend_usd"] for rid, r in self.runs.items() if rid.startswith(f"prod-{day}-") and r["workspace_id"] == self.workspace_id)

    def production_today(self, day: str) -> list:
        """(trace_ref, client, agent) of every production cell written for `day` (a `prod-<day>-...` run)."""
        seen = {}
        for (rid, _i, _m), v in self.scores.items():
            if rid.startswith(f"prod-{day}-") and self._mine(rid) and v.get("trace_ref"):
                seen[v["trace_ref"]] = (v["trace_ref"], v.get("client", ""), v.get("agent", ""))
        return sorted(seen.values())

    def list_datasets(self) -> list:
        return [{"name": d.name, "version": d.version, "items": len(d), "set_hash": d.set_hash, "source": d.source}
                for (ws, _n, _v), d in sorted(self.datasets.items()) if ws == self.workspace_id]

    def get_dataset(self, name: str, version: Optional[str] = None) -> Optional[Dataset]:
        found = [d for (ws, n, v), d in self.datasets.items() if ws == self.workspace_id and n == name and (version is None or v == version)]
        return found[-1] if found else None

    def list_runs(self) -> list:
        return [dict(r) for r in self.runs.values() if r["workspace_id"] == self.workspace_id]

    def get_items(self, run_id: str) -> dict:
        r = self.get_run(run_id)
        ds = self.datasets.get((self.workspace_id, r["dataset_name"], r["dataset_version"])) if r else None
        return {i["item_id"]: i for i in ds.items} if ds else {}

    def add_label(self, row: dict, conn=None) -> None:
        _check_label_row(row)
        with self._lock:
            self.labels[(row["run_id"], row["item_id"], row["metric"], row["labeller"])] = dict(row)

    def list_labels(self) -> list:
        return [dict(v) for _k, v in sorted(self.labels.items())]


LABEL_REQUIRED = ("run_id", "item_id", "metric", "rubric_id", "rubric_version", "judge_model", "kind", "judge_label", "human_label")


def _check_label_row(row: dict) -> None:
    missing = [k for k in LABEL_REQUIRED if row.get(k) is None or row.get(k) == ""]
    if missing:
        raise StoreError(f"label row lacks: {', '.join(missing)}")
    row.setdefault("labeller", "")
    hi = 1 if row["kind"] == "binary" else 5
    lo = 0 if row["kind"] == "binary" else 1
    if row["kind"] not in ("binary", "ordinal") or not all(isinstance(row[k], int) and lo <= row[k] <= hi for k in ("judge_label", "human_label")):
        raise StoreError("a label is 0/1 (binary) or 1-5 (ordinal)")


def _check_score_row(row: dict) -> None:
    missing = [k for k in SCORE_REQUIRED if row.get(k) is None or row.get(k) == ""]
    if missing:
        raise StoreError(f"score row for {row.get('item_id')}/{row.get('metric')} lacks: {', '.join(missing)}")
    if not row.get("item_id") or not row.get("metric"):
        raise StoreError("score row needs item_id and metric")
    if row.get("unscored") != (row.get("score") is None):
        raise StoreError("a score row is either scored or unscored, never both")


class PgStore:
    """Postgres store over the `cc_eval_*` tables. `connection()` is a context manager yielding a psycopg connection."""

    def __init__(self, connection: Callable, workspace_id: str = "default", namespaces: Optional[list] = None,
                 namespace_id: str = "ns_unassigned"):
        self.connection = connection
        self.workspace_id = workspace_id
        self.namespaces = namespaces
        self.namespace_id = namespace_id

    def _visible(self, namespace: str) -> bool:
        return self.namespaces is None or namespace in self.namespaces

    def _result_visibility(self):
        """Linked embedded results follow the source run's current catalog ancestry."""
        # The offline evaluator can be used with only its own schema installed.
        # Such stores cannot authorize embedded source runs; ordinary offline runs remain usable.
        with self.connection() as c:
            has_catalog = c.execute("SELECT to_regclass('cc_runs') IS NOT NULL").fetchone()[0]
        if not has_catalog:
            return ("target_config->'recorded_evaluation' IS NULL AND namespace_id=ANY(%s::text[])",
                    [self.namespaces])
        from context_compiler.eval_scope import run_hierarchy_predicate
        source = "target_config->'recorded_evaluation'->>'source_run_id'"
        predicate, args = run_hierarchy_predicate('(' + source + ')::uuid',
            {'workspace': self.workspace_id, 'namespaces': self.namespaces or []})
        return ("((target_config->'recorded_evaluation' IS NULL AND namespace_id=ANY(%s::text[])) OR "
                "(target_config->'recorded_evaluation' IS NOT NULL AND " + predicate + '))',
                [self.namespaces, *args])

    def _require_run(self, run_id: str) -> None:
        if self.get_run(run_id) is None:
            raise KeyError("run not found")

    def reserve_cost(self, run_id: str, estimate: float, month_cap: float) -> Optional[float]:
        if self.namespaces is not None:
            self._require_run(run_id)
        with self.connection() as c, c.transaction():
            # The same lock spans all runs and replicas of this workspace. Commit the
            # reservation before network I/O; a crash/ambiguous failure keeps the charge.
            c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("eval-budget/" + self.workspace_id,))
            row = c.execute("SELECT spend_usd, spend_cap_usd, created_at >= date_trunc('month', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' "
                            "FROM cc_eval_runs WHERE run_id=%s AND workspace_id=%s FOR UPDATE", (run_id, self.workspace_id)).fetchone()
            used = c.execute("SELECT COALESCE(SUM(spend_usd),0) FROM cc_eval_runs WHERE workspace_id=%s "
                             "AND created_at >= date_trunc('month', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'", (self.workspace_id,)).fetchone()[0]
            if row is None or not row[2] or float(row[0]) + estimate > float(row[1]) or float(used) + estimate > month_cap:
                return None
            return float(c.execute("UPDATE cc_eval_runs SET spend_usd=spend_usd+%s WHERE run_id=%s AND workspace_id=%s RETURNING spend_usd",
                                   (estimate, run_id, self.workspace_id)).fetchone()[0])

    def settle_cost(self, run_id: str, delta: float) -> float:
        if self.namespaces is not None:
            self._require_run(run_id)
        with self.connection() as c:
            return float(c.execute("UPDATE cc_eval_runs SET spend_usd=spend_usd+%s WHERE run_id=%s AND workspace_id=%s RETURNING spend_usd",
                                   (delta, run_id, self.workspace_id)).fetchone()[0])

    def put_dataset(self, ds: Dataset, workspace_id: str) -> None:
        namespace = ds.meta.get("namespace_id", self.namespace_id)
        if not self._visible(namespace):
            raise KeyError("dataset not found")
        with self.connection() as c, c.transaction():
            if namespace != "ns_unassigned":
                bound = c.execute("SELECT 1 FROM cc_namespaces n JOIN cc_workspace_bindings b ON b.catalog_id=n.catalog_id "
                                  "WHERE n.namespace_id=%s AND b.workspace_id=%s AND b.access='read_write'",
                                  (namespace, "ws_default" if self.workspace_id in ("", "default") else self.workspace_id)).fetchone()
                if bound is None:
                    raise StoreError("namespace is not writable in this workspace")
            c.execute("""INSERT INTO cc_eval_datasets (workspace_id, name, version, set_hash, item_count, source, namespace_id)
                         VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                      (self.workspace_id, ds.name, ds.version, ds.set_hash, len(ds), ds.source, namespace))
            owner = c.execute("SELECT namespace_id FROM cc_eval_datasets WHERE workspace_id=%s AND name=%s AND version=%s FOR UPDATE",
                              (self.workspace_id, ds.name, ds.version)).fetchone()
            if owner[0] != namespace:
                raise StoreError("dataset ownership conflict")
            for i in ds.items:
                c.execute("""INSERT INTO cc_eval_items (workspace_id, dataset_name, dataset_version, item_id, item)
                             VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                          (self.workspace_id, ds.name, ds.version, i["item_id"], json.dumps(i)))

    def create_run(self, run: dict) -> None:
        with self.connection() as c:
            owner = c.execute("SELECT namespace_id FROM cc_eval_datasets WHERE workspace_id=%s AND name=%s AND version=%s",
                              (self.workspace_id, run["dataset_name"], run["dataset_version"])).fetchone()
            namespace = owner[0] if owner else self.namespace_id
            if not self._visible(namespace):
                raise KeyError("dataset not found")
            c.execute("""INSERT INTO cc_eval_runs (run_id, workspace_id, dataset_name, dataset_version, dataset_hash,
                         target_label, target_config, git_sha, judge_model, judge_provider, metrics, spend_cap_usd, status, namespace_id)
                         VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (run_id) DO NOTHING""",
                      (run["run_id"], self.workspace_id, run["dataset_name"], run["dataset_version"], run["dataset_hash"],
                       run["target_label"], json.dumps(run["target_config"]), run["git_sha"], run["judge_model"],
                       run["judge_provider"], run["metrics"], run["spend_cap_usd"], run["status"], namespace))

    _RUN_COLS = ("run_id", "workspace_id", "dataset_name", "dataset_version", "dataset_hash", "target_label",
                 "target_config", "git_sha", "judge_model", "judge_provider", "metrics", "spend_cap_usd", "spend_usd",
                 "unmetered_calls", "status", "namespace_id")

    def get_run(self, run_id: str) -> Optional[dict]:
        visibility, args = self._result_visibility() if self.namespaces is not None else ('TRUE', [])
        with self.connection() as c:
            row = c.execute(f"SELECT {', '.join(self._RUN_COLS)} FROM cc_eval_runs WHERE run_id = %s AND workspace_id = %s AND " + visibility,
                               [run_id, self.workspace_id, *args]).fetchone()
        return dict(zip(self._RUN_COLS, row)) if row else None

    def update_run(self, run_id: str, **kw) -> None:
        if self.namespaces is not None:
            self._require_run(run_id)
        allowed = {"status", "spend_usd", "unmetered_calls"}
        with self.connection() as c:
            for k, v in kw.items():
                if k in allowed:
                    c.execute(f"UPDATE cc_eval_runs SET {k} = %s WHERE run_id = %s AND workspace_id = %s",
                              (v, run_id, self.workspace_id))
            if kw.get("status") in ("complete", "capped", "failed"):
                c.execute("UPDATE cc_eval_runs SET finished_at = NOW() WHERE run_id = %s AND workspace_id = %s",
                          (run_id, self.workspace_id))

    def month_spent_usd(self, workspace_id: str) -> float:
        with self.connection() as c:
            row = c.execute("""SELECT COALESCE(SUM(spend_usd), 0) FROM cc_eval_runs WHERE workspace_id = %s
                               AND created_at >= date_trunc('month', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'""", (self.workspace_id,)).fetchone()
        return float(row[0])

    def get_output(self, run_id: str, item_id: str) -> Optional[dict]:
        if self.namespaces is not None:
            self._require_run(run_id)
        with self.connection() as c:
            row = c.execute("SELECT output, context, tool_calls, steps, error FROM cc_eval_outputs "
                            "WHERE run_id=%s AND item_id=%s AND workspace_id=%s", (run_id, item_id, self.workspace_id)).fetchone()
        return dict(zip(("output", "context", "tool_calls", "steps", "error"), row)) if row else None

    def add_output(self, run_id: str, item_id: str, row: dict) -> None:
        if self.namespaces is not None:
            self._require_run(run_id)
        with self.connection() as c:
            c.execute("""INSERT INTO cc_eval_outputs (workspace_id, run_id, item_id, output, context, tool_calls, steps, error)
                         VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                      (self.workspace_id, run_id, item_id, row.get("output"), json.dumps(row.get("context")) if row.get("context") is not None else None,
                       json.dumps(row.get("tool_calls")) if row.get("tool_calls") is not None else None, row.get("steps"),
                       row.get("error")))

    def has_score(self, run_id: str, item_id: str, metric: str) -> bool:
        if self.namespaces is not None:
            self._require_run(run_id)
        with self.connection() as c:
            return c.execute("SELECT 1 FROM cc_eval_scores WHERE run_id=%s AND item_id=%s AND metric=%s AND workspace_id=%s",
                             (run_id, item_id, metric, self.workspace_id)).fetchone() is not None

    def add_score(self, run_id: str, row: dict) -> None:
        if self.namespaces is not None:
            self._require_run(run_id)
        _check_score_row(row)
        with self.connection() as c:
            c.execute("""INSERT INTO cc_eval_scores (workspace_id, run_id, item_id, metric, score, pass, unscored, unscored_code, reason,
                         judge_model, judge_provider, rubric_id, rubric_version, dataset_id, dataset_version, cost_usd,
                         trace_ref, client, agent)
                         VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                      (self.workspace_id, run_id, row["item_id"], row["metric"], row.get("score"), row.get("pass"), row["unscored"],
                       row.get("unscored_code"), row.get("reason"), row["judge_model"], row["judge_provider"],
                       row["rubric_id"], row["rubric_version"], row["dataset_id"], row["dataset_version"], row["cost_usd"],
                       row.get("trace_ref"), row.get("client", ""), row.get("agent", "")))

    _LABEL_COLS = ("run_id", "item_id", "metric", "rubric_id", "rubric_version", "judge_model", "kind", "judge_label",
                   "human_label", "labeller")

    def production_spend_today(self, day: str) -> float:
        with self.connection() as c:
            return float(c.execute("SELECT COALESCE(SUM(spend_usd), 0) FROM cc_eval_runs WHERE workspace_id = %s AND run_id LIKE %s",
                                   (self.workspace_id, f"prod-{day}-%")).fetchone()[0])

    def production_today(self, day: str) -> list:
        with self.connection() as c:
            rows = c.execute("SELECT DISTINCT trace_ref, client, agent FROM cc_eval_scores WHERE workspace_id = %s AND run_id LIKE %s "
                             "AND trace_ref IS NOT NULL ORDER BY trace_ref", (self.workspace_id, f"prod-{day}-%")).fetchall()
        return [tuple(r) for r in rows]

    def list_datasets(self) -> list:
        with self.connection() as c:
            rows = c.execute("SELECT name, version, item_count, set_hash, source, namespace_id FROM cc_eval_datasets WHERE workspace_id = %s "
                             "AND (%s::text[] IS NULL OR namespace_id=ANY(%s::text[])) ORDER BY name, created_at, version",
                             (self.workspace_id, self.namespaces, self.namespaces)).fetchall()
        return [{"name": n, "version": v, "items": k, "set_hash": h, "source": s, "namespace_id": ns}
                for n, v, k, h, s, ns in rows if self._visible(ns)]

    def get_dataset(self, name: str, version: Optional[str] = None) -> Optional[Dataset]:
        with self.connection() as c:
            if version is None:
                head = c.execute("SELECT version, set_hash, source, namespace_id FROM cc_eval_datasets WHERE workspace_id = %s AND name = %s "
                                 "AND (%s::text[] IS NULL OR namespace_id=ANY(%s::text[])) ORDER BY created_at DESC, version LIMIT 1",
                                 (self.workspace_id, name, self.namespaces, self.namespaces)).fetchone()
            else:
                head = c.execute("SELECT version, set_hash, source, namespace_id FROM cc_eval_datasets WHERE workspace_id = %s AND name = %s AND version = %s",
                                 (self.workspace_id, name, version)).fetchone()
            if head is None or not self._visible(head[3]):
                return None
            rows = c.execute("SELECT item FROM cc_eval_items WHERE workspace_id = %s AND dataset_name = %s AND dataset_version = %s "
                             "ORDER BY item_id", (self.workspace_id, name, head[0])).fetchall()
        items = [json.loads(r[0]) if isinstance(r[0], str) else r[0] for r in rows]
        return Dataset(name, head[0], items, head[1], head[2] or "", {"namespace_id": head[3]})

    def list_runs(self) -> list:
        cols = ("run_id", "dataset_name", "dataset_version", "target_label", "judge_model", "judge_provider", "metrics", "spend_cap_usd",
                "spend_usd", "status", "created_at", "namespace_id", "target_config")
        visibility, args = self._result_visibility() if self.namespaces is not None else ('TRUE', [])
        with self.connection() as c:
            rows = c.execute(f"SELECT {', '.join(cols)} FROM cc_eval_runs WHERE workspace_id = %s "
                             "AND " + visibility + " ORDER BY created_at DESC LIMIT 200",
                             [self.workspace_id, *args]).fetchall()
        return [dict(zip(cols, r)) for r in rows]

    def get_items(self, run_id: str) -> dict:
        if self.namespaces is not None:
            self._require_run(run_id)
        with self.connection() as c:
            rows = c.execute("""SELECT i.item_id, i.item FROM cc_eval_items i JOIN cc_eval_runs r
                               ON r.workspace_id = i.workspace_id AND r.dataset_name = i.dataset_name AND r.dataset_version = i.dataset_version
                               WHERE r.run_id = %s AND r.workspace_id = %s""", (run_id, self.workspace_id)).fetchall()
        return {iid: (json.loads(it) if isinstance(it, str) else it) for iid, it in rows}

    def add_label(self, row: dict, conn=None) -> None:
        """`conn`: write on this connection (the review queue saves a label inside its claim transaction)."""
        if self.namespaces is not None:
            self._require_run(row["run_id"])
        _check_label_row(row)
        sql = """INSERT INTO cc_eval_labels (workspace_id, run_id, item_id, metric, rubric_id, rubric_version, judge_model, kind,
                 judge_label, human_label, labeller, reason) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                 ON CONFLICT (workspace_id, run_id, item_id, metric, labeller)
                 DO UPDATE SET human_label = EXCLUDED.human_label, reason = EXCLUDED.reason, created_at = NOW()"""
        args = (self.workspace_id, *(row[k] for k in self._LABEL_COLS), row.get("reason"))
        if conn is not None:
            conn.execute(sql, args)
            return
        with self.connection() as c:
            c.execute(sql, args)

    def list_labels(self) -> list:
        visibility, args = self._result_visibility() if self.namespaces is not None else ('TRUE', [])
        with self.connection() as c:
            rows = c.execute(f"SELECT {', '.join(self._LABEL_COLS)} FROM cc_eval_labels WHERE workspace_id = %s "
                             "AND run_id IN (SELECT run_id FROM cc_eval_runs WHERE workspace_id=%s AND " + visibility + ") "
                             "ORDER BY run_id, item_id, metric, labeller",
                             [self.workspace_id, self.workspace_id, *args]).fetchall()
        return [dict(zip(self._LABEL_COLS, r)) for r in rows]

    def _visible_run_ids(self):
        visibility, args = self._result_visibility() if self.namespaces is not None else ('TRUE', [])
        with self.connection() as c:
            return c.execute("SELECT run_id FROM cc_eval_runs WHERE workspace_id=%s AND " + visibility,
                             [self.workspace_id, *args]).fetchall()

    def list_scores(self, run_id: str) -> list:
        if self.namespaces is not None:
            self._require_run(run_id)
        cols = ("item_id", "metric", "score", "pass", "unscored", "unscored_code", "reason", "judge_model", "judge_provider",
                "rubric_id", "rubric_version", "dataset_id", "dataset_version", "cost_usd")
        with self.connection() as c:
            rows = c.execute(f"SELECT {', '.join(cols)} FROM cc_eval_scores WHERE run_id=%s AND workspace_id=%s "
                             "ORDER BY item_id, metric", (run_id, self.workspace_id)).fetchall()
        return [dict(zip(cols, r)) for r in rows]


def ensure_schema(conn) -> None:
    """Create the eval tables from the marked block of schema.sql (idempotent)."""
    from context_compiler.migrations import ddl_enabled
    if not ddl_enabled():  # CC_SCHEMA_AUTO_MIGRATE=0: `db migrate --apply` built it
        return
    text = (Path(__file__).parent / "metrics" / "schema.sql").read_text(encoding="utf-8")
    conn.execute(text.split("-- eval:begin", 1)[1].split("-- eval:end", 1)[0])


# --------------------------------------------------------------------------- run

def start_run(store, cfg: EvalConfig) -> str:
    """Record the run (and its dataset) and fix its spend cap. Raises JudgeRefused before anything is recorded when a
    live judge may not see content; BudgetBlocked when a live judge has no budget left."""
    live = _is_live(cfg)
    if cfg.workspace_id != getattr(store, "workspace_id", cfg.workspace_id):
        raise ValueError("this store belongs to another workspace than the config names")
    if live and not getattr(cfg.judge, "priced", True) and not cfg.allow_unmetered:
        raise ValueError("unmetered judge: no prices were given, so its spend cannot be held to the cap; "
                         "give --judge-price-in/--judge-price-out or pass --allow-unmetered")
    if live:
        pol = getattr(cfg.judge, "policy", None)
        ej.judge_gate(pol.workspace_settings if pol else cfg.workspace_settings,
                      pol.privacy_mode if pol else cfg.privacy_mode,
                      pol.client_limits if pol else cfg.client_limits)
    cap = 0.0
    if live:
        lim = limits(_env(cfg))
        b = rust_budget({"requested_usd": cfg.budget_usd if cfg.budget_usd is not None else lim["run_cap_usd"], **lim,
                         "month_spent_usd": store.month_spent_usd(cfg.workspace_id)})
        if b["blocked"]:
            raise BudgetBlocked(b["reason"])
        cap = b["allowed_cap_usd"]
    ds = cfg.dataset
    from context_compiler import eval_review
    eval_review.check_runnable(store, ds)  # draft or rejected goldens (E3) are not run
    if cfg.persist_dataset:
        store.put_dataset(ds, cfg.workspace_id)
    run_id = cfg.run_id or uuid.uuid4().hex
    store.create_run({
        "run_id": run_id, "workspace_id": cfg.workspace_id, "dataset_name": ds.name, "dataset_version": ds.version,
        "dataset_hash": ds.set_hash, "target_label": cfg.target_label or getattr(cfg.target, "label", ""),
        "target_config": target_config_of(cfg), "git_sha": cfg.git_sha if cfg.git_sha is not None else detect_git_sha(_env(cfg)),
        "judge_model": getattr(cfg.judge, "name", "") if cfg.judge is not None else "",
        "judge_provider": getattr(cfg.judge, "provider", "") if cfg.judge is not None else "",
        "metrics": ",".join(_metrics(cfg)), "spend_cap_usd": cap, "spend_usd": 0.0, "unmetered_calls": 0,
        "status": "running"})
    return run_id


def rust_budget(payload: dict) -> dict:
    from context_compiler.quality_ab import rust as qa_rust
    return qa_rust("budget", payload)


def _text(v: Any) -> str:
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def _row(cfg: EvalConfig, item: dict, metric: str, *, value: Optional[float], code: Optional[str], reason: Optional[str],
         judge: tuple, cost: float = 0.0) -> dict:
    p = rust("pass", {"value": value, "threshold": cfg.thresholds.get(metric)})["pass"] if value is not None else None
    model, provider, rid, rver = judge
    return {"item_id": item["item_id"], "metric": metric, "score": value, "pass": p, "unscored": value is None,
            "unscored_code": code, "reason": _protect(cfg, reason), "judge_model": model, "judge_provider": provider,
            "rubric_id": rid, "rubric_version": rver, "dataset_id": cfg.dataset.name, "dataset_version": cfg.dataset.version,
            "cost_usd": cost, **cfg.item_tags.get(item["item_id"], {})}


def _score_item(store, run_id: str, cfg: EvalConfig, item: dict, out: dict, state: dict) -> None:
    """Score every requested metric of one item; stops (state['capped']) before a call the cap cannot cover."""
    from context_compiler import eval_metric_library as lib
    if cfg.application_metrics is not None:
        from context_compiler.application_eval import score_selected
        return score_selected(store, run_id, lib.score_application(store, run_id, cfg, item, out, state), item, out, state)
    ref_judge = ("reference_check", "local", REFERENCE_CHECK, 1)
    for metric in _metrics(cfg):
        if state["capped"] or store.has_score(run_id, item["item_id"], metric):
            continue
        if out.get("error"):
            store.add_score(run_id, _row(cfg, item, metric, value=None, code="target_error", reason=None,
                                         judge=ref_judge if metric == REFERENCE_CHECK else _judge_id(cfg, metric)))
            continue
        answer = out.get("output") or ""
        if metric == REFERENCE_CHECK:
            if not item.get("check"):
                store.add_score(run_id, _row(cfg, item, metric, value=None, code="not_applicable_no_check", reason=None, judge=ref_judge))
                continue
            r = rust("reference_check", {"check": item["check"], "answer": answer})
            store.add_score(run_id, _row(cfg, item, metric, value=r.get("value"), code=r.get("code"),
                                         reason=r.get("reason"), judge=ref_judge))
            continue
        if metric in RETRIEVAL_METRICS:
            _retrieval_metric(store, run_id, cfg, item, out, metric)
            continue
        if metric in TOOL_METRICS:
            _tool_metric(store, run_id, cfg, item, out, metric)
            continue
        if lib.handles_cli(metric):  # metric library (plan 2026-11-18, E2)
            lib.score_metric(store, run_id, cfg, item, out, state, metric)
            continue
        if metric == "task_completion" and item.get("check"):  # the mechanical check is the stronger evidence
            r = rust("reference_check", {"check": item["check"], "answer": answer})
            store.add_score(run_id, _row(cfg, item, metric, value=r.get("value"), code=r.get("code"), reason=r.get("reason"),
                                         judge=ref_judge))
            continue
        if metric == "plan_adherence":
            _plan_adherence(store, run_id, cfg, item, out, state)
            continue
        if metric in JUDGE_REQUIRED and cfg.judge is None:
            raise JudgeNotConfigured(f"metric '{metric}' needs a judge")
        if metric in CLAIM_METRICS:
            _claim_metric(store, run_id, cfg, item, out, state, metric)
            continue
        if metric == JUDGED_PRECISION:
            _judged_precision(store, run_id, cfg, item, out, state)
            continue
        if cfg.judge is None:
            raise JudgeNotConfigured(f"metric '{metric}' needs a judge")
        rubric = ej.load_rubric(metric)
        if rubric.requires_expected and not item.get("expected_output"):
            store.add_score(run_id, _row(cfg, item, metric, value=None, code="not_applicable_no_reference", reason=None,
                                         judge=_judge_id(cfg, metric)))
            continue
        reply = _judge_call(store, run_id, cfg, state, rubric, input=_text(item["input"]), output=answer,
                            expected=item.get("expected_output") or "", context=out.get("context") or item.get("context") or ())
        if reply is None:  # the cap cannot cover another call
            continue
        if reply.error:
            value, code, reason = None, f"judge_{reply.error}", None
        else:
            p = rust("parse_rubric", {"raw": reply.raw})
            value, code, reason = (p["value"], None, p["reason"]) if p["scored"] else (None, p["code"], p["code"] + ": " + reply.raw[:REASON_CHARS])
        store.add_score(run_id, _row(cfg, item, metric, value=value, code=code, reason=reason,
                                     judge=_judge_id(cfg, metric, reply), cost=reply.cost_usd))


def _judge_id(cfg: EvalConfig, metric: str, reply: Optional[ej.JudgeReply] = None) -> tuple:
    if metric in RETRIEVAL_METRICS:
        return RETRIEVAL_JUDGE
    if metric in TOOL_METRICS:
        return TOOL_JUDGE[:2] + (metric, 1)
    if metric in LOCAL_METRICS:
        return LOCAL_METRICS[metric] + (metric, 1)
    rubric_id = CLAIM_RUBRIC_ID if metric in CLAIM_METRICS else "context_relevance" if metric == JUDGED_PRECISION else metric
    if reply is not None and reply.rubric_version:
        rver = reply.rubric_version
    else:
        rver = max(ej.load_rubric(r).version for r in rubric_id.split("+"))
    return (getattr(cfg.judge, "name", "") or "none", getattr(cfg.judge, "provider", "") or "none", rubric_id, rver)


def _judge_call(store, run_id: str, cfg: EvalConfig, state: dict, rubric, *, input: str, output: str, expected: str = "",
                context: Sequence[str] = ()):
    """One judge call under the spend cap: reserve first, then call, then record the spend. None when the cap cannot
    cover another call (state['capped'] is set)."""
    if cfg.evaluation_deadline is not None and time.monotonic() >= cfg.evaluation_deadline:
        state['capped'] = True
        return None
    judge = cfg.judge
    if judge.live:
        est = state["last_cost"]
        if hasattr(judge, "estimate_cost"):
            est = max(est, judge.estimate_cost(len(input) + len(output) + len(expected) + sum(map(len, context)) + len(rubric.prompt)))
        reserved = store.reserve_cost(run_id, est, limits(_env(cfg))["month_cap_usd"])
        if reserved is None:
            state["capped"] = True
            return None
        state["spend"] = reserved
    reply = judge.score(rubric, input=input, output=output, expected=expected, context=context)
    state["calls"] += 1
    if judge.live:
        state["spend"] = store.settle_cost(run_id, reply.cost_usd - est) if reply.cost_known else reserved
        state["last_cost"] = max(state["last_cost"], reply.cost_usd)
        if not reply.cost_known:
            state["unmetered"] += 1
        store.update_run(run_id, unmetered_calls=state["unmetered"])
    return reply


def _retrieval_metric(store, run_id: str, cfg: EvalConfig, item: dict, out: dict, metric: str) -> None:
    relevant, retrieved = item.get("relevant_context_ids") or [], out.get("context_ids")
    if not relevant:
        value, code = None, "not_measurable_no_relevant_ids"
    elif retrieved is None:
        value, code = None, "not_measurable_no_context_ids"
    else:
        payload = {"retrieved": retrieved, "relevant": relevant, **({"k": cfg.k} if cfg.k else {})}
        value = rust("retrieval", payload)[RETRIEVAL_METRICS[metric]]
        code = None if value is not None else "not_measurable_no_relevant_ids"
    store.add_score(run_id, _row(cfg, item, metric, value=value, code=code, reason=None, judge=RETRIEVAL_JUDGE))


def _names(calls) -> list:
    return [c.get("name", "") for c in calls if isinstance(c, dict)]


def _tool_metric(store, run_id: str, cfg: EvalConfig, item: dict, out: dict, metric: str) -> None:
    judge = TOOL_JUDGE[:2] + (metric, 1)

    def put(value, code=None, reason=None, ok=True):
        row = _row(cfg, item, metric, value=value, code=code, reason=reason, judge=judge)
        if value is not None and not ok:
            row["pass"] = False  # a wrong argument, a missing tool or a swapped order fails whatever the share is
        store.add_score(run_id, row)

    expected, actual, steps = item.get("expected_tools") or [], out.get("tool_calls"), out.get("steps")
    if metric == "step_efficiency":
        exp = item.get("expected_steps")
        if not exp or not isinstance(steps, int):
            return put(None, "not_measurable_no_steps")
        return put(rust("step_efficiency", {"expected": exp, "actual": steps})["score"])
    if not expected:
        return put(None, "not_measurable_no_expected_tools")
    if actual is None:
        return put(None, "not_measurable_no_tool_calls_recorded")
    if metric == "trajectory_match":
        r = rust("trajectory", {"expected": [t["name"] for t in expected], "actual": _names(actual)})
        return put(r["score"], None if r["score"] is not None else "not_measurable_no_expected_tools")
    r = rust("tool_calls", {"mode": cfg.tool_mode, "expected": expected, "actual": actual, "loop_detected": out.get("loop_detected")})
    parts = [f"{m['tool']}.{m['arg']} wrong or missing" for m in r["arg_mismatches"]]
    parts += [f"{t} not called" for t in r["missing"]] + [f"{t} not expected" for t in r["unexpected"]]
    reason = "; ".join(parts) or "all expected calls made"
    if r["loop_reported"] is True:
        reason += "; loop reported by the trace"
    put(r["score"], None if r["score"] is not None else "not_measurable_no_expected_tools", reason, r["ok"])


def _plan_adherence(store, run_id: str, cfg: EvalConfig, item: dict, out: dict, state: dict) -> None:
    rub = ej.load_rubric("plan_adherence")
    judge = _judge_id(cfg, "plan_adherence")
    plan = (item.get("metadata") or {}).get("plan")
    if cfg.judge is None:
        raise JudgeNotConfigured("metric 'plan_adherence' needs a judge")
    if not isinstance(plan, str) or not plan.strip():
        store.add_score(run_id, _row(cfg, item, "plan_adherence", value=None, code="not_measurable_no_plan", reason=None, judge=judge))
        return
    calls = out.get("tool_calls") or []
    steps = "\n".join(f"{i}. {c.get('name', '?')}({', '.join(sorted((c.get('args') or {}).keys())) if isinstance(c.get('args'), dict) else ''})"
                      for i, c in enumerate(calls, 1) if isinstance(c, dict))
    reply = _judge_call(store, run_id, cfg, state, rub, input=plan, output=steps)
    if reply is None:
        return
    if reply.error:
        value, code, reason = None, f"judge_{reply.error}", None
    else:
        p = rust("parse_rubric", {"raw": reply.raw})
        value, code, reason = (p["value"], None, p["reason"]) if p["scored"] else (None, p["code"], p["code"] + ": " + reply.raw[:REASON_CHARS])
    store.add_score(run_id, _row(cfg, item, "plan_adherence", value=value, code=code, reason=reason,
                                 judge=_judge_id(cfg, "plan_adherence", reply), cost=reply.cost_usd))


def _claim_steps(store, run_id: str, cfg: EvalConfig, item: dict, out: dict, state: dict, ctx: list) -> Optional[dict]:
    """The two judge steps for one output: extract claims, then one verdict per claim against the context. Returns the
    aggregate (and total cost), or None when the cap stopped it part way (no row is written for a partial pass)."""
    r1, r2 = ej.load_rubric("faithfulness_claims"), ej.load_rubric("claim_support")
    ctx = _neutralise(ctx)
    ver = max(r1.version, r2.version)
    reply = _judge_call(store, run_id, cfg, state, r1, input=_text(item["input"]), output=out.get("output") or "")
    if reply is None:
        return None
    cost = reply.cost_usd
    if reply.error:
        return {"code": f"judge_{reply.error}", "cost": cost, "ver": ver}
    parsed = rust("parse_claims", {"raw": reply.raw})
    if not parsed["parsed"]:
        return {"code": "no_claims_json", "cost": cost, "ver": ver}
    verdicts = []
    for claim in parsed["claims"]:
        rep = _judge_call(store, run_id, cfg, state, r2, input=claim, output="", context=ctx)
        if rep is None:
            return None
        cost += rep.cost_usd
        verdicts.append(None if rep.error else rust("claim_verdict", {"raw": rep.raw})["verdict"])
    sc = rust("claim_score", {"verdicts": verdicts, "extracted": parsed["extracted"]})
    return {"score": sc, "cost": cost, "ver": ver}


def _claim_metric(store, run_id: str, cfg: EvalConfig, item: dict, out: dict, state: dict, metric: str) -> None:
    ctx = out.get("context") or item.get("context") or []
    judge = (getattr(cfg.judge, "name", "") or "none", getattr(cfg.judge, "provider", "") or "none", CLAIM_RUBRIC_ID, 1)
    if not ctx:
        store.add_score(run_id, _row(cfg, item, metric, value=None, code="not_measurable_no_context", reason=None, judge=judge))
        return
    cache = state["claims"].get(item["item_id"])
    if cache is None:
        cache = _claim_steps(store, run_id, cfg, item, out, state, ctx)
        if cache is None:
            return
        state["claims"][item["item_id"]] = cache
    judge = judge[:3] + (cache["ver"],)
    cost, cache["cost"] = cache["cost"], 0.0  # the pass is charged on the first row written, once
    if "code" in cache:
        store.add_score(run_id, _row(cfg, item, metric, value=None, code=cache["code"], reason=None, judge=judge, cost=cost))
        return
    sc = cache["score"]
    value = sc["faithfulness" if metric == "faithfulness" else "hallucination"]
    reason = (f"{sc['total']} claim(s) scored: {sc['supported']} supported, {sc['contradicted']} contradicted, "
              f"{sc['not_found']} not found; unparsed {sc['unparsed']}; {sc['dropped_by_cap']} dropped by cap")
    store.add_score(run_id, _row(cfg, item, metric, value=value, code=None if value is not None else "not_measurable_no_claims",
                                 reason=reason, judge=judge, cost=cost))


def _judged_precision(store, run_id: str, cfg: EvalConfig, item: dict, out: dict, state: dict) -> None:
    """Context precision when chunk ids are not labelled: the judge rates each retrieved chunk, 4 or 5 is relevant."""
    ctx = _neutralise((out.get("context") or item.get("context") or [])[:MAX_JUDGED_CHUNKS])
    rub = ej.load_rubric("context_relevance")
    judge = (getattr(cfg.judge, "name", "") or "none", getattr(cfg.judge, "provider", "") or "none", "context_relevance", rub.version)
    if not ctx:
        store.add_score(run_id, _row(cfg, item, JUDGED_PRECISION, value=None, code="not_measurable_no_context", reason=None, judge=judge))
        return
    flags, cost, bad = [], 0.0, 0
    for chunk in ctx:
        rep = _judge_call(store, run_id, cfg, state, rub, input=_text(item["input"]), output="", context=[chunk])
        if rep is None:
            return
        cost += rep.cost_usd
        p = None if rep.error else rust("parse_rubric", {"raw": rep.raw})
        if p is None or not p["scored"]:
            bad += 1
        else:
            flags.append(p["score"] >= 4)
    if bad:
        store.add_score(run_id, _row(cfg, item, JUDGED_PRECISION, value=None, code="chunk_relevance_unparsed",
                                     reason=f"{bad} of {len(ctx)} chunk verdict(s) unparsed", judge=judge, cost=cost))
        return
    value = rust("retrieval", {"flags": flags, **({"k": cfg.k} if cfg.k else {})})["precision"]
    store.add_score(run_id, _row(cfg, item, JUDGED_PRECISION, value=value, code=None, reason=f"{sum(flags)} of {len(flags)} chunks relevant",
                                 judge=judge, cost=cost))


def run(store, run_id: str, cfg: EvalConfig) -> dict:
    """Run (or resume) a started run. Returns {status, spend_usd, spend_cap_usd, scored, unscored, calls, unmetered_calls}."""
    rec = store.get_run(run_id)
    if rec is None:
        raise KeyError(f"no run {run_id}")
    if rec["dataset_hash"] != cfg.dataset.set_hash:
        raise DatasetHashMismatch("this run was started on a different dataset content; start a new run")
    live = _is_live(cfg)
    if live:  # again: a resume must not skip the gate
        pol = getattr(cfg.judge, "policy", None)
        ej.judge_gate(pol.workspace_settings if pol else cfg.workspace_settings,
                      pol.privacy_mode if pol else cfg.privacy_mode, pol.client_limits if pol else cfg.client_limits)
    state = {"capped": False, "spend": float(rec["spend_usd"]), "cap": float(rec["spend_cap_usd"]), "last_cost": 0.0,
             "calls": 0, "target_calls": 0, "claims": {}, "unmetered": int(rec.get("unmetered_calls") or 0)}
    store.update_run(run_id, status="running")
    status = "complete"
    try:
        for item in cfg.dataset.items:
            if state["capped"]:
                break
            # A stored output is a protected copy (redacted, ciphertext, or NULL in Sealed): it is never scored from.
            # An item with nothing left to score is skipped; any other item has its target called again, in this
            # process, so a resumed run scores exactly what an uninterrupted one would have.
            if all(store.has_score(run_id, item["item_id"], m) for m in _metrics(cfg)):
                continue
            try:
                reply = cfg.target(item)
                out = {"output": reply.get("output"), "context": reply.get("context"), "context_ids": reply.get("context_ids"),
                       "tool_calls": reply.get("tool_calls"), "steps": reply.get("steps"),
                       "loop_detected": reply.get("loop_detected"), "error": None}
            except Exception as e:  # a failing target is a result for that item, not the end of the run
                out = {"output": None, "error": f"target_error:{type(e).__name__}"}
            state["target_calls"] += 1
            stored = {k: v for k, v in out.items() if k != "loop_detected"}
            stored["output"] = _protect(cfg, out.get("output"))
            stored["context"] = _protect_context(cfg, out.get("context"))
            stored["tool_calls"] = _tool_names_only(out.get("tool_calls")) if _store_content(cfg) else None
            if cfg.store_outputs:
                store.add_output(run_id, item["item_id"], stored)
            _score_item(store, run_id, cfg, item, out, state)
        if state["capped"]:
            status = "capped"
    except BaseException:
        store.update_run(run_id, status="failed")
        raise
    store.update_run(run_id, status=status)
    state["spend"] = float(store.get_run(run_id)["spend_usd"])
    scores = store.list_scores(run_id)
    return {"status": status, "spend_usd": round(state["spend"], 9), "spend_cap_usd": state["cap"],
            "scored": sum(1 for s in scores if not s["unscored"]), "unscored": sum(1 for s in scores if s["unscored"]),
            "calls": state["calls"], "target_calls": state["target_calls"],
            "unmetered_calls": state["unmetered"]}


# --------------------------------------------------------------------------- labelling (Task 16)

#: Judges that are not a model reading content: nothing for a person to label against.
NON_JUDGE_MODELS = ("reference_check", "tool_match", "retrieval_ids", "json_schema", "pii_scan", "dag_local", "probe_check")
QUEUE_FIELDS = ("pair_id", "item_id", "metric", "kind", "input", "output", "expected_output", "context", "rubric_id", "rubric_version")


def _readable(text) -> bool:
    return isinstance(text, str) and bool(text) and not text.startswith(("ccenc1:", "[SEALED", "[UNAVAILABLE"))


def review_queue(store, run_id: str, *, privacy_mode: str = "standard", labeller: str = "", seed: Optional[str] = None,
                 fraction: float = 0.1, min_pairs: int = 30, limit: int = 100) -> dict:
    """The cells a person should label, BLIND: each entry has the question, the answer under test, the reference and the
    context, and never the judge score, pass flag, reason, model or label. Which cells: Rust `review_sample` over the
    judged cells, every disagreement between a judged cell and the item reference check first, then a deterministic
    stratified share (seeded by the run id). Cells a labeller already labelled are left out of their queue. A Sealed
    workspace has no queue, and a cell whose answer was not stored in a readable form (content storage off, Encrypted)
    is skipped and counted."""
    from context_compiler.quality_ab import rust as qa_rust
    run = store.get_run(run_id)
    if run is None:
        raise KeyError(f"no run {run_id}")
    if privacy_mode == "sealed":
        return {"queue": [], "reason": "sealed", "skipped_no_content": 0}
    scores = store.list_scores(run_id)
    ref_pass = {s["item_id"]: s["pass"] for s in scores if s["metric"] == REFERENCE_CHECK and not s["unscored"]}
    done = {(l["item_id"], l["metric"]) for l in store.list_labels() if l["run_id"] == run_id and (not labeller or l["labeller"] == labeller)}
    judged = [s for s in scores if not s["unscored"] and s["judge_model"] not in NON_JUDGE_MODELS and (s["item_id"], s["metric"]) not in done]
    items = store.get_items(run_id)
    cells, skipped = {}, 0
    for s in judged:
        out = store.get_output(run_id, s["item_id"]) or {}
        if not _readable(out.get("output")):
            skipped += 1
            continue
        cells[f"{s['item_id']}|{s['metric']}"] = (s, out)
    pairs = [{"id": pid, "kind": s["metric"], "disagree": bool(s["item_id"] in ref_pass and s["pass"] is not None and ref_pass[s["item_id"]] != s["pass"])}
             for pid, (s, _out) in sorted(cells.items())]
    ids = qa_rust("review_sample", {"seed": seed or run_id, "fraction": fraction, "min_pairs": min_pairs, "pairs": pairs})["ids"][:limit]
    queue = []
    for pid in ids:
        s, out = cells[pid]
        item = items.get(s["item_id"], {})
        queue.append({"pair_id": pid, "item_id": s["item_id"], "metric": s["metric"], "kind": "binary", "input": _text(item.get("input", "")),
                      "output": out["output"], "expected_output": item.get("expected_output"), "context": out.get("context") or item.get("context") or [],
                      "rubric_id": s["rubric_id"], "rubric_version": s["rubric_version"]})
    res = {"queue": queue, "skipped_no_content": skipped}
    if not queue and skipped:
        res["reason"] = "no_stored_content"
    return res


class LabelError(ValueError):
    """A label the server refuses; the message is fixed text (never row content) and is safe to show."""


#: Metrics whose human labels are 1-5 (none yet: every judged metric is labelled pass / fail). The label kind comes from
#: here, on the server, never from a request.
ORDINAL_METRICS: tuple = ()


def label_kind(metric: str) -> str:
    return "ordinal" if metric in ORDINAL_METRICS else "binary"


def add_label(store, run_id: str, item_id: str, metric: str, human_label: int, labeller: str, kind: Optional[str] = None,
              reason: Optional[str] = None) -> dict:
    """Record a person label for one judged cell. The judge own label at this moment, the rubric id and version and the
    judge model are copied from the score row (calibration is per rubric version and judge model). The reply does not
    say what the judge said. KeyError for an unknown run or cell; ValueError for an empty labeller, a mechanical check,
    an unscored cell or a label outside the kind range."""
    store.add_label(build_label_row(store, run_id, item_id, metric, human_label, labeller, reason=reason))
    return {"ok": True}


def build_label_row(store, run_id: str, item_id: str, metric: str, human_label: int, labeller: str, reason: Optional[str] = None) -> dict:
    """The validated row `add_label` writes (the judge's own label, rubric and model copied from the score). Writes nothing."""
    kind = label_kind(metric)  # derived from the metric; an argument cannot choose the scale
    if not labeller or not labeller.strip():
        raise LabelError("a label needs a labeller")
    if store.get_run(run_id) is None:
        raise KeyError(f"no run {run_id}")
    row = next((s for s in store.list_scores(run_id) if s["item_id"] == item_id and s["metric"] == metric), None)
    if row is None:
        raise KeyError("no such judged cell")
    if row["judge_model"] in NON_JUDGE_MODELS:
        raise LabelError("a mechanical check is not labelled")
    if row["unscored"]:
        raise LabelError("an unscored cell has nothing to label")
    jl = rust("judge_label", {"kind": kind, "score": row["score"], "pass": row["pass"]})["label"]
    if jl is None:
        raise LabelError("this cell has no judge label of that kind")
    lo, hi = (0, 1) if kind == "binary" else (1, 5)
    if not isinstance(human_label, int) or isinstance(human_label, bool) or not lo <= human_label <= hi:
        raise LabelError(f"a {kind} label is {lo}..{hi}")
    return {"run_id": run_id, "item_id": item_id, "metric": metric, "rubric_id": row["rubric_id"],
            "rubric_version": row["rubric_version"], "judge_model": row["judge_model"], "kind": kind,
            "judge_label": jl, "human_label": human_label, "labeller": labeller.strip()[:80], "reason": reason}


# --------------------------------------------------------------------------- calibration (Task 15)

def calibration(store) -> dict:
    """Judge agreement with human labels per (metric, rubric version, judge model): raw agreement, Cohen's kappa
    (quadratic-weighted for 1-5), the label count and a status, all from Rust."""
    rows = [{k: l[k] for k in ("metric", "rubric_version", "judge_model", "kind")} | {"judge": l["judge_label"], "human": l["human_label"]}
            for l in store.list_labels()]
    return rust("calibration", {"rows": rows})


def judge_calibration_status(store, judge_model: str, metric: str, rubric_version: int) -> dict:
    """The calibration of one judge on one metric and rubric version; no labels is `too_few_labels`, never calibrated."""
    rows = [{k: l[k] for k in ("metric", "rubric_version", "judge_model", "kind")} | {"judge": l["judge_label"], "human": l["human_label"]}
            for l in store.list_labels()]
    return rust("judge_status", {"rows": rows, "metric": metric, "rubric_version": rubric_version, "judge_model": judge_model})


def uncalibrated_metrics(store, cfg: "EvalConfig") -> list:
    """The judged metrics of this run whose judge is not `judge_ok` for their rubric version: `[(metric, status dict)]`."""
    if cfg.judge is None:
        return []
    out = []
    for metric in _metrics(cfg):
        if metric == REFERENCE_CHECK or metric in RETRIEVAL_METRICS or metric in TOOL_METRICS or metric in LOCAL_METRICS:
            continue
        model, _prov, _rid, ver = _judge_id(cfg, metric)
        st = judge_calibration_status(store, model, metric, ver)
        if st["status"] != "judge_ok":
            out.append((metric, st))
    return out


# --------------------------------------------------------------------------- report

def score_rows(scores: Sequence[dict]) -> list:
    """Stored score rows as the content-free rows the Rust report takes."""
    return [{"item_id": s["item_id"], "metric": s["metric"], "value": s["score"], "code": s.get("unscored_code"),
             "pass": s.get("pass"), "judge_model": s.get("judge_model"), "rubric_id": s.get("rubric_id"),
             "rubric_version": s.get("rubric_version")} for s in scores]  # judge fields: the E6 gate refuses mixed judges


def _gate_payload(thresholds, fail_under, per_metric_fail_under, max_regression, min_pairs, seed) -> dict:
    payload: dict = {"thresholds": thresholds or {}, "seed": seed}
    if fail_under is not None:
        payload["fail_under"] = fail_under
    if per_metric_fail_under:
        payload["per_metric_fail_under"] = per_metric_fail_under
    if max_regression is not None:
        payload["max_regression"] = max_regression
    if min_pairs is not None:
        payload["min_pairs"] = min_pairs
    return payload


def build_report(run_rec: dict, rows: list, baseline: Optional[dict] = None, **gate_kw) -> dict:
    """The report for one run from its stored rows and an optional baseline {"run": {"dataset_hash"}, "scores": [...]}.
    Aggregates, comparison and gate are one Rust call (`report`); this only assembles the labelled result."""
    thresholds = gate_kw.get('thresholds')
    if thresholds is None:
        saved = (run_rec.get('target_config') or {}).get('application_evaluation', {})
        metrics = saved.get('effective_config', {}).get('evaluation', {}).get('metrics', {})
        thresholds = {metric: setting.get('threshold', .5) for metric, setting in metrics.items()}
    payload = {**_gate_payload(thresholds, gate_kw.get("fail_under"), gate_kw.get("per_metric_fail_under"),
                               gate_kw.get("max_regression"), gate_kw.get("min_pairs"), gate_kw.get("seed", DEFAULT_SEED)),
               "scores": rows, "dataset_hash": run_rec["dataset_hash"]}
    if baseline is not None:
        payload["base"], payload["base_hash"] = baseline["scores"], baseline["run"]["dataset_hash"]
    res = rust("report", payload)
    live = bool(run_rec["judge_model"]) and run_rec["spend_cap_usd"] > 0
    return {
        "namespace_id": run_rec.get("namespace_id", "ns_unassigned"),
        "run": {k: run_rec[k] for k in ("run_id", "dataset_name", "dataset_version", "dataset_hash", "target_label",
                                        "target_config", "git_sha", "judge_model", "judge_provider", "metrics", "status")},
        "labelling": ("judged by %s, rubric versions on every score" % run_rec["judge_model"]) if run_rec["judge_model"]
        else "reference checks only; no judge was used",
        "aggregates": res["aggregates"], "comparisons": res["comparisons"], "gate": res["gate"],
        "cost": {"spend_usd": run_rec["spend_usd"], "cap_usd": run_rec["spend_cap_usd"],
                 "charged_to": ("the eval budget line (CC_EVAL_RUN_CAP_USD / CC_EVAL_MONTH_CAP_USD); a judge reached through "
                                "the proxy is also in that workspace's budgets" if live else "no judge spend"),
                 "unmetered_calls": run_rec.get("unmetered_calls", 0)},
        "scores": rows}


def report(store, run_id: str, baseline: Optional[Any] = None, **gate_kw) -> dict:
    """Aggregates, optional paired comparison and the gate for a run, all computed in Rust. `baseline` is a run id
    (this store) or a previous report dict, so CI needs no database. Gate keywords: thresholds, fail_under,
    per_metric_fail_under, max_regression, min_pairs, seed."""
    run_rec = store.get_run(run_id)
    if run_rec is None:
        raise KeyError(f"no run {run_id}")
    base = None
    if isinstance(baseline, str):
        brun = store.get_run(baseline)
        if brun is None:
            raise KeyError(f"no baseline run {baseline}")
        base = {"run": brun, "scores": score_rows(store.list_scores(baseline))}
    elif baseline is not None:
        base = baseline
    return build_report(run_rec, score_rows(store.list_scores(run_id)), base, **gate_kw)
