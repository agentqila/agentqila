"""Applications and agents an instrumented process was seen running, before an admin registered them.

Nothing here creates an application on its own. An SDK with no application bound reports the framework it detected; the
control plane records one PENDING proposal per workspace and name (counts and timestamps only, never content). A
workspace admin approves it (which creates the application through `application_store.create`, the same path as the
Applications page) or dismisses it. Agents are never stored separately: the agents an application's runs went through
are read from the run's stored `agent` executions, and each is marked registered or not against the application's
`agents` map, so an unregistered one shows as a discovered agent an admin can register.
"""
from __future__ import annotations

import re

from context_compiler import application_store as store, workspace_store

PENDING_MAX = 50  # pending proposals kept per workspace (a flood of distinct names is refused, not stored)
NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$')
AGENT_RUNS_MAX = 300  # most recent attributed runs read for the per-agent view

# the cc_application_proposals table is created with the application tables (application_store.SCHEMA)
KEYS = ('name', 'framework', 'sdk_version', 'state', 'seen_count', 'first_seen', 'last_seen', 'application_id')


def _bad(code):
    raise workspace_store.WorkspaceWriteError(code)


def embedded_permitted(conn, workspace) -> bool:
    """The workspace's existing runtime placement decides: only `proxy_or_embedded` accepts embedded callers."""
    from context_compiler import runtime_store
    return (runtime_store.get_runtime(conn, workspace) or {}).get('placement') == 'proxy_or_embedded'


def propose(conn, workspace, principal, body) -> dict:
    """The authenticated runtime's report of the framework it runs. A credential that already belongs to an application
    is answered with that application. Otherwise a pending proposal is recorded (never an application)."""
    if not isinstance(body, dict) or set(body) - {'framework', 'name', 'sdk_version'}:
        _bad('invalid_application_proposal')
    framework = str(body.get('framework') or '')
    name = str(body.get('name') or (f'{framework}-app' if framework else ''))
    if not NAME.fullmatch(framework) or not NAME.fullmatch(name):
        _bad('invalid_application_proposal')
    sdk = str(body.get('sdk_version') or '')[:80]
    app = store.resolve(conn, workspace, principal)
    if app is not None:
        return {'state': 'registered', 'application_id': app['application_id'], 'name': app['name']}
    if not embedded_permitted(conn, workspace):
        _bad('embedded_not_permitted')
    conn.execute('SELECT workspace_id FROM cc_workspaces WHERE workspace_id=%s FOR UPDATE', (workspace,)).fetchone()
    row = conn.execute('SELECT state FROM cc_application_proposals WHERE workspace_id=%s AND name=%s', (workspace, name)).fetchone()
    if row is None:
        if conn.execute("SELECT COUNT(*) FROM cc_application_proposals WHERE workspace_id=%s AND state='pending'",
                        (workspace,)).fetchone()[0] >= PENDING_MAX:
            _bad('proposal_limit')
        conn.execute('INSERT INTO cc_application_proposals(workspace_id,name,framework,sdk_version) VALUES (%s,%s,%s,%s)',
                     (workspace, name, framework, sdk))
        return {'state': 'pending', 'name': name}
    conn.execute('UPDATE cc_application_proposals SET seen_count=seen_count+1,last_seen=NOW(),framework=%s,sdk_version=%s '
                 'WHERE workspace_id=%s AND name=%s', (framework, sdk, workspace, name))
    return {'state': row[0], 'name': name}


def proposals(conn, workspace) -> list:
    out = []
    for r in conn.execute('SELECT name,framework,sdk_version,state,seen_count,first_seen,last_seen,application_id '
                          'FROM cc_application_proposals WHERE workspace_id=%s ORDER BY last_seen DESC LIMIT 200',
                          (workspace,)).fetchall():
        out.append({**dict(zip(KEYS, r)), 'first_seen': r[5].isoformat(), 'last_seen': r[6].isoformat()})
    return out


def approve(conn, workspace, name, actor):
    """Create the application the proposal names (embedded SDK profile) and close the proposal."""
    row = conn.execute('SELECT state FROM cc_application_proposals WHERE workspace_id=%s AND name=%s FOR UPDATE',
                       (workspace, name)).fetchone()
    if row is None:
        return None
    if row[0] != 'pending':
        _bad('proposal_not_pending')
    from context_compiler import client_profiles
    app = store.create(conn, workspace, {'name': name, 'client_profile': client_profiles.EMBEDDED_SDK,
                                         'integration_mode': 'embedded'}, actor)
    conn.execute("UPDATE cc_application_proposals SET state='approved',application_id=%s WHERE workspace_id=%s AND name=%s",
                 (app['application_id'], workspace, name))
    return app


def dismiss(conn, workspace, name):
    n = conn.execute("UPDATE cc_application_proposals SET state='dismissed' WHERE workspace_id=%s AND name=%s AND state='pending'",
                     (workspace, name)).rowcount
    return {'name': name, 'state': 'dismissed'} if n else None


def agents(conn, workspace, application_id):
    """Per agent under one application: registered or discovered (seen in a run but not registered), the runs it took
    part in, its last run and its model spend, read from the stored `agent` executions of the application's runs."""
    app = store.get(conn, workspace, application_id)
    if app is None:
        return None
    from context_compiler import agent_registry
    agent_registry.record_application_runs(conn, workspace, application_id)
    read = conn.execute('SELECT COUNT(*) FROM cc_run_applications WHERE workspace_id=%s AND application_id=%s',
                        (workspace, application_id)).fetchone()[0]
    seen = {r[0]: {'runs': r[1], 'requests': int(r[2]), 'cost_usd': float(r[3])} for r in conn.execute(
        'SELECT agent_name, COUNT(DISTINCT run_id), COALESCE(SUM(requests),0), COALESCE(SUM(cost_usd),0) FROM cc_run_agents '
        'WHERE workspace_id=%s AND application_id=%s GROUP BY 1', (workspace, application_id)).fetchall()}
    registered = set(app['agents'])
    # the workspace identity behind each name: its owner and model, and how many applications share it
    identity = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
        'SELECT g.name, g.owner, g.model, (SELECT COUNT(*) FROM cc_agent_applications l WHERE l.workspace_id=g.workspace_id AND l.agent_name=g.name) '
        'FROM cc_agents g WHERE g.workspace_id=%s', (workspace,)).fetchall()}
    src = agent_registry.sources(conn, workspace)
    extra = lambda a: {'owner': identity.get(a, (None, None, 0))[0], 'model': identity.get(a, (None, None, 0))[1],
                       'applications_count': identity.get(a, (None, None, 0))[2], 'source': src.get(a, 'none')}
    rows = [{'agent': a, 'registered': a in registered, 'runs': s['runs'], 'requests': s['requests'],
             'cost_usd': round(s['cost_usd'], 6), **extra(a)} for a, s in seen.items()]
    rows += [{'agent': a, 'registered': True, 'runs': 0, 'requests': 0, 'cost_usd': 0.0, **extra(a)} for a in sorted(registered - set(seen))]
    rows.sort(key=lambda r: (-r['runs'], r['agent']))
    return {'application_id': application_id, 'name': app['name'], 'runs_read': read, 'agents': rows}


def register_agent(conn, workspace, application_id, agent, actor):
    """Add a discovered agent to the application's registered agents (an admin's approval), as an application update."""
    app = store.get(conn, workspace, application_id)
    if app is None:
        return None
    if not NAME.fullmatch(agent):
        _bad('invalid_agent_id')
    if agent in app['agents']:
        return app
    return store.update(conn, workspace, application_id,
                        {'expected_version': app['version'], 'agents': {**app['agents'], agent: {}}}, actor)
