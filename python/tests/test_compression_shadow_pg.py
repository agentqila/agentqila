"""cc_compression_shadow on a scratch Postgres: the additive upsert, content-free columns, idempotent schema, RLS
classification and isolation under the non-superuser tenant role, retention. No live data."""
from __future__ import annotations

import time

import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler.metrics import postgres as pgm

HOUR = int(time.time()) // 3600 * 3600


def row(ws="ws_a", sub="json_records", tech="json_toon", state="cold", hour=HOUR, **kw):
    base = {k: 0 for k in pgm._SHADOW_COUNTS}
    base.update(workspace_id=ws, hour=hour, sub_kind=sub, technique=tech, cache_state=state, blocks=1, blocks_saved=1,
             bytes_in=2000, bytes_save=900, tokens_in=500, tokens_save=220, usd_save_micro=700, recall_b9=1,
             recall_n=1, recall_sum_milli=1000)
    base.update(kw)
    return base


@requires_postgres
def test_the_upsert_adds_counts_and_keeps_states_apart():
    import psycopg
    from test_rls_inventory_pg import apply_all_schemas
    with scratch_dsn("cc_cshadow") as dsn, psycopg.connect(dsn, autocommit=True) as c:
        apply_all_schemas(c)
        for r in (row(), row(bytes_save=100, usd_save_micro=-50), row(state="warm", rewrite_prefix_tokens=900)):
            c.execute(pgm.UPSERT_COMPRESSION_SHADOW_SQL, r)
        got = c.execute("SELECT cache_state, blocks, bytes_save, usd_save_micro, rewrite_prefix_tokens, recall_b9 "
                        "FROM cc_compression_shadow ORDER BY cache_state").fetchall()
        assert got == [("cold", 2, 1000, 650, 0, 2), ("warm", 1, 900, 700, 900, 1)]


@requires_postgres
def test_the_table_has_numbers_and_labels_only_and_the_schema_is_idempotent():
    import psycopg
    from test_rls_inventory_pg import apply_all_schemas
    with scratch_dsn("cc_cshadow") as dsn, psycopg.connect(dsn, autocommit=True) as c:
        apply_all_schemas(c)
        snap = lambda: c.execute("SELECT string_agg(table_name || '.' || column_name || ':' || data_type, ',' ORDER BY table_name, ordinal_position) "
                                 "FROM information_schema.columns WHERE table_schema = 'public'").fetchone()[0]  # noqa: E731
        idx = lambda: c.execute("SELECT string_agg(indexname || indexdef, ',' ORDER BY indexname) FROM pg_indexes WHERE schemaname = 'public'").fetchone()[0]  # noqa: E731
        first, first_idx = snap(), idx()
        apply_all_schemas(c)
        assert snap() == first and idx() == first_idx
        cols = dict(c.execute("SELECT column_name, data_type FROM information_schema.columns WHERE table_name = 'cc_compression_shadow'").fetchall())
        text_cols = {k for k, t in cols.items() if t in ("text", "character varying")}
        assert text_cols == {"workspace_id", "sub_kind", "technique", "cache_state"}, "no free-text column can hold content"


@requires_postgres
def test_sink_round_trip_rows_land_additively():
    import psycopg
    from test_rls_inventory_pg import apply_all_schemas
    with scratch_dsn("cc_cshadow") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            apply_all_schemas(c)
        sink = pgm.PostgresSink(dsn)
        try:
            for _ in range(2):
                sink.emit_compression_shadow({**row(), "recall_buckets": [0] * 9 + [1]})
            sink.emit_compression_shadow({"workspace_id": "ws_a", "hour": HOUR, "sub_kind": "_all", "technique": "_requests",
                                          "cache_state": "cold", "blocks": 1})
            sink.flush() if hasattr(sink, "flush") else time.sleep(2)
        finally:
            sink.close()
        with psycopg.connect(dsn) as c:
            got = sorted(c.execute("SELECT technique, blocks, bytes_save FROM cc_compression_shadow").fetchall())
        assert got == [("_requests", 1, 0), ("json_toon", 2, 1800)]


@requires_postgres
def test_rls_class_and_tenant_isolation():
    import psycopg
    from context_compiler import rls
    from test_rls_inventory_pg import apply_all_schemas
    assert rls.TENANCY["cc_compression_shadow"] == "direct"
    with scratch_dsn("cc_cshadow") as dsn, psycopg.connect(dsn, autocommit=True) as admin:
        apply_all_schemas(admin)
        rls.ensure_schema(admin)
        rls.ensure_roles(admin)
        for ws in ("ws_a", "ws_b"):
            admin.execute(pgm.UPSERT_COMPRESSION_SHADOW_SQL, row(ws=ws))

        def scoped(ws):
            c = psycopg.connect(dsn)
            c.execute("SELECT set_config('app.workspace_ids', %s, false)", (ws,))
            c.execute(f"SET ROLE {rls.TENANT_ROLE}")
            c.commit()
            return c
        with scoped("ws_a") as c:
            assert c.execute("SELECT current_user").fetchone()[0] == rls.TENANT_ROLE
            c.rollback()
            assert [r[0] for r in c.execute("SELECT workspace_id FROM cc_compression_shadow").fetchall()] == ["ws_a"]
            c.execute(pgm.UPSERT_COMPRESSION_SHADOW_SQL, row(ws="ws_a", bytes_save=1))  # its own rows: allowed
            c.commit()
            with pytest.raises(psycopg.Error):  # another workspace's rows: refused
                c.execute(pgm.UPSERT_COMPRESSION_SHADOW_SQL, row(ws="ws_b"))
            c.rollback()
        for scope in ("ws_none", ""):
            with scoped(scope) as c:
                assert c.execute("SELECT count(*) FROM cc_compression_shadow").fetchone()[0] == 0


@requires_postgres
def test_retention_purges_old_hours_and_workspace_erase_names_the_table():
    import psycopg
    from context_compiler import workspace_erase
    from test_rls_inventory_pg import apply_all_schemas
    assert ("cc_compression_shadow", "hour") in pgm.RETENTION_TABLES
    assert "cc_compression_shadow" in workspace_erase._BY_WORKSPACE
    with scratch_dsn("cc_cshadow") as dsn, psycopg.connect(dsn) as c:
        apply_all_schemas(c)
        c.commit()
        old = HOUR - 400 * 86400
        c.execute(pgm.UPSERT_COMPRESSION_SHADOW_SQL, row(hour=old))
        c.execute(pgm.UPSERT_COMPRESSION_SHADOW_SQL, row())
        c.commit()
        out = pgm.purge_old_rows(c, 30)
        assert out["cc_compression_shadow"] == 1
        assert c.execute("SELECT count(*) FROM cc_compression_shadow").fetchone()[0] == 1


@requires_postgres
def test_the_dashboard_query_sums_the_window_and_filters_by_workspace():
    import contextlib
    import psycopg
    from context_compiler.dashboard import server as srv
    from test_rls_inventory_pg import apply_all_schemas
    with scratch_dsn("cc_cshadow") as dsn, psycopg.connect(dsn, autocommit=True) as c:
        apply_all_schemas(c)
        for r in (row(ws="ws_a"), row(ws="ws_a", state="warm", usd_save_micro=-300), row(ws="ws_b", bytes_save=5),
                  row(ws="ws_a", hour=HOUR - 40 * 86400)):
            c.execute(pgm.UPSERT_COMPRESSION_SHADOW_SQL, r)

        class Pool:
            @contextlib.contextmanager
            def connection(self):
                with psycopg.connect(dsn) as conn:
                    yield conn
        db = srv._DashboardDB.__new__(srv._DashboardDB)
        db._pool = Pool()
        a = db.query_compression_shadow("7d", {"workspace": "ws_a", "namespaces": [], "org_wide": False})
        assert [(r["technique"], r["blocks"], r["bytes_save"], r["usd_cold"], r["usd_warm"]) for r in a["rows"]] == [("json_toon", 2, 1800, 0.0007, -0.0003)]
        every = db.query_compression_shadow("7d", None)
        assert every["rows"][0]["blocks"] == 3
        none = db.query_compression_shadow("7d", {"namespaces": [], "org_wide": False})
        assert none["rows"] == []
        assert db.query_compression_shadow("30d", {"workspace": "ws_a"})["rows"][0]["blocks"] == 2, "30d excludes the 40-day-old hour"
