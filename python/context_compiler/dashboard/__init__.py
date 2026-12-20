"""AgentQila real-time dashboard."""
from __future__ import annotations


def _config_paths() -> list:
    """cc.config.json locations, in order (tests replace this so they never read the user's real config)."""
    from pathlib import Path
    return [Path.cwd() / "cc.config.json", Path(__file__).parent.parent.parent.parent / "cc.config.json",
            Path.home() / ".cc.config.json"]


def main(argv: list | None = None) -> None:
    """CLI entry point: cc-dashboard. A start the dashboard refuses (security.InsecureStartup: a non-loopback bind
    without CC_ADMIN_PASSWORD / CC_SECRET_KEY / CC_DASHBOARD_ALLOWED_HOSTS, a default password, a corrupt users file)
    exits with code 2 and every problem listed, never a traceback."""
    import argparse
    import json
    import os
    import sys

    from context_compiler.versioning import describe

    parser = argparse.ArgumentParser(description="AgentQila Dashboard")
    parser.add_argument("--version", action="version", version=f"cc-dashboard {describe()}")
    parser.add_argument("--dsn", default="", help="PostgreSQL DSN")
    parser.add_argument("--port", type=int, default=8741, help="Port (default: 8741)")
    parser.add_argument("--host", default="127.0.0.1",
                        help="Host (default: 127.0.0.1). A non-loopback host needs CC_ADMIN_PASSWORD, "
                             "CC_SECRET_KEY and CC_DASHBOARD_ALLOWED_HOSTS (docs/security.md)")
    parser.add_argument("--purge", type=int, metavar="DAYS", help="Purge data older than DAYS days, then exit")
    parser.add_argument("--ssl-cert", default="", help="SSL certificate file for HTTPS")
    parser.add_argument("--ssl-key", default="", help="SSL key file for HTTPS")
    parser.add_argument("--reset-admin-password", action="store_true",
                        help="Set a new random password for 'admin', print it once, then exit")
    parser.add_argument("--reset-mfa", metavar="USER", default="",
                        help="Remove MFA from a local account (lost authenticator and recovery codes), then exit")
    parser.add_argument("--redact-legacy-content", action="store_true",
                        help="Redact, in place, stored content written before content protection, then exit")
    parser.add_argument("--reprice-runs", action="store_true",
                        help="Recompute cc_runs cost / cache-miss columns from cc_llm_usage (dry run unless --apply), "
                             "then exit")
    parser.add_argument("--apply", action="store_true", help="With --reprice-runs: write the changes")
    parser.add_argument("--batch", type=int, default=500, help="With --reprice-runs: runs per batch (default 500)")
    args = parser.parse_args(argv)

    dsn = args.dsn or os.environ.get("CC_METRICS_DSN", "")
    config_paths = _config_paths()

    if not dsn:
        # Auto-load from config file
        for cfg_path in config_paths:
            try:
                if cfg_path.exists():
                    dsn = json.loads(cfg_path.read_text()).get("metrics_dsn", "")
                    if dsn:
                        break
            except Exception:
                pass

    if "CC_SECRET_KEY" not in os.environ:
        # A token secret from cc.config.json ("dashboard_secret_key") still wins over the generated secret file.
        for cfg_path in config_paths:
            try:
                if cfg_path.exists():
                    key = json.loads(cfg_path.read_text()).get("dashboard_secret_key", "")
                    if key:
                        os.environ["CC_SECRET_KEY"] = key
                        break
            except Exception:
                pass

    from context_compiler.dashboard.security import InsecureStartup, users_path

    def refuse(e: InsecureStartup) -> None:
        print(f"cc-dashboard: {e}", file=sys.stderr)
        sys.exit(2)

    if args.reset_admin_password:
        from context_compiler.dashboard.auth import UserStore
        try:
            # Safe while the dashboard runs: the store locks the users file and merges (the dashboard sees it at once).
            password = UserStore(users_path()).reset_admin_password()
        except InsecureStartup as e:
            refuse(e)
        print(f"New dashboard admin password (shown once): {password}\n"
              f"Sign in as 'admin'. Stored hashed in {users_path()}.")
        if os.environ.get("CC_ADMIN_PASSWORD"):
            print("Note: CC_ADMIN_PASSWORD is set; it replaces this password on the next start.", file=sys.stderr)
        return

    if args.reset_mfa:
        from context_compiler.dashboard.auth import UserStore
        try:
            done = UserStore(users_path()).mfa_reset(args.reset_mfa)
        except InsecureStartup as e:
            refuse(e)
        print(f"MFA removed from '{args.reset_mfa}'." if done else f"'{args.reset_mfa}' has no MFA.")
        return

    if args.reprice_runs:
        if not dsn:
            print("cc-dashboard: no database (set --dsn or CC_METRICS_DSN)", file=sys.stderr)
            sys.exit(2)
        if args.apply and os.environ.get("CC_DASHBOARD_READ_ONLY", "").strip() == "1":
            print("cc-dashboard: dashboard is read-only; refusing to reprice")
            sys.exit(2)
        import psycopg
        from context_compiler.runs_reprice import reprice
        opts = None if args.apply else "-c default_transaction_read_only=on"  # a dry run cannot write

        def connect():
            return psycopg.connect(dsn, options=opts) if opts else psycopg.connect(dsn)
        reprice(connect, apply=args.apply, batch=args.batch)
        return

    if args.redact_legacy_content:
        if not dsn:
            print("cc-dashboard: no database (set --dsn or CC_METRICS_DSN)", file=sys.stderr)
            sys.exit(2)
        if os.environ.get("CC_DASHBOARD_READ_ONLY", "").strip() == "1":
            print("cc-dashboard: dashboard is read-only; refusing to redact")
            sys.exit(2)
        from context_compiler.dashboard.server import RedactionDbError, RedactionFailed, _DashboardDB
        db = _DashboardDB(dsn)
        try:
            n = db.redact_legacy_content()
        except (RedactionFailed, RedactionDbError) as e:
            print(f"cc-dashboard: {e}")
            sys.exit(2)
        except PermissionError:
            print("cc-dashboard: dashboard is read-only; refusing to redact")
            sys.exit(2)
        finally:
            db._pool.close()
        print(f"Redacted {n} stored content row(s) written before content protection.")
        return

    if args.purge is not None:
        from context_compiler.metrics.postgres import PostgresSink
        sink = PostgresSink(dsn)
        results = sink.purge_old_data(args.purge)
        print(f"Purged data older than {args.purge} days:")
        for table, count in results.items():
            print(f"  {table}: {count} rows deleted")
        sink.close()
        return

    from context_compiler import migrations
    if dsn:
        # schema version (migrations.py): a database newer than this build is refused before anything is built; with
        # CC_SCHEMA_AUTO_MIGRATE=0 a missing or stale schema is refused too, naming the migrate command
        try:
            migrations.preflight(dsn)
        except migrations.SchemaVersionError as e:
            if e.action != "core_stale" or not migrations.auto_migrate():
                print(f"cc-dashboard: {e}", file=sys.stderr)
                sys.exit(2)
    from context_compiler.dashboard.server import create_app
    try:
        app = create_app(dsn, bind_host=args.host)
    except InsecureStartup as e:
        refuse(e)
    if dsn:
        try:  # numbered migrations pending on a recorded database (the dashboard was rolled first): apply them now
            done = migrations.apply_pending(dsn)
            if done:
                print(f"cc-dashboard: schema migrations applied: {', '.join(str(v) for v in done)}")
        except migrations.SchemaVersionError as e:
            if e.action != "core_stale":
                print(f"cc-dashboard: {e}", file=sys.stderr)
                sys.exit(2)
        except Exception as e:  # noqa: BLE001 - a held lock or a lost link: the next start (or the proxy's) applies them
            print(f"cc-dashboard: pending schema migrations not applied ({type(e).__name__}); retried at the next start",
                  file=sys.stderr)

    if dsn and os.environ.get("CC_DASHBOARD_READ_ONLY", "").strip() != "1":
        from context_compiler import retention_job  # opt-in (CC_RETENTION_JOB=1): scheduled retention, one replica at a time
        import psycopg as _pg
        retention_job.start(lambda: _pg.connect(dsn, connect_timeout=10))

    import uvicorn
    ssl_kwargs = {}
    if args.ssl_cert and args.ssl_key:
        ssl_kwargs = {"ssl_certfile": args.ssl_cert, "ssl_keyfile": args.ssl_key}
    # proxy_headers=False: the request's peer is always the TCP peer, never an X-Forwarded-For value (locality and
    # the rate limiter key on it).
    uvicorn.run(app, host=args.host, port=args.port, proxy_headers=False, **ssl_kwargs)
