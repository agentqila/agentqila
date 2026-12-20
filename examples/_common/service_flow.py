"""The service flow: a container-shaped agent (AgentCore Runtime, Cloud Run / Agent Runtime) run locally as the container
runs it (`python <entry file>` serving HTTP), called the way the platform calls it. Nothing is deployed and no cloud API is
called: the model endpoint is the labelled scripted provider (or, with --live, your own cloud credentials from the
environment, from this machine)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from typing import Any

import harness as h
from demo_provider import LABEL
from context_compiler import scratch_stack as ss
from workload import SECRET_PROMPT, TOOL_PROMPT


def _call(demo: dict, port: int, prompt: str, session: str) -> str:
    headers = {k: v.replace("{session}", session) for k, v in demo["invoke_headers"].items()}
    st, body = ss.http_json("POST", f"http://127.0.0.1:{port}{demo['invoke_path']}", {"prompt": prompt}, headers, timeout=180)
    text = json.dumps(body) if not isinstance(body, str) else body
    return f"HTTP {st}: {text[:120]}"


def _serve_and_call(demo: dict, python: str, env: dict, out: Any, tag: str) -> int:
    port = ss.free_port()
    env = {**env, "PORT": str(port), "HOST": "127.0.0.1"}
    script = h.EXAMPLES / demo["dir"] / demo["script"]
    log = open(os.path.join(env["HOME"], f"{tag}.log"), "ab")
    p = subprocess.Popen([python, str(script)], env=env, cwd=str(script.parent), stdout=log, stderr=log,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        end = time.time() + 180
        while time.time() < end:
            if p.poll() is not None:
                out(f"    the container process exited early (see {log.name})")
                return 1
            if ss._listening(port) and ss.http_json("GET", f"http://127.0.0.1:{port}{demo['ready_path']}", timeout=3)[0] == 200:
                break
            time.sleep(1)
        else:
            out("    the container process did not become ready")
            return 1
        out(f"    container up on 127.0.0.1:{port} ({demo['ready_path']} answers)")
        for label, prompt in (("tool turn  ", TOOL_PROMPT), ("secret turn", SECRET_PROMPT)):
            out(f"    {label} -> POST {demo['invoke_path']} -> " + _call(demo, port, prompt, f"demo-session-{tag}-{label.strip()}-0000000000000"))
        time.sleep(15)  # a container is stopped by the platform, not by us: give the runtime's uploader time to drain
        return 0
    finally:
        p.terminate()
        try:
            p.wait(20)
        except subprocess.TimeoutExpired:
            p.kill()
        log.close()


def run_service(demo: dict, args: Any, out: Any = print) -> int:
    live = bool(args.live)
    python = args.python or sys.executable
    with h.Session(args.dsn, live, False, demo["name"], out) as s:
        got = s.application("embedded")
        app_id = got["app"]["application_id"]
        cred = got["client"].issue_credentials(s.stack.workspace, app_id)
        wired = {"CC_URL": s.stack.url, "CC_WORKSPACE": s.stack.workspace, "CC_CLIENT_ID": cred["client_id"],
                 "CC_CLIENT_SECRET": cred["client_secret"], "CC_APPLICATION": s.app_name, "CC_RUNTIME_ALLOW_LOOPBACK_HTTP": "1"}
        scripted = {} if live else {k: v.replace("{url}", s.provider.url) for k, v in demo["scripted_env"].items()}
        before = after = None
        calls = None
        if s.provider is not None and not args.no_baseline:
            out(f"\n[1/2] {demo['name']} container WITHOUT AgentQila (CC_AUTOWIRE=off), against the {LABEL}:")
            t0, c0 = s.provider.received_tokens, s.provider.calls
            if _serve_and_call(demo, python, h.child_env(s.stack, s.work, s.provider, live, {**scripted, "CC_AUTOWIRE": "off"}), out, "base"):
                return 1
            before, cb = s.provider.received_tokens - t0, s.provider.calls - c0
        out(f"\n[{'2/2' if before is not None else '1/1'}] {demo['name']} container WITH AgentQila" +
            ("" if live else f", against the {LABEL}") + ":")
        t1, c1 = (s.provider.received_tokens, s.provider.calls) if s.provider else (0, 0)
        if _serve_and_call(demo, python, h.child_env(s.stack, s.work, s.provider, live, {**scripted, **wired}), out, "wired"):
            return 1
        if s.provider is not None:
            after = s.provider.received_tokens - t1
            calls = (cb if before is not None else None, s.provider.calls - c1)
        h.wait_for_rows(s.stack, 1, calls[1] if calls else None)
        data = s.finish(app_id, out)
        h.print_figures(out, live=live, before=before, after=after, data=data, url=s.runs_url(), signin=s.signin_file(),
                        provider_calls=calls if before is not None else None)
        if args.json:
            out(json.dumps({"demo": demo["name"], "live": live, "before": before, "after": after, **data}, indent=2))
        h._hold(args, out)
    return 0
