"""Paged history uses the existing scoped run query; non-paged callers keep their contract."""
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from test_runs_api import client, db, _run  # noqa: F401


def test_pagination_looks_ahead_without_returning_the_extra_row(client, db, monkeypatch):
    calls = []

    def query(since, limit, sort, client, origin='', **kw):
        calls.append((limit, kw))
        rows = [_run(run_id=f'00000000-0000-4000-8000-{i:012x}') for i in range(3)]
        return rows[kw['offset']:kw['offset'] + limit]

    monkeypatch.setattr(db, 'query_runs', query)
    first = client.get('/api/runs?paginate=true&limit=2&q=agent').json()
    assert len(first['runs']) == 2
    assert first['pagination']['next_offset'] == 2
    assert calls == [(3, {'q': 'agent', 'offset': 0})]
    last = client.get('/api/runs?paginate=true&limit=2&offset=2').json()
    assert len(last['runs']) == 1
    assert last['pagination']['has_more'] is False
    assert last['pagination']['next_offset'] is None


@pytest.mark.parametrize('offset', ['-1', '1000001', 'x'])
def test_pagination_offset_is_bounded(client, offset):
    assert client.get(f'/api/runs?paginate=true&offset={offset}').status_code == 422


def test_paged_sql_keeps_scope_and_search_before_limit():
    from context_compiler.dashboard.server import _DashboardDB

    recorded = []

    class Rows:
        def fetchall(self):
            return []

    class Pool:
        @contextmanager
        def connection(self):
            yield object()

    store = object.__new__(_DashboardDB)
    store._pool = Pool()
    store._runs_query = lambda conn, sql, params: recorded.append((sql, params)) or Rows()
    store._family_spend = lambda *args: {}
    assert store.query_runs(datetime.now(timezone.utc), 3, namespaces=['ns_fin'], workspace='ws_fin',
                            q='private%_', offset=50) == []
    sql, params = recorded[0]
    assert 'OFFSET %(offset)s' in sql and params['offset'] == 50
    assert 'r.run_id DESC LIMIT' in sql
    assert sql.index('q_like') < sql.index('ORDER BY') < sql.index('OFFSET')
    assert 'private' not in sql and 'ns_fin' not in sql
    assert 'ws_fin' in params.values()
    assert any(isinstance(v, (list, tuple)) and 'ns_fin' in v for v in params.values())


def test_paged_sql_refuses_a_list_query_without_a_limit_anchor(monkeypatch):
    """A reformatted RUN_LIST_SQL must fail loudly, never serve page 1 for every offset."""
    from context_compiler.dashboard import server

    monkeypatch.setattr(server, 'RUN_LIST_SQL', server.RUN_LIST_SQL.replace(' LIMIT %(limit)s', ' FETCH FIRST %(limit)s ROWS ONLY'))
    store = object.__new__(server._DashboardDB)
    with pytest.raises(RuntimeError, match='LIMIT anchor'):
        store.query_runs(datetime.now(timezone.utc), 3, offset=0)
