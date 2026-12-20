"""Credential ownership, heartbeat ordering, staleness and dashboard boundaries on scratch PostgreSQL."""
import pytest
from _scratch_pg import requires_postgres
from test_runtime_api_pg import w, _h
from test_workspace_api_pg import w as dashboard_w, _h as dashboard_headers
from context_compiler import application_store, agent_presence

pytestmark = requires_postgres
PATH = '/api/runtime/agents/heartbeat'


def _deploy(w):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        app = application_store.create(conn, w.a, {'name': 'Deployed', 'client_profile': 'codex',
            'agents': {'researcher': {}, 'writer': {}}}, 'setup')
        conn.execute('UPDATE cc_applications SET principal_id=%s WHERE application_id=%s', (w.sp, app['application_id']))
    return app


def payload(**overrides):
    return {'agent': 'researcher', 'instance_id': 'instance_1234567890', 'sdk_version': 'python/test',
        'config_version': 1, 'workspace_config_version': 0, 'sequence': 1,
        'health': {'queued_records': 2, 'records_dropped': 0}, **overrides}


def test_presence_authentication_ordering_staleness_and_config(w):
    import psycopg
    app = _deploy(w)
    assert w.c.post(PATH, json=payload()).status_code == 401
    assert w.c.post(PATH, json=payload(), headers=_h(w, who='bob')).status_code == 403
    assert w.c.post(PATH, json=payload(agent='invented'), headers=_h(w)).status_code == 403
    assert w.c.post(PATH, json=payload(workspace_id=w.b), headers=_h(w)).status_code == 400
    assert w.c.post(PATH, json=payload(config_version=2), headers=_h(w)).status_code == 400
    for invalid in (payload(health={'queued_records': True}), payload(health={'prompt': 'private'}),
                    payload(sequence=-1), payload(sdk_version='unsafe\nversion')):
        assert w.c.post(PATH, json=invalid, headers=_h(w)).status_code == 400
    assert w.c.post(PATH, content=b'x' * 4097, headers=_h(w)).status_code == 413
    response = w.c.post(PATH, json=payload(), headers=_h(w))
    assert response.status_code == 200, response.text
    assert response.json()['application_id'] == app['application_id']
    with psycopg.connect(w.dsn) as conn:
        rows = agent_presence.listing(conn, w.a)['agents']
        researcher = next(row for row in rows if row['agent_id'] == 'researcher')
        assert researcher['connection'] == 'connected'
        assert next(row for row in rows if row['agent_id'] == 'writer')['connection'] == 'unknown'
        # named agents registered and no runtime reported itself: no separate application-runtime row
        assert not [row for row in rows if row['agent_id'] is None]
        # this fixture's workspace permits the embedded runtime: stages follow the evidence
        assert researcher['onboarding']['stage'] == 'connected' and researcher['onboarding']['next_step'] == 'run_first_execution'
        assert next(row for row in rows if row['agent_id'] == 'writer')['onboarding']['stage'] == 'awaiting_connection'
        assert researcher['sdk_version'] == 'python/test' and researcher['config_version'] == 1
        assert not agent_presence.listing(conn, w.b)['agents']
        first = conn.execute('SELECT last_seen FROM cc_agent_instances').fetchone()[0]
    # Replaying an old sequence cannot refresh last_seen or overwrite health.
    assert w.c.post(PATH, json=payload(health={'records_dropped': 999}), headers=_h(w)).status_code == 200
    with psycopg.connect(w.dsn) as conn:
        last, health = conn.execute('SELECT last_seen,health FROM cc_agent_instances').fetchone()
        assert last == first and health['records_dropped'] == 0
        conn.execute("UPDATE cc_agent_instances SET last_seen=NOW()-INTERVAL '100 seconds'")
        row = next(row for row in agent_presence.listing(conn, w.a)['agents'] if row['agent_id'] == 'researcher')
        assert row['connection'] == 'delayed'
        conn.execute("UPDATE cc_agent_instances SET last_seen=NOW()-INTERVAL '6 minutes'")
        row = next(row for row in agent_presence.listing(conn, w.a)['agents'] if row['agent_id'] == 'researcher')
        assert row['connection'] == 'not_seen_recently'
        application_store.update(conn, w.a, app['application_id'], {'expected_version': 1, 'config': {}}, 'setup')
    assert w.c.post(PATH, json=payload(sequence=2), headers=_h(w)).status_code == 200
    with psycopg.connect(w.dsn) as conn:
        row = next(row for row in agent_presence.listing(conn, w.a)['agents'] if row['agent_id'] == 'researcher')
        assert row['expected_config_version'] == 2 and row['instances'][0]['config_version'] == 1
        application_store.update(conn, w.a, app['application_id'], {'expected_version': 2, 'status': 'disabled'}, 'setup')
    assert w.c.post(PATH, json=payload(sequence=3), headers=_h(w)).status_code in (401, 403)


def test_dashboard_presence_requires_workspace_membership(dashboard_w):
    path = f'/api/w/{dashboard_w.ws}/agent-status'
    assert dashboard_w.c.get(path, headers=dashboard_headers(dashboard_w, 'out')).status_code == 404
    response = dashboard_w.c.get(path, headers=dashboard_headers(dashboard_w, 'alice'))
    assert response.status_code == 200, response.text
    assert response.json()['agents'] == []


def test_python_sdk_connect_reaches_real_handler_and_database(w):
    import psycopg
    from urllib.parse import urlsplit
    from context_compiler.embedded import Runtime
    app = _deploy(w)
    def transport(method, url, headers, body):
        parsed = urlsplit(url)
        response = w.c.request(method, parsed.path + ('?' + parsed.query if parsed.query else ''),
                               headers=headers, content=body)
        return response.status_code, dict(response.headers), response.content
    runtime = Runtime('https://control.example.test', w.toks['sp']['token'], w.a,
                      transport=transport, background=False)
    try:
        from context_compiler.embedded_control import ControlError
        with pytest.raises(ControlError) as refused:
            runtime.connect('invented')
        assert refused.value.code == 'agent_not_registered'  # actionable: save the agent id first
        loaded = runtime.connect('researcher')
        assert loaded['application_id'] == app['application_id']
        with psycopg.connect(w.dsn) as conn:
            row = next(row for row in agent_presence.listing(conn, w.a)['agents'] if row['agent_id'] == 'researcher')
            assert row['connection'] == 'connected'
            assert row['instances'][0]['sdk_version'].startswith('python/')
    finally:
        runtime.close()


def _proxy_app(w, mode='proxy', agents=None):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        return application_store.create(conn, w.a, {'name': f'App-{mode}', 'client_profile': 'codex', 'integration_mode': mode,
                                                    'agents': agents if agents is not None else {'planner': {}}}, 'setup')


def _proxied(w, app, agent, age='0 seconds', requests=3):
    import psycopg
    import uuid
    run = str(uuid.uuid4())
    with psycopg.connect(w.dsn) as conn:
        conn.execute("INSERT INTO cc_runs(run_id, client, path) VALUES (%s, 'claude_code', 'proxy')", (run,))
        conn.execute("INSERT INTO cc_run_agents(run_id,agent_name,workspace_id,application_id,requests,cost_usd,source,last_seen_at) "
                     "VALUES (%s::uuid,%s,%s,%s,%s,0,'proxy',NOW()-%s::interval)",
                     (run, agent, w.a, app['application_id'], requests, age))


def _row(w, app, agent):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        rows = agent_presence.listing(conn, w.a)['agents']
    return next(r for r in rows if r['application_id'] == app['application_id'] and r['agent_id'] == agent)


def test_proxy_row_reports_recent_activity_and_stays_unknown(w):
    app = _proxy_app(w)
    _proxied(w, app, 'planner', requests=4)
    row = _row(w, app, 'planner')
    assert row['proxy_activity']['state'] == 'recent_activity'
    assert row['proxy_activity']['evidence']['requests_24h'] == 4 and row['proxy_activity']['evidence']['runs_24h'] == 1
    assert row['connection'] == 'unknown'
    assert row['onboarding']['online_claim'] is False and row['proxy_activity']['online_claim'] is False


def test_proxy_row_without_runs_reports_no_activity(w):
    app = _proxy_app(w)
    assert _row(w, app, 'planner')['proxy_activity']['state'] == 'no_activity'


def test_old_proxy_run_reports_no_recent_activity(w):
    app = _proxy_app(w)
    _proxied(w, app, 'planner', age='2 days')
    row = _row(w, app, 'planner')
    assert row['proxy_activity']['state'] == 'no_recent_activity' and row['proxy_activity']['evidence']['runs_24h'] == 0


def test_header_named_agent_gets_its_own_roster_row(w):
    app = _proxy_app(w, agents={'planner': {}, 'writer': {}})
    _proxied(w, app, 'planner')
    assert _row(w, app, 'planner')['proxy_activity']['state'] == 'recent_activity'
    writer = _row(w, app, 'writer')
    assert writer['registered'] is True and writer['proxy_activity']['state'] == 'no_activity'


def test_embedded_row_has_no_proxy_activity(w):
    app = _proxy_app(w, mode='embedded')
    assert 'proxy_activity' not in _row(w, app, 'planner')


def test_listing_marks_an_observed_agent_observe_only(w):
    """An agent all of whose recent runs carry the observe_only source step (an OTLP import) is `observe_only` in the
    agent registry listing; the badge reads this field, not the run's client label."""
    import psycopg
    from pathlib import Path
    fixture = Path(__file__).resolve().parents[2] / 'crates/cc-embed/tests/fixtures/managed/otlp_genai.json'
    with psycopg.connect(w.dsn) as conn:
        app = application_store.create(conn, w.a, {'name': 'Observed', 'client_profile': 'codex',
            'agents': {'support': {}, 'other': {}}}, 'setup')
        conn.execute('UPDATE cc_applications SET principal_id=%s WHERE application_id=%s', (w.sp, app['application_id']))
    r = w.c.post('/v1/traces', content=fixture.read_bytes(),
                 headers={**_h(w, host=False), 'Content-Type': 'application/json'})
    assert r.status_code == 200, r.text
    with psycopg.connect(w.dsn) as conn:
        rows = {row['agent_id']: row for row in agent_presence.listing(conn, w.a)['agents']}
    assert rows['support'].get('observe_only') is True
    assert 'observe_only' not in rows['other']
