"""The proxy flow (Claude Code, Codex) and the hybrid flow (an embedded app plus Claude Code through the proxy)."""
from __future__ import annotations

import json
import os
import sys
from typing import Any

import harness as h
from demo_provider import LABEL


def run_proxy(demo: dict, args: Any, out: Any = print) -> int:
    """A proxy client is not changed by autowire; its baseline is the same script sent straight to the provider (no token,
    no proxy). In hybrid mode the embedded script is also run with autowire off for its baseline."""
    live = bool(args.live)
    hybrid = demo["kind"] == "hybrid"
    python = args.python or sys.executable
    needs = demo.get("live_env") or []
    if live and not all(os.environ.get(k) for k in needs):
        out(f"--live needs {' and '.join(needs)} in the environment (used for the calls, never printed)")
        return 2
    proxy_script = h.EXAMPLES / (demo["proxy_dir"] if hybrid else demo["dir"]) / "demo.py"
    embedded_script = h.EXAMPLES / demo["dir"] / "demo.py" if hybrid else None
    extra_args = ["--cli"] if (live and demo.get("cli_on_live")) else []
    anthropic_style = demo.get("proxy_api", "anthropic") == "anthropic"
    with h.Session(args.dsn, live, True, demo["name"], out, upstream=demo.get("upstream")) as s:
        got = s.application("both" if hybrid else "proxy", client_profile=demo.get("client_profile"))
        app_id = got["app"]["application_id"]
        tok = got["client"].mint_proxy_token(s.stack.workspace, app_id)["token"]

        def proxy_env(direct: bool) -> dict:
            base = s.provider.url if (direct and s.provider) else s.stack.proxy_url
            if anthropic_style:
                e = {"ANTHROPIC_BASE_URL": base}
                if not direct:
                    e["ANTHROPIC_CUSTOM_HEADERS"] = f"X-CC-Token: {tok}"
            else:
                e = {"OPENAI_BASE_URL": base + (demo.get("proxy_prefix", "") if not (direct and s.provider) else "") + "/v1"}
                if not direct:
                    e["CC_PROXY_TOKEN"] = tok
            return e

        def emb_env(wired: bool) -> dict:
            if not wired:
                return {"CC_AUTOWIRE": "off"}
            cred = got["client"].issue_credentials(s.stack.workspace, app_id)
            return {"CC_URL": s.stack.url, "CC_WORKSPACE": s.stack.workspace, "CC_CLIENT_ID": cred["client_id"],
                    "CC_CLIENT_SECRET": cred["client_secret"], "CC_APPLICATION": s.app_name, "CC_RUNTIME_ALLOW_LOOPBACK_HTTP": "1"}

        def env(extra: dict) -> dict:
            return h.child_env(s.stack, s.work, s.provider, live, extra)

        before = after = None
        if s.provider is not None and not args.no_baseline:
            out(f"\n[1/2] without AgentQila (straight to the {LABEL}):")
            t0 = s.provider.received_tokens
            if hybrid:
                out("  embedded app:")
                if h.run_script(python, embedded_script, env(emb_env(False)), out):
                    return 1
            out("  client session:")
            if h.run_script(python, proxy_script, env(proxy_env(True)), out):
                return 1
            before = s.provider.received_tokens - t0
        out(f"\n[{'2/2' if before is not None else '1/1'}] with AgentQila" + ("" if live else f" (against the {LABEL})") + ":")
        t1 = s.provider.received_tokens if s.provider else 0
        c1 = s.provider.calls if s.provider else 0
        if hybrid:
            out("  embedded app (autowire; the SDK keeps the provider's own URL):")
            if h.run_script(python, embedded_script, env(emb_env(True)), out):
                return 1
        out("  client session through the proxy:")
        if h.run_script(python, proxy_script, env(proxy_env(False)), out, args=extra_args):
            return 1
        after = (s.provider.received_tokens - t1) if s.provider else None
        h.wait_for_rows(s.stack, 2 if hybrid else 1, (s.provider.calls - c1) if s.provider else None)
        data = s.finish(app_id, out)
        h.print_figures(out, live=live, before=before, after=after, data=data, url=s.runs_url(), signin=s.signin_file())
        if args.json:
            out(json.dumps({"demo": demo["name"], "live": live, "before": before, "after": after, **data}, indent=2))
        h._hold(args, out)
    return 0
