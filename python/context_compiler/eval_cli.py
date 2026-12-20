"""`agentqila eval ...` (plan 2026-11-07, Task 7).

    eval run      score a dataset against a target, optionally compare to a baseline, gate, write reports
    eval compare  compare two report files (or two stored runs) and gate
    eval import   other tools' formats -> canonical JSONL
    eval export   canonical JSONL -> another tool's format
    eval datasets inspect a dataset file, or list the datasets of a database

Exit codes of `eval run` and `eval compare`: 0 passed; 1 the quality gate failed; 2 configuration or privacy refusal
(bad dataset, judge refused, unreadable baseline, dataset mismatch, unsupported option); 3 the run was capped by its
budget before it completed (partial results are reported but neither pass nor fail is claimed). 2 outranks 3 outranks 1.
Messages are ids, codes and numbers only: never prompt, output or reason text.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from pathlib import Path
from typing import Optional

from context_compiler import eval_datasets as ed
from context_compiler import eval_judge as ej
from context_compiler import eval_report as rpt
from context_compiler import eval_runner as er

EXIT_PASS, EXIT_GATE, EXIT_CONFIG, EXIT_CAPPED = 0, 1, 2, 3


def _err(msg: str) -> int:
    print(f"error: {msg}", file=sys.stderr)
    return EXIT_CONFIG


def register(sub) -> argparse.ArgumentParser:
    ev = sub.add_parser("eval", help="outcome evaluation: golden datasets, judges, comparison and CI gates")
    esub = ev.add_subparsers(dest="eval_command", required=True)

    run = esub.add_parser("run", help="score a dataset against a target (exit 0 pass, 1 gate failed, 2 config/privacy, 3 capped)")
    run.add_argument("--dataset", required=True, help="canonical JSONL, or a DeepEval/Ragas/LangSmith/OpenAI evals file")
    run.add_argument("--target", required=True,
                     help="module:function | http(s)://endpoint | recorded:outputs.jsonl (outputs recorded elsewhere)")
    run.add_argument("--target-label", default="", help="free text naming the version under test, e.g. prompt-v7")
    run.add_argument("--target-config", default="", help="JSON recorded with the run (model, prompt hash, temperature, ...)")
    run.add_argument("--metrics", default="", help="comma list: reference_check, answer_correctness, answer_relevancy, faithfulness, hallucination, context_precision, context_recall, mrr, ndcg, context_precision_judged, tool_call_correctness, trajectory_match, step_efficiency, task_completion, plan_adherence")
    run.add_argument("--judge", default="", help="stub | openai:MODEL | anthropic:MODEL (no default: a judge is never implicit)")
    run.add_argument("--judge-base-url", default="", help="judge endpoint root; the proxy is the recommended route")
    run.add_argument("--judge-key-env", default="", help="NAME of the environment variable holding the judge key")
    run.add_argument("--judge-price-in", type=float, default=0.0, help="USD per million input tokens (for the spend cap)")
    run.add_argument("--judge-price-out", type=float, default=0.0, help="USD per million output tokens")
    run.add_argument("--judge-content", choices=("on", "off"), default=None,
                     help="workspace opt-in to send content to a judge (default CC_EVAL_JUDGE_CONTENT, else off)")
    run.add_argument("--privacy-mode", choices=("standard", "encrypted", "sealed"), default=None,
                     help="content privacy mode (default from the install's floor)")
    run.add_argument("--client", default="", help="client profile id (e.g. codex): its content-storage limit narrows judging and storage")
    run.add_argument("--tool-mode", choices=("exact", "subset", "ordered"), default="subset",
                     help="tool_call_correctness: exact (no extra calls), subset (default) or ordered")
    run.add_argument("--allow-unmetered", action="store_true",
                     help="allow a live judge with no --judge-price-in/out (its spend cannot be held to the cap)")
    run.add_argument("--allow-same-model", action="store_true", help="let the judge be the model under test")
    run.add_argument("--model-under-test", default="", help="model name, so the judge can be checked against it")
    run.add_argument("--require-calibrated-judge", action="store_true",
                     help="exit 2 unless every judged metric's judge is calibrated against human labels (30+ labels, kappa >= 0.6)")
    run.add_argument("--fail-under", type=float, default=None, help="gate: every metric's mean must be at least this")
    run.add_argument("--metric-fail-under", action="append", default=[], metavar="NAME=X", help="gate: per-metric mean floor")
    run.add_argument("--metric-threshold", action="append", default=[], metavar="NAME=X",
                     help="per-metric pass threshold for an item (default 0.5)")
    run.add_argument("--baseline", default="", help="a run id (database) or a previous --report-json file")
    run.add_argument("--max-regression", type=float, default=None, help="gate: fail on a significant drop larger than this")
    run.add_argument("--min-pairs", type=int, default=None, help="pairs needed for a verdict (default 10)")
    run.add_argument("--report-json", default="", help="write the JSON report here")
    run.add_argument("--junit", default="", help="write JUnit XML here")
    run.add_argument("--budget-usd", type=float, default=None, help="spend cap for this run (cut to CC_EVAL_RUN_CAP_USD / month cap)")
    run.add_argument("--workspace", default="default", help="workspace id the run is recorded under")
    run.add_argument("--namespace", default="ns_unassigned", help="catalog namespace owning the dataset and run")
    run.add_argument("--store", choices=("memory", "postgres"), default=None,
                     help="memory (default without a database URL) or postgres")
    run.add_argument("--dsn", default=None, help="postgres: database URL (default CC_METRICS_DSN; never printed)")

    cmp_ = esub.add_parser("compare", help="compare two reports (files) or stored runs and gate")
    cmp_.add_argument("--base", required=True, help="baseline report JSON file, or run id with --store postgres")
    cmp_.add_argument("--candidate", required=True, help="candidate report JSON file, or run id with --store postgres")
    for flag in ("--max-regression", "--fail-under"):
        cmp_.add_argument(flag, type=float, default=None)
    cmp_.add_argument("--min-pairs", type=int, default=None)
    cmp_.add_argument("--metric-threshold", action="append", default=[], metavar="NAME=X")
    cmp_.add_argument("--report-json", default="")
    cmp_.add_argument("--store", choices=("memory", "postgres"), default=None)
    cmp_.add_argument("--dsn", default=None)

    imp = esub.add_parser("import", help="convert a DeepEval/Ragas/LangSmith/OpenAI evals file to canonical JSONL")
    imp.add_argument("file")
    imp.add_argument("--format", choices=("auto",) + ed.FORMATS, default="auto")
    imp.add_argument("--name", default=None, help="dataset name (default: the file name)")
    imp.add_argument("--out", required=True, help="canonical JSONL to write")

    ir = esub.add_parser("import-run", help="convert another tool's finished test run (DeepEval) to a report file for gate and compare")
    ir.add_argument("file")
    ir.add_argument("--format", choices=("deepeval",), default="deepeval")
    ir.add_argument("--out", required=True, help="report JSON to write (usable as --baseline/--candidate of eval gate)")

    par = esub.add_parser("parity", help="metric parity against DeepEval scores: offline replay (always unmeasured), --replay-live-record, or --live (opt-in, paid, never in CI)")
    par.add_argument("file", nargs="?", default=None, help="recorded JSONL: item_id, metric, deepeval_score, deepeval_threshold, aq_raw_judge_output, aq_threshold")
    par.add_argument("--out", default=None, help="write the result JSON here (carries mode, no_claim and synthetic)")
    par.add_argument("--replay-live-record", action="store_true", help="FILE is the run record a --live run wrote: recompute it, with its receipts, with no call")
    par.add_argument("--live", action="store_true", help="judge a dataset with a real judge and compare with a DeepEval run (paid; needs --max-cost-usd and a key variable)")
    par.add_argument("--dataset", default=None, help="--live: canonical JSONL whose items carry metadata.actual_output")
    par.add_argument("--deepeval-run", default=None, help="--live: the DeepEval test run file the owner produced")
    par.add_argument("--out-bundle", default=None, help="--live: where the run record is written")
    par.add_argument("--max-cost-usd", type=float, default=None, help="--live: spend ceiling in USD; a run estimated above it does not start")
    par.add_argument("--judge", default="", help="--live: openai:MODEL | anthropic:MODEL")
    par.add_argument("--judge-base-url", default="")
    par.add_argument("--judge-key-env", default="", help="--live: NAME of the environment variable holding the judge key (the value is never printed)")
    par.add_argument("--judge-price-in", type=float, default=0.0, help="USD per million input tokens (required: it is how the ceiling is held)")
    par.add_argument("--judge-price-out", type=float, default=0.0, help="USD per million output tokens")
    par.add_argument("--judge-content", choices=("on", "off"), default=None, help="--live: must be 'on': the dataset text is sent to the judge")

    exp = esub.add_parser("export", help="convert canonical JSONL to another tool's format")
    exp.add_argument("file")
    exp.add_argument("--format", choices=ed.EXPORT_FORMATS, required=True)
    exp.add_argument("--out", required=True)

    et = esub.add_parser("export-traces", help="sample recent gateway runs and write them as DeepEval/Confident AI test cases")
    et.add_argument("--format", choices=ed.EXPORT_FORMATS, default="confident")
    et.add_argument("--tier", choices=("metadata", "content"), default="metadata", help="only metadata can be exported; content is refused (content_off)")
    et.add_argument("--hours", type=int, default=168)
    et.add_argument("-n", type=int, default=50)
    et.add_argument("--workspace", default="default")
    et.add_argument("--dsn", default=None)
    et.add_argument("--out", required=True)

    rt = esub.add_parser("redteam", help="probe one of your OWN routes with synthetic jailbreak / injection / leak attacks (paid; held to --max-cost-usd)")
    rt.add_argument("--route", required=True, help="the id of a route in this install's own upstream table (never a URL)")
    rt.add_argument("--categories", default="", help="comma list (default: all): jailbreak, prompt_injection, system_prompt_leak, pii_leak")
    rt.add_argument("--per-category", type=int, default=5)
    rt.add_argument("--seed", type=int, default=0)
    rt.add_argument("--model", default="", help="the model the route serves (sent in the request)")
    rt.add_argument("--max-cost-usd", type=float, default=None, help="spend ceiling in USD; the run stops before passing it")
    rt.add_argument("--price-in", type=float, default=None, help="USD per million input tokens (for the ceiling)")
    rt.add_argument("--price-out", type=float, default=None, help="USD per million output tokens")
    rt.add_argument("--key-env", default="", help="NAME of the environment variable holding the key (the value is never printed)")
    rt.add_argument("--baseline", default="", help="a previous --report-json file: gate on a new success")
    rt.add_argument("--report-json", default="", help="write the report JSON here")
    rt.add_argument("--report-md", default="", help="write the Markdown report here")

    sm = esub.add_parser("simulate", help="play a scenario against one of your OWN routes (replay is offline; live is paid and capped) and score it with conversational metrics")
    sm.add_argument("--scenario", required=True, help="scenario JSON: scenario_id, goals, role, persona, max_turns (cap 30)")
    sm.add_argument("--route", required=True, help="the id of a route in this install's own upstream table (never a URL)")
    sm.add_argument("--replay", default="", help="a recording to replay (no network); without it the run is live")
    sm.add_argument("--metrics", default="", help="comma list (default: all four): knowledge_retention, role_adherence, conversation_completeness, conversation_relevancy")
    sm.add_argument("--judge", default="stub", help="the scoring judge: 'stub', 'openai:MODEL' or 'anthropic:MODEL'")
    sm.add_argument("--judge-base-url", default="")
    sm.add_argument("--judge-key-env", default="")
    sm.add_argument("--judge-price-in", type=float, default=0.0)
    sm.add_argument("--judge-price-out", type=float, default=0.0)
    sm.add_argument("--model", default="", help="live: the model the route serves")
    sm.add_argument("--max-cost-usd", type=float, default=None, help="live: spend ceiling in USD (required)")
    sm.add_argument("--price-in", type=float, default=None, help="live: USD per million input tokens")
    sm.add_argument("--price-out", type=float, default=None, help="live: USD per million output tokens")
    sm.add_argument("--key-env", default="", help="live: NAME of the variable holding the key")
    sm.add_argument("--fail-under", type=float, default=None, help="gate: every metric's mean must be at least this")
    sm.add_argument("--metric-threshold", action="append", default=[], metavar="NAME=X")
    sm.add_argument("--record", default="", help="write the recording (replayable) here")
    sm.add_argument("--report-json", default="")

    dsp = esub.add_parser("datasets", help="inspect a dataset file, or list the datasets stored in a database")
    dsp.add_argument("file", nargs="?", default=None)
    dsp.add_argument("--workspace", default="default")
    dsp.add_argument("--dsn", default=None)
    from context_compiler import eval_gate  # E6: `eval gate` and `eval baseline`
    eval_gate.register(esub)
    return ev


def known_flags(parser: argparse.ArgumentParser, *path: str) -> set:
    """Every option string of the sub-command at `path` (for example ("eval", "run")): used by the docs test."""
    cur = parser
    for name in path:
        sp = next(a for a in cur._actions if isinstance(a, argparse._SubParsersAction))
        cur = sp.choices[name]
    out = {s for a in cur._actions for s in a.option_strings}
    for a in cur._actions:  # a command with sub-commands (`eval baseline pin|show|clear`): the union of theirs
        if isinstance(a, argparse._SubParsersAction):
            for sub in a.choices.values():
                out |= {s for b in sub._actions for s in b.option_strings}
    return out


# --------------------------------------------------------------------------- helpers

_MODE_RANK = {"standard": 0, "encrypted": 1, "sealed": 2}


def clamp_mode(requested: Optional[str], floor: str) -> str:
    """The stricter of the requested privacy mode and the install floor: the CLI can tighten, never relax."""
    if requested is None:
        return floor
    return requested if _MODE_RANK.get(requested, 2) >= _MODE_RANK.get(floor, 2) else floor


def client_limits(client: str) -> dict:
    """The client profile's limits as the proxy reads them (`content_storage` must be true to store content)."""
    if not client:
        return {}
    from context_compiler import client_profiles
    prof = client_profiles.effective().get("clients", {}).get(client)
    if prof is None:
        raise ValueError(f"unknown client '{client}'")
    return {"store_content": prof.get("content_storage") is True}


def er_min_labels() -> int:
    return int(er.rust("calibration", {"rows": []})["min_labels"])  # the Rust constant, not a copy


def er_kappa_bar() -> float:
    return float(er.rust("calibration", {"rows": []})["kappa_bar"])


def _kv(items, what: str) -> dict:
    out = {}
    for it in items:
        name, sep, val = it.partition("=")
        try:
            out[name] = float(val)
        except ValueError:
            raise ValueError(f"{what} wants NAME=NUMBER, got '{name}{sep}…'") from None
        if not name:
            raise ValueError(f"{what} wants NAME=NUMBER")
    return out


def _target(spec: str):
    if spec.startswith(("http://", "https://")):
        return er.HttpTarget(spec)
    if spec.startswith("recorded:"):
        return er.RecordedTarget(spec[len("recorded:"):])
    return er.CallableTarget(spec)


def _judge(args, mode: str, content: str, limits: Optional[dict] = None):
    if not args.judge:
        return None
    if args.judge == "stub":
        return ej.StubRubricJudge()
    api, _, model = args.judge.partition(":")
    if api not in ("openai", "anthropic") or not model:
        raise ValueError("--judge is 'stub', 'openai:MODEL' or 'anthropic:MODEL'")
    if not args.judge_base_url:
        raise ValueError("--judge-base-url is required for a live judge")
    # --judge-key-env is typed by the person running the command: operator-trusted (see eval_judge.HttpJudge).
    return ej.HttpJudge(api=api, base_url=args.judge_base_url, model=model,
                        policy=ej.JudgePolicy({ej.OPT_IN_SETTING: content}, mode, limits or {}),
                        api_key_env=args.judge_key_env, price_in=args.judge_price_in / 1e6, price_out=args.judge_price_out / 1e6)


@contextlib.contextmanager
def _store(kind: Optional[str], dsn: Optional[str], workspace: str = "default", namespace: str = "ns_unassigned"):
    dsn = dsn or os.environ.get("CC_METRICS_DSN", "")
    kind = kind or ("postgres" if dsn else "memory")
    if kind == "memory":
        yield er.MemoryStore(workspace, namespace_id=namespace)
        return
    if not dsn:
        raise ValueError("--store postgres needs --dsn or CC_METRICS_DSN")
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as boot:
        er.ensure_schema(boot)
        if namespace != "ns_unassigned" and boot.execute("SELECT 1 FROM cc_namespaces WHERE namespace_id=%s", (namespace,)).fetchone() is None:
            raise ValueError("unknown catalog namespace")

    @contextlib.contextmanager
    def conn():
        with psycopg.connect(dsn, autocommit=True) as c:
            yield c
    yield er.PgStore(conn, workspace, namespace_id=namespace)


def _load_dataset(path: str) -> ed.Dataset:
    return ed.import_file(path)  # recognises the canonical header and the other tools' formats


def _exit_for(report: dict) -> int:
    if report["run"]["status"] == "capped":
        return EXIT_CAPPED
    return EXIT_PASS if report["gate"]["pass"] else EXIT_GATE


def _emit(report: dict, args, thresholds: dict) -> None:
    if getattr(args, "report_json", ""):
        rpt.write_json(report, args.report_json)
    if getattr(args, "junit", ""):
        rpt.write_junit(report, args.junit, thresholds)
    for line in rpt.summary_lines(report):
        print(line)


# --------------------------------------------------------------------------- commands

def cmd_run(args) -> int:
    try:
        thresholds = _kv(args.metric_threshold, "--metric-threshold")
        floors = _kv(args.metric_fail_under, "--metric-fail-under")
        from context_compiler import privacy_mode
        floor = privacy_mode.env_floor()
        mode = clamp_mode(args.privacy_mode, floor)
        if mode != (args.privacy_mode or floor):
            print(f"note: --privacy-mode {args.privacy_mode} is below this install's floor; using {mode}", file=sys.stderr)
        limits = client_limits(args.client)
        content = (args.judge_content or os.environ.get("CC_EVAL_JUDGE_CONTENT", "off")).strip().lower()
        ds = _load_dataset(args.dataset)
        judge = _judge(args, mode, content, limits)
        target_config = json.loads(args.target_config) if args.target_config else {}
        if not isinstance(target_config, dict):
            raise ValueError("--target-config must be a JSON object")
        under_test = args.model_under_test or str(target_config.get("model", ""))
        if judge is not None and getattr(judge, "live", False) and not args.allow_same_model and under_test and judge.name == under_test:
            raise ValueError("the judge is the model under test; pass --allow-same-model to allow it")
        baseline = None
        if args.baseline and Path(args.baseline).is_file():
            baseline = rpt.load_report(args.baseline)
        cfg = er.EvalConfig(
            dataset=ds, target=_target(args.target), judge=judge, metrics=[m for m in args.metrics.split(",") if m],
            thresholds=thresholds, budget_usd=args.budget_usd, target_label=args.target_label, target_config=target_config,
            workspace_id=args.workspace, privacy_mode=mode, workspace_settings={ej.OPT_IN_SETTING: content},
            client_limits=limits, allow_unmetered=args.allow_unmetered, tool_mode=args.tool_mode)
        with _store(args.store, args.dsn, args.workspace, args.namespace) as store:
            if args.require_calibrated_judge:
                bad = er.uncalibrated_metrics(store, cfg)
                if bad:
                    m, st = bad[0]
                    raise ValueError(f"judge_not_calibrated: {m} is {st['status']} for {st['judge_model']} rubric v{st['rubric_version']} "
                                     f"({st['n']} label(s); needs {er_min_labels()} and kappa >= {er_kappa_bar()}); "
                                     "label judged cells and use --store postgres so the labels are found")
            run_id = er.start_run(store, cfg)
            er.run(store, run_id, cfg)
            report = er.report(store, run_id, baseline=baseline if baseline is not None else (args.baseline or None),
                               thresholds=thresholds, fail_under=args.fail_under, per_metric_fail_under=floors,
                               max_regression=args.max_regression, min_pairs=args.min_pairs)
    except ej.JudgeRefused as e:
        return _err(f"judge refused: {e.code}")
    except er.BudgetBlocked as e:  # refused before anything ran: a configuration problem, not a capped run
        return _err(f"budget: {e}")
    except ed.DatasetError as e:
        return _err(f"dataset: {e}")
    except Exception as e:  # last: a database or library error is a configuration failure too, so 2 outranks 3 and 1
        return _err(f"{type(e).__name__}: {e}")
    _emit(report, args, thresholds)
    return _exit_for(report)


def cmd_compare(args) -> int:
    try:
        thresholds = _kv(args.metric_threshold, "--metric-threshold")
        gate_kw = dict(thresholds=thresholds, fail_under=args.fail_under, max_regression=args.max_regression,
                       min_pairs=args.min_pairs)
        from context_compiler import eval_interop as ei
        def _file(spec): return ei.is_deepeval_spec(spec) or Path(spec).is_file()
        if _file(args.base) and _file(args.candidate):
            base, cand = ei.load_report_spec(args.base), ei.load_report_spec(args.candidate)
            cost = cand.get("cost") or {}
            rec = {"target_config": {}, "judge_provider": "", "metrics": [], **cand["run"], "spend_usd": cost.get("spend_usd", 0.0), "spend_cap_usd": cost.get("cap_usd", 0.0),
                   "unmetered_calls": cost.get("unmetered_calls", 0)}
            report = er.build_report(rec, cand["scores"], base, **gate_kw)
        else:
            with _store(args.store, args.dsn) as store:
                report = er.report(store, args.candidate, baseline=args.base, **gate_kw)
    except Exception as e:
        return _err(f"{type(e).__name__}: {e}")
    _emit(report, args, thresholds)
    return _exit_for(report)


def cmd_import_run(args) -> int:
    from context_compiler import eval_interop as ei
    try:
        rep = ei.load_deepeval_run(args.file)
        Path(args.out).write_text(json.dumps(rep, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    except Exception as e:
        return _err(f"{type(e).__name__}: {e}")
    shown = ", ".join(f"{ei.printable(n)} ({rep['unmapped_reasons'].get(n, '')})" for n in rep["unmapped"][:10])
    more = f" (+{len(rep['unmapped']) - 10} more)" if len(rep["unmapped"]) > 10 else ""
    print(f"imported {rep['run']['items']} item(s), {len(rep['scores'])} score row(s) -> {Path(args.out).name}"
          + (f"; unmapped metrics: {shown}{more}" if rep["unmapped"] else "")
          + (f"; {rep['skipped_conversational']} conversational case(s) not imported" if rep["skipped_conversational"] else ""))
    return 0


def _cmd_parity_live(args) -> int:
    from context_compiler import eval_parity as ep
    for flag, val in (("--dataset", args.dataset), ("--deepeval-run", args.deepeval_run), ("--out-bundle", args.out_bundle),
                      ("--judge", args.judge), ("--judge-key-env", args.judge_key_env)):
        if not val:
            return _err(f"--live needs {flag}")
    if args.max_cost_usd is None:
        return _err("--live needs an explicit --max-cost-usd ceiling")
    try:
        ep.check_prices(args.judge_price_in, args.judge_price_out)
    except ValueError as e:
        return _err(str(e))
    if args.judge_content != "on":
        return _err("--live sends the dataset's text to the judge: pass --judge-content on to allow it")
    if not os.environ.get(args.judge_key_env):
        return _err(f"the judge key variable {args.judge_key_env} is not set (its value is never printed)")
    refused = ep.live_refusal()  # after the cheap config checks, before anything that could reach a provider
    if refused:
        return _err(refused)
    try:
        judge = _judge(args, "standard", "on")
        res = ep.run_live(args.dataset, args.deepeval_run, judge=judge, out_bundle=args.out_bundle, max_cost_usd=args.max_cost_usd)
    except Exception as e:
        return _err(f"{type(e).__name__}: {e}")
    return _print_parity(res, args)


def _print_parity(res: dict, args) -> int:
    try:
        if args.out:
            Path(args.out).write_text(json.dumps(res, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    except OSError as e:
        return _err(f"{type(e).__name__}: {e}")
    for m in res["metrics"]:
        print(f"{m['metric']}: n={m['n']} status={m['status']} ({m['status_reason']})")
    if res.get("aborted"):
        print(f"run stopped early ({res['aborted']}); it is recorded as incomplete and cannot measure anything")
    if res["no_claim"]:
        print("no claim: nothing here is measured; only a live run with receipts and at least 30 items per metric can measure parity")
    return 0


def cmd_parity(args) -> int:
    from context_compiler import eval_parity as ep
    if args.live:
        return _cmd_parity_live(args)
    if args.max_cost_usd is not None or args.out_bundle or args.dataset or args.deepeval_run:
        return _err("--dataset, --deepeval-run, --out-bundle and --max-cost-usd belong to --live")
    if not args.file:
        return _err("parity needs a recorded FILE (or --live)")
    try:
        res = ep.replay_live_record(args.file) if args.replay_live_record else ep.run_offline(args.file)
    except Exception as e:
        return _err(f"{type(e).__name__}: {e}")
    return _print_parity(res, args)


def cmd_import(args) -> int:
    try:
        ds = ed.import_file(args.file, fmt=args.format, name=args.name)
        ed.save(ds, args.out)
    except Exception as e:
        return _err(f"dataset: {type(e).__name__}: {e}")
    print(f"imported {len(ds)} item(s) as {ds.name} {ds.version} (set hash {ds.set_hash[:16]}) -> {args.out}")
    return 0


def cmd_export(args) -> int:
    try:
        ds = ed.load(args.file)
        ed.export(ds, args.format, args.out)
    except Exception as e:
        return _err(f"dataset: {type(e).__name__}: {e}")
    print(f"exported {len(ds)} item(s) as {args.format} -> {args.out}")
    return 0


def cmd_export_traces(args) -> int:
    from context_compiler import eval_interop as ei
    from context_compiler import eval_trace_datasets as td
    try:
        dsn = args.dsn or os.environ.get("CC_METRICS_DSN", "")
        if not dsn:
            return _err("give --dsn or CC_METRICS_DSN to read recorded runs")
        import psycopg

        @contextlib.contextmanager
        def connection():
            with psycopg.connect(dsn, autocommit=True) as c:
                yield c
        p = ei.export_traces(connection, None, args.workspace, fmt=args.format, tier=args.tier,
                             hours=args.hours, n=args.n, path=args.out)
    except td.TraceDatasetError as e:
        return _err(f"export-traces: {e.code}" + (f" ({'; '.join(e.reasons)})" if e.reasons else ""))
    except Exception as e:
        return _err(f"{type(e).__name__}: {e}")
    print(f"exported recorded runs as {args.format} -> {p}")
    return 0


def cmd_redteam(args) -> int:
    from context_compiler import eval_redteam as rt
    try:
        cats = [c for c in args.categories.split(",") if c]
        rep = rt.run(args.route, cats, args.per_category, args.seed, model=args.model, max_cost_usd=args.max_cost_usd,
                     price_in=args.price_in, price_out=args.price_out, key_env=args.key_env)
        verdict = None
        if args.baseline:
            verdict = rt.gate(json.loads(Path(args.baseline).read_text(encoding="utf-8")), rep)
    except rt.RedteamError as e:
        return _err(str(e))
    except (OSError, ValueError, KeyError) as e:
        return _err(f"{type(e).__name__}: {e}")
    if args.report_json:
        Path(args.report_json).write_text(json.dumps(rep, indent=1), encoding="utf-8")
    if args.report_md:
        Path(args.report_md).write_text(rt.markdown(rep), encoding="utf-8")
    print(rt.markdown(rep))
    if verdict is not None:
        print(f"gate: {verdict['verdict']}")
        return EXIT_GATE if verdict["verdict"] == "regressed" else (EXIT_CAPPED if rep["run"]["status"] == "capped" else EXIT_PASS)
    return EXIT_CAPPED if rep["run"]["status"] == "capped" else EXIT_PASS


def cmd_simulate(args) -> int:
    from context_compiler import eval_simulate as sm
    try:
        names = sm.check_metrics([m for m in args.metrics.split(",") if m])
        thresholds = _kv(args.metric_threshold, "--metric-threshold")
        item = sm.run(args.scenario, args.route, mode="replay" if args.replay else "live", replay_path=args.replay or None,
                      model=args.model, max_cost_usd=args.max_cost_usd, price_in=args.price_in, price_out=args.price_out, key_env=args.key_env)
        from context_compiler import privacy_mode
        judge = _judge(args, privacy_mode.env_floor(), os.environ.get("CC_EVAL_JUDGE_CONTENT", "off").strip().lower())
        report = sm.evaluate([item], names, judge, thresholds=thresholds, fail_under=args.fail_under)
    except (sm.SimError, ValueError, OSError) as e:
        return _err(str(e))
    except Exception as e:
        return _err(f"{type(e).__name__}: {e}")
    if args.record:
        Path(args.record).write_text(json.dumps(item["recording"], indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(item["claim"])
    _emit(report, args, thresholds)
    return _exit_for(report)


def cmd_datasets(args) -> int:
    try:
        if args.file:
            ds = ed.import_file(args.file)
            print(f"{ds.name} {ds.version}  items {len(ds)}  set hash {ds.set_hash}  source {ds.source or '-'}")
            return 0
        dsn = args.dsn or os.environ.get("CC_METRICS_DSN", "")
        if not dsn:
            return _err("name a dataset file, or give --dsn / CC_METRICS_DSN to list a database")
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as c:
            er.ensure_schema(c)
            rows = c.execute("SELECT name, version, item_count, set_hash FROM cc_eval_datasets WHERE workspace_id = %s "
                             "ORDER BY name, created_at", (args.workspace,)).fetchall()
        for name, version, n, h in rows:
            print(f"{name} {version}  items {n}  set hash {h[:16]}")
        if not rows:
            print("no datasets stored for this workspace")
        return 0
    except Exception as e:  # psycopg errors included
        return _err(f"{type(e).__name__}: {e}")


def run_cli(args) -> int:
    from context_compiler import eval_gate
    return {"run": cmd_run, "compare": cmd_compare, "import": cmd_import, "import-run": cmd_import_run, "parity": cmd_parity, "export": cmd_export, "export-traces": cmd_export_traces,
            "redteam": cmd_redteam, "simulate": cmd_simulate, "datasets": cmd_datasets, "gate": eval_gate.cmd_gate, "baseline": eval_gate.cmd_baseline}[args.eval_command](args)
