"""Hybrid attribution (autowire plan, FIRST CHECK): one application, an embedded agent and a proxied Claude Code session,
both in the agent registry with a source marker, decided by Rust (`agent_source`). Scratch Postgres only."""
import uuid

import pytest
from _scratch_pg import requires_postgres
from test_workspace_api_pg import w, _h  # noqa: F401
from test_agent_registry_pg import _conn, _make_app, _run as _embedded_run
from context_compiler import application_store as apps, workspace_store

pytestmark = requires_postgres


def _hybrid_app(w, name='hy'):
    r = w.c.post(f'/api/w/{w.ws}/applications', headers=_h(w, 'wsadm'),
                 json={'name': name, 'environment': 'local', 'integration_mode': 'both', 'client_profile': 'claude_code',
                       'agents': {'planner': {}}})
    assert r.status_code == 201, r.text
    return r.json()['application_id']


def _proxied_run(conn, w, app_id, client='claude_code', requests=2):
    """The shape the proxy writes: a run with path `proxy`, usage rows, attributed through the application principal."""
    run = str(uuid.uuid4())
    conn.execute("INSERT INTO cc_runs (run_id, client, path, errors) VALUES (%s, %s, 'proxy', 0)", (run, client))
    # what the proxy's TraceWriter does for a request made with the application principal's token
    workspace_store.attribute_run(conn, {'run_id': run, 'workspace': w.ws, 'principal': apps.get(conn, w.ws, app_id)['principal_id'],
                                         'chain': []})
    for _ in range(requests):
        conn.execute("INSERT INTO cc_llm_usage (created_at, model, input_tokens, output_tokens, request_id, run_id, "
                     "latency_ms, completion) VALUES (now(), 'claude-sonnet-4-5', 1000, 100, %s, %s, 500, 'complete')",
                     (str(uuid.uuid4()), run))
    return run


def test_a_proxied_session_and_an_embedded_agent_share_one_application_and_carry_a_source_marker(w):
    app_id = _hybrid_app(w)
    with _conn(w) as conn:
        _embedded_run(conn, w, app_id, ['planner'])
        _proxied_run(conn, w, app_id)
        conn.commit()
    listed = {a['name']: a for a in w.c.get(f'/api/w/{w.ws}/agent-registry', headers=_h(w, 'alice')).json()['agents']}
    assert listed['planner']['source'] == 'embedded'
    assert listed['claude_code']['source'] == 'proxied'
    assert [x['application_id'] for x in listed['planner']['applications']] == [app_id]
    one = w.c.get(f'/api/w/{w.ws}/agent-registry/claude_code', headers=_h(w, 'alice')).json()
    assert one['source'] == 'proxied'
    assert {x['application_id'] for x in one['applications']} == {app_id}  # ran under the application though never linked
    assert one['usage']['runs'] == 1 and one['usage']['requests'] == 2
    view = {x['agent']: x for x in w.c.get(f'/api/w/{w.ws}/applications/{app_id}/agents', headers=_h(w, 'alice')).json()['agents']}
    assert view['claude_code']['source'] == 'proxied' and view['planner']['source'] == 'embedded'
    # the same agent name seen both ways reads `both`
    with _conn(w) as conn:
        _embedded_run(conn, w, app_id, ['claude_code'])
        conn.commit()
    both = w.c.get(f'/api/w/{w.ws}/agent-registry/claude_code', headers=_h(w, 'alice')).json()
    assert both['source'] == 'both'


def test_the_proxy_token_is_the_applications_own_and_only_admins_mint_it(w):
    app_id = _hybrid_app(w)
    url = f'/api/w/{w.ws}/applications/{app_id}/proxy-token'
    assert w.c.post(url, headers=_h(w, 'alice'), json={}).status_code == 403
    assert w.c.post(f'/api/w/{w.ws}/applications/app_missing/proxy-token', headers=_h(w, 'wsadm'), json={}).status_code == 404
    got = w.c.post(url, headers=_h(w, 'wsadm'), json={})
    assert got.status_code == 200, got.text
    body = got.json()
    assert body['token'].startswith('ccwt_') and set(body) == {'token', 'token_id', 'prefix', 'expires_at'}
    assert got.headers['cache-control'] == 'no-store'
    with _conn(w) as conn:
        principal = conn.execute('SELECT principal_id FROM cc_applications WHERE application_id=%s', (app_id,)).fetchone()[0]
        row = conn.execute('SELECT principal_id FROM cc_workspace_tokens WHERE token_id=%s', (body['token_id'],)).fetchone()
        audit = conn.execute("SELECT COUNT(*) FROM cc_audit_log WHERE detail LIKE %s", (f"%{body['token']}%",)).fetchone()[0] \
            if _has_audit(conn) else 0
    assert row[0] == principal and audit == 0
    emb = _make_app(w, 'only-embedded')
    assert w.c.post(f'/api/w/{w.ws}/applications/{emb}/proxy-token', headers=_h(w, 'wsadm'), json={}).status_code == 400


def _has_audit(conn):
    return conn.execute("SELECT to_regclass('cc_audit_log')").fetchone()[0] is not None
