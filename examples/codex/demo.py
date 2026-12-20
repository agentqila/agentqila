"""A Codex-style session through the AgentQila proxy (OpenAI Responses API). Nothing to import.

Codex is pointed at the proxy with a model-provider block (see ../../docs-site/docs/guides/codex.md):

    base_url = "http://127.0.0.1:8760/v1"   wire_api = "responses"   env_key = "OPENAI_API_KEY"

Two modes:

- default: a scripted CLIENT (the OpenAI SDK, Responses API, Codex's user agent) sends the demo conversation through the
  proxy. This is what `examples/run_demo.py codex` runs: no Codex installation, no login.
- `--cli`: runs the real `codex` command through `scripts/codex_monitored.py --api-key`. Needs Codex and your own
  OPENAI_API_KEY; it spends money. Use it with `run_demo.py codex --live`.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))
from workload import drive, lookup_customers  # noqa: E402


def _custom_headers() -> dict:
    tok = os.environ.get("CC_PROXY_TOKEN")
    return {"X-CC-Token": tok} if tok else {}


def scripted_session() -> int:
    from openai import OpenAI
    client = OpenAI(base_url=os.environ.get("OPENAI_BASE_URL"),
                    default_headers={"User-Agent": "codex_cli_rs/0.50.0 (scripted client)", **_custom_headers()})
    tools = [{"type": "function", "name": "lookup_customers", "description": "Look up customers. Returns a JSON list of customer records.",
              "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}]

    def ask(prompt: str) -> str:
        items = [{"role": "user", "content": prompt}]
        for _ in range(4):
            r = client.responses.create(model=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"), input=items, tools=tools)
            calls = [o for o in r.output if o.type == "function_call"]
            if not calls:
                return r.output_text
            for c in calls:
                items.append({"type": "function_call", "call_id": c.call_id, "name": c.name, "arguments": c.arguments})
                items.append({"type": "function_call_output", "call_id": c.call_id, "output": lookup_customers()})
        return ""
    return drive(ask)


def real_cli() -> int:
    root = Path(__file__).resolve().parents[2]
    if not shutil.which("codex"):
        print("codex is not on PATH: install Codex first")
        return 2
    print("running the real Codex through the proxy (this spends money on your account)")
    return subprocess.call([sys.executable, str(root / "scripts" / "codex_monitored.py"), "--api-key", "exec",
                            "Say hello in one line."])


if __name__ == "__main__":
    sys.exit(real_cli() if "--cli" in sys.argv else scripted_session())
