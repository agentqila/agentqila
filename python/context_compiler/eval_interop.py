"""Import of other tools' run files as gate and compare input (Confident AI parity, slice 1).

Metric-name mapping, null-score handling and the dataset hash are decided in Rust (`cc-observe` `eval::interop`, reached
through `eval_op("deepeval_run")`); this module reads the file and shapes the answer as a report file the gate takes.
Judge reasons are dropped here: a report row carries ids, metric names, numbers and codes only.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from context_compiler.eval_datasets import rust

PREFIX = "deepeval:"
MAX_FILE_BYTES = 32 << 20


def load_deepeval_run(path) -> dict:
    """A DeepEval test run file as a report (`run` block + content-free `scores`), plus `unmapped` metric names (with
    `unmapped_reasons`) and the count of conversational cases that were not imported. Every failure is a ValueError
    whose message starts with a named code (input_too_large, invalid_json, unreadable_file, or Rust's own)."""
    p = Path(path)
    try:
        if p.stat().st_size > MAX_FILE_BYTES:
            raise ValueError(f"input_too_large: {p.name} is larger than {MAX_FILE_BYTES} bytes")
        raw = json.loads(p.read_text(encoding="utf-8"))
    except OSError:
        raise ValueError(f"unreadable_file: {p.name} is not a readable DeepEval test run file") from None
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        raise ValueError(f"invalid_json: {p.name} is not valid JSON") from None
    return _report_of(raw)


def _report_of(raw) -> dict:
    res = rust("deepeval_run", raw)
    scores = [{"item_id": r["item_id"], "metric": r["metric"], "value": r["value"], "code": r["code"], "pass": r["pass"], "inverted": bool(r.get("inverted")),
               "judge_model": r["judge"] or res["run"]["judge_model"], "rubric_id": "", "rubric_version": 0}
              for r in res["rows"]]
    return {"run": res["run"], "scores": scores, "unmapped": res["unmapped"], "unmapped_reasons": res["unmapped_reasons"],
            "skipped_conversational": res["skipped_conversational"]}


def summarise_deepeval_run(raw) -> dict:
    """What an uploaded DeepEval run holds, content-free: the run block, the case count, per metric the scored and unscored counts
    and the mean, the unmapped names with their reason codes. Computed in Rust; judge reasons never leave the import."""
    return rust("deepeval_summary", rust("deepeval_run", raw))


def printable(name: str, n: int = 40) -> str:
    """User text made safe for one console line."""
    return re.sub(r"[\x00-\x1f\x7f]", " ", str(name))[:n]


def load_report_spec(spec: str) -> dict:
    """A report file, or `deepeval:<path>` for a DeepEval test run."""
    if spec.startswith(PREFIX):
        return load_deepeval_run(spec[len(PREFIX):])
    from context_compiler import eval_report as rpt
    return rpt.load_report(spec)


def is_deepeval_spec(spec: str) -> bool:
    return isinstance(spec, str) and spec.startswith(PREFIX)


def export_traces(connection, store=None, workspace: str = "default", *, fmt: str, tier: str = "metadata", hours: int = 168, n: int = 50,
                  path, gate: dict = None, actor: str = "export", clients=None, agent: str = "", failed_only: bool = False,
                  hierarchy=None, client_limits=None) -> Path:
    """Sample recent gateway runs (the trace-dataset sampler) and write them as DeepEval or Confident AI test cases.

    Metadata tier: rows are structure-only skeletons (tool sequence, outcome; the input carries no text) with a stable `name`
    per run, so a re-upload de-duplicates. Content tier: the user's request, scrubbed, only when `gate` (the server's own answer
    from the judging switch, never the caller's) says content, and only for a client whose profile keeps content
    (`client_limits[client]["store_content"]`; none means none). Without that gate the content tier is refused with `content_off`
    before the database is touched. Nothing is stored: no dataset, no review drafts. `store` is accepted and unused."""
    from context_compiler import eval_datasets as ed
    from context_compiler import eval_trace_datasets as td
    if fmt not in ed.EXPORT_FORMATS:
        raise td.TraceDatasetError("format_invalid")
    if tier not in td.TIERS:
        raise td.TraceDatasetError("tier_invalid")
    if tier == "content" and not (gate or {}).get("content_tier"):
        raise td.TraceDatasetError("content_off", 403, list((gate or {}).get("reasons") or []) or
                                   ["the content tier needs the evaluation judging switch on content, and the client profile to store content"])
    n = max(1, min(int(n), td.MAX_N))
    hours = max(1, min(int(hours), td.MAX_HOURS))
    _, _, items, _, _ = td.draft_items(connection, workspace, tier=tier, actor=actor, hours=hours, n=n, clients=clients, agent=agent,
                                       failed_only=failed_only, hierarchy=hierarchy, client_limits=client_limits)
    if not items:
        raise td.TraceDatasetError("no_runs", 404)
    return ed.export(ed.from_items("export-traces", items, source="production traces (export)"), fmt, path)
