"""Real onboarding transaction, workspace authorization and credential secrecy."""
import pytest
from _scratch_pg import requires_postgres
from test_workspace_api_pg import w, _h
from context_compiler import application_store, workspace_store

pytestmark = requires_postgres


def test_onboarding_and_permissions(w):
    base = f'/api/w/{w.ws}/applications'
    body = {'name': 'Support', 'environment': 'production', 'client_profile': 'codex',
            'agents': {'researcher': {'evaluation': {'metrics': {'faithfulness': {'threshold': .9}}}}}}
    assert w.c.post(base, headers=_h(w, 'alice'), json=body).status_code == 403
    assert w.c.get(base, headers=_h(w, 'out')).status_code == 404
    result = w.c.post(base, headers=_h(w, 'wsadm'), json=body)
    assert result.status_code == 201, result.text
    app = result.json()
    assert 'client_secret' not in app
    assert w.c.post(base, headers=_h(w, 'wsadm'), json=body).status_code == 409
    url = base + '/' + app['application_id']
    assert w.c.get(url, headers=_h(w, 'alice')).json()['principal_id'] == app['principal_id']
    assert w.c.post(url + '/credentials', headers=_h(w, 'alice')).status_code == 403
    credential = w.c.post(url + '/credentials', headers=_h(w, 'wsadm'))
    assert credential.status_code == 200, credential.text
    assert credential.headers['cache-control'] == 'no-store'
    secret = credential.json()['client_secret']
    assert secret not in w.c.get(base, headers=_h(w, 'wsadm')).text
    assert w.c.patch(url, headers=_h(w, 'wsadm'), json={'expected_version': 0}).status_code == 409
    disabled = w.c.patch(url, headers=_h(w, 'wsadm'), json={'expected_version': 1, 'status': 'disabled'})
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()['version'] == 2
    assert w.c.post(url + '/credentials', headers=_h(w, 'wsadm')).status_code == 400
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        with pytest.raises(workspace_store.WorkspaceWriteError):
            application_store.resolve(conn, w.ws, app['principal_id'])


def test_federation_binds_only_the_application_identity(w):
    base = f'/api/w/{w.ws}/applications'
    app = w.c.post(base, headers=_h(w, 'wsadm'), json={'name': 'CI', 'client_profile': 'codex'}).json()
    url = base + '/' + app['application_id'] + '/federation'
    mapping = {'provider': 'oidc', 'issuer': 'https://login.example.com', 'audience': 'cc', 'match': 'ci-service'}
    bad = w.c.post(url, headers=_h(w, 'wsadm'), json={**mapping, 'principal_id': 'sp_other'})
    assert bad.status_code == 400
    result = w.c.post(url, headers=_h(w, 'wsadm'), json=mapping)
    assert result.status_code == 200, result.text
    assert result.json()['principal_id'] == app['principal_id']
    assert result.json()['workspace_id'] == w.ws


def test_workspace_defaults_are_versioned_and_inherited(w):
    endpoint = f'/api/w/{w.ws}/application-defaults'
    assert w.c.put(endpoint, headers=_h(w, 'alice'), json={}).status_code == 403
    body = {'expected_version': 0, 'config': {'evaluation': {'sample_rate': .1, 'metrics': {'task_completion': {'threshold': .9}}}}}
    result = w.c.put(endpoint, headers=_h(w, 'wsadm'), json=body)
    assert result.status_code == 200, result.text
    assert result.json()['version'] == 1
    assert w.c.put(endpoint, headers=_h(w, 'wsadm'), json=body).status_code == 409
    base = f'/api/w/{w.ws}/applications'
    app = w.c.post(base, headers=_h(w, 'wsadm'), json={'name': 'Support', 'client_profile': 'codex',
        'config': {'evaluation': {'sample_rate': 1, 'metrics': {'task_completion': {'threshold': .2}}}}}).json()
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        effective = application_store.resolve(conn, w.ws, app['principal_id'])
        assert effective['workspace_config_version'] == 1
        assert effective['effective_config']['evaluation']['sample_rate'] == .1
        assert effective['effective_config']['evaluation']['metrics']['task_completion']['threshold'] == .9


def test_embedded_application_defaults_to_the_embedded_sdk_profile(w):
    base = f'/api/w/{w.ws}/applications'
    listing = w.c.get(base, headers=_h(w, 'wsadm')).json()
    assert 'embedded_sdk' in listing['client_profiles']
    assert listing['client_profile_labels']['embedded_sdk'] == 'Embedded SDK'
    app = w.c.post(base, headers=_h(w, 'wsadm'), json={'name': 'Bot', 'integration_mode': 'embedded'})
    assert app.status_code == 201, app.text
    assert app.json()['client_profile'] == 'embedded_sdk'
    # a proxy (or both) application still has to name its profile
    assert w.c.post(base, headers=_h(w, 'wsadm'), json={'name': 'P', 'integration_mode': 'proxy'}).status_code == 400


def test_an_embedded_application_can_be_widened_and_then_mints_a_proxy_token(w):
    base = f'/api/w/{w.ws}/applications'
    app = w.c.post(base, headers=_h(w, 'wsadm'), json={'name': 'Widen', 'integration_mode': 'embedded'}).json()
    url = base + '/' + app['application_id']
    assert w.c.post(url + '/proxy-token', headers=_h(w, 'wsadm'), json={}).status_code == 400  # embedded only: no proxy token
    assert w.c.patch(url, headers=_h(w, 'wsadm'), json={'expected_version': app['version'], 'integration_mode': 'nope'}).status_code == 400
    widened = w.c.patch(url, headers=_h(w, 'wsadm'), json={'expected_version': app['version'], 'integration_mode': 'both'})
    assert widened.status_code == 200, widened.text
    assert widened.json()['integration_mode'] == 'both' and widened.json()['version'] == app['version'] + 1
    minted = w.c.post(url + '/proxy-token', headers=_h(w, 'wsadm'), json={})
    assert minted.status_code in (200, 201) and minted.json()['token'].startswith('ccwt_')
    # a plain edit that does not mention the mode keeps it
    again = w.c.patch(url, headers=_h(w, 'wsadm'), json={'expected_version': widened.json()['version'], 'status': 'active'})
    assert again.json()['integration_mode'] == 'both'
