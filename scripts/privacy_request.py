"""Operator data-subject workflow. Never searches prompt text or prints exported records.

See docs/privacy/data-subject-requests.md. Erase is a dry run unless --apply and
--ingestion-paused are both supplied. Use an owner DSN, never a tenant app role.
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("export", "erase"))
    p.add_argument("--manifest", required=True)
    p.add_argument("--output", required=True, help="new file in an access-controlled directory")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--ingestion-paused", action="store_true", help="operator confirms writers and replay workers are stopped")
    p.add_argument("--max-rows", type=int, default=10000)
    a = p.parse_args(argv)
    if a.apply and (a.action != "erase" or not a.ingestion_paused):
        p.error("--apply requires erase and --ingestion-paused")
    if not os.environ.get("CC_PRIVACY_ADMIN_DSN"):
        p.error("set CC_PRIVACY_ADMIN_DSN to an owner connection; it is never printed")
    try:
        import psycopg
        from context_compiler.privacy_requests import process
        manifest = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
        # Reserve the output before deleting: an existing file is never overwritten.
        fd = os.open(a.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            with psycopg.connect(os.environ["CC_PRIVACY_ADMIN_DSN"], autocommit=True) as conn:
                result = process(conn, manifest, action=a.action, apply=a.apply, max_rows=a.max_rows)
            json.dump(result, output, indent=2, default=str)
            output.flush()
            os.fsync(output.fileno())
    except Exception as e:
        # Errors may contain connection strings or personal values. Report a type only.
        print(f"privacy request failed ({type(e).__name__}); inspect the reserved output file before retry", file=sys.stderr)
        return 1
    print("Privacy request recorded. Review the output's coverage and manual_review fields.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
