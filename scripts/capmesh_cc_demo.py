#!/usr/bin/env python3
"""End-to-end demo: a real CapMesh registry feeding a throwaway shared-mode AgentQila dashboard.

Offline except loopback. It
  (a) finds the CapMesh binaries (CAPMESH_BIN = path to capmesh-serve, the `capmesh` CLI beside it), or with --build
      builds them from CAPMESH_REPO (default C:/capmesh-rust) into CAPMESH_TARGET_DIR (default C:/cc-target-cmi-capmesh,
      never inside the repo; `--locked`, so the repo is not written); without binaries it exits 2 with a message;
      starts capmesh-serve on an ephemeral 127.0.0.1 port with a file store in a temp directory (approvals on);
  (b) publishes a skill and an MCP server manifest with the CLI as `admin` and approves them as a second identity
      (`bob`, an approver);
  (c) creates the scratch database `cc_cmi_demo` on the lab Postgres (CC_CMI_DEMO_ADMIN_DSN, else CC_TEST_POSTGRES_DSN:
      a privileged DSN on the lab server; the live port 5432 is refused), seeds a catalog, a department, a workspace
      and an application through the product's stores, and starts a shared-mode dashboard on 127.0.0.1:8745;
  (d) configures the registry (a `file:` token reference to a CapMesh reader key; the token itself never leaves the
      file), syncs, shows the assets, grants the MCP server to the application, and decides a tool call (allow);
      suspends the capability in CapMesh and shows the deny within one generation and the dashboard's status change;
      reinstates it (after a passing evaluation) and shows allow again.
It prints a transcript (and with --transcript PATH writes it as Markdown) and exits non-zero on any deviation.
Everything it started is stopped and the scratch database dropped, unless --keep.

Run from the repo root:  python scripts/capmesh_cc_demo.py [--build] [--transcript docs/capmesh-integration-demo.md]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "python"))

DB = "cc_cmi_demo"
DASH_PORT = 8745
FORBIDDEN_PORTS = {"5432"}
EXE = ".exe" if os.name == "nt" else ""

SKILL = """metadata:
  api_version: capmesh.io/v1alpha1
  kind: skill
  namespace: security
  name: code-review
  version: "1.0.0"
  owner: security-engineering
provides:
  - capability: security.code.review
    contract: v1
requires: []
interface:
  protocol: skill
  instructions: SKILL.md
  assets: []
governance:
  visibility: organization
  status: approved
"""
MCP = """metadata:
  api_version: capmesh.io/v1alpha1
  kind: tool
  namespace: security
  name: scanner
  version: "1.0.0"
  owner: security-engineering
provides:
  - capability: security.scan
    contract: v1
requires: []
interface:
  protocol: mcp
  server: scanner
  tool_name: scan
governance:
  visibility: organization
  status: approved
"""


class Deviation(Exception):
    pass


LOG: list = []


def say(line: str = "") -> None:
    LOG.append(line)
    print(line, flush=True)


def expect(cond: bool, what: str) -> None:
    say(("  ok    " if cond else "  FAIL  ") + what)
    if not cond:
        raise Deviation(what)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def port_busy(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def find_binaries(build: bool) -> tuple:
    env = os.environ.get("CAPMESH_BIN", "").strip()
    if env:
        serve = Path(env)
        return serve, serve.with_name("capmesh" + EXE)
    target = Path(os.environ.get("CAPMESH_TARGET_DIR", r"C:\cc-target-cmi-capmesh"))
    serve, cli = target / "debug" / ("capmesh-serve" + EXE), target / "debug" / ("capmesh" + EXE)
    if serve.exists() and cli.exists():
        return serve, cli
    if not build:
        return None, None
    repo = Path(os.environ.get("CAPMESH_REPO", r"C:\capmesh-rust"))
    if not (repo / "Cargo.toml").exists() or str(target).startswith(str(repo)):
        return None, None
    say(f"building CapMesh into {target} (the repository is not written: --locked, separate target dir)")
    r = subprocess.run(["cargo", "build", "--locked", "-p", "capmesh-server", "--bin", "capmesh-serve",
                        "-p", "capmesh-cli", "--bin", "capmesh"], cwd=repo,
                       env={**os.environ, "CARGO_TARGET_DIR": str(target)})
    return (serve, cli) if r.returncode == 0 and serve.exists() else (None, None)


class CapMesh:
    def __init__(self, serve: Path, cli: Path, work: Path):
        self.serve, self.cli, self.work = serve, cli, work
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.proc = None

    def start(self) -> None:
        data = self.work / "data"
        data.mkdir()
        with open(self.work / "admin.key", "w", encoding="utf-8") as out:
            subprocess.run([str(self.serve), "--store", f"file:{data}", "--init-admin"], stdout=out,
                           stderr=subprocess.DEVNULL, check=True)
        env = {**os.environ, "CAPMESH_APPROVALS_REQUIRED": "true"}
        self.log = open(self.work / "capmesh-serve.log", "w", encoding="utf-8")
        self.proc = subprocess.Popen([str(self.serve), "--store", f"file:{data}", "--listen", f"127.0.0.1:{self.port}"],
                                     env=env, stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(100):
            try:
                if urllib.request.urlopen(self.url + "/healthz", timeout=1).status == 200:
                    return
            except Exception:  # noqa: BLE001
                time.sleep(0.1)
        raise Deviation("capmesh-serve did not start")

    def run(self, *args: str, key: str = "admin.key") -> dict:
        env = {**os.environ, "CAPMESH_URL": self.url, "CAPMESH_TOKEN": f"file:{self.work / key}", "CAPMESH_ORG": "acme",
               "CAPMESH_HOME": str(self.work / "home")}
        r = subprocess.run([str(self.cli), "--json", *args], env=env, capture_output=True, text=True, timeout=60)
        try:
            out = json.loads(r.stdout or "{}")
        except ValueError:
            out = {"raw": r.stdout.strip()}
        out["_exit"] = r.returncode
        return out

    def stop(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.log.close()


def admin_dsn() -> str:
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    raw = (os.environ.get("CC_CMI_DEMO_ADMIN_DSN") or os.environ.get("CC_TEST_POSTGRES_DSN") or "").strip()
    if not raw:
        raise SystemExit("set CC_CMI_DEMO_ADMIN_DSN (or CC_TEST_POSTGRES_DSN): a privileged DSN on the lab Postgres")
    if str(conninfo_to_dict(raw).get("port", "5432")) in FORBIDDEN_PORTS:
        raise SystemExit("refusing the live database port")
    return raw


def scratch_db(admin: str) -> str:
    import psycopg
    from psycopg.conninfo import make_conninfo
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {DB}")
    return make_conninfo(admin, dbname=DB)


def drop_db(admin: str) -> None:
    import psycopg
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")


def seed(dsn: str) -> dict:
    import psycopg
    from context_compiler import application_store, catalog_store, department_store, workspace_store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with psycopg.connect(dsn) as conn:
        conn.execute(SCHEMA_SQL)
        catalog_store.ensure_schema(conn)
        cat = catalog_store.create_catalog(conn, "Capabilities", "demo")
        ns = catalog_store.create_namespace(conn, cat, "Security", "demo")
        dept = department_store.create(conn, "org_default", {"name": "Security"}, "demo")
        dept_id = dept.get("id") or dept.get("department_id")
        ws = workspace_store.create_workspace(conn, "secops", "", [{"catalog": cat, "access": "read_write"}], ns,
                                              [], [], False, "demo")
        department_store.assign(conn, "org_default", ws, dept_id, "demo")
        app = application_store.create(conn, ws, {"name": "Support bot", "client_profile": "codex"}, "demo")
        conn.commit()
    return {"catalog": cat, "namespace": ns, "department": dept_id, "workspace": ws,
            "application": app["application_id"], "principal": app["principal_id"]}


class Dash:
    def __init__(self, dsn: str, work: Path, extra_env: dict):
        self.dsn, self.work = dsn, work
        self.base = f"http://127.0.0.1:{DASH_PORT}"
        self.users = work / "dashboard-users.json"
        self.env = {**os.environ, "CC_INSTALL_MODE": "shared", "CC_DASHBOARD_USERS_PATH": str(self.users),
                    "PYTHONPATH": str(ROOT / "python"), **extra_env}
        self.proc = None
        self.token = ""

    def start(self) -> None:
        import secrets
        from context_compiler.dashboard.auth import UserStore
        self.password = secrets.token_urlsafe(18)  # never printed
        UserStore(self.users).create_user("demo-admin", self.password, "admin")
        self.log = open(self.work / "dashboard.log", "w", encoding="utf-8")
        code = ("import uvicorn; from context_compiler.dashboard import server; "
                f"uvicorn.run(server.create_app({self.dsn!r}), host='127.0.0.1', port={DASH_PORT}, log_level='warning')")
        self.proc = subprocess.Popen([sys.executable, "-c", code], env=self.env, cwd=str(self.work), stdout=self.log,
                                     stderr=subprocess.STDOUT)
        for _ in range(120):
            if port_busy(DASH_PORT):
                break
            time.sleep(0.5)
        else:
            raise Deviation("the demo dashboard did not start")
        out = self.call("POST", "/api/auth/login", {"username": "demo-admin", "password": self.password}, auth=False)
        self.token = out.get("token") or out.get("access_token") or ""
        if not self.token:
            raise Deviation("sign-in failed")

    def call(self, method: str, path: str, body=None, auth: bool = True):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json",
                                              **({"Authorization": "Bearer " + self.token} if auth else {})})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise Deviation(f"{method} {path} answered {e.code}: {e.read()[:300]!r}") from None

    def stop(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.log.close()


def decide(dsn: str, principal: str, key: str, mode: str = None) -> tuple:
    """The use-list tool gate exactly as the proxy and MCP gateway run it: the facts the store loads for the
    application's principal (grants, mode, CapMesh capability facts), decided by Rust (`use_list_decide`)."""
    import psycopg
    from context_compiler import use_list_store
    with psycopg.connect(dsn) as conn:
        lst = use_list_store.load_for_principal(conn, principal)
    if mode:
        lst["mode"] = mode
    out = use_list_store.core("use_list_decide", {"list": lst, "workspace": lst["workspace"], "org": lst["org"],
                                                   "key": key})
    return out["verdict"], out["reason"]


def wait_for(fn, what: str, timeout: float = 30.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = fn()
        if v:
            return v, time.time() - t0
        time.sleep(0.05)
    raise Deviation(f"timed out waiting for {what}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", action="store_true", help="build the CapMesh binaries when they are missing")
    ap.add_argument("--transcript", help="write the transcript as Markdown to this path")
    ap.add_argument("--keep", action="store_true", help="leave the processes, temp dir and database")
    args = ap.parse_args()
    serve, cli = find_binaries(args.build)
    if serve is None or not serve.exists() or not cli.exists():
        print("SKIP: CapMesh binaries not found. Set CAPMESH_BIN to capmesh-serve (the capmesh CLI beside it) or pass "
              "--build to build them from CAPMESH_REPO into CAPMESH_TARGET_DIR.", file=sys.stderr)
        return 2
    if port_busy(DASH_PORT):
        print(f"port {DASH_PORT} is in use: stop the other demo first", file=sys.stderr)
        return 1
    admin = admin_dsn()
    work = Path(tempfile.mkdtemp(prefix="cc_cmi_capmesh_"))
    cm = CapMesh(serve, cli, work)
    dash = None
    ok = False
    try:
        say("# CapMesh -> AgentQila end-to-end demo")
        say()
        say("## (a) CapMesh registry")
        cm.start()
        say(f"capmesh-serve on 127.0.0.1:<ephemeral>, file store in a temp directory, approvals required")
        bob = cm.run("keys", "create", "--principal", "bob", "--key-org", "acme", "--role", "approver:acme",
                     "--out", str(work / "bob.key"))
        reader = cm.run("keys", "create", "--principal", "cc-sync", "--kind", "service", "--key-org", "acme",
                        "--role", "reader:acme", "--out", str(work / "cc.key"))
        expect(bob["_exit"] == 0 and reader["_exit"] == 0, "approver key (bob) and AgentQila reader key minted to files")

        say()
        say("## (b) publish and approve with a second identity")
        (work / "skill.yaml").write_text(SKILL, encoding="utf-8")
        (work / "mcp.yaml").write_text(MCP, encoding="utf-8")
        pubs = [cm.run("publish", str(work / f)) for f in ("skill.yaml", "mcp.yaml")]
        for p in pubs:
            expect(p["_exit"] == 0 and p.get("state") == "pending_approval",
                   f"published {p['name']['namespace']}/{p['name']['name']} {p['version']}: {p.get('state')}")
        for p in pubs:
            r = cm.run("approvals", "approve", p["request_id"], key="bob.key")
            expect(r["_exit"] == 0 and r.get("state") == "approved", f"bob approved {p['name']['name']}")
        self_ok = cm.run("approvals", "ls")
        expect(self_ok["_exit"] == 0, "approval queue readable")

        say()
        say("## (c) AgentQila (shared mode, scratch database)")
        dsn = scratch_db(admin)
        ids = seed(dsn)
        say(f"scratch database {DB}: catalog Capabilities > namespace Security, department Security, workspace secops, "
            f"application 'Support bot'")
        dash = Dash(dsn, work, {"CC_CAPMESH_ALLOW_LOOPBACK": "1"})
        dash.start()
        say(f"dashboard on 127.0.0.1:{DASH_PORT}, signed in as demo-admin (org admin)")

        say()
        say("## (d) configure, sync, grant, decide")
        put = dash.call("PUT", "/api/account/capmesh", {
            "url": cm.url, "token_ref": f"file:{work / 'cc.key'}", "capmesh_org": "acme", "interval_s": 30,
            "max_stale_s": 900, "enabled": True,
            "mappings": [{"capmesh_namespace": "security", "namespace_id": ids["namespace"],
                          "department_id": ids["department"]}]})
        expect(put["registry"]["token_ref"].startswith("file:"), "registry saved with a file: token reference (no token value)")
        sync = dash.call("POST", "/api/account/capmesh/sync")
        expect(sync["outcome"] == "ok" and sync["mapped"] == 2, f"sync: mode {sync.get('mode')}, generation "
               f"{sync.get('generation')}, mapped {sync.get('mapped')}")
        caps = dash.call("GET", "/api/account/capmesh/capabilities")
        for c in caps["capabilities"]:
            say(f"  asset {c['asset_id']}  {c['kind']:<10} {c['name']:<12} {c['version']}  {c['state']}  "
                f"eval {json.dumps(c['evaluation'])}")
        scanner = next(c for c in caps["capabilities"] if c["name"] == "scanner")
        expect(scanner["asset_id"].startswith("cm_") and scanner["kind"] == "mcp_server", "scanner is an mcp_server asset cm_...")
        url = f"/api/w/{ids['workspace']}/applications/{ids['application']}/use-list"
        view = dash.call("GET", url)
        view = dash.call("PUT", url, {"expected_version": view["version"], "mode": "enforce", "add": [scanner["asset_id"]]})
        expect(view["effective"] == ["mcp_server:scanner"], "use list (enforce): mcp_server:scanner granted to the application")
        v = decide(dsn, ids["principal"], "mcp__scanner__scan")
        expect(v == ("allow", None), f"tool gate mcp__scanner__scan -> {v[0]}")

        say()
        say("## suspend in CapMesh")
        st0 = dash.call("GET", "/api/account/capmesh/status")["registry"]
        t0 = time.time()
        r = cm.run("suspend", "acme/security/scanner:1.0.0", "--reason", "demo")
        expect(r["_exit"] == 0, "capmesh suspend acme/security/scanner:1.0.0")
        (_, waited) = wait_for(lambda: decide(dsn, ids["principal"], "mcp__scanner__scan")[0] == "deny",
                               "the deny", 30)
        st1 = dash.call("GET", "/api/account/capmesh/status")["registry"]
        v = decide(dsn, ids["principal"], "mcp__scanner__scan")
        expect(v == ("deny", "capability_suspended"), f"tool gate (enforce) -> {v[0]} {v[1]}")
        vo = decide(dsn, ids["principal"], "mcp__scanner__scan", mode="observe")
        expect(vo == ("deny", "capability_suspended"), f"tool gate (observe) -> {vo[0]} {vo[1]} (a kill switch is never observed)")
        expect(st1["generation"] == st0["generation"] + 1,
               f"within one generation: {st0['generation']} -> {st1['generation']} (suspend-to-deny {(time.time() - t0) * 1000:.0f} ms incl. CLI; deny observed after {waited * 1000:.0f} ms)")
        caps = dash.call("GET", "/api/account/capmesh/capabilities")
        s = next(c for c in caps["capabilities"] if c["name"] == "scanner")
        expect(s["state"] == "suspended" and s["used_by"] == 1, "dashboard: scanner suspended, used by 1 application")
        view = dash.call("GET", url)
        expect(view["kinds"]["mcp_server"]["granted"][0]["capmesh"]["state"] == "suspended",
               "application use-list tab: 'suspended in CapMesh' badge")

        say()
        say("## reinstate")
        ev = cm.run("eval", "run", "acme/security/scanner:1.0.0")
        expect(ev["_exit"] == 0, "capmesh eval run (reinstatement needs a passing evaluation)")
        r = cm.run("reinstate", "acme/security/scanner:1.0.0", key="bob.key")
        expect(r["_exit"] == 0, "capmesh reinstate (bob, an approver)")
        wait_for(lambda: decide(dsn, ids["principal"], "mcp__scanner__scan")[0] == "allow", "the allow", 30)
        v = decide(dsn, ids["principal"], "mcp__scanner__scan")
        expect(v == ("allow", None), f"tool gate -> {v[0]}")
        st2 = dash.call("GET", "/api/account/capmesh/status")["registry"]
        expect(st2["freshness"] == "fresh" and st2["breaker"] == "closed", f"status: {st2['freshness']}, breaker {st2['breaker']}, generation {st2['generation']}")
        ok = True
        say()
        say("RESULT: all checks passed")
    except Deviation as e:
        say()
        say(f"RESULT: DEVIATION: {e}")
    finally:
        if not args.keep:
            if dash is not None:
                dash.stop()
            cm.stop()
            try:
                drop_db(admin)
            except Exception:  # noqa: BLE001
                pass
            shutil.rmtree(work, ignore_errors=True)
        else:
            say(f"(kept: {work})")
    if args.transcript:
        Path(args.transcript).write_text(
            "# CapMesh integration demo transcript\n\nProduced by `python scripts/capmesh_cc_demo.py --transcript "
            "docs/capmesh-integration-demo.md` (real `capmesh-serve` and `capmesh` CLI, a throwaway shared-mode "
            "dashboard, a scratch database). Ports, paths and timings vary per run.\n\n```text\n" + "\n".join(LOG)
            + "\n```\n", encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
