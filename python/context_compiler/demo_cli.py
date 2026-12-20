"""`cc demo [--embedded|--proxy|--hybrid] [--live]`: the real pipeline on a throwaway stack, keyless by default.

What runs is the product, not a mock: a real dashboard on a scratch Postgres database, the real embedded runtime
(`import context_compiler.autowire` in a child process) and/or the real proxy, the real compiler, secret guard,
budgets, ingest and dashboard rows. The ONE stand-in is the model provider: without `--live` it is a scripted provider
(`context_compiler.scratch_stack.ScriptedProvider`) that is named as such in this output, in the workspace and in the
application names, and whose token counts are its own estimate of the bytes it received. With `--live` the same calls go
to the real provider with your own key (ANTHROPIC_API_KEY); that spends real money.

Every figure printed is read from the provider's own log or from dashboard rows that were actually written; nothing is
computed from a constant. "Before" is measured: the same request bodies are first sent straight to the provider, with no
AgentQila in between (scripted mode only: a live before/after would pay twice).

Needs Postgres for the scratch database: `--dsn` / CC_DEMO_DSN (an admin DSN of a throwaway server), else an embedded
Postgres (`pip install "agentqila[local]"`, no Docker), else a throwaway Docker container. The proxy is part of the
installed package (`context_compiler/_proxy`), so a pip install is enough for every mode.
Nothing touches ~/.context-compiler, the live dashboard (8741) or the live proxy (8760).
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from context_compiler import scratch_stack as ss

LABEL = "scripted provider"
MODEL = ss.SCRIPTED_MODELS["anthropic"]
# a secret-SHAPED string, not a credential: the guard recognises the shape
FAKE_KEY = "sk-ant-api03-q3Vf8Zk1Wm0TxN7pLd2RhB9sYc5GaE4uJ6oIyP-vKnMtXeQrDwUbSgCjHlFiAz_8dK2mR5vXq9LwTb7NcYh3JpAfGe1ZsUoDi4xE-AA"


def _rows(n: int = 120) -> str:
    return json.dumps([{"id": i, "name": f"customer{i}", "status": "active", "plan": "pro", "region": "eu-west-1", "flags": []}
                       for i in range(n)], indent=2)


def bodies() -> dict:
    """The three request bodies of the workload: a plain question, a large tool result (compressible), a tool result that
    carries a secret-shaped string (the guard acts)."""
    def tool(text: str, ask: str) -> dict:
        return {"model": MODEL, "max_tokens": 64, "messages": [
            {"role": "user", "content": ask},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_1", "name": "lookup", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": text}]}]}
    return {"plain": {"model": MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": "In one line: what does a context compiler do?"}]},
            "rows": tool(_rows(), "Summarise these customers."),
            "secret": tool("config dump: ANTHROPIC_API_KEY=" + FAKE_KEY + " region=eu-west-1", "What region is this?")}


PLAN = {"planner": ["plain", "rows"], "summarizer": ["rows", "secret"]}


def register(sub: Any) -> None:
    d = sub.add_parser("demo", help="a keyless, real-pipeline demo of embedded, proxy or hybrid mode on a throwaway stack")
    d.add_argument("scenario", nargs="?", choices=["org", "levels"], help="`org`: load the sample organization (Acme Corp (sample): departments, workspaces, people, runs, budgets; --remove deletes it); `levels` is an alias")
    d.add_argument("--remove", action="store_true", help="with `org`: delete the sample data this command made")
    d.add_argument("--force", action="store_true", help="with `org`: also load next to real runs, workspaces or departments of a shared install")
    g = d.add_mutually_exclusive_group()
    g.add_argument("--embedded", action="store_true", help="two agents in one app, autowired (default)")
    g.add_argument("--proxy", action="store_true", help="a Claude Code-style session through the proxy")
    g.add_argument("--hybrid", action="store_true", help="both, attributed to ONE application")
    d.add_argument("--live", action="store_true", help="use the real provider with your ANTHROPIC_API_KEY (spends real money)")
    d.add_argument("--dsn", default=None, help="admin DSN of a throwaway Postgres server (default CC_DEMO_DSN; else the embedded Postgres when `agentqila[local]` is installed; else a throwaway Docker container)")
    d.add_argument("--no-open", action="store_true", help="do not open the dashboard in a browser")
    d.add_argument("--no-wait", action="store_true", help="print the summary and tear down instead of waiting")
    d.add_argument("--json", action="store_true", help="also print the read-back figures as JSON")


# -- Postgres ---------------------------------------------------------------------------------------------------------

def _throwaway_pg(work: Path, dsn: Optional[str]) -> Any:
    """A Postgres for the scratch database (`pg_local.provide`): your admin DSN, else an embedded Postgres (`pip install
    "agentqila[local]"`), else a throwaway Docker container; torn down by `_drop_pg`."""
    from context_compiler import pg_local
    try:
        if dsn:
            return pg_local.provide(work, dsn=dsn)
        if pg_local.embedded_available():
            return pg_local.provide(work, kind="embedded")
        return pg_local.provide(work, kind="docker", container="cc-demo-pg-" + secrets.token_hex(3), volume=None)
    except pg_local.PgError as e:
        raise ss.StackError(str(e)) from None


def _drop_pg(pg: Any) -> None:
    from context_compiler import pg_local
    try:
        pg_local.stop(pg, remove=True)
        if pg.kind == "embedded" and pg.state:  # the throwaway data directory is this demo's own temp folder
            import shutil
            shutil.rmtree(Path(pg.state["data"]).parent, ignore_errors=True)
    except Exception:  # noqa: BLE001
        pass


# -- the workload ----------------------------------------------------------------------------------------------------

_EMBEDDED_APP = r'''
import json, sys
import context_compiler.autowire as aw          # the one line
res = aw.status()
if not res.active:
    print(json.dumps({"active": False, "reason": res.reason})); sys.exit(3)
import anthropic
cfg = json.load(open(sys.argv[1]))
client = anthropic.Anthropic(base_url=cfg.get("base_url"), api_key=cfg["api_key"])
out = []
for agent, names in cfg["plan"].items():                      # two agents of one application
    with res.rt.exec_scope("agent", agent):
        for n in names:
            try:
                r = client.messages.create(**cfg["bodies"][n])
                out.append({"agent": agent, "call": n, "status": "ok", "reply": r.content[0].text[:80]})
            except Exception as e:                            # a refusal by a guard rule is a result, not a crash
                out.append({"agent": agent, "call": n, "status": "refused", "code": getattr(e, "status_code", None) or type(e).__name__,
                            "body": str(getattr(e, "body", ""))[:160]})
res.rt.close()
print(json.dumps({"active": True, "calls": out, "frameworks": res.frameworks}))
'''


def _run_embedded(stack: Any, cred: dict, app_name: str, provider: Optional[ss.ScriptedProvider], live: bool,
                  work: Path) -> dict:
    cfg = {"base_url": provider.url if provider else None, "api_key": os.environ.get("ANTHROPIC_API_KEY", "sk-ant-demo-not-a-key") if live
           else "sk-ant-demo-not-a-key", "plan": PLAN, "bodies": bodies()}
    (work / "embedded_cfg.json").write_text(json.dumps(cfg), encoding="utf-8")
    (work / "embedded_app.py").write_text(_EMBEDDED_APP, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("CC_")}
    env.update(CC_URL=stack.url, CC_WORKSPACE=stack.workspace, CC_CLIENT_ID=cred["client_id"], CC_CLIENT_SECRET=cred["client_secret"],
               CC_APPLICATION=app_name, CC_RUNTIME_ALLOW_LOOPBACK_HTTP="1", HOME=str(work / "home"), USERPROFILE=str(work / "home"),
               PYTHONPATH=os.pathsep.join(p for p in (str(Path(__file__).resolve().parents[1]), os.environ.get("PYTHONPATH", "")) if p))
    p = subprocess.run([sys.executable, str(work / "embedded_app.py"), str(work / "embedded_cfg.json")], env=env, capture_output=True,
                       text=True, timeout=300)
    line = (p.stdout.strip().splitlines() or ["{}"])[-1]
    try:
        out = json.loads(line)
    except ValueError:
        out = {"active": False, "reason": "child_failed", "stderr": p.stderr[-400:]}
    return out


def _run_proxied(stack: Any, token: str, live: bool) -> list:
    """A scripted Claude Code-style session: the same three bodies, one conversation after the other, through the proxy."""
    out = []
    for n in ("plain", "rows", "secret"):
        st, body = ss.http_json("POST", stack.proxy_url + "/v1/messages", bodies()[n],
                                {"X-CC-Token": token, "x-api-key": os.environ.get("ANTHROPIC_API_KEY", "x") if live else "x",
                                 "anthropic-version": "2023-06-01", "User-Agent": "claude-cli/2.0 (external, cli)"}, timeout=120)
        out.append({"call": n, "status": st, "code": (body.get("error") or {}).get("code") if isinstance(body, dict)
                    and isinstance(body.get("error"), dict) else None})
    return out


def _wait_rows(stack: Any, want: dict, timeout: float = 40.0) -> dict:
    """Poll the dashboard until the expected number of runs per path has been written (ingest is asynchronous)."""
    end = time.time() + timeout
    last: dict = {}
    while time.time() < end:
        st, runs = stack.admin("GET", "/api/runs?limit=200")
        rows = runs.get("runs", []) if st == 200 and isinstance(runs, dict) else []
        last = {}
        for r in rows:
            last[r.get("path")] = last.get(r.get("path"), 0) + 1
        if all(last.get(k, 0) >= v for k, v in want.items()):
            return {"runs": rows}
        time.sleep(1.5)
    return {"runs": rows}


def _readback(stack: Any) -> dict:
    """Everything printed after the workload, from dashboard rows."""
    ws = stack.workspace
    st, runs = stack.admin("GET", "/api/runs?limit=200")
    rows = runs.get("runs", []) if st == 200 else []
    per: dict = {}
    for r in rows:
        m = per.setdefault(r.get("path") or "?", {"runs": 0, "requests": 0, "input_tokens": 0, "cost_usd": 0.0,
                                                  "compression_tokens_saved": 0, "warned": 0, "blocked": 0})
        m["runs"] += 1
        for k in ("requests", "input_tokens", "compression_tokens_saved", "warned", "blocked"):
            m[k] += int(r.get(k) or 0)
        m["cost_usd"] = round(m["cost_usd"] + float(r.get("cost_usd") or 0), 6)
    guard = []
    for r in rows:
        st, q = stack.admin("GET", f"/api/runs/{r['run_id']}/requests")
        for x in (q.get("requests", []) if st == 200 and isinstance(q, dict) else []):
            if x.get("warned") or x.get("blocked"):
                guard.append({"path": r.get("path"), "run": r["run_id"][:8], "blocked": bool(x.get("blocked")), "warned": bool(x.get("warned"))})
    st, reg = stack.admin("GET", f"/api/w/{ws}/agent-registry")
    agents = [{"name": a["name"], "source": a.get("source"), "runs": a.get("usage", {}).get("runs"),
               "requests": a.get("usage", {}).get("requests"), "cost_usd": a.get("usage", {}).get("cost_usd")}
              for a in (reg.get("agents", []) if st == 200 and isinstance(reg, dict) else [])]
    graphs = {}
    for a in agents:
        st, g = stack.admin("GET", f"/api/w/{ws}/agent-registry/{a['name']}/pipeline-graph?range=all")
        graph = (g or {}).get("graph") if st == 200 and isinstance(g, dict) else None
        graphs[a["name"]] = {"requests": (graph or {}).get("requests"), "nodes": len((graph or {}).get("nodes") or [])} if graph else None
    return {"per_path": per, "guard": guard, "agents": agents, "pipeline_graph": graphs}


def _register_discovered(stack: Any, application_id: str) -> None:
    """The dashboard's own discovery flow: agents seen in the application's runs but not registered are registered by an
    admin (here the scratch admin), which is what puts them in the workspace registry."""
    st, seen = stack.admin("GET", f"/api/w/{stack.workspace}/applications/{application_id}/agents")
    for a in (seen.get("agents", []) if st == 200 and isinstance(seen, dict) else []):
        if not a.get("registered") and a.get("source") == "embedded":
            stack.admin("POST", f"/api/w/{stack.workspace}/applications/{application_id}/agents/{a['agent']}/register", {})


def _estimate_before(provider: ss.ScriptedProvider, sequence: list) -> int:
    """Measured, not computed: the same bodies sent straight to the scripted provider, no AgentQila in between."""
    before = provider.received_tokens
    for n in sequence:
        ss.http_json("POST", provider.url + "/v1/messages", bodies()[n], {"anthropic-version": "2023-06-01"})
    return provider.received_tokens - before


def _print_report(mode: str, live: bool, calls: dict, before: Optional[int], after: dict, data: dict, url: str,
                  signin: Path, out: Any) -> None:
    out("")
    out(f"AgentQila demo ({mode}); provider: {'REAL (your key)' if live else LABEL + ' (no real model call, no spend)'}")
    out("-" * 78)
    for k in ("embedded", "proxied"):
        if k in calls:
            out(f"{k} calls:")
            for c in calls[k]:
                who = c.get("agent", "claude-code-style session")
                out(f"  {who:<26} {c['call']:<7} -> {c.get('status')}" + (f" ({c.get('code')})" if c.get("code") else ""))
    if before is not None:
        out("")
        out(f"tokens the provider received ({LABEL}'s own estimate of the bytes it was sent):")
        out(f"  before (same requests, straight to the provider): {before}")
        for k, v in after.items():
            saved = before - v if k == "total" else None
            out(f"  after  ({k}):{' ' * max(1, 36 - len(k))}{v}" + (f"   saved {saved} ({round(100 * saved / before)}%)" if saved and before else ""))
    out("")
    out("dashboard rows written (read back from the dashboard):")
    for path, m in sorted(data["per_path"].items()):
        out(f"  path={path:<9} runs={m['runs']} requests={m['requests']} input_tokens={m['input_tokens']} cost_usd={m['cost_usd']} "
            f"compression_tokens_saved={m['compression_tokens_saved']} warned={m['warned']} blocked={m['blocked']}")
    out("guard rule firings (requests the secret guard acted on: warned, redacted or blocked): " + (
        ", ".join(f"{g['path']}:{'blocked' if g['blocked'] else 'warned'}" for g in data["guard"]) or "none recorded"))
    out("agent registry (source = how the agent reaches the control plane):")
    for a in data["agents"]:
        out(f"  {a['name']:<22} source={a['source']:<9} runs={a['runs']} requests={a['requests']} cost_usd={a['cost_usd']}")
    out("pipeline graph per agent: " + (", ".join(f"{n}: {(g or {}).get('nodes', 0)} nodes" for n, g in data["pipeline_graph"].items()) or "none"))
    out("")
    out(f"dashboard: {url}  (sign-in user and password: {signin})")


def run(args: Any, out: Any = print) -> int:
    if getattr(args, "scenario", None) in ("org", "levels"):
        from context_compiler import sample_org
        return sample_org.run(args, out)
    mode = "hybrid" if args.hybrid else "proxy" if args.proxy else "embedded"
    live = bool(args.live)
    if live and not os.environ.get("ANTHROPIC_API_KEY"):
        out("cc demo --live needs ANTHROPIC_API_KEY in the environment (it is used for the calls and never printed)")
        return 2
    if mode != "proxy":
        try:
            import anthropic  # noqa: F401
        except ImportError:
            out("cc demo needs the Anthropic SDK for the embedded calls: pip install anthropic")
            return 2
    if mode != "embedded" and ss.find_proxy_script() is None:
        out("the proxy script is not part of this install (a released wheel carries it): reinstall, or run from a source "
            "checkout, or set CC_PROXY_SCRIPT")
        return 2
    for need, hint in (("fastapi", "the dashboard"), ("uvicorn", "the dashboard"), ("psycopg", "the database driver")):
        try:
            __import__(need)
        except ImportError:
            out(f"cc demo needs {need} ({hint}): pip install \"agentqila[local]\"")
            return 2
    os.environ.pop("CC_METRICS_DSN", None)  # the live database is never this process's business
    pg = None
    t_start = time.time()
    stack = None
    provider = None if live else ss.ScriptedProvider().start()
    work = Path(tempfile.mkdtemp(prefix="cc-demo-"))
    succeeded = False
    try:
        dsn = args.dsn or os.environ.get("CC_DEMO_DSN")
        out("using the Postgres you named ..." if dsn else "starting a throwaway Postgres ...")
        pg = _throwaway_pg(work, dsn)
        dsn = pg.admin_dsn
        suffix = "" if live else f" ({LABEL})"
        out("starting the scratch stack (real dashboard" + (", real proxy" if mode != "embedded" else "") + ") ...")
        stack = ss.Stack.start(dsn, work, with_proxy=mode != "embedded", provider=provider, workspace_name=f"Demo workspace{suffix}",
                               upstream="https://api.anthropic.com" if live else None)
        c = stack.dashboard_client()
        app_name = {"embedded": "demo-embedded-app", "proxy": "demo-claude-code", "hybrid": "demo-hybrid-app"}[mode] + suffix
        app = c.ensure_application(stack.workspace, app_name, {"embedded": "embedded", "proxy": "proxy", "hybrid": "both"}[mode],
                                   client_profile=None if mode == "embedded" else "claude_code")
        calls: dict = {}
        before = None
        after: dict = {}
        if provider is not None:
            seq = [n for names in PLAN.values() for n in names] if mode != "proxy" else ["plain", "rows", "secret"]
            before = _estimate_before(provider, seq + (["plain", "rows", "secret"] if mode == "hybrid" else []))
        want: dict = {}
        if mode in ("embedded", "hybrid"):
            cred = c.issue_credentials(stack.workspace, app["application_id"])
            mark = provider.received_tokens if provider else 0
            res = _run_embedded(stack, cred, app_name, provider, live, work)
            if not res.get("active"):
                out(f"embedded app did not wire: {res.get('reason')} {res.get('stderr', '')}")
                return 1
            calls["embedded"] = res["calls"]
            if provider is not None:
                after["embedded"] = provider.received_tokens - mark
            want["embedded"] = sum(1 for _ in res["calls"])
        if mode in ("proxy", "hybrid"):
            tok = c.mint_proxy_token(stack.workspace, app["application_id"])
            mark = provider.received_tokens if provider else 0
            calls["proxied"] = _run_proxied(stack, tok["token"], live)
            if provider is not None:
                after["proxied"] = provider.received_tokens - mark
            want["proxy"] = 1
        if provider is not None:
            after = {**after, "total": sum(after.values())}
        _wait_rows(stack, {k: 1 for k in want})
        time.sleep(2)
        _register_discovered(stack, app["application_id"])
        data = _readback(stack)
        user, pw = stack.admin_login()
        signin = work / "signin.txt"
        signin.write_text(f"user: {user}\npassword: {pw}\n", encoding="utf-8")
        _print_report(mode, live, calls, before, after, data, f"{stack.url}/w/{stack.workspace}/runs", signin, out)
        out(f"(took {time.time() - t_start:.0f} s from start to these numbers)")
        if args.json:
            out(json.dumps({"mode": mode, "live": live, "before": before, "after": after, **data}, indent=2))
        if not args.no_open:
            try:
                import webbrowser
                webbrowser.open(f"{stack.url}/w/{stack.workspace}/runs")
            except Exception:  # noqa: BLE001
                pass
        if not args.no_wait:
            try:
                input("Press Enter to stop the demo and remove the scratch stack ...")
            except (EOFError, KeyboardInterrupt):
                pass
        succeeded = True
        return 0
    except ss.StackError as e:
        out(f"cc demo: {e}")
        return 1
    finally:
        if stack is not None:
            stack.stop()
        elif provider is not None:
            provider.stop()
        if pg is not None and not (args.dsn or os.environ.get("CC_DEMO_DSN")):
            _drop_pg(pg)
        try:
            (work / "signin.txt").unlink()
        except OSError:
            pass
        if succeeded:  # this demo's own temp folder (logs, private home): kept only when something failed, for its logs
            import shutil
            shutil.rmtree(work, ignore_errors=True)
