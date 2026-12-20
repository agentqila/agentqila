"""Back up and restore a shared install: the Postgres database and the local key/secret files
(docs/pilot-readiness.md item 5; docs/security.md, "Backup and restore").

What this covers:
- The Postgres database named by --dsn, dumped with `pg_dump -Fc` (pg_restore's custom format: compressed,
  parallelizable, safe to restore into a different server or Postgres version within the same major line).
- The local state directory (default `~/.context-compiler`, or $CC_STATE_DIR): the PII vault key
  (vault.key), the handoff governor key (handoff.key), the telemetry pseudonym key (telemetry.key), the
  attachment registry key (attach.key), the dashboard's session-signing secret (dashboard-secret.key) and,
  in local mode, the user store (dashboard-users.json). Losing any key file does not lose data already in
  Postgres, but makes it unreadable: a vault without its key cannot restore PII already tokenized in old
  replies; a dashboard without its secret signs out every session; a handoff governor without its key cannot
  verify packages it already sealed.

What this does not cover: `cc.config.json` (install configuration, not a secret; back it up with your other
config files) and provider API keys (never stored by this script; they live in your environment or secrets
manager).

Usage:
    python scripts/backup_restore.py backup --dsn postgresql://user:pw@host:5432/ccdb --out /path/to/backup-dir
    python scripts/backup_restore.py restore --dsn postgresql://user:pw@host:5432/ccdb --in /path/to/backup-dir

`restore` refuses a non-empty target database unless --force is given (it then drops and recreates every table
pg_restore's dump describes, via --clean --if-exists; it never touches a table the dump does not describe). The
state directory is restored file by file, never deleting anything already there unless --force is given (then an
existing key file is backed up to <path>.bak before being overwritten, so a restore is itself undoable once).

With `CC_PG_DOCKER_CONTAINER=<name>` the three client tools run inside that running Postgres container instead
(`docker exec`), for a host without them.

Standard library only, plus the `pg_dump`/`pg_restore`/`psql` client binaries on PATH (from the same Postgres
major version as the server, or newer)."""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

STATE_FILES = ("vault.key", "handoff.key", "telemetry.key", "attach.key", "dashboard-secret.key",
              "dashboard-users.json")
MANIFEST_NAME = "backup-manifest.json"
DUMP_NAME = "db.dump"
STATE_DIRNAME = "state"


def default_state_dir() -> Path:
    import os
    env = os.environ.get("CC_STATE_DIR", "").strip()
    return Path(env) if env else Path.home() / ".context-compiler"


def _run(cmd: list, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, **kw)


#: Name of a running Postgres container. When set, pg_dump / pg_restore / psql run INSIDE it (docker exec) instead
#: of from PATH: for a host with no Postgres client tools (a Windows workstation, a minimal server) or when the
#: client must match the server's major version. The password travels as PGPASSWORD in the environment, never in
#: an argument list; the dump streams through the host, so it never lands inside the container.
DOCKER_ENV = "CC_PG_DOCKER_CONTAINER"


def _docker_container():
    import os
    return os.environ.get(DOCKER_ENV, "").strip() or None


def _dsn_parts(dsn: str) -> tuple:
    """(user, password, dbname) of a postgresql:// URL."""
    from urllib.parse import unquote, urlsplit
    u = urlsplit(dsn)
    return unquote(u.username or "postgres"), unquote(u.password or ""), (u.path or "/postgres").lstrip("/") or "postgres"


def _docker_cmd(container: str, tool: str, dsn: str, *args: str, stdin: bool = False) -> tuple:
    import os
    user, pw, db = _dsn_parts(dsn)
    env = dict(os.environ, PGPASSWORD=pw)
    cmd = ["docker", "exec", *(["-i"] if stdin else []), "-e", "PGPASSWORD", container, tool, "-h", "localhost",
           "-U", user, "-d", db, *args]
    return cmd, env


def _pg_dump(dsn: str, dump_path: Path) -> None:
    c = _docker_container()
    if not c:
        _run(["pg_dump", "-Fc", "-f", str(dump_path), dsn])
        return
    cmd, env = _docker_cmd(c, "pg_dump", dsn, "-Fc")
    with open(dump_path, "wb") as f:
        _run(cmd, env=env, stdout=f)


def _pg_restore(dsn: str, dump_path: Path, clean: list) -> None:
    c = _docker_container()
    if not c:
        _run(["pg_restore", *clean, "--no-owner", "-d", dsn, str(dump_path)])
        return
    cmd, env = _docker_cmd(c, "pg_restore", dsn, *clean, "--no-owner", stdin=True)
    with open(dump_path, "rb") as f:
        _run(cmd, env=env, stdin=f)


def _psql_scalar(dsn: str, sql: str) -> str:
    c = _docker_container()
    if not c:
        cmd, env = ["psql", dsn, "-tAc", sql], None
    else:
        cmd, env = _docker_cmd(c, "psql", dsn, "-tAc", sql)
    return subprocess.run(cmd, check=True, capture_output=True, text=True, env=env).stdout


def backup(dsn: str, out_dir: Path, state_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    dump_path = out_dir / DUMP_NAME
    _pg_dump(dsn, dump_path)

    state_out = out_dir / STATE_DIRNAME
    state_out.mkdir(exist_ok=True)
    copied = []
    for name in STATE_FILES:
        src = state_dir / name
        if src.exists():
            shutil.copy2(src, state_out / name)
            copied.append(name)

    manifest = {"created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "dsn_host": _host_only(dsn),
                "state_files": copied, "dump": DUMP_NAME}
    (out_dir / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"backed up: {dump_path} ({dump_path.stat().st_size} bytes); "
          f"{len(copied)} state file(s) to {state_out}")


def _host_only(dsn: str) -> str:
    # Never writes the password into the manifest.
    from urllib.parse import urlsplit
    try:
        return urlsplit(dsn).hostname or ""
    except ValueError:
        return ""


def _database_is_empty(dsn: str) -> bool:
    out = _psql_scalar(dsn, "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = 'public'")
    return int(out.strip() or "0") == 0


def restore(dsn: str, in_dir: Path, state_dir: Path, force: bool) -> None:
    manifest_path = in_dir / MANIFEST_NAME
    if not manifest_path.exists():
        print(f"no {MANIFEST_NAME} in {in_dir}: is this a backup directory made by this script?", file=sys.stderr)
        raise SystemExit(2)
    manifest = json.loads(manifest_path.read_text())
    dump_path = in_dir / manifest.get("dump", DUMP_NAME)

    if not force and not _database_is_empty(dsn):
        print("the target database already has tables; pass --force to restore into it anyway "
              "(pg_restore --clean --if-exists drops only what the dump describes)", file=sys.stderr)
        raise SystemExit(2)

    clean = ["--clean", "--if-exists"] if force else []
    _pg_restore(dsn, dump_path, clean)

    state_in = in_dir / STATE_DIRNAME
    state_dir.mkdir(parents=True, exist_ok=True)
    restored = []
    for name in manifest.get("state_files", []):
        src = state_in / name
        if not src.exists():
            continue
        dst = state_dir / name
        if dst.exists():
            if not force:
                print(f"{dst} already exists; pass --force to overwrite (the existing file is kept as "
                      f"{dst}.bak)", file=sys.stderr)
                raise SystemExit(2)
            shutil.copy2(dst, dst.with_suffix(dst.suffix + ".bak"))
        shutil.copy2(src, dst)
        restored.append(name)
    print(f"restored: {dump_path.name} into the database; {len(restored)} state file(s) into {state_dir}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("backup", help="dump the database and copy the key files")
    b.add_argument("--dsn", required=True, help="Postgres connection string of the database to back up")
    b.add_argument("--out", required=True, type=Path, help="directory to write the backup into (created if missing)")
    b.add_argument("--state-dir", type=Path, default=None,
                  help="override the key-file directory (default: $CC_STATE_DIR or ~/.context-compiler)")

    r = sub.add_parser("restore", help="restore a database dump and the key files from a backup directory")
    r.add_argument("--dsn", required=True, help="Postgres connection string of the database to restore into")
    r.add_argument("--in", dest="in_dir", required=True, type=Path, help="the backup directory to restore from")
    r.add_argument("--state-dir", type=Path, default=None,
                  help="override the key-file directory (default: $CC_STATE_DIR or ~/.context-compiler)")
    r.add_argument("--force", action="store_true",
                  help="restore into a non-empty database and overwrite existing key files (each overwritten "
                       "key file is kept as <path>.bak)")

    args = p.parse_args(argv)
    state_dir = args.state_dir or default_state_dir()
    try:
        if args.cmd == "backup":
            backup(args.dsn, args.out, state_dir)
        else:
            restore(args.dsn, args.in_dir, state_dir, args.force)
    except subprocess.CalledProcessError as e:
        print(f"{e.cmd[0]} failed with exit code {e.returncode}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
