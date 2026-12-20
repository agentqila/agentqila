"""Does the dashboard's connection pool recover when Postgres restarts? (docs/deployment/customer-guide.md, "Postgres
failover".)

Starts a throwaway Postgres container of its own (never an existing one), opens the dashboard's real pool
(`_DashboardDB`), restarts the container, and measures: how many queries fail after the restart, how long until the
first query succeeds again, and whether /api/ready's probe (`SELECT count(*) FROM cc_schema_migrations` through the
pool) reports the outage and then recovers. Prints PASS or FAIL and the numbers; removes the container at the end.

    python scripts/pg_restart_check.py [--port 55511] [--image postgres:16]

Needs docker on PATH and `pip install agentqila[dashboard]`. The password is random per run and only ever in
this process's environment and the container's."""
from __future__ import annotations

import argparse
import secrets
import subprocess
import sys
import time

NAME = "cc-restart-check-pg"


def sh(*cmd, check=True):
    return subprocess.run(cmd, check=check, capture_output=True, text=True)


def wait_pg(dsn: str, timeout: float = 60.0) -> float:
    import psycopg
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        try:
            with psycopg.connect(dsn, connect_timeout=2) as c:
                c.execute("SELECT 1")
            return time.monotonic() - t0
        except Exception:
            time.sleep(0.3)
    raise SystemExit("postgres did not come up")


def probe(db) -> bool:
    try:
        with db._pool.connection(timeout=2.0) as c:
            c.execute("SELECT count(*) FROM cc_schema_migrations").fetchone()
            c.rollback()
        return True
    except Exception:
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=55511)
    ap.add_argument("--image", default="postgres:16")
    args = ap.parse_args()
    pw = secrets.token_hex(12)
    dsn = f"postgresql://postgres:{pw}@127.0.0.1:{args.port}/postgres"
    sh("docker", "rm", "-f", NAME, check=False)
    sh("docker", "run", "-d", "--name", NAME, "-e", f"POSTGRES_PASSWORD={pw}", "-p", f"127.0.0.1:{args.port}:5432",
       args.image)
    ok = False
    try:
        wait_pg(dsn)
        time.sleep(2)  # the image restarts itself once after init
        wait_pg(dsn)
        from context_compiler.dashboard.server import _DashboardDB
        db = _DashboardDB(dsn)
        assert probe(db), "probe failed before the restart"
        print("before restart: probe ok, pool open")
        sh("docker", "restart", "-t", "2", NAME)
        t0 = time.monotonic()
        failures, first_ok = 0, None
        down_seen = False
        while time.monotonic() - t0 < 60:
            if probe(db):
                first_ok = time.monotonic() - t0
                break
            failures += 1
            down_seen = True
            time.sleep(0.25)
        # the first probe after the restart may fail on a pooled connection that died with the server: that is the
        # number to read (stale connection handed out), not a failure of recovery by itself
        again = [probe(db) for _ in range(20)]
        print(f"after restart: first successful probe after {first_ok if first_ok is None else round(first_ok, 2)} s, "
              f"{failures} failed probe(s) before it (outage seen: {down_seen})")
        print(f"after recovery: {sum(again)}/20 further probes ok")
        ok = first_ok is not None and all(again)
    finally:
        sh("docker", "rm", "-f", NAME, check=False)
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
