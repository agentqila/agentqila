"""Score the recorded agent runs with the outcome-evaluation runner.

Mechanical (no judge, nothing leaves the machine): tool_call_correctness, trajectory_match, step_efficiency.
Judged (only with a judge): plan_adherence, task_completion, agent_goal_accuracy.

Judge selection (--judge auto, the default):
  * CC_EVAL_JUDGE_MODEL + CC_EVAL_JUDGE_BASE_URL set  -> that live judge (also CC_EVAL_JUDGE_API, _KEY_ENV, _PRICE_IN,
    _PRICE_OUT per 1M tokens; the run spend cap CC_EVAL_RUN_CAP_USD applies)
  * else the runs were made by the scripted provider -> the offline scripted judge (a fixture, free)
  * else no judge: judged metrics are skipped and only the mechanical ones run.

    python -m demo.agent_eval_demo.run_eval                  # scores into the demo database
    python -m demo.agent_eval_demo.run_eval --store memory   # no database
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import agent, guard, seed_eval_dataset

HERE = Path(__file__).parent
sys.path[:0] = [str(HERE.parents[1] / 'python')]
MECHANICAL = ['tool_call_correctness', 'trajectory_match', 'step_efficiency']
JUDGED = ['plan_adherence', 'task_completion', 'agent_goal_accuracy']
THRESHOLDS = {'tool_call_correctness': 1.0, 'trajectory_match': 1.0, 'step_efficiency': 1.0,
              'plan_adherence': 0.75, 'task_completion': 0.75, 'agent_goal_accuracy': 0.75}


def _install_local_rubrics():
    """agent_goal_accuracy has no rubric in the product yet; the demo ships its own and loads it by id."""
    from context_compiler import eval_judge as ej
    if getattr(ej.load_rubric, 'demo_patched', False):
        return
    original = ej.load_rubric

    def load_rubric(rubric_id, directory=None):
        if directory is None and (HERE / 'rubrics' / f'{rubric_id}.json').is_file():
            return original(rubric_id, HERE / 'rubrics')
        return original(rubric_id, directory)
    load_rubric.demo_patched = True
    ej.load_rubric = load_rubric


def env_judge(env):
    from context_compiler import eval_judge as ej
    model, base = env.get('CC_EVAL_JUDGE_MODEL'), env.get('CC_EVAL_JUDGE_BASE_URL')
    if not (model and base):
        return None
    pol = ej.JudgePolicy({ej.OPT_IN_SETTING: 'on'}, 'standard', {})
    return ej.HttpJudge(api=env.get('CC_EVAL_JUDGE_API', 'openai'), base_url=base, model=model, policy=pol,
                        api_key_env=env.get('CC_EVAL_JUDGE_KEY_ENV', ''), environ=dict(env),
                        price_in=float(env.get('CC_EVAL_JUDGE_PRICE_IN', '0')) / 1e6,
                        price_out=float(env.get('CC_EVAL_JUDGE_PRICE_OUT', '0')) / 1e6, timeout=30, item_budget_s=60)


def choose_judge(mode, scenarios, runs, env):
    if mode == 'none':
        return None, 'none'
    if mode in ('auto', 'env'):
        j = env_judge(env)
        if j is not None:
            return j, 'env'
        if mode == 'env':
            raise SystemExit('--judge env needs CC_EVAL_JUDGE_MODEL and CC_EVAL_JUDGE_BASE_URL')
    if mode == 'scripted' or (mode == 'auto' and runs and all(r.get('provider') == 'scripted' for r in runs)):
        from .scripted_judge import ScriptedJudge
        return ScriptedJudge(scenarios), 'scripted'
    return None, 'none'


def read_runs(path):
    p = Path(path)
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding='utf-8').splitlines() if line.strip()]


def evaluate(scenarios, runs_path, *, store, workspace_id='default', judge_mode='auto', env=None):
    """Score the recorded runs. Returns {run_id, judge, metrics, summary, findings, status}."""
    from context_compiler import eval_runner as er
    _install_local_rubrics()
    env = dict(os.environ) if env is None else env
    runs = read_runs(runs_path)
    ds = seed_eval_dataset.build_dataset(scenarios)
    judge, judge_kind = choose_judge(judge_mode, scenarios, runs, env)
    metrics = MECHANICAL + (JUDGED if judge is not None else [])
    cfg = er.EvalConfig(dataset=ds, target=er.RecordedTarget(runs_path), judge=judge, metrics=metrics,
                        thresholds={m: THRESHOLDS[m] for m in metrics}, workspace_id=workspace_id,
                        target_label='incident-triage-agent (recorded runs)', env=env, git_sha='',
                        workspace_settings={'judge_content': 'on'} if judge is not None else {})
    run_id = er.start_run(store, cfg)
    result = er.run(store, run_id, cfg)
    rows = store.list_scores(run_id)
    summary, findings = {}, []
    for m in metrics:
        mine = [r for r in rows if r['metric'] == m]
        scored = [r for r in mine if r['score'] is not None]
        summary[m] = {'scored': len(scored), 'unscored': len(mine) - len(scored),
                      'mean': round(sum(r['score'] for r in scored) / len(scored), 3) if scored else None,
                      'passed': sum(1 for r in scored if r['pass']),
                      'failed': sum(1 for r in scored if r['pass'] is False)}
    for r in rows:
        if r['pass'] is False:
            findings.append({'item_id': r['item_id'], 'metric': r['metric'], 'score': r['score'],
                             'reason': r.get('reason')})
    return {'run_id': run_id, 'judge': judge_kind, 'status': result.get('status'), 'metrics': metrics,
            'summary': summary, 'findings': sorted(findings, key=lambda f: (f['item_id'], f['metric']))}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--scenarios', default=None)
    ap.add_argument('--workspace-dir', default=str(guard.WORKSPACE_DIR))
    ap.add_argument('--store', choices=['postgres', 'memory'], default='postgres')
    ap.add_argument('--judge', choices=['auto', 'scripted', 'env', 'none'], default='auto')
    ap.add_argument('--dsn', default=None)
    a = ap.parse_args(argv)
    if a.dsn:
        guard.assert_demo_dsn(a.dsn)
    wdir = Path(a.workspace_dir)
    scenarios = agent.load_scenarios(a.scenarios)
    runs_path = wdir / 'runs.jsonl'
    if not runs_path.exists():
        raise SystemExit('no runs.jsonl: run python -m demo.agent_eval_demo.run_demo first')
    if a.store == 'memory':
        from context_compiler import eval_runner as er
        store, ws = er.MemoryStore(), 'default'
    else:
        state = json.loads((wdir / 'state.json').read_text())
        dsn = guard.resolve_dsn(a.dsn, state)
        store, ws = seed_eval_dataset.pg_store(state, dsn), state['workspace']
    out = evaluate(scenarios, runs_path, store=store, workspace_id=ws, judge_mode=a.judge)
    (wdir / 'eval_report.json').write_text(json.dumps(out, indent=1))
    print(f"evaluation run {out['run_id']} status={out['status']} judge={out['judge']}")
    for m, s in out['summary'].items():
        print(f"  {m:24} mean={s['mean']} scored={s['scored']} pass={s['passed']} fail={s['failed']} "
              f"unscored={s['unscored']}")
    print(f"{len(out['findings'])} findings (failing item/metric cells); see {wdir / 'eval_report.json'}")


if __name__ == '__main__':
    main()
