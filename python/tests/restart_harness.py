"""The restart harness of the provider-cache recovery measure (C3 R3 cache recovery, Task 11; CR20).

The real proxy (proxy/cc_proxy.py, through _restart_proxy_main.py) runs as a subprocess over a PrefixCacheProvider,
with CC_PROXY_NO_DB=1, an isolated home and checkpoint dir, fixed keys and an ephemeral port. A run is:

  phase A: every conversation of the corpus is replayed up to its restart point (in corpus order, one proxy process)
  restart: none (the control) | graceful (`/__cc_shutdown`, the restart guard on: 409 is recorded, then `?force=1`)
           | crash_idle (kill after 1.5 s idle) | crash_now (kill right after the last response)
  phase B: each conversation's post-restart request (a new proxy process on the same store)

Per conversation it records the provider's `cache_read_input_tokens` for the post-restart request, the forwarded
body (compared byte for byte with the control run's), and the request's `checkpoint` / `cache_check` trace steps.

The read the gates count is the **history read**: `cache_read_input_tokens` minus the tokens of the forwarded tools
and system blocks. Claude Code sends `system` as a list of blocks with `cache_control` on it, and the proxy forwards
a list-form system unchanged, so the system breakpoint is read after any restart, checkpoint or not: a raw
"read > 0" is 100 % with the checkpoint off and cannot tell a recovered conversation from a re-cached one. The raw
rate is reported next to it.
`mode="shared"` runs the proxy with a workspace identity and the Postgres checkpoint on a scratch database (one per
run); `checkpoint=False` is the baseline (CC_PROXY_CHECKPOINT=0, the same harness).

Used by test_cache_recovery_measure.py (gated) and scripts/measure_cache_recovery.py (prints the report)."""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

from prefix_cache_provider import PrefixCacheProvider, block_tokens

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
LAUNCHER = HERE / "_restart_proxy_main.py"
CHECKPOINT_KEY = "c3" * 32
VAULT_KEY = "5a" * 32
WORKSPACE = "ws_measure"
IDLE_S = 1.5
GATE = 0.95
BASELINE_MAX = 0.50
UA = "claude-cli/2.1.291 (external, cli)"
RESTARTS = ("graceful", "crash_idle", "crash_now")
GATED = ("graceful", "crash_idle")


def load_corpus() -> list:
    spec = importlib.util.spec_from_file_location("gen_restart_corpus", ROOT / "scripts" / "gen_restart_corpus.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.generate()


def corpus_module():
    spec = importlib.util.spec_from_file_location("gen_restart_corpus", ROOT / "scripts" / "gen_restart_corpus.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ── shared mode: a scratch database per run ──────────────────────────────────────────────────────────────────────

def create_scratch_db(admin_dsn: str) -> str:
    import psycopg
    from context_compiler import catalog_store as store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    name = f"cc_measure_{uuid.uuid4().hex[:10]}"
    assert name != "ccdb"
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    dsn = admin_dsn.rsplit("/", 1)[0] + "/" + name
    with psycopg.connect(dsn) as c:
        c.execute(SCHEMA_SQL)
        store.ensure_schema(c)
        store.apply_r2_migration(c, [("alice", "admin", True)])
        c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, 'org_default', 'Measure')",
                  (WORKSPACE,))
        c.commit()
    return dsn


def drop_scratch_db(admin_dsn: str, dsn: str) -> None:
    import psycopg
    name = dsn.rsplit("/", 1)[1]
    assert name.startswith("cc_measure_")
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


# ── the proxy process ────────────────────────────────────────────────────────────────────────────────────────────

class Proxy:
    def __init__(self, home: Path, upstream: str, trace: Path, checkpoint: bool, pg: str = "",
                 extra_env: dict = None, extra_args: tuple = ()):
        self.port = _free_port()
        self.trace = trace
        self.log_path = home / f"proxy-{self.port}.log"
        env = {k: v for k, v in os.environ.items() if not k.startswith("CC_")}
        env.update({
            "CC_UPSTREAM": upstream, "CC_PROXY_PORT": str(self.port), "CC_PROXY_HOST": "127.0.0.1",
            "CC_PROXY_NO_DB": "1", "CC_PROXY_OTEL": "0", "CC_DASHBOARD_URL": "http://localhost:9",
            "CC_PROXY_PROMPT_SCORING": "0", "CC_CORE_STRICT": "1", "CC_VAULT_KEY": VAULT_KEY,
            "CC_CHECKPOINT_KEY": CHECKPOINT_KEY, "CC_CHECKPOINT_DIR": str(home / "checkpoint"),
            "CC_PROXY_CHECKPOINT": "1" if (checkpoint and not pg) else "0",
            "HOME": str(home), "USERPROFILE": str(home), "PYTHONUTF8": "1",
            "PYTHONPATH": os.pathsep.join(p for p in (str(ROOT / "python"), os.environ.get("PYTHONPATH")) if p)})
        env.update(extra_env or {})
        args = [sys.executable, str(LAUNCHER), "--trace", str(trace)]
        if pg:
            args += ["--pg", pg, "--workspace", WORKSPACE, "--checkpoint", "1" if checkpoint else "0"]
        args += list(extra_args)
        self._log = open(self.log_path, "ab")
        self.proc = subprocess.Popen(args, cwd=str(home), env=env, stdout=self._log, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL)
        self._wait_ready()

    def _conn(self, timeout=600):
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)

    def _wait_ready(self, timeout=180.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                raise RuntimeError(f"proxy exited ({self.proc.returncode}):\n{self.log_tail()}")
            try:
                code, _ = self.get("/__cc_status", timeout=2)
                if code == 200:
                    return
            except OSError:
                pass
            time.sleep(0.1)
        raise RuntimeError(f"proxy not ready:\n{self.log_tail()}")

    def log_tail(self, n=40) -> str:
        try:
            return "\n".join(self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
        except OSError:
            return ""

    def get(self, path, timeout=30):
        c = self._conn(timeout)
        try:
            c.request("GET", path)
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()

    def post(self, body: bytes) -> int:
        c = self._conn()
        try:
            c.request("POST", "/v1/messages", body=body, headers={
                "Content-Type": "application/json", "anthropic-version": "2023-06-01", "User-Agent": UA,
                "x-api-key": "sk-ant-measure-0000"})
            r = c.getresponse()
            r.read()
            return r.status
        finally:
            c.close()

    def checkpoint_status(self) -> dict:
        code, raw = self.get("/__cc_status")
        return json.loads(raw).get("checkpoint", {}) if code == 200 else {}

    def shutdown(self, force: bool) -> tuple:
        """(status, reply) of /__cc_shutdown; then waits for the process to exit."""
        code, raw = self.get("/__cc_shutdown" + ("?force=1" if force else ""), timeout=30)
        try:
            reply = json.loads(raw)
        except ValueError:
            reply = raw.decode(errors="replace")
        if code == 200:
            self.wait_exit()
        return code, reply

    def wait_exit(self, timeout=60.0) -> None:
        try:
            self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(10)
        self._log.close()

    def kill(self) -> None:
        self.proc.kill()  # TerminateProcess on Windows, SIGKILL on POSIX: nothing of Python's shutdown runs
        self.proc.wait(30)
        self._log.close()

    def trace_lines(self, n: int, timeout=30.0) -> list:
        """The first `n` requests' trace rows (one JSON line per request, in request order)."""
        end = time.monotonic() + timeout
        lines = []
        while time.monotonic() < end:
            try:
                lines = [ln for ln in self.trace.read_text(encoding="utf-8").splitlines() if ln.strip()]
            except OSError:
                lines = []
            if len(lines) >= n:
                break
            time.sleep(0.1)
        return [json.loads(ln) for ln in lines[:n]]


def _steps(rows, component):
    return [r for r in rows if r.get("component") == component]


def _detail(row):
    d = row.get("detail")
    if isinstance(d, str):
        try:
            return json.loads(d)
        except ValueError:
            return {}
    return d or {}


def run(corpus, restart: str, checkpoint: bool, workdir: Path, pg_admin: str = "", log=print) -> dict:
    """One run (restart in {"none", *RESTARTS}); returns {"convs": [...], ...}."""
    shared = bool(pg_admin)
    name = f"{'shared' if shared else 'local'}-{restart}-{'ckpt' if checkpoint else 'off'}"
    home = workdir / name
    if home.exists():
        shutil.rmtree(home)
    home.mkdir(parents=True)
    pg = create_scratch_db(pg_admin) if shared else ""
    provider = PrefixCacheProvider()
    t0 = time.monotonic()
    out = {"name": name, "restart": restart, "checkpoint": checkpoint, "mode": "shared" if shared else "local"}
    try:
        p = Proxy(home, provider.url, home / "trace-a.jsonl", checkpoint, pg)
        for conv in corpus:
            for req in conv["requests"][:conv["restart_after"]]:
                status = p.post(_body(req))
                if status != 200:
                    raise RuntimeError(f"{name}: phase A {conv['id']} got {status}:\n{p.log_tail()}")
        out["phase_a_s"] = round(time.monotonic() - t0, 1)
        out["status_before"] = p.checkpoint_status()
        if restart == "none":
            q = p
        else:
            if restart == "graceful":
                code, reply = p.shutdown(force=False)
                out["shutdown"] = {"status": code, "reply": reply}
                if code != 200:  # the restart guard refused: recorded, then forced
                    code2, _ = p.shutdown(force=True)
                    out["shutdown"]["forced"] = code2
            elif restart == "crash_idle":
                time.sleep(IDLE_S)
                p.kill()
            elif restart == "crash_now":
                p.kill()
            t1 = time.monotonic()
            q = Proxy(home, provider.url, home / "trace-b.jsonl", checkpoint, pg)
            out["restart_s"] = round(time.monotonic() - t1, 1)
        convs = []
        for conv in corpus:
            n0 = len(provider.records)
            status = q.post(_body(conv["requests"][conv["restart_after"]]))
            rec = provider.records[-1] if len(provider.records) == n0 + 1 else None
            read = rec[1]["cache_read_input_tokens"] if rec else 0
            convs.append({"id": conv["id"], "category": conv["category"], "status": status,
                          "body": rec[0] if rec else None, "cache_read": read,
                          "history_read": max(0, read - _static_tokens(rec[0])) if rec else 0,
                          "cache_write": rec[1]["cache_creation_input_tokens"] if rec else 0})
        out["status_after"] = q.checkpoint_status()
        n_sent = sum(c["restart_after"] for c in corpus) if restart == "none" else 0
        traces = q.trace_lines(n_sent + len(corpus))[n_sent:]
        for c, rows in zip(convs, traces):
            ck = _steps(rows, "checkpoint")
            cc = _steps(rows, "cache_check")
            c["checkpoint"] = ck[0]["decision"] if ck else ""
            d = _detail(ck[0]) if ck else {}
            c["restored"], c["mismatched"] = d.get("restored"), d.get("mismatched")
            c["cache_check"] = cc[0]["decision"] if cc else ""
        out["trace_complete"] = len(traces) == len(corpus)
        q.shutdown(force=True)
        out["convs"] = convs
        out["total_s"] = round(time.monotonic() - t0, 1)
        log(f"  {name}: {out['total_s']} s (phase A {out['phase_a_s']} s, restart {out.get('restart_s', 0)} s)")
        return out
    finally:
        provider.close()
        for proc in (locals().get("p"), locals().get("q")):
            if proc is not None and proc.proc.poll() is None:
                proc.kill()
        if pg:
            drop_scratch_db(pg_admin, pg)


def _static_tokens(raw: bytes) -> int:
    """Tokens of the forwarded body's tools and system blocks: the prefix every request of a conversation shares
    (the proxy forwards a list-form system, Claude Code's shape, unchanged), so a read of it says nothing about the
    conversation's history."""
    try:
        body = json.loads(raw)
    except ValueError:
        return 0
    return sum(block_tokens({"model": body.get("model"), "tools": body.get("tools"), "system": body.get("system"),
                             "messages": []}))


def _body(payload) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode()


def compare(control: dict, result: dict) -> dict:
    """Per conversation and per category: cache read > 0, body equal to the control's, restored / mismatched."""
    expect = {c["id"]: c["body"] for c in control["convs"]}
    rows = []
    for c in result["convs"]:
        rows.append({**{k: v for k, v in c.items() if k != "body"},
                     "equal": c["body"] is not None and c["body"] == expect.get(c["id"])})
    n = len(rows)
    cats: dict = {}
    for r in rows:
        k = cats.setdefault(r["category"], {"n": 0, "read": 0, "equal": 0, "restored": 0, "mismatched": 0})
        k["n"] += 1
        k["read"] += r["history_read"] > 0
        k["equal"] += r["equal"]
        k["restored"] += r.get("restored") or 0
        k["mismatched"] += r.get("mismatched") or 0
    return {"name": result["name"], "restart": result["restart"], "checkpoint": result["checkpoint"],
            "mode": result["mode"], "n": n, "read_rate": sum(r["history_read"] > 0 for r in rows) / n,
            "raw_read_rate": sum(r["cache_read"] > 0 for r in rows) / n,
            "equal_rate": sum(r["equal"] for r in rows) / n, "categories": cats, "rows": rows,
            "shutdown": result.get("shutdown"), "trace_complete": result.get("trace_complete"),
            "status_after": result.get("status_after"), "total_s": result.get("total_s")}


def measure(corpus, workdir: Path, pg_admin: str = "", restarts=RESTARTS, baseline=True, log=print) -> dict:
    """The control run, each restart with the checkpoint, and the baseline (graceful, checkpoint off)."""
    control = run(corpus, "none", True, workdir, pg_admin, log)
    ctrl = compare(control, control)
    out = {"mode": "shared" if pg_admin else "local", "control": ctrl, "runs": {}}
    for r in restarts:
        out["runs"][r] = compare(control, run(corpus, r, True, workdir, pg_admin, log))
    if baseline:
        out["baseline"] = compare(control, run(corpus, "graceful", False, workdir, pg_admin, log))
    return out


def gate_failures(m: dict) -> list:
    fails = []
    for r in GATED:
        x = m["runs"].get(r)
        if x is None:
            continue
        if x["read_rate"] < GATE:
            fails.append(f"{m['mode']} {r}: history cache read > 0 in {x['read_rate']:.1%} < 95%")
        if x["equal_rate"] < GATE:
            fails.append(f"{m['mode']} {r}: body equal to control in {x['equal_rate']:.1%} < 95%")
    b = m.get("baseline")
    if b is not None and b["read_rate"] > BASELINE_MAX:
        fails.append(f"{m['mode']}: corpus does not exercise restart loss (checkpoint off: history cache read > 0 in "
                     f"{b['read_rate']:.1%} > 50%)")
    return fails


def format_report(m: dict) -> str:
    lines = [f"## {m['mode']} mode"]
    c = m["control"]
    lines.append(f"control (no restart): history cache read > 0 {c['read_rate']:.1%}, {c['total_s']} s")
    runs = [(f"checkpoint on, {r}", x) for r, x in m["runs"].items()]
    if m.get("baseline"):
        runs.append(("checkpoint off, graceful (baseline)", m["baseline"]))
    lines.append("")
    lines.append("| run | history cache read > 0 | body = control | any cache read > 0 | items restored | mismatched "
                 "| guard: warm (restored) | gate |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for label, x in runs:
        restored = sum((r.get("restored") or 0) for r in x["rows"])
        mism = sum((r.get("mismatched") or 0) for r in x["rows"])
        if x["checkpoint"] and x["restart"] in GATED:
            gate = "pass" if x["read_rate"] >= GATE and x["equal_rate"] >= GATE else "FAIL"
        elif not x["checkpoint"]:
            gate = "pass (<= 50%)" if x["read_rate"] <= BASELINE_MAX else "FAIL (> 50%)"
        else:
            gate = "reported"
        warm = sum("restored from the compile checkpoint" in (r.get("cache_check") or "") for r in x["rows"])
        lines.append(f"| {label} | {x['read_rate']:.1%} | {x['equal_rate']:.1%} | {x['raw_read_rate']:.1%} | {restored} "
                     f"| {mism} | {warm} / {x['n']} | {gate} |")
    lines.append("")
    lines.append("Per category (history cache read > 0 / body = control, of n):")
    lines.append("")
    cats = list(c["categories"])
    lines.append("| run | " + " | ".join(f"{k} (n={c['categories'][k]['n']})" for k in cats) + " |")
    lines.append("|---|" + "---|" * len(cats))
    for label, x in runs:
        lines.append(f"| {label} | " + " | ".join(
            f"{x['categories'][k]['read']} / {x['categories'][k]['equal']}" for k in cats) + " |")
    for label, x in runs:
        bad = [r for r in x["rows"] if not (r["history_read"] > 0 and r["equal"])]
        sd = x.get("shutdown")
        if sd:
            lines.append(f"- {label}: /__cc_shutdown -> {sd.get('status')} "
                         f"{sd.get('reply') if isinstance(sd.get('reply'), str) else json.dumps(sd.get('reply'))[:160]}"
                         + (f" (then ?force=1 -> {sd['forced']})" if "forced" in sd else ""))
        if x["checkpoint"] and bad:
            lines.append(f"- {label}: not recovered: " + ", ".join(
                f"{r['id']} (history read {r['history_read']}, equal {r['equal']}, {r.get('checkpoint') or 'no step'})"
                for r in bad[:12]) + (" ..." if len(bad) > 12 else ""))
        if not x.get("trace_complete"):
            lines.append(f"- {label}: trace incomplete")
    return "\n".join(lines)
