"""Backup and restore drill: prove a backup can actually be restored, and say PASS or FAIL.

What it does, on throwaway databases it creates and always drops (never a database you name for the data):
  1. creates a scratch source database, applies the full schema (the same blocks the proxy and dashboard apply at
     start), and seeds it with a canary (a random token in an audit row and a catalog row) plus bulk rows;
  2. writes a scratch state directory with canary key files;
  3. backs up with scripts/backup_restore.py (pg_dump -Fc + the key files), timing it;
  4. creates a second scratch database and restores into it, timing it;
  5. checks: the same set of tables, the same columns, the same row count in every table, the canary rows, every key
     file byte-identical, the schema applies a second time to the restored database without changing a row count (an
     upgrade over a restore), and the restore refuses a non-empty target without --force.
Prints one line per check and a final PASS or FAIL (exit 0 / 1). The DSN and password are never printed.

    CC_DR_ADMIN_DSN=postgresql://user:pw@host:port/postgres python scripts/dr_drill.py [--rows 2000]

CC_DR_ADMIN_DSN names a database user that may CREATE DATABASE (any maintenance database). Without pg_dump on PATH set
CC_PG_DOCKER_CONTAINER=<running postgres container>: the client tools then run inside it (scripts/backup_restore.py).
RTO measured here is the time of the restore step on this data size; RPO is whatever your backup schedule is."""
from __future__ import annotations

import argparse
import hashlib
import os
import secrets
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "python"))

import backup_restore  # noqa: E402


def swap_db(dsn: str, name: str) -> str:
    head, _, tail = dsn.rpartition("/")
    q = ""
    if "?" in tail:
        q = "?" + tail.split("?", 1)[1]
    return f"{head}/{name}{q}"


def apply_all_schemas(c) -> None:
    """Every ensure_schema the code has, as the proxy and the dashboard apply them at start (mirrors
    python/tests/test_rls_inventory_pg.py::apply_all_schemas)."""
    from context_compiler import attachments_store, catalog_store, runs, runs_turn_repair, tool_decisions_store, trace
    from context_compiler.metrics.postgres import SCHEMA_SQL
    c.execute(SCHEMA_SQL)
    with c.transaction():
        c.execute(runs.RUN_TABLES_SQL)
    catalog_store.ensure_schema(c)
    c.execute(trace.TRACE_TABLE_DDL)
    c.execute(attachments_store.ATTACHMENTS_DDL)
    c.execute(tool_decisions_store.TOOL_DECISIONS_DDL)
    c.execute(runs_turn_repair._CREATE)
    c.execute(runs_turn_repair._CREATE_META)


def table_counts(dsn: str) -> dict:
    import psycopg
    with psycopg.connect(dsn) as c:
        names = [r[0] for r in c.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                                         "ORDER BY 1").fetchall()]
        return {t: c.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in names}


def column_digest(dsn: str) -> str:
    import psycopg
    with psycopg.connect(dsn) as c:
        rows = c.execute("SELECT table_name, column_name, data_type, is_nullable FROM information_schema.columns "
                         "WHERE table_schema = 'public' ORDER BY 1, 2").fetchall()
    return hashlib.sha256(repr(rows).encode()).hexdigest()[:16]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--rows", type=int, default=2000, help="bulk audit rows to seed (default 2000)")
    args = ap.parse_args()
    admin = os.environ.get("CC_DR_ADMIN_DSN", "").strip()
    if not admin:
        print("dr_drill: set CC_DR_ADMIN_DSN (a user that may CREATE DATABASE)", file=sys.stderr)
        return 2
    import psycopg

    tag = uuid.uuid4().hex[:8]
    src_name, dst_name = f"cc_dr_src_{tag}", f"cc_dr_dst_{tag}"
    src, dst = swap_db(admin, src_name), swap_db(admin, dst_name)
    canary = secrets.token_hex(16)
    results: list = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append(ok)
        print(f"  [{'ok' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))

    def admin_exec(sql: str) -> None:
        with psycopg.connect(admin, autocommit=True) as c:
            c.execute(sql)

    print(f"dr_drill: scratch databases {src_name} -> {dst_name}")
    try:
        admin_exec(f"CREATE DATABASE {src_name}")
        admin_exec(f"CREATE DATABASE {dst_name}")

        with psycopg.connect(src) as c:
            apply_all_schemas(c)
            from context_compiler import catalog_store as store
            cid = store.create_catalog(c, f"canary-{canary[:8]}", "dr-drill")
            c.execute("INSERT INTO cc_audit_log (action, resource_id, detail, actor) VALUES ('dr_canary', %s, %s, 'dr-drill')",
                      (canary, f"canary {canary}"))
            c.execute("INSERT INTO cc_audit_log (action, resource_id, detail, actor) "
                      "SELECT 'dr_bulk', g::text, 'bulk row', 'dr-drill' FROM generate_series(1, %s) g", (args.rows,))
            c.commit()
        src_counts = table_counts(src)
        print(f"  seeded: {len(src_counts)} tables, {sum(src_counts.values())} rows (canary {canary[:8]}...)")

        with tempfile.TemporaryDirectory(prefix="cc-dr-") as tmp:
            tmp = Path(tmp)
            state_a, state_b, bk = tmp / "state_src", tmp / "state_dst", tmp / "backup"
            state_a.mkdir()
            keys = {n: secrets.token_bytes(32) for n in ("vault.key", "handoff.key", "telemetry.key", "attach.key",
                                                          "dashboard-secret.key")}
            for n, b in keys.items():
                (state_a / n).write_bytes(b)

            t0 = time.monotonic()
            backup_restore.backup(src, bk, state_a)
            t_backup = time.monotonic() - t0
            dump = bk / backup_restore.DUMP_NAME
            check("backup wrote a dump and a manifest",
                  dump.exists() and dump.stat().st_size > 0 and (bk / backup_restore.MANIFEST_NAME).exists(),
                  f"{dump.stat().st_size} bytes in {t_backup:.1f}s")

            t0 = time.monotonic()
            backup_restore.restore(dst, bk, state_b, force=False)
            t_restore = time.monotonic() - t0
            print(f"  restore took {t_restore:.1f}s (this is the RTO of the data step at this size)")

            # a second restore into the now non-empty target must be refused without --force
            try:
                backup_restore.restore(dst, bk, state_b, force=False)
                refused = False
            except SystemExit as e:
                refused = e.code == 2
            check("restore refuses a non-empty target without --force", refused)

            dst_counts = table_counts(dst)
            check("same set of tables", sorted(src_counts) == sorted(dst_counts),
                  f"{len(src_counts)} vs {len(dst_counts)}")
            check("same columns and types", column_digest(src) == column_digest(dst))
            diff = {t: (src_counts[t], dst_counts.get(t)) for t in src_counts if src_counts[t] != dst_counts.get(t)}
            check("same row count in every table", not diff, f"{sum(dst_counts.values())} rows" if not diff
                  else f"differences {diff}")
            with psycopg.connect(dst) as c:
                row = c.execute("SELECT detail FROM cc_audit_log WHERE action = 'dr_canary' AND resource_id = %s",
                                (canary,)).fetchone()
                cat = c.execute("SELECT count(*) FROM cc_catalogs WHERE name = %s",
                                (f"canary-{canary[:8]}",)).fetchone()[0]
            check("canary rows present in the restored database", bool(row) and row[0] == f"canary {canary}" and cat == 1)
            same = all((state_b / n).exists() and (state_b / n).read_bytes() == b for n, b in keys.items())
            check("every key file restored byte for byte", same, f"{len(keys)} files")

            with psycopg.connect(dst) as c:  # an upgrade over a restore: the schema applies again, nothing changes
                apply_all_schemas(c)
                c.commit()
            check("the schema applies again to the restored database and changes no row count",
                  table_counts(dst) == dst_counts)
    except Exception as e:  # noqa: BLE001 - never the driver text: it can carry a DSN
        check("drill ran to the end", False, type(e).__name__)
    finally:
        for name in (src_name, dst_name):
            try:
                admin_exec(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            except Exception:  # noqa: BLE001
                print(f"  could not drop {name}: drop it by hand", file=sys.stderr)
        print("  scratch databases dropped")

    ok = bool(results) and all(results)
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
