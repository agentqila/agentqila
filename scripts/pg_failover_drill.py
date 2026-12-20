"""Postgres failover drill: a primary and a streaming replica in two throwaway containers, the dashboard's real pool on
a two-host DSN, then the primary is stopped and the replica promoted. Measures what an operator needs to know:
the replica caught up before the failure, how long until the pool writes again after the promotion, and whether a row
written before the failure survived. Prints PASS or FAIL. Removes its containers and network at the end.

    python scripts/pg_failover_drill.py [--image postgres:16] [--port-primary 55512] [--port-replica 55513]

This tests the CLIENT side of failover (multi-host DSN with target_session_attrs=read-write, the pool replacing dead
connections) and the replication setup in docs/deployment/postgres-ha.md. It does not test automatic failover: nothing
here detects the failure or promotes the replica for you (that is Patroni, repmgr or your managed service's job).
Needs docker and `pip install agentqila[dashboard]`. Passwords are random per run, never printed."""
from __future__ import annotations

import argparse
import secrets
import subprocess
import sys
import time

NET, PRIMARY, REPLICA = "cc-ha-net", "cc-ha-primary", "cc-ha-replica"


def sh(*cmd, check=True, env=None):
    return subprocess.run(cmd, check=check, capture_output=True, text=True, env=env)


def wait(pred, timeout, step=0.3):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        try:
            if pred():
                return time.monotonic() - t0
        except Exception:
            pass
        time.sleep(step)
    return None


def cleanup():
    sh("docker", "rm", "-f", PRIMARY, REPLICA, check=False)
    sh("docker", "network", "rm", NET, check=False)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", default="postgres:16")
    ap.add_argument("--port-primary", type=int, default=55512)
    ap.add_argument("--port-replica", type=int, default=55513)
    a = ap.parse_args()
    import psycopg
    pw, rpw = secrets.token_hex(12), secrets.token_hex(12)
    p_dsn = f"postgresql://postgres:{pw}@127.0.0.1:{a.port_primary}/postgres"
    r_dsn = f"postgresql://postgres:{pw}@127.0.0.1:{a.port_replica}/postgres"
    multi = (f"postgresql://postgres:{pw}@127.0.0.1:{a.port_primary},127.0.0.1:{a.port_replica}/postgres"
             f"?target_session_attrs=read-write&connect_timeout=3")
    results = []

    def check(name, ok, detail=""):
        results.append(bool(ok))
        print(f"  [{'ok' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))

    cleanup()
    try:
        sh("docker", "network", "create", NET)
        sh("docker", "run", "-d", "--name", PRIMARY, "--network", NET, "-e", f"POSTGRES_PASSWORD={pw}",
           "-p", f"127.0.0.1:{a.port_primary}:5432", a.image, "-c", "wal_level=replica", "-c", "max_wal_senders=5",
           "-c", "hot_standby=on")
        if wait(lambda: psycopg.connect(p_dsn, connect_timeout=2).close() or True, 60) is None:
            raise SystemExit("primary did not start")
        time.sleep(3)  # the image restarts once after init
        wait(lambda: psycopg.connect(p_dsn, connect_timeout=2).close() or True, 60)
        with psycopg.connect(p_dsn, autocommit=True) as c:
            c.execute(f"CREATE ROLE replicator WITH REPLICATION LOGIN PASSWORD '{rpw}'")
        # the image's pg_hba.conf has no rule for replication connections from another host
        sh("docker", "exec", PRIMARY, "bash", "-c",
           "echo 'host replication replicator all scram-sha-256' >> \"$PGDATA/pg_hba.conf\"")
        with psycopg.connect(p_dsn, autocommit=True) as c:
            c.execute("SELECT pg_reload_conf()")
        sh("docker", "run", "-d", "--name", REPLICA, "--network", NET, "--user", "postgres", "-e", f"PGPASSWORD={rpw}",
           "-p", f"127.0.0.1:{a.port_replica}:5432", "--entrypoint", "bash", a.image, "-c",
           f"pg_basebackup -h {PRIMARY} -U replicator -D \"$PGDATA\" -R -X stream && chmod 700 \"$PGDATA\" && "
           "exec postgres -c hot_standby=on")
        up = wait(lambda: psycopg.connect(r_dsn, connect_timeout=2).execute("SELECT pg_is_in_recovery()").fetchone()[0],
                  90)
        check("replica started as a streaming standby", up is not None, f"{up:.1f}s" if up else "")
        with psycopg.connect(p_dsn) as c:
            n = c.execute("SELECT count(*) FROM pg_stat_replication WHERE state = 'streaming'").fetchone()[0]
        check("primary reports the replica streaming", n == 1)

        from context_compiler.dashboard.server import _DashboardDB
        db = _DashboardDB(multi)
        with db._pool.connection() as c:
            c.execute("CREATE TABLE IF NOT EXISTS dr_ha (id serial PRIMARY KEY, note text)")
            c.execute("INSERT INTO dr_ha (note) VALUES ('before-failure')")
            c.commit()
            on = c.execute("SELECT NOT pg_is_in_recovery()").fetchone()[0]
        check("pool on the two-host DSN lands on the primary and writes", on)
        caught = wait(lambda: psycopg.connect(r_dsn).execute("SELECT count(*) FROM dr_ha").fetchone()[0] == 1, 15)
        check("the row reached the replica before the failure", caught is not None,
              f"{caught:.2f}s lag" if caught is not None else "")

        t_fail = time.monotonic()
        sh("docker", "stop", "-t", "1", PRIMARY)
        # a write while no primary exists must fail (the replica is read-only), not silently succeed
        def write():
            with db._pool.connection(timeout=3) as c:
                c.execute("INSERT INTO dr_ha (note) VALUES ('after-failure')")
                c.commit()
        try:
            write()
            blocked = False
        except Exception:
            blocked = True
        check("with the primary down and nothing promoted, writes fail (no split brain)", blocked)
        sh("docker", "exec", REPLICA, "psql", "-U", "postgres", "-tAc", "SELECT pg_promote(wait => true)")
        t_promoted = time.monotonic() - t_fail
        ok_after = wait(lambda: write() or True, 60, 0.25)
        total = time.monotonic() - t_fail
        check("the pool writes again after the promotion with no restart of the app", ok_after is not None,
              f"{ok_after:.1f}s after promote, {total:.1f}s after the failure" if ok_after is not None else "")
        with psycopg.connect(r_dsn) as c:
            notes = sorted(r[0] for r in c.execute("SELECT note FROM dr_ha").fetchall())
        check("the row written before the failure survived on the new primary",
              "before-failure" in notes and "after-failure" in notes, f"{notes}")
        db._pool.close()
        print(f"  promote returned {t_promoted:.1f}s after the primary was stopped")
    except Exception as e:  # noqa: BLE001 - never driver text: it can carry a DSN
        check("drill ran to the end", False, type(e).__name__)
    finally:
        cleanup()
        print("  containers and network removed")
    ok = bool(results) and all(results)
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
