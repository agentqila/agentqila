"""Ownership migration, same-tenant constraints and atomic customer setup on scratch PostgreSQL."""
import pytest
from _scratch_pg import requires_postgres
from test_workspace_api_pg import w, _h
from context_compiler import catalog_store, department_store as departments

pytestmark = requires_postgres


def test_department_routes_have_explicit_scope_and_permission():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES, ACCOUNT, WS_MEMBER
    routes = [('GET', '/api/account/departments'), ('POST', '/api/account/departments'),
              ('GET', '/api/account/departments/{department_id}/policy'),
              ('PUT', '/api/account/departments/{department_id}/policy'),
              ('GET', '/api/account/workspaces/{workspace_id}/department-preview/{department_id}'),
              ('PATCH', '/api/account/departments/{department_id}'),
              ('PUT', '/api/account/workspaces/{workspace_id}/department'),
              ('POST', '/api/account/onboarding/workspace'),
              ('POST', '/api/account/workspaces/{workspace_id}/applications/{application_id}/runs-access')]
    assert all(ROUTE_SCOPES[route] == ACCOUNT and route in ROUTE_PERMISSIONS for route in routes)
    assert ROUTE_SCOPES[('GET', '/api/w/{workspace_id}/department')] == WS_MEMBER


def test_policy_is_versioned_enforced_and_preview_matches_runtime(w):
    import psycopg
    from context_compiler import application_store as apps
    admin = _h(w, 'admin')
    dep = w.c.post('/api/account/departments', json={'name': 'Governed'}, headers=admin).json()
    path = f'/api/account/departments/{dep["id"]}/policy'
    policy = {'schema_version': 1, 'defaults': {'enabled': False},
              'permissions': {'judge_content': False, 'sample_rate': .2},
              'requirements': {'metrics': {'faithfulness': {'threshold': .9}}}}
    payload = {'expected_version': 0, 'policy': policy}
    assert w.c.put(path, json=payload, headers=_h(w, 'wsadm')).status_code == 403
    saved = w.c.put(path, json=payload, headers=admin)
    assert saved.status_code == 200, saved.text
    assert saved.json()['policy_version'] == 1
    assert w.c.put(path, json=payload, headers=admin).status_code == 409
    assert w.c.put(path, json={'expected_version': 1, 'policy': {'schema_version': 1, 'permissions': {'budget_usd': 10}}}, headers=admin).status_code == 400
    with psycopg.connect(w.dsn) as conn:
        app = apps.create(conn, w.ws, {'name': 'Inherited', 'client_profile': 'codex',
            'config': {'evaluation': {'enabled': True, 'judge_content': True, 'sample_rate': 1}},
            'agents': {'researcher': {'evaluation': {'sample_rate': .1}}}}, 'setup')
        grants = conn.execute('SELECT * FROM cc_catalog_grants ORDER BY principal,scope_id,privilege').fetchall()
    preview_path = f'/api/account/workspaces/{w.ws}/department-preview/{dep["id"]}'
    assert w.c.get(preview_path, headers=_h(w, 'wsadm')).status_code == 403
    preview = w.c.get(preview_path, headers=admin)
    assert preview.status_code == 200, preview.text
    rows = preview.json()['applications']
    root = next(row for row in rows if row['application_id'] == app['application_id'] and row['agent_id'] is None)
    assert root['after']['evaluation']['enabled'] is True
    assert root['after']['evaluation']['judge_content'] is False
    assert root['after']['evaluation']['sample_rate'] == .2
    version = preview.json()['mapping']['department_version']
    stale = w.c.put(f'/api/account/workspaces/{w.ws}/department', json={'department_id': dep['id'],
        'expected_version': version, 'expected_policy_version': 0}, headers=admin)
    assert stale.status_code == 409
    moved = w.c.put(f'/api/account/workspaces/{w.ws}/department', json={'department_id': dep['id'], 'expected_version': version}, headers=admin)
    assert moved.status_code == 200, moved.text
    with psycopg.connect(w.dsn) as conn:
        resolved = apps.resolve(conn, w.ws, app['principal_id'])
        assert resolved['effective_config'] == root['after']
        assert apps.resolve(conn, w.ws, app['principal_id'], 'researcher')['effective_config']['evaluation']['sample_rate'] == .1
        before_version = resolved['workspace_config_version']
        assert conn.execute('SELECT * FROM cc_catalog_grants ORDER BY principal,scope_id,privilege').fetchall() == grants
    detail = w.c.get(f'/api/w/{w.ws}/applications/{app["application_id"]}', headers=_h(w, 'wsadm')).json()
    assert detail['effective_config'] == root['after']
    assert detail['department_policy']['policy_version'] == 1
    assert w.c.put(path, json={'expected_version': 1, 'policy': {'schema_version': 1, 'permissions': {'enabled': False}}}, headers=admin).status_code == 200
    with psycopg.connect(w.dsn) as conn:
        resolved = apps.resolve(conn, w.ws, app['principal_id'])
        assert resolved['effective_config']['evaluation']['enabled'] is False
        assert resolved['workspace_config_version'] > before_version


def test_department_mapping_backfill_preserves_permissions(w):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        before = conn.execute('SELECT * FROM cc_workspace_members ORDER BY workspace_id,principal_id').fetchall()
        grants = conn.execute('SELECT * FROM cc_catalog_grants ORDER BY principal,scope_id,privilege').fetchall()
        initial = departments.mapping(conn, w.ws)
        assert initial['department_name'] == 'General'
        catalog_store.ensure_schema(conn)
        catalog_store.ensure_schema(conn)
        assert departments.mapping(conn, w.ws) == initial
        assert conn.execute('SELECT * FROM cc_workspace_members ORDER BY workspace_id,principal_id').fetchall() == before
        assert conn.execute('SELECT * FROM cc_catalog_grants ORDER BY principal,scope_id,privilege').fetchall() == grants
        conn.execute("INSERT INTO cc_organizations(org_id,name) VALUES ('org_other','Other')")
        catalog_store.ensure_schema(conn)
        other = departments.default_department(conn, 'org_other')
        with conn.transaction():
            with pytest.raises(psycopg.errors.ForeignKeyViolation):
                with conn.transaction():
                    conn.execute('UPDATE cc_workspace_departments SET department_id=%s WHERE workspace_id=%s', (other, w.ws))


def test_policy_update_does_not_deadlock_with_an_ownership_write(w):
    import psycopg
    import time
    from concurrent.futures import ThreadPoolExecutor
    with psycopg.connect(w.dsn) as owner, psycopg.connect(w.dsn) as writer, psycopg.connect(w.dsn, autocommit=True) as observer:
        department = departments.mapping(owner, w.ws)
        owner.execute("SET LOCAL lock_timeout='1500ms'")
        owner.execute('SELECT workspace_id FROM cc_workspaces WHERE workspace_id=%s FOR UPDATE', (w.ws,))
        writer.execute("SET statement_timeout='5s'")
        writer.commit()
        with ThreadPoolExecutor(max_workers=1) as executor:
            def save():
                out = departments.set_policy(writer, department['org_id'], department['department_id'],
                    {'expected_version': 0, 'policy': {'schema_version': 1, 'permissions': {'enabled': False}}}, 'test')
                writer.commit()
                return out
            pending = executor.submit(save)
            try:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    wait = observer.execute('SELECT wait_event_type FROM pg_stat_activity WHERE pid=%s', (writer.info.backend_pid,)).fetchone()
                    if wait and wait[0] == 'Lock':
                        break
                    time.sleep(.02)
                else:
                    pytest.fail('policy writer did not reach the workspace lock')
                departments.assign(owner, department['org_id'], w.ws, department['department_id'], 'test',
                                   expected_version=department['department_version'])
                owner.commit()
            finally:
                owner.rollback()
            assert pending.result(timeout=6)['policy_version'] == 1


def test_admin_department_crud_and_versioned_workspace_ownership(w):
    admin = _h(w, 'admin')
    assert w.c.post('/api/account/departments', json={'name': 'Finance'}, headers=_h(w, 'alice')).status_code == 403
    result = w.c.post('/api/account/departments', json={'name': 'Finance'}, headers=admin)
    assert result.status_code == 200, result.text
    department = result.json()
    assert w.c.post('/api/account/departments', json={'name': 'finance'}, headers=admin).status_code == 409
    mapping = w.c.get(f'/api/w/{w.ws}/department', headers=_h(w, 'alice')).json()
    assert w.c.get(f'/api/w/{w.ws}/department', headers=_h(w, 'out')).status_code == 404
    path = f'/api/account/workspaces/{w.ws}/department'
    body = {'department_id': department['id'], 'expected_version': mapping['department_version']}
    assert w.c.put(path, json=body, headers=_h(w, 'wsadm')).status_code == 403
    changed = w.c.put(path, json=body, headers=admin)
    assert changed.status_code == 200, changed.text
    assert w.c.put(path, json=body, headers=admin).status_code == 409
    archive = {'expected_version': department['version'], 'status': 'archived'}
    assert w.c.patch('/api/account/departments/' + department['id'], json=archive, headers=admin).status_code == 409


def test_simple_workspace_setup_is_atomic_and_idempotent(w):
    import psycopg
    admin = _h(w, 'admin')
    body = {'name': 'Accounts payable', 'request_id': 'setup-workspace-001'}
    first = w.c.post('/api/account/onboarding/workspace', json=body, headers=admin)
    assert first.status_code == 200, first.text
    out = first.json()
    replay = w.c.post('/api/account/onboarding/workspace', json=body, headers=admin)
    assert replay.status_code == 200 and replay.json()['replayed']
    assert replay.json()['workspace_id'] == out['workspace_id']
    conflict = w.c.post('/api/account/onboarding/workspace', json={**body, 'name': 'Changed'}, headers=admin)
    assert conflict.status_code == 409
    assert w.c.post('/api/account/onboarding/workspace', json={**body, 'request_id': 'second-attempt', 'department_id': 'dep_missing'}, headers=admin).status_code == 400
    with psycopg.connect(w.dsn) as conn:
        assert conn.execute('SELECT COUNT(*) FROM cc_workspaces WHERE name=%s', (body['name'],)).fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM cc_workspace_members WHERE workspace_id=%s AND principal_id=%s AND ws_role=%s', (out['workspace_id'], w.users['admin'].name, 'admin')).fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM cc_catalog_grants WHERE principal=%s AND scope_id=%s AND privilege=%s', (w.users['admin'].name, out['runs_namespace_id'], 'read')).fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM cc_workspace_tokens WHERE workspace_id=%s', (out['workspace_id'],)).fetchone()[0] == 0


def test_application_access_is_explicit_and_requires_account_admin(w):
    import psycopg
    from context_compiler import application_store
    with psycopg.connect(w.dsn) as conn:
        application = application_store.create(conn, w.ws, {'name': 'Customer app', 'client_profile': 'codex',
            'integration_mode': 'embedded'}, 'setup')
    path = f'/api/w/{w.ws}/applications/{application["application_id"]}'
    before = w.c.get(path, headers=_h(w, 'wsadm'))
    assert before.status_code == 200, before.text
    assert before.json()['integration_mode'] == 'embedded'
    assert before.json()['setup_checks']['resource_access'] == 'not_configured'
    grant = f'/api/account/workspaces/{w.ws}/applications/{application["application_id"]}/runs-access'
    assert w.c.post(grant, headers=_h(w, 'wsadm')).status_code == 403
    response = w.c.post(grant, headers=_h(w, 'admin'))
    assert response.status_code == 200, response.text
    after = w.c.get(path, headers=_h(w, 'wsadm')).json()
    assert after['setup_checks']['resource_access'] == 'configured'
    # evidence-only checks: nothing has connected or run yet, and the workspace is still proxy-only
    assert after['setup_checks']['authentication'] == 'not_observed'
    assert after['setup_checks']['execution_capture'] == 'not_observed'
    assert after['setup_checks']['embedded_placement'] == 'not_permitted'
    setup = w.c.get(path + '/setup', headers=_h(w, 'wsadm')).json()
    assert [v['name'] for v in setup['environment']][:4] == ['CC_URL', 'CC_WORKSPACE', 'CC_CLIENT_ID', 'CC_CLIENT_SECRET']
    assert all(v['value'] is None for v in setup['environment'] if v['secret'])
    assert 'proxy' not in setup and setup['embedded_permitted'] is False
    assert w.c.post(grant.replace(application['application_id'], 'app_missing'), headers=_h(w, 'admin')).status_code == 404


def test_every_workspace_has_exactly_one_same_org_department(w):
    """Legacy create (no department supplied) maps to its own org's General in the same request; the explicit path
    still works; no cross-org mapping can exist; nothing is left unmapped."""
    import psycopg
    admin = _h(w, 'admin')
    legacy = w.c.post('/api/account/workspaces', json={'name': 'Legacy created'}, headers=admin)
    assert legacy.status_code in (200, 201), legacy.text
    wid = legacy.json().get('id') or legacy.json().get('workspace_id')
    explicit = w.c.post('/api/account/onboarding/workspace', json={'name': 'Explicit', 'request_id': 'dept-inv-0001'}, headers=admin)
    assert explicit.status_code in (200, 201), explicit.text
    with psycopg.connect(w.dsn) as conn:
        general = conn.execute('SELECT department_id FROM cc_departments WHERE org_id=%s AND is_default', (catalog_store.catalog.ORG_DEFAULT,)).fetchone()[0]
        assert conn.execute('SELECT department_id,org_id FROM cc_workspace_departments WHERE workspace_id=%s', (wid,)).fetchall() == [(general, catalog_store.catalog.ORG_DEFAULT)]
        assert departments.unmapped_workspaces(conn) == []
        # a workspace in an org with no department row: General is created on demand, in that org
        conn.execute("INSERT INTO cc_organizations(org_id,name) VALUES ('org_nodept','No dept') ON CONFLICT DO NOTHING")
        did = departments.default_department(conn, 'org_nodept')
        assert conn.execute('SELECT org_id FROM cc_departments WHERE department_id=%s', (did,)).fetchone()[0] == 'org_nodept'
        conn.execute("INSERT INTO cc_workspaces(workspace_id,org_id,name) VALUES ('ws_nodept','org_nodept','X')")
        assert departments.unmapped_workspaces(conn) == ['ws_nodept']
        with pytest.raises(psycopg.errors.ForeignKeyViolation):  # cross-org mapping is refused by the composite key
            conn.execute("INSERT INTO cc_workspace_departments(workspace_id,org_id,department_id,updated_by) VALUES ('ws_nodept','org_nodept',%s,'t')", (general,))
        conn.rollback()


def test_create_workspace_accepts_an_optional_active_department(w):
    admin = _h(w, 'admin')
    dep = w.c.post('/api/account/departments', json={'name': 'Treasury'}, headers=admin).json()
    archived = w.c.post('/api/account/departments', json={'name': 'Old team'}, headers=admin).json()
    assert w.c.patch('/api/account/departments/' + archived['id'], json={'expected_version': archived['version'], 'status': 'archived'}, headers=admin).status_code == 200

    def create(name, **extra):
        return w.c.post('/api/account/workspaces', json={'name': name, **extra}, headers=admin)

    default = create('No department given')
    assert default.status_code == 200, default.text
    chosen = create('In Treasury', department_id=dep['id'])
    assert chosen.status_code == 200, chosen.text
    listed = {x['id']: x for x in w.c.get('/api/account/workspaces', headers=admin).json()['workspaces']}
    assert listed[chosen.json()['id']]['department_id'] == dep['id']
    assert listed[chosen.json()['id']]['department_name'] == 'Treasury'
    assert listed[default.json()['id']]['department_name'] == 'General'
    # an unknown, archived or non-string department is refused and nothing is created
    for bad in ('dep_missing', archived['id'], 7, ''):
        r = create(f'Refused {bad}', department_id=bad)
        assert r.status_code == 400, (bad, r.text)
    names = [x['name'] for x in w.c.get('/api/account/workspaces', headers=admin).json()['workspaces']]
    assert not any(n.startswith('Refused') for n in names)
    # admin only, as before
    assert w.c.post('/api/account/workspaces', json={'name': 'By alice', 'department_id': dep['id']}, headers=_h(w, 'alice')).status_code == 403
