"""agentqila pytest helpers: `assert_eval` scores one test case with the eval runner and fails the test below threshold.

The pytest entry point is the light shim `agentqila_pytest` (top-level module, imports nothing from this package at load);
this module is the implementation it imports lazily. Nothing runs unless a test calls `assert_eval` or requests the
`aq_eval` fixture. With no judge configured a judged metric FAILS with `judge_unavailable` (never skips). Nothing here
opens a network connection: a live judge exists only when the caller names one (`judge=` or AQ_EVAL_JUDGE).

`exact_match` is a plugin-local alias (not a runner metric): an exact string comparison of the output with
`expected_output` (an empty string is an expectation), default threshold 1.0; every other metric defaults to 0.5. Text
over MAX_CHARS fails named (`input_too_large`, `output_too_large`, `expected_too_large`) instead of being truncated.
Scoring is the existing runner; the threshold check is `eval_op("pass")` in Rust.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tempfile
import time
from argparse import Namespace
from pathlib import Path
from typing import Any, Optional

MAX_CHARS = 1_000_000
#: metric alias -> (runner metric, how the reference check is built from the case)
EXACT_MATCH = "exact_match"
DEFAULT_THRESHOLD = 0.5
JUDGE_ENV = "AQ_EVAL_JUDGE"

_RECORDS: list = []


class EvalAssertionError(AssertionError):
    """A test case under threshold (or unscorable). The message lists metric, score, threshold and reason."""


class Recorder:
    """Session recorder returned by the `aq_eval` fixture: every `assert_eval` of this session, in order."""

    @property
    def results(self) -> list:
        return _RECORDS

    def assert_eval(self, *args, **kw) -> dict:
        return assert_eval(*args, **kw)


class _Invalid(Exception):
    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code = code


def _text(v: Any, code: str = "") -> str:
    if isinstance(v, str):
        s = v
    elif v is None:
        s = ""
    else:
        try:
            s = json.dumps(v, ensure_ascii=False, separators=(",", ":"), default=str)
        except (TypeError, ValueError):
            s = str(v)
    if code and len(s) > MAX_CHARS:
        raise _Invalid(code, f"{len(s)} characters exceeds the {MAX_CHARS} limit; it is not truncated (a prefix could pass or fail wrongly)")
    return s


def _known_metric(m: str, er, lib, ej) -> bool:
    if m == EXACT_MATCH or m in er.RETRIEVAL_METRICS or m in er.TOOL_METRICS or m in lib.SPECS:
        return True
    if m in (er.REFERENCE_CHECK, er.JUDGED_PRECISION, "task_completion", "plan_adherence") or m in er.CLAIM_METRICS:
        return True
    return Path(m).name == m and (ej.RUBRIC_DIR / f"{m}.json").is_file()


def _make_judge(spec: Optional[str]):
    """The judge for a spec ('stub', 'openai:MODEL', 'anthropic:MODEL'), via the CLI's own builder. None when no spec."""
    spec = spec or os.environ.get(JUDGE_ENV, "")
    if not spec:
        return None
    from context_compiler import eval_cli, privacy_mode
    env = os.environ
    args = Namespace(judge=spec, judge_base_url=env.get("AQ_EVAL_JUDGE_BASE_URL", ""), judge_key_env=env.get("AQ_EVAL_JUDGE_KEY_ENV", ""),
                     judge_price_in=float(env.get("AQ_EVAL_JUDGE_PRICE_IN", "0") or 0), judge_price_out=float(env.get("AQ_EVAL_JUDGE_PRICE_OUT", "0") or 0))
    content = env.get("CC_EVAL_JUDGE_CONTENT", "off").strip().lower()
    mode = eval_cli.clamp_mode(None, privacy_mode.env_floor())
    return eval_cli._judge(args, mode, content, eval_cli.client_limits(""))


def _fail(lines: list, code: str = "") -> "EvalAssertionError":
    return EvalAssertionError(("agentqila eval failed" + (f" [{code}]" if code else "")) + "\n  " + "\n  ".join(lines))


def _fmt(x: float) -> str:
    return f"{x:.2f}"


def assert_eval(case: dict, metrics: list, thresholds: Optional[dict] = None, *, judge: Optional[str] = None) -> dict:
    """Score `case` on `metrics` (see `_assert_eval`); a call that fails before anything is scored (no judge, unknown metric,
    oversized text) is still recorded, as unscored rows with its code, so the report and the gate see every case."""
    before = len(_RECORDS)
    try:
        return _assert_eval(case, metrics, thresholds, judge=judge)
    except EvalAssertionError as e:
        if len(_RECORDS) == before and isinstance(metrics, (list, tuple)) and metrics and all(isinstance(m, str) and m for m in metrics):
            m = re.search(r"\[(\w+)\]", str(e).split("\n", 1)[0])
            code = m.group(1) if m else "eval_error"
            names = list(dict.fromkeys(metrics))
            _RECORDS.append({"item_id": _item_id(), "metrics": {n: None for n in names}, "thresholds": {}, "reasons": {n: code for n in names},
                             "passed": False, "judge": ""})
        raise


def _assert_eval(case: dict, metrics: list, thresholds: Optional[dict] = None, *, judge: Optional[str] = None) -> dict:
    """Score `case` ({input, output | actual_output, expected_output?, context?, tools_called?, ...}) on `metrics` and raise
    EvalAssertionError listing every metric below its threshold. Returns {"scores", "thresholds", "passed", "reasons"}.

    `exact_match` is a deterministic check of the output against `expected_output` (threshold 1.0 by default); other
    metric names are the eval runner's. Judged metrics need `judge` ('stub' | 'openai:MODEL' | 'anthropic:MODEL', or
    AQ_EVAL_JUDGE): with none the test fails with `judge_unavailable`."""
    if not isinstance(case, dict):
        raise _fail(["the case must be a dict"], "invalid_case")
    if isinstance(metrics, str) or not metrics or not all(isinstance(m, str) and m for m in metrics):
        raise _fail(["metrics must be a non-empty list of metric names"], "invalid_metrics")
    metrics = list(dict.fromkeys(metrics))
    thresholds = dict(thresholds or {})
    for m, t in thresholds.items():
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t):
            raise _fail([f"{m}: threshold {t!r} is not a finite number"], "invalid_threshold")
    try:
        built = _make_judge(judge)
    except Exception as e:
        raise _fail([f"{type(e).__name__}: {e}"], "judge_unavailable") from None
    try:
        from context_compiler import eval_datasets as ed, eval_judge as ej, eval_metric_library as lib, eval_runner as er
    except Exception as e:
        raise _fail([f"{type(e).__name__}: {e}"], "eval_error") from None
    unknown = [m for m in metrics if not _known_metric(m, er, lib, ej)]
    if unknown:
        raise _fail([f"unknown metric(s): {', '.join(unknown)}"], "invalid_metrics")
    try:
        want = {m: (er.REFERENCE_CHECK if m == EXACT_MATCH else m) for m in metrics}
        actual = _text(case.get("output", case.get("actual_output")), "output_too_large")
        expected = case.get("expected_output")
        item = {"item_id": "case", "input": _text(case.get("input"), "input_too_large") or " "}
        if expected is not None:
            exp = _text(expected, "expected_too_large")
            if exp != "":
                item["expected_output"] = exp
            item["check"] = {"type": "exact", "expected": exp}
        out = {"output": actual,
               "context": case.get("context", case.get("retrieval_context")), "context_ids": case.get("context_ids"),
               "tool_calls": case.get("tool_calls", case.get("tools_called")), "steps": case.get("steps")}
        tc = {m: thresholds.get(m, 1.0 if m == EXACT_MATCH else DEFAULT_THRESHOLD) for m in metrics}
        runner_t = {want[m]: tc[m] for m in metrics}
        cfg = er.EvalConfig(dataset=ed.from_items("pytest", [item]), target=lambda _item: dict(out), judge=built,
                            metrics=list(dict.fromkeys(want.values())), thresholds=runner_t, git_sha="",
                            persist_dataset=False, store_outputs=False, target_label="pytest",
                            workspace_settings={ej.OPT_IN_SETTING: os.environ.get("CC_EVAL_JUDGE_CONTENT", "off")})
        store = er.MemoryStore("default")
        run_id = er.start_run(store, cfg)
        er.run(store, run_id, cfg)
        rows = {r["metric"]: r for r in store.list_scores(run_id)}
    except _Invalid as e:
        raise _fail([str(e)], e.code) from None
    except ej.JudgeRefused as e:
        raise _fail([f"{e.code}"], "judge_unavailable") from None
    except Exception as e:
        raise _fail([f"{type(e).__name__}: {e}"], getattr(e, "code", "") if getattr(e, "code", "") == "judge_unavailable" else "eval_error") from None

    scores, reasons, bad, code = {}, {}, [], ""
    for m in metrics:
        row = rows.get(want[m])
        v = row.get("score") if row else None
        if row is None or v is None or isinstance(v, bool) or not math.isfinite(float(v)):
            c = (row or {}).get("unscored_code") or "no_score"
            if c.startswith("judge_") or c == "judge_not_configured":
                code = code or "judge_unavailable"
            bad.append(f"{m} unscored ({c}){': ' + row['reason'] if row and row.get('reason') else ''}")
            scores[m], reasons[m] = None, c
            continue
        v = float(v)
        scores[m], reasons[m] = v, (row.get("reason") or "")
        if v < tc[m]:
            bad.append(f"{m} {_fmt(v)} < {_fmt(tc[m])}" + (f" ({row['reason']})" if row.get("reason") else ""))
    if code == "judge_unavailable" or (built is None and bad and any(c in ("judge_not_configured",) for c in reasons.values())):
        code = "judge_unavailable"
    res = {"scores": scores, "thresholds": tc, "passed": not bad, "reasons": reasons}
    _RECORDS.append({"item_id": _item_id(), "metrics": scores, "thresholds": tc, "reasons": reasons, "passed": not bad,
                     "judge": str(getattr(built, "name", "") or "") if built is not None else ""})
    if bad:
        raise _fail(bad, code)
    return res


def eval_dataset(path: str) -> list:
    """The cases of a dataset file (any format `agentqila eval import` knows) as dicts for `pytest.mark.parametrize`:
    {input, expected_output, output (recorded actual output, if the file has one), context, ...}. An empty file gives [].
    Cases come in item-id order (a dataset is a set), not file order."""
    from context_compiler import eval_datasets as ed
    if Path(path).is_file() and not Path(path).read_text(encoding="utf-8", errors="replace").strip():
        return []  # an empty file is an empty dataset; every other problem is the loader's DatasetError
    ds = ed.import_file(path)
    cases = []
    for i in ds.items:
        case = dict(i)
        meta = case.get("metadata") if isinstance(case.get("metadata"), dict) else {}
        case["output"] = case.get("output", meta.get("actual_output"))
        cases.append(case)
    return cases



# --------------------------------------------------------------------------- session report and gate

DATASET = "pytest"
TARGET = "default"
#: `small_sample_guard` is decided in Rust (`cc-observe` eval gate): below six paired cases no sign test can be significant,
#: so a flip or a drop of the effect size counts. `required_metrics: ["*"]` makes fewer than min_items pairs a failure
#: (exit 4) instead of a silent pass.
DEFAULT_POLICY = {"min_items": 2, "small_sample_guard": True, "required_metrics": ["*"]}
ID_MAX = 80
_CTRL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029\ufffe\uffff]")


def _clean(text: str) -> str:
    """Control characters and lone surrogates replaced, so the text is valid in JSON and XML."""
    return _CTRL.sub(" ", str(text).encode("utf-8", "replace").decode("utf-8", "replace"))


def clip_id(text: str) -> str:
    """A node id as written to reports and the terminal: cleaned, and over 80 characters cut with a short hash of the
    whole id so two long ids that differ late stay distinct. (pytest auto-ids can carry parameter values: see docs.)"""
    t = _clean(text)
    if len(t) <= ID_MAX:
        return t
    return t[:ID_MAX - 9] + "~" + hashlib.sha1(t.encode("utf-8", "replace")).hexdigest()[:8]


def _item_id() -> str:
    """The running test's node id (pytest keeps it in PYTEST_CURRENT_TEST as 'nodeid (phase)'); '' outside pytest."""
    cur = os.environ.get("PYTEST_CURRENT_TEST", "")
    return cur.rsplit(" (", 1)[0] if cur else ""


def dataset_hash(ids: list) -> str:
    """The 'dataset' of a pytest session is the set of test ids that scored: a baseline of other tests is not comparable."""
    return hashlib.sha256("\n".join(sorted(ids)).encode("utf-8", "replace")).hexdigest()


def build_report(records: list) -> dict:
    """The session's report in the `eval_cli` report shape (run block + score rows: clipped test ids, numbers and codes; no
    prompt or output text). A non-finite or missing score is an unscored row with a code; a test calling assert_eval twice
    gets 'id', 'id#2'. `complete` is True; failure paths set it False."""
    rows, seen = [], {}
    for n, rec in enumerate(records):
        base = clip_id(str(rec.get("item_id") or f"case-{n}"))
        seen[base] = seen.get(base, 0) + 1
        iid = base if seen[base] == 1 else f"{base}#{seen[base]}"
        thr = rec.get("thresholds") or {}
        for m, v in sorted((rec.get("metrics") or {}).items()):
            ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            why = str((rec.get("reasons") or {}).get(m) or "")
            code = None if ok else (why or ("non_finite_score" if v is not None else "no_score"))
            rows.append({"item_id": iid, "metric": _clean(m), "value": float(v) if ok else None, "code": code,
                         "pass": (float(v) >= float(thr.get(m, DEFAULT_THRESHOLD))) if ok else None,
                         "judge_model": rec.get("judge") or "", "rubric_id": "", "rubric_version": 0})
    rows.sort(key=lambda r: (r["item_id"], r["metric"]))
    ids = sorted({r["item_id"] for r in rows})
    judges = sorted({r["judge_model"] for r in rows if r["judge_model"]})
    digest = dataset_hash(ids)
    run = {"run_id": "pytest-" + digest[:12], "dataset_name": DATASET, "dataset_version": "", "dataset_hash": digest,
           "target_label": "pytest", "git_sha": "", "judge_model": judges[0] if judges else "", "status": "complete"}
    return {"run": run, "scores": rows, "complete": True}


def write_atomic(path: str, text: str) -> None:
    """Write via a temp file in the same directory and `os.replace`: concurrent writers never leave a torn file (the last
    one wins whole). An existing file's permission bits are kept where the OS allows."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(p.stat().st_mode)
    except OSError:
        mode = None
    fd, tmp = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace", newline="\n") as f:
            f.write(text)
        if mode is not None:
            try:
                os.chmod(tmp, mode)
            except OSError:
                pass
        for attempt in range(100):  # Windows refuses a replace while another process has the target open
            try:
                os.replace(tmp, p)
                break
            except PermissionError:
                if attempt == 99:
                    raise
                time.sleep(0.01)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def junit_text(report: dict, gate: Optional[dict]) -> str:
    """The gate's JUnit when a gate ran, else the report's (one testcase per scored cell). A failed session (the report
    carries a `failure` code) is one error testcase naming it, so a CI test view shows why. Always parseable XML."""
    import xml.etree.ElementTree as ET
    from context_compiler import eval_gate as eg, eval_report as rpt
    if report.get("failure"):
        suite = ET.Element("testsuite", name="agentqila-pytest", tests="1", failures="0", errors="1", skipped="0", time="0")
        tc = ET.SubElement(suite, "testcase", classname="agentqila-gate", name=str(report["failure"]), time="0")
        ET.SubElement(tc, "error", type=str(report["failure"]), message=_clean(report.get("failure_message", ""))[:300])
        ET.indent(suite)
        return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(suite, encoding="unicode") + "\n"
    return _clean(eg.junit_xml(gate) if gate is not None else rpt.junit_xml(report))


class _BaselineError(Exception):
    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code = code


def _load_baseline(path: Optional[str]) -> Optional[dict]:
    """The baseline side. None only when NO path was given (first run). A path that was given must be a readable report
    or a pin file with a `pytest`/`default` pin, else _BaselineError(code)."""
    from context_compiler import eval_gate as eg, eval_report as rpt
    if not path:
        return None
    p = Path(path)
    name = _clean(p.name)
    if p.is_dir():
        raise _BaselineError("baseline_not_file", f"{name} is a directory, not a baseline file")
    if not p.is_file():
        raise _BaselineError("baseline_missing", f"{name} does not exist (a wrong path, or the baseline is not checked out)")
    try:
        if p.stat().st_size > eg.MAX_PIN_FILE_BYTES:
            raise _BaselineError("baseline_too_large", f"{name} is over {eg.MAX_PIN_FILE_BYTES >> 20} MiB")
        d = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("baselines"), dict):
            pin = eg.pin_file_get(path, DATASET, TARGET)
            if pin is None:
                raise _BaselineError("baseline_pin_missing", f"{name} has no pin for dataset '{DATASET}' target '{TARGET}'")
            run = {"run_id": pin["run_id"], "dataset_name": DATASET, "dataset_version": pin.get("dataset_version", ""),
                   "dataset_hash": pin["dataset_hash"], "target_label": pin.get("target_label", ""), "git_sha": pin.get("git_sha", ""),
                   "judge_model": "", "status": pin.get("status", "")}
            return {"run": run, "scores": pin["scores"]}
        if isinstance(d, dict) and d.get("complete") is False:
            raise _BaselineError("invalid_baseline", f"{name} is an incomplete report (a failed session wrote it); refresh it from a good run")
        return eg.side_from_report(rpt.load_report(path))
    except _BaselineError:
        raise
    except (ValueError, KeyError, TypeError, OSError, RecursionError, eg.GateInputError) as e:
        raise _BaselineError("invalid_baseline", f"{name} is not an eval report or baseline pin file ({type(e).__name__})") from None


def _policy(spec: str) -> dict:
    """`default` is the pytest policy; any other value is a policy file (a file literally named `default` is shadowed:
    pass `./default`)."""
    from context_compiler import eval_gate as eg
    try:
        if spec == "default":
            return eg.policy_from_obj(DEFAULT_POLICY)
        if not Path(spec).is_file():
            raise eg.GateInputError("the policy file does not exist")
        return eg.load_policy(spec)
    except eg.GateInputError as e:
        raise ValueError(f"invalid_policy: {_clean(e)}") from None


def _diff_lines(base: dict, report: dict) -> list:
    """Why a baseline is not comparable: counts and a few ids that were added or removed (message only, no decision)."""
    b = {r["item_id"] for r in base["scores"]}
    c = {r["item_id"] for r in report["scores"]}
    if b == c:
        return []
    add, rem = sorted(c - b), sorted(b - c)
    out = [f"agentqila gate: dataset_differs: the baseline scored {len(b)} test id(s), this session {len(c)}; {len(add)} added, {len(rem)} removed"]
    out += [f"  added:   {clip_id(i)}" for i in add[:5]] + ([f"  ... {len(add) - 5} more added"] if len(add) > 5 else [])
    out += [f"  removed: {clip_id(i)}" for i in rem[:5]] + ([f"  ... {len(rem) - 5} more removed"] if len(rem) > 5 else [])
    out.append("  refresh the baseline (a new, removed or skipped eval test, or a different -k selection, changes the set): "
               "rerun with --aq-report on a trusted run, or run the same selection as the baseline")
    return out


def _write_report(out: str, report: dict, gate: Optional[dict]) -> None:
    if str(out).lower().endswith(".xml"):
        write_atomic(out, junit_text(report, gate))
    else:
        write_atomic(out, json.dumps(report, indent=1, sort_keys=True, allow_nan=False) + "\n")


def session_finish(opts: dict, records: list, exitstatus: int, lost: bool = False) -> tuple:
    """Write the report and run the gate for one finished session. Returns (summary lines, exit status to force or 0).
    Fails closed: a requested gate or report that cannot complete is a named line and exit status 1, and the report is
    still written (with `complete: false` and the failure code) so CI has a file to upload."""
    lines, code, gate, failure = [], 0, None, None
    report = build_report(records)

    def fail(c: str, msg: str):
        nonlocal failure
        failure = (c, msg)
        lines.append(f"agentqila gate: {c}: {msg}")

    try:
        if opts.get("aq_dist") == "each":
            lines.append("agentqila gate: warning aq_dist_each_unsupported: --dist each runs every test on every worker; ids repeat as #2 and the set will not match a clean baseline")
        if opts.get("aq_reruns"):
            lines.append("agentqila gate: warning aq_reruns_unsupported: a rerun test scores again and appears as #2; the set will not match a clean baseline")
        if lost:
            fail("aq_worker_lost", "an xdist worker ended before handing over its results; this report is incomplete and is not a usable baseline")
        elif opts.get("aq_gate"):
            try:
                policy = _policy(opts["aq_gate"])
                base = _load_baseline(opts.get("aq_baseline"))
            except ValueError as e:
                fail("invalid_policy", str(e).removeprefix("invalid_policy: "))
                base, policy = None, None
            except _BaselineError as e:
                fail(e.code, str(e))
                base, policy = None, None
            if failure is None:
                if base is None:
                    if opts.get("aq_require_baseline"):
                        fail("baseline_required", "--aq-require-baseline is set and no --aq-baseline was given")
                    else:
                        lines.append("agentqila gate: no baseline given; gate skipped (first run: write one with --aq-report, then pass it as --aq-baseline)")
                elif opts.get("aq_collect_only") or not report["scores"]:
                    fail("no_eval_results", "a baseline exists but this session scored no assert_eval case (--collect-only runs nothing)")
                else:
                    from context_compiler import eval_gate as eg
                    try:
                        gate = eg.evaluate(base, eg.side_from_report(report), policy)
                    except eg.GateInputError as e:
                        fail("invalid_comparison", _clean(e))
                    else:
                        if base["run"]["dataset_hash"] != report["run"]["dataset_hash"]:
                            lines += _diff_lines(base, report)
                        lines += eg.markdown(gate).rstrip().splitlines()
                        lines.append(f"agentqila gate: {eg.OVERALL_TEXT.get(gate['verdict'], gate['verdict'])} (exit {gate['exit_code']})")
                        if gate["exit_code"] != 0 and exitstatus in (0, 5):
                            code = 1
        if failure:
            code = 1
            report["complete"], report["failure"], report["failure_message"] = False, failure[0], failure[1]
        out = opts.get("aq_report")
        if out:
            try:
                _write_report(out, report, gate)
                lines.append(f"agentqila gate: report written to {_clean(out)}")
            except Exception as e:  # noqa: BLE001
                lines.append(f"agentqila gate: aq_report_unwritable: {type(e).__name__}")
                code = 1
        return lines, code
    except Exception as e:  # noqa: BLE001: a gate that crashes must not pass
        return lines + [f"agentqila gate: aq_gate_error: {type(e).__name__}: {_clean(e)}"], 1
