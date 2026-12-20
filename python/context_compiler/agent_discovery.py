"""Agents an instrumented process reported before an admin registered them (autowire enrolment).

Nothing here registers an agent on its own: a process whose application does not list an agent id reports it; the control
plane records one PENDING proposal per application and agent id (counts and timestamps only, never content). A workspace
admin approves it (which adds the id to the application's saved agents through `application_discovery.register_agent`, the
same path as the Applications page) or dismisses it. The one exception is the workspace setting `auto_register`
(default off, `cc_workspace_settings.settings["agents"]["auto_register"]`): when it is on AND the process asked for it
(autowire `register_agents="auto"`), a new id is registered at once. Rust (`cc-embed` presence `agent_proposal`) makes the
decision; this module stores and calls it. A dismissed id stays dismissed whatever the setting says.
"""
from __future__ import annotations

import json

from context_compiler import agent_presence, application_discovery as discovery, application_store as store, workspace_store

KEYS = ('application_id', 'application_name', 'agent', 'framework', 'sdk_version', 'state', 'seen_count', 'first_seen', 'last_seen')
SETTINGS_KEY = 'agents'


def _bad(code):
    raise workspace_store.WorkspaceWriteError(code)


# -- the workspace setting ---------------------------------------------------------------------------------------------

def settings(conn, workspace) -> dict:
    """`{auto_register}` of a workspace (False when never set)."""
    row = conn.execute('SELECT settings -> %s FROM cc_workspace_settings WHERE workspace_id=%s', (SETTINGS_KEY, workspace)).fetchone()
    v = row[0] if row else None
    if isinstance(v, str):
        v = json.loads(v)
    return {'auto_register': bool(isinstance(v, dict) and v.get('auto_register') is True)}


def set_auto_register(conn, workspace, value, actor) -> dict:
    """Allow (or stop allowing) known applications to register new agent ids without approval. Audited."""
    if not isinstance(value, bool):
        _bad('invalid_agent_setting')
    old = settings(conn, workspace)
    new = {'auto_register': value}
    conn.execute('INSERT INTO cc_workspace_settings (workspace_id, settings, updated_by) '
                 'VALUES (%s, jsonb_build_object(%s::text, %s::jsonb), %s) '
                 'ON CONFLICT (workspace_id) DO UPDATE SET settings = cc_workspace_settings.settings || '
                 'jsonb_build_object(%s::text, %s::jsonb), updated_at = NOW(), updated_by = EXCLUDED.updated_by',
                 (workspace, SETTINGS_KEY, json.dumps(new), (actor or 'unknown')[:255], SETTINGS_KEY, json.dumps(new)))
    if old != new:
        from context_compiler import cost_store
        cost_store._audit(conn, actor, 'agents.auto_register', workspace, old, new)
    return new


# -- proposals ---------------------------------------------------------------------------------------------------------

def propose(conn, workspace, principal, body) -> dict:
    """The authenticated runtime's report of an agent id its application does not list. A registered id is answered
    `registered`; otherwise a pending proposal is recorded (never a registration), unless the workspace allows
    auto registration and the process asked for it."""
    if not isinstance(body, dict) or set(body) - {'agent', 'framework', 'sdk_version', 'auto'}:
        _bad('invalid_agent_proposal')
    if 'auto' in body and not isinstance(body['auto'], bool):
        _bad('invalid_agent_proposal')
    agent = body.get('agent')
    framework = str(body.get('framework') or '')[:64]
    if not isinstance(agent, str) or (framework and not discovery.NAME.fullmatch(framework)):
        _bad('invalid_agent_proposal')
    sdk = str(body.get('sdk_version') or '')[:80]
    app = store.resolve(conn, workspace, principal)
    if app is None:
        _bad('application_not_registered')
    if not discovery.embedded_permitted(conn, workspace):
        _bad('embedded_not_permitted')
    return propose_for(conn, workspace, app, agent, framework, sdk, bool(body.get('auto')), principal)


def propose_for(conn, workspace, app, agent, framework='', sdk='', auto_requested=False, principal='proxy') -> dict:
    """The proposal decision and its storage for a known application (autowire's report and the proxy's `X-CC-Agent`)."""
    aid = app['application_id']
    conn.execute('SELECT application_id FROM cc_applications WHERE application_id=%s FOR UPDATE', (aid,)).fetchone()
    row = conn.execute('SELECT state FROM cc_agent_proposals WHERE application_id=%s AND agent=%s', (aid, agent)).fetchone()
    pending = conn.execute("SELECT COUNT(*) FROM cc_agent_proposals WHERE application_id=%s AND state='pending'", (aid,)).fetchone()[0]
    auto = auto_requested and settings(conn, workspace)['auto_register']
    out = agent_presence.decide('agent_proposal', agent=agent, registered_agents=list(app['agents']), pending=pending,
                                already_pending=bool(row and row[0] == 'pending'), dismissed=bool(row and row[0] == 'dismissed'),
                                auto=auto)
    decision, new = out['decision'], out.get('new')
    base = {'agent': agent, 'application_id': aid}
    if decision == 'registered':
        return {**base, 'state': 'registered'}
    if decision == 'register':
        discovery.register_agent(conn, workspace, aid, agent, f'autowire:{principal}')
        _upsert(conn, workspace, aid, agent, framework, sdk, 'approved', row is not None)
        return {**base, 'state': 'registered', 'auto': True}
    _upsert(conn, workspace, aid, agent, framework, sdk, 'dismissed' if decision == 'dismissed' else 'pending', row is not None)
    return {**base, 'state': decision}


def _upsert(conn, workspace, aid, agent, framework, sdk, state, exists):
    if not exists:
        conn.execute('INSERT INTO cc_agent_proposals(workspace_id,application_id,agent,framework,sdk_version,state) VALUES (%s,%s,%s,%s,%s,%s)',
                     (workspace, aid, agent, framework, sdk, state))
        return
    conn.execute('UPDATE cc_agent_proposals SET seen_count=seen_count+1,last_seen=NOW(),framework=%s,sdk_version=%s,state=%s '
                 'WHERE application_id=%s AND agent=%s', (framework, sdk, state, aid, agent))


def proposals(conn, workspace) -> dict:
    out = []
    for r in conn.execute('SELECT p.application_id, a.name, p.agent, p.framework, p.sdk_version, p.state, p.seen_count, p.first_seen, p.last_seen '
                          'FROM cc_agent_proposals p JOIN cc_applications a ON a.application_id=p.application_id '
                          'WHERE p.workspace_id=%s ORDER BY p.last_seen DESC LIMIT 200', (workspace,)).fetchall():
        out.append({**dict(zip(KEYS, r)), 'first_seen': r[7].isoformat(), 'last_seen': r[8].isoformat()})
    return {'proposals': out, **settings(conn, workspace)}


def approve(conn, workspace, application_id, agent, actor):
    """Add the proposed agent id to the application's registered agents and close the proposal."""
    row = conn.execute('SELECT state FROM cc_agent_proposals WHERE workspace_id=%s AND application_id=%s AND agent=%s FOR UPDATE',
                       (workspace, application_id, agent)).fetchone()
    if row is None:
        return None
    if row[0] != 'pending':
        _bad('proposal_not_pending')
    app = discovery.register_agent(conn, workspace, application_id, agent, actor)
    if app is None:
        return None
    conn.execute("UPDATE cc_agent_proposals SET state='approved' WHERE application_id=%s AND agent=%s", (application_id, agent))
    return {'application_id': application_id, 'agent': agent, 'state': 'approved'}


def dismiss(conn, workspace, application_id, agent):
    n = conn.execute("UPDATE cc_agent_proposals SET state='dismissed' WHERE workspace_id=%s AND application_id=%s AND agent=%s AND state='pending'",
                     (workspace, application_id, agent)).rowcount
    return {'application_id': application_id, 'agent': agent, 'state': 'dismissed'} if n else None
