"""The workspace agent registry on scratch PostgreSQL: one identity per workspace and name, linked many-to-many to
applications, with each run recording workspace, application and agent so a shared agent's usage splits per application."""
import json
import uuid

import pytest
from _scratch_pg import requires_postgres
from test_workspace_api_pg import w, _h
from context_compiler import agent_registry as reg, application_store as apps, workspace_store

pytestmark = requires_postgres
T0 = 1_700_000_000_000


def _conn(w):
    import psycopg
    return psycopg.connect(w.dsn)


def _make_app(w, name, agents=None):
    r = w.c.post(f'/api/w/{w.ws}/applications', headers=_h(w, 'wsadm'),
                 json={'name': name, 'environment': 'embedded-lab', 'integration_mode': 'embedded', 'agents': agents or {}})
    assert r.status_code == 201, r.text
    return r.json()['application_id']


def _run(conn, w, app_id, labels):
    """A run attributed to the application whose execution tree holds one `agent` node per label, each with a model call."""
    run = str(uuid.uuid4())
    conn.execute('INSERT INTO cc_runs(run_id, client) VALUES (%s, %s)', (run, 'embedded-lab'))
    apps.attribute_run(conn, run, apps.get(conn, w.ws, app_id))
    for i, label in enumerate(labels):
        for xid, ty, parent, extra in ((f'ag{i}', 'agent', None, {}), (f'm{i}', 'model_call', f'ag{i}', {'request_id': f'{run[:8]}-r{i}'})):
            for n, phase in enumerate(('started', 'succeeded')):
                conn.execute(
                    "INSERT INTO cc_exec_events (workspace_id, event_id, run_id, exec_id, parent_exec_id, type, phase, label, "
                    "ts, links, fact) VALUES (%s,%s,%s::uuid,%s,%s,%s,%s,%s,to_timestamp(%s / 1000.0),'{}',%s::jsonb)",
                    (w.ws, f'{run[:8]}-{xid}-{n}', run, xid, parent, ty, phase, label if ty == 'agent' else None,
                     T0 + i * 10 + n, json.dumps(extra)))
        conn.execute("INSERT INTO cc_runtime_charges (workspace_id, request_id, period, model, input_tokens, output_tokens, micros) "
                     "VALUES (%s,%s,'2026-11','m',10,10,2000000) ON CONFLICT DO NOTHING", (w.ws, f'{run[:8]}-r{i}'))
    return run


def test_schema_has_registry_links_and_run_facts(w):
    with _conn(w) as conn:
        tables = {r[0] for r in conn.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='public'")}
    assert {'cc_agents', 'cc_agent_applications', 'cc_run_agents'} <= tables


def test_registering_on_an_application_creates_one_workspace_identity_shared_by_two_applications(w):
    a = _make_app(w, 'app-a', {'summarizer': {}})
    b = _make_app(w, 'app-b', {'summarizer': {}, 'planner': {}})
    with _conn(w) as conn:
        assert conn.execute('SELECT COUNT(*) FROM cc_agents WHERE workspace_id=%s AND name=%s', (w.ws, 'summarizer')).fetchone()[0] == 1
        links = {tuple(r) for r in conn.execute('SELECT agent_name, application_id FROM cc_agent_applications WHERE workspace_id=%s', (w.ws,))}
    assert links == {('summarizer', a), ('summarizer', b), ('planner', b)}
    listed = {x['name']: x for x in w.c.get(f'/api/w/{w.ws}/agent-registry', headers=_h(w, 'alice')).json()['agents']}
    assert {x['application_id'] for x in listed['summarizer']['applications']} == {a, b}
    assert [x['application_id'] for x in listed['planner']['applications']] == [b]
    assert w.c.get(f'/api/w/{w.ws}/agent-registry', headers=_h(w, 'out')).status_code == 404


def test_definition_is_validated_by_rust_and_only_admins_write(w):
    url = f'/api/w/{w.ws}/agent-registry/summarizer'
    body = {'owner': 'team-a', 'model': 'm1', 'tools': ['search', 'fetch', 'search']}
    assert w.c.put(url, headers=_h(w, 'alice'), json=body).status_code == 403
    ok = w.c.put(url, headers=_h(w, 'wsadm'), json=body)
    assert ok.status_code == 200, ok.text
    got = w.c.get(url, headers=_h(w, 'alice')).json()
    assert (got['name'], got['owner'], got['model'], got['tools']) == ('summarizer', 'team-a', 'm1', ['fetch', 'search'])
    assert w.c.put(url, headers=_h(w, 'wsadm'), json={'tools': 'x'}).status_code == 400
    assert w.c.put(url, headers=_h(w, 'wsadm'), json={'surprise': 1}).status_code == 400
    assert w.c.put(f'/api/w/{w.ws}/agent-registry/bad name', headers=_h(w, 'wsadm'), json={}).status_code in (400, 404)
    assert w.c.get(f'/api/w/{w.ws}/agent-registry/nobody', headers=_h(w, 'alice')).status_code == 404


def test_link_and_unlink_keep_the_application_agent_map_compatible(w):
    a = _make_app(w, 'app-a')
    base = f'/api/w/{w.ws}/agent-registry/summarizer'
    w.c.put(base, headers=_h(w, 'wsadm'), json={'owner': 'o'})
    assert w.c.put(f'{base}/applications/{a}', headers=_h(w, 'alice')).status_code == 403
    assert w.c.put(f'{base}/applications/app_missing', headers=_h(w, 'wsadm')).status_code == 404
    linked = w.c.put(f'{base}/applications/{a}', headers=_h(w, 'wsadm'))
    assert linked.status_code == 200, linked.text
    assert 'summarizer' in w.c.get(f'/api/w/{w.ws}/applications/{a}', headers=_h(w, 'alice')).json()['agents']
    assert w.c.put(f'{base}/applications/{a}', headers=_h(w, 'wsadm')).status_code == 200  # idempotent
    assert w.c.delete(f'{base}/applications/{a}', headers=_h(w, 'wsadm')).status_code == 200
    assert 'summarizer' not in w.c.get(f'/api/w/{w.ws}/applications/{a}', headers=_h(w, 'alice')).json()['agents']
    assert w.c.get(base, headers=_h(w, 'alice')).json()['applications'] == []  # identity survives the unlink
    # linking an agent nobody defined creates its identity
    assert w.c.put(f'/api/w/{w.ws}/agent-registry/newbie/applications/{a}', headers=_h(w, 'wsadm')).status_code == 200
    assert w.c.get(f'/api/w/{w.ws}/agent-registry/newbie', headers=_h(w, 'alice')).status_code == 200


def test_a_shared_agents_usage_splits_per_application_by_the_run_that_ran_it(w):
    a, b = _make_app(w, 'app-a', {'summarizer': {}}), _make_app(w, 'app-b', {'summarizer': {}})
    with _conn(w) as conn:
        _run(conn, w, a, ['summarizer'])
        _run(conn, w, b, ['summarizer'])
        _run(conn, w, b, ['summarizer', 'unregistered-one'])
        conn.commit()
    got = w.c.get(f'/api/w/{w.ws}/agent-registry/summarizer', headers=_h(w, 'alice')).json()
    by_app = {r['application_id']: r for r in got['applications']}
    assert by_app[a]['usage']['runs'] == 1 and by_app[b]['usage']['runs'] == 2
    assert got['usage']['runs'] == 3
    assert by_app[a]['usage']['share_pct'] + by_app[b]['usage']['share_pct'] == pytest.approx(100, abs=0.02)
    assert by_app[b]['usage']['share_pct'] > by_app[a]['usage']['share_pct']
    # one history: the run facts record workspace, application and agent
    with _conn(w) as conn:
        rows = conn.execute('SELECT workspace_id, application_id, agent_name FROM cc_run_agents WHERE agent_name=%s', ('summarizer',)).fetchall()
    assert len(rows) == 3 and {r[0] for r in rows} == {w.ws} and {r[1] for r in rows} == {a, b}
    # the per-application agents view (existing endpoint) is unchanged in shape and reads the same facts
    view = w.c.get(f'/api/w/{w.ws}/applications/{b}/agents', headers=_h(w, 'alice')).json()
    row = {x['agent']: x for x in view['agents']}
    assert row['summarizer']['registered'] and row['summarizer']['runs'] == 2
    assert row['unregistered-one']['registered'] is False and row['unregistered-one']['runs'] == 1
    assert row['summarizer']['applications_count'] == 2 and row['unregistered-one']['applications_count'] == 0


def test_backfill_from_existing_application_agent_maps_loses_nothing(w):
    a = _make_app(w, 'legacy')
    with _conn(w) as conn:
        conn.execute('DROP TABLE cc_agent_applications')
        conn.execute('DROP TABLE cc_agents CASCADE')
        conn.execute("UPDATE cc_applications SET agents=%s::jsonb WHERE application_id=%s", (json.dumps({'old-one': {}, 'old-two': {}}), a))
        conn.execute(apps.SCHEMA)
        names = {r[0] for r in conn.execute('SELECT name FROM cc_agents WHERE workspace_id=%s', (w.ws,))}
        links = {r[0] for r in conn.execute('SELECT agent_name FROM cc_agent_applications WHERE application_id=%s', (a,))}
        again = conn.execute(apps.SCHEMA)  # idempotent
    assert names == links == {'old-one', 'old-two'}


# -- run facts recorded at ingest, not when a view is read --
def _ingest(conn, w, app_id, run_name, labels):
    """Upload exec events for one run (an agent node and one model call per label) through the real batch writer."""
    import time
    from types import SimpleNamespace
    from context_compiler import embedded_core, runtime_api
    now = int(time.time() * 1000)
    recs = []
    for i, label in enumerate(labels):
        for n, phase in enumerate(('started', 'succeeded')):
            recs.append({'kind': 'exec', 'v': 1, 'event_id': f'{run_name}-ag{i}-{n}', 'run_id': run_name, 'ts': now + i * 10 + n,
                         'exec_id': f'ag{i}', 'type': 'agent', 'phase': phase, 'label': label})
            recs.append({'kind': 'exec', 'v': 1, 'event_id': f'{run_name}-m{i}-{n}', 'run_id': run_name, 'ts': now + i * 10 + n,
                         'exec_id': f'm{i}', 'parent_exec_id': f'ag{i}', 'type': 'model_call', 'phase': phase,
                         'request_id': f'{run_name}-r{i}'})
    principal = apps.get(conn, w.ws, app_id)['principal_id']
    facts = {'org': 'org_default', 'workspace': w.ws, 'principal': principal, 'chain': [principal]}
    out = embedded_core.handle('ingest_check', batch=recs, facts=facts)
    assert out.get('ok') is True and not out['refused'], out
    b = runtime_api._Batch(conn, SimpleNamespace(workspace=w.ws, credential_id=None, principal=principal), 'host1', time.time())
    for i in range(len(labels)):
        conn.execute("INSERT INTO cc_runtime_charges (workspace_id, request_id, period, model, input_tokens, output_tokens, micros) "
                     "VALUES (%s,%s,'2026-11','m',10,10,2000000) ON CONFLICT DO NOTHING", (w.ws, f'{run_name}-r{i}'))
    for r in out['accepted']:
        assert b.write(r) is None
    b.flush()
    conn.commit()
    return runtime_api.run_uuid(w.ws, run_name)


def _facts(conn, run):
    return {r[0]: (r[1], r[2], float(r[3])) for r in conn.execute(
        'SELECT agent_name, application_id, requests, cost_usd FROM cc_run_agents WHERE run_id=%s::uuid', (run,))}


def test_ingest_records_run_agent_facts_without_any_view_read(w):
    a = _make_app(w, 'app-a')
    with _conn(w) as conn:
        run = _ingest(conn, w, a, 'run-ing-1', ['planner', 'writer'])
        got = _facts(conn, run)
    assert set(got) == {'planner', 'writer'}
    assert all(v[0] == a and v[1] == 1 and v[2] == pytest.approx(2.0) for v in got.values())


def test_reingest_is_idempotent(w):
    a = _make_app(w, 'app-a')
    with _conn(w) as conn:
        run = _ingest(conn, w, a, 'run-ing-2', ['planner', 'writer'])
        first = _facts(conn, run)
        _ingest(conn, w, a, 'run-ing-2', ['planner', 'writer'])
        assert _facts(conn, run) == first


def test_a_failure_recording_agent_facts_does_not_drop_the_run(w, monkeypatch):
    a = _make_app(w, 'app-a')
    monkeypatch.setattr(reg, 'record_run', lambda *x, **k: (_ for _ in ()).throw(RuntimeError('boom')))
    with _conn(w) as conn:
        run = _ingest(conn, w, a, 'run-ing-3', ['planner'])
        assert conn.execute('SELECT COUNT(*) FROM cc_exec_events WHERE run_id=%s::uuid', (run,)).fetchone()[0] == 4
        assert _facts(conn, run) == {}
    monkeypatch.undo()
    with _conn(w) as conn:  # the lazy read still fills a run that has no facts
        assert reg.record_application_runs(conn, w.ws, a) == 1
        assert set(_facts(conn, run)) == {'planner'}



def test_an_agent_names_an_accountable_user_and_unowned_ones_are_counted(w):
    """owner_principal_id: Rust decides who may be named (an active user); the free-text owner stays as the fallback."""
    url = f'/api/w/{w.ws}/agent-registry/summarizer'
    alice, bob = w.users['alice'].name, w.users['bob'].name
    assert w.c.put(url, headers=_h(w, 'wsadm'), json={'owner': 'team-a'}).status_code == 200
    listed = w.c.get(f'/api/w/{w.ws}/agent-registry', headers=_h(w, 'alice')).json()
    row = {a['name']: a for a in listed['agents']}['summarizer']
    assert (row['owner_chip']['state'], row['owner_chip']['label']) == ('legacy', 'team-a')  # old text, no person yet
    assert listed['owners']['unowned'] == listed['owners']['total'] >= 1
    ok = w.c.put(url, headers=_h(w, 'wsadm'), json={'owner': 'team-a', 'owner_principal_id': alice})
    assert ok.status_code == 200, ok.text
    assert ok.json()['owner_chip']['state'] == 'owned' and ok.json()['owner_principal_id'] == alice
    after = w.c.get(f'/api/w/{w.ws}/agent-registry', headers=_h(w, 'alice')).json()
    assert after['owners']['unowned'] == after['owners']['total'] - 1
    # a definition that does not mention the person leaves the owner as it is; null clears it
    assert w.c.put(url, headers=_h(w, 'wsadm'), json={'model': 'm2'}).json()['owner_principal_id'] == alice
    assert w.c.put(url, headers=_h(w, 'wsadm'), json={'owner_principal_id': None}).json()['owner_chip']['state'] == 'unowned'
    # refusals come from Rust: unknown, not a user
    for who in ('nobody-here', 'grp_' + '0' * 16):
        r = w.c.put(url, headers=_h(w, 'wsadm'), json={'owner_principal_id': who})
        assert r.status_code == 400, r.text
    with _conn(w) as conn:
        conn.execute("UPDATE cc_principals SET status = 'disabled' WHERE principal_id = %s", (bob,))
        conn.commit()
    assert w.c.put(url, headers=_h(w, 'wsadm'), json={'owner_principal_id': bob}).status_code == 400


def test_the_owner_backfill_assigns_only_an_exact_match_and_runs_once(w):
    from context_compiler import catalog_store
    alice = w.users['alice'].name
    with _conn(w) as conn:
        for n, o in (('a1', alice), ('a2', 'someone else'), ('a3', None)):
            conn.execute('INSERT INTO cc_agents(workspace_id,name,owner) VALUES (%s,%s,%s)', (w.ws, n, o))
        assert catalog_store.apply_owner_migration(conn) == 1
        assert catalog_store.apply_owner_migration(conn) == 0  # the marker
        got = dict(conn.execute('SELECT name, owner_principal_id FROM cc_agents WHERE workspace_id=%s', (w.ws,)).fetchall())
        conn.commit()
    assert (got['a1'], got['a2'], got['a3']) == (alice, None, None)


def test_the_tokens_page_names_role_and_owner(w):
    bob = w.users['bob'].name
    t = w.c.post(f'/api/w/{w.ws}/tokens', headers=_h(w, 'bob'), json={'name': 'laptop', 'expires_days': 30})
    assert t.status_code in (200, 201), t.text
    rows = w.c.get('/api/account/tokens', headers=_h(w, 'admin')).json()['tokens']
    mine = [r for r in rows if r['principal_id'] == bob][0]
    assert mine['principal_kind'] == 'user' and mine['owner_chip']['role'] == 'user'
    with _conn(w) as conn:  # a token held by a service principal: owner named, then unowned
        conn.execute("INSERT INTO cc_principals(principal_id, kind, display_name, owner_principal_id) VALUES ('sp_t1','service_principal','ci-bot',%s)", (bob,))
        conn.execute("INSERT INTO cc_principals(principal_id, kind, display_name) VALUES ('sp_t2','service_principal','cron')")
        for sp in ('sp_t1', 'sp_t2'):
            conn.execute("INSERT INTO cc_workspace_tokens(token_id, kind, principal_id, workspace_id, name, prefix, token_hash, expires_at, created_by) "
                         "VALUES (%s,'workspace_token',%s,%s,'svc','ccwt_x',repeat('h',64),NOW() + interval '1 day','setup')", (sp[3:].ljust(16, '0'), sp, w.ws))
        conn.commit()
    rows = {r['principal_id']: r for r in w.c.get('/api/account/tokens', headers=_h(w, 'admin')).json()['tokens']}
    assert (rows['sp_t1']['principal_kind'], rows['sp_t1']['owner_chip']['role'], rows['sp_t1']['owner_chip']['state']) == ('service_principal', 'service', 'owned')
    assert rows['sp_t2']['owner_chip']['label'] == 'Unowned'


def test_schema_has_agent_header_and_last_seen_columns(w):
    with _conn(w) as conn:
        cols = {(r[0], r[1]) for r in conn.execute(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema=current_schema() "
            "AND table_name IN ('cc_runs','cc_run_agents')")}
    assert ('cc_runs', 'agent_header') in cols and ('cc_run_agents', 'last_seen_at') in cols


def test_record_run_moves_last_seen_on_every_upsert(w):
    a = _make_app(w, 'app-a')
    run = str(uuid.uuid4())
    usage = {'planner': {'requests': 1, 'cost': 1.0}}
    with _conn(w) as conn:
        conn.execute('INSERT INTO cc_runs(run_id, client) VALUES (%s, %s)', (run, 'embedded-lab'))
        reg.record_run(conn, w.ws, a, run, usage)
        first = conn.execute('SELECT last_seen_at FROM cc_run_agents WHERE run_id=%s::uuid', (run,)).fetchone()[0]
        conn.commit()  # NOW() is the transaction start: the second upsert must run in a later transaction
        reg.record_run(conn, w.ws, a, run, usage)
        second = conn.execute('SELECT last_seen_at FROM cc_run_agents WHERE run_id=%s::uuid', (run,)).fetchone()[0]
    assert second > first


def _proxied_run(conn, w, app_id, header, client='claude_code'):
    """A run the proxy served for the application: a client label, optional `X-CC-Agent`, one usage row."""
    run = str(uuid.uuid4())
    conn.execute("INSERT INTO cc_runs(run_id, client, path, agent_header) VALUES (%s, %s, 'proxy', %s)", (run, client, header))
    apps.attribute_run(conn, run, apps.get(conn, w.ws, app_id))
    conn.execute('INSERT INTO cc_llm_usage (model, input_tokens, output_tokens, run_id, request_id) VALUES (%s,%s,%s,%s::uuid,%s)',
                 ('m', 10, 10, run, str(uuid.uuid4())))
    conn.commit()
    return run


def _recorded(conn, w, run):
    return conn.execute('SELECT agent_name, source FROM cc_run_agents WHERE run_id=%s::uuid', (run,)).fetchall()


def test_a_registered_header_records_the_run_under_that_agent(w):
    a = _make_app(w, 'app-a', {'planner': {}})
    with _conn(w) as conn:
        run = _proxied_run(conn, w, a, 'planner')
        reg.record_application_runs(conn, w.ws, a)
        assert _recorded(conn, w, run) == [('planner', 'proxy')]


def test_an_unregistered_header_records_the_client_label_and_a_pending_proposal(w):
    a = _make_app(w, 'app-a', {'planner': {}})
    with _conn(w) as conn:
        run = _proxied_run(conn, w, a, 'writer')
        reg.record_application_runs(conn, w.ws, a)
        assert _recorded(conn, w, run) == [('claude_code', 'proxy')]
        assert conn.execute('SELECT state FROM cc_agent_proposals WHERE application_id=%s AND agent=%s', (a, 'writer')).fetchone()[0] == 'pending'
        assert conn.execute('SELECT COUNT(*) FROM cc_agents WHERE workspace_id=%s AND name=%s', (w.ws, 'writer')).fetchone()[0] == 0


def test_a_dismissed_header_is_not_proposed_again(w):
    a = _make_app(w, 'app-a', {'planner': {}})
    with _conn(w) as conn:
        _proxied_run(conn, w, a, 'writer')
        reg.record_application_runs(conn, w.ws, a)
        conn.execute("UPDATE cc_agent_proposals SET state='dismissed' WHERE application_id=%s AND agent='writer'", (a,))
        conn.commit()
        _proxied_run(conn, w, a, 'writer')
        reg.record_application_runs(conn, w.ws, a)
        assert conn.execute('SELECT state FROM cc_agent_proposals WHERE application_id=%s AND agent=%s', (a, 'writer')).fetchone()[0] == 'dismissed'


def test_a_continuing_proxied_run_moves_last_seen_requests_and_cost(w):
    a = _make_app(w, 'app-a', {'planner': {}})
    with _conn(w) as conn:
        run = _proxied_run(conn, w, a, 'planner')
        reg.record_application_runs(conn, w.ws, a)
        conn.execute("UPDATE cc_run_agents SET last_seen_at=NOW()-INTERVAL '1 hour' WHERE run_id=%s::uuid", (run,))
        conn.execute('INSERT INTO cc_llm_usage (model, input_tokens, output_tokens, run_id, request_id) VALUES (%s,%s,%s,%s::uuid,%s)',
                     ('m', 10, 10, run, str(uuid.uuid4())))
        conn.commit()
        reg.record_application_runs(conn, w.ws, a)
        requests, age = conn.execute("SELECT requests, EXTRACT(EPOCH FROM NOW()-last_seen_at) FROM cc_run_agents WHERE run_id=%s::uuid", (run,)).fetchone()
    assert requests == 2 and age < 600
