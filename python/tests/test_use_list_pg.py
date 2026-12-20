"""Application use list on a real database: API permissions, explicit grants reused (cc_catalog_grants), versions,
agent narrowing, observed counts, audit, RLS inventory and workspace erase."""
import psycopg
import pytest
from _scratch_pg import requires_postgres
from test_workspace_api_pg import w, _h  # noqa: F401
from context_compiler import catalog_store, rls, use_list_store, workspace_erase

pytestmark = requires_postgres


def _setup(w):
    with psycopg.connect(w.dsn) as conn:
        tool = catalog_store.add_asset(conn, w.fin_ns, 'tool', 'search', '', 'setup')
        server = catalog_store.add_asset(conn, w.fin_ns, 'mcp_server', 'github', '', 'setup')
        skill = catalog_store.add_asset(conn, w.fin_ns, 'skill', 'summarise', '', 'setup')
        conn.commit()
    app = w.c.post(f'/api/w/{w.ws}/applications', headers=_h(w, 'wsadm'),
                   json={'name': 'Support', 'client_profile': 'codex', 'agents': {'researcher': {}}}).json()
    return app, tool, server, skill


def test_use_list_api_grants_modes_narrowing_and_records(w):  # noqa: F811
    app, tool, server, skill = _setup(w)
    url = f'/api/w/{w.ws}/applications/{app["application_id"]}/use-list'
    assert w.c.get(url, headers=_h(w, 'alice')).status_code == 403  # a member, not a workspace admin
    assert w.c.get(url, headers=_h(w, 'out')).status_code == 404  # not in the workspace
    view = w.c.get(url, headers=_h(w, 'wsadm')).json()
    assert view['mode'] == 'observe' and view['deny_all'] is True and view['options']['modes'] == ['observe', 'enforce']
    assert {a['asset_id'] for a in view['kinds']['tool']['available']} == {tool}
    assert view['kinds']['skill']['available'][0]['asset_id'] == skill

    assert w.c.put(url, headers=_h(w, 'alice'), json={'expected_version': 1, 'add': [tool]}).status_code == 403
    r = w.c.put(url, headers=_h(w, 'wsadm'), json={'expected_version': 1, 'add': [tool, server]})
    assert r.status_code == 200, r.text
    assert r.json()['version'] == 2 and r.json()['effective'] == ['mcp_server:github', 'tool:search']
    assert w.c.put(url, headers=_h(w, 'wsadm'), json={'expected_version': 1, 'mode': 'enforce'}).status_code == 409
    assert w.c.put(url, headers=_h(w, 'wsadm'), json={'expected_version': 2, 'mode': 'block'}).status_code == 400
    assert w.c.put(url, headers=_h(w, 'wsadm'), json={'expected_version': 2, 'add': ['asset_nope']}).status_code == 400

    agent = f'/api/w/{w.ws}/applications/{app["application_id"]}/agents/researcher/use-list'
    widen = w.c.put(agent, headers=_h(w, 'wsadm'), json={'expected_version': 2, 'keep': ['skill:summarise']})
    assert widen.status_code == 400 and widen.json()['error'] == 'agent_cannot_widen'
    narrowed = w.c.put(agent, headers=_h(w, 'wsadm'), json={'expected_version': 2, 'keep': ['tool:search']})
    assert narrowed.status_code == 200, narrowed.text
    assert narrowed.json()['agents']['researcher']['effective'] == ['tool:search']
    ghost = f'/api/w/{w.ws}/applications/{app["application_id"]}/agents/ghost/use-list'
    assert w.c.put(ghost, headers=_h(w, 'wsadm'), json={'expected_version': 3, 'keep': []}).status_code == 400

    with psycopg.connect(w.dsn) as conn:
        # the grant is the existing explicit grant table, never a copy of the resource
        assert conn.execute('SELECT privilege FROM cc_catalog_grants WHERE principal=%s AND scope_id=%s',
                            (app['principal_id'], tool)).fetchone() == ('read',)
        actions = {r[0] for r in conn.execute('SELECT action FROM cc_audit_log').fetchall()}
        assert {'application_use_list_update', 'application_agent_use_list_update'} <= actions
        listed = use_list_store.load_for_principal(conn, app['principal_id'])
        assert listed['mode'] == 'observe' and listed['agents'] == {'researcher': ['tool:search']}
        d = use_list_store.core('use_list_decide', {'list': listed, 'workspace': w.ws, 'org': listed['org'],
                                                     'agent': 'researcher', 'key': 'mcp__github__create_issue'})
        assert (d['verdict'], d['reason']) == ('would_deny', 'agent_narrowed')
        assert use_list_store.load_for_principal(conn, 'sp_not_an_app') is None
        import time
        m = int(time.time()) // 60 * 60
        use_list_store.upsert_minutes(conn, {(m, w.ws, app['application_id'], 'search', 'allow', ''): 4,
                                             (m, w.ws, app['application_id'], 'delete_repo', 'would_deny',
                                              'not_in_use_list'): 2})
        conn.commit()

    obs = w.c.get(url + '/observed', headers=_h(w, 'wsadm')).json()
    assert obs['would_deny_calls'] == 2 and [u['name'] for u in obs['unused_grants']] == ['github']
    view = w.c.get(url, headers=_h(w, 'wsadm')).json()
    assert view['enforce_preview']['would_deny_calls'] == 2
    assert [g['seen'] for g in view['kinds']['tool']['granted']] == [4]
    used = w.c.get(f'/api/w/{w.ws}/resource-use', headers=_h(w, 'alice')).json()['used_by']
    assert used == {tool: 1, server: 1}

    r = w.c.put(url, headers=_h(w, 'wsadm'), json={'expected_version': 3, 'mode': 'enforce', 'remove': [server]})
    assert r.status_code == 200 and r.json()['mode'] == 'enforce' and r.json()['effective'] == ['tool:search']

    with psycopg.connect(w.dsn) as conn:
        out = workspace_erase.erase_workspace_data(conn, w.ws)
        assert out['cc_application_use_minutes'] == 2


def test_use_list_tables_are_in_the_rls_inventory():
    assert 'cc_application_use_minutes' in rls.DIRECT_TABLES
    assert rls.TENANCY['cc_application_use_minutes'] == 'direct'
    assert 'cc_application_use_minutes' in workspace_erase._BY_WORKSPACE


def test_new_and_existing_applications_default_to_observe(w):  # noqa: F811
    app, *_ = _setup(w)
    with psycopg.connect(w.dsn) as conn:
        assert conn.execute('SELECT use_list_mode FROM cc_applications WHERE application_id=%s',
                            (app['application_id'],)).fetchone() == ('observe',)
        catalog_store.ensure_schema(conn)  # idempotent re-run keeps it
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE cc_applications SET use_list_mode='open'")
