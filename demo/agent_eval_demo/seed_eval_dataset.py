"""Turn scenarios.json into an evaluation dataset: goldens, expected tools, expected steps and plans.

    python -m demo.agent_eval_demo.seed_eval_dataset              # write the dataset into the demo database
    python -m demo.agent_eval_demo.seed_eval_dataset --offline    # only write dataset.jsonl in the workspace dir

Item fields: item_id, input, expected_output (the reference goal), expected_tools, expected_steps, and
metadata {plan, allowed_topics, keywords, service}. Built with python/context_compiler/eval_datasets.py.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import agent, guard

DATASET_NAME = 'incident-triage-golden'


def build_dataset(scenarios):
    sys.path[:0] = [str(Path(__file__).resolve().parents[2] / 'python')]
    from context_compiler import eval_datasets as ed
    items = [{'item_id': s['scenario_id'], 'input': s['input'], 'expected_output': s['reference_goal'],
              'expected_tools': s['expected_tools'], 'expected_steps': s['expected_steps'],
              'tags': ['agent', 'incident-triage'],
              'metadata': {'plan': s['plan'], 'allowed_topics': s['allowed_topics'], 'keywords': s['keywords'],
                           'service': s['service']}} for s in scenarios]
    return ed.from_items(DATASET_NAME, items, source='demo/agent_eval_demo/scenarios.json')


def pg_store(state, dsn):
    import contextlib
    import psycopg
    from context_compiler import eval_runner as er
    guard.assert_demo_dsn(dsn)

    @contextlib.contextmanager
    def conn():
        with psycopg.connect(dsn, autocommit=True) as c:
            yield c
    return er.PgStore(conn, state['workspace'], namespaces=[state['namespace']], namespace_id=state['namespace'])


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--scenarios', default=None)
    ap.add_argument('--workspace-dir', default=str(guard.WORKSPACE_DIR))
    ap.add_argument('--offline', action='store_true')
    ap.add_argument('--dsn', default=None)
    a = ap.parse_args(argv)
    if a.dsn:
        guard.assert_demo_dsn(a.dsn)
    wdir = Path(a.workspace_dir)
    wdir.mkdir(parents=True, exist_ok=True)
    ds = build_dataset(agent.load_scenarios(a.scenarios))
    from context_compiler import eval_datasets as ed
    ed.save(ds, wdir / 'dataset.jsonl')
    print(f'{len(ds)} items, version {ds.version}, written to {wdir / "dataset.jsonl"}')
    if not a.offline:
        state = json.loads((wdir / 'state.json').read_text())
        dsn = guard.resolve_dsn(a.dsn, state)
        pg_store(state, dsn).put_dataset(ds, state['workspace'])
        print(f'dataset {ds.name} stored in database {guard.dbname(dsn)}')


if __name__ == '__main__':
    main()
