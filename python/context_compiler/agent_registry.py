"""Workspace agent registry: one identity per workspace and name, linked many-to-many to applications.

The workspace owns the identity (name, owner, model, tools). An application is a deployable unit; the agents it runs
are linked to it (`cc_agent_applications`), and the application's `agents` map stays the per-application configuration
layer, so existing endpoints keep working: a link is written whenever an application's map names an agent.

The run is the fact table: `cc_run_agents` records, per run, the workspace, the application that ran it and each agent
that took part, with that agent's requests and cost read from the run's stored `agent` executions. A shared agent's usage
splits per application by those facts. Rust (`application_config` actions `agent_*`) validates a definition, decides what
linking means and computes the split; this module only stores rows and marshals.
"""
from __future__ import annotations

import json

from context_compiler import application_store as store, embedded_core, workspace_store

AGENT_RUNS_MAX = 300  # most recent attributed runs read when recording run facts for one application


def _core(action, value):
    out = embedded_core.handle('application_config', action=action, input=value)
    if out.get('ok') is not True:
        code = out.get('error', 'agent_registry_unavailable')
        if code.startswith('invalid_'):
            store.invalid(code)
        raise RuntimeError('agent_registry_unavailable')
    return out


def validate(body) -> dict:
    return _core('agent_validate', body)['agent']


def _row(r):
    return {'name': r[0], 'owner': r[1], 'model': r[2], 'tools': r[3], 'created_at': r[4].isoformat(),
            'updated_at': r[5].isoformat(), 'owner_principal_id': r[6]}


COLUMNS = 'name, owner, model, tools, created_at, updated_at, owner_principal_id'


def check_owner(conn, owner_id):
    """The owner person to record (None clears it); Rust decides who may be named: an active user. A refusal is a 400."""
    from context_compiler import owners
    try:
        return owners.check(conn, 'registry_agent', owner_id)
    except workspace_store.WorkspaceWriteError as e:
        store.invalid(str(e))


def owner_views(conn, rows):
    """Adds `owner_chip` ({role, state, label, owner_principal_id}, Rust's wording) to each agent row."""
    from context_compiler import owners
    named = owners.names(conn, [r.get('owner_principal_id') for r in rows])
    for r in rows:
        oid = r.get('owner_principal_id')
        r['owner_chip'] = owners.chip('registry_agent', oid, named.get(oid, ''), r.get('owner') or '')
    return rows


def _ensure(conn, workspace, name, actor, definition=None):
    d = definition or {'name': name, 'owner': None, 'owner_principal_id': None, 'model': None, 'tools': []}
    conn.execute('INSERT INTO cc_agents(workspace_id,name,owner,model,tools,created_by) VALUES (%s,%s,%s,%s,%s::jsonb,%s) '
                 'ON CONFLICT DO NOTHING', (workspace, d['name'], d['owner'], d['model'], json.dumps(d['tools']), actor))


def sync_application(conn, workspace, application, names, actor):
    """Make the application's agent links match its registered-agent map: missing identities are created, links added,
    and links for agents no longer on the map removed (the identity and its run history stay)."""
    for name in names:
        validate({'name': name})
        _ensure(conn, workspace, name, actor)
        conn.execute('INSERT INTO cc_agent_applications(workspace_id,agent_name,application_id) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING',
                     (workspace, name, application))
    conn.execute('DELETE FROM cc_agent_applications WHERE workspace_id=%s AND application_id=%s AND NOT (agent_name = ANY(%s))',
                 (workspace, application, list(names)))


def upsert(conn, workspace, name, body, actor):
    """Create or update the workspace-level definition (name from the path)."""
    if not isinstance(body, dict):
        store.invalid('invalid_agent')
    d = validate({**body, 'name': name})
    conn.execute('SELECT workspace_id FROM cc_workspaces WHERE workspace_id=%s FOR UPDATE', (workspace,)).fetchone()
    _ensure(conn, workspace, name, actor, d)
    if 'owner_principal_id' in body:  # a definition that does not mention the owner person leaves it as it is
        owner_id = check_owner(conn, d['owner_principal_id'])
    else:
        r = conn.execute('SELECT owner_principal_id FROM cc_agents WHERE workspace_id=%s AND name=%s', (workspace, name)).fetchone()
        owner_id = r[0] if r else None
    conn.execute('UPDATE cc_agents SET owner=%s,owner_principal_id=%s,model=%s,tools=%s::jsonb,updated_at=NOW() WHERE workspace_id=%s AND name=%s',
                 (d['owner'], owner_id, d['model'], json.dumps(d['tools']), workspace, name))
    return get(conn, workspace, name)


def _applications(conn, workspace, name):
    return [{'application_id': r[0], 'name': r[1], 'environment': r[2], 'status': r[3], 'linked_at': r[4].isoformat()}
            for r in conn.execute(
                'SELECT a.application_id,a.name,a.environment,a.status,l.linked_at FROM cc_agent_applications l '
                'JOIN cc_applications a ON a.application_id=l.application_id WHERE l.workspace_id=%s AND l.agent_name=%s '
                'ORDER BY a.name, a.environment', (workspace, name)).fetchall()]


def definition(conn, workspace, name):
    r = conn.execute(f'SELECT {COLUMNS} FROM cc_agents WHERE workspace_id=%s AND name=%s', (workspace, name)).fetchone()
    return _row(r) if r else None


def get(conn, workspace, name):
    """The identity, its linked applications (each with its share of the agent's usage) and the agent's total usage."""
    d = definition(conn, workspace, name)
    if d is None:
        return None
    apps = _applications(conn, workspace, name)
    # every application's runs are read, not only the linked ones: a proxied client is an agent no one linked
    for (application,) in conn.execute('SELECT application_id FROM cc_applications WHERE workspace_id=%s', (workspace,)).fetchall():
        record_application_runs(conn, workspace, application)
    usage = {r[0]: {'application_id': r[0], 'runs': r[1], 'requests': int(r[2]), 'cost_usd': float(r[3])}
             for r in conn.execute('SELECT application_id, COUNT(DISTINCT run_id), COALESCE(SUM(requests),0), COALESCE(SUM(cost_usd),0) '
                                   'FROM cc_run_agents WHERE workspace_id=%s AND agent_name=%s GROUP BY 1', (workspace, name)).fetchall()}
    split = _core('agent_usage_split', {'rows': list(usage.values())})
    share = {r['application_id']: r for r in split['rows']}
    empty = {'runs': 0, 'requests': 0, 'cost_usd': 0.0, 'share_pct': 0.0}
    linked = {a['application_id'] for a in apps}
    for a in apps:
        a['linked'] = True
        a['usage'] = {k: v for k, v in share.get(a['application_id'], empty).items() if k != 'application_id'}
    # applications that ran the agent without it being linked still count: the history is one
    others = [x for x in share if x not in linked]
    names = dict(conn.execute('SELECT application_id, name FROM cc_applications WHERE application_id = ANY(%s)', (others,)).fetchall()) if others else {}
    for x in others:
        apps.append({'application_id': x, 'name': names.get(x, x), 'linked': False,
                     'usage': {k: v for k, v in share[x].items() if k != 'application_id'}})
    owner_views(conn, [d])
    return {**d, 'applications': apps, 'usage': split['total'], 'source': sources(conn, workspace).get(name, 'none')}


def listing(conn, workspace):
    for (application,) in conn.execute('SELECT application_id FROM cc_applications WHERE workspace_id=%s', (workspace,)).fetchall():
        record_application_runs(conn, workspace, application)
    src = sources(conn, workspace)
    out = []
    for r in conn.execute(f'SELECT {COLUMNS} FROM cc_agents WHERE workspace_id=%s ORDER BY name LIMIT 1000', (workspace,)).fetchall():
        out.append({**_row(r), 'applications': _applications(conn, workspace, r[0])})
    used = {r[0]: r[1:] for r in conn.execute(
        'SELECT agent_name, COUNT(DISTINCT run_id), COALESCE(SUM(requests),0), COALESCE(SUM(cost_usd),0) '
        'FROM cc_run_agents WHERE workspace_id=%s GROUP BY 1', (workspace,)).fetchall()}
    for a in out:
        u = used.get(a['name'], (0, 0, 0.0))
        a['usage'] = {'runs': u[0], 'requests': int(u[1]), 'cost_usd': round(float(u[2]), 6)}
        a['source'] = src.get(a['name'], 'none')
    return owner_views(conn, out)


def unowned_summary(agents):
    """`{total, unowned}` of a listing: how many agents name no owner person (Rust counts; the Context catalog reads it)."""
    from context_compiler import owners
    return owners.unowned(agents)



def link(conn, workspace, name, application, actor):
    """Link the agent to the application (through the application's own versioned update, so its map stays the
    per-application configuration). An agent nobody defined gets its identity here."""
    app = store.get(conn, workspace, application)
    if app is None:
        return None
    validate({'name': name})
    decision = _core('agent_link_decide', {
        'registered': definition(conn, workspace, name) is not None,
        'linked': name in app['agents']})['action']
    if decision == 'noop':
        return get(conn, workspace, name)
    if decision == 'create_and_link':
        _ensure(conn, workspace, name, actor)
    store.update(conn, workspace, application, {'expected_version': app['version'], 'agents': {**app['agents'], name: {}}}, actor)
    return get(conn, workspace, name)


def unlink(conn, workspace, name, application, actor):
    app = store.get(conn, workspace, application)
    if app is None or definition(conn, workspace, name) is None:
        return None
    if name in app['agents']:
        if app['agents'][name]:
            store.invalid('agent_configured')  # the application holds configuration for it: clear that first
        rest = {k: v for k, v in app['agents'].items() if k != name}
        store.update(conn, workspace, application, {'expected_version': app['version'], 'agents': rest}, actor)
    return get(conn, workspace, name)


def observed(conn, workspace, run):
    """{agent label: {cost, requests}} from the `agent` executions stored for one run."""
    if not conn.execute('SELECT 1 FROM cc_exec_events WHERE workspace_id=%s AND run_id=%s::uuid LIMIT 1', (workspace, run)).fetchone():
        return {}
    from context_compiler import exec_tree
    out = exec_tree.tree(conn, workspace, run, type='agent', limit=200) or {}
    mine: dict = {}
    for n in out.get('nodes') or ():
        if n.get('type') == 'agent' and n.get('label'):
            m = mine.setdefault(n['label'], {'cost': 0.0, 'requests': 0})
            u = n.get('rollup_usage') or {}
            m['cost'] += float(u.get('cost_usd') or 0)
            m['requests'] += int(u.get('requests') or 0)
    return mine


def observed_proxied(conn, workspace, run, registered_agents=(), has_application=False, application=None):
    """{agent name: {cost, requests, source: 'proxy'}} for a run the proxy served: no embedded `agent` executions, the
    run's usage rows priced as the run pages price them. Rust names the agent (`agent_proxied_attribution`): the caller's
    `X-CC-Agent` when the application registers it, else the client label; an unregistered header becomes a pending
    proposal (never a registration) and the run keeps the client label."""
    row = conn.execute('SELECT client, path, agent_header FROM cc_runs WHERE run_id=%s::uuid', (run,)).fetchone()
    if row is None or row[1] not in (None, 'proxy'):
        return {}
    requests = conn.execute('SELECT COUNT(DISTINCT request_id) FROM cc_llm_usage WHERE run_id=%s::uuid', (run,)).fetchone()[0]
    if not requests:
        return {}
    from context_compiler import spend as sp
    by_run = sp.spend(conn, sp.FAMILY_PRE, 'm.run_id::text', {'ids': [run]})
    cost = float((by_run.get(run) or {}).get('cost_usd') or 0.0)
    facts = {'client': row[0] or '', 'registered_agents': list(registered_agents), 'has_application': bool(has_application)}
    if row[2]:
        facts['header'] = row[2]
    decision = _core('agent_proxied_attribution', facts)
    if decision.get('propose') and application:
        from context_compiler import agent_discovery
        app = store.get(conn, workspace, application)
        if app is not None:
            agent_discovery.propose_for(conn, workspace, app, decision['propose'])
    return {decision['agent']: {'cost': cost, 'requests': int(requests), 'source': 'proxy',
                                'named': decision['reason'] == 'registered'}}


def record_run(conn, workspace, application, run, usage):
    """The run's facts: workspace, application and each agent with its requests and cost (idempotent per run and agent)."""
    for label, m in usage.items():
        if m.get('source') == 'proxy' and not m.get('named'):  # a proxied client is an identity of the workspace too (unlinked until an admin links it)
            _ensure(conn, workspace, label, 'proxy-observed')
        conn.execute('INSERT INTO cc_run_agents(run_id,agent_name,workspace_id,application_id,requests,cost_usd,source) '
                     'VALUES (%s::uuid,%s,%s,%s,%s,%s,%s) ON CONFLICT (run_id,agent_name) DO UPDATE SET requests=excluded.requests, '
                     'cost_usd=excluded.cost_usd, last_seen_at=NOW()', (run, label[:128], workspace, application, m['requests'], m['cost'],
                                                    m.get('source', 'embedded')))


def sources(conn, workspace):
    """{agent name: 'embedded' | 'proxied' | 'both'} from the runs that recorded each agent (Rust decides the word)."""
    out = {}
    for name, emb, prox in conn.execute(
            "SELECT agent_name, COUNT(DISTINCT run_id) FILTER (WHERE source='embedded'), COUNT(DISTINCT run_id) FILTER (WHERE source='proxy') "
            'FROM cc_run_agents WHERE workspace_id=%s GROUP BY 1', (workspace,)).fetchall():
        out[name] = _core('agent_source', {'embedded_runs': emb, 'proxied_runs': prox})['source']
    return out


def record_application_runs(conn, workspace, application):
    """Record run facts for the application's attributed runs that have none yet (a run with no agent nodes is read
    again). Returns how many runs were read."""
    runs = [str(r[0]) for r in conn.execute(
        'SELECT r.run_id FROM cc_run_applications r WHERE r.workspace_id=%s AND r.application_id=%s AND NOT EXISTS '
        '(SELECT 1 FROM cc_run_agents g WHERE g.run_id=r.run_id) ORDER BY r.attributed_at DESC LIMIT %s',
        (workspace, application, AGENT_RUNS_MAX)).fetchall()]
    app = store.get(conn, workspace, application) if runs else None
    registered = list(app['agents']) if app else []
    for run in runs:
        record_run(conn, workspace, application, run, observed(conn, workspace, run) or observed_proxied(
            conn, workspace, run, registered, True, application))
    # a proxied run that kept going: usage newer than the row's last_seen_at moves last_seen_at, requests and cost (bounded)
    live = [str(r[0]) for r in conn.execute(
        "SELECT g.run_id FROM cc_run_agents g WHERE g.workspace_id=%s AND g.application_id=%s AND g.source='proxy' "
        "AND g.last_seen_at > NOW()-INTERVAL '7 days' AND EXISTS (SELECT 1 FROM cc_llm_usage u WHERE u.run_id=g.run_id "
        "AND u.created_at > g.last_seen_at) ORDER BY g.last_seen_at DESC LIMIT %s", (workspace, application, AGENT_RUNS_MAX)).fetchall()]
    if live and app is None:
        app = store.get(conn, workspace, application)
        registered = list(app['agents']) if app else []
    for run in live:
        record_run(conn, workspace, application, run, observed_proxied(conn, workspace, run, registered, True, application))
    runs = runs + live
    if runs:
        conn.commit()  # derived facts, idempotent: kept even when the calling read rolls back
    return len(runs)
