"""Which cloud agent runtime or framework a project uses, and which AgentQila wiring fits it (data table).

This is the detection table `cc init` / `doctor` can read (spec docs/superpowers/specs/2026-11-21-cloud-agent-wiring.md).
It decides nothing about traffic: it only maps what is installed or configured to a documented wiring option and the
one-line snippet that applies it. Every row is data; `detect()` is a find_spec / environment lookup, imports nothing
and never reads a value (only whether a variable is set).

Wiring options (letters match the spec):
  a  embedded SDK in the customer's code or container (`auto_instrument`), needs CC_URL reachable from there
  b  proxy by a base-URL / gateway override
  c  the platform's own gateway, webhook or interceptor calls AgentQila
  d  telemetry import only (not built here)
  e  not wireable: the call happens inside the managed service with no hook

Hooking it in (for the owner of the CLI): `from context_compiler.cloud_wiring import detect`; call `detect()` and print
each row's `name`, `wiring`, `snippet` and `example`.
"""
from __future__ import annotations

import importlib.util
import os
from typing import Callable, Optional

# id, name, packages (all must be importable), env (any of these names set), wiring, snippet, example dir, note
RUNTIMES: tuple = (
    {"id": "agentcore-runtime", "name": "AWS Bedrock AgentCore Runtime (agent code in your container)",
     "packages": ("bedrock_agentcore",), "env": (), "wiring": ("a", "c"),
     "snippet": "from context_compiler.cloud_agentcore import entrypoint; @entrypoint(app)  # instead of @app.entrypoint",
     "example": "examples/aws-agentcore",
     "note": "CC_URL must be reachable from the runtime (PUBLIC network mode, or VPC mode with NAT / private link)"},
    {"id": "agentcore-gateway", "name": "AWS Bedrock AgentCore Gateway (MCP tool calls)",
     "packages": (), "env": (), "wiring": ("c",),
     "snippet": "Lambda handler: from context_compiler.cloud_gateway_hooks import request_interceptor",
     "example": "examples/aws-agentcore",
     "note": "Gateway REQUEST interceptor; guards tools/call only"},
    {"id": "strands", "name": "Strands Agents SDK", "packages": ("strands",), "env": (), "wiring": ("a",),
     "snippet": "from context_compiler.embedded_auto import auto_instrument; cc = auto_instrument(); agent = cc.govern(agent)",
     "example": "examples/aws-agentcore",
     "note": "the default BedrockModel is refused by the Strands adapter; see where-to-run.md section 4"},
    {"id": "google-adk", "name": "Google Agent Development Kit (ADK)", "packages": ("google.adk",), "env": (),
     "wiring": ("a",),
     "snippet": "from context_compiler.embedded_auto import auto_instrument; cc = auto_instrument(); agent = cc.govern(agent)",
     "example": "examples/google-agent-runtime", "note": ""},
    {"id": "google-agent-runtime", "name": "Google Agent Runtime / Vertex AI Agent Engine (managed container)",
     "packages": ("vertexai",), "env": (), "wiring": ("a", "c"),
     "snippet": "pass env_vars={'CC_URL': ...} and secret_env for the credential; call auto_instrument() at import",
     "example": "examples/google-agent-runtime",
     "note": "egress to CC_URL needs a PSC interface or Agent Gateway allow rule when the project restricts egress"},
    {"id": "cloud-run", "name": "Google Cloud Run (container)", "packages": (), "env": ("K_SERVICE",),
     "wiring": ("a", "b"),
     "snippet": "call auto_instrument() at start-up; set CC_URL and a secret-backed CC_CLIENT_SECRET",
     "example": "examples/google-agent-runtime", "note": ""},
    {"id": "gemini-vertex", "name": "Gemini / Vertex AI client (google-genai)", "packages": ("google.genai",),
     "env": ("GOOGLE_GENAI_USE_VERTEXAI",), "wiring": ("a",),
     "snippet": "from context_compiler.embedded_auto import auto_instrument; auto_instrument()  # governs google-genai clients",
     "example": "", "note": "native Google auth signs the call, so the proxy cannot sit in front (where-to-run.md section 4)"},
    {"id": "msaf", "name": "Microsoft Agent Framework", "packages": ("agent_framework",), "env": (),
     "wiring": ("a",),
     "snippet": "from context_compiler.embedded_auto import auto_instrument; cc = auto_instrument(); agent = cc.govern(agent)",
     "example": "examples/azure-foundry", "note": ""},
    {"id": "semantic-kernel", "name": "Semantic Kernel", "packages": ("semantic_kernel",), "env": (),
     "wiring": ("a",),
     "snippet": "from context_compiler.embedded_auto import auto_instrument; cc = auto_instrument(); kernel = cc.govern(kernel)",
     "example": "", "note": "AzureChatCompletion is not governed by the adapter; use the base-URL route"},
    {"id": "autogen", "name": "AutoGen (AgentChat)", "packages": ("autogen_agentchat",), "env": (),
     "wiring": ("a",),
     "snippet": "from context_compiler.embedded_auto import auto_instrument; cc = auto_instrument(); team = cc.govern(team)",
     "example": "", "note": ""},
    {"id": "foundry-agent-service", "name": "Azure AI Foundry Agent Service (managed agents, BYOM)",
     "packages": ("azure.ai.projects",), "env": ("FOUNDRY_PROJECT_ENDPOINT",), "wiring": ("b", "d"),
     "snippet": "create a Foundry Model Gateway connection whose base URL is the AgentQila proxy",
     "example": "examples/azure-foundry",
     "note": "the proxy must be reachable from the managed Agent Service inference plane"},
    {"id": "azure-openai", "name": "Azure OpenAI (openai AzureOpenAI client)", "packages": (),
     "env": ("AZURE_OPENAI_ENDPOINT",), "wiring": ("a", "b"),
     "snippet": "auto_instrument() governs the openai client; or point the base URL at the proxy",
     "example": "examples/azure-foundry", "note": "the azure_openai provider profile is status 'claimed', not live-tested"},
    {"id": "copilot-studio", "name": "Microsoft Copilot Studio (managed agents)", "packages": (), "env": (),
     "wiring": ("c", "e"),
     "snippet": "Security > Threat detection > external provider: URL of the AgentQila webhook",
     "example": "examples/copilot-studio",
     "note": "tool calls only; the model call and the user's prompt are not visible to the webhook"},
    {"id": "bedrock-agents", "name": "Amazon Bedrock Agents (managed orchestration)", "packages": (), "env": (),
     "wiring": ("e",), "snippet": "", "example": "",
     "note": "the orchestration loop and model run inside Bedrock; only action-group Lambdas are yours"},
)


def _has(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError, AttributeError):
        return False


def detect(environ: Optional[dict] = None, has: Optional[Callable[[str], bool]] = None) -> list:
    """The rows of `RUNTIMES` whose packages are all importable or whose environment variable is set, in table order.
    Rows with neither (Gateway, Copilot Studio, Bedrock Agents) are never detected: they have no code in the project."""
    env = os.environ if environ is None else environ
    probe = has or _has
    out = []
    for row in RUNTIMES:
        by_pkg = bool(row["packages"]) and all(probe(m) for m in row["packages"])
        by_env = any(str(env.get(n) or "").strip() for n in row["env"])
        if by_pkg or by_env:
            out.append(dict(row))
    return out


def table() -> list:
    """Every row, for docs and `doctor` listings."""
    return [dict(r) for r in RUNTIMES]


def wiring_for(runtime_id: str) -> tuple:
    for row in RUNTIMES:
        if row["id"] == runtime_id:
            return row["wiring"]
    raise ValueError(f"unknown runtime {runtime_id!r}")
