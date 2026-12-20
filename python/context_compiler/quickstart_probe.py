"""The embedded proof, run in a CHILD process: `python -m context_compiler.quickstart_probe --upstream URL`.

It is what a user's application does and nothing else: import `context_compiler.autowire` (the one line), create a provider
client, make one call. The call goes to `--upstream`, a scripted provider on loopback that `aq quickstart` started for this
proof, so nothing real is called and no key is needed; governance (the policy bundle, the run record) happens in this process
against the control plane in the project's `.env`. One JSON line is printed: `{"active": bool, "reason": str, "sdk": str,
"status": str, "application": str}`. No secret is printed. Exit 0 when the call was made, 3 when autowire stayed passive.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys

#: tried in this order; the first one installed makes the call
SDKS = ("openai", "anthropic")
PROBE_TEXT = "aq quickstart: one governed request (embedded)"


def pick_sdk(has_module=lambda n: importlib.util.find_spec(n) is not None) -> str:
    for name in SDKS:
        if has_module(name):
            return name
    return ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--upstream", required=True)
    args = ap.parse_args(argv)
    import context_compiler.autowire as aw  # the one line a user adds; governs every provider client created after it
    res = aw.status()
    if res is None or not res.active:
        print(json.dumps({"active": False, "reason": getattr(res, "reason", "not_wired")}))
        return 3
    sdk = pick_sdk()
    if not sdk:
        print(json.dumps({"active": True, "reason": "no_sdk", "sdk": "", "status": "no_sdk"}))
        return 4
    status = "ok"
    try:
        if sdk == "openai":
            import openai
            openai.OpenAI(base_url=args.upstream.rstrip("/") + "/v1", api_key="sk-quickstart-probe").chat.completions.create(
                model="gpt-4o-mini", max_tokens=8, messages=[{"role": "user", "content": PROBE_TEXT}])
        else:
            import anthropic
            anthropic.Anthropic(base_url=args.upstream, api_key="sk-ant-quickstart-probe").messages.create(
                model="claude-sonnet-4-5", max_tokens=8, messages=[{"role": "user", "content": PROBE_TEXT}])
    except Exception as e:  # noqa: BLE001 - a refusal is a result: the run may still be recorded
        status = "error:" + type(e).__name__
    finally:
        try:
            res.rt.close()  # drain: the run record is uploaded before the process ends
        except Exception:  # noqa: BLE001
            pass
    app = res.application if isinstance(res.application, dict) else {}
    print(json.dumps({"active": True, "reason": "wired", "sdk": sdk, "status": status, "application": str(app.get("application_id") or "")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
