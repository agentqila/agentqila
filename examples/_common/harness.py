"""The runner behind `python examples/run_demo.py <name> [--live]`.

It starts what a demo needs on a THROWAWAY stack, runs the demo, and prints figures that were read back, not computed:

- a scratch Postgres database (name starts `cc_test`) on a throwaway server: your `--dsn` / CC_DEMO_DSN (an admin DSN of a
  server you can write to) or a Docker container that this runner starts and removes;
- the REAL dashboard on a free loopback port, with a private HOME and data directory (never ~/.context-compiler, never
  port 8741 or 8760); for proxy demos the REAL proxy on a free loopback port;
- the scripted provider (`demo_provider.py`) unless `--live`. It is the only stand-in and every line says so.

For an embedded demo the same script runs twice: first with `CC_AUTOWIRE=off` (the application as it is without Context
Compiler: this measures what the provider receives), then wired (`import context_compiler.autowire` active). The provider
counts the bytes it was sent in both runs; the difference is real bytes that did not reach it. Then the runner reads the
dashboard rows the wired run wrote.

Nothing here touches the live install. CC_METRICS_DSN is removed from the environment of every process started.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

HERE = Path(__file__).resolve().parent
EXAMPLES = HERE.parent
REPO = EXAMPLES.parent

# the in-tree package wins over anything else when running from a checkout
_PY = REPO / "python"
if _PY.is_dir() and str(_PY) not in sys.path:
    sys.path.insert(0, str(_PY))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from context_compiler import demo_cli as dc  # noqa: E402
from context_compiler import scratch_stack as ss  # noqa: E402
from demo_provider import LABEL, DemoProvider  # noqa: E402

DEMO_KEYS = {"OPENAI_API_KEY": "sk-demo-not-a-key", "ANTHROPIC_API_KEY": "sk-ant-demo-not-a-key"}


def child_env(stack: Any, work: Path, provider: Optional[Any], live: bool, extra: Optional[dict] = None) -> dict:
    """The environment of a demo process: no inherited CC_* (above all not CC_METRICS_DSN), a private HOME, and the
    provider URLs the scripts read (DEMO_*), set only for a scripted run."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CC_")}
    env.pop("CC_METRICS_DSN", None)
    home = work / "home"
    home.mkdir(exist_ok=True)
    for sub in ("AppData/Local", "AppData/Roaming"):  # some frameworks (CrewAI) keep state under the user's app-data folders
        (home / sub).mkdir(parents=True, exist_ok=True)
    env.update(HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home / "AppData" / "Local"),
               APPDATA=str(home / "AppData" / "Roaming"), PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1",
               PYTHONPATH=os.pathsep.join(p for p in (str(_PY), os.environ.get("PYTHONPATH", "")) if p))
    for k in [k for k in env if k.startswith("DEMO_")]:
        env.pop(k)
    if not live and provider is not None:
        env.update(DEMO_PROVIDER_URL=provider.url, DEMO_OPENAI_BASE_URL=provider.url + "/v1", DEMO_ANTHROPIC_BASE_URL=provider.url)
        for k, v in DEMO_KEYS.items():  # placeholders: the scripted provider ignores them
            env[k] = v
    env.update(extra or {})
    return env


def run_script(python: str, script: Path, env: dict, out: Any, timeout: int = 600, args: Optional[list] = None) -> int:
    """Run a demo script, streaming its stdout; stderr is shown only when it fails (it may carry framework noise)."""
    p = subprocess.run([python, str(script), *(args or [])], env=env, cwd=str(script.parent), capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    for line in p.stdout.splitlines():
        out("    " + line)
    if p.returncode != 0:
        out(f"    [exit {p.returncode}] stderr tail:")
        for line in p.stderr.strip().splitlines()[-12:]:
            out("    | " + line)
    return p.returncode


def wait_for_rows(stack: Any, want_runs: int, want_requests: Optional[int] = None, timeout: float = 90.0) -> int:
    """Ingest is asynchronous: poll until the dashboard holds at least `want_runs` runs and (when known, from the
    provider's own call count) `want_requests` requests, or until the totals stop changing. Returns the request total."""
    end = time.time() + timeout
    total, last, stable = 0, -1, 0
    while time.time() < end:
        st, runs = stack.admin("GET", "/api/runs?limit=200")
        rows = runs.get("runs", []) if st == 200 and isinstance(runs, dict) else []
        total = sum(int(r.get("requests") or 0) for r in rows)
        if len(rows) >= want_runs and (want_requests is not None and total >= want_requests):
            break
        stable = stable + 1 if (total == last and len(rows) >= want_runs and want_requests is None) else 0
        if stable >= 3:
            break
        last = total
        time.sleep(2)
    return total


def print_figures(out: Any, *, live: bool, before: Optional[int], after: Optional[int], data: dict, url: str, signin: Path,
                  provider_calls: Optional[tuple] = None, extra: Optional[list] = None) -> None:
    out("")
    out("figures read back")
    out("-" * 78)
    if before is not None and after is not None:
        saved = before - after
        pct = f" ({round(100 * saved / before)}%)" if before else ""
        out(f"provider input tokens, same script, measured by the {LABEL} (its own estimate of the bytes it was sent):")
        out(f"  without AgentQila: {before}")
        out(f"  with AgentQila:    {after}   saved {saved}{pct}")
        if provider_calls:
            out(f"  provider calls: {provider_calls[0]} without, {provider_calls[1]} with")
    elif live:
        out("provider: REAL (your key). There is no 'without' run in live mode (it would pay twice); compare in the dashboard.")
    out("dashboard rows (read back from the dashboard API):")
    if not data["per_path"]:
        out("  no run rows were written")
    for path, m in sorted(data["per_path"].items()):
        out(f"  path={path:<9} runs={m['runs']} requests={m['requests']} input_tokens={m['input_tokens']} cost_usd={m['cost_usd']} "
            f"compression_tokens_saved={m['compression_tokens_saved']} warned={m['warned']} blocked={m['blocked']}")
    out("guard rule firings: " + (", ".join(f"{g['path']}:{'blocked' if g['blocked'] else 'warned'}" for g in data["guard"]) or "none recorded"))
    if data["agents"]:
        out("agent registry (source = how the agent reaches the control plane):")
        for a in data["agents"]:
            out(f"  {a['name']:<24} source={a['source']:<9} runs={a['runs']} requests={a['requests']} cost_usd={a['cost_usd']}")
    if data["pipeline_graph"]:
        out("pipeline graph: " + ", ".join(f"{n}: {(g or {}).get('nodes', 0)} nodes" for n, g in data["pipeline_graph"].items()))
    for line in extra or []:
        out(line)
    out("")
    out(f"dashboard: {url}   (sign-in: user and password in {signin}; the stack is removed when this runner exits)")


class Session:
    """A started scratch stack plus everything that must be torn down. Use as a context manager."""

    def __init__(self, dsn: Optional[str], live: bool, with_proxy: bool, label: str, out: Any, upstream: Optional[str] = None):
        self.dsn, self.live, self.with_proxy, self.label, self.out, self.upstream = dsn, live, with_proxy, label, out, upstream
        self.docker: Optional[Any] = None
        self.stack: Optional[Any] = None
        self.provider: Optional[DemoProvider] = None
        self.work = Path(tempfile.mkdtemp(prefix="cc-demo-"))

    def __enter__(self) -> "Session":
        os.environ.pop("CC_METRICS_DSN", None)
        try:
            self.provider = None if self.live else DemoProvider().start()
            dsn = self.dsn or os.environ.get("CC_DEMO_DSN")
            if not dsn:
                self.out("starting a throwaway Postgres container ...")
                self.docker = dc._Docker()
                dsn = self.docker.start()
            suffix = "" if self.live else f" ({LABEL.strip('[]')})"
            self.out("starting the scratch stack (real dashboard" + (", real proxy" if self.with_proxy else "") + ") ...")
            self.stack = ss.Stack.start(dsn, self.work, with_proxy=self.with_proxy, provider=self.provider,
                                        workspace_name=f"Demo workspace{suffix}",
                                        upstream=self.upstream if self.live else None)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc: Any) -> None:
        if self.stack is not None:
            self.stack.stop()
        elif self.provider is not None:
            self.provider.stop()
        if self.docker is not None:
            try:
                self.docker.stop()
            except OSError:
                pass

    @property
    def app_name(self) -> str:
        return f"demo-{self.label}" + ("" if self.live else f" ({LABEL.strip('[]')})")

    def application(self, mode: str, client_profile: Optional[str] = None) -> dict:
        c = self.stack.dashboard_client()
        app = c.ensure_application(self.stack.workspace, self.app_name, mode, client_profile=client_profile)
        return {"client": c, "app": app}

    def finish(self, application_id: str, out: Any) -> dict:
        time.sleep(2)
        dc._register_discovered(self.stack, application_id)
        return dc._readback(self.stack)

    def withhold_unregistered_tools(self, registered: list, application_id: str) -> None:
        """What an admin does in the dashboard: register the tools (Account > Tools), put them on the application's use
        list (Connect > Applications) and set the policy for every other tool to `withhold`. Through the dashboard's own
        admin API, nothing else."""
        import psycopg
        with psycopg.connect(self.stack.dsn) as conn:
            ns = conn.execute("SELECT n.namespace_id FROM cc_namespaces n JOIN cc_catalogs c ON c.catalog_id = n.catalog_id "
                              "WHERE c.name = 'Scratch demo' LIMIT 1").fetchone()[0]
        assets = []
        for name in registered:
            kind, _, bare = name.partition(":") if name.startswith("mcp:") else ("tool", "", name)
            kind = "mcp_server" if kind == "mcp" else "tool"
            st, out = self.stack.admin("POST", "/api/account/tools", {"namespace_id": ns, "kind": kind, "name": bare,
                                                                      "description": "demo tool"})
            if st not in (200, 201) or not isinstance(out, dict):
                raise ss.StackError(f"could not register the tool {name}: {st} {str(out)[:120]}")
            assets.append(out.get("asset_id") or out.get("id"))
        ws = self.stack.workspace
        st, view = self.stack.admin("GET", f"/api/w/{ws}/applications/{application_id}/use-list")
        if st != 200 or not isinstance(view, dict):
            raise ss.StackError(f"could not read the use list: {st} {str(view)[:120]}")
        st, out = self.stack.admin("PUT", f"/api/w/{ws}/applications/{application_id}/use-list",
                                   {"expected_version": view.get("version", 0), "add": assets})
        if st != 200:
            raise ss.StackError(f"could not update the use list: {st} {str(out)[:160]}")
        st, out = self.stack.admin("PUT", "/api/account/tool-policy", {"unregistered_tools": "withhold"})
        if st != 200:
            raise ss.StackError(f"could not set the tool policy: {st}")

    def signin_file(self) -> Path:
        user, pw = self.stack.admin_login()
        p = self.work / "signin.txt"
        p.write_text(f"user: {user}\npassword: {pw}\n", encoding="utf-8")
        return p

    def runs_url(self) -> str:
        return f"{self.stack.url}/w/{self.stack.workspace}/runs"


def run_embedded(demo: dict, args: Any, out: Any = print) -> int:
    """The embedded flow: baseline run (autowire off), wired run, read-back."""
    live = bool(args.live)
    script = EXAMPLES / demo["dir"] / demo.get("script", "demo.py")
    python = demo.get("interpreter") or args.python or sys.executable
    needs = demo.get("live_env") or []
    if live and not all(os.environ.get(k) for k in needs):
        out(f"--live needs {' and '.join(needs)} in the environment (used for the calls, never printed)")
        return 2
    with Session(args.dsn, live, False, demo["name"], out) as s:
        got = s.application("embedded")
        cred = got["client"].issue_credentials(s.stack.workspace, got["app"]["application_id"])
        wired = {"CC_URL": s.stack.url, "CC_WORKSPACE": s.stack.workspace, "CC_CLIENT_ID": cred["client_id"],
                 "CC_CLIENT_SECRET": cred["client_secret"], "CC_APPLICATION": s.app_name, "CC_RUNTIME_ALLOW_LOOPBACK_HTTP": "1"}
        before = after = None
        calls = None
        if s.provider is not None and not args.no_baseline:
            out(f"\n[1/2] {demo['name']} WITHOUT AgentQila (CC_AUTOWIRE=off), against the {LABEL}:")
            t0, c0 = s.provider.received_tokens, s.provider.calls
            rc = run_script(python, script, child_env(s.stack, s.work, s.provider, live, {"CC_AUTOWIRE": "off"}), out)
            if rc != 0:
                return 1
            before, c_before = s.provider.received_tokens - t0, s.provider.calls - c0
        out(f"\n[{'2/2' if before is not None else '1/1'}] {demo['name']} WITH AgentQila" +
            ("" if live else f", against the {LABEL}") + ":")
        t1, c1 = (s.provider.received_tokens, s.provider.calls) if s.provider else (0, 0)
        rc = run_script(python, script, child_env(s.stack, s.work, s.provider, live, wired), out)
        if rc != 0:
            return 1
        if s.provider is not None:
            after = s.provider.received_tokens - t1
            calls = (c_before if before is not None else None, s.provider.calls - c1)
        wait_for_rows(s.stack, 1, calls[1] if calls else None)
        data = s.finish(got["app"]["application_id"], out)
        print_figures(out, live=live, before=before, after=after, data=data, url=s.runs_url(), signin=s.signin_file(),
                      provider_calls=calls if before is not None else None)
        if args.json:
            out(json.dumps({"demo": demo["name"], "live": live, "before": before, "after": after, **data}, indent=2))
        _hold(args, out)
    return 0


def _hold(args: Any, out: Any) -> None:
    if getattr(args, "keep", False):
        try:
            input("Press Enter to stop and remove the scratch stack ...")
        except (EOFError, KeyboardInterrupt):
            pass
