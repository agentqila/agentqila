"""The demo table: one entry per folder under examples/. `kind` picks the runner in harness.py."""
from __future__ import annotations

DEMOS: dict = {}


def _add(name: str, title: str, kind: str = "embedded", live_env: tuple = (), pip: str = "", **extra) -> None:
    DEMOS[name] = {"name": name, "dir": extra.pop("dir", name), "title": title, "kind": kind, "live_env": list(live_env),
                   "pip": pip, **extra}


_add("python-openai", "Plain OpenAI Python client", live_env=("OPENAI_API_KEY",), pip="openai")
_add("python-anthropic", "Plain Anthropic Python client", live_env=("ANTHROPIC_API_KEY",), pip="anthropic")
_add("langgraph", "LangChain / LangGraph agent", live_env=("OPENAI_API_KEY",), pip="langchain langgraph langchain-openai")
_add("autogen", "AutoGen (AgentChat) agent", live_env=("OPENAI_API_KEY",), pip="autogen-agentchat autogen-ext[openai]")
_add("openai-agents", "OpenAI Agents SDK agent", live_env=("OPENAI_API_KEY",), pip="openai-agents")
_add("pydantic-ai", "Pydantic AI agent", live_env=("OPENAI_API_KEY",), pip="pydantic-ai-slim[openai]")
_add("nodejs", "Node.js OpenAI client with the embedded runtime", live_env=("OPENAI_API_KEY",), pip="", interpreter="node",
     script="demo.js")
_add("crewai", "CrewAI crew", live_env=("OPENAI_API_KEY",), pip="crewai")
_add("google-adk", "Google ADK agent", live_env=("OPENAI_API_KEY",), pip="google-adk")
_add("microsoft-agent-framework", "Microsoft Agent Framework agent", live_env=("OPENAI_API_KEY",), pip="agent-framework")
_add("semantic-kernel", "Semantic Kernel", live_env=("OPENAI_API_KEY",), pip="semantic-kernel")
_add("aws-strands", "AWS Strands Agents SDK agent", live_env=("OPENAI_API_KEY",), pip="strands-agents[openai]")
_add("llamaindex", "LlamaIndex FunctionAgent", live_env=("OPENAI_API_KEY",), pip="llama-index-core llama-index-llms-openai")
_add("claude-code", "Claude Code through the proxy", kind="proxy", live_env=("ANTHROPIC_API_KEY",), pip="anthropic",
     client_profile="claude_code", cli_on_live=True, upstream="https://api.anthropic.com")
_add("codex", "Codex through the proxy (OpenAI Responses API)", kind="proxy", live_env=("OPENAI_API_KEY",), pip="openai",
     client_profile="codex", proxy_api="openai", cli_on_live=True, upstream="https://api.openai.com")
_add("hybrid", "Hybrid: embedded agents plus Claude Code through the proxy, one application", kind="hybrid",
     live_env=("ANTHROPIC_API_KEY",), pip="anthropic", proxy_dir="claude-code", client_profile="claude_code",
     upstream="https://api.anthropic.com")


_add("aws-gateway", "AWS AgentCore Gateway REQUEST interceptor", kind="hook", dir="aws-agentcore", script="gateway_demo.py",
     pip="boto3", registered_tools=["mcp:crm"], expect_decisions=2)
_add("copilot-studio", "Microsoft Copilot Studio threat-detection webhook", kind="hook", pip="cryptography",
     registered_tools=["lookup_customers"], expect_decisions=3)


_add("azure-foundry", "Azure Foundry Agent Service: BYOM gateway route through the proxy", kind="proxy", pip="openai",
     proxy_api="openai", proxy_prefix="/openai", upstream="https://api.openai.com", live_env=("OPENAI_API_KEY",),
     client_profile="embedded_sdk")
_add("aws-agentcore", "AWS Bedrock AgentCore Runtime container (served locally in its container shape)", kind="service",
     script="agent.py", ready_path="/ping", invoke_path="/invocations",
     invoke_headers={"X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": "{session}"}, pip="bedrock-agentcore boto3",
     scripted_env={"DEMO_BEDROCK_ENDPOINT": "{url}", "AWS_ACCESS_KEY_ID": "demo-not-a-key", "AWS_SECRET_ACCESS_KEY": "demo-not-a-secret",
                   "AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1", "AWS_EC2_METADATA_DISABLED": "true"})
_add("google-agent-runtime", "Google Cloud Run / Agent Runtime container (served locally in its container shape)", kind="service",
     script="main.py", ready_path="/healthz", invoke_path="/ask", invoke_headers={}, pip="google-genai fastapi uvicorn",
     scripted_env={"DEMO_GEMINI_BASE_URL": "{url}"})


def _service(h, demo, args):
    import service_flow
    return service_flow.run_service(demo, args)


def _hook(h, demo, args):
    import hook_flow
    return hook_flow.run_hook(demo, args)


def _embedded(h, demo, args):
    return h.run_embedded(demo, args)


def _proxy(h, demo, args):
    import proxy_flow
    return proxy_flow.run_proxy(demo, args)


RUNNERS = {"embedded": _embedded, "proxy": _proxy, "hybrid": _proxy, "hook": _hook, "service": _service}


def listing() -> str:
    rows = [f"  {n:<28} {d['kind']:<10} {d['title']}" for n, d in DEMOS.items()]
    return "demos (python examples/run_demo.py <name> [--live]):\n" + "\n".join(rows)
