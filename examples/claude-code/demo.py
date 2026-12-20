"""A Claude Code-style session through the AgentQila proxy. Nothing to import: the proxy does the work.

Claude Code is pointed at the proxy with two environment variables, which is exactly what this script reads:

    ANTHROPIC_BASE_URL=http://127.0.0.1:8760            (the proxy)
    ANTHROPIC_CUSTOM_HEADERS="X-CC-Token: ccwt_..."     (a workspace token; `aq init --proxy` writes both for you)

Two modes:

- default: a scripted CLIENT (the Anthropic SDK with Claude Code's user agent) sends the demo conversation through the
  proxy. This is what `examples/run_demo.py claude-code` runs, so it needs no Claude Code installation and no login.
- `--cli`: runs the real `claude` command (`claude -p ...`) through the proxy. That needs Claude Code installed and your
  own credentials, and it spends money. Use it with `run_demo.py claude-code --live`.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_common"))
from workload import TOOL_PROMPT, drive, lookup_customers  # noqa: E402


def _custom_headers() -> dict:
    out = {}
    for line in (os.environ.get("ANTHROPIC_CUSTOM_HEADERS") or "").splitlines():
        k, _, v = line.partition(":")
        if k.strip():
            out[k.strip()] = v.strip()
    return out


def scripted_session() -> int:
    import anthropic
    client = anthropic.Anthropic(  # reads ANTHROPIC_BASE_URL from the environment, like Claude Code does
        default_headers={"User-Agent": "claude-cli/2.0 (external, cli)", **_custom_headers()})
    tools = [{"name": "lookup_customers", "description": "Look up customers. Returns a JSON list of customer records.",
              "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}]

    def ask(prompt: str) -> str:
        messages = [{"role": "user", "content": prompt}]
        for _ in range(4):
            r = client.messages.create(model=os.environ.get("ANTHROPIC_MODEL", "claude-haiku-4-5"), max_tokens=256,
                                       messages=messages, tools=tools)
            uses = [b for b in r.content if b.type == "tool_use"]
            if not uses:
                return "".join(b.text for b in r.content if b.type == "text")
            messages.append({"role": "assistant", "content": [b.model_dump() for b in r.content]})
            messages.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": u.id,
                                                          "content": lookup_customers(**u.input)} for u in uses]})
        return ""
    return drive(ask)


def real_cli() -> int:
    exe = shutil.which("claude")
    if not exe:
        print("claude is not on PATH: install Claude Code first (https://docs.claude.com/en/docs/claude-code)")
        return 2
    print("running the real Claude Code through the proxy (this spends money on your account)")
    return subprocess.call([exe, "-p", TOOL_PROMPT.replace("lookup_customers tool", "Bash tool to run `echo customers`"),
                            "--max-turns", "3"])


if __name__ == "__main__":
    sys.exit(real_cli() if "--cli" in sys.argv else scripted_session())
