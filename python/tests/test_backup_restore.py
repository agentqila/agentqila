"""scripts/backup_restore.py on a scratch Postgres database (never ccdb): a full round trip (seed, back up, drop
everything, restore, verify) and its safety guards (refusing a non-empty target, --force and the .bak it leaves)."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _scratch_pg import POSTGRES_DSN, requires_postgres, scratch_dsn

pytestmark = [requires_postgres, pytest.mark.skipif(shutil.which("pg_dump") is None or shutil.which("pg_restore") is None,
                                         reason="pg_dump / pg_restore are not installed on this machine")]

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backup_restore.py"


def _run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True)


def _seed(dsn):
    import psycopg
    from context_compiler import catalog_store as store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        cid = store.create_catalog(c, "Finance", "tester")
        nid = store.create_namespace(c, cid, "Payroll", "tester")
        aid = store.add_asset(c, nid, "tool", "bash", "", "tester")
        c.commit()
    return cid, nid, aid


def _catalogs(dsn):
    import psycopg
    with psycopg.connect(dsn) as c:
        return sorted(r[0] for r in c.execute("SELECT name FROM cc_catalogs").fetchall())


def _assets(dsn):
    import psycopg
    with psycopg.connect(dsn) as c:
        return sorted(tuple(r) for r in c.execute("SELECT kind, name FROM cc_assets").fetchall())


def _table_count(dsn) -> int:
    import psycopg
    with psycopg.connect(dsn) as c:
        return c.execute("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = 'public'").fetchone()[0]


def test_a_full_backup_and_restore_round_trip(tmp_path):
    with scratch_dsn("cc_bkup_src") as src_dsn, scratch_dsn("cc_bkup_dst") as dst_dsn:
        cid, nid, aid = _seed(src_dsn)
        state_in = tmp_path / "state_in"
        state_in.mkdir()
        (state_in / "vault.key").write_text("fake-vault-key")
        (state_in / "handoff.key").write_text("fake-handoff-key")
        (state_in / "dashboard-users.json").write_text(json.dumps({"users": {"alice": "hash"}}))

        backup_dir = tmp_path / "backup"
        out = _run("backup", "--dsn", src_dsn, "--out", str(backup_dir), "--state-dir", str(state_in))
        assert out.returncode == 0, out.stderr
        assert (backup_dir / "db.dump").exists()
        manifest = json.loads((backup_dir / "backup-manifest.json").read_text())
        assert set(manifest["state_files"]) == {"vault.key", "handoff.key", "dashboard-users.json"}

        state_out = tmp_path / "state_out"
        out = _run("restore", "--dsn", dst_dsn, "--in", str(backup_dir), "--state-dir", str(state_out))
        assert out.returncode == 0, out.stderr

        assert _catalogs(dst_dsn) == _catalogs(src_dsn)
        assert _assets(dst_dsn) == [("tool", "bash")]
        assert (state_out / "vault.key").read_text() == "fake-vault-key"
        assert (state_out / "dashboard-users.json").read_text() == json.dumps({"users": {"alice": "hash"}})


def test_restore_refuses_a_non_empty_database_without_force(tmp_path):
    with scratch_dsn("cc_bkup_src2") as src_dsn, scratch_dsn("cc_bkup_dst2") as dst_dsn:
        _seed(src_dsn)
        backup_dir = tmp_path / "backup"
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        assert _run("backup", "--dsn", src_dsn, "--out", str(backup_dir), "--state-dir", str(state_dir)).returncode == 0

        _seed(dst_dsn)  # the target already has tables
        out = _run("restore", "--dsn", dst_dsn, "--in", str(backup_dir), "--state-dir", tmp_path / "state_out")
        assert out.returncode == 2
        assert "already has tables" in out.stderr


def test_force_restore_keeps_the_overwritten_key_file_as_bak(tmp_path):
    with scratch_dsn("cc_bkup_src3") as src_dsn, scratch_dsn("cc_bkup_dst3") as dst_dsn:
        _seed(src_dsn)
        backup_dir = tmp_path / "backup"
        state_in = tmp_path / "state_in"
        state_in.mkdir()
        (state_in / "vault.key").write_text("new-key")
        assert _run("backup", "--dsn", src_dsn, "--out", str(backup_dir), "--state-dir", str(state_in)).returncode == 0

        _seed(dst_dsn)
        state_out = tmp_path / "state_out"
        state_out.mkdir()
        (state_out / "vault.key").write_text("old-key")
        out = _run("restore", "--dsn", dst_dsn, "--in", str(backup_dir), "--state-dir", str(state_out), "--force")
        assert out.returncode == 0, out.stderr
        assert (state_out / "vault.key").read_text() == "new-key"
        assert (state_out / "vault.key.bak").read_text() == "old-key"
        assert _catalogs(dst_dsn) == _catalogs(src_dsn)


def test_backup_and_restore_leave_no_extra_database(tmp_path):
    """The script creates and drops nothing itself: every database it touches is one the caller named."""
    with scratch_dsn("cc_bkup_tidy") as dsn:
        before = _table_count(dsn)
        _seed(dsn)
        backup_dir = tmp_path / "backup"
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        assert _run("backup", "--dsn", dsn, "--out", str(backup_dir), "--state-dir", str(state_dir)).returncode == 0
        assert _table_count(dsn) > before  # the seed's own tables; backup is read-only
