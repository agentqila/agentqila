"""Offline end-to-end check of agent onboarding (docs/onboarding-agents.md). No network beyond loopback, no live service.

It builds a THROWAWAY database on the Postgres server named by CC_ONB_E2E_ADMIN_DSN (a role that may CREATE DATABASE;
the DSN is never printed or stored), starts a shared-mode dashboard from this checkout on a free loopback port (temp
user store, temp runtime signing key), and walks the customer flow through the product's own HTTP API:

  1. a throwaway admin signs in (its password lives only in this process);
  2. a department with an evaluation policy and a workspace in it are created;
  3. an EMBEDDED application with agent `researcher` is registered: the new workspace is proxy-only, so the stage is
     `embedded_not_permitted`; the administrator permits the embedded runtime: `awaiting_connection`;
  4. the setup endpoint gives server URL, workspace, variable names and snippets, and never a secret;
  5. a credential is issued and a real agent process (this script with --agent, the repo's Python SDK, no model call)
     calls rt.connect: `connected`;
  6. the agent records one tool call and one evaluation: `first_run_captured`, nothing left to do;
  7. the agent stops; its heartbeat is aged in the throwaway database: `delayed`, then `stale`;
  8. a PROXY application: `awaiting_first_request`, then after a run is attributed `proxy_activity_seen`, never an
     online claim.
It prints a pass/fail transcript and exits 1 on any failure. It stops the dashboard and drops the database at the end.

Run from the repo root:  CC_ONB_E2E_ADMIN_DSN=postgresql://user:pw@127.0.0.1:5548/postgres python scripts/onboarding_e2e.py
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
FORBIDDEN_PORTS = {"5432"}  # the live database's port: never
FAILED: list = []


def check(ok: bool, what: str) -> None:
    print(f"    [{'ok' if ok else 'FAIL'}] {what}")
    if not ok:
        FAILED.append(what)


def agent_main() -> int:
    """The customer's agent: connect, one governed tool call inside an execution, one recorded evaluation, stay up."""
    from context_compiler.embedded import Runtime, _ACTING
    rt = Runtime.from_env()
    rt.connect(agent="researcher")
    print("AGENT connected", flush=True)
    sys.stdin.readline()  # wait until the driver has looked at the connected-without-run state
    try:
        with rt.exec_scope("agent", "researcher"):
            verdict = rt.tool_call("search_docs")
            if verdict.allowed and verdict.attempt is not None:
                verdict.attempt.succeeded()
            run = _ACTING.get().run
        rt.record_evaluation({"answered": True, "cited": None}, evaluator="onboarding_e2e", version=1,
                             dataset="smoke", synthetic=True, run=run)
        print(f"AGENT run {'allowed' if verdict.allowed else 'refused'}", flush=True)
    except Exception as error:  # noqa: BLE001 - reported to the driver by code only
        print(f"AGENT refused {getattr(error, 'code', type(error).__name__)}", flush=True)
    sys.stdin.readline()
    rt.close()
    return 0


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main() -> int:
    import httpx
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    admin = os.environ.get("CC_ONB_E2E_ADMIN_DSN", "").strip()
    if not admin:
        sys.exit("set CC_ONB_E2E_ADMIN_DSN to a privileged DSN of a lab Postgres (never the live database)")
    if str(conninfo_to_dict(admin).get("port", "5432")) in FORBIDDEN_PORTS:
        sys.exit("refusing: that port belongs to the live stack")
    db = "cc_onb_e2e_" + secrets.token_hex(4)
    with psycopg.connect(make_conninfo(admin, dbname="postgres"), autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{db}"')
    scratch = make_conninfo(admin, dbname=db)
    tmp = Path(tempfile.mkdtemp(prefix="cc_onb_e2e_"))
    dash = None
    try:
        from context_compiler import cli
        cli.runtime_key_init("e2e", str(tmp), out=lambda *_: None)
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        env = {**os.environ, "CC_INSTALL_MODE": "shared", "CC_METRICS_DSN": scratch,
               "CC_DASHBOARD_USERS_PATH": str(tmp / "users.json"), "CC_DASHBOARD_SECRET_PATH": str(tmp / "secret.key"),
               "CC_RUNTIME_SECRETS_DIR": str(tmp), "CC_RUNTIME_SIGNING_KEY": f"file:{tmp / 'runtime-e2e.key'}",
               "CC_DASHBOARD_PUBLIC_URL": base}
        env.pop("CC_PROXY_URL", None)
        from context_compiler.dashboard.auth import UserStore
        password = secrets.token_urlsafe(18)
        users = UserStore(tmp / "users.json")
        users.create_user("e2e-admin", password, "admin")
        # the base run / trace tables come from the metrics sink; the dashboard's start-up builds the rest on them
        from context_compiler.metrics.postgres import PostgresSink
        PostgresSink(scratch, pool_size=1).close()
        dash = subprocess.Popen([sys.executable, "-c", "import sys; sys.argv=['cc-dashboard','--host','127.0.0.1',"
                                 f"'--port','{port}']; from context_compiler.dashboard import main; main()"],
                                cwd=str(ROOT / "python"), env=env, stdout=subprocess.DEVNULL,
                                stderr=open(tmp / "dashboard.log", "w"))
        http = httpx.Client(base_url=base, timeout=30)
        for _ in range(120):
            try:
                if http.get("/api/runtime/keys").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        print("1. sign in")
        r = http.post("/api/auth/login", json={"username": "e2e-admin", "password": password})
        check(r.status_code == 200, "throwaway admin signs in")
        http.headers["Authorization"] = "Bearer " + r.json()["token"]

        print("2. department policy and workspace")
        dep = http.post("/api/account/departments", json={"name": "Research", "description": "e2e"}).json()
        dep_id = dep.get("id") or dep.get("department_id")
        current = http.get(f"/api/account/departments/{dep_id}/policy").json()
        policy = {"schema_version": 1, "defaults": {"enabled": True}, "permissions": {"judge_content": False, "sample_rate": 0.5},
                  "requirements": {"metrics": {"groundedness": {"threshold": 0.8}}}}
        r = http.put(f"/api/account/departments/{dep_id}/policy",
                     json={"expected_version": current.get("policy_version", 0), "policy": policy})
        check(r.status_code == 200, f"department evaluation policy saved ({r.status_code})")
        r = http.post("/api/account/onboarding/workspace", json={"name": "e2e-prod", "department_id": dep_id,
                                                                  "request_id": "e2e" + secrets.token_hex(6)})
        ws = r.json().get("workspace_id")
        check(bool(ws), "workspace created in the department")

        def row(app_id, agent):
            answer = http.get(f"/api/w/{ws}/agent-status")
            if answer.status_code != 200:
                raise RuntimeError(f"agent-status answered {answer.status_code}: {answer.text[:300]}")
            rows = answer.json()["agents"]
            return next((x for x in rows if x["application_id"] == app_id and x["agent_id"] == agent), None)

        print("3. register an embedded application")
        app = http.post(f"/api/w/{ws}/applications", json={"name": "researcher-app", "environment": "production",
                        "client_profile": "claude_code", "integration_mode": "embedded", "agents": {"researcher": {}}}).json()
        aid = app["application_id"]
        first = row(aid, "researcher")
        check(first is not None and first["onboarding"]["stage"] == "embedded_not_permitted",
              f"new workspace is proxy-only: {first and first['onboarding']['label']} -> next {first and first['onboarding']['next_step']}")
        r = http.put(f"/api/account/workspaces/{ws}/runtime", json={"placement": "proxy_or_embedded"})
        check(r.status_code == 200, "administrator permits the embedded runtime")
        first = row(aid, "researcher")
        check(first["onboarding"]["stage"] == "awaiting_connection", f"stage before any heartbeat: {first['onboarding']['label']}")
        check(first is not None and first["connection"] == "unknown", "connection is unknown, never assumed healthy")
        check(row(aid, None) is None, "no separate application-runtime row while named agents are registered")
        check(first is not None and (first["policy_inheritance"]["department"].get("policy") or {}).get("requirements")
              == policy["requirements"], "department policy inheritance is on the agent's row")
        r = http.post(f"/api/account/workspaces/{ws}/applications/{aid}/runs-access")
        check(r.status_code == 200, "read access to workspace runs granted")

        print("4. setup instructions")
        setup = http.get(f"/api/w/{ws}/applications/{aid}/setup").json()
        names = [v["name"] for v in setup["environment"]]
        check(setup["server_url"] == base and setup["workspace"] == ws, "setup names this server and workspace")
        check(names[:4] == ["CC_URL", "CC_WORKSPACE", "CC_CLIENT_ID", "CC_CLIENT_SECRET"]
              and "CC_RUNTIME_ALLOW_LOOPBACK_HTTP" in names, f"setup lists the variables: {', '.join(names)}")
        snippet = setup["snippets"]["python"]["researcher"]
        check('rt.connect(agent="researcher")' in snippet and "Runtime.from_env()" in snippet, "Python snippet connects the agent")
        check("await rt.connect(\"researcher\")" in setup["snippets"]["node"]["researcher"], "Node snippet connects the agent")
        check(len(setup["frameworks"]) >= 10, f"{len(setup['frameworks'])} framework snippets offered")

        print("5. credential and a real agent process")
        cred = http.post(f"/api/w/{ws}/applications/{aid}/credentials").json()
        check(cred["client_secret"] not in json.dumps(http.get(f"/api/w/{ws}/applications/{aid}/setup").json()),
              "the secret never appears in setup instructions")
        agent_env = {**os.environ, "CC_URL": base, "CC_WORKSPACE": ws, "CC_CLIENT_ID": cred["client_id"],
                     "CC_CLIENT_SECRET": cred["client_secret"], "CC_RUNTIME_ALLOW_LOOPBACK_HTTP": "1"}
        agent = subprocess.Popen([sys.executable, __file__, "--agent"], env=agent_env, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        line = agent.stdout.readline().strip()
        check(line == "AGENT connected", "agent called rt.connect")
        now = row(aid, "researcher")
        check(now["onboarding"]["stage"] == "connected" and now["onboarding"]["online_claim"] is True,
              f"stage: {now['onboarding']['label']}")
        check(now["sdk_version"] is not None and now["config_version"] == 1, f"registry: sdk {now['sdk_version']}, config v{now['config_version']}")

        print("6. first execution")
        agent.stdin.write("\n"); agent.stdin.flush()
        line = agent.stdout.readline().strip()
        check(line == "AGENT run allowed", f"tool call governed and run recorded ({line})")
        now = row(aid, "researcher")
        ev = now["onboarding"]["evidence"]
        check(now["onboarding"]["stage"] == "first_run_captured", f"stage: {now['onboarding']['label']}")
        check(ev["runs"] >= 1 and ev["tool_events"] >= 1 and ev["evaluations"] == 1 and now["onboarding"]["next_step"] is None,
              f"evidence: {ev['runs']} runs, {ev['tool_events']} tool events, {ev['evaluations']} evaluations")
        checks = http.get(f"/api/w/{ws}/applications/{aid}").json()["setup_checks"]
        check(all(checks[k] in ("observed", "configured", "permitted", "healthy") for k in checks),
              "setup checks: " + ", ".join(f"{k}={v}" for k, v in checks.items()))

        print("7. agent stops")
        agent.stdin.write("\n"); agent.stdin.flush(); agent.wait(timeout=60)
        with psycopg.connect(scratch, autocommit=True) as c:
            c.execute("UPDATE cc_agent_instances SET last_seen=NOW()-INTERVAL '120 seconds' WHERE application_id=%s", (aid,))
            check(row(aid, "researcher")["onboarding"]["stage"] == "delayed", "two minutes without a heartbeat: delayed")
            c.execute("UPDATE cc_agent_instances SET last_seen=NOW()-INTERVAL '600 seconds' WHERE application_id=%s", (aid,))
            now = row(aid, "researcher")
            check(now["onboarding"]["stage"] == "stale" and now["onboarding"]["online_claim"] is False,
                  f"ten minutes: {now['onboarding']['label']}")

        print("8. proxy application")
        papp = http.post(f"/api/w/{ws}/applications", json={"name": "proxy-app", "environment": "production",
                         "client_profile": "claude_code", "integration_mode": "proxy"}).json()
        prow = row(papp["application_id"], None)
        check(prow["onboarding"]["stage"] == "awaiting_first_request", f"stage: {prow['onboarding']['label']}")
        check("snippets" not in http.get(f"/api/w/{ws}/applications/{papp['application_id']}/setup").json(),
              "proxy setup offers no embedded snippet")
        from context_compiler import workspace_store
        with psycopg.connect(scratch) as c:
            workspace_store.attribute_run(c, {"run_id": str(uuid.uuid4()), "workspace": ws, "principal": papp["principal_id"]})
            c.commit()
        prow = row(papp["application_id"], None)
        check(prow["onboarding"]["stage"] == "proxy_activity_seen" and prow["onboarding"]["online_claim"] is False
              and prow["connection"] == "unknown", f"after a proxied run: {prow['onboarding']['label']}")
    except Exception as error:  # noqa: BLE001 - the transcript says what stopped the walk
        FAILED.append(f"walk stopped: {type(error).__name__}: {error}")
        log = tmp / "dashboard.log"
        if log.exists():
            print("dashboard log (last lines):\n" + "\n".join(log.read_text(errors="replace").splitlines()[-25:]))
    finally:
        if dash is not None:
            dash.terminate()
            try:
                dash.wait(timeout=20)
            except subprocess.TimeoutExpired:
                dash.kill()
        time.sleep(1)
        with psycopg.connect(make_conninfo(admin, dbname="postgres"), autocommit=True) as c:
            c.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{'PASS' if not FAILED else 'FAIL'}: {len(FAILED)} failed check(s)")
    for what in FAILED:
        print(f"  - {what}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(agent_main() if "--agent" in sys.argv else main())
