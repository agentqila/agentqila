"""Copy-paste setup for a registered application (docs/onboarding-agents.md). Presentation only: it fills the server
URL, workspace id, application id and agent ids into fixed snippets. Secrets are never placed in a snippet; they are
named by environment variable and stay in the deployment's secret manager. Decisions (stage, presence, placement)
are made elsewhere (cc-embed `agent_presence`)."""
from __future__ import annotations

import json
from urllib.parse import urlsplit

#: (id, label, language, import line, attach line). `{agent}` is the agent's object, `{rt}` the runtime.
FRAMEWORKS = (
    ("python", "Python (no framework)", "python", "", ""),
    ("langchain", "LangChain / LangGraph", "python",
     "from context_compiler.embedded_langchain import govern_chat_model", "model = govern_chat_model(rt, model)"),
    ("openai_agents", "OpenAI Agents SDK", "python",
     "from context_compiler.embedded_openai_agents import govern_agent", "agent = govern_agent(rt, agent)"),
    ("claude_agent", "Claude Agent SDK", "python",
     "from context_compiler.embedded_claude_agent import govern_options", "options = govern_options(rt, options)"),
    ("strands", "Strands Agents", "python",
     "from context_compiler.embedded_strands import govern_agent", "agent = govern_agent(rt, agent)"),
    ("crewai", "CrewAI", "python", "from context_compiler.embedded_crewai import govern_crew", "crew = govern_crew(rt, crew)"),
    ("llamaindex", "LlamaIndex", "python",
     "from context_compiler.embedded_llamaindex import govern_agent", "agent = govern_agent(rt, agent)"),
    ("pydantic_ai", "Pydantic AI", "python",
     "from context_compiler.embedded_pydantic_ai import govern_agent", "agent = govern_agent(rt, agent)"),
    ("autogen", "AutoGen", "python", "from context_compiler.embedded_autogen import govern_agent", "agent = govern_agent(rt, agent)"),
    ("semantic_kernel", "Semantic Kernel", "python",
     "from context_compiler.embedded_semantic_kernel import govern_kernel", "kernel = govern_kernel(rt, kernel)"),
    ("adk", "Google ADK", "python", "from context_compiler.embedded_adk import govern_agent", "agent = govern_agent(rt, agent)"),
    ("msaf", "Microsoft Agent Framework", "python",
     "from context_compiler.embedded_msaf import govern_agent", "agent = govern_agent(rt, agent)"),
    ("node", "Node.js (no framework)", "node", "", ""),
    ("node_langchain", "LangChain.js", "node",
     "const { governChatModel } = require('context-compiler/embedded/langchain')", "model = await governChatModel(rt, model)"),
    ("node_openai_agents", "OpenAI Agents SDK (JS)", "node",
     "const { governAgent } = require('context-compiler/embedded/openai-agents')", "agent = governAgent(rt, agent)"),
    ("node_claude_agent", "Claude Agent SDK (JS)", "node",
     "const { governOptions } = require('context-compiler/embedded/claude-agent')", "options = await governOptions(rt, options)"),
    ("node_ai_sdk", "Vercel AI SDK", "node",
     "const { governedModel } = require('context-compiler/embedded/ai-sdk')", "model = await governedModel(rt, model)"),
    ("node_strands", "Strands Agents (JS)", "node",
     "const { governAgent } = require('context-compiler/embedded/strands')", "agent = governAgent(rt, agent)"),
)
SECRET_VARS = ("CC_CLIENT_SECRET",)


def _loopback_http(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "http" and (parts.hostname or "") in ("127.0.0.1", "::1", "localhost")


def environment(server_url: str, workspace: str, client_id: str | None = None) -> list:
    """The variables a deployment sets: values for the non-secret ones, a secret-manager reference for the secret."""
    env = [{"name": "CC_URL", "value": server_url, "secret": False},
           {"name": "CC_WORKSPACE", "value": workspace, "secret": False},
           {"name": "CC_CLIENT_ID", "value": client_id or "<client id from 'Issue credential'>", "secret": False},
           {"name": "CC_CLIENT_SECRET", "value": None, "secret": True,
            "note": "shown once when the credential is issued; keep it in your secret manager"}]
    if _loopback_http(server_url):
        env.append({"name": "CC_RUNTIME_ALLOW_LOOPBACK_HTTP", "value": "1", "secret": False,
                    "note": "only because this server is plain http on loopback; https needs nothing"})
    return env


def _python(fw: tuple, agent: str | None) -> str:
    connect = f"rt.connect(agent={json.dumps(agent)})" if agent else "rt.connect()"
    lines = ["from context_compiler.embedded import Runtime"] + ([fw[3]] if fw[3] else []) + [
        "", "rt = Runtime.from_env()          # reads CC_URL, CC_WORKSPACE, CC_CLIENT_ID, CC_CLIENT_SECRET",
        f"settings = {connect}   # registers this instance; heartbeats every 30 s until rt.close()"]
    if fw[4]:
        lines += [fw[4] + "   # attach once, after you build it"]
    else:
        lines += ["with rt.exec_scope(\"agent\", " + json.dumps(agent or "main") + "):",
                  "    verdict = rt.tool_call(\"search_docs\")   # ask before each tool runs",
                  "    if verdict.allowed:",
                  "        ...  # run the tool",
                  "        verdict.attempt.succeeded()"]
    return "\n".join(lines + ["", "rt.close()   # on shutdown: flushes telemetry"])


def _node(fw: tuple, agent: str | None) -> str:
    connect = f"await rt.connect({json.dumps(agent)})" if agent else "await rt.connect()"
    lines = ["const { Runtime } = require('context-compiler/embedded')"] + ([fw[3]] if fw[3] else []) + [
        "", "async function main() {",
        "  const rt = await Runtime.fromEnv()   // reads CC_URL, CC_WORKSPACE, CC_CLIENT_ID, CC_CLIENT_SECRET",
        f"  const settings = {connect}   // registers this instance; heartbeats every 30 s"]
    if fw[4]:
        lines += ["  " + fw[4] + "   // attach once, after you build it"]
    return "\n".join(lines + ["  // ... run the agent ...", "  await rt.close()   // on shutdown: flushes telemetry", "}",
                              "main()"])


def setup(application: dict, workspace: str, server_url: str, *, embedded_permitted: bool) -> dict:
    agents = sorted(application.get("agents") or {}) or [None]
    mode = application.get("integration_mode") or "both"
    out: dict = {"server_url": server_url, "workspace": workspace, "application_id": application["application_id"],
                 "integration_mode": mode, "agents": [a for a in agents if a],
                 "environment": environment(server_url, workspace),
                 "embedded_permitted": embedded_permitted,
                 "frameworks": [{"id": f[0], "label": f[1], "language": f[2]} for f in FRAMEWORKS]}
    if mode != "proxy":
        out["snippets"] = {f[0]: {a or "": (_python if f[2] == "python" else _node)(f, a) for a in agents}
                           for f in FRAMEWORKS}
    if mode != "embedded":
        out["proxy"] = {"token_exchange": f"POST {server_url}/oauth/token  grant_type=client_credentials "
                                          "client_id=$CC_CLIENT_ID client_secret=$CC_CLIENT_SECRET workspace=$CC_WORKSPACE",
                        "header": "X-CC-Token: <access_token from the exchange>",
                        "note": "Proxy traffic proves activity, not that an agent is online."}
    return out
