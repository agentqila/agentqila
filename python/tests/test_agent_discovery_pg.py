"""Agent proposals (autowire enrolment): never a registration without an admin, unless the workspace allows auto and the
process asked for it. Scratch PostgreSQL. The decision is cc-embed's `agent_proposal` (Rust tests in presence.rs); a core
built before that op is replaced here by a faithful stand-in so the storage and route behaviour is still exercised."""
import re

import pytest
from _scratch_pg import requires_postgres
from test_workspace_api_pg import w, _h
from context_compiler import agent_discovery as ad, agent_presence, application_store, embedded_core, runtime_store, workspace_store

pytestmark = requires_postgres


def _core_has_op():
    out = embedded_core.handle('agent_presence', action='agent_proposal',
                               input={'agent': 'a', 'registered_agents': [], 'pending': 0, 'already_pending': False, 'auto': False})
    return out.get('ok') is True


@pytest.fixture(autouse=True)
def core(monkeypatch):
    """The real core when it has the op, else a stand-in with the same rules (presence.rs `agent_proposal`)."""
    if _core_has_op():
        return
    real = agent_presence.decide

    def decide(action, **i):
        if action != 'agent_proposal':
            return real(action, **i)
        bad = workspace_store.WorkspaceWriteError
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', i['agent']):
            raise bad('invalid_agent_proposal')
        if i['agent'] in i['registered_agents']:
            return {'ok': True, 'decision': 'registered'}
        if i.get('dismissed'):
            return {'ok': True, 'decision': 'dismissed'}
        if i['auto']:
            return {'ok': True, 'decision': 'register'}
        if not i['already_pending'] and i['pending'] >= 50:
            raise bad('proposal_limit')
        return {'ok': True, 'decision': 'pending', 'new': not i['already_pending']}
    monkeypatch.setattr(agent_presence, 'decide', decide)


def _conn(w):
    import psycopg
    return psycopg.connect(w.dsn)


def _app(w, agents=None):
    app = w.c.post(f'/api/w/{w.ws}/applications', headers=_h(w, 'wsadm'),
                   json={'name': 'lab-auto', 'environment': 'embedded-lab', 'integration_mode': 'embedded',
                         'agents': agents or {'planner': {}}}).json()
    with _conn(w) as conn:
        runtime_store.set_runtime(conn, w.ws, {'placement': 'proxy_or_embedded'}, 'setup')
        conn.commit()
        return app['application_id'], application_store.get(conn, w.ws, app['application_id'])['principal_id']


def test_unlisted_agent_becomes_a_pending_proposal_and_registers_nothing(w):
    aid, principal = _app(w)
    with _conn(w) as conn:
        assert ad.propose(conn, w.ws, principal, {'agent': 'planner'})['state'] == 'registered'
        got = ad.propose(conn, w.ws, principal, {'agent': 'writer', 'framework': 'crewai'})
        assert got == {'agent': 'writer', 'application_id': aid, 'state': 'pending'}
        ad.propose(conn, w.ws, principal, {'agent': 'writer', 'framework': 'crewai'})
        row = ad.proposals(conn, w.ws)['proposals'][0]
        assert row['seen_count'] == 2 and row['state'] == 'pending' and row['application_name'] == 'lab-auto'
        assert set(application_store.get(conn, w.ws, aid)['agents']) == {'planner'}
        for bad in ({'agent': 'bad name!'}, {'agent': 'x', 'prompt': 'no content'}, {'agent': 5}, {'agent': 'x', 'auto': 'yes'}):
            with pytest.raises(workspace_store.WorkspaceWriteError, match='invalid_agent_proposal'):
                ad.propose(conn, w.ws, principal, bad)
        with pytest.raises(workspace_store.WorkspaceWriteError, match='application_not_registered'):
            ad.propose(conn, w.ws, 'sp_nobody', {'agent': 'writer'})


def test_placement_must_allow_embedded_and_pending_is_capped(w, monkeypatch):
    aid, principal = _app(w)
    with _conn(w) as conn:
        runtime_store.set_runtime(conn, w.ws, {'placement': 'proxy_only'}, 'setup')
        with pytest.raises(workspace_store.WorkspaceWriteError, match='embedded_not_permitted'):
            ad.propose(conn, w.ws, principal, {'agent': 'writer'})
        runtime_store.set_runtime(conn, w.ws, {'placement': 'proxy_or_embedded'}, 'setup')
        for i in range(50):
            ad.propose(conn, w.ws, principal, {'agent': f'a{i}'})
        with pytest.raises(workspace_store.WorkspaceWriteError, match='proposal_limit'):
            ad.propose(conn, w.ws, principal, {'agent': 'one-too-many'})
        assert ad.propose(conn, w.ws, principal, {'agent': 'a3'})['state'] == 'pending'  # already pending: not a new one


def test_admin_approves_or_dismisses_through_the_routes(w):
    aid, principal = _app(w)
    base = f'/api/w/{w.ws}/agent-proposals'
    with _conn(w) as conn:
        ad.propose(conn, w.ws, principal, {'agent': 'writer'})
        ad.propose(conn, w.ws, principal, {'agent': 'critic'})
        conn.commit()
    assert w.c.get(base, headers=_h(w, 'alice')).status_code == 403
    listed = w.c.get(base, headers=_h(w, 'wsadm')).json()
    assert {p['agent'] for p in listed['proposals']} == {'writer', 'critic'} and listed['auto_register'] is False
    assert w.c.post(f'{base}/{aid}/writer/approve', headers=_h(w, 'alice')).status_code == 403
    ok = w.c.post(f'{base}/{aid}/writer/approve', headers=_h(w, 'wsadm'))
    assert ok.status_code == 201 and {k: ok.json()[k] for k in ('application_id', 'agent', 'state')} == {'application_id': aid, 'agent': 'writer', 'state': 'approved'}
    assert w.c.post(f'{base}/{aid}/writer/approve', headers=_h(w, 'wsadm')).status_code == 400  # no longer pending
    assert w.c.post(f'{base}/{aid}/critic/dismiss', headers=_h(w, 'wsadm')).status_code == 200
    assert w.c.post(f'{base}/{aid}/nobody/approve', headers=_h(w, 'wsadm')).status_code == 404
    with _conn(w) as conn:
        assert set(application_store.get(conn, w.ws, aid)['agents']) == {'planner', 'writer'}
        assert ad.propose(conn, w.ws, principal, {'agent': 'writer'})['state'] == 'registered'
        # a dismissal stands, even when auto registration is on and asked for
        ad.set_auto_register(conn, w.ws, True, 'wsadm')
        assert ad.propose(conn, w.ws, principal, {'agent': 'critic', 'auto': True})['state'] == 'dismissed'
        assert 'critic' not in application_store.get(conn, w.ws, aid)['agents']


def test_auto_registration_needs_the_workspace_setting_and_the_request(w):
    aid, principal = _app(w)
    url = f'/api/w/{w.ws}/agent-proposals/settings'
    with _conn(w) as conn:  # asked for, but the workspace has not allowed it: pending
        assert ad.propose(conn, w.ws, principal, {'agent': 'writer', 'auto': True})['state'] == 'pending'
        conn.commit()
    assert w.c.put(url, headers=_h(w, 'alice'), json={'auto_register': True}).status_code == 403
    assert w.c.put(url, headers=_h(w, 'wsadm'), json={'auto_register': 'yes'}).status_code in (400, 422)
    assert w.c.put(url, headers=_h(w, 'wsadm'), json={'auto_register': True}).json()['auto_register'] is True
    with _conn(w) as conn:
        assert ad.propose(conn, w.ws, principal, {'agent': 'reviewer'})['state'] == 'pending'  # allowed, but not asked for
        got = ad.propose(conn, w.ws, principal, {'agent': 'editor', 'auto': True})
        assert got == {'agent': 'editor', 'application_id': aid, 'state': 'registered', 'auto': True}
        assert 'editor' in application_store.get(conn, w.ws, aid)['agents']
        conn.commit()
    assert w.c.get(f'/api/w/{w.ws}/agent-proposals', headers=_h(w, 'wsadm')).json()['auto_register'] is True
    assert w.c.put(url, headers=_h(w, 'wsadm'), json={'auto_register': False}).json()['auto_register'] is False


def test_a_full_instance_roster_makes_room_from_stale_instances_only(w):
    """AgentCore starts a new instance per session: at the cap, instances unseen for an hour make room; live ones still refuse."""
    aid, principal = _app(w)
    with _conn(w) as conn:
        app = application_store.resolve(conn, w.ws, principal)
        body = lambda n: {'agent': 'planner', 'instance_id': f'instance_new_{n:012d}', 'sdk_version': 'python/test',
                          'config_version': app['version'], 'workspace_config_version': app['workspace_config_version'],
                          'sequence': 1, 'health': {}}
        fill = ("INSERT INTO cc_agent_instances(workspace_id,application_id,agent_id,instance_id,sdk_version,config_version,"
                "workspace_config_version,sequence,last_seen) SELECT %s,%s,'planner','old_'||g,'python/test',1,0,1,NOW()-%s*INTERVAL '1 minute' "
                "FROM generate_series(1,1000) g")
        conn.execute(fill, (w.ws, aid, 5))                        # 1000 instances seen 5 minutes ago: live enough to keep
        with pytest.raises(workspace_store.WorkspaceWriteError, match='agent_instance_limit'):
            agent_presence.beat(conn, w.ws, principal, body(1))
        conn.execute("UPDATE cc_agent_instances SET last_seen=NOW()-INTERVAL '2 hours' WHERE application_id=%s", (aid,))
        assert agent_presence.beat(conn, w.ws, principal, body(2))['ok'] is True   # all stale: room is made
        assert conn.execute('SELECT COUNT(*) FROM cc_agent_instances WHERE application_id=%s', (aid,)).fetchone()[0] == 1
