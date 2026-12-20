"""Application proposals (never an application without an admin), per-agent view and run attribution on scratch PostgreSQL."""
import pytest
from _scratch_pg import requires_postgres
from test_workspace_api_pg import w, _h
from context_compiler import application_discovery as disc, application_store, runtime_store, workspace_store

pytestmark = requires_postgres


def _conn(w):
    import psycopg
    return psycopg.connect(w.dsn)


def test_proposal_needs_embedded_placement_and_never_creates_an_application(w):
    with _conn(w) as conn:
        with pytest.raises(workspace_store.WorkspaceWriteError, match='embedded_not_permitted'):
            disc.propose(conn, w.ws, 'sp_nobody', {'framework': 'crewai'})
        assert conn.execute('SELECT COUNT(*) FROM cc_applications').fetchone()[0] == 0
        runtime_store.set_runtime(conn, w.ws, {'placement': 'proxy_or_embedded'}, 'setup')
        assert disc.propose(conn, w.ws, 'sp_nobody', {'framework': 'crewai'}) == {'state': 'pending', 'name': 'crewai-app'}
        again = disc.propose(conn, w.ws, 'sp_nobody', {'framework': 'crewai'})
        assert again['state'] == 'pending'
        row = disc.proposals(conn, w.ws)[0]
        assert row['seen_count'] == 2 and row['state'] == 'pending'
        assert conn.execute('SELECT COUNT(*) FROM cc_applications').fetchone()[0] == 0
        with pytest.raises(workspace_store.WorkspaceWriteError, match='invalid_application_proposal'):
            disc.propose(conn, w.ws, 'sp_nobody', {'framework': 'bad name!'})
        with pytest.raises(workspace_store.WorkspaceWriteError, match='invalid_application_proposal'):
            disc.propose(conn, w.ws, 'sp_nobody', {'framework': 'x', 'prompt': 'no content fields'})


def test_pending_proposals_are_capped(w, monkeypatch):
    monkeypatch.setattr(disc, 'PENDING_MAX', 3)
    with _conn(w) as conn:
        runtime_store.set_runtime(conn, w.ws, {'placement': 'proxy_or_embedded'}, 'setup')
        for i in range(3):
            disc.propose(conn, w.ws, 'sp_nobody', {'framework': 'f', 'name': f'app{i}'})
        with pytest.raises(workspace_store.WorkspaceWriteError, match='proposal_limit'):
            disc.propose(conn, w.ws, 'sp_nobody', {'framework': 'f', 'name': 'app9'})


def test_admin_approves_or_dismisses_and_a_registered_credential_is_not_proposed(w):
    base = f'/api/w/{w.ws}/application-proposals'
    with _conn(w) as conn:
        runtime_store.set_runtime(conn, w.ws, {'placement': 'proxy_or_embedded'}, 'setup')
        disc.propose(conn, w.ws, 'sp_nobody', {'framework': 'adk'})
        disc.propose(conn, w.ws, 'sp_nobody', {'framework': 'autogen'})
        conn.commit()
    assert w.c.get(base, headers=_h(w, 'alice')).status_code == 403
    assert {p['name'] for p in w.c.get(base, headers=_h(w, 'wsadm')).json()['proposals']} == {'adk-app', 'autogen-app'}
    assert w.c.post(base + '/adk-app/approve', headers=_h(w, 'alice')).status_code == 403
    ok = w.c.post(base + '/adk-app/approve', headers=_h(w, 'wsadm'))
    assert ok.status_code == 201, ok.text
    assert ok.json()['name'] == 'adk-app' and ok.json()['integration_mode'] == 'embedded'
    assert w.c.post(base + '/adk-app/approve', headers=_h(w, 'wsadm')).status_code == 400  # no longer pending
    assert w.c.post(base + '/autogen-app/dismiss', headers=_h(w, 'wsadm')).status_code == 200
    assert w.c.post(base + '/nothing/approve', headers=_h(w, 'wsadm')).status_code == 404
    states = {p['name']: p['state'] for p in w.c.get(base, headers=_h(w, 'wsadm')).json()['proposals']}
    assert states == {'adk-app': 'approved', 'autogen-app': 'dismissed'}
    with _conn(w) as conn:  # a credential that IS an application is answered with it, nothing is proposed
        principal = application_store.get(conn, w.ws, ok.json()['application_id'])['principal_id']
        assert disc.propose(conn, w.ws, principal, {'framework': 'adk'})['state'] == 'registered'


def test_agents_under_an_application_and_discovered_ones_registered_by_an_admin(w):
    import uuid
    base = f'/api/w/{w.ws}/applications'
    app = w.c.post(base, headers=_h(w, 'wsadm'), json={'name': 'lab-x', 'environment': 'embedded-lab',
                                                      'integration_mode': 'embedded', 'agents': {'planner': {}}}).json()
    url = f"{base}/{app['application_id']}"
    assert w.c.get(url + '/agents', headers=_h(w, 'out')).status_code == 404
    empty = w.c.get(url + '/agents', headers=_h(w, 'alice')).json()
    assert [(a['agent'], a['registered'], a['runs']) for a in empty['agents']] == [('planner', True, 0)]
    run = str(uuid.uuid4())
    with _conn(w) as conn:
        conn.execute('INSERT INTO cc_runs(run_id, client) VALUES (%s, %s)', (run, 'embedded-lab'))
        application_store.attribute_run(conn, run, application_store.get(conn, w.ws, app['application_id']))
        conn.commit()
    listed = {a['name']: a for a in w.c.get(base, headers=_h(w, 'alice')).json()['applications']}
    assert listed['lab-x']['usage']['runs'] == 1 and listed['lab-x']['usage']['last_used']
    assert w.c.get(url + '/runs', headers=_h(w, 'alice')).json()['runs'][0]['run_id'] == run
    assert w.c.get(base + '/app_missing/runs', headers=_h(w, 'alice')).status_code == 404
    assert w.c.post(url + '/agents/executor/register', headers=_h(w, 'alice')).status_code == 403
    done = w.c.post(url + '/agents/executor/register', headers=_h(w, 'wsadm'))
    assert done.status_code == 200 and set(done.json()['agents']) == {'planner', 'executor'}
    assert w.c.post(url + '/agents/bad name/register', headers=_h(w, 'wsadm')).status_code in (400, 404)
