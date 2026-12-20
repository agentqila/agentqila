"""The hook flow: demos where the platform calls AgentQila (Gateway interceptor, Copilot Studio webhook).

No model call is involved, so there is no provider figure. What is read back is the tool decisions the dashboard recorded."""
from __future__ import annotations

import json
import sys
import time
from typing import Any

import harness as h


def summary(stack: Any) -> dict:
    st, out = stack.admin("GET", "/api/tool-decisions/summary")
    return out if st == 200 and isinstance(out, dict) else {}


def run_hook(demo: dict, args: Any, out: Any = print) -> int:
    python = args.python or sys.executable
    script = h.EXAMPLES / demo["dir"] / demo.get("script", "demo.py")
    with h.Session(args.dsn, False, False, demo["name"], out) as s:
        got = s.application("embedded")
        app_id = got["app"]["application_id"]
        cred = got["client"].issue_credentials(s.stack.workspace, app_id)
        s.withhold_unregistered_tools(demo.get("registered_tools", []), app_id)
        out(f"\nadmin step (what an admin does in the dashboard): registered {demo.get('registered_tools')} and added it to the "
            "application's use list; every other tool is withheld")
        wired = {"CC_URL": s.stack.url, "CC_WORKSPACE": s.stack.workspace, "CC_CLIENT_ID": cred["client_id"],
                 "CC_CLIENT_SECRET": cred["client_secret"], "CC_APPLICATION": s.app_name, "CC_RUNTIME_ALLOW_LOOPBACK_HTTP": "1"}
        out(f"\n{demo['name']}: {demo['title']} (no model call: the platform asks AgentQila about each tool):")
        if h.run_script(python, script, h.child_env(s.stack, s.work, s.provider, False, wired), out):
            return 1
        import psycopg
        rows: list = []
        end = time.time() + 20
        while time.time() < end:
            with psycopg.connect(s.stack.dsn) as conn:
                rows = conn.execute("SELECT tool, outcome, count(*) FROM cc_tool_decisions GROUP BY tool, outcome ORDER BY tool").fetchall()
            if sum(r[2] for r in rows) >= demo.get("expect_decisions", 1):
                break
            time.sleep(2)
        data = summary(s.stack)
        out("")
        out("figures read back")
        out("-" * 78)
        out("tool decisions the dashboard stored (rows of cc_tool_decisions in the scratch database):")
        for tool, outcome, n in rows:
            out(f"  tool={tool:<34} outcome={outcome:<10} count={n}")
        with psycopg.connect(s.stack.dsn) as conn:
            events = conn.execute("SELECT count(*) FROM cc_exec_events").fetchone()[0]
        if not rows:
            out("  none stored")
            out(f"  execution events stored: {events}")
            out("  Nothing was stored. The hook opens a minimal run of its own so each verdict is stored (content-free: tool name and
"
                "  outcome only); if you see this, the verdicts reached the platform but the upload to the dashboard did not complete.")
        out(f"the dashboard's own summary (GET /api/tool-decisions/summary) counts {data.get('total', 0)}")
        out("")
        out(f"dashboard: {s.runs_url().replace('/runs', '/guard/tools')}   (sign-in: user and password in {s.signin_file()}; "
            "the stack is removed when this runner exits)")
        if args.json:
            out(json.dumps({"demo": demo["name"], "summary": data}, indent=2, default=str))
        h._hold(args, out)
    return 0
