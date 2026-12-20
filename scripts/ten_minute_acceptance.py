#!/usr/bin/env python
"""Ten-minute acceptance: from a clean virtualenv to a governed request, each step timed against its budget.

    python scripts/ten_minute_acceptance.py --wheel-dir dist/wheels --mode proxy [--out acceptance-times.json]

Runs the five steps of docs/superpowers/specs/2026-12-16-ten-minute-setup-design.md section 2 against an installed wheel
(install, start, wire, proof, dashboard), writes `acceptance-times.json` (`{step, seconds, budget, ok}` per step and a `total`
row) and exits 1 when any step or the total is over its budget (or a step fails). Each mode has its own budget row (design
section 11.4) and its own proof: proxy = one request through the proxy; embedded = a child process that governs itself, a run
on the `embedded` path and NO proxy process; hybrid = both, on one application.

Nothing real is called: a scripted provider (the one `aq demo` uses) is the upstream, so a run needs no key and spends nothing.
Budget scope of `install`: it measures installing AgentQila only (`pip install agentqila[local]` from the wheel, plus venv
creation). The embedded/hybrid stub project's own provider SDK (openai) is the app's dependency, which a real embedded user
already has: it is installed before the measured part and reported as `app_sdk_install_seconds` on the install row.

The machine's own ~/.claude is never read: HOME is a stub directory with a stub Claude Code settings file.
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

#: THE budget tables, seconds, one per mode. They match the design's tables (section 2 for proxy, section 11.4 for every mode;
#: checked by a test). Each mode totals at most TOTAL_BUDGET.
MODE_BUDGETS = {
    "proxy": {"install": 120, "start": 60, "wire": 120, "proof": 120, "dashboard": 180},
    "embedded": {"install": 120, "start": 60, "wire": 60, "proof": 120, "dashboard": 180},
    "hybrid": {"install": 120, "start": 60, "wire": 120, "proof": 120, "dashboard": 180},
}
BUDGETS = MODE_BUDGETS["proxy"]  # the proxy row (kept for the callers that predate the other modes)
TOTAL_BUDGET = 600
STEP_ORDER = ("install", "start", "wire", "proof", "dashboard")
MODES = tuple(MODE_BUDGETS)


class StepFailed(Exception):
    """A step that did not do what it must (the message holds no secret)."""


_PROXY_LINE = re.compile(r"^governed: yes  mode: observe  run: (\S+)$", re.M)
_EMBEDDED_LINE = re.compile(r"^governed: yes  mode: observe  runtime: embedded  run: (\S+)$", re.M)
_HYBRID_LINE = re.compile(r"^hybrid: yes  application: (\S+)", re.M)
_LINK = re.compile(r"See it: (\S+)")


def parse_proof(mode: str, out: str) -> dict:
    """Read the quickstart output of `mode` and return `{run_urls, link, application?}`; StepFailed when the proof of that mode is
    not all there: proxy = the plain governed line; embedded = the line that says `runtime: embedded`; hybrid = both lines and the
    line that says they belong to one application. A one-time sign-in link is always required."""
    link = _LINK.search(out)
    if not link or "/auth/signin-link" not in link.group(1):
        raise StepFailed("quickstart printed no one-time sign-in link")
    proxy, emb, hyb = _PROXY_LINE.search(out), _EMBEDDED_LINE.search(out), _HYBRID_LINE.search(out)
    got: dict = {"link": link.group(1), "run_urls": []}
    if mode in ("proxy", "hybrid"):
        if not proxy:
            raise StepFailed("no 'governed: yes  mode: observe  run: <url>' line in the output: " + out[-300:])
        got["run_urls"].append(proxy.group(1))
    if mode in ("embedded", "hybrid"):
        if not emb:
            raise StepFailed("no 'governed: yes  mode: observe  runtime: embedded  run: <url>' line (the run must say runtime: embedded): " + out[-300:])
        got["run_urls"].append(emb.group(1))
    if mode == "hybrid":
        if not hyb:
            raise StepFailed("no 'hybrid: yes  application: <id>' line: the two runs are not shown to belong to one application")
        got["application"] = hyb.group(1)
    return got


def assert_no_proxy(state_file: Path, proxy_port: int) -> None:
    """Embedded mode starts no proxy process: the stack's state records none and nothing listens on the proxy port."""
    try:
        st = json.loads(Path(state_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    if st.get("proxy"):
        raise StepFailed("the stack recorded a proxy process in embedded mode")
    import socket
    with socket.socket() as s:
        s.settimeout(1.0)
        if s.connect_ex(("127.0.0.1", proxy_port)) == 0:
            raise StepFailed(f"something is listening on the proxy port {proxy_port} in embedded mode")


def run_steps(steps: list, budgets: dict = BUDGETS, total_budget: float = TOTAL_BUDGET, clock: Callable[[], float] = time.monotonic) -> list:
    """Run `[(name, fn)]` in order; one row per step, then a `total` row. A step that raises is not ok and the rest are skipped."""
    rows, failed = [], False
    for entry in steps:
        name, fn = entry[0], entry[1]
        excluded = entry[2] if len(entry) > 2 else (lambda: 0.0)  # seconds the step spent on something its budget does not cover
        budget = budgets[name]
        if failed:
            rows.append({"step": name, "seconds": 0.0, "budget": budget, "ok": False, "detail": "skipped: an earlier step failed"})
            continue
        t0 = clock()
        detail = ""
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - recorded, then the run stops
            failed, detail = True, f"{type(e).__name__}: {e}"[:300]
        seconds = round(max(0.0, clock() - t0 - float(excluded() or 0.0)), 2)
        ok = not detail and seconds <= budget
        if not detail and not ok:
            detail = f"over budget by {round(seconds - budget, 2)} s"
        extra = {"app_sdk_install_seconds": round(float(excluded()), 2)} if len(entry) > 2 and excluded() else {}
        rows.append({"step": name, "seconds": seconds, "budget": budget, "ok": ok, **extra, **({"detail": detail} if detail else {})})
    spent = round(sum(r["seconds"] for r in rows), 2)
    rows.append({"step": "total", "seconds": spent, "budget": total_budget, "ok": spent <= total_budget and all(r["ok"] for r in rows)})
    return rows


# ---------------------------------------------------------------- the real proxy-mode steps

class ModeRun:
    """The five steps of one mode against a wheel, in a clean virtualenv under `work`. Nothing here touches the real HOME or any
    live port. Proxy and hybrid get a stub `~/.claude`; embedded and hybrid get a stub Python project (`app.py`, no `.env`)."""

    def __init__(self, wheel_dir: Path, work: Path, python: str = sys.executable, log: Callable = print, mode: str = "proxy"):
        self.wheel_dir, self.work, self.python, self.log, self.mode = wheel_dir, work, python, log, mode
        self.venv = work / "venv"
        self.home = work / "home"
        self.project = work / "project"
        self.up_home = work / "up"
        self.ports = {"dashboard": _free_port(), "proxy": _free_port(), "provider": _free_port()}
        self.provider: Optional[subprocess.Popen] = None
        self.facts: dict = {}

    # -- plumbing
    def exe(self, name: str) -> str:
        d = self.venv / ("Scripts" if os.name == "nt" else "bin")
        return str(d / (name + (".exe" if os.name == "nt" else "")))

    def env(self) -> dict:
        e = {k: v for k, v in os.environ.items() if not k.startswith("CC_") and k not in ("PYTHONPATH", "PYTHONHOME")}
        e.update(HOME=str(self.home), USERPROFILE=str(self.home), PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        e.pop("ANTHROPIC_API_KEY", None)
        e.pop("OPENAI_API_KEY", None)
        return e

    def run(self, argv: list, timeout: float, ok_codes: tuple = (0,)) -> str:
        p = subprocess.run(argv, env=self.env(), cwd=str(self.work), capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace")
        if p.returncode not in ok_codes:
            raise StepFailed(f"{Path(argv[0]).name} {' '.join(map(str, argv[1:3]))} exited {p.returncode}: {p.stdout[-300:]} | {p.stderr[-200:]}")
        return p.stdout

    def stack_args(self) -> list:
        return ["--home", str(self.up_home), "--dashboard-port", str(self.ports["dashboard"]), "--proxy-port", str(self.ports["proxy"]),
                "--upstream", f"http://127.0.0.1:{self.ports['provider']}"]

    # -- the steps
    def install(self) -> None:
        self.work.mkdir(parents=True, exist_ok=True)
        self.home.mkdir(parents=True, exist_ok=True)
        if self.mode in ("proxy", "hybrid"):
            (self.home / ".claude").mkdir(parents=True, exist_ok=True)
            (self.home / ".claude" / "settings.json").write_text('{"theme": "dark"}\n', encoding="utf-8")  # the stub client config
        self.project.mkdir(exist_ok=True)
        if self.mode in ("embedded", "hybrid"):
            (self.project / "app.py").write_text("print('stub application')\n", encoding="utf-8")  # the stub project
        self.run([self.python, "-m", "venv", str(self.venv)], 600)
        vpy = self.exe("python")
        # The embedded fixture is a project that already uses a provider SDK (design 11.4); `agentqila[local]` ships none.
        # That SDK is the app's own dependency, installed BEFORE the measured part and reported separately as
        # `app_sdk_install_seconds` (never hidden); the install budget covers `pip install agentqila[local]` only.
        if self.mode in ("embedded", "hybrid"):
            t_sdk = time.monotonic()
            self.run([vpy, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--only-binary", ":all:", "openai"],
                     BUDGETS["install"] * 3)
            self.facts["app_sdk_install_seconds"] = round(time.monotonic() - t_sdk, 2)
        self.run([vpy, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--only-binary", ":all:",
                  "--find-links", str(self.wheel_dir), "agentqila[local]"], BUDGETS["install"] * 3)
        out = self.run([self.exe("aq"), "--version"], 60)
        self.facts["version"] = out.strip()[:80]

    def start(self) -> None:
        code = ("from context_compiler.scratch_stack import ScriptedProvider;import time;"
                f"p=ScriptedProvider({self.ports['provider']}).start();print(p.url,flush=True);time.sleep(3600)")
        self.provider = subprocess.Popen([self.exe("python"), "-c", code], env=self.env(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.provider.stdout.readline()  # the provider announced its URL: it is listening
        self.run([self.exe("aq"), "up", "--mode", self.mode, *self.stack_args()], BUDGETS["start"] * 3)
        if self.mode == "embedded":
            assert_no_proxy(self.up_home / "stack.json", self.ports["proxy"])

    def wire(self) -> None:
        d, p = f"http://127.0.0.1:{self.ports['dashboard']}", f"http://127.0.0.1:{self.ports['proxy']}"
        init = [self.exe("aq"), "init", f"--{self.mode}", "--yes", "--project-dir", str(self.project), "--dashboard", d, "--proxy-url", p,
                "--workspace", "ws_default", "--up-home", str(self.up_home)]
        if self.mode != "embedded":
            init += ["--claude-settings", str(self.home / ".claude" / "settings.json")]
        self.run(init, MODE_BUDGETS[self.mode]["wire"])
        self.run([self.exe("aq"), "doctor", "--wiring", "--wiring-mode", self.mode, "--project-dir", str(self.project), "--proxy-url", p,
                  "--dashboard-url", d], 90, ok_codes=(0, 1))

    def proof(self) -> None:
        out = self.run([self.exe("aq"), "quickstart", "--mode", self.mode, "--yes", "--no-browser", "--project-dir", str(self.project),
                        *self.stack_args()], MODE_BUDGETS[self.mode]["proof"])
        self.facts.update(parse_proof(self.mode, out))
        if self.mode == "embedded":
            assert_no_proxy(self.up_home / "stack.json", self.ports["proxy"])  # the proof itself started none either

    def dashboard(self) -> None:
        run_ids = [u.rsplit("/", 1)[1] for u in self.facts["run_urls"]]
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        try:
            with opener.open(self.facts["link"], timeout=30) as r:  # the link signs in (303 to the run page, followed)
                if r.status != 200:
                    raise StepFailed(f"the sign-in link answered {r.status}")
            base = self.facts["link"].split("/auth/", 1)[0]
            with opener.open(f"{base}/api/runs?limit=50", timeout=30) as r:
                ids = [x.get("run_id") for x in json.loads(r.read().decode("utf-8")).get("runs", [])]
        except urllib.error.URLError as e:
            raise StepFailed(f"the dashboard did not answer ({type(e).__name__})") from None
        missing = [r for r in run_ids if r not in ids]
        if missing:
            raise StepFailed(f"{len(missing)} of {len(run_ids)} proven run(s) are not on the dashboard's Runs list")
        try:  # a second use of the link must fail
            urllib.request.build_opener().open(self.facts["link"], timeout=30)
            raise StepFailed("the one-time link worked twice")
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise StepFailed(f"the used link answered {e.code}, not 401") from None

    def steps(self) -> list:
        return [(n, getattr(self, n), (lambda: self.facts.get("app_sdk_install_seconds", 0.0)) if n == "install" else (lambda: 0.0))
                for n in STEP_ORDER]

    def cleanup(self) -> None:
        try:
            self.run([self.exe("aq"), "down", "--home", str(self.up_home)], 120)
        except Exception:  # noqa: BLE001
            pass
        if self.provider is not None:
            self.provider.terminate()


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main(argv: Optional[list] = None, steps_factory: Optional[Callable] = None, clock: Callable[[], float] = time.monotonic, out: Callable = print) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--mode", choices=MODES, required=True)
    ap.add_argument("--wheel-dir", default="dist/wheels", help="the directory with the wheel to install")
    ap.add_argument("--out", default="acceptance-times.json")
    ap.add_argument("--work-dir", default=None, help="scratch directory (default: a new temporary one)")
    args = ap.parse_args(argv)
    runner = None
    if steps_factory is not None:
        steps = steps_factory()
    else:
        work = Path(args.work_dir) if args.work_dir else Path(tempfile.mkdtemp(prefix="aq-ten-minute-"))
        runner = ModeRun(Path(args.wheel_dir).resolve(), work.resolve(), mode=args.mode)
        steps = runner.steps()
    try:
        rows = run_steps(steps, budgets=MODE_BUDGETS[args.mode], clock=clock)
    finally:
        if runner is not None:
            runner.cleanup()
    Path(args.out).write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    for r in rows:
        out(f"{'ok  ' if r['ok'] else 'FAIL'} {r['step']:<10} {r['seconds']:>7.1f} s / {r['budget']} s" + (f"   {r['detail']}" if r.get("detail") else ""))
    return 0 if all(r["ok"] for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
