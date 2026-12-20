"""The compression-matrix experiment: savings AND quality per (content type x technique) on the SYNTHETIC set matrix-v1.

Phase 0 (calibration): the ORIGINAL arm only, one sample per task, to see whether each content type's task set sits in the 85-95
percent band. It PROPOSES difficulty knobs (a knobs file for `python -m context_compiler.matrix_tasks write --knobs`); it never
changes a set itself.
Phase 1 (screening): per cell, the technique arm against ORIGINAL (k samples) on the same tasks, plus the positive control N0
(the needed span deleted) per type. Per cell: token and cost-weighted saving, paired quality delta with a 95 percent interval,
noise, the Rust power note, verdict and the recommended default (always_on / opt_in / shadow_only / never).

No key inside. A real run reads, exactly like the harness and quality_session_experiment.py:
  CC_QUALITY_ANTHROPIC_KEY            the harness key
  CC_QUALITY_MODEL_<FAM>              model id for the family (FAM = HAIKU or SONNET)
  CC_QUALITY_PRICE_<FAM>_IN / _OUT    USD per million input / output tokens
  (optional) CC_QUALITY_RUN_CAP_USD   per-run limit of the harness budget (default 5)

Usage: python scripts/quality_matrix_experiment.py --family haiku --phase 0 --cap-usd 0.6 --out phase0.json
       python scripts/quality_matrix_experiment.py --family haiku --phase 1 --cells all-first --k 3 --cap-usd 4.5 --out phase1.json
       add --dry-run for the offline stub model (no key, no network, no cost); --cells takes all-first, all, or a list like J1:Z1,L1:Z3.

Prints ONLY counts, rates, costs and verdicts (never prompts, answers or keys) and writes the same to --out and a README table
beside it. The expected cost is estimated first and the run is refused above --cap-usd; the harness stops before any call that could
pass the cap. A prompt identical to the ORIGINAL one (the technique changed nothing) is not sent again: its answer is reused.
Exit 0 when done, 2 when refused or not configured.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

from context_compiler import matrix_tasks as mt  # noqa: E402
from context_compiler import matrix_techniques as tx  # noqa: E402
from context_compiler import quality_ab as qa  # noqa: E402

# Measured on the first real phase 0 run (Haiku, 504 calls, matrix-v1, ORIGINAL arm): the single 3.0 chars per token of the
# session script was 35 percent too optimistic for these tool outputs (measured 2.2 overall) and the cost estimate came out 29
# percent low. Tokenisation differs a lot by content: logs, tables and JSON cost more tokens per character than prose or HTML.
# Fitted per type from the counts-only fixture python/tests/fixtures/matrix_phase0_measured.json (a test holds the estimator to it).
TYPE_CHARS_PER_TOKEN = {"J1": 2.32, "J2": 2.14, "H1": 2.98, "L1": 1.73, "L2": 1.84, "T1": 2.25, "C1": 2.39, "G1": 2.07, "D1": 1.94,
                        "B1": 1.67, "P1": 3.57, "P2": 3.61, "K1": 2.09}
TYPE_OUT_TOKENS = {"J1": 814, "J2": 361, "H1": 150, "L1": 249, "L2": 270, "T1": 277, "C1": 137, "G1": 259, "D1": 657, "B1": 246,
                   "P1": 113, "P2": 138, "K1": 228}   # derived from the measured cost less the input cost; a reasoning model thinks before a one-value answer
CHARS_PER_TOKEN = 2.2       # a type without a measurement (the measured overall figure)
OUT_TOKENS_PER_CALL = 300   # likewise (the measured overall figure)
MARGIN = 1.15               # safety margin on every estimate; the cap check and the printed figure both use the estimate WITH margin
PLAN_PRICES = {"haiku": (0.10e-6, 0.50e-6), "sonnet": (2e-6, 10e-6)}   # USD per token, the plan's table (display only for a dry run)
CONTROL = mt.CONTROL


class FreeMatrixStub(mt.MatrixStub):
    """The offline matrix stub with a price tag of zero: a dry run spends nothing."""


class Dedup:
    """Wraps a model: a (prompt, seed) pair seen before is answered from memory at no cost (a technique that changed nothing sends
    the very prompt the ORIGINAL arm already sent)."""

    def __init__(self, inner):
        self._m, self._seen, self.skipped = inner, {}, 0
        self.name, self.family, self.live = inner.name, inner.family, inner.live
        if hasattr(inner, "_price"):
            self._price = inner._price

    def complete(self, prompt: str, *, temperature: float = 0.0, seed: int = 0):
        key = (prompt, seed)
        if key in self._seen:
            self.skipped += 1
            r = self._seen[key]
            return qa.Reply(r.text, r.tokens_in, r.tokens_out, 0.0, 0.0)
        r = self._m.complete(prompt, temperature=temperature, seed=seed)
        self._seen[key] = r
        return r


def _tokens(prompt: str, kind: str = "") -> int:
    return int(len(qa.session_text(prompt)) / TYPE_CHARS_PER_TOKEN.get(kind, CHARS_PER_TOKEN)) + 50


def _out_tokens(kind: str = "") -> int:
    return TYPE_OUT_TOKENS.get(kind, OUT_TOKENS_PER_CALL)


def parse_cells(arg: str) -> list:
    """[(type, technique, code)] from `all-first`, `all` or `J1:Z1,L1:Z3`."""
    s = tx.spec()
    if arg in ("all-first", "all"):
        return tx.cells()
    out = []
    for part in [p for p in arg.split(",") if p]:
        t, _, tech = part.partition(":")
        if t not in s["types"] or tech not in s["techniques"] or tech in ("N0",):
            raise ValueError(f"unknown cell '{part}'")
        out.append((t, tech, s["cells"][t].get(tech, ".")))
    return out


def plan(goldens: list, cells: list, n_full: int, n_cheap: int, n_override: int, k: int, compress, prior: Optional[dict] = None) -> dict:
    """Which tasks and arms each type runs, and the unique calls that will really be sent (identical prompts are sent once;
    a (task, arm, sample) already in `prior`, a previous counts-only log, is not sent again)."""
    prior = prior or {}
    by_type: dict = {}
    for t, tech, code in cells:
        n = n_override or (n_full if code != "c" else n_cheap)
        d = by_type.setdefault(t, {"techs": {}, "tasks": 0})
        d["techs"][tech] = n
        d["tasks"] = max(d["tasks"], n)
    unique, tokens_in, out_tokens, calls = set(), 0, 0, 0
    for t, d in by_type.items():
        tasks = [g for g in goldens if g.kind == t][: d["tasks"]]
        d["task_ids"] = [g.task_id for g in tasks]
        for g in tasks:
            for s in range(k):
                key = (g.prompt, s)
                if key not in unique and (g.task_id, qa.ORIGINAL, s) not in prior:
                    unique.add(key)
                    tokens_in += _tokens(g.prompt, t)
                    out_tokens += _out_tokens(t)
                    calls += 1
            for arm in list(d["techs"]) + [CONTROL]:
                if arm in d["techs"] and d["task_ids"].index(g.task_id) >= d["techs"][arm]:
                    continue
                if (g.task_id, arm, 0) in prior:
                    continue
                text = compress(g.prompt, arm)[0]
                if (text, 0) not in unique:
                    unique.add((text, 0))
                    tokens_in += _tokens(text, t)
                    out_tokens += _out_tokens(t)
                    calls += 1
    return {"by_type": by_type, "calls": calls, "input_tokens": tokens_in, "out_tokens": out_tokens}


def estimate_usd(p: dict, price_in: float, price_out: float, margin: float = 1.0) -> float:
    """Expected spend. margin=1.0 is the bare estimate (compared with measured figures in the tests); the runner uses MARGIN."""
    out = p.get("out_tokens", p["calls"] * OUT_TOKENS_PER_CALL)
    return round((p["input_tokens"] * price_in + out * price_out) * margin, 4)


def _scored(store, rid: str, level: str, ids: list) -> list:
    """The ids that have at least one SCORED result at this level: a call that never ran (a capped run) is not a failure."""
    res = store.results_of(rid)
    have = {t for (t, lv, _), r in res.items() if lv == level and r["score"] is not None}
    return [i for i in ids if i in have]


def _flags(store, rid: str, level: str, ids: list, original: bool) -> list:
    """Per task 0/1: ORIGINAL passes when at least half its samples pass; a technique arm is its single sample."""
    res = store.results_of(rid)
    out = []
    for tid in ids:
        sc = [r["score"] for (t, lv, _), r in res.items() if t == tid and lv == level and r["score"] is not None]
        out.append(1.0 if sc and sum(sc) / len(sc) >= 0.5 else 0.0)
    return out


def _mean_tokens(store, rid: str, level: str, ids: list) -> float:
    res = store.results_of(rid)
    v = [r["tokens_in"] for (t, lv, _), r in res.items() if t in ids and lv == level]
    return sum(v) / len(v) if v else 0.0


def cell_stats(store, rid: str, meta: dict, t: str, tech: str, code: str, ids: list, control: dict) -> dict:
    """All figures of one cell, from the stored results; every number and label comes from the Rust ops."""
    s = tx.spec()
    both = set(_scored(store, rid, qa.ORIGINAL, ids)) & set(_scored(store, rid, tech, ids))
    keep = [i for i in ids if i in both and control[(t, meta[i].family)]["ok"]]
    dropped = sorted({meta[i].family for i in ids if not control[(t, meta[i].family)]["ok"]})
    incomplete = len(ids) - len(both)
    o_flags, c_flags = _flags(store, rid, qa.ORIGINAL, keep, True), _flags(store, rid, tech, keep, False)
    paired = qa.rust("matrix_paired", {"original": o_flags, "compressed": c_flags}) if keep else {"n": 0, "verdict": "unproven", "power_note": "no family passed its positive control"}
    to, tc = _mean_tokens(store, rid, qa.ORIGINAL, keep), _mean_tokens(store, rid, tech, keep)
    saved = round((to - tc) / to * 100, 2) if to else 0.0
    cost = qa.rust("matrix_cost", {"tokens_orig": to, "tokens_comp": tc})
    rows = [r for r in qa.summary_rows(store, rid) if r["task_id"] in set(keep) and r["level"] == tech]
    harness = (qa.rust("summarize", {"tolerance_points": 5.0, "rows": rows})["levels"] or [{}])[0] if rows else {}
    ctl = [control[(t, meta[i].family)]["loss_points"] for i in keep]
    verdict = qa.rust("matrix_cell", {
        "lossless": s["techniques"][tech]["lossless"], "needs_query": bool(s["techniques"][tech].get("needs_query")),
        "harness_verdict": paired.get("verdict", "unproven"), "original_pass_rate": paired.get("original_pass_rate", 0.0),
        "control_loss_points": min(ctl) if ctl else None, "tokens_saved_pct": saved})
    return {"type": t, "technique": tech, "cell": code, "tasks": len(ids), "tasks_scored": len(keep), "tasks_incomplete": incomplete, "discarded_families": dropped,
            "tokens_saved_pct": saved, "cost_saved_pct_fresh": cost["fresh_pct"], "cost_saved_pct_cached_prefix": cost["cached_prefix_pct"],
            "paired": paired, "noise": {"flip_rate": harness.get("flip_rate"), "noise_points": harness.get("noise_points"),
                                        "noise_measured": harness.get("noise_measured", False)},
            "harness_verdict": harness.get("verdict"), "verdict": verdict["verdict"], "default": verdict["default"],
            "verdict_reason": verdict["verdict_reason"], "default_reason": verdict["default_reason"]}


def control_gate(store, rid: str, meta: dict, t: str, ids: list) -> dict:
    """Per (type, family): the loss N0 causes against ORIGINAL on the same tasks, in points, and whether it is at least 80."""
    out = {}
    for fam in sorted({meta[i].family for i in ids}):
        f = [i for i in _scored(store, rid, CONTROL, _scored(store, rid, qa.ORIGINAL, ids)) if meta[i].family == fam]
        o = _flags(store, rid, qa.ORIGINAL, f, True)
        c = _flags(store, rid, CONTROL, f, False)
        loss = round((sum(o) - sum(c)) / len(f) * 100, 1) if f else 0.0
        out[(t, fam)] = {"loss_points": loss, "n": len(f), "ok": bool(f) and loss >= 80.0}
    return out


def calibrate(store, rid: str, meta: dict, t: str, ids: list, knobs: dict, rule: Optional[Callable] = None) -> dict:
    """Pass rate of the ORIGINAL arm over the tasks that were actually SCORED. A family with fewer scored tasks than planned
    (the run was capped before it finished) is 'incomplete': its figures are shown but it gets no difficulty status."""
    done = _scored(store, rid, qa.ORIGINAL, ids)
    o = _flags(store, rid, qa.ORIGINAL, done, True)
    fams = {}
    for fam in sorted({meta[i].family for i in ids}):
        f = [x for i, x in zip(done, o) if meta[i].family == fam]
        fams[fam] = round(sum(f) / len(f), 4) if f else None
    rate = round(sum(o) / len(o), 4) if o else None
    base = {"type": t, "tasks": len(ids), "scored": len(done), "original_pass_rate": rate, "by_family": fams, "knobs": knobs}
    if len(done) < len(ids):
        return {**base, "status": "incomplete", "suggest": {},
                "note": f"only {len(done)} of {len(ids)} tasks were scored (the run stopped early): no difficulty status; "
                        f"finish it with --only-types {t} --resume-log <previous log>"}
    res = qa.rust("matrix_calibrate", {"pass_rate": sum(o) / len(o) if o else 0.0, "n": len(o), "knobs": knobs})
    sug = (rule or propose)(t, res["status"], rate, knobs, fams)
    return {**base, "status": res["status"], "suggest": sug, "note": res["note"]}


def propose(t: str, status: str, rate, knobs: dict, by_family: dict) -> dict:
    """The per-type rule of matrix_tasks.propose_knobs (blind: raise; too hard: hold until the cause is fixed; in band: keep)."""
    return mt.propose_knobs(t, rate, by_family, knobs, TYPE_CHARS_PER_TOKEN.get(t, CHARS_PER_TOKEN))


def load_prior(arg: str) -> dict:
    """{(task, arm, sample): log row} from earlier counts-only logs (comma list); a missing file is ignored. Only scored rows count."""
    out: dict = {}
    for f in [x for x in arg.split(",") if x]:
        pth = Path(f)
        if not pth.exists():
            continue
        for line in pth.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("score") is not None and "task" in e:
                out[(e["task"], e["arm"], e.get("sample", 0))] = e
    return out


def seed_from_prior(store, rid: str, prior: dict, task_ids: set) -> int:
    """Put the earlier calls of these tasks into the run's store as results, at no cost (the harness never recomputes a stored result)."""
    n = 0
    for (tid, arm, sample), e in prior.items():
        if tid in task_ids:
            store.put_result(rid, tid, arm, sample, {"answer": "", "score": e["score"], "detail": "resumed from an earlier log", "tokens_in": e.get("tokens_in", 0),
                                                     "tokens_out": 0, "cost_usd": 0.0, "latency_ms": e.get("latency_ms", 0.0), "passes": "", "cbe_overall": None})
            n += 1
    return n


def _fmt(x, nd=1):
    return "n/a" if x is None else f"{x:.{nd}f}"


def readme(out: dict) -> str:
    stub = out["dry_run"]
    head = ["# Compression matrix: evidence per (content type x technique)", "",
            f"Set `{out['set']['name']}` v{out['set']['version']} (hash `{out['set']['set_hash'][:16]}`), SYNTHETIC, "
            f"phase {out['phase']}, model `{out['model']}`" + (", **offline stub model: this proves the harness, says nothing about a real model**" if stub else "") + ".",
            "Offline harness without tools: a truncation looks worse here than in an agent that can re-run the tool. Counts only; no prompts or answers are stored.", ""]
    if out["phase"] == 0:
        head += ["Calibration: ORIGINAL arm only. The band to hit is 85 to 95 percent.", "",
                 "Only calls that completed are scored. A type with fewer scored tasks than planned is `incomplete`: no status, no knobs.", "",
                 "| type | tasks scored / planned | ORIGINAL pass | status | suggested knobs |", "|---|---|---|---|---|"]
        for r in out["calibration"]:
            head.append(f"| {r['type']} | {r['scored']} / {r['tasks']} | {_fmt(None if r['original_pass_rate'] is None else r['original_pass_rate'] * 100)}% | {r['status']} | {json.dumps(r['suggest'])} |")
        return "\n".join(head) + "\n"
    head += ["| type | technique | n | tokens saved | cost saved (fresh / cached prefix) | quality delta [95% CI] | noise (flip) | min detectable | verdict | default |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for c in out["cells"]:
        p = c["paired"]
        d = "n/a" if p.get("n", 0) == 0 else f"{p['delta_points']:+.1f} [{p['ci_low']:+.1f}, {p['ci_high']:+.1f}]"
        fl = c["noise"]["flip_rate"]
        head.append(f"| {c['type']} | {c['technique']} | {c['tasks_scored']} | {_fmt(c['tokens_saved_pct'])}% | {_fmt(c['cost_saved_pct_fresh'])}% / "
                    f"{_fmt(c['cost_saved_pct_cached_prefix'])}% | {d} | {'not measured' if fl is None else _fmt(fl * 100) + '%'} | "
                    f"{_fmt(p.get('min_detectable_points'))} pt | {c['verdict']} | {c['default']} |")
    head += ["", "Positive controls (the needed span deleted; at least 80 points of loss or the family is discarded):", "",
             "| type | family | n | loss | gate |", "|---|---|---|---|---|"]
    for k, v in out["controls"].items():
        head.append(f"| {k.split('/')[0]} | {k.split('/')[1]} | {v['n']} | {v['loss_points']} pt | {'ok' if v['ok'] else 'DISCARDED'} |")
    return "\n".join(head) + "\n"


def main(argv=None, env=None, model=None) -> int:
    """`model`: a provider to use instead of building one (tests inject a priced offline provider with a `_price`)."""
    env = dict(os.environ if env is None else env)
    ap = argparse.ArgumentParser(prog="quality_matrix_experiment")
    ap.add_argument("--family", choices=sorted(qa.FAMILIES), default="haiku")
    ap.add_argument("--phase", type=int, choices=(0, 1), default=1)
    ap.add_argument("--cells", default="all-first", help="all-first, all, or a list like J1:Z1,L1:Z3")
    ap.add_argument("--types", default="", help="phase 0: comma list of content types (default all)")
    ap.add_argument("--only-types", default="", help="run only these content types (both phases), e.g. K1 to finish a family a capped run left incomplete")
    ap.add_argument("--resume-log", default="", help="comma list of earlier counts-only --log files: every (task, arm, sample) already scored there "
                    "is taken from the log (not sent again, not paid again) and counts in the pass rates")
    ap.add_argument("--n", type=int, default=0, help="tasks per cell (default: 60 for a full cell, 20 for a cheap one; phase 0: 40)")
    ap.add_argument("--n-full", type=int, default=0, help="phase 1: tasks for a full cell (default: the spec's 60)")
    ap.add_argument("--n-cheap", type=int, default=0, help="phase 1: tasks for a cheap check (default: the spec's 20)")
    ap.add_argument("--k", type=int, default=3, help="samples of the ORIGINAL arm per task (compressed arms get one)")
    ap.add_argument("--cap-usd", type=float, default=1.0)
    ap.add_argument("--set", dest="set_file", default="", help="a matrix task file (default: the committed matrix-v1)")
    ap.add_argument("--out", default="matrix-result.json")
    ap.add_argument("--dry-run", action="store_true", help="offline stub model: no key, no network, no cost")
    ap.add_argument("--log", default="", help="append one counts-only JSON line per call here as the run goes")
    ap.add_argument("--progress-every", type=int, default=10, help="print a progress line to stderr every N calls")
    a = ap.parse_args(argv)
    if not 1 <= a.k <= 10:
        print("--k must be between 1 and 10", file=sys.stderr)
        return 2
    s = tx.spec()
    path = Path(a.set_file) if a.set_file else None
    try:
        goldens, meta = mt.load(path)
        doc = json.loads(__import__("gzip").decompress((path or mt.GOLDEN_FILE).read_bytes()))
    except (mt.MatrixFileError, OSError) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    refs = {g.task_id: g.reference for g in goldens}
    store = qa.MemoryStore()
    for g in goldens:
        store.add_golden(g)
    compress = mt.make_compress(meta)
    if a.phase == 0:
        types = [x for x in a.types.split(",") if x] or list(s["types"])
        cells = [(t, "", "") for t in types]
        a.k = 1
    else:
        try:
            cells = parse_cells(a.cells)
        except ValueError as e:
            print(f"refused: {e}", file=sys.stderr)
            return 2
    only = [x for x in a.only_types.split(",") if x]
    if only:
        bad = [x for x in only if x not in s["types"]]
        if bad:
            print(f"refused: unknown type {bad}", file=sys.stderr)
            return 2
        cells = [c for c in cells if c[0] in only]
    prior = load_prior(a.resume_log)
    injected = model is not None
    if injected:
        p_in, p_out = model._price
        cap = qa.plan_cap(store, a.cap_usd, env)
    elif a.dry_run:
        model = FreeMatrixStub(meta, refs)
        fam_cfg = qa._family_config(a.family, env)
        p_in, p_out = (fam_cfg["price_in"], fam_cfg["price_out"]) if fam_cfg else PLAN_PRICES[a.family]
        cap = 1e9
    else:
        try:
            model, _ = qa.providers_from_env(a.family, False, env)
            p_in, p_out = model._price
            cap = qa.plan_cap(store, a.cap_usd, env)
        except (ValueError, qa.BudgetBlocked) as e:
            print(f"refused: {e}", file=sys.stderr)
            return 2
    # ----- plan and estimate
    if a.phase == 0:
        n0 = a.n or 40
        by_type = {t: {"techs": {}, "task_ids": [g.task_id for g in goldens if g.kind == t][:n0]} for t, _, _ in cells}
        todo = {(g.prompt, 0): g.kind for t in by_type for g in goldens if g.task_id in set(by_type[t]["task_ids"]) and (g.task_id, qa.ORIGINAL, 0) not in prior}
        pl = {"by_type": by_type, "calls": len(todo), "input_tokens": sum(_tokens(p, kd) for (p, _), kd in todo.items()),
              "out_tokens": sum(_out_tokens(kd) for kd in todo.values())}
    else:
        pl = plan(goldens, cells, a.n_full or s["n_full"], a.n_cheap or s["n_cheap"], a.n, a.k, compress, prior)
    est_bare = estimate_usd(pl, p_in, p_out)
    est = estimate_usd(pl, p_in, p_out, MARGIN)
    shown_cap = a.cap_usd if a.dry_run and not injected else cap
    print(f"expected cost: ${est_bare} for {pl['calls']} calls ({pl['input_tokens']} input tokens est.); "
          f"estimate with margin ({round((MARGIN - 1) * 100)} percent): ${est}, cap ${shown_cap}")
    if prior:
        print(f"resuming: {len(prior)} earlier calls taken from the log, not sent again")
    if (not a.dry_run or injected) and est > cap:
        print(f"refused: expected cost with margin ${est} exceeds the cap ${cap}; lower --n or --k, choose fewer --cells, or raise --cap-usd", file=sys.stderr)
        return 2
    # ----- run
    log_f = open(a.log, "a", encoding="utf-8") if a.log else None
    t_start = time.time()

    def progress(ev: dict) -> None:
        if log_f is not None:
            log_f.write(json.dumps(ev) + chr(10))
            log_f.flush()
        if a.progress_every and ev["calls"] % a.progress_every == 0:
            print(f"[{round(time.time() - t_start)}s] calls={ev['calls']} spend=${ev['spend_usd']:.4f} last_latency_ms={round(ev['latency_ms'])} "
                  f"task={ev['task']} arm={ev['arm']}", file=sys.stderr, flush=True)

    wrapped = Dedup(model)
    spent, calls, status, cell_out, controls, calib, resumed = 0.0, 0, "completed", [], {}, [], 0
    for t, d in pl["by_type"].items():
        ids = d["task_ids"]
        tasks = [g for g in goldens if g.task_id in set(ids)]
        arms = tuple(d["techs"]) + ((CONTROL,) if a.phase == 1 else ())
        remaining = max(0.0, cap - spent)
        cfg = qa.RunConfig(model=wrapped, levels=arms, k=a.k, spend_cap_usd=remaining, compress=lambda p, lv: compress(p, lv), cbe=None,
                           reserve=lambda text, _t=t: _tokens(text, _t) * p_in + _out_tokens(_t) * p_out)
        cfg.progress = progress
        rid = qa.start_run(store, cfg)
        resumed += seed_from_prior(store, rid, prior, set(ids))
        r1 = qa.run_harness(store, rid, tasks, qa.RunConfig(model=wrapped, levels=(), k=a.k, spend_cap_usd=remaining, cbe=None,
                                                            reserve=cfg.reserve, progress=progress))
        r2 = r1
        if a.phase == 1 and r1["status"] == "completed":
            # compressed arms (and N0) take one sample; each arm only runs its own n tasks
            cfg.k = 1
            for arm in arms:
                n_arm = d["techs"].get(arm, len(ids))
                sub = [g for g in tasks if g.task_id in set(ids[:n_arm])]
                cfg1 = qa.RunConfig(model=wrapped, levels=(arm,), k=1, spend_cap_usd=remaining, compress=cfg.compress,
                                    cbe=None, reserve=cfg.reserve, progress=progress)
                r2 = qa.run_harness(store, rid, sub, cfg1)
                r1["spend_usd"] = r2["spend_usd"]
                r1["calls"] += r2["calls"]
                if r2["status"] != "completed":
                    break
        spent += r2["spend_usd"]
        calls += r1["calls"]
        if a.phase == 0:
            calib.append(calibrate(store, rid, meta, t, ids, mt.knobs_for(t)))
        else:
            gate = control_gate(store, rid, meta, t, ids)
            controls.update({f"{k[0]}/{k[1]}": v for k, v in gate.items()})
            for (tt, tech, code) in cells:
                if tt == t:
                    cell_out.append(cell_stats(store, rid, meta, t, tech, code, ids[: d["techs"][tech]], gate))
        if r2["status"] != "completed":
            status = "capped"
            if a.phase == 0:   # the types the cap kept from running are listed as incomplete, never as failures
                for t2, d2 in list(pl["by_type"].items())[list(pl["by_type"]).index(t) + 1:]:
                    rid2 = qa.start_run(store, cfg)
                    resumed += seed_from_prior(store, rid2, prior, set(d2["task_ids"]))
                    calib.append(calibrate(store, rid2, meta, t2, d2["task_ids"], mt.knobs_for(t2)))
            break
    if log_f is not None:
        log_f.close()
    out = {"label": "SYNTHETIC matrix-v1, " + ("offline stub model: proves the harness, says nothing about a real model" if a.dry_run else "measured on the model named"),
           "phase": a.phase, "dry_run": a.dry_run, "family": a.family, "model": model.name, "k": a.k, "cap_usd": a.cap_usd,
           "set": {"name": doc["name"], "version": doc["version"], "set_hash": doc["set_hash"]},
           "estimate": {"usd": est, "calls": pl["calls"], "input_tokens": pl["input_tokens"]},
           "run": {"status": status, "spend_usd": round(spent, 6), "calls": calls, "calls_reused_identical_prompt": wrapped.skipped, "calls_resumed_from_log": resumed},
           "calibration": calib, "cells": cell_out, "controls": controls}
    if a.phase == 0:
        out["knobs_proposal"] = {c["type"]: c["suggest"] for c in calib if c["status"] not in ("in_band", "incomplete")}
    print(f"status={status} calls={calls} reused={wrapped.skipped} spend_usd={round(spent, 6)} cap_usd={a.cap_usd} expected_usd={est}")
    for c in calib:
        print(f"[{c['type']}] ORIGINAL pass={c['original_pass_rate']} scored={c['scored']}/{c['tasks']} status={c['status']} suggest={c['suggest']}")
    for c in cell_out:
        p = c["paired"]
        print(f"[{c['type']}:{c['technique']}] n={c['tasks_scored']} saved={c['tokens_saved_pct']}% delta={p.get('delta_points')} "
              f"ci=[{p.get('ci_low')},{p.get('ci_high')}] verdict={c['verdict']} default={c['default']}")
    Path(a.out).write_text(json.dumps(out, indent=1) + chr(10), encoding="utf-8")
    Path(a.out).with_name("README.md" if a.out.endswith(".json") else a.out + ".md").write_text(readme(out), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
