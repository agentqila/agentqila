"""The experiment that decides whether stale-result truncation (CC_STALE_TRUNCATE) may ever be enabled.

Runs two arms on the SYNTHETIC session set (session-v2, multi-turn Messages conversations with tool results): ORIGINAL
(the conversation as is) and STALE_TRUNCATE (the real Rust step applied: forced cold cache, threshold 2 KB, last 4
assistant turns kept). Each task is sampled k times per arm; the noise floor comes from the repeats of the ORIGINAL arm.

No key inside. Real runs read, exactly like the harness:
  CC_QUALITY_ANTHROPIC_KEY            the harness key
  CC_QUALITY_MODEL_<FAM>              model id for the family (FAM = HAIKU or SONNET)
  CC_QUALITY_PRICE_<FAM>_IN / _OUT    USD per million input / output tokens
  (optional) CC_QUALITY_RUN_CAP_USD   per-run limit of the harness budget (default 5)

Usage:  python scripts/quality_session_experiment.py --family haiku --k 3 --cap-usd 1.0 --set session-v2 --out result.json
        add --dry-run for the offline stub model (no key, no network, no cost); --per-family N runs the first N tasks of
        each family only (cheaper, less power).

Prints ONLY counts, rates, costs and verdicts per family and arm (never prompts, answers or keys) and writes the same
to --out. The store is in memory: nothing is resumed and nothing is written to any database. The expected cost is
estimated and printed before any call; the run is refused if it exceeds --cap-usd, and the harness stops before any
call that could pass the cap. Exit 0 when done, 2 when refused or not configured.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

from context_compiler import quality_ab as qa  # noqa: E402
from context_compiler import quality_session as qs  # noqa: E402

ARM_NAMES = {qa.ORIGINAL: "ORIGINAL", qs.ARM: "STALE_TRUNCATE"}
CHARS_PER_TOKEN = 3.0      # measured on Haiku: 3.5 under-estimated input tokens by ~15%
OUT_TOKENS_PER_CALL = 300   # measured: a reasoning model spends ~250 tokens thinking before a one-value answer; max_tokens is 2048
SETS = {"session-v2": qs}


class FreeStub(qa.StubModel):
    """The offline stub with no cost: a dry run spends nothing, so its report shows zero dollars."""

    def complete(self, prompt: str, **kw) -> qa.Reply:
        r = super().complete(prompt, **kw)
        r.cost_usd = 0.0
        return r


def _tokens(prompt: str) -> int:
    return int(len(qa.session_text(prompt)) / CHARS_PER_TOKEN) + 50


def estimate(tasks: list, k: int, price_in: float, price_out: float) -> dict:
    """Expected spend: every task sampled k times in both arms, the STALE_TRUNCATE prompt measured by really applying
    the Rust step. Prices are USD per token."""
    t_orig = sum(_tokens(g.prompt) for g in tasks)
    t_stale = sum(_tokens(qs.session_compress(g.prompt, qs.ARM)[0]) for g in tasks)
    calls = 2 * k * len(tasks)
    return {"tasks": len(tasks), "calls": calls, "input_tokens_original": t_orig * k, "input_tokens_stale": t_stale * k,
            "usd": round((t_orig + t_stale) * k * price_in + calls * OUT_TOKENS_PER_CALL * price_out, 4)}


def _arm_stats(rows: list) -> dict:
    n = len(rows)
    scored = [r for r in rows if r["score"] is not None]
    return {"calls": n, "pass_rate": round(sum(r["score"] for r in scored) / len(scored), 4) if scored else None,
            "avg_input_tokens": round(sum(r["tokens_in"] for r in rows) / n, 1) if n else 0,
            "cost_usd": round(sum(r["cost_usd"] or 0.0 for r in rows), 6)}


def report(store, run_id: str, meta: dict) -> dict:
    """Counts, rates, costs and verdicts only, per family and for all tasks."""
    res = store.results_of(run_id)
    kinds = {g.task_id: g.kind for g in store.list_goldens()}
    rep = qa.run_report(store, run_id)
    summ = {(lv["level"]): lv for lv in rep["summary"]["levels"]}.get(qs.ARM, {})
    by_kind = {g["kind"]: g for g in summ.get("by_kind", [])}
    fams = sorted({kinds[t] for (t, _, _) in res})
    out = {"families": {}}
    for scope in fams + ["ALL"]:
        sel = [(k, r) for k, r in res.items() if scope == "ALL" or kinds[k[0]] == scope]
        arms = {ARM_NAMES[lv]: _arm_stats([r for k, r in sel if k[1] == lv]) for lv in (qa.ORIGINAL, qs.ARM)}
        cuts = {"tasks_with_cuts": 0, "blocks_cut": 0, "bytes_before": 0, "bytes_after": 0}
        seen = set()
        for k, r in sel:
            if k[1] != qs.ARM or k[0] in seen:
                continue
            seen.add(k[0])
            p = (r.get("passes") or "").split(":")
            if len(p) == 5 and p[1] == "applied":
                cuts["tasks_with_cuts"] += 1
                cuts["blocks_cut"] += int(p[2])
                cuts["bytes_before"] += int(p[3])
                cuts["bytes_after"] += int(p[4])
        g = summ if scope == "ALL" else by_kind.get(scope, {})
        orig_scores: dict = {}
        for (t, lv, _), r in sel:
            if lv == qa.ORIGINAL and r["score"] is not None:
                orig_scores.setdefault(t, []).append(r["score"])
        nz = qa.rust("noise", {"rows": [{"task_id": t, "samples": v} for t, v in sorted(orig_scores.items())]})
        out["families"][scope] = {
            "tasks": len({k[0] for k, _ in sel}), "arms": arms, "cuts": cuts,
            "noise_original": {"measured": nz["measured"], "flip_rate": nz["flip_rate"],
                               "mean_task_sd_points": nz["mean_task_sd_points"], "label": nz["label"]},
            "delta_points": g.get("mean_delta_points"), "ci_95": [g.get("ci_low"), g.get("ci_high")],
            "noise_points": g.get("noise_points") if g.get("noise_measured") else "not measured (k=1)",
            "noise_band_points": g.get("noise_band_points"), "verdict": g.get("verdict"),
            "min_detectable_loss_points": g.get("min_detectable_loss_points"), "power_note": g.get("power_note")}
    out.update(meta)
    return out


def _print(out: dict) -> None:
    print(f"{out['label']}")
    print(f"family={out['family']} model={out['model']} k={out['k']} tasks={out['tasks']} status={out['run']['status']} "
          f"spend_usd={out['run']['spend_usd']} cap_usd={out['cap_usd']} expected_usd={out['estimate']['usd']}")
    for fam, f in out["families"].items():
        o, s = f["arms"]["ORIGINAL"], f["arms"]["STALE_TRUNCATE"]
        print(f"[{fam}] tasks={f['tasks']} ORIGINAL pass={o['pass_rate']} tok={o['avg_input_tokens']} cost={o['cost_usd']} | "
              f"STALE_TRUNCATE pass={s['pass_rate']} tok={s['avg_input_tokens']} cost={s['cost_usd']} cut_blocks={f['cuts']['blocks_cut']} | "
              f"delta={f['delta_points']} noise={f['noise_points']} flip={f['noise_original']['flip_rate']} verdict={f['verdict']}")
    print(out["families"]["ALL"]["power_note"] or "")


def main(argv=None, env=None, model=None) -> int:
    """`model`: a provider to use instead of building one (tests inject a priced offline provider with a `_price`)."""
    env = dict(os.environ if env is None else env)
    ap = argparse.ArgumentParser(prog="quality_session_experiment")
    ap.add_argument("--family", choices=sorted(qa.FAMILIES), default="haiku")
    ap.add_argument("--k", type=int, default=3, help="samples per task and arm (>= 2 measures the noise floor)")
    ap.add_argument("--cap-usd", type=float, default=1.0)
    ap.add_argument("--set", dest="golden_set", choices=sorted(SETS), default="session-v2")
    ap.add_argument("--out", default="result.json")
    ap.add_argument("--dry-run", action="store_true", help="offline stub model: no key, no network, no cost")
    ap.add_argument("--per-family", type=int, default=None, help="only the first N tasks of each family")
    ap.add_argument("--families", default="", help="comma list of families to run (e.g. session_recent,session_old_middle)")
    ap.add_argument("--log", default="", help="append one counts-only JSON line per call here as the run goes")
    ap.add_argument("--progress-every", type=int, default=10, help="print a progress line to stderr every N calls")
    a = ap.parse_args(argv)
    if not 1 <= a.k <= 10:
        print("--k must be between 1 and 10", file=sys.stderr)
        return 2
    fams = tuple(x for x in a.families.split(",") if x) or None
    tasks = SETS[a.golden_set].load(families=fams, per_family=a.per_family)
    store = qa.MemoryStore()
    for g in tasks:
        store.add_golden(g)
    injected = model is not None
    if injected:
        p_in, p_out = model._price
        cap = qa.plan_cap(store, a.cap_usd, env)
    elif a.dry_run:
        model = FreeStub()
        fam_cfg = qa._family_config(a.family, env)
        p_in, p_out = (fam_cfg["price_in"], fam_cfg["price_out"]) if fam_cfg else (0.0, 0.0)
        cap = 1e9   # the stub is free: nothing to cap (the printed cap is still the one asked for)
    else:
        try:
            model, _ = qa.providers_from_env(a.family, False, env)
            p_in, p_out = model._price
            cap = qa.plan_cap(store, a.cap_usd, env)
        except (ValueError, qa.BudgetBlocked) as e:
            print(f"refused: {e}", file=sys.stderr)
            return 2
    est = estimate(tasks, a.k, p_in, p_out)
    print(f"expected cost: ${est['usd']} for {est['calls']} calls ({est['input_tokens_original'] + est['input_tokens_stale']} "
          f"input tokens est.), cap ${a.cap_usd if a.dry_run and not injected else cap}")
    if (not a.dry_run or injected) and est["usd"] > cap:
        print(f"refused: expected cost ${est['usd']} exceeds the cap ${cap}; lower --k, use --per-family, or raise --cap-usd",
              file=sys.stderr)
        return 2
    cfg = qa.RunConfig(model=model, levels=(qs.ARM,), k=a.k, spend_cap_usd=cap, compress=qs.session_compress, cbe=None,
                       reserve=lambda text: _tokens(text) * p_in + OUT_TOKENS_PER_CALL * p_out)
    log_f = open(a.log, "a", encoding="utf-8") if a.log else None
    t_start = time.time()

    def progress(ev: dict) -> None:
        if log_f is not None:
            log_f.write(json.dumps(ev) + chr(10))
            log_f.flush()
        if a.progress_every and ev["calls"] % a.progress_every == 0:
            print(f"[{round(time.time() - t_start)}s] calls={ev['calls']} spend=${ev['spend_usd']:.4f} "
                  f"last_latency_ms={round(ev['latency_ms'])} task={ev['task']} arm={ev['arm']}", file=sys.stderr, flush=True)
    cfg.progress = progress
    rid = qa.start_run(store, cfg)
    result = qa.run_harness(store, rid, tasks, cfg)
    if log_f is not None:
        log_f.close()
    meta = {"label": "SYNTHETIC session-v2, " + ("offline stub model: proves the harness, says nothing about a real model"
                                                  if a.dry_run else "measured on the model named"),
            "set": a.golden_set, "family": a.family, "model": model.name, "k": a.k, "tasks": len(tasks), "cap_usd": a.cap_usd if a.dry_run else cap,
            "dry_run": a.dry_run, "estimate": est,
            "run": {"status": result["status"], "spend_usd": round(result["spend_usd"], 6), "calls": result["calls"]}}
    out = report(store, rid, meta)
    _print(out)
    Path(a.out).write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
