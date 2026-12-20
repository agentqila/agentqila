"""Run a separate Codex monitoring proxy against the configured dashboard database.

DEPRECATED: one proxy now serves Codex through the built-in `codex` client profile (see docs/client-profiles.md).

Usage: python scripts/codex_proxy.py --port 8761
Provider credentials stay in Codex; no user Codex configuration is changed.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import sys


def chatgpt_path(path: str) -> str:
    """Translate only the locally governed API paths to the Codex account backend."""
    if not path.startswith("/v1/"):
        raise ValueError("Codex upstream path must start with /v1/")
    return "/backend-api/codex/" + path[len("/v1/"):]


class ChatGPTConnection:
    """Keep the proxy's normal routing/scanning; translate only at the network boundary."""
    def __init__(self, connection):
        self.connection = connection

    def request(self, method, path, *args, **kwargs):
        self.route = "compact" if path.split("?")[0].endswith("/responses/compact") else "responses"
        return self.connection.request(method, chatgpt_path(path), *args, **kwargs)

    def putrequest(self, method, path, *args, **kwargs):
        self.route = "compact" if path.split("?")[0].endswith("/responses/compact") else "responses"
        return self.connection.putrequest(method, chatgpt_path(path), *args, **kwargs)

    def getresponse(self):
        response = self.connection.getresponse()
        print("Codex upstream:", response.status, self.route, response.getheader("Content-Type"),
              "encoding=" + str(response.getheader("Content-Encoding")), flush=True)
        return response

    def __getattr__(self, name):
        return getattr(self.connection, name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8761)
    parser.add_argument("--upstream", default="https://api.openai.com")
    parser.add_argument("--chatgpt", action="store_true", help="Forward existing Codex ChatGPT sign-in credentials")
    args = parser.parse_args()
    print("DEPRECATED: codex_proxy.py is a legacy second process; use the shared proxy and the codex client profile "
          "(docs/client-profiles.md).", file=sys.stderr, flush=True)
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root / "python"), str(root / "demo")]
    os.environ.update({"CC_PROXY_HOST": "127.0.0.1", "CC_PROXY_PORT": str(args.port),
                       "CC_UPSTREAM": "https://chatgpt.com" if args.chatgpt else args.upstream, "CC_PROXY_STORE_CONTENT": "0",
                       "CC_PROXY_DEBUG_LOG": "0", "CC_PROXY_PROMPT_SCORING": "0",
                       "CC_PROXY_CHECKPOINT": "0", "CC_CORE_STRICT": "1",
                       "CC_MODERATION_FAIL": "closed"})
    if args.chatgpt:
        from context_compiler import provider_profiles
        profile = next(row.copy() for row in provider_profiles.effective()["profiles"] if row["id"] == "openai")
        profile.pop("source", None)
        # overrides the built-in `chatgpt` account backend (S8: refused as a single CC_UPSTREAM) for this legacy
        # process only, as before: same host, family and base path
        profile.update(id="chatgpt", name="Codex ChatGPT account", hosts=["chatgpt.com"],
                       base_path="/backend-api/codex", family="openai_responses")
        audit = provider_profiles.load(json.dumps({"schema": "cc.providers/1", "profiles": [profile]}))
        if not audit.get("ok"):
            raise RuntimeError("Codex ChatGPT provider profile was refused")
    spec = importlib.util.spec_from_file_location("codex_monitor_proxy", root / "proxy" / "cc_proxy.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("AgentQila proxy source is unavailable")
    proxy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(proxy)
    if args.chatgpt:
        connect = proxy._connect
        proxy._connect = lambda: ChatGPTConnection(connect())
    proxy.cc.level = "O0"
    proxy.cc.context_window = 0
    proxy.cc.dedup = False
    proxy.cc.agent_id = "codex"
    print(f"Codex monitoring: http://127.0.0.1:{args.port}/v1; compression O0; content storage off", flush=True)
    proxy.main()


if __name__ == "__main__":
    main()
