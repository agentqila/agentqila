"""Regression gate and baseline pinning for CI (evaluation v2, phase E6).

    agentqila eval baseline pin|show|clear    pin an eval run as THE baseline of a dataset + target name
    agentqila eval gate                       candidate vs baseline: per-metric verdicts, overall verdict, exit code

Every statistic, verdict, policy rule and exit code is decided in Rust (`cc-observe` `eval::gate`, reached through
`eval_op("gate")` and `eval_op("gate_policy")`); this module loads files and stores, calls it, and formats the answer
(console table, JSON, JUnit XML, GitHub markdown). Output carries ids, metric names, numbers and codes only: never a
prompt, an output, a judge reason, a key or a DSN.

Exit codes of `eval gate`: 0 pass, 1 regressed (or under a floor), 2 invalid input or not comparable, 3 a run was capped
(partial results, no pass or fail claimed), 4 a required metric had too few items. 2 outranks 3 outranks 1 outranks 4.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from context_compiler import eval_report as rpt
from context_compiler import eval_runner as er
from context_compiler.eval_datasets import rust

EXIT_PASS, EXIT_REGRESSED, EXIT_INVALID, EXIT_CAPPED, EXIT_NOT_ENOUGH = 0, 1, 2, 3, 4
DEFAULT_TARGET = "default"
VERDICTS = ("improved", "unchanged", "regressed", "not_enough_data", "not_comparable")
MARK = {"improved": "[+]", "unchanged": "[=]", "regressed": "[-]", "not_enough_data": "[~]", "not_comparable": "[?]"}
OVERALL_TEXT = {"pass": "PASS", "regressed": "REGRESSED", "not_comparable": "NOT COMPARABLE", "not_enough_data": "NOT ENOUGH DATA",
                "capped": "CAPPED (partial results)"}
MAX_PIN_FILE_BYTES = 32 << 20


class GateInputError(ValueError):
    """Bad input to the gate (exit 2). The message is ids, names and codes only."""


# --------------------------------------------------------------------------- policy

def policy_from_obj(obj: Optional[dict]) -> dict:
    """The policy as Rust validated it (defaults filled in). Unknown keys are refused there."""
    try:
        return rust("gate_policy", {"policy": obj})
    except ValueError as e:
        raise GateInputError(str(e)) from None


def load_policy(path: Optional[str]) -> dict:
    """A policy file (JSON, or YAML when PyYAML is installed) validated by Rust. No file: the defaults."""
    if not path:
        return policy_from_obj(None)
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        raise GateInputError(f"policy file {p.name} is not readable") from None
    try:
        if p.suffix.lower() in (".yml", ".yaml"):
            import yaml
            obj = yaml.safe_load(text)
        else:
            obj = json.loads(text)
    except ImportError:
        raise GateInputError("a YAML policy needs PyYAML; use a .json policy or install pyyaml") from None
    except ValueError as e:
        raise GateInputError(f"policy file {p.name} is not valid ({type(e).__name__})") from None
    except Exception as e:  # yaml.YAMLError
        raise GateInputError(f"policy file {p.name} is not valid ({type(e).__name__})") from None
    if obj is None:
        obj = {}
    return policy_from_obj(obj)


# --------------------------------------------------------------------------- sides (a run, as the gate sees it)

_RUN_KEYS = ("run_id", "dataset_name", "dataset_version", "dataset_hash", "target_label", "git_sha", "judge_model", "status")


def _run_info(rec: dict) -> dict:
    out = {k: rec.get(k, "") for k in _RUN_KEYS}
    # the registry prompt the run's target used (Task 9): "<prompt_id> v<N> (<label>)", "" without one
    out["prompt_version"] = rec.get("prompt_version") or er.prompt_version_text(rec)
    return out


def side_from_report(rep: dict) -> dict:
    """A side from a `--report-json` file: its run block and content-free score rows. Rows of an older file with no judge
    fields are given the run's judge, so one old and one new file still compare like for like. A `deepeval:<path>` string
    is a DeepEval test run, normalised in Rust first."""
    if isinstance(rep, str):
        from context_compiler import eval_interop as ei
        rep = ei.load_report_spec(rep)
    run = _run_info(rep["run"])
    rows = []
    for r in rep["scores"]:
        r = dict(r)
        if "judge_model" not in r:
            r["judge_model"], r["rubric_id"], r["rubric_version"] = run["judge_model"], "", 0
        rows.append(r)
    return {"run": run, "scores": rows}


def side_from_store(store, run_id: str) -> dict:
    rec = store.get_run(run_id)
    if rec is None:
        raise GateInputError(f"no run {run_id} in this workspace")
    return {"run": _run_info(rec), "scores": er.score_rows(store.list_scores(run_id))}


def _clip(text: str, n: int = 80) -> str:
    return re.sub(r"[\x00-\x1f|`<>]", " ", str(text))[:n]


# --------------------------------------------------------------------------- the gate

def evaluate(base: dict, cand: dict, policy: Optional[dict] = None, seed: Optional[int] = None) -> dict:
    """Gate `cand` against `base` (sides). Returns Rust's per-metric verdicts and overall verdict, with the two runs' info
    and the final exit code (a capped run turns a non-2 answer into 3)."""
    for label, s in (("baseline", base), ("candidate", cand)):
        st = s["run"].get("status")
        if st not in ("complete", "capped"):
            raise GateInputError(f"the {label} run {s['run'].get('run_id', '')} has status '{st}'; only complete runs are gated")
    payload: dict = {"base": base["scores"], "cand": cand["scores"], "base_hash": base["run"]["dataset_hash"],
                     "cand_hash": cand["run"]["dataset_hash"], "policy": policy or None}
    if seed is not None:
        payload["seed"] = int(seed)
    try:
        res = rust("gate", payload)
    except ValueError as e:
        raise GateInputError(str(e)) from None
    res["baseline"], res["candidate"] = base["run"], cand["run"]
    capped = "capped" in (base["run"].get("status"), cand["run"].get("status"))
    res["rust_verdict"] = res["verdict"]
    if capped and res["exit_code"] != EXIT_INVALID:
        res["exit_code"], res["verdict"] = EXIT_CAPPED, "capped"
        res["reasons"].insert(0, {"metric": "*", "code": "run_capped", "blocking": True,
                                  "message": "a run was stopped by its budget before it finished; no pass or fail is claimed"})
    return res


# --------------------------------------------------------------------------- baseline pins

def _pin_key(dataset: str, target: str) -> str:
    return f"{dataset}\x1f{target}"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_pin_args(dataset: str, target: str) -> None:
    for what, v in (("dataset", dataset), ("target", target)):
        if not v or len(v) > 200 or re.search(r"[\x00-\x1f]", v):
            raise GateInputError(f"{what} must be a short name")


def _pg(store) -> bool:
    return hasattr(store, "connection")


def get_pin(store, dataset: str, target: str = DEFAULT_TARGET) -> Optional[dict]:
    _check_pin_args(dataset, target)
    if _pg(store):
        with store.connection() as c:
            r = c.execute("SELECT run_id, dataset_hash, pinned_by, pinned_at FROM cc_eval_baselines "
                          "WHERE workspace_id=%s AND dataset_name=%s AND target=%s", (store.workspace_id, dataset, target)).fetchone()
        if r is None:
            return None
        pin = {"run_id": r[0], "dataset_hash": r[1], "pinned_by": r[2], "pinned_at": r[3].isoformat() if hasattr(r[3], "isoformat") else r[3]}
    else:
        pin = getattr(store, "baselines", {}).get(_pin_key(dataset, target))
        pin = dict(pin) if pin else None
    if pin is None:
        return None
    rec = store.get_run(pin["run_id"])  # a run that is no longer visible (namespace, retention) is no baseline here
    if rec is None:
        return None
    return {**pin, "dataset": dataset, "target": target, "target_label": rec.get("target_label", ""), "status": rec.get("status", ""),
            "dataset_version": rec.get("dataset_version", ""), "git_sha": rec.get("git_sha", "")}


def pin_run(store, dataset: str, run_id: str, target: str = DEFAULT_TARGET, actor: str = "") -> dict:
    """Pin `run_id` as the baseline of (dataset, target). The run must be complete and be a run of that dataset."""
    _check_pin_args(dataset, target)
    rec = store.get_run(run_id)
    if rec is None:
        raise KeyError(run_id)
    if rec["dataset_name"] != dataset:
        raise GateInputError(f"run {run_id} is a run of dataset '{_clip(rec['dataset_name'])}', not '{_clip(dataset)}'")
    if rec["status"] != "complete":
        raise GateInputError(f"run {run_id} has status '{rec['status']}'; only a complete run can be a baseline")
    if _pg(store):
        with store.connection() as c:
            c.execute("INSERT INTO cc_eval_baselines (workspace_id, dataset_name, target, run_id, dataset_hash, pinned_by) "
                      "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (workspace_id, dataset_name, target) DO UPDATE SET "
                      "run_id=EXCLUDED.run_id, dataset_hash=EXCLUDED.dataset_hash, pinned_by=EXCLUDED.pinned_by, pinned_at=NOW()",
                      (store.workspace_id, dataset, target, run_id, rec["dataset_hash"], actor[:200]))
    else:
        if not hasattr(store, "baselines"):
            store.baselines = {}
        store.baselines[_pin_key(dataset, target)] = {"run_id": run_id, "dataset_hash": rec["dataset_hash"], "pinned_by": actor[:200], "pinned_at": _now()}
    return get_pin(store, dataset, target)


def clear_pin(store, dataset: str, target: str = DEFAULT_TARGET) -> bool:
    _check_pin_args(dataset, target)
    if _pg(store):
        with store.connection() as c:
            return c.execute("DELETE FROM cc_eval_baselines WHERE workspace_id=%s AND dataset_name=%s AND target=%s",
                             (store.workspace_id, dataset, target)).rowcount > 0
    return getattr(store, "baselines", {}).pop(_pin_key(dataset, target), None) is not None


# A pin file (committed to the repository, so CI needs no database): the pinned run's content-free report per key.
def _read_pins(path: str) -> dict:
    p = Path(path)
    if not p.exists():
        return {"version": 1, "baselines": {}}
    try:
        if p.stat().st_size > MAX_PIN_FILE_BYTES:
            raise GateInputError(f"pin file {p.name} is too large")
        d = json.loads(p.read_text(encoding="utf-8"))
    except OSError:
        raise GateInputError(f"pin file {p.name} is not readable") from None
    except ValueError:
        raise GateInputError(f"pin file {p.name} is not valid JSON") from None
    if not (isinstance(d, dict) and isinstance(d.get("baselines"), dict)):
        raise GateInputError(f"pin file {p.name} is not an eval baseline file")
    return d


def pin_file_set(path: str, dataset: str, report: dict, target: str = DEFAULT_TARGET, actor: str = "") -> dict:
    _check_pin_args(dataset, target)
    run = report["run"]
    if run.get("dataset_name") != dataset:
        raise GateInputError(f"the report is a run of dataset '{_clip(run.get('dataset_name', ''))}', not '{_clip(dataset)}'")
    if run.get("status") != "complete":
        raise GateInputError(f"the report's run has status '{run.get('status')}'; only a complete run can be a baseline")
    d = _read_pins(path)
    entry = {"run": _run_info(run), "scores": side_from_report(report)["scores"], "pinned_by": actor[:200], "pinned_at": _now()}
    d["baselines"][_pin_key(dataset, target).replace("\x1f", "|")] = entry
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(d, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    return pin_file_get(path, dataset, target)


def pin_file_get(path: str, dataset: str, target: str = DEFAULT_TARGET) -> Optional[dict]:
    _check_pin_args(dataset, target)
    e = _read_pins(path)["baselines"].get(_pin_key(dataset, target).replace("\x1f", "|"))
    if not e:
        return None
    return {"dataset": dataset, "target": target, "run_id": e["run"]["run_id"], "target_label": e["run"].get("target_label", ""),
            "dataset_hash": e["run"]["dataset_hash"], "dataset_version": e["run"].get("dataset_version", ""), "status": e["run"].get("status", ""),
            "git_sha": e["run"].get("git_sha", ""), "pinned_by": e.get("pinned_by", ""), "pinned_at": e.get("pinned_at", ""), "scores": e["scores"]}


def pin_file_clear(path: str, dataset: str, target: str = DEFAULT_TARGET) -> bool:
    d = _read_pins(path)
    gone = d["baselines"].pop(_pin_key(dataset, target).replace("\x1f", "|"), None) is not None
    if gone:
        Path(path).write_text(json.dumps(d, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    return gone


# --------------------------------------------------------------------------- formats

def _num(x: Any, signed: bool = False) -> str:
    return "-" if x is None else (f"{x:+.3f}" if signed else f"{x:.3f}")


def _ci(m: dict) -> str:
    return "-" if m.get("ci_low") is None else f"[{m['ci_low']:+.3f}, {m['ci_high']:+.3f}]"


def _blocks(m: dict) -> bool:
    """A metric whose regressed items are listed in the markdown and JUnit reports: it regressed, or it is under its floor."""
    return m.get("verdict") == "regressed" or m.get("floor_ok") is False


def console_lines(res: dict) -> list:
    b, c = res["baseline"], res["candidate"]
    out = [f"gate {OVERALL_TEXT.get(res['verdict'], res['verdict'])} (exit {res['exit_code']})",
           f"  baseline {b['run_id']} ({b.get('target_label') or '-'})   candidate {c['run_id']} ({c.get('target_label') or '-'})   "
           f"dataset {c.get('dataset_name', '')} {c.get('dataset_version', '')}"]
    rows = [("metric", "verdict", "base", "cand", "delta", "95% interval", "pairs")]
    for m in res["metrics"]:
        rows.append((rpt.label(m["metric"]), f"{MARK.get(m['verdict'], '')} {m['verdict']}", _num(m.get("base_mean")), _num(m.get("cand_mean")),
                     _num(m.get("delta"), True), _ci(m), str(m.get("paired_n", 0))))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        out.append("  " + "  ".join(v.ljust(widths[i]) for i, v in enumerate(r)).rstrip())
    for g in res["reasons"]:
        out.append(f"  {'FAIL' if g['blocking'] else 'note'} {g['code']}: {g['message']}")
    for m in res["metrics"]:
        if m.get("regressed_items"):
            shown = ", ".join(f"{i['item_id']} ({i['reason']})" for i in m["regressed_items"][:10])
            more = m["regressed_items_total"] - min(10, len(m["regressed_items"]))
            out.append(f"  regressed items {m['metric']} ({m['regressed_items_total']}): {shown}" + (f" and {more} more" if more > 0 else ""))
    meth = res["method"]
    out.append(f"  method: {meth['test']}; {meth['interval']}; {meth['correction']}; seed {meth['seed']}")
    return out


def markdown(res: dict, max_items: int = 20) -> str:
    """A GitHub-flavoured summary for a pull-request comment. Ids, metric names, numbers and codes only."""
    b, c, p = res["baseline"], res["candidate"], res["policy"]
    v = res["verdict"]
    lines = [f"### Eval gate: {OVERALL_TEXT.get(v, v)} (exit {res['exit_code']})", "",
             f"Dataset `{_clip(c.get('dataset_name', ''))}` {_clip(c.get('dataset_version', ''))}. "
             f"Baseline `{_clip(b['run_id'])}` ({_clip(b.get('target_label') or '-')}), candidate `{_clip(c['run_id'])}` ({_clip(c.get('target_label') or '-')}).", "",
             *([f"Prompt: baseline `{_clip(b.get('prompt_version') or '-')}`, candidate `{_clip(c.get('prompt_version') or '-')}`.", ""]
               if b.get("prompt_version") or c.get("prompt_version") else []),
             "| Metric | Verdict | Baseline | Candidate | Delta | 95% interval | Pairs |", "|---|---|---|---|---|---|---|"]
    for m in res["metrics"]:
        lines.append(f"| {_clip(rpt.label(m['metric']))} | {MARK.get(m['verdict'], '')} {m['verdict'].replace('_', ' ')} | {_num(m.get('base_mean'))} | "
                     f"{_num(m.get('cand_mean'))} | {_num(m.get('delta'), True)} | {_ci(m)} | {m.get('paired_n', 0)} |")
    blocking = [g for g in res["reasons"] if g["blocking"]]
    if blocking:
        lines += ["", "**Why the gate failed**", ""]
        lines += [f"- `{_clip(g['code'])}`: {_clip(g['message'], 300)}" for g in blocking]
    noise = 0
    for m in res["metrics"]:
        items = m.get("regressed_items") or []
        if items and not _blocks(m):
            noise += m["regressed_items_total"]  # a few items moved inside the noise of a metric that did not regress: counted, not listed
            continue
        if items:
            lines += ["", f"<details><summary>Regressed items for {_clip(m['metric'])}: {m['regressed_items_total']}</summary>", ""]
            lines += [f"- `{_clip(i['item_id'])}` {i['reason'].replace('_', ' ')} (delta {i['delta']:+.3f})" for i in items[:max_items]]
            if m["regressed_items_total"] > min(max_items, len(items)):
                lines.append(f"- and {m['regressed_items_total'] - min(max_items, len(items))} more (see the JSON report)")
            lines += ["", "</details>"]
    if noise:
        lines += ["", f"{noise} more item(s) scored lower on metrics that did not regress significantly (inside the noise); they are in the JSON report."]
    meth = res["method"]
    lines += ["", f"<sub>Method: {meth['test']}; {meth['interval']}; {meth['correction']}; seed {meth['seed']}. "
                  f"Policy: at least {p['min_items']} paired items, effect size {p['effect_size']}, alpha {p['alpha']}. "
                  "Item text is never shown here.</sub>", ""]
    return "\n".join(lines)


def junit_xml(res: dict) -> str:
    """One testcase per metric (failure when it blocks), plus one failing testcase per regressed item so a CI UI lists the ids."""
    suite = ET.Element("testsuite", name="eval-gate", time="0")
    blocking = {g["metric"]: g for g in res["reasons"] if g["blocking"]}
    tests = failures = skipped = errors = 0
    props = ET.SubElement(suite, "properties")
    for k, val in (("verdict", res["verdict"]), ("exit_code", res["exit_code"]), ("baseline_run", res["baseline"]["run_id"]),
                   ("candidate_run", res["candidate"]["run_id"]), ("dataset_hash", res["method"]["dataset_hash"])):
        ET.SubElement(props, "property", name=k, value=str(val))
    for m in res["metrics"]:
        tc = ET.SubElement(suite, "testcase", classname="eval-gate", name=rpt.label(m["metric"]), time="0")
        tests += 1
        if m["verdict"] == "regressed" or m.get("floor_ok") is False:
            failures += 1
            ET.SubElement(tc, "failure", type=m["verdict"], message=m.get("detail", "")[:300] if m["verdict"] == "regressed" else "candidate mean is below the floor")
        elif m["metric"] in blocking and m["verdict"] in ("not_comparable", "not_enough_data"):
            errors += 1
            ET.SubElement(tc, "error", type=m["verdict"], message=f"{m['reason']}: {m.get('detail', '')}"[:300])
        elif m["verdict"] in ("not_comparable", "not_enough_data"):
            skipped += 1
            ET.SubElement(tc, "skipped", message=f"{m['reason']}: {m.get('detail', '')}"[:300])
        for i in (m.get("regressed_items") or []) if _blocks(m) else []:
            ic = ET.SubElement(suite, "testcase", classname=m["metric"], name=i["item_id"], time="0")
            tests += 1
            failures += 1
            ET.SubElement(ic, "failure", type=i["reason"], message=f"delta {i['delta']:+.3f}")
    if not res["metrics"] and res["exit_code"] != 0:
        tc = ET.SubElement(suite, "testcase", classname="eval-gate", name="gate", time="0")
        tests += 1
        errors += 1
        ET.SubElement(tc, "error", type=res["verdict"], message="nothing could be compared")
    if res["verdict"] == "capped":
        tc = ET.SubElement(suite, "testcase", classname="eval-gate", name="run completed", time="0")
        tests += 1
        errors += 1
        ET.SubElement(tc, "error", type="capped", message="a run was stopped by its budget")
    suite.set("tests", str(tests))
    suite.set("failures", str(failures))
    suite.set("errors", str(errors))
    suite.set("skipped", str(skipped))
    ET.indent(suite)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(suite, encoding="unicode") + "\n"


def _write(path: str, text: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


# --------------------------------------------------------------------------- CLI

def register(esub) -> None:
    bl = esub.add_parser("baseline", help="pin, show or clear the baseline run of a dataset (what `eval gate --baseline pinned` compares to)")
    bsub = bl.add_subparsers(dest="baseline_command", required=True)
    for name, text in (("pin", "pin a complete run (or a --report-json file) as the baseline"), ("show", "show the pinned baseline"),
                       ("clear", "remove the pinned baseline")):
        sp = bsub.add_parser(name, help=text)
        sp.add_argument("--dataset", required=True, help="dataset name")
        sp.add_argument("--target", default=DEFAULT_TARGET, help="target name the baseline is for (default 'default'): the same for every version of one app or agent")
        sp.add_argument("--baseline-file", default="", help="a pin file kept in the repository (no database needed); default: the database")
        sp.add_argument("--workspace", default="default")
        sp.add_argument("--store", choices=("memory", "postgres"), default=None)
        sp.add_argument("--dsn", default=None, help="postgres: database URL (default CC_METRICS_DSN; never printed)")
        if name == "pin":
            sp.add_argument("--run", default="", help="run id (database) to pin")
            sp.add_argument("--report", default="", help="a `eval run --report-json` file to pin (with --baseline-file)")

    g = esub.add_parser("gate", help="gate a candidate run against a baseline: per-metric verdicts and an exit code (0 pass, 1 regressed, 2 invalid/not comparable, 3 capped, 4 not enough data)")
    g.add_argument("--dataset", default="", help="dataset name (needed with --baseline pinned)")
    g.add_argument("--target", default=DEFAULT_TARGET, help="target name of the pinned baseline")
    g.add_argument("--baseline", required=True, help="pinned | a run id | a --report-json file")
    g.add_argument("--candidate", required=True, help="a run id | a --report-json file of the run under test")
    g.add_argument("--baseline-file", default="", help="a pin file: where `--baseline pinned` is read from (default: the database)")
    g.add_argument("--policy", default="", help="policy file (.json, or .yml with PyYAML); validated by the core, unknown keys refused")
    g.add_argument("--seed", type=int, default=None, help="bootstrap seed (default fixed: the same inputs give the same answer)")
    g.add_argument("--format", choices=("console", "json", "junit", "markdown"), default="console", help="what is printed to stdout")
    g.add_argument("--out-json", default="")
    g.add_argument("--out-junit", default="")
    g.add_argument("--out-markdown", default="")
    g.add_argument("--workspace", default="default")
    g.add_argument("--store", choices=("memory", "postgres"), default=None)
    g.add_argument("--dsn", default=None, help="postgres: database URL (default CC_METRICS_DSN; never printed)")


def _is_file(spec: str) -> bool:
    try:
        return Path(spec).is_file()
    except OSError:
        return False


def _needs_store(spec: str) -> bool:
    return not (spec.startswith("deepeval:") or _is_file(spec))


def _report(spec: str) -> dict:
    from context_compiler import eval_interop as ei
    try:
        return ei.load_report_spec(spec)
    except ValueError as e:
        raise GateInputError(str(e)) from None


def resolve_baseline(args, store) -> dict:
    spec = args.baseline
    if spec == "pinned":
        if not args.dataset:
            raise GateInputError("--baseline pinned needs --dataset")
        if args.baseline_file:
            pin = pin_file_get(args.baseline_file, args.dataset, args.target)
            if pin is None:
                raise GateInputError(f"no baseline pinned for dataset '{_clip(args.dataset)}' target '{_clip(args.target)}'")
            return {"run": _run_info({**{k: pin.get(k, "") for k in _RUN_KEYS}, "run_id": pin["run_id"]}),
                    "scores": _read_pins(args.baseline_file)["baselines"][_pin_key(args.dataset, args.target).replace("\x1f", "|")]["scores"]}
        pin = get_pin(store, args.dataset, args.target)
        if pin is None:
            raise GateInputError(f"no baseline pinned for dataset '{_clip(args.dataset)}' target '{_clip(args.target)}'")
        return side_from_store(store, pin["run_id"])
    if spec.startswith("deepeval:") or _is_file(spec):
        return side_from_report(_report(spec))
    return side_from_store(store, spec)


def cmd_gate(args) -> int:
    from context_compiler import eval_cli as cli
    try:
        policy = load_policy(args.policy)
        if args.baseline == "pinned" and args.candidate.startswith("deepeval:"):
            raise GateInputError("pinned_baseline_not_supported_for_deepeval: pass --baseline deepeval:<file> or an import-run report file")
        if args.baseline == "pinned" and args.baseline_file and _is_file(args.candidate):
            store_ctx = None
        else:
            store_ctx = cli._store(args.store, args.dsn, args.workspace)
        if store_ctx is None:
            base = resolve_baseline(args, None)
            cand = side_from_report(_report(args.candidate))
        else:
            with store_ctx as store:
                base = resolve_baseline(args, store)
                cand = side_from_report(_report(args.candidate)) if not _needs_store(args.candidate) else side_from_store(store, args.candidate)
        res = evaluate(base, cand, policy, args.seed)
    except GateInputError as e:
        return cli._err(str(e))
    except Exception as e:
        return cli._err(f"{type(e).__name__}: {e}")
    if args.out_json:
        _write(args.out_json, json.dumps(res, indent=1, sort_keys=True) + "\n")
    if args.out_junit:
        _write(args.out_junit, junit_xml(res))
    if args.out_markdown:
        _write(args.out_markdown, markdown(res))
    print({"console": lambda: "\n".join(console_lines(res)), "json": lambda: json.dumps(res, indent=1, sort_keys=True),
           "junit": lambda: junit_xml(res).rstrip(), "markdown": lambda: markdown(res).rstrip()}[args.format]())
    return int(res["exit_code"])


def cmd_baseline(args) -> int:
    from context_compiler import eval_cli as cli
    actor = os.environ.get("USER") or os.environ.get("USERNAME") or "cli"
    try:
        if not args.baseline_file and (args.store or ("postgres" if (args.dsn or os.environ.get("CC_METRICS_DSN")) else "memory")) == "memory":
            raise GateInputError("a pin must be kept somewhere: give --baseline-file FILE, or a database with --store postgres and --dsn / CC_METRICS_DSN")
        if args.baseline_command == "pin":
            if bool(args.run) == bool(args.report):
                raise GateInputError("give exactly one of --run RUN_ID or --report FILE")
            if args.report:
                if not args.baseline_file:
                    raise GateInputError("--report needs --baseline-file (a report has no database run to point at)")
                pin = pin_file_set(args.baseline_file, args.dataset, rpt.load_report(args.report), args.target, actor)
            elif args.baseline_file:
                with cli._store(args.store, args.dsn, args.workspace) as store:
                    rec = store.get_run(args.run)
                    if rec is None:
                        raise GateInputError(f"no run {args.run} in this workspace")
                    from context_compiler import eval_runner as _er
                    rep = _er.build_report(rec, _er.score_rows(store.list_scores(args.run)))
                pin = pin_file_set(args.baseline_file, args.dataset, rep, args.target, actor)
            else:
                with cli._store(args.store, args.dsn, args.workspace) as store:
                    pin = pin_run(store, args.dataset, args.run, args.target, actor)
            print(f"pinned run {pin['run_id']} as the baseline of dataset {args.dataset} target {args.target}")
            return 0
        if args.baseline_file:
            pin = pin_file_get(args.baseline_file, args.dataset, args.target)
            if args.baseline_command == "clear":
                print("baseline cleared" if pin_file_clear(args.baseline_file, args.dataset, args.target) else "no baseline was pinned")
                return 0
        else:
            with cli._store(args.store, args.dsn, args.workspace) as store:
                if args.baseline_command == "clear":
                    print("baseline cleared" if clear_pin(store, args.dataset, args.target) else "no baseline was pinned")
                    return 0
                pin = get_pin(store, args.dataset, args.target)
        if pin is None:
            print(f"no baseline pinned for dataset {args.dataset} target {args.target}")
            return 1
        print(f"baseline of dataset {args.dataset} target {args.target}: run {pin['run_id']}  label {pin.get('target_label') or '-'}  "
              f"dataset {pin.get('dataset_version', '')}  pinned {pin.get('pinned_at', '')} by {pin.get('pinned_by') or '-'}")
        return 0
    except GateInputError as e:
        return cli._err(str(e))
    except KeyError as e:
        return cli._err(f"no run {e.args[0]} in this workspace")
    except Exception as e:
        return cli._err(f"{type(e).__name__}: {e}")
