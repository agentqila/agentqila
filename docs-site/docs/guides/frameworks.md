# Agent frameworks

Two ways to connect any agent framework:

- **Through the proxy**: point the provider SDK's base URL at the proxy. Works for any language. See
  [Choose a mode](../getting-started/modes.md).
- **Embedded**: one helper call per framework governs every model call the framework makes and checks each tool at the
  moment it runs. Python and Node, shared mode.

One page with the exact snippet per framework, verified by a one-command demo (`python demo/integrate/run_demo.py`):
`docs/integrate-any-framework.md` in the repository.

Runnable demos for every framework below, with real figures read back from the dashboard, are in [Demos](demos.md).

## Supported frameworks (Python)

`context_compiler.embedded_auto` detects what is installed and routes each object to its adapter. These are its
frameworks, with the command that installs the framework itself:

| Framework key | Detected module | Install the framework | Adapter |
|---|---|---|---|
| `langchain` (LangChain and LangGraph) | `langchain`, `langgraph`, `langchain_core` | `pip install langchain langgraph langchain-openai` | `context_compiler.embedded_langchain` |
| `crewai` | `crewai` | `pip install crewai` | `context_compiler.embedded_crewai` |
| `autogen` | `autogen_agentchat` | `pip install autogen-agentchat autogen-ext[openai]` | `context_compiler.embedded_autogen` |
| `adk` (Google ADK) | `google.adk` | `pip install google-adk` | `context_compiler.embedded_adk` |
| `semantic-kernel` | `semantic_kernel` | `pip install semantic-kernel` | `context_compiler.embedded_semantic_kernel` |
| `openai-agents` | `agents`, `openai` | `pip install openai-agents` | `context_compiler.embedded_openai_agents` |
| `strands` | `strands` | `pip install strands-agents` | `context_compiler.embedded_strands` |
| `msaf` (Microsoft Agent Framework) | `agent_framework` | `pip install agent-framework` | `context_compiler.embedded_msaf` |
| `pydantic-ai` | `pydantic_ai` | `pip install pydantic-ai-slim` | `context_compiler.embedded_pydantic_ai` |
| `llamaindex` | `llama_index.core` | `pip install llama-index-core llama-index-llms-openai` | `context_compiler.embedded_llamaindex` |
| `claude-agent` (Claude Agent SDK) | `claude_agent_sdk` | `pip install claude-agent-sdk` | `context_compiler.embedded_claude_agent` |

Node covers LangChain, the OpenAI Agents SDK, the Claude Agent SDK, Strands and the Vercel AI SDK.

## Use it

```python
from context_compiler.embedded_auto import auto_instrument, installed

print(installed())                 # which frameworks are present, and the pip command for each
ai = auto_instrument()             # detect them and apply every process-wide hook
agent = ai.govern(my_agent)        # govern one agent, crew, team, kernel or chat model
```

`auto_instrument` takes the runtime from `Runtime.from_env()` (`CC_URL` plus a credential). In local mode it is a
passthrough. An installed framework with no adapter is listed in `ai.not_wired`.

## Limits worth knowing

- Each adapter accepts specific model clients. Anything else is refused with `unsupported_client` rather than passed
  ungoverned. For example, Strands' default `BedrockModel` is refused: pass an explicit Anthropic or OpenAI model.
- The middleware governs applications you own. It does not defend against the application's own code; for that, use the
  proxy and give the application no provider key.
- Bedrock, Vertex and Azure sign requests with provider-specific schemes that a proxy would break; see
  `docs/providers.md` in the repository for what each path supports.

Full per-framework notes are in `docs/framework-middleware.md` and `docs/where-to-run.md` in the repository.
