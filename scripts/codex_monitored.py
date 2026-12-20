"""Start Codex through AgentQila without changing user configuration."""
import argparse
import shutil
import subprocess


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proxy-port", type=int, default=8760)
    parser.add_argument("--api-key", action="store_true", help="Use OPENAI_API_KEY instead of Codex's ChatGPT login")
    args, codex_args = parser.parse_known_args()
    cli = shutil.which("codex")
    if cli is None:
        parser.error("codex is not on PATH")
    provider = ["--disable", "enable_request_compression", "-c", 'model_provider="cc_monitor"',
                "-c", 'model_providers.cc_monitor.name="OpenAI"',
                "-c", f'model_providers.cc_monitor.base_url="http://127.0.0.1:{args.proxy_port}/v1"',
                "-c", 'model_providers.cc_monitor.wire_api="responses"']
    provider += ["-c", 'model_providers.cc_monitor.env_key="OPENAI_API_KEY"' if args.api_key else
                 "model_providers.cc_monitor.requires_openai_auth=true"]
    return subprocess.call([cli, *provider, *codex_args])


if __name__ == "__main__":
    raise SystemExit(main())
