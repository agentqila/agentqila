"""The nightly quality run (plan 2026-11-05-quality-monitoring, part 4).

1. The OFFLINE gate (`python -m context_compiler.quality_ab gate`, the stub model) and the session set dry run.
2. ONLY when CC_QUALITY_ANTHROPIC_KEY is in the environment: a small, cheap REAL run of the session experiment
   (default Haiku, session-v2, --per-family 4, k 3, cap CC_QUALITY_NIGHTLY_CAP_USD, default 0.25 USD).

Appends ONE counts-only JSON line to the history file (first argument, default ~/.context-compiler/quality-history.jsonl):
{ts, date, status ok|loss|failed, offline_gate, session_dry_run, real}. Never a key, a prompt or an answer: the output
of the child processes is not copied anywhere except the counts read from the real run's result file. The proxy's
monitor reads the last line and trips the stale-truncation switch on `status: loss`; the dashboard shows the last 14.

Exit 0 when everything passed; 1 on a loss beyond tolerance/noise or on a failed run.

Usage:  python scripts/quality_nightly.py [HISTORY_FILE] [--family haiku] [--per-family 4] [--k 3]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KEY_VAR = "CC_QUALITY_ANTHROPIC_KEY"
DEFAULT_HISTORY = os.path.join(os.path.expanduser("~"), ".context-compiler", "quality-history.jsonl")


def _run(cmd: list, cwd: Path, timeout: int) -> int:
    """Return code of a child; its output is discarded (counts come from the result file only)."""
    try:
        return subprocess.run(cmd, cwd=str(cwd), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=timeout).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 124


def real_counts(result_path: str) -> dict:
    """Counts and verdict of the real run's result file (the ALL scope): no text."""
    d = json.loads(Path(result_path).read_text(encoding="utf-8"))
    a = (d.get("families") or {}).get("ALL") or {}
    run = d.get("run") or {}
    return {"ran": True, "model": str(d.get("model") or "")[:60], "verdict": a.get("verdict"),
            "delta_points": a.get("delta_points"), "tasks": a.get("tasks"), "calls": run.get("calls"),
            "spend_usd": run.get("spend_usd"), "run_status": run.get("status")}


def nightly(history: str, family: str = "haiku", per_family: int = 4, k: int = 3, run=_run, env=None, now=None) -> dict:
    env = os.environ if env is None else env
    py = sys.executable
    offline = run([py, "-m", "context_compiler.quality_ab", "gate", "--levels", "O1,O2"], ROOT / "python", 1200)
    tmp = tempfile.mkdtemp(prefix="cc-nightly-")
    dry_out = os.path.join(tmp, "dry.json")
    dry = run([py, str(ROOT / "scripts" / "quality_session_experiment.py"), "--dry-run", "--per-family", "2", "--k", "2",
               "--out", dry_out], ROOT, 1200)
    real = None
    status = "ok" if offline == 0 and dry == 0 else "failed"
    if env.get(KEY_VAR):
        cap = str(env.get("CC_QUALITY_NIGHTLY_CAP_USD") or "0.25")
        out = os.path.join(tmp, "real.json")
        rc = run([py, str(ROOT / "scripts" / "quality_session_experiment.py"), "--family", family, "--k", str(k),
                  "--per-family", str(per_family), "--cap-usd", cap, "--set", "session-v2", "--out", out], ROOT, 3600)
        if rc != 0 or not os.path.exists(out):
            real = {"ran": True, "exit": rc}
            status = "failed"
        else:
            real = real_counts(out)
            if real.get("verdict") == "loss" and status == "ok":
                status = "loss"
    else:
        real = {"ran": False, "reason": "no key in the environment"}
    ts = time.time() if now is None else now
    line = {"ts": round(ts, 1), "date": time.strftime("%Y-%m-%d", time.gmtime(ts)), "status": status,
            "offline_gate": "pass" if offline == 0 else "fail", "session_dry_run": "pass" if dry == 0 else "fail",
            "real": real}
    Path(history).parent.mkdir(parents=True, exist_ok=True)
    with open(history, "a", encoding="utf-8") as f:
        f.write(json.dumps(line) + chr(10))
    return line


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split(chr(10))[0])
    ap.add_argument("history", nargs="?", default=DEFAULT_HISTORY)
    ap.add_argument("--family", default="haiku")
    ap.add_argument("--per-family", type=int, default=4)
    ap.add_argument("--k", type=int, default=3)
    a = ap.parse_args(argv)
    line = nightly(a.history, a.family, a.per_family, a.k)
    print(json.dumps(line))
    return 0 if line["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
