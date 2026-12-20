"""Report writers for `agentqila eval` (plan 2026-11-07, Task 7): JSON and JUnit XML.

Every number comes from the Rust report (`eval_runner.report`); these writers only format it. Nothing here carries
prompt, output or judge-reason text: ids, metric names, numbers and reason codes only.
"""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional

JSON_KEYS = ("run", "aggregates", "comparisons", "gate", "cost")


def write_json(report: dict, path) -> Path:
    """The report as JSON: `run`, `aggregates`, `comparisons`, `gate`, `cost`, plus `labelling` and the content-free
    `scores` rows (so the file can be a `--baseline` on a machine with no database)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    return p


def load_report(path) -> dict:
    """A previous `--report-json` file, checked for the fields a baseline needs."""
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"baseline {Path(path).name} is not a readable report file") from e
    if not (isinstance(d, dict) and isinstance(d.get("scores"), list) and isinstance(d.get("run"), dict)
            and isinstance(d["run"].get("dataset_hash"), str)):
        raise ValueError(f"baseline {Path(path).name} is not an eval report (needs run.dataset_hash and scores)")
    return d


def junit_xml(report: dict, thresholds: Optional[dict] = None) -> str:
    """One `<testcase>` per scored cell (classname = metric, name = item id); one `<failure>` per cell below its
    threshold; an unscored cell is `<skipped>` with its content-free code (it is counted, never passed or failed)."""
    rows = report["scores"]
    thresholds = thresholds or {}
    fails = sum(1 for r in rows if r.get("pass") is False)
    skipped = sum(1 for r in rows if r.get("value") is None)
    suite = ET.Element("testsuite", name=str(report["run"].get("dataset_name", "eval")), tests=str(len(rows)),
                       failures=str(fails), errors="0", skipped=str(skipped), time="0")
    props = ET.SubElement(suite, "properties")
    for k in ("run_id", "dataset_version", "dataset_hash", "judge_model", "status", "git_sha"):
        ET.SubElement(props, "property", name=k, value=str(report["run"].get(k, "")))
    for r in rows:
        tc = ET.SubElement(suite, "testcase", classname=label(r["metric"]), name=r["item_id"], time="0")
        if r.get("value") is None:
            ET.SubElement(tc, "skipped", message="unscored: " + str(r.get("code") or "unscored"))
        elif r.get("pass") is False:
            t = thresholds.get(r["metric"], 0.5)
            ET.SubElement(tc, "failure", message=f"score {r['value']:.3f} below threshold {t:g}", type="below_threshold")
    ET.indent(suite)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(suite, encoding="unicode") + "\n"


def write_junit(report: dict, path, thresholds: Optional[dict] = None) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(junit_xml(report, thresholds), encoding="utf-8", newline="\n")
    return p


def label(metric: str) -> str:
    """A metric id for display: an inverted one (`toxicity:inverted`, value = 1 - score) says so."""
    return f"{metric} (1 - score)" if metric.endswith(":inverted") else metric


def summary_lines(report: dict) -> list:
    """The human summary printed by the CLI. Labels follow the plan: judged scores say who judged; a comparison inside
    the noise says 'within noise', never 'no change'."""
    run = report["run"]
    out = [f"run {run['run_id']}  dataset {run['dataset_name']} {run['dataset_version']}  target {run['target_label'] or '-'}  "
           f"status {run['status']}", report["labelling"]]
    for a in report["aggregates"]:
        mean = "not measurable" if a["mean"] is None else f"{a['mean']:.3f}"
        ci = "" if a["ci_low"] is None else f"  95% CI [{a['ci_low']:.3f}, {a['ci_high']:.3f}]"
        pr = "" if a["pass_rate"] is None else f"  pass {a['pass_rate']:.0%}"
        out.append(f"  {label(a['metric'])}: mean {mean}{ci}  scored {a['n']}  unscored {a['unscored']}{pr}")
    for c in report.get("comparisons") or []:
        verdict = {"within_noise": "within noise", "too_few": f"too few pairs ({c['paired_n']})"}.get(c["verdict"], c["verdict"])
        out.append(f"  vs baseline {label(c['metric'])}: {verdict}  delta {c['mean_delta']:+.3f} "
                   f"[{c['ci_low']:+.3f}, {c['ci_high']:+.3f}]  pairs {c['paired_n']}")
    cost = report["cost"]
    out.append(f"  cost ${cost['spend_usd']:.4f} of cap ${cost['cap_usd']:.2f}; charged to: {cost['charged_to']}"
               + (f"; {cost['unmetered_calls']} call(s) had no price, so their cost is unknown" if cost["unmetered_calls"] else ""))
    for g in report["gate"]["reasons"]:
        out.append(f"  gate {'FAIL' if g['blocking'] else 'note'}: {g['message']}")
    out.append("  gate: " + ("pass" if report["gate"]["pass"] else "FAILED"))
    return out
