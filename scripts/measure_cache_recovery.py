"""The provider-cache recovery measure (C3 R3 cache recovery, Task 11; CR20), printed as a report.

Runs the same harness as python/tests/test_cache_recovery_measure.py: the real proxy as a subprocess over a fake
provider that reports cache reads by prefix identity, restarted gracefully, by a crash after 1.5 s idle and by a
crash right after the last response, against a run without a restart; and the baseline with the checkpoint off.

Usage:
    python scripts/measure_cache_recovery.py                    # local mode (file store)
    python scripts/measure_cache_recovery.py --mode shared      # shared mode (Postgres: CC_TEST_POSTGRES_DSN or --pg)
    python scripts/measure_cache_recovery.py --mode both
    python scripts/measure_cache_recovery.py --transcripts DIR  # replay your own Claude Code session files instead

`--transcripts DIR` reads Claude Code session files (*.jsonl, e.g. ~/.claude/projects/<project>/) and turns each
main-chain session into requests (every user turn that an assistant turn answers). Transcripts carry no system prompt
or tools: the corpus generator's are used. Nothing is written outside a temporary directory, which is removed at the
end (`--keep` leaves it and prints its path); the transcripts are only read.

Exit status: 1 when a gate fails (graceful and crash-after-idle: history cache read > 0 and body equal to the
control in >= 95 % of conversations; checkpoint off: history cache read > 0 in <= 50 %).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python" / "tests"))
sys.path.insert(0, str(ROOT / "python"))

import restart_harness as h  # noqa: E402


def _blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    out = []
    for b in content or []:
        if not isinstance(b, dict) or b.get("type") in ("thinking", "redacted_thinking"):
            continue
        b = {k: v for k, v in b.items() if k != "cache_control"}
        out.append(b)
    return out


def transcript_conversations(directory: Path, limit: int) -> list:
    """Claude Code session files -> corpus conversations (category `transcript`)."""
    gen = h.corpus_module()
    g = gen.Gen(random.Random(gen.SEED))
    system, tools = g.system("5m"), g.tools()
    convs = []
    for path in sorted(directory.glob("*.jsonl")):
        msgs, model = [], gen.MODEL
        last_id = None
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        requests = []
        for ln in lines:
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if e.get("type") not in ("user", "assistant") or e.get("isSidechain") or not isinstance(
                    e.get("message"), dict):
                continue
            m = e["message"]
            role = m.get("role")
            content = _blocks(m.get("content"))
            if role not in ("user", "assistant") or not content:
                continue
            if role == "assistant":
                model = m.get("model") or model
                if msgs and msgs[-1]["role"] == "user":
                    requests.append(json.loads(json.dumps(msgs)))  # the request this assistant turn answers
            if msgs and msgs[-1]["role"] == role and (role == "user" or m.get("id") == last_id):
                msgs[-1]["content"].extend(content)
            else:
                msgs.append({"role": role, "content": content})
            last_id = m.get("id")
        if len(requests) < 4 or requests[0][0]["role"] != "user":
            continue
        r = min(len(requests) - 1, max(3, len(requests) // 2))
        steps = requests[:r + 1]
        payloads = []
        for s in steps:
            p = gen._payload(system, tools, s, "5m")
            p["model"] = model if str(model).startswith("claude") else gen.MODEL
            payloads.append(p)
        convs.append({"id": path.stem[:12], "category": "transcript", "restart_after": r, "requests": payloads})
        if len(convs) >= limit:
            break
    return convs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=("local", "shared", "both"), default="local")
    ap.add_argument("--pg", default=os.environ.get("CC_TEST_POSTGRES_DSN", ""),
                    help="admin DSN for the scratch databases (shared mode); never the user's database")
    ap.add_argument("--transcripts", type=Path, help="replay Claude Code session files (*.jsonl) from DIR")
    ap.add_argument("--limit", type=int, default=20, help="at most this many transcript sessions")
    ap.add_argument("--keep", action="store_true", help="keep the temporary directory (logs, traces)")
    a = ap.parse_args(argv)

    if a.transcripts:
        corpus = transcript_conversations(a.transcripts, a.limit)
        if not corpus:
            print(f"no session in {a.transcripts} has 4 or more requests")
            return 2
        print(f"{len(corpus)} sessions from {a.transcripts}")
    else:
        corpus = h.load_corpus()
    modes = ["local", "shared"] if a.mode == "both" else [a.mode]
    if "shared" in modes and not a.pg:
        print("shared mode needs --pg or CC_TEST_POSTGRES_DSN")
        return 2
    work = Path(tempfile.mkdtemp(prefix="cc-measure-"))
    fails = []
    try:
        for mode in modes:
            print(f"measuring {mode} mode ({len(corpus)} conversations)...", flush=True)
            m = h.measure(corpus, work, a.pg if mode == "shared" else "",
                          log=lambda s: print(s, flush=True))
            print()
            print(h.format_report(m))
            print()
            fails += h.gate_failures(m)
    finally:
        if a.keep:
            print(f"kept {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)
    print("gates: " + ("pass" if not fails else "FAIL\n  " + "\n  ".join(fails)))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
