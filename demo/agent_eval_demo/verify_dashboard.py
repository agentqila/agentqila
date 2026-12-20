"""Read the demo dashboard's own authenticated APIs and print what an operator would see (counts, scores). Read-only."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx

from . import guard


def main(argv=None):
    wdir = Path(argv[0] if argv else guard.WORKSPACE_DIR)
    st = json.loads((wdir / 'state.json').read_text())
    guard.assert_demo_url(st['url'])
    out = {}
    with httpx.Client(base_url=st['url'], timeout=30, trust_env=False) as c:
        r = c.post('/api/auth/login', json={'username': 'admin', 'password': st['environment']['CC_ADMIN_PASSWORD']})
        r.raise_for_status()
        c.headers.update({'Authorization': 'Bearer ' + r.json()['token'], 'X-CC-Workspace': st['workspace']})
        runs = c.get('/api/runs', params={'limit': 200})
        out['runs_http'] = runs.status_code
        body = runs.json() if runs.status_code == 200 else {}
        rows = body.get('runs', body if isinstance(body, list) else [])
        out['runs'] = len(rows)
        ev = c.get('/api/eval/runs')
        out['eval_runs_http'] = ev.status_code
        evs = ev.json().get('runs', []) if ev.status_code == 200 else []
        by = {}
        for e in evs:
            by[e.get('dataset_name')] = by.get(e.get('dataset_name'), 0) + 1
        out['eval_runs_by_dataset'] = by
        for e in [e for e in evs if e.get('metrics', '').startswith('tool_call')]:
            d = c.get('/api/eval/runs/' + e['run_id'])
            if d.status_code == 200:
                cells = d.json().get('cells', [])
                agg = {}
                for x in cells:
                    m = x.get('metric') or x.get('item_id')
                    a = agg.setdefault(m, {'cells': 0, 'scored': 0, 'sum': 0.0})
                    a['cells'] += 1
                    if x.get('value') is not None:
                        a['scored'] += 1
                        a['sum'] += x['value']
                out.setdefault('cells_by_metric', {})[e['run_id'][:8]] = {m: {'cells': a['cells'], 'scored': a['scored'],
                    'mean': round(a['sum'] / a['scored'], 3) if a['scored'] else None} for m, a in agg.items()}
    print(json.dumps(out, indent=1))


if __name__ == '__main__':
    main(sys.argv[1:])
