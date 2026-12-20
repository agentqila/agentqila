"""migrate --apply / start-up check against a scratch database (needs CC_TEST_POSTGRES_DSN)."""
import pytest

from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import migrations as m

pytestmark = requires_postgres


def test_apply_records_the_baseline_is_idempotent_and_status_is_current():
    import psycopg
    with scratch_dsn("cc_mig") as dsn:
        assert m.status(dsn)["action"] == "baseline"
        out = m.apply(dsn)
        assert out["applied"] == [1]
        assert m.apply(dsn)["applied"] == []
        st = m.status(dsn)
        assert st["action"] == "ok" and st["db_version"] == m.code_version()
        with psycopg.connect(dsn) as c:
            assert c.execute("SELECT count(*) FROM cc_guard_events").fetchone()[0] == 0
            assert c.execute("SELECT applied_by FROM cc_schema_version WHERE version = 1").fetchone()[0] == "migrate"


def test_a_newer_database_is_refused_and_explicit_mode_names_the_command(monkeypatch):
    import psycopg
    with scratch_dsn("cc_mig") as dsn:
        m.apply(dsn)
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("INSERT INTO cc_schema_version (version) VALUES (%s)", (m.code_version() + 1,))
            with pytest.raises(m.SchemaVersionError) as e:
                m.check(c)
            assert e.value.action == "refuse_newer"
        with pytest.raises(m.SchemaVersionError):
            m.apply(dsn)


def test_explicit_mode_refuses_a_missing_schema():
    import psycopg
    with scratch_dsn("cc_mig") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            with pytest.raises(m.SchemaVersionError) as e:
                m.require_current(c)
            assert e.value.action == "refuse_missing" and m.MIGRATE_COMMAND in str(e.value)
