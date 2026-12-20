"""Authenticated embedded configuration and immutable run ownership on real PostgreSQL."""
import pytest
from _scratch_pg import requires_postgres
from test_runtime_api_pg import w, _h, _scope, _upload
from context_compiler import application_store as apps, runtime_api

pytestmark = requires_postgres


def test_department_prohibition_reaches_authenticated_runtime_and_evaluation(w):
    import psycopg
    from test_eval_ingest_pg import source
    from context_compiler import department_store, eval_runner
    source(w)
    with psycopg.connect(w.dsn) as conn:
        eval_runner.ensure_schema(conn)
        app = apps.create(conn, w.a, {'name': 'Department governed', 'client_profile': 'codex',
            'config': {'evaluation': {'enabled': True, 'metrics': {'tool_correctness': {}}}}}, 'setup')
        conn.execute('UPDATE cc_applications SET principal_id=%s WHERE application_id=%s', (w.sp, app['application_id']))
        mapping = department_store.mapping(conn, w.a)
        department_store.set_policy(conn, mapping['org_id'], mapping['department_id'],
            {'expected_version': 0, 'policy': {'schema_version': 1, 'permissions': {'enabled': False}}}, 'setup')
    settings = w.c.get('/api/runtime/application', headers=_h(w))
    assert settings.status_code == 200, settings.text
    assert settings.json()['effective_config']['evaluation']['enabled'] is False
    assert settings.json()['department_policy']['policy_version'] == 1
    result = w.c.post('/api/runtime/application/evaluate', headers=_h(w), json={'run_id': 'run1'})
    assert result.status_code == 200, result.text
    assert result.json()['status'] == 'disabled'


def test_saved_selection_runs_and_off_stops_it(w):
    import psycopg
    from test_eval_ingest_pg import source
    from context_compiler import eval_runner
    source_run, namespace, _ = source(w)
    with psycopg.connect(w.dsn) as conn:
        eval_runner.ensure_schema(conn)
        application = apps.create(conn, w.a, {'name': 'Selected evaluations', 'client_profile': 'codex',
            'config': {'evaluation': {'enabled': True, 'metrics': {
                'tool_correctness': {'threshold': .8}, 'faithfulness': {'threshold': .9},
                'mcp_schema_validity': {'threshold': 1}}}}}, 'setup')
        conn.execute('UPDATE cc_applications SET principal_id=%s WHERE application_id=%s', (w.sp, application['application_id']))
    body = {'run_id': 'run1', 'items': [{'item_id': 'one', 'input': 'Search Paris',
            'expected_tools': [{'name': 'search', 'args': {'q': 'Paris'}}]}],
            'outputs': {'one': {'output': 'Found Paris', 'tool_calls': [{'name': 'search', 'args': {'q': 'Paris'}}]}}}
    response = w.c.post('/api/runtime/application/evaluate', json=body, headers=_h(w))
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['scored'] == 1 and result['unscored'] == 2
    assert {row['metric'] for row in result['scores']} == {'tool_correctness', 'faithfulness', 'mcp_schema_validity'}
    replay = w.c.post('/api/runtime/application/evaluate', json=body, headers=_h(w))
    assert replay.status_code == 200 and replay.json()['replayed']
    denied = w.c.post('/api/runtime/application/evaluate', json=body, headers=_h(w, who='bob'))
    assert denied.status_code == 404
    injected = w.c.post('/api/runtime/application/evaluate', json={**body, 'metrics': ['task_completion']}, headers=_h(w))
    assert injected.status_code == 422
    with psycopg.connect(w.dsn) as conn:
        record = conn.execute('SELECT target_config FROM cc_eval_runs WHERE run_id=%s', (result['evaluation_id'],)).fetchone()[0]
        assert record['application_evaluation']['source_run_id'] == source_run
        assert conn.execute('SELECT COUNT(*) FROM cc_eval_outputs WHERE run_id=%s', (result['evaluation_id'],)).fetchone()[0] == 0
        apps.update(conn, w.a, application['application_id'], {'expected_version': 1, 'config': {'evaluation': {'enabled': False}}}, 'setup')
    off = w.c.post('/api/runtime/application/evaluate', json=body, headers=_h(w))
    assert off.status_code == 200 and off.json()['status'] == 'disabled'


def test_live_cost_is_committed_before_judging_and_daily_cap_is_shared(w, monkeypatch):
    import psycopg
    from test_eval_ingest_pg import source
    from test_eval_runner import CostlyJudge
    from context_compiler import application_eval, eval_runner
    source(w)
    with psycopg.connect(w.dsn) as conn:
        eval_runner.ensure_schema(conn)
        application = apps.create(conn, w.a, {'name': 'Budgeted evaluations', 'client_profile': 'codex',
            'config': {'evaluation': {'enabled': True, 'budget_usd': .0045,
                      'metrics': {'answer_relevancy': {'threshold': .8}}}}}, 'setup')
        conn.execute('UPDATE cc_applications SET principal_id=%s WHERE application_id=%s', (w.sp, application['application_id']))
    class Judge(CostlyJudge):
        def score(self, rubric, **kwargs):
            with psycopg.connect(w.dsn) as conn:
                spent = conn.execute('SELECT SUM(spend_usd) FROM cc_eval_runs WHERE workspace_id=%s', (w.a,)).fetchone()[0]
                assert float(spent) >= .004  # independently visible before the external call
            return super().score(rubric, **kwargs)
    judge = Judge()
    monkeypatch.setattr(application_eval, 'configured_judge', lambda *args, **kwargs: (judge, ''))
    body = {'run_id': 'run1', 'items': [{'item_id': 'one', 'input': 'Paris?'}], 'outputs': {'one': {'output': 'Paris'}}}
    first = w.c.post('/api/runtime/application/evaluate', json=body, headers=_h(w))
    assert first.status_code == 200, first.text
    assert first.json()['scored'] == 1 and first.json()['spend_usd'] == .004
    body['outputs']['one']['output'] = 'Paris, France'
    second = w.c.post('/api/runtime/application/evaluate', json=body, headers=_h(w))
    assert second.status_code == 200, second.text
    assert second.json()['status'] == 'capped'
    assert second.json()['scores'][0]['unscored_code'] == 'budget_capped'
    assert judge.calls == 1


def test_runtime_configuration_comes_from_identity_and_runs_keep_first_version(w):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        application = apps.create(conn, w.a, {'name': 'Embedded support', 'client_profile': 'codex',
            'config': {'evaluation': {'sample_rate': .1}},
            'agents': {'researcher': {'evaluation': {'sample_rate': 1}}}}, 'setup')
        conn.execute('UPDATE cc_applications SET principal_id=%s WHERE application_id=%s', (w.sp, application['application_id']))
        conn.commit()
    result = w.c.get('/api/runtime/application?agent=researcher&client=claude_code', headers=_h(w))
    assert result.status_code == 200, result.text
    assert result.json()['application_id'] == application['application_id']
    assert result.json()['client_profile'] == 'codex'
    assert result.json()['effective_config']['evaluation']['sample_rate'] == .1
    assert w.c.get('/api/runtime/application?agent=other', headers=_h(w)).status_code == 403
    assert w.c.get('/api/runtime/application', headers=_h(w, who='bob')).status_code == 404
    batch = [{**_scope(w), 'kind': 'run_begin', 'run_id': 'app-run', 'ts': 1, 'client': 'claude_code'}]
    uploaded = _upload(w, batch)
    assert uploaded.status_code == 200, uploaded.text
    rid = runtime_api.run_uuid(w.a, 'app-run')
    with psycopg.connect(w.dsn) as conn:
        assert conn.execute('SELECT client FROM cc_runs WHERE run_id=%s::uuid', (rid,)).fetchone()[0] == 'codex'
        assert conn.execute('SELECT config_version FROM cc_run_applications WHERE run_id=%s::uuid', (rid,)).fetchone()[0] == 1
        apps.update(conn, w.a, application['application_id'], {'expected_version': 1, 'config': {'evaluation': {'sample_rate': .05}}}, 'setup')
        conn.commit()
    assert w.c.get('/api/runtime/application', headers=_h(w)).json()['version'] == 2
    with psycopg.connect(w.dsn) as conn:
        assert conn.execute('SELECT config_version FROM cc_run_applications WHERE run_id=%s::uuid', (rid,)).fetchone()[0] == 1
        with pytest.raises(Exception, match='run_application_mismatch'):
            apps.attribute_run(conn, rid, None)
