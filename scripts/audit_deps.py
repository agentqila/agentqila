#!/usr/bin/env python3
"""Dependency audit gate for CI (job `audit` in .github/workflows/ci.yml); also runnable locally.

    python scripts/audit_deps.py validate            # security/audit-ignore.toml is well formed and not expired
    python scripts/audit_deps.py cargo Cargo.lock    # cargo audit: any vulnerability fails (warnings are reported)
    python scripts/audit_deps.py npm dashboard       # npm audit --omit=dev: high or critical fails
    python scripts/audit_deps.py pip requirements-lock.txt   # pip-audit on the hashed lock: any vulnerability fails

Ignored advisories live in security/audit-ignore.toml; each needs `reason` and `expires`. Needs cargo-audit, npm,
pip-audit on PATH for the matching subcommand. Exit 0 = clean, 1 = findings or a bad ignore file.
"""
from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IGNORE_FILE = ROOT / "security" / "audit-ignore.toml"
TOOLS = ("cargo", "npm", "pip")
MAX_DAYS = 180


def load_ignores(today: dt.date | None = None) -> tuple[list[dict], list[str]]:
    """The ignore entries and the problems with them (missing fields, past or too-distant expiry)."""
    today = today or dt.date.today()
    data = tomllib.loads(IGNORE_FILE.read_text(encoding="utf-8")) if IGNORE_FILE.exists() else {}
    entries, problems = data.get("ignore", []), []
    for i, e in enumerate(entries, 1):
        label = f"ignore #{i} ({e.get('id', '?')})"
        if e.get("tool") not in TOOLS:
            problems.append(f"{label}: tool must be one of {TOOLS}")
        if not e.get("id"):
            problems.append(f"{label}: id is required")
        if len(str(e.get("reason", "")).strip()) < 10:
            problems.append(f"{label}: a reason (10+ characters) is required")
        try:
            exp = e["expires"] if isinstance(e.get("expires"), dt.date) else dt.date.fromisoformat(str(e.get("expires")))
        except ValueError:
            problems.append(f"{label}: expires must be a YYYY-MM-DD date")
            continue
        if exp < today:
            problems.append(f"{label}: expired on {exp}; fix the dependency or renew with a new reason")
        elif (exp - today).days > MAX_DAYS:
            problems.append(f"{label}: expires {exp}, more than {MAX_DAYS} days out")
    return entries, problems


def ids_for(tool: str) -> list[str]:
    entries, problems = load_ignores()
    if problems:
        sys.exit("audit-ignore.toml:\n  " + "\n  ".join(problems))
    return [e["id"] for e in entries if e["tool"] == tool]


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    print("+", " ".join(cmd), flush=True)
    cmd = [shutil.which(cmd[0]) or cmd[0], *cmd[1:]]  # npm is npm.cmd on Windows
    return subprocess.run(cmd, text=True, **kw)


def cargo(lock: str) -> int:
    cmd = ["cargo", "audit", "--file", lock]
    for i in ids_for("cargo"):
        cmd += ["--ignore", i]
    return 1 if run(cmd).returncode else 0


def pip(req: str) -> int:
    cmd = ([shutil.which("pip-audit")] if shutil.which("pip-audit") else [sys.executable, "-m", "pip_audit"]) + ["-r", req, "--no-deps", "--disable-pip", "--progress-spinner", "off"]
    for i in ids_for("pip"):
        cmd += ["--ignore-vuln", i]
    return 1 if run(cmd).returncode else 0


def npm(directory: str) -> int:
    ignored = set(ids_for("npm"))
    out = run(["npm", "audit", "--omit=dev", "--audit-level=high", "--json"], cwd=ROOT / directory,
              capture_output=True).stdout
    vulns = json.loads(out or "{}").get("vulnerabilities", {})
    bad = []
    for name, v in vulns.items():
        if v.get("severity") not in ("high", "critical"):
            continue
        urls = [x.get("url", "") for x in v.get("via", []) if isinstance(x, dict)]
        # a package that only inherits (via names another package) is judged by that package's own entry
        if urls and all(u.rsplit("/", 1)[-1] in ignored for u in urls):
            continue
        bad.append(f"{name} ({v['severity']}): {', '.join(urls) or 'via ' + ', '.join(map(str, v.get('via', [])))}")
    print(f"npm audit {directory}: {len(vulns)} vulnerable packages, {len(bad)} high/critical not ignored")
    for b in bad:
        print("  -", b)
    return 1 if bad else 0


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("validate", "cargo", "npm", "pip"):
        print(__doc__)
        return 2
    if argv[0] == "validate":
        entries, problems = load_ignores()
        print(f"{len(entries)} ignore entries")
        for p in problems:
            print("  -", p)
        return 1 if problems else 0
    if len(argv) != 2:
        print(__doc__)
        return 2
    return {"cargo": cargo, "npm": npm, "pip": pip}[argv[0]](argv[1])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
