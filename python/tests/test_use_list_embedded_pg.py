"""The application use list over the embedded path on PostgreSQL: the signed bundle carries the list, the host decides
it in Rust (enforce withholds, observe records would-deny), agent narrowing, drift after a use-list change until the
bundle is refreshed, unreadable facts, and the skills gate (GET /api/runtime/skills) in both modes."""
import time

import psycopg
import pytest
from _scratch_pg import requires_postgres
from test_runtime_api_pg import w, _h, _keys, _policy, _upload, _sql  # noqa: F401
from context_compiler import application_store as apps
from context_compiler import catalog_store, embedded_core as ec, runtime_api, use_list_store
from context_compiler import workspace_store as wstore

pytestmark = requires_postgres


def _setup(w, mode='observe'):
    """An application on the runtime's principal with agents researcher / writer; tool `search`, server `github` and
    skill `summarise` granted; skill `triage` available but not granted; researcher narrowed to `tool:search`."""
    with psycopg.connect(w.dsn) as conn:
        cat = conn.execute("SELECT catalog_id FROM cc_namespaces WHERE namespace_id='ns_default'").fetchone()[0]
        if conn.execute('SELECT 1 FROM cc_workspace_bindings WHERE workspace_id=%s AND catalog_id=%s',
                        (w.a, cat)).fetchone() is None:
            wstore.set_binding(conn, w.a, cat, 'read_only', 'setup')
        ids = {name: catalog_store.add_asset(conn, 'ns_default', kind, name, f'{name} resource', 'setup')
               for kind, name in (('tool', 'search'), ('mcp_server', 'github'), ('skill', 'summarise'),
                                  ('skill', 'triage'))}
        app = apps.create(conn, w.a, {'name': 'Embedded support', 'client_profile': 'codex',
                                      'agents': {'researcher': {}, 'writer': {}}}, 'setup')
        conn.execute('UPDATE cc_applications SET principal_id=%s WHERE application_id=%s', (w.sp, app['application_id']))
        aid = app['application_id']
        v = use_list_store.update(conn, w.a, aid, {'expected_version': 1, 'mode': mode,
                                                   'add': [ids['search'], ids['github'], ids['summarise']]}, 'setup')
        use_list_store.narrow(conn, w.a, aid, 'researcher', {'expected_version': v['version'], 'keep': ['tool:search']},
                              'setup')
        conn.commit()
    return aid, ids


CAPS = {'X-CC-SDK-Caps': 'use_list'}


def _runtime(w, caps=True):
    r = _policy(w, **(CAPS if caps else {}))
    assert r.status_code == 200, r.text
    k = _keys(w)
    rt, ans = ec.open_runtime(r.json()['bundle'], [{'kid': x['kid'], 'public': x['public']} for x in k['keys']],
                              k['iss'], [w.toks['sp']['token_id']], {'vault_key': '07' * 32},
                              now_server=int(time.time()))
    assert rt is not None, ans
    return rt


def _exec(rt, key, agent=None, rid='r1'):
    out = rt.tool_execute(rid, time.time(), key, 'run1', None, agent)
    assert out['ok'] is True, out
    return out


def _use_counts(w, aid):
    return {(t, v, r): n for t, v, r, n in _sql(
        w, 'SELECT tool, verdict, reason, SUM(count) FROM cc_application_use_minutes WHERE application_id=%s '
           'GROUP BY 1, 2, 3', (aid,))}


def test_observe_keeps_outcomes_and_records_would_deny(w):  # noqa: F811
    aid, _ = _setup(w, 'observe')
    rt = _runtime(w)
    facts = rt.facts()
    assert facts['use_list']['mode'] == 'observe' and facts['use_list']['granted'] == 3
    assert facts['use_list']['agents'] == {'researcher': 1}
    off = _exec(rt, 'delete_repo', agent='writer')  # unregistered, so the tool gate allows it; the list would not
    assert off['outcome'] == 'allowed' and off['records'][0]['would_deny'] == 'not_in_use_list'
    narrowed = _exec(rt, 'mcp__github__create_issue', agent='researcher', rid='r2')
    assert narrowed['outcome'] == 'allowed' and narrowed['records'][0]['would_deny'] == 'agent_narrowed'
    ok = _exec(rt, 'search', agent='researcher', rid='r3')
    assert ok['outcome'] == 'allowed' and 'would_deny' not in ok['records'][0]
    r = _upload(w, off['records'] + narrowed['records'] + ok['records'])
    assert r.status_code == 200 and r.json()['accepted'] == 3, r.text
    counts = _use_counts(w, aid)
    assert counts[('delete_repo', 'would_deny', 'not_in_use_list')] == 1
    assert counts[('mcp__github__create_issue', 'would_deny', 'agent_narrowed')] == 1
    assert counts[('search', 'allow', '')] == 1
    with psycopg.connect(w.dsn) as conn:
        obs = use_list_store.observed(conn, w.a, aid)
    assert obs['would_deny_calls'] == 2


def test_enforce_withholds_on_the_host_and_narrows_per_agent(w):  # noqa: F811
    aid, _ = _setup(w, 'enforce')
    rt = _runtime(w)
    assert rt.facts()['tools']['in_force'] is True
    out = _exec(rt, 'delete_repo', agent='writer')
    assert (out['outcome'], out['reason']) == ('withheld', 'not_in_use_list')
    # two registered agents: a check that names none is refused
    out = _exec(rt, 'search')
    assert (out['outcome'], out['reason']) == ('withheld', 'agent_required')
    out = _exec(rt, 'mcp__github__create_issue', agent='researcher')
    assert (out['outcome'], out['reason']) == ('withheld', 'agent_narrowed')
    assert _exec(rt, 'mcp__github__create_issue', agent='writer')['outcome'] == 'allowed'  # not narrowed
    assert _exec(rt, 'search', agent='researcher')['outcome'] == 'allowed'
    r = _upload(w, out['records'])
    assert r.status_code == 200, r.text
    assert _use_counts(w, aid)[('mcp__github__create_issue', 'deny', 'agent_narrowed')] == 1


def test_a_use_list_change_moves_the_generation_and_reports_drift_until_refresh(w):  # noqa: F811
    aid, ids = _setup(w, 'observe')
    rt = _runtime(w)
    before = rt.facts()['use_list']
    cfg = w.c.get('/api/runtime/application', headers=_h(w)).json()
    assert cfg['version'] == before['config_version']
    with psycopg.connect(w.dsn) as conn:
        use_list_store.update(conn, w.a, aid, {'expected_version': before['version'], 'mode': 'enforce',
                                               'remove': [ids['github']]}, 'setup')
        conn.commit()
    # the configuration generation moved: an instance still reporting the old one is drifted
    assert w.c.get('/api/runtime/application', headers=_h(w)).json()['version'] == before['config_version'] + 1
    beat = {'agent': None, 'instance_id': 'inst_' + 'a' * 20, 'sdk_version': 'python/0.2.0',
            'config_version': before['config_version'], 'workspace_config_version': cfg['workspace_config_version'],
            'sequence': 1, 'health': {}}
    r = w.c.post('/api/runtime/agents/heartbeat', headers=_h(w), json=beat)
    assert r.status_code == 200, r.text
    from context_compiler import agent_presence
    with psycopg.connect(w.dsn) as conn:
        status = agent_presence.listing(conn, w.a)
    row = next(r for r in status['agents'] if r['application_id'] == aid and r['agent_id'] is None)
    assert row['instances'][0]['config_current'] is False and row['current_instances'] == 0, row
    # an instance whose bundle was refreshed reports the new generation and is current again
    r = w.c.post('/api/runtime/agents/heartbeat', headers=_h(w),
                 json={**beat, 'config_version': before['config_version'] + 1, 'sequence': 2})
    assert r.status_code == 200, r.text
    with psycopg.connect(w.dsn) as conn:
        row = next(r for r in agent_presence.listing(conn, w.a)['agents'] if r['application_id'] == aid and r['agent_id'] is None)
    assert row['current_instances'] == 1, row
    # the refreshed bundle carries the new list and generation; the old bundle keeps deciding by its own until then
    fresh = _runtime(w).facts()['use_list']
    assert (fresh['mode'], fresh['version'], fresh['config_version']) == ('enforce', before['version'] + 1,
                                                                         before['config_version'] + 1)
    assert _exec(rt, 'mcp__github__x', agent='writer')['outcome'] == 'allowed'
    out = _exec(_runtime(w), 'mcp__github__x', agent='writer')
    # removing the grant also removes the catalog grant: the existing gate withholds first (any deny wins)
    assert (out['outcome'], out['reason']) == ('withheld', 'no_grant')


@pytest.mark.parametrize('mode,expect', [('enforce', ('withheld', 'use_list_unavailable')), ('observe', ('allowed', None))])
def test_unreadable_facts_fail_closed_in_enforce_and_are_skipped_in_observe(w, monkeypatch, mode, expect):  # noqa: F811
    _setup(w, mode)

    def boom(*a, **k):
        raise psycopg.OperationalError('facts unavailable')
    monkeypatch.setattr(use_list_store, 'load_for_principal', boom)
    rt = _runtime(w)
    use = rt.facts().get('use_list')
    out = _exec(rt, 'search', agent='writer')
    if mode == 'enforce':
        assert use['facts_unavailable'] is True and use['granted'] == 0
        assert (out['outcome'], out['reason']) == expect
    else:
        assert use is None  # observe skips the list: outcomes as without it
        assert out['outcome'] == 'allowed' and 'would_deny' not in out['records'][0]


def test_skills_gate_withholds_in_enforce_and_flags_in_observe(w):  # noqa: F811
    aid, _ = _setup(w, 'observe')
    r = w.c.get('/api/runtime/skills', headers=_h(w))
    assert r.status_code == 200, r.text
    got = {s['name']: (s['verdict'], s['delivered']) for s in r.json()['skills']}
    assert got == {'summarise': ('allow', True), 'triage': ('would_deny', True)}
    assert r.json()['would_deny'] == 1 and r.json()['mode'] == 'observe'
    assert next(s for s in r.json()['skills'] if s['name'] == 'triage')['reason'] == 'not_in_use_list'
    # the researcher keeps only tool:search: both skills are outside its list
    r = w.c.get('/api/runtime/skills?agent=researcher', headers=_h(w)).json()
    assert {s['name']: s['verdict'] for s in r['skills']} == {'summarise': 'would_deny', 'triage': 'would_deny'}
    assert w.c.get('/api/runtime/skills?agent=ghost', headers=_h(w)).status_code == 403
    with psycopg.connect(w.dsn) as conn:
        v = use_list_store.view(conn, w.a, aid)['version']
        use_list_store.update(conn, w.a, aid, {'expected_version': v, 'mode': 'enforce'}, 'setup')
        conn.commit()
    r = w.c.get('/api/runtime/skills', headers=_h(w)).json()
    assert [s['name'] for s in r['skills']] == ['summarise'] and r['withheld'] == 1
    r = w.c.get('/api/runtime/skills?agent=researcher', headers=_h(w)).json()
    assert r['skills'] == [] and r['withheld'] == 2
    counts = _use_counts(w, aid)
    assert counts[('skill:summarise', 'allow', '')] == 2
    assert counts[('skill:triage', 'would_deny', 'not_in_use_list')] == 2  # application and researcher (observe)
    assert counts[('skill:triage', 'deny', 'not_in_use_list')] == 2
    # the Skills tab: seen in use for the granted skill
    with psycopg.connect(w.dsn) as conn:
        view = use_list_store.view(conn, w.a, aid)
    assert [(g['name'], g['seen']) for g in view['kinds']['skill']['granted']] == [('summarise', 2)]
    # a credential that is not an application's has no skills surface
    assert w.c.get('/api/runtime/skills', headers=_h(w, who='alice')).status_code in (403, 404)


def test_a_runtime_that_is_not_an_application_gets_the_same_bundle_as_before(w):  # noqa: F811
    rt = _runtime(w)
    assert 'use_list' not in rt.facts()
    assert runtime_api.use_list_input is not None


def test_observe_flags_a_check_without_its_agent(w):  # noqa: F811
    aid, _ = _setup(w, 'observe')
    out = _exec(_runtime(w), 'search')
    assert out['outcome'] == 'allowed' and out['records'][0]['would_deny'] == 'agent_required'
    assert _runtime(w).facts()['use_list']['require_agent'] is True


@pytest.mark.parametrize('mode', ['observe', 'enforce'])
def test_an_sdk_without_the_use_list_capability(w, mode):  # noqa: F811
    aid, _ = _setup(w, mode)
    r = _policy(w)
    with psycopg.connect(w.dsn) as conn:
        checks = use_list_store.view(conn, w.a, aid)['setup_checks']
    if mode == 'enforce':  # silently not enforcing would be a hole: the bundle is refused
        assert (r.status_code, r.json()['error']) == (409, 'sdk_too_old_for_use_list')
        assert [c['code'] for c in checks] == ['sdk_too_old_for_use_list']
    else:  # observe: the list is omitted, outcomes unchanged, a setup check says why
        assert r.status_code == 200
        assert 'use_list' not in _runtime(w, caps=False).facts()
        assert [c['code'] for c in checks] == ['sdk_too_old_to_report_would_deny']
    # a capable SDK clears the check
    assert 'use_list' in _runtime(w).facts()
    with psycopg.connect(w.dsn) as conn:
        assert use_list_store.view(conn, w.a, aid)['setup_checks'] == []
