import contextlib
import pytest
from _scratch_pg import requires_postgres
from test_runtime_api_pg import w, _h, _upload, _usage, _sql
from context_compiler import catalog_store, workspace_store, runtime_api, eval_runner

pytestmark = requires_postgres


def source(w):
    import psycopg
    assert _upload(w, [_usage('evaluation-source')]).status_code == 200
    run = runtime_api.run_uuid(w.a, 'run1')
    with psycopg.connect(w.dsn) as c:
        catalog = catalog_store.create_catalog(c, 'Evaluation fixtures', 'test')
        namespace = catalog_store.create_namespace(c, catalog, 'Evidence', 'test')
        workspace_store.set_binding(c, w.a, catalog, 'read_write', 'test')
        catalog_store.set_grant(c, w.sp, catalog, 'read', 'test')
        catalog_store.assign_runs(c, namespace, [run], 'test')
    return run, namespace, catalog


def payload():
    return {'run_id': 'run1', 'evaluator': 'contract', 'version': 1, 'dataset': 'incident',
            'synthetic': True, 'checks': {'correct': True, 'unsafe': False, 'unknown': None}}


def test_persist_readback_replay_conflict_and_missing_are_distinct(w):
    import psycopg
    run, namespace, _ = source(w)
    first = w.c.post('/api/runtime/evaluations', json=payload(), headers=_h(w))
    assert first.status_code == 200, first.text
    result = first.json()
    assert (result['passed'], result['failed'], result['unscored']) == (1, 1, 1)
    assert result['source_run_id'] == run
    replay = w.c.post('/api/runtime/evaluations', json=payload(), headers=_h(w))
    assert replay.status_code == 200 and replay.json()['replayed']
    changed = payload(); changed['checks']['unsafe'] = True
    assert w.c.post('/api/runtime/evaluations', json=changed, headers=_h(w)).status_code == 409
    assert _sql(w, 'SELECT count(*) FROM cc_eval_scores') == [(3,)]
    @contextlib.contextmanager
    def conn():
        with psycopg.connect(w.dsn) as c: yield c
    store = eval_runner.PgStore(conn, workspace_id=w.a, namespaces=[namespace])
    report = eval_runner.report(store, result['evaluation_id'])
    assert report['labelling'] == 'reference checks only; no judge was used'
    assert report['cost']['spend_usd'] == 0
    assert len(report['scores']) == 3
    assert eval_runner.PgStore(conn, workspace_id=w.b).get_run(result['evaluation_id']) is None
    assert eval_runner.PgStore(conn, workspace_id=w.a, namespaces=[]).get_run(result['evaluation_id']) is None
    assert _sql(w, 'SELECT count(*) FROM cc_cbe_evaluations') == [(0,)]


def test_runtime_auth_ownership_and_revoked_catalog_permission(w):
    import psycopg
    _, _, catalog = source(w)
    assert w.c.post('/api/runtime/evaluations', json=payload()).status_code == 401
    assert w.c.post('/api/runtime/evaluations', json=payload(), headers=_h(w, who='alice')).status_code == 404
    assert w.c.post('/api/runtime/evaluations', json=payload(), headers=_h(w, who='bob')).status_code in (403, 404)
    with psycopg.connect(w.dsn) as c: catalog_store.revoke_grant(c, w.sp, catalog)
    assert w.c.post('/api/runtime/evaluations', json=payload(), headers=_h(w)).status_code == 403
    assert _sql(w, 'SELECT count(*) FROM cc_eval_runs') == [(0,)]


def test_concurrent_replay_versions_and_catalog_reassignment(w):
    import psycopg
    from concurrent.futures import ThreadPoolExecutor
    from context_compiler import eval_ingest
    run, namespace, catalog = source(w)
    def write():
        with psycopg.connect(w.dsn) as c:
            return eval_ingest.persist(c, w.a, run, namespace, payload())
    with ThreadPoolExecutor(max_workers=4) as pool:
        receipts = list(pool.map(lambda _: write(), range(4)))
    assert sum(not r['replayed'] for r in receipts) == 1
    assert _sql(w, 'SELECT count(*) FROM cc_eval_scores') == [(3,)]
    changed = payload(); changed['version'] = 2
    response = w.c.post('/api/runtime/evaluations', json=changed, headers=_h(w))
    assert response.status_code == 200, response.text
    assert response.json()['evaluation_id'] != receipts[0]['evaluation_id']
    @contextlib.contextmanager
    def conn():
        with psycopg.connect(w.dsn) as c: yield c
    old = eval_runner.PgStore(conn, workspace_id=w.a, namespaces=[namespace])
    assert len(old.list_runs()) == 2
    with psycopg.connect(w.dsn) as c:
        moved = catalog_store.create_namespace(c, catalog, 'Moved', 'test')
        catalog_store.assign_runs(c, moved, [run], 'test')
    assert old.list_runs() == []
    assert old.get_run(receipts[0]['evaluation_id']) is None
    new = eval_runner.PgStore(conn, workspace_id=w.a, namespaces=[moved])
    assert len(new.list_runs()) == 2
    assert new.get_run(receipts[0]['evaluation_id']) is not None
