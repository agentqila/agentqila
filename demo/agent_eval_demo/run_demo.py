"""Run the incident-triage scenarios through the LangGraph agent and record every run.

    python -m demo.agent_eval_demo.run_demo                      # scripted model, no network, zero cost
    python -m demo.agent_eval_demo.run_demo --provider ollama
    python -m demo.agent_eval_demo.run_demo --provider anthropic --yes-spend [--cost-cap 0.25]

Recording: every run is appended to <workspace-dir>/runs.jsonl (item_id, plan, tool_calls, steps, output). When the demo
dashboard stack has been started (start_demo_dashboard.ps1) the run is ALSO recorded through the embedded runtime
(model calls, tool decisions, workflow/agent trace, deterministic checks) into the demo database. --offline skips that.
The live proxy and live dashboard are never used: --proxy on a live port is refused.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import agent, guard, models


def connect_runtime(state, wdir):
    sys.path[:0] = [str(guard.WORKSPACE_DIR.parents[2] / 'python')]
    from context_compiler.embedded import Runtime
    guard.assert_demo_url(state['url'])
    return Runtime(state['url'], state['runtime_credential'], workspace=state['workspace'],
                   environ={'CC_RUNTIME_ALLOW_LOOPBACK_HTTP': '1'}, client='agent-eval-demo')


def run_all(scenarios, *, provider='scripted', imperfect_fraction=0.5, limit=None, wdir=guard.WORKSPACE_DIR,
            state=None, proxy=None, allow_live_proxy=False, yes_spend=False, cost_cap=models.DEFAULT_COST_CAP_USD,
            ollama_model='qwen2.5:3b', environ=None, out=print):
    """Returns the list of recorded runs. `state` (the stack state) enables embedded-runtime recording."""
    wdir = Path(wdir)
    wdir.mkdir(parents=True, exist_ok=True)
    chosen = scenarios[:limit] if limit else scenarios
    imperfect = agent.select_imperfect(scenarios, imperfect_fraction)
    rt = connect_runtime(state, wdir) if state else None
    model = models.build_model(provider, script_for=agent.make_script_for(scenarios, imperfect), rt=rt, proxy=proxy,
                               allow_live_proxy=allow_live_proxy, yes_spend=yes_spend, cost_cap=cost_cap,
                               environ=environ, ollama_model=ollama_model)
    runs = []
    log = wdir / 'runs.jsonl'
    try:
        with log.open('a', encoding='utf-8') as fh:
            for scn in chosen:
                rec = agent.run_scenario(scn, model, rt=rt, project=state.get('project') if state else None,
                                         fail_injection=agent.fail_injection_for(scn, imperfect))
                rec['provider'] = provider
                rec['imperfection'] = scn.get('imperfection') if scn['scenario_id'] in imperfect else None
                rec['checks'] = agent.mechanical_checks(scn, rec)
                if rt is not None:
                    rec['evaluation'] = rt.record_evaluation(rec['checks'], evaluator='agent-eval-demo-checks', version=1,
                                                             dataset='incident-triage-agent',
                                                             synthetic=provider == 'scripted', run=rec['run_id'])
                    rec['evaluation'] = {k: rec['evaluation'].get(k) for k in ('evaluation_id', 'passed', 'failed')}
                fh.write(json.dumps(rec) + '\n')
                runs.append(rec)
                out(f"{rec['item_id']} {rec['imperfection'] or 'clean':26} tools={[c['name'] for c in rec['tool_calls']]}")
    finally:
        if rt is not None:
            rt.close()
    return runs


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--provider', choices=['scripted', 'ollama', 'anthropic'], default='scripted')
    ap.add_argument('--scenarios', default=None)
    ap.add_argument('--limit', type=int, default=None)
    ap.add_argument('--imperfect-fraction', type=float, default=0.5,
                    help='share of all scenarios that run with their declared imperfection (default 0.5)')
    ap.add_argument('--workspace-dir', default=str(guard.WORKSPACE_DIR))
    ap.add_argument('--offline', action='store_true', help='do not record through the embedded runtime')
    ap.add_argument('--dsn', default=None, help='demo database DSN; refused unless it names cc_agent_demo*')
    ap.add_argument('--proxy', default=None, help='route model traffic through this proxy URL (live ports refused)')
    ap.add_argument('--allow-live-proxy', action='store_true')
    ap.add_argument('--yes-spend', action='store_true', help='required for --provider anthropic (real money)')
    ap.add_argument('--cost-cap', type=float, default=models.DEFAULT_COST_CAP_USD, help='USD cap for --provider anthropic')
    ap.add_argument('--ollama-model', default='qwen2.5:3b')
    ap.add_argument('--fresh', action='store_true', help='start a new runs.jsonl')
    a = ap.parse_args(argv)
    wdir = Path(a.workspace_dir)
    if a.dsn:
        guard.assert_demo_dsn(a.dsn)
    state = None
    if not a.offline:
        if not (wdir / 'state.json').exists():
            raise SystemExit('demo dashboard stack not prepared: run start_demo_dashboard.ps1 or pass --offline')
        state = json.loads((wdir / 'state.json').read_text())
        guard.resolve_dsn(a.dsn, state)  # raises GuardError for ccdb
    if a.provider == 'anthropic':
        print(f'ANTHROPIC SPEND: model {models.ANTHROPIC_MODEL}, ${models.ANTHROPIC_PRICE_IN_PER_M}/'
              f'${models.ANTHROPIC_PRICE_OUT_PER_M} per 1M tokens in/out, hard cap ${a.cost_cap:.2f}')
    if a.fresh and (wdir / 'runs.jsonl').exists():
        (wdir / 'runs.jsonl').unlink()
    runs = run_all(agent.load_scenarios(a.scenarios), provider=a.provider, imperfect_fraction=a.imperfect_fraction,
                   limit=a.limit, wdir=wdir, state=state, proxy=a.proxy, allow_live_proxy=a.allow_live_proxy,
                   yes_spend=a.yes_spend, cost_cap=a.cost_cap, ollama_model=a.ollama_model)
    print(f'{len(runs)} runs recorded in {wdir / "runs.jsonl"}' + ('' if state else ' (offline)'))


if __name__ == '__main__':
    main()
