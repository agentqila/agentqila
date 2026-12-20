"""See how AgentQila plugs into agent frameworks: one command, a throwaway stack, a scripted provider, no spend.

    python demo/integrate/run_demo.py [--venvs DIR] [--dsn ADMIN_DSN] [--only KEY,KEY] [--keep-stack]

For each framework it prints the framework and version, the exact lines you add or the commands you run, runs a tiny
real program written with that framework, and then proves governance from the dashboard API:

  * the run is recorded under the application `aq adopt apply` created (and, embedded, tagged `framework:<id>`);
  * a call that a guard rule blocks is refused before it reaches the provider (the provider's own log is checked);
  * `aq adopt verify` and `aq doctor --wiring` agree;
  * `aq adopt undo` restores every file it wrote, byte for byte.

Everything is scratch: a stub HOME (Claude Code / Codex settings go there, never to your real ~/.claude or ~/.codex),
an `aq up` stack on non-default ports (dashboard 18741, proxy 18760; it refuses the default 8741 / 8760), and a scripted
provider on 18797 standing in for api.openai.com / api.anthropic.com. Nothing is sent to a real model.

Which Python runs which framework: `--python KEY=EXE` per framework, or `--venvs DIR` holding one virtualenv per
framework (`DIR/v-sdk`, `v-lc`, `v-crew`, `v-oa`, `v-pai`, `v-ca`; see VENV below), else the Python running this
script. A framework that is not installed in its interpreter is reported as skipped, never fatal. AgentQila itself must
be importable there (`pip install agentqila`, or PYTHONPATH pointing at a source checkout's `python/`).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
APPS = HERE / "apps"
BLOCK_RULE_ID = "demo_integrate_block"
STEP_TIMEOUT = 170  # seconds, per command

# key, title, adopter id, mode, venv key, distribution (for the version), app file (None: a CLI), model, blocked model
FRAMEWORKS = [
    ("anthropic", "Anthropic SDK", "anthropic-sdk", "proxy", "sdk", "anthropic", "anthropic_sdk.py",
     "claude-sonnet-4-5", "claude-blockme"),
    ("openai", "OpenAI SDK", "openai-sdk", "embedded", "sdk", "openai", "openai_sdk.py", "gpt-4o-mini", "gpt-blockme"),
    ("langchain", "LangChain", "langchain", "embedded", "lc", "langchain", "langchain_app.py", "gpt-4o-mini", "gpt-blockme"),
    ("crewai", "CrewAI", "crewai", "embedded", "crew", "crewai", "crewai_app.py", "gpt-4o-mini", "gpt-blockme"),
    ("openai-agents", "OpenAI Agents SDK", "openai-agents", "embedded", "oa", "openai-agents", "openai_agents_app.py",
     "gpt-4o-mini", "gpt-blockme"),
    ("pydantic-ai", "Pydantic AI", "pydantic-ai", "embedded", "pai", "pydantic-ai-slim", "pydantic_ai_app.py",
     "gpt-4o-mini", "gpt-blockme"),
    ("claude-agent", "Claude Agent SDK (plain query())", "claude-agent", "embedded", "ca", "claude-agent-sdk",
     "claude_agent_app.py", "claude-sonnet-4-5", "claude-blockme"),
    ("claude-code", "Claude Code (CLI)", "claude-code", "proxy", "sdk", None, None, "claude-sonnet-4-5", "claude-blockme"),
    ("codex", "Codex CLI", "codex", "proxy", "sdk", None, None, "gpt-4o-mini", "gpt-blockme"),
    ("any-http", "Any other framework (bare HTTP POST)", "openai-sdk", "proxy", "sdk", "httpx", "any_http.py",
     "gpt-4o-mini", "gpt-blockme"),
]
VENV = {"sdk": "v-sdk", "lc": "v-lc", "crew": "v-crew", "oa": "v-oa", "pai": "v-pai", "ca": "v-ca"}
IMPORT = {"anthropic": "anthropic", "openai": "openai", "langchain": "langchain_openai", "crewai": "crewai",
          "openai-agents": "agents", "pydantic-ai": "pydantic_ai", "claude-agent": "claude_agent_sdk", "any-http": "httpx"}

_SECRET = re.compile(r"\b(cc[a-z]{0,4}_[A-Za-z0-9_\-]{12,}|sk-[A-Za-z0-9_\-]{16,})")


class Ctx:
    """Run-wide settings and the scrubbing of everything printed."""

    def __init__(self, a: argparse.Namespace):
        self.a = a
        self.work = Path(a.work).resolve() if a.work else Path(tempfile.mkdtemp(prefix="aq-integrate-"))
        self.home = self.work / "home"
        self.up = self.work / "up"
        self.provider_log = self.work / "provider.jsonl"
        self.dash = f"http://127.0.0.1:{a.dashboard_port}"
        self.proxy = f"http://127.0.0.1:{a.proxy_port}"
        self.provider = f"http://127.0.0.1:{a.provider_port}"
        self.run_tag = time.strftime("%H%M%S")
        self.pythons = dict(p.split("=", 1) for p in a.python)
        self.secrets: list = []

    def py(self, venv_key: str) -> str:
        if venv_key in self.pythons:
            return self.pythons[venv_key]
        if self.a.venvs:
            sub = "Scripts/python.exe" if os.name == "nt" else "bin/python"
            exe = Path(self.a.venvs) / VENV[venv_key] / sub
            if exe.exists():
                return str(exe)
        return sys.executable

    def scrub(self, text: str) -> str:
        for s in self.secrets:
            if s:
                text = text.replace(s, "<secret>")
        text = _SECRET.sub(lambda m: m.group(0)[:5] + "...<masked>", text)
        for path, label in ((str(self.work), "<work>"), (str(Path.home()), "~"), (str(HERE.parent.parent), "<repo>")):
            for variant in {path, path.replace("\\", "/"), path.replace("\\", "\\\\")}:
                text = text.replace(variant, label)
        return text

    def env(self, extra: dict | None = None, provider: bool = False) -> dict:
        """The environment every command gets: stub HOME, the scratch stack, no live credentials. `provider=True` adds
        what an embedded app would have anyway: the provider's URL (here the scripted one) and a key for it."""
        e = {k: v for k, v in os.environ.items() if not (k.startswith(("CC_", "ANTHROPIC_", "OPENAI_", "CODEX_", "CLAUDE_")))}
        h = str(self.home)
        e.update(HOME=h, USERPROFILE=h, APPDATA=str(self.home / "AppData" / "Roaming"),
                 LOCALAPPDATA=str(self.home / "AppData" / "Local"), CC_UP_HOME=str(self.up),
                 CLAUDE_CONFIG_DIR=str(self.home / ".claude"), CODEX_HOME=str(self.home / ".codex"),
                 PYTHONIOENCODING="utf-8", PYTHONUTF8="1", NO_COLOR="1",
                 CREWAI_DISABLE_TELEMETRY="true", OTEL_SDK_DISABLED="true", DO_NOT_TRACK="1",
                 DISABLE_TELEMETRY="1", DISABLE_AUTOUPDATER="1", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
        if self.a.codex:
            e["PATH"] = str(Path(self.a.codex).parent) + os.pathsep + e.get("PATH", "")
        if provider:
            e.update(OPENAI_BASE_URL=self.provider + "/v1", ANTHROPIC_BASE_URL=self.provider,
                     OPENAI_API_KEY="scripted-openai-key", ANTHROPIC_API_KEY="scripted-anthropic-key")
        e.update(extra or {})
        return e


def say(ctx: Ctx, text: str = "") -> None:
    print(ctx.scrub(text), flush=True)


def run(ctx: Ctx, cmd: list, cwd: Path, env: dict, timeout: int = STEP_TIMEOUT) -> tuple:
    """(exit code, combined output); a timeout is exit 124, never an exception."""
    try:
        p = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
        out = (p.stdout or "") + (p.stderr or "")
        return p.returncode, "\n".join(l for l in out.splitlines() if "built with the debug profile" not in l)
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout} s"
    except OSError as e:
        return 127, f"could not start: {e}"


def aq(ctx: Ctx, py: str, args: list, cwd: Path, timeout: int = STEP_TIMEOUT) -> tuple:
    return run(ctx, [py, "-m", "context_compiler.cli", *args], cwd, ctx.env(), timeout)


def port_free(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def wait_port(port: int, seconds: float) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        with socket.socket() as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.2)
    return False


def provider_models(ctx: Ctx) -> list:
    try:
        return [json.loads(l).get("model") for l in ctx.provider_log.read_text(encoding="utf-8").splitlines() if l.strip()]
    except OSError:
        return []


def snapshot(paths: list) -> dict:
    out = {}
    for p in paths:
        if p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file() and ".cc" not in f.relative_to(p).parts and f.name != "app.py":
                    out[str(f)] = hashlib.sha256(f.read_bytes()).hexdigest()
        else:
            out[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "<absent>"
    return out


# ------------------------------------------------------------------------------------------------ dashboard API

class Dash:
    def __init__(self, ctx: Ctx):
        from context_compiler import wiring
        self.c = wiring.DashboardClient(ctx.dash)
        pw = (ctx.up / "admin-password.txt").read_text(encoding="utf-8").strip()
        ctx.secrets.append(pw)
        self.c.login("admin", pw)
        self.ws = "ws_default"

    def call(self, method: str, path: str, body=None):
        return self.c._call(method, path, body, workspace=self.ws)

    def block_rule(self) -> None:
        rule = {"id": BLOCK_RULE_ID, "name": "demo: block any model named *blockme*", "on": "before_request",
                "scope": "request", "when": {"all": [{"metric": "request.model", "op": "matches", "value": "blockme"}]},
                "then": [{"action": "block"}]}
        try:
            self.call("DELETE", f"/api/rules/{BLOCK_RULE_ID}")
        except Exception:  # noqa: BLE001 - absent on a fresh stack
            pass
        self.call("POST", "/api/rules", rule)

    def app_runs(self, name: str) -> tuple:
        apps = self.call("GET", f"/api/w/{self.ws}/applications").get("applications", [])
        app = next((a for a in apps if a.get("name") == name), None)
        if not app:
            return None, []
        ids = [r["run_id"] for r in self.call("GET", f"/api/w/{self.ws}/applications/{app['application_id']}/runs").get("runs", [])]
        rows = {r["run_id"]: r for r in self.call("GET", "/api/runs?limit=1000").get("runs", [])}
        return app, [rows.get(i, {"run_id": i}) for i in ids]


def run_tags(ctx: Ctx, run_ids: list) -> dict:
    """The runs' tags. The dashboard API does not serve cc_runs.tags yet, so this reads the scratch database (only when
    --dsn was given); {} otherwise."""
    if not ctx.a.dsn or not run_ids:
        return {}
    try:
        import psycopg
        dsn = ctx.a.dsn.rsplit("/", 1)[0] + "/" + ctx.a.db_name
        with psycopg.connect(dsn, connect_timeout=5) as c:
            rows = c.execute("SELECT run_id::text, tags FROM cc_runs WHERE run_id::text = ANY(%s)", (run_ids,)).fetchall()
        return {r[0]: list(r[1] or []) for r in rows}
    except Exception:  # noqa: BLE001 - optional evidence only
        return {}


# ------------------------------------------------------------------------------------------------ one framework

def version_of(ctx: Ctx, py: str, dist: str | None, key: str) -> str:
    if key == "claude-code":
        code, out = run(ctx, [ctx.a.claude, "--version"], ctx.work, ctx.env(), 60) if ctx.a.claude else (1, "")
        return out.strip().splitlines()[0] if code == 0 and out.strip() else ""
    if key == "codex":
        code, out = run(ctx, [ctx.a.codex, "--version"], ctx.work, ctx.env(), 60) if ctx.a.codex else (1, "")
        lines = [l for l in out.splitlines() if l.lower().startswith("codex")]
        return lines[0].strip() if code == 0 and lines else ""
    code, out = run(ctx, [py, "-c", f"import importlib.metadata as m, {IMPORT[key]}; print(m.version({dist!r}))"],
                    ctx.work, ctx.env(), 120)
    return out.strip().splitlines()[-1] if code == 0 and out.strip() else ""


def plan_lines(out: str) -> tuple:
    """(the code line the plan asks you to add or None, the diff lines, the notes)."""
    lines = out.splitlines()
    code = None
    for i, l in enumerate(lines):
        if l.startswith("# add this line") and i + 1 < len(lines):
            code = lines[i + 1].strip()
    diff = [l for l in lines if l.startswith("+") and not l.startswith("+++")]
    notes = [l[len("# note: "):] for l in lines if l.startswith("# note: ")]
    return code, diff, notes


def one(ctx: Ctx, dash: Dash, spec: tuple) -> dict:
    key, title, adopter, mode, venv, dist, app_file, model, block_model = spec
    t0 = time.time()
    res = {"key": key, "title": title, "lines": "-", "commands": "", "governed": "no", "why": "", "version": ""}
    py = ctx.py(venv)
    say(ctx, "\n" + "=" * 100)
    is_cli = app_file is None
    if is_cli and not (ctx.a.claude if key == "claude-code" else ctx.a.codex):
        res["why"] = "skipped: the CLI is not installed (pass --claude / --codex)"
        say(ctx, f"{title}: {res['why']}")
        res["seconds"] = round(time.time() - t0)
        return res
    res["version"] = version_of(ctx, py, dist, key)
    if not res["version"]:
        res["why"] = f"skipped: not installed in {Path(py).parent.parent.name if ctx.a.venvs else 'this Python'}"
        say(ctx, f"{title}: {res['why']}")
        res["seconds"] = round(time.time() - t0)
        return res
    say(ctx, f"{title}   ({res['version']})   adopter `{adopter}`, {mode} mode")
    say(ctx, "=" * 100)

    proj = ctx.work / "projects" / key
    proj.mkdir(parents=True, exist_ok=True)
    application = f"demo-{key}-{ctx.run_tag}"
    settings = ctx.home / ".claude" / "settings.json"
    codex_cfg = ctx.home / ".codex" / "config.toml"
    files = ["--claude-settings", str(settings), "--codex-config", str(codex_cfg)]
    template = (APPS / app_file).read_text(encoding="utf-8") if app_file else ""

    # 1. what you add / run
    code, out = aq(ctx, py, ["adopt", "plan", adopter, "--mode", mode, *files], proj)
    if code != 0:
        res["why"] = "plan refused: " + out.strip().splitlines()[-1][:160]
        say(ctx, out)
        res["seconds"] = round(time.time() - t0)
        return res
    code_line, diff, notes = plan_lines(out)
    cmds = [f"aq adopt apply {adopter}" + (" --mode proxy" if mode == "proxy" and adopter.endswith("-sdk") else "")]
    say(ctx, "What you run:")
    say(ctx, f"    {cmds[0]}            # shows this diff, asks, then writes it (undo: aq adopt undo {adopter})")
    for l in diff:
        say(ctx, "      " + l)
    added = []
    if code_line:
        added.append(code_line)
    added += [l.strip() for l in template.splitlines() if "[AgentQila]" in l]
    if is_cli:
        say(ctx, "What you add to your code: nothing (the CLI reads the settings file above).")
    else:
        say(ctx, f"What you add to your code ({len(added)} line{'s' if len(added) != 1 else ''}):")
        for l in added:
            say(ctx, "    " + l)
    for n in notes:
        say(ctx, "  note: " + n[:300] + ("..." if len(n) > 300 else ""))
    res["lines"] = 0 if is_cli else len(added)
    res["commands"] = cmds[0]

    # the user's files before AgentQila touches anything (Claude Code / Codex: a settings file with your own content)
    if key == "claude-code":
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_bytes(b'{\n  "theme": "dark"\n}\n')
    if key == "codex":
        codex_cfg.parent.mkdir(parents=True, exist_ok=True)
        codex_cfg.write_bytes(b'# my settings\nmodel = "gpt-4o-mini"\n')
    watched = [proj] + ([settings] if key == "claude-code" else []) + ([codex_cfg] if key == "codex" else [])
    before = snapshot(watched)

    # 2. apply
    code, out = aq(ctx, py, ["adopt", "apply", adopter, "--mode", mode, "--yes", "--up-home", str(ctx.up),
                             "--application", application, *files], proj)
    if code != 0:
        res["why"] = "apply failed: " + (out.strip().splitlines() or ["?"])[-1][:160]
        say(ctx, out)
        res["seconds"] = round(time.time() - t0)
        return res
    say(ctx, "\n$ " + cmds[0] + " --yes")
    say(ctx, "    " + next((l for l in out.splitlines() if l.endswith("undo with: aq adopt undo " + adopter) or ": done" in l), "done"))
    env_file = proj / ".env"
    if env_file.is_file():
        for l in env_file.read_text(encoding="utf-8").splitlines():
            k, _, v = l.partition("=")
            if k in ("CC_PROXY_TOKEN", "CC_CLIENT_SECRET", "CC_CLIENT_ID"):
                ctx.secrets.append(v.strip())
    for f in (settings, codex_cfg):
        if f.is_file():
            for m in re.findall(r'X-CC-Token"?\s*[:=]\s*"?\s*([A-Za-z0-9_\-]{12,})', f.read_text(encoding="utf-8")):
                ctx.secrets.append(m)
    if not is_cli:
        program = template.replace("# AGENTQILA_LINE", code_line or "# (proxy mode: no import line)")
        (proj / "app.py").write_text(program, encoding="utf-8", newline="\n")

    # 3. verify and doctor
    _, vout = aq(ctx, py, ["adopt", "verify", adopter, *files], proj)
    dcode, dout = aq(ctx, py, ["doctor", "--wiring", "--wiring-mode", mode], proj)
    verify_ok = f"{adopter}: routed" in vout
    verdict = next((l.split(":", 1)[1].strip() for l in dout.splitlines() if l.startswith("verdict:")), f"exit {dcode}")
    adopter_line = next((l for l in dout.splitlines() if f"adopter:{adopter}" in l), "")
    say(ctx, f"\n$ aq adopt verify          -> {vout.strip().splitlines()[-1] if vout.strip() else '?'}")
    say(ctx, f"$ aq doctor --wiring       -> {adopter_line.split()[0] if adopter_line else '?'} adopter:{adopter}, verdict {verdict}")
    agree = verify_ok and adopter_line.startswith("OK")

    # 4. the program: one normal call, one call the guard rule blocks
    prompt = f"hello from the {key} demo {ctx.run_tag}"
    if key == "claude-code":
        argv = lambda m, p: [ctx.a.claude, "-p", p, "--model", m]  # noqa: E731
        penv = ctx.env({"ANTHROPIC_AUTH_TOKEN": "signed-in-user-placeholder"})
    elif key == "codex":
        argv = lambda m, p: [ctx.a.codex, "exec", "--skip-git-repo-check", "-m", m, p]  # noqa: E731
        penv = ctx.env()
    else:
        argv = lambda m, p: [py, "app.py", m, p]  # noqa: E731
        penv = ctx.env(provider=(mode != "proxy"))
    shown = "app.py" if not is_cli else Path(argv("M", "P")[0]).stem
    seen_before = len(provider_models(ctx))
    c1, o1 = run(ctx, argv(model, prompt), proj, penv)
    reached = provider_models(ctx)[seen_before:]
    reply = next((l.strip() for l in o1.splitlines() if "pong" in l), (o1.strip().splitlines() or [""])[-1])[:120]
    ok_call = c1 == 0 and model in " ".join(str(m) for m in reached)
    say(ctx, f"\n$ {shown} (model {model})      -> exit {c1}: {reply}")
    say(ctx, f"    the provider received {len(reached)} request(s) for {sorted(set(map(str, reached)))}")
    if not ok_call:
        say(ctx, "    output: " + " | ".join(o1.strip().splitlines()[-6:])[:600])
    seen_before = len(provider_models(ctx))
    c2, o2 = run(ctx, argv(block_model, prompt + " (blocked)"), proj, penv)
    leaked = [m for m in provider_models(ctx)[seen_before:] if m and "blockme" in str(m)]
    refusal = next((l.strip() for l in o2.splitlines() if re.search(r"guard|refus|\b400\b", l, re.I)), "")
    blocked = (c2 != 0 or bool(refusal)) and not leaked
    say(ctx, f"$ {shown} (model {block_model})  -> exit {c2}: {refusal[:160] or (o2.strip().splitlines() or [''])[-1][:160]}")
    say(ctx, f"    the provider received {len(leaked)} request(s) for {block_model}: "
             + ("refused before the provider" if blocked else "NOT blocked"))

    # 5. the dashboard: the runs under the application
    app, runs = None, []
    for _ in range(20):  # uploads are asynchronous; give them a few seconds
        app, runs = dash.app_runs(application)
        if runs and (not blocked or any(r.get("blocked") or r.get("guard_blocks") for r in runs)):
            break
        time.sleep(1)
    tags = run_tags(ctx, [r["run_id"] for r in runs])
    say(ctx, f"\nDashboard API: application {application!r} "
             + (f"({app['application_id']}, client profile {app.get('client_profile')}) has {len(runs)} run(s):" if app else "not found"))
    for r in runs:
        t = tags.get(r["run_id"])
        say(ctx, f"    run {r['run_id'][:8]}  path={r.get('path')}  client={r.get('client')}  model={r.get('model')}  "
                 f"requests={r.get('requests')}  blocked={r.get('blocked')}" + (f"  tags={t}" if t is not None else ""))
    recorded = bool(runs)
    framework_tag = any(f"framework:{adopter}" in (tags.get(r["run_id"]) or []) for r in runs)
    if mode == "embedded" and tags and not adopter.endswith("-sdk"):
        say(ctx, f"    framework tag framework:{adopter}: {'yes' if framework_tag else 'no'}")

    # 6. undo, byte for byte
    ucode, uout = aq(ctx, py, ["adopt", "undo", adopter, *files], proj)
    if not is_cli:
        (proj / "app.py").unlink(missing_ok=True)  # your own edit, removed by you
    after = snapshot(watched)
    identical = before == after
    say(ctx, f"\n$ aq adopt undo {adopter}     -> exit {ucode}; files byte-identical to before: {'yes' if identical else 'NO'}")
    if not identical:
        for k in sorted(set(before) | set(after)):
            if before.get(k) != after.get(k):
                say(ctx, f"    differs: {k}")

    checks = {"call through": ok_call, "run recorded": recorded, "guard block": blocked,
              "verify == doctor": agree, "undo identical": identical}
    res["governed"] = "yes" if all(checks.values()) else "no"
    res["why"] = ", ".join(k for k, v in checks.items() if not v)
    res["checks"] = checks
    res["seconds"] = round(time.time() - t0)
    say(ctx, "\nResult: " + ("GOVERNED (every check passed)" if res["governed"] == "yes" else "NOT PROVEN: failed " + res["why"]))
    return res


# ------------------------------------------------------------------------------------------------ main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--venvs", help="a folder with one virtualenv per framework (v-sdk, v-lc, v-crew, v-oa, v-pai, v-ca)")
    ap.add_argument("--python", action="append", default=[], metavar="KEY=EXE",
                    help="the interpreter for one venv key (sdk, lc, crew, oa, pai, ca); repeatable")
    ap.add_argument("--claude", default=shutil.which("claude"), help="Claude Code executable (default: on PATH)")
    ap.add_argument("--codex", default=shutil.which("codex"), help="Codex CLI executable (default: on PATH)")
    ap.add_argument("--dsn", default="", help="admin DSN of a scratch Postgres for `aq up` (default: aq up decides)")
    ap.add_argument("--db-name", default="aq_demo_integrate")
    ap.add_argument("--dashboard-port", type=int, default=18741)
    ap.add_argument("--proxy-port", type=int, default=18760)
    ap.add_argument("--provider-port", type=int, default=18797)
    ap.add_argument("--work", help="scratch folder (default: a new temporary folder)")
    ap.add_argument("--only", default="", help="comma-separated keys: " + ",".join(f[0] for f in FRAMEWORKS))
    ap.add_argument("--keep-stack", action="store_true", help="leave the scratch stack running at the end")
    a = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if a.dashboard_port in (8741, 8760) or a.proxy_port in (8741, 8760):
        sys.exit("refusing the default ports 8741 / 8760: this demo never touches a real stack")
    ctx = Ctx(a)
    ctx.home.mkdir(parents=True, exist_ok=True)
    for d in ("AppData/Roaming", "AppData/Local"):
        (ctx.home / d).mkdir(parents=True, exist_ok=True)
    t_start = time.time()
    say(ctx, "AgentQila: integrate with any agent framework (scripted provider: no real model call, no spend)")
    say(ctx, f"scratch folder <work>, stub HOME <work>/home, dashboard {ctx.dash}, proxy {ctx.proxy}, provider {ctx.provider}")

    for port in (a.dashboard_port, a.proxy_port, a.provider_port):
        if not port_free(port):
            sys.exit(f"port {port} is busy: pass another --*-port")
    prov = subprocess.Popen([sys.executable, str(HERE / "scripted_provider.py"), str(a.provider_port), str(ctx.provider_log)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    results = []
    try:
        if not wait_port(a.provider_port, 15):
            sys.exit("the scripted provider did not start")
        up = ["up", "--home", str(ctx.up), "--dashboard-port", str(a.dashboard_port), "--proxy-port", str(a.proxy_port),
              "--mode", "hybrid", "--upstream", ctx.provider, "--db-name", a.db_name]
        say(ctx, "\n$ aq " + " ".join(up) + (" --dsn <scratch admin DSN>" if a.dsn else ""))
        if a.dsn:
            up += ["--dsn", a.dsn]
        t = time.time()
        code, out = run(ctx, [sys.executable, "-m", "context_compiler.cli", *up], ctx.work,
                        ctx.env({"ANTHROPIC_API_KEY": "scripted-anthropic-key", "OPENAI_API_KEY": "scripted-openai-key"}),
                        timeout=300)
        if code != 0:
            say(ctx, out)
            sys.exit("aq up failed")
        say(ctx, f"    stack up in {round(time.time() - t)} s (the proxy forwards to the scripted provider)")
        dash = Dash(ctx)
        dash.block_rule()
        say(ctx, f"guard rule posted to {ctx.dash}/api/rules: block any request whose model matches 'blockme'")

        keys = [k for k in a.only.split(",") if k]
        for spec in FRAMEWORKS:
            if keys and spec[0] not in keys:
                continue
            try:
                results.append(one(ctx, dash, spec))
            except Exception as e:  # noqa: BLE001 - one framework's failure never stops the others
                results.append({"key": spec[0], "title": spec[1], "lines": "-", "commands": "", "governed": "no",
                                "why": f"demo error: {type(e).__name__}: {e}", "seconds": 0, "version": ""})
                say(ctx, f"{spec[1]}: demo error {type(e).__name__}: {e}")
    finally:
        if not a.keep_stack:
            run(ctx, [sys.executable, "-m", "context_compiler.cli", "down", "--home", str(ctx.up)], ctx.work, ctx.env(), 120)
        prov.terminate()

    say(ctx, "\n" + "=" * 100)
    say(ctx, "Summary")
    say(ctx, "=" * 100)
    hdr = f"| {'framework':38} | {'version':20} | {'lines added':11} | {'commands':44} | {'governed':8} | {'seconds':7} |"
    say(ctx, hdr)
    say(ctx, "|" + "|".join("-" * (len(c)) for c in hdr.split("|")[1:-1]) + "|")
    for r in results:
        gov = r["governed"] if r["governed"] == "yes" else ("skipped" if r["why"].startswith("skipped") else "no")
        say(ctx, f"| {r['title'][:38]:38} | {r.get('version', '')[:20]:20} | {str(r['lines']):11} | {r['commands'][:44]:44} | "
                 f"{gov:8} | {str(r.get('seconds', '')):7} |")
    for r in results:
        if r["governed"] != "yes":
            say(ctx, f"  {r['title']}: {r['why']}")
    say(ctx, f"\ntotal {round(time.time() - t_start)} s; checks per framework: call through, run recorded under the "
             "application, guard block before the provider, verify == doctor, undo byte-identical")
    return 0 if all(r["governed"] == "yes" or r["why"].startswith("skipped") for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
