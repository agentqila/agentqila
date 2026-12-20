"""Metric parity against another tool's judge (Confident AI parity, slice 3): the offline replay and the live run.

All statistics are Rust's (`eval_op("parity")`); the AQ score of a recorded judge reply is Rust's too
(`eval_op("parse_rubric")`): this module reads a recorded JSONL file and shapes the call. An offline run is ALWAYS
`unmeasured`: whatever a fixture says about itself, only a live run (Task 6) with at least 30 items per metric can
measure a metric, and that decision is taken in Rust.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import sys
import time
from pathlib import Path

from context_compiler import eval_datasets as ed
from context_compiler import eval_interop as ei
from context_compiler import eval_judge as ej
from context_compiler.eval_datasets import rust

MAX_FILE_BYTES = 64 << 20
MAX_ROWS = 100_000


def load_recorded(path) -> list:
    """Rows of a recorded bundle (JSONL). A line holding only a `run` object is a header and is skipped."""
    return _load(path)[0]


def _load(path) -> tuple:
    """(rows, header). The header is the `run` object of a header line; it only ever labels the file (`synthetic`), it
    can never change a status."""
    p = Path(path)
    try:
        if p.stat().st_size > MAX_FILE_BYTES:
            raise ValueError(f"input_too_large: {p.name} is larger than {MAX_FILE_BYTES} bytes")
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        raise ValueError(f"unreadable_file: {p.name} is not a readable recorded parity file") from None
    except UnicodeDecodeError:
        raise ValueError(f"invalid_json: {p.name} is not UTF-8") from None
    rows, header = [], {}
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except (json.JSONDecodeError, RecursionError):
            raise ValueError(f"invalid_json: {p.name} line {n} is not valid JSON") from None
        if not isinstance(r, dict):
            raise ValueError(f"invalid_rows: {p.name} line {n} is not an object")
        if "run" in r and "item_id" not in r:
            if isinstance(r["run"], dict) and not header:
                header = r["run"]
            continue
        rows.append(r)
        if len(rows) > MAX_ROWS:
            raise ValueError(f"too_many_rows: more than {MAX_ROWS} rows")
    return rows, header


def aq_score(raw) -> float | None:
    """The AQ score of one recorded judge reply, parsed by Rust; None when the reply is unscored."""
    if not isinstance(raw, str):
        return None
    res = rust("parse_rubric", {"raw": raw})
    return res["value"] if res.get("scored") else None


RECEIPT_FIELDS = ("judge_model", "configured_model", "receipt_id", "receipt_at", "receipt_local_epoch")


def to_parity_rows(rows: list, *, receipts: bool = False) -> list:
    """Rows for Rust. The receipts (judge identity and call receipt) are passed on only when the caller is replaying a
    recorded LIVE run; every other path drops them, so an offline fixture cannot look live."""
    out = []
    for r in rows:
        row = {"item_id": r.get("item_id"), "metric": r.get("metric"),
               "deepeval_score": r.get("deepeval_score", r.get("deepeval_value")), "deepeval_threshold": r.get("deepeval_threshold"),
               "aq_score": aq_score(r.get("aq_raw_judge_output")), "aq_threshold": r.get("aq_threshold")}
        if r.get("deepeval_pass") is not None:
            row["deepeval_pass"] = r["deepeval_pass"]
        if receipts:
            row.update({k: r.get(k) for k in RECEIPT_FIELDS})
        out.append(row)
    return out


def record_hash(rows: list, header: dict | None = None) -> str:
    """SHA-256 over a canonical serialisation of the header (without its own `record_sha256`) and the rows of a run record,
    so a changed `aborted`, `mode`, time window or judge field breaks it as well as a changed row. It catches an accidental
    or casual edit; it is not a signature, and anyone who can rewrite the file can also rewrite the hash."""
    head = {k: v for k, v in (header or {}).items() if k != "record_sha256"}
    body = "\n".join([json.dumps(head, sort_keys=True), *(json.dumps(r, sort_keys=True) for r in rows)])
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def write_record(path, header: dict, rows: list) -> Path:
    """Write a run record (JSONL: a `run` header holding `record_sha256`, then the rows), owner-only on POSIX. Replaces a
    file at `path`; `run_live` creates its file exclusively before it spends anything."""
    head = {k: v for k, v in header.items() if k != "record_sha256"}
    head["record_sha256"] = record_hash(rows, head)
    p = Path(path)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(json.dumps(x, sort_keys=True) for x in [{"run": head}, *rows]) + "\n")
    return p


def replay_live_record(path) -> dict:
    """Statistics of a recorded LIVE run (`run_live`'s record), recomputed from the raw judge outputs with no call at all.
    Its status comes from the receipts the record carries, decided in Rust: a header that only says `live` gives
    `no_receipts`, a run that stopped early (`aborted`) is `run_incomplete`, and a record whose rows no longer match its
    `record_sha256` (or has none) is `record_modified`. Failed-call rows (they carry `error`) are counted, not scored. The
    status is only as good as the record: the hash and the time/model checks catch edits and accidents, not forgery; a
    reviewer who needs more checks the receipt ids against the provider's own logs."""
    rows, header = _load(path)
    failed = [r for r in rows if r.get("error")]
    scored = [r for r in rows if not r.get("error")]
    payload = {"rows": to_parity_rows(scored, receipts=True), "live": header.get("mode") == "live",
               "incomplete": bool(header.get("aborted")),
               "record_modified": header.get("record_sha256") != record_hash(rows, header)}
    st, en = header.get("started_epoch"), header.get("ended_epoch")
    if all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (st, en)):
        payload["window"] = {"start": st, "end": en}
    res = rust("parity", payload)
    res["synthetic"] = header.get("synthetic") is True
    res["failed_calls"] = len(failed)
    return res


def run_offline(bundle_path) -> dict:
    """Parity of a recorded bundle, recomputed from the raw judge outputs. Never `measured`."""
    rows, header = _load(bundle_path)
    res = rust("parity", {"rows": to_parity_rows(rows), "live": False})
    # an offline run never claims anything, whatever the file says about itself
    res["no_claim"] = True
    res["synthetic"] = header.get("synthetic") is True
    return res



# --------------------------------------------------------------------------- live mode

MAX_LIVE_CALLS = 20_000
_NO_JUDGE_RUBRIC = "no_rubric"
_CI_VARS = ("CI", "GITHUB_ACTIONS", "TF_BUILD", "GITLAB_CI", "BUILDKITE", "JENKINS_URL")


def live_refusal():
    """Why a live parity run must not start in this process, or None: it never runs under CI or a test runner."""
    ci = any(os.environ.get(v, "").strip().lower() not in ("", "0", "false") for v in _CI_VARS)
    if ci or os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        return "live_refused: live parity makes paid provider calls and never runs in CI or under a test runner; run it by hand"
    return None


def check_prices(price_in, price_out) -> None:
    """Both prices must be finite numbers above zero (not bool): the cost ceiling is held with them."""
    for p in (price_in, price_out):
        if isinstance(p, bool) or not isinstance(p, (int, float)) or not math.isfinite(p) or p <= 0:
            raise ValueError("invalid_price: --judge-price-in and --judge-price-out must both be finite numbers above zero (the cost ceiling is held with them)")


def _check_ceiling(v) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
        raise ValueError("invalid_ceiling: --max-cost-usd must be a positive, finite number of US dollars")
    return float(v)


def _rubric_for(metric: str):
    """The AQ rubric of an imported metric id (`toxicity:inverted` and `answer_relevancy#2` use their base id), or None."""
    base = metric.split(":", 1)[0].split("#", 1)[0]
    if metric.startswith("g_eval"):
        return None
    try:
        return ej.load_rubric(base)
    except (ValueError, OSError, KeyError):
        return None


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def plan_live(dataset_path, deepeval_run_path) -> tuple:
    """(calls, skipped, dataset, run): the judge calls a live run would make, with the DeepEval score each is paired with,
    and the counts of rows left out and why. Reads two files; calls nothing."""
    ds = ed.load(dataset_path)
    items = {i["item_id"]: i for i in ds.items}
    run = ei.load_deepeval_run(deepeval_run_path)
    skipped = {"not_in_dataset": 0, "no_output": 0, _NO_JUDGE_RUBRIC: 0, "deepeval_unscored": 0}
    calls = []
    for sc in run["scores"]:
        if sc["value"] is None:
            skipped["deepeval_unscored"] += 1
            continue
        rubric = _rubric_for(sc["metric"])
        if rubric is None:
            skipped[_NO_JUDGE_RUBRIC] += 1
            continue
        item = items.get(sc["item_id"])
        if item is None:
            skipped["not_in_dataset"] += 1
            continue
        out = (item.get("metadata") or {}).get("actual_output")
        if not isinstance(out, str) or not out.strip() or (rubric.requires_expected and not item.get("expected_output")):
            skipped["no_output"] += 1
            continue
        calls.append({"score": sc, "rubric": rubric, "item": item, "output": out})
    if len(calls) > MAX_LIVE_CALLS:
        raise ValueError(f"too_many_rows: a live parity run makes at most {MAX_LIVE_CALLS} judge calls")
    return calls, skipped, ds, run


def run_live(dataset_path, deepeval_run_path, *, judge, out_bundle, max_cost_usd, aq_threshold: float = 0.5) -> dict:
    """Judge the dataset's items with AgentQila's rubric and set the scores beside a DeepEval run the OWNER produced
    (`eval_interop.load_deepeval_run`; DeepEval's judge is never called from here). Writes a run record (`out_bundle`, JSONL:
    a header with a hash, then one row per judge call with both raw outputs, the configured and the provider-reported
    judge model, the provider's call receipt and a local time; a failed call is a row with an `error` code) and returns
    the Rust parity of that record, re-derived by reading it back.

    Refusals, all before any call: under CI or a test runner (`live_refused`; the only override is an injected
    `transport` on the judge, which is test-only and skips `eval_net`, so a real `HttpJudge` always refuses there);
    a missing/invalid ceiling (`invalid_ceiling`); prices that are not both finite and above zero, or an estimate that is
    not finite and above zero (`invalid_price`); an existing record file (`record_exists`); an estimate above the ceiling
    (`cost_estimate_exceeds_ceiling`). During the run the next call is not made when the spend so far plus its estimate
    would pass the ceiling; the run then stops (`aborted: cost_ceiling`) and is recorded as incomplete (never measured).
    Spend is the call's reported cost, but never less than zero and, when the provider's usage is unusable (negative,
    NaN), the call's estimate. A call can still cost more than its estimate (the input bound is an estimate), by at most
    the one call in flight. The judge is any object with `score()`, `estimate_cost()`, `priced`, `name` and `_price`."""
    if getattr(judge, "_transport", None) is None:
        refused = live_refusal()
        if refused:
            raise ValueError(refused)
    ceiling = _check_ceiling(max_cost_usd)
    price = getattr(judge, "_price", None)
    if not isinstance(price, tuple) or len(price) != 2:
        raise ValueError("invalid_price: the judge carries no token prices, so its spend cannot be held to the ceiling")
    check_prices(*price)
    if not getattr(judge, "priced", False) or not hasattr(judge, "estimate_cost"):
        raise ValueError("unpriced_judge: the judge cannot estimate its cost")
    if not 0.0 <= aq_threshold <= 1.0:
        raise ValueError("invalid_score: aq_threshold must be in [0, 1]")
    out_path = Path(out_bundle)
    if out_path.exists():
        raise ValueError(f"record_exists: {out_path.name} already exists; a run record is never overwritten")
    calls, skipped, ds, run = plan_live(dataset_path, deepeval_run_path)
    if not calls:
        raise ValueError("no_judgeable_rows: no DeepEval score pairs with a dataset item that has a recorded output and an AQ rubric")
    for c in calls:
        c["prompt"] = c["rubric"].render(input=c["item"]["input"], output=c["output"], expected=c["item"].get("expected_output") or "",
                                         context=c["item"].get("context") or [])
        e = judge.estimate_cost(len(c["prompt"]))
        if isinstance(e, bool) or not isinstance(e, (int, float)) or not math.isfinite(e) or e <= 0:
            raise ValueError("invalid_price: the judge's cost estimate is not a finite number above zero")
        c["estimate"] = float(e)
    estimate = sum(c["estimate"] for c in calls)
    if estimate > ceiling:
        raise ValueError(f"cost_estimate_exceeds_ceiling: estimated ${estimate:.4f} for {len(calls)} calls is above the ceiling of ${ceiling:.4f}; nothing was called")
    try:
        os.close(os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))  # claim the file before spending anything
    except FileExistsError:
        raise ValueError(f"record_exists: {out_path.name} already exists; a run record is never overwritten") from None
    configured = getattr(judge, "name", "")
    rows, spent, failed, aborted, made = [], 0.0, 0, None, 0
    started = time.time()
    try:
        for c in calls:
            if spent + c["estimate"] > ceiling:
                aborted = "cost_ceiling"
                break
            sc = c["score"]
            reply = judge.score(c["rubric"], input=c["item"]["input"], output=c["output"],
                                expected=c["item"].get("expected_output") or "", context=c["item"].get("context") or [])
            made += 1
            cost = float(reply.cost_usd) if isinstance(reply.cost_usd, (int, float)) and not isinstance(reply.cost_usd, bool) and math.isfinite(reply.cost_usd) and reply.cost_usd > 0 else c["estimate"]
            if reply.error:
                failed += 1
                rows.append({"item_id": sc["item_id"], "metric": sc["metric"], "deepeval_value": sc["value"], "deepeval_pass": sc["pass"],
                             "error": str(reply.error), "cost_usd": 0.0})
                continue
            spent += cost
            rows.append({"item_id": sc["item_id"], "metric": sc["metric"], "deepeval_value": sc["value"], "deepeval_pass": sc["pass"],
                         "deepeval_threshold": None, "aq_raw_judge_output": reply.raw, "aq_threshold": aq_threshold,
                         "configured_model": configured, "judge_model": reply.response_model, "receipt_id": reply.response_id,
                         "receipt_at": reply.response_at, "receipt_at_local": _now(), "receipt_local_epoch": time.time(), "cost_usd": cost})
    except BaseException:
        aborted = "error"
        raise
    finally:
        header = {"mode": "live", "synthetic": False, "judge_configured": configured, "dataset": ds.name, "set_hash": ds.set_hash,
                  "deepeval_run": run["run"].get("run_id") or "", "max_cost_usd": ceiling, "estimated_cost_usd": estimate,
                  "spent_usd": spent, "calls": made, "failed_calls": failed, "skipped": skipped, "aborted": aborted,
                  "started_epoch": started, "ended_epoch": time.time(), "written_at": _now(),
                  "receipt_note": "receipt_at is the provider's own timestamp when it reports one, else empty; receipt_at_local is this machine's clock"}
        write_record(out_path, header, rows)
    res = replay_live_record(out_path)
    res.update({"aborted": aborted, "skipped": skipped, "calls": made, "spent_usd": spent, "estimated_cost_usd": estimate})
    return res
