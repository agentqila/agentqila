# Framework middleware: governing agent frameworks with the embedded SDK

An agent framework builds its own model clients, runs its own tool loop and retries on its own. The embedded SDK
([embedded-sdk.md](embedded-sdk.md)) governs a client you hand it; the framework middleware is the one documented call
per framework that does that for every model call the framework makes, and adds a check at the moment each tool runs.
The decisions are the Rust core's and the same as the proxy's and `rt.wrap`'s; the middleware only puts them in the
framework's own extension points. Records are content-free (see [Records](#records)).

Shared mode only. In local mode (`Runtime.from_env()` answers `None`, `Runtime.fromEnv()` answers `null`) every helper
returns the framework object unchanged and nothing is created, so the same application code runs in both modes (see
[Local mode](#local-mode)).

**Read [What cannot be governed](#what-cannot-be-governed-3b) before you rely on this.** The middleware is for
applications you own; it does not defend against the application's own code (the proxy does that).

## What is covered

| Framework | Python | Node |
|---|---|---|
| LangChain v1 + LangGraph | `context_compiler.embedded_langchain` | `context-compiler/embedded/langchain` |
| OpenAI Agents SDK | `context_compiler.embedded_openai_agents` | `context-compiler/embedded/openai-agents` |
| Claude Agent SDK | `context_compiler.embedded_claude_agent` | `context-compiler/embedded/claude-agent` |
| Vercel AI SDK | n/a | `context-compiler/embedded/ai-sdk` |
| Strands Agents | `context_compiler.embedded_strands` | `context-compiler/embedded/strands` |
| CrewAI | `context_compiler.embedded_crewai` | n/a |
| AutoGen | `context_compiler.embedded_autogen` | n/a |
| Google ADK | `context_compiler.embedded_adk` | n/a |
| Semantic Kernel | `context_compiler.embedded_semantic_kernel` | n/a |

Thirteen integrations: Python 8, Node 5 (the Claude Agent SDK and Strands are one framework each in both languages). Pydantic AI and Mastra
have a model-only recipe, LlamaIndex a recipe through `context_compiler.auto` (see [Recipes](#recipes-model-calls-only)).
Everything else is not covered: use the proxy, or `rt.wrap` on the model client.

Install the framework yourself, plus the extra that records the tested lower bounds (the base install gains no
dependency: `dependencies` stays `["pyyaml>=6.0"]`):

```
pip install "agentqila[embedded-langchain]"        # also embedded-openai-agents, embedded-claude-agent, embedded-strands
npm install context-compiler langchain @langchain/anthropic   # frameworks are optional peer dependencies
```

Every framework import is lazy: installing AgentQila never pulls a framework; the framework is imported when you
first call a helper.

## Common behaviour

These hold for every integration.

- **Model calls.** The framework's own provider client becomes a governed client (`rt.wrap`, or a governed `fetch` for the
  AI SDK, or the relay for the Claude CLI). Sync, async, streamed or not, and calls the framework adds itself
  (summarisation, structured-output retries, subagents, fallbacks) all pass through it. Before each call the middleware
  also checks that the client it is about to use is governed by this runtime and refuses `model_ungoverned` (400) if
  the model was swapped for one that is not.
- **Tool calls.** Just before a tool executes, the middleware asks the core (`rt.tool_call(name)`, Node
  `rt.toolCall(name)`) whether it may run, under the same grants, delegation chain and asset rules as the request and
  reply gates. This catches calls no model reply carried: graph-issued calls, resumed (human-in-the-loop) calls and
  calls whose grant was revoked between the model's proposal and the execution. It uses the bundle held now. One
  content-free record (`direction: execute`) is queued per check. A tool whose verdict cannot be computed
  (`policy_unavailable`, `invalid_bundle`, `embedded_not_permitted`, `acting_required`) does not run; the run then ends
  at its next model call, which the runtime refuses for the same reason.
- **Tool keys** are the names the model sees. An MCP tool is keyed `mcp__<server>__<tool>` where the framework knows the
  server (see each section); otherwise the plain name. A name that is not a valid key is withheld (`invalid_tool`).
- **Refused tool, as the framework expects a blocked tool to look.** The model gets an error result whose text is
  `AgentQila refused this tool call (<code>).` (the code only, never content) and the run continues. Pass
  `on_tool_refused="raise"` (`onToolRefused: 'raise'`) to raise instead; each section says what is raised.
- **Refused model call.** A `Refused` (Python) or `RefusedError` (Node) before any provider request. For a wrapped
  client it is also the provider SDK's own status error (`anthropic.PermissionDeniedError`, `openai.BadRequestError`,
  ...) so the framework's own error handling sees an ordinary provider error. It carries the code (`.code`).
- **One framework invocation is one run.** A run id (`fw_` + 32 hex) is minted per top-level invocation and shared by
  every model call and tool check inside it, including subagents, handoffs and subgraphs, so the guard's per-run turn
  counting and runaway checks span the agent loop and the run list shows one row per agent run. A new invocation is a new
  run, and so is a resume after an approval in the OpenAI Agents and Strands integrations; LangChain keeps its run across
  a resume (state key `cc_run_id`).
- **Conversation.** The conversation id is a keyed digest of the framework's own thread id (LangGraph
  `configurable.thread_id`, OpenAI Agents `session` / `conversation_id`, the Claude CLI's `session_id`, the Strands
  session manager's id, the AI SDK's caller-supplied `thread`), computed in the Rust core so both languages agree. The
  thread id itself is never uploaded. The digest key is the install's vault key when configured, else a random key per
  runtime (then a conversation is per process). An explicit `conversation=` overrides.
- **Identity.** See [Identity and runs](#identity-and-runs-all-frameworks).
- **Streaming and retries.** See [Streaming and retries](#streaming-and-retries-all-frameworks).

### Identity and runs (all frameworks)

Every helper takes `user_token=` and `project=` (Node `userToken`, `project`), and most read the same fields per run from
the framework's own run context:

| Framework | Per-run source | Default key |
|---|---|---|
| LangChain / LangGraph | `runtime.context["cc"]` (JS: `runtime.context.cc`, needs `contextSchema` to allow it) | `context_key="cc"` / `contextKey` |
| OpenAI Agents | `RunContextWrapper.context["cc"]` (`context: { cc: {...} }` in JS) | `cc` |
| Strands | `invocation_state["cc"]` | `cc` |
| Vercel AI SDK | `providerOptions.cc` (not uploaded; providers ignore it), `experimental_context.cc` for tools | `contextKey: 'cc'` |
| Claude Agent SDK | arguments to `governed_query` / `govern_options` only | n/a |

The mapping holds `user_token`, `project`, `conversation` and `thread`.

The binding is entered **at the call site** (around the model call and around the tool check), because
`contextvars` / `AsyncLocalStorage` set by the caller do not survive every framework's thread pool. The closest binding
wins over an outer `rt.acting_as(...)`. Python also accepts the runtime's own `acting_as(user_token=, project=, run=,
conversation=)` and Node `actingAs({ userToken, project, run, conversation }, fn)` for code that is not behind a helper;
`run` and `conversation` are ids of 1 to 128 and 1 to 64 characters of `[A-Za-z0-9_.:-]`.

**A person is never silently lost.** Losing the person would fall back to the application's own principal, whose rights
can be wider than the person's: a silent widening and a misattribution. So when a helper is given a person (a static
`user_token`, or a per-run context that carries one), its clients are set to `require_acting` (Node `requireActing`):
any model call or tool check with no person in scope is refused `acting_required` (403) and nothing is sent. The setting
is sticky for the life of the client. An app-only agent (no token anywhere) works with the default context key and acts
as the application's principal.

### Streaming and retries (all frameworks)

- Streams are the governed client's stream. Tool-use withholding and reply moderation hold blocks exactly as for
  `rt.wrap` (the Python corpus compares the frames against a reference loop). A stream withheld or moderated by the core
  does not raise: for an Anthropic reply the core replaces the rest with its notice and records
  `reply_moderation: blocked`; OpenAI chat has no reply moderation, as in the proxy. A withheld tool call in a stream is
  recorded `direction: stream`. An abandoned stream closes the call (its usage is recorded `partial`).
- **A refused call is attempted once.** The governed transport answers a refusal with `x-should-retry: false`, which the
  provider SDKs honour. In Node, `rt.fetch` and the LangChain.js and OpenAI Agents JS clients also show a refused 408,
  429 or 5xx as 403 with the real status in `x-cc-refused-status`, because their callers retry on status. The provider
  SDKs, LangChain, LangChain.js and the AI SDK were each pinned with default retries: one attempt, zero provider
  requests.
- **Framework retry layers can re-ask** (LangChain `ModelRetryMiddleware`, `with_retry`, Strands' throttle retry, the
  Claude CLI's own retry). Each re-ask is governed again and refused again (recorded each time); nothing is ever sent
  because of a retry. Only noise depends on retry settings, never safety. Where a framework takes a predicate, use the
  helper that excludes refusals: LangChain `governed_retry()`. LangChain's default `ModelRetryMiddleware` retries 429 and
  5xx refusals (`policy_unavailable`, `records_backpressure`) but not 400 or 403 ones.
- Python OpenAI streams read to the end record usage with `partial=true` although the counts are right (a known cosmetic
  flag, not fixed in this release).

## LangChain v1 and LangGraph

### Python

```python
from langchain.agents import create_agent
from langchain_anthropic import ChatAnthropic
from context_compiler.embedded import Runtime
from context_compiler.embedded_langchain import GovernedMiddleware, govern_chat_model, governed_tool_node

rt = Runtime.from_env()                       # None in local mode
model = govern_chat_model(rt, ChatAnthropic(model="claude-haiku-4-5"))     # or ChatOpenAI(...)
agent = create_agent(model, tools, middleware=[..., GovernedMiddleware(rt, user_token=tok, project="prj_...")])
agent.invoke({"messages": [...]}, config={"configurable": {"thread_id": "t1"}})

# a hand-built graph: the tool node checks every execution
builder.add_node("tools", governed_tool_node(rt, tools, user_token=tok))
```

- `govern_chat_model` makes the model's own provider clients (`ChatAnthropic._client` / `_async_client`,
  `ChatOpenAI.root_client` / `root_async_client`) governed, in place, and gives the model its own HTTP client first (LangChain
  otherwise hands every model with the same base URL one cached client, so governing one would silently govern, and
  hide the ungoverned state of, its siblings). Any other chat model class and `ChatOpenAI(use_responses_api=True)` are
  refused `unsupported_client` at attach. `use_responses_api=None` is pinned to chat completions; flipped later it is
  refused per call.
- **Put `GovernedMiddleware` last in `middleware=[...]`.** LangChain makes the first middleware the outermost layer, so
  only the innermost one sees the model and tool a request finally goes to (`request.override(model=...)`, a fallback).
  Placed first it cannot see an inner swap. A middleware that makes model calls of its own outside `wrap_model_call`
  (summarisation in `before_model`, for example) needs `govern_chat_model` on that model and an outer `rt.acting_as(...)`.
- Run: `before_agent` mints `cc_run_id` into state every time it runs; it does not run on a resume, so a resumed thread
  keeps its run and a new invocation on the same thread is a new run. Conversation: `configurable.thread_id`.
- Tool refusal: the model gets a `ToolMessage(status="error")` naming the code. With `on_tool_refused="raise"` a
  `ToolRefused` (a `Refused` and a `ToolException`) is raised; the `ToolNode` re-raises it unless `handle_tool_errors` is
  set, in which case it becomes an error `ToolMessage` (the tool still does not run).
- Refusal errors: `langchain-anthropic` / `langchain-openai` 1.7 re-raise every SDK status error as their own
  subclass, which drops the refusal marker. The middleware re-tags what it raises; a model called outside the middleware
  raises the plain LangChain class and `embedded_langchain.refusal_of(exc)` finds the refusal behind it.
- MCP: tools are keyed by `metadata["server_name"]` when present (`langchain-mcp-adapters`); this metadata was not
  verified against the adapters package, which was not installed in the test environment.
- `governed_tool_node` is for graphs without `create_agent` and for graph code that runs tools with no model reply. Its
  run is the state's `cc_run_id`, else `configurable.cc_run_id`, else the enclosing `acting_as` run.
- An explicit `streaming=False` on a chat model turns LangGraph's messages streaming off; that is LangChain's behaviour.

### Node

```js
const { createAgent } = require('langchain')
const { ChatAnthropic } = require('@langchain/anthropic')
const { Runtime } = require('context-compiler/embedded')
const { governChatModel, governedMiddleware, governTools } = require('context-compiler/embedded/langchain')

const rt = await Runtime.fromEnv()            // null in local mode
const model = governChatModel(rt, new ChatAnthropic({ model: 'claude-haiku-4-5' }))   // or ChatOpenAI
const agent = createAgent({ model, tools, middleware: [/* ... */ governedMiddleware(rt, { userToken, project })] })
await agent.invoke({ messages }, { configurable: { thread_id: 't1' } })
// graphs without the middleware: const governed = governTools(rt, tools, { userToken })
```

- Models are governed by wrapping the constructed SDK clients with `rt.wrap(..., { nonRetryable: true })` (LangChain.js'
  own caller retries every status except 400 to 409 and 413, up to 6 times, so a refused 429 or 5xx would otherwise be
  re-asked). `ChatAnthropic` is governed through a wrapped `createClient`; `ChatOpenAI` through its client and its
  `completions` / `responses` delegates; the copy `withConfig` / `bindTools` makes is governed too.
- `governedMiddleware` goes last, as in Python. `beforeAgent` returns `{ cc_run_id }` on every start (it is also visible
  in the result and checkpointed); a resume keeps the run.
- `createAgent` wraps whatever a middleware throws in a `MiddlewareError`; the refusal is its `cause`.
  `refusalOf(err)` walks `cause`. A direct `model.invoke` raises the provider SDK's error (also a `RefusedError`).
- `governTools` patches each tool's `invoke` (what `ToolNode` calls): a tool call is answered with
  `ToolMessage(status: 'error')`; a plain argument `invoke` of a refused tool throws `RefusedError` (an output string would
  look like a result). The deprecated `tool.call()` is not wrapped.
- Refused at attach: any other model class (matched by `lc_name()`), `useResponsesApi`, an `_useResponsesApi()`-preferring
  model, built-in tools in `request.tools`.

## OpenAI Agents SDK

### Python

```python
import agents
from agents import Agent
from context_compiler.embedded import Runtime
from context_compiler.embedded_openai_agents import cc_runner, govern_agent

agents.set_default_openai_api("chat_completions")      # required: the SDK's own default is the Responses API
rt = Runtime.from_env()
agent = govern_agent(rt, Agent(name="a", model="gpt-4o", tools=[...], handoffs=[...]))
result = await cc_runner.run(rt, agent, "hello", user_token=tok, project="prj_...")    # run_sync, run_streamed
```

- `GovernedModelProvider(rt, client=None)` is the `ModelProvider` the runner forces: `OpenAIChatCompletionsModel` over a
  governed `AsyncOpenAI`. It never builds a Responses model and refuses names routed to other libraries (`litellm/`,
  `any-llm/`).
- `govern_agent` walks the agent graph (handoffs, `as_tool` agents), validates all of it, and only then appends a tool
  input guardrail to every `FunctionTool` and every MCP server. It refuses `unsupported_client` for Responses models,
  hosted and other non-function tools (`ShellTool`, `ComputerTool`, ...), a Responses or websocket process default, and
  `model_ungoverned` for a model that is not the provider's. Because the SDK's process default is the Responses API,
  call `agents.set_default_openai_api("chat_completions")` first; otherwise attach is refused.
- `cc_runner` re-runs the idempotent `govern_agent` on every call (a tool or model added since is caught before the
  run), mints a run, enters the binding, forces `run_config.model_provider` and sets
  `pre_approval_tool_input_guardrails=True`. Each call is its own run, so an approval resume (a second call with the
  `RunState`) is a new run in the same conversation. Conversation: `conversation=`, else the digest of `session.session_id` /
  `conversation_id`.
- A tool call whose `run_config.model_provider` is not this runtime's (a plain `Runner` run of a governed agent) is refused
  `model_ungoverned`: its model calls would not be governed, so its tools do not run either.
- Tool refusal: `reject_content(REFUSAL_TEXT)` (the model gets the text). `on_tool_refused="raise"`:
  `ToolInputGuardrailTripwireTriggered`. With pre-approval checks a call that needs approval is checked when proposed and
  again after approval, so a revoked grant gives two `execute` records (`allowed`, then `withheld`); the tool never runs.
- MCP tools are keyed `mcp__<server.name>__<tool>`.
- Raises `openai.*Error` (also `Refused`) out of `Runner.run`.
- **Limits:** `as_tool` agents are reached through the SDK's private `FunctionTool._agent_instance` (missing:
  `unsupported_framework_version`). An `as_tool(run_config=...)` nested run with its own config makes its model calls
  outside the governed provider (ungoverned in Python; its tools are refused). A model swapped *during* a run by a hook
  assigning `agent.model` is not seen until the next `cc_runner` call. Handoffs have no execute hook (3b item 4).

### Node

```js
const { Runtime } = require('context-compiler/embedded')
const { governAgent, ccRunner, agentAsTool } = require('context-compiler/embedded/openai-agents')

const rt = await Runtime.fromEnv()
const agent = governAgent(rt, new Agent({ name: 'a', model: 'gpt-4o', tools, handoffs }))
const result = await ccRunner.run(rt, agent, 'hello', { userToken, project })    // ccRunner.runStreamed(...)
```

- The provider is passed per run (`new Runner({ modelProvider })`), not through the process global
  `setDefaultOpenAIClient`. The JS process default cannot be read, so it is not refused; a Responses model *object* is
  `unsupported_client`. `run` never streams and `runStreamed` always does.
- The SDK keeps `asTool` agents in a private registry, so use this module's `agentAsTool(agent, options)`; an `asTool`
  tool made any other way is `unsupported_client`, as is every non-`function` tool type. An
  `agentAsTool(..., { runConfig: { modelProvider } })` that is not ours is refused at attach.
- A tool call outside a `ccRunner` run of this runtime is refused `model_ungoverned` (tracked by `AsyncLocalStorage`).
- JS MCP tools reach the model under their bare names, so the request and reply gates cannot see the server; the execute
  check keys them `mcp__<server>__<tool>`. MCP tool-name overrides on collisions are not followed.
- `onToolRefused: 'raise'`: the SDK wraps the tripwire in a `ToolCallError` whose `.error` is the
  `ToolInputGuardrailTripwireTriggered`.

## Claude Agent SDK

The agent loop runs in the Claude Code CLI subprocess, so there is no in-process client to wrap. Model calls go through a
**loopback relay** in your process; tool calls are checked by a `PreToolUse` hook that runs in your process.

### Python

```python
from claude_agent_sdk import ClaudeAgentOptions
from context_compiler.embedded import Runtime
from context_compiler.embedded_claude_agent import GovernedClaudeSDKClient, governed_query

rt = Runtime.from_env()
async for msg in governed_query(rt, prompt="...", options=ClaudeAgentOptions(...), user_token=tok):
    ...
async with GovernedClaudeSDKClient(rt, ClaudeAgentOptions(...), user_token=tok) as client:
    await client.query("...")
    async for msg in client.receive_response(): ...
# lower level: go = govern_options(rt, options, user_token=tok); pass go.options to claude_agent_sdk.query; go.close()
```

### TypeScript

```js
const { Runtime } = require('context-compiler/embedded')
const { governedQuery, governOptions } = require('context-compiler/embedded/claude-agent')
const rt = await Runtime.fromEnv()
for await (const msg of governedQuery(rt, { prompt: '...', options, userToken })) { /* ... */ }
// lower level: const go = await governOptions(rt, options, { userToken }); query({ prompt, options: go.options }); await go.close()
```

How it works and what it asks of you:

- **The relay** binds `127.0.0.1` on an ephemeral port (not configurable) and serves
  `http://127.0.0.1:<port>/<capability>`; that URL becomes the CLI's `ANTHROPIC_BASE_URL`. The CLI keeps its own key and
  the relay forwards to your real Anthropic base URL (the process's `ANTHROPIC_BASE_URL`, else the public API). Only
  `POST /v1/messages` and `/v1/messages/count_tokens` are forwarded; everything else is `unsupported_path`. Threat model:
  [security.md](security.md#framework-middleware-and-the-loopback-relay).
- **Refused at attach** (also a `ClaudeSDKError` in Python): `ANTHROPIC_BASE_URL` in `options.env`, inline `settings`
  with a base URL / provider switch / `apiKeyHelper`, an upstream that is one of the install's proxy URLs
  (`embedded_behind_proxy`), a custom `transport` (Python) or `spawnClaudeCodeProcess` (TS), which cannot be given the
  relay. Bedrock, Vertex, Foundry, Mantle and gateway switches in the environment are emptied (the CLI would otherwise
  leave the relay), as is `ANTHROPIC_UNIX_SOCKET`.
- **The CLI is asked to be quiet.** Unless you set it yourself, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` is set in the
  CLI's environment. It removes the CLI's direct connections (telemetry, update and policy checks), which are not model
  calls and would leave the process unobserved, and the CLI's session-title model call, which would blur the detection
  arithmetic below. It changes CLI behaviour (no telemetry, no title, no auto-update); you can override it.
- **Detection, not prevention.** A CLI can still be pointed around the relay by settings files on disk
  (`setting_sources`) or an `apiKeyHelper`; those files are not read. After each turn the governed iterator compares the
  `ResultMessage` usage (input + output tokens; cache tokens are separate keys and excluded) with the tokens the relay
  governed for that session. Any excess raises `ungoverned_calls_detected` (400; in Python a `ClaudeSDKError` that is also
  a `Refused`) instead of the result. Then calls the runtime refused during the turn raise with the relay's code and
  status. The comparison waits up to 2 s for the relay to have counted the last call. With side calls on (the quiet
  default overridden), an ungoverned call smaller than the governed side calls would be hidden, which is why quiet is the
  default. Run everything with `setting_sources=[]` if you want settings files out of the picture.
- **Tool hook.** A `PreToolUse` hook with no matcher is appended after your own hooks, for every tool (`Bash`, `Write`, ...
  and `mcp__server__tool`; subagent calls too). It answers `{}` (no decision) for an allowed tool and never an explicit
  `allow`, so it cannot widen what your own hooks and permission rules decide. A refusal is
  `permissionDecision: "deny"` with `REFUSAL_TEXT`. A verdict that cannot be had, and `on_tool_refused="raise"`, also stop
  the run (`continue: false`); with `raise` the governed iterator raises the tool's refusal at the result. An exception
  inside the hook is a denial that stops the run.
- **Keys** are the CLI's tool names, decided exactly as the request and reply gates key them. With `Bash` withheld the
  first request carries no `Bash` tool; a `Bash` the model proposes anyway is replaced by the reply gate and never
  reaches the CLI.
- **Run and conversation.** One run per `query()` (Python client) or per `governedQuery` call. The CLI session id is the
  conversation (digest, known before the first model call: a fresh UUID is set unless you resume or continue;
  `continue_conversation` waits for the `init` message, so its first call may carry no conversation). A resumed session
  (new id from the CLI) continues the conversation of the one it resumes.
- Local mode: options come back unchanged and `governed_query` is the plain `query`.
- Not tested: a CLI signed in with a claude.ai account (the OAuth bearer is forwarded as is) and subagent tool calls with a
  real subagent. The TypeScript SDK is not in the Node cross-framework corpus; its real-CLI suite
  (`sdk/nodejs/test/frameworks/claude-agent.test.mjs`) is its measure.

## Vercel AI SDK (Node)

```js
const { generateText } = require('ai')               // ESM only; the glue import()s it from your node_modules
const { Runtime } = require('context-compiler/embedded')
const { governedAnthropic, governedOpenAI, governedModel, governTools } = require('context-compiler/embedded/ai-sdk')

const rt = await Runtime.fromEnv()
const anthropic = await governedAnthropic(rt)         // createAnthropic({ fetch: rt.fetch('anthropic') })
const model = await governedModel(rt, anthropic('claude-haiku-4-5'), { userToken, project, thread: 'conv-1' })
const result = await generateText({ model, tools: governTools(rt, tools), prompt: '...' })
```

- `governedAnthropic`, `governedOpenAI` and `governedModel` are async (the packages are ESM); `governTools` is sync. `governedOpenAI(rt)` returns a frozen,
  non-callable object with `chat` / `languageModel` (chat completions) only; the default `openai(id)` and
  `.responses(...)` are the Responses API and are refused.
- `governedModel` refuses `unsupported_client` an OpenAI model whose provider is not `<name>.chat`, and
  `model_ungoverned` a string id, a model of an ungoverned provider or another runtime's, or one whose `config.fetch` was
  swapped after attach (checked per call). Apply it to the model the provider made, before any other wrapping.
- **A refusal is thrown from `fetch`** as `RefusedError` with its real status, not returned as a 4xx/5xx `Response`, so
  the SDK's retry loop (which retries only retryable `APICallError`s) makes one attempt.
- Runs: one per `generateText` / `streamText`. The SDK gives no call id, so a step whose prompt ends in a user (or
  system) message starts a run and a step that continues a prompt this process saw (the previous step's prompt is a
  prefix, at most 6 messages back) keeps it, including an approval resumed in a later `generateText`. This compares local
  SHA-256 hashes of messages kept in a 4096-entry map and never uploaded; a restart or eviction starts a new run (a
  limit). `binding.run` overrides.
- Tools: `governTools` returns a new object with copies of the tools; the person, project, conversation and run of a tool
  call are those of the model call that proposed it (looked up by `toolCallId`, 4096 entries), unless the tool binding
  or `experimental_context.cc` gives its own. A refusal throws `RefusedError` with the code-only text, which the SDK turns
  into a `tool-error`. MCP server names are not known to the AI SDK's tool objects; tools are decided under their bare
  map key.
- Once a binding with a person is used, the provider's `fetch` becomes `requireActing`, so the provider model used
  directly afterwards, or a call with no person, is refused `acting_required`.
- The middleware spec is chosen from the installed `@ai-sdk/provider` major: 4 is `v4` (ai 7), 3 is `v3` (ai 6). Only
  `v4` is tested, and **`ai` 6 is not supported** (see [Supported versions](#supported-versions)).

## Strands Agents (Python)

```python
from strands import Agent
from strands.models.anthropic import AnthropicModel
from context_compiler.embedded import Runtime
from context_compiler.embedded_strands import govern_agent, govern_multi_agent

rt = Runtime.from_env()
agent = govern_agent(rt, Agent(model=AnthropicModel(model_id="claude-haiku-4-5", max_tokens=1024), tools=[...]),
                     user_token=tok, project="prj_...", mcp_servers={mcp_client: "files"})
result = agent("hello")                     # or await agent.invoke_async(...) / stream_async(...)
```

- Only `AnthropicModel` and `OpenAIModel`, as exact types, are accepted: `BedrockModel` (Strands' default), `LiteLLMModel`
  (which subclasses `OpenAIModel` and routes through litellm), Ollama, the Responses model and OpenAI-on-Bedrock are
  `unsupported_client`, with the error naming the two governed classes. Pass an explicit model; the default is Bedrock.
- The model's client is governed in place and `agent.model` (and a separate `agent.aux_model`) becomes a delegating
  `GovernedModel`, whose `stream` enters the binding inside the generator because `Agent.__call__` runs its loop in a
  thread that did not copy your context. A model swapped in later is refused `model_ungoverned` before any call.
  Agents reachable as tools (`as_tool`) and a summarizing conversation manager's own agent are governed with it.
- Tool check: a `BeforeToolCallEvent` hook registered last (after interventions and your hooks, so none can lift a refusal)
  sets `cancel_tool = REFUSAL_TEXT`, so the model gets an error tool result and the run continues. Direct
  `agent.tool.<name>(...)` calls are governed too (no invocation, so no run id). With `on_tool_refused="raise"` a hook
  exception propagates wrapped in Strands' `EventLoopException`; `embedded_strands.refusal_of(err)` finds the `Refused`.
- Runs: one per invocation; a sub-agent, graph or swarm node invocation inside it shares the caller's run, and an
  interrupt resume is a new run (with two `execute` records for a revoked grant: the check runs before the interrupt
  too). `govern_multi_agent(rt, graph_or_swarm, ...)` governs every node agent in one run per graph invocation; a
  `Swarm`'s `handoff_to_agent` tool is checked like any tool, so a workspace that withholds it stops the swarm.
- Identity is per agent; per invocation `invocation_state["cc"]` overrides without sticking. Conversation: `conversation=`,
  else the digest of the session manager's `session_id`, else none (never Strands' random 8-hex id).
- MCP: the server name is only known to you, so pass `mcp_servers={MCPClient: "files"}`; that client's tools are keyed
  `mcp__files__<tool>`. Unnamed clients' tools are decided by the name the model sees. A stand-in client with the real
  `MCPAgentTool` was tested, not a live `MCPClient`.
- Retries: a refused 429 comes out of `GovernedModel.stream` as the provider error (also the `Refused`) instead of
  `ModelThrottledException`, so Strands' retry strategy does not sleep on it.
- Not covered: Strands `middleware` that substitutes a tool after the hook, and the bidirectional `BidiAgent`.

## CrewAI (Python)

```python
from crewai import Agent, Crew, Task
from crewai.llms.providers.anthropic.completion import AnthropicCompletion   # LLM("anthropic/<model>") builds it
from context_compiler.embedded import Runtime
from context_compiler.embedded_crewai import govern_crew

rt = Runtime.from_env()
llm = AnthropicCompletion(model="claude-haiku-4-5", max_tokens=1024)
crew = govern_crew(rt, Crew(agents=[Agent(role="...", goal="...", backstory="...", llm=llm, tools=[...])],
                            tasks=[Task(...)]), user_token=tok, project="prj_...", conversation=None)
result = crew.kickoff(inputs={...})          # or kickoff_async / akickoff / kickoff_for_each
```

- Models: CrewAI builds `LLM("anthropic/...")` and `LLM("openai/...")` as the native `AnthropicCompletion` and
  `OpenAICompletion`, each holding one sync and one async provider SDK client. Exactly those two classes are accepted
  (`OpenAICompletion` only with `api="completions"`); both clients are governed in place. Everything else, including the
  litellm fallback `LLM`, Azure, Bedrock, Gemini, the OpenAI-compatible families (DeepSeek, OpenRouter, Ollama, ...), the
  Responses API and subclasses, is `unsupported_client`, naming the two governed classes. Every model the crew can call
  is checked: agents, the manager agent and `manager_llm`, `function_calling_llm`, `planning_llm`, `chat_llm`, an
  agent's `planning_config.llm`. A model name where an object is needed (`manager_llm="gpt-4o"`, `planning=True` without
  a `planning_llm`) is refused, because CrewAI would build an ungoverned LLM from it at kickoff. Build the LLM objects
  yourself, with their API key set before `govern_crew` (a key missing at construction defers the client; it is built
  at attach and refused if it cannot be).
- Each governed crew needs its own LLM objects: an LLM already governed for another `govern_crew` call is refused, so a
  second person's binding can never silently reuse the first's.
- Tool check: CrewAI's `pre_tool_call` interception point runs before every tool execution on every path (native
  function calling, the ReAct text loop, async, delegation tools, MCP tools). A hook registered last asks the core; a
  withheld tool is aborted (`HookAborted`), never runs, and the `post_tool_call` hook replaces CrewAI's "blocked by hook"
  text with `AgentQila refused this tool call (<code>).`, so the model gets a tool result and the run continues.
  A tool that cannot be checked never runs: CrewAI swallows every other exception a hook raises (fail-open), so the hook
  turns any error into an abort. The hooks are registered again on every `govern_crew`, after your own hooks.
- Tool keys: the model-facing tool name (CrewAI's sanitized name, lower case with underscores); an MCP tool
  (`MCPNativeTool`, `MCPToolWrapper`) is keyed `mcp__<server>__<tool>` from the server name and tool name CrewAI itself
  holds, so no `mcp_servers=` mapping is needed (a stand-in subclass of the real `MCPNativeTool` was tested, not a live
  MCP server).
- Runs: `execution_start` / `execution_end` fire exactly once around every kickoff (also async, streaming and the copies
  `kickoff_for_each` makes), the start hook mints the run id and enters `rt.acting_as(person, project, run,
  conversation)`, and CrewAI copies the context into its threads and tasks, so every model call and tool check of the
  kickoff runs inside it. One kickoff = one run; the next is a new run. Copies are recognised as governed through their
  LLMs' shared clients. A governed agent's tools used outside a crew kickoff (`agent.kickoff`) are still checked, each
  check in its own run.
- Per call: an LLM that is not this runtime's (swapped in after governing, or put in by CrewAI's `llm_overlay`) is
  refused `model_ungoverned` (400) before any request, by the `pre_model_call` hook and at kickoff start.
- Identity is static per governed crew (`user_token`, `project`, `conversation`, `thread`); with a person bound, a call
  made outside the kickoff scope is refused `acting_required`.
- Token counting: CrewAI asks the provider for a token count before each call (Anthropic `/v1/messages/count_tokens`,
  OpenAI `/v1/responses/input_tokens`); these go through the governed client as their own (non-billed) calls.
- Refused at attach: crew or agent `memory`, `knowledge` / `knowledge_sources`, agent `a2a` (their model, embedding or
  agent-to-agent calls do not go through a governed chat client).
- Not covered: `Crew.test` / `train` / evaluation (their LLMs are built outside the kickoff), embeddings, CrewAI
  platform services, flows' own LLM calls outside a crew, and hooks an application removes after attaching
  (`clear_all_global_hooks()` removes the tool checks; call `govern_crew` again to put them back).

## AutoGen (Python)

    from context_compiler.embedded import Runtime
    from context_compiler.embedded_autogen import govern_agent, govern_team

    rt = Runtime.from_env()                      # None in local mode: both helpers hand the object back unchanged
    agent = govern_agent(rt, AssistantAgent("a", OpenAIChatCompletionClient(model="gpt-4o"), tools=[...]),
                         user_token=tok, project=None, conversation=None, thread=None)
    await agent.run(task="hello")                # run / run_stream / on_messages
    team = govern_team(rt, RoundRobinGroupChat([a1, a2], max_turns=4), user_token=tok)
    await team.run(task="hello")                 # one team run = one run

- Model calls: an agent holds its `ChatCompletionClient` in `_model_client`. `OpenAIChatCompletionClient` and
  `AnthropicChatCompletionClient` (exact classes) each wrap one provider SDK client (`_client`); it is wrapped in place
  with `rt.wrap` and the agent's client becomes a delegating `GovernedChatCompletionClient` that enters the binding
  (person, project, run, conversation) around `create` / `create_stream` and checks per call that the provider client is
  this runtime's (FM3). Selector and Magentic-One teams, and `SocietyOfMindAgent`, hold their own client: governed too.
- Tools: every agent tool runs through a `Workbench`; `call_tool` / `call_tool_stream` of each workbench instance are
  replaced by a version that asks the core first. A withheld tool (or no verdict, FM8) returns an error `ToolResult`
  with the refusal text `AgentQila refused this tool call (<code>).`; the model sees an error result and the run
  continues. `on_tool_refused="raise"` raises `Refused` out of the run instead. `AgentTool` / `TeamTool` targets are
  governed with the outer agent, in the same run.
- Runs: one outermost `on_messages` / `on_messages_stream` of a governed agent, or `run` / `run_stream` of a governed
  team, is one run (FM9); members, agent-tools and a Society-of-Mind inner team share it. The conversation is
  `conversation`, else the digest of `thread` (FM10), else none. AutoGen has no per-run context argument, so the
  binding is static per governed object.
- MCP: `McpWorkbench` does not name its server; `mcp_servers={workbench: "files"}` keys its tools `mcp__files__<tool>`.
- Refused at attach (`unsupported_client`, 400, nothing changed): any other model client (Azure OpenAI, Bedrock, Azure
  AI, Ollama, Llama.cpp, Gemini, `ChatCompletionCache`, `ReplayChatCompletionClient`, subclasses), any agent but
  `AssistantAgent` / `UserProxyAgent` / `SocietyOfMindAgent` / `MessageFilterAgent` (so `CodeExecutorAgent`), any team
  but round-robin / selector / swarm / Magentic-One / GraphFlow, a selector or Magentic-One team that already ran, an
  object governed by another runtime. `unsupported_framework_version`: an assumed hook or attribute is missing
  (`REQUIRES`). A model client or workbench swapped in after governing is refused before the next run.
- Tested with autogen-agentchat / autogen-core / autogen-ext 0.7.5.

## Google ADK (Python)

```python
from google.adk.agents import LlmAgent
from google.adk.models.anthropic_llm import AnthropicLlm
from context_compiler.embedded import Runtime
from context_compiler.embedded_adk import govern_agent

rt = Runtime.from_env()          # None in local mode: govern_agent returns the agent unchanged
agent = govern_agent(rt, LlmAgent(name="a", model=AnthropicLlm(model="claude-haiku-4-5"), tools=[...], sub_agents=[...]),
                     user_token=tok, project=None, conversation=None)
runner = InMemoryRunner(agent=agent, app_name="app")       # any Runner entry point
```

`govern_agent` walks the whole graph first (sub-agents, workflow agents, `AgentTool` agents, node tools) and refuses what
the runtime cannot govern before changing anything. Then it governs each model object in place and appends a
`before_model_callback` and a `before_tool_callback` to every `LlmAgent` (appended last, so an earlier callback that
answers skips the call and none can alter the call after the check).

| Model | Governed? |
|---|---|
| `AnthropicLlm` over an `AsyncAnthropic` client (the client is wrapped with `rt.wrap`) | yes |
| `OpenAILlm` (chat completions) over an `AsyncOpenAI` client, or a `gpt-*` / `o<N>-*` name (ADK resolves it to `OpenAILlm`; the governed instance replaces the name) | yes |
| `LiteLlm("openai/<model>")` | yes, through the `AsyncOpenAI` client handed to `litellm.acompletion(client=...)` (see below) |
| native Gemini (`gemini-*` name, `Gemini`), `Gemma`, `ApigeeLlm`, `OCIGenAILlm`, `FallbackModel`, `OpenAIResponsesLlm`, `Claude` (the Vertex AI class a bare `claude-*` name resolves to), `AnthropicLlm` over Vertex, other `LiteLlm` prefixes, any subclass or custom `BaseLlm`, an agent with no model (ADK's default is Gemini) | refused at attach, `unsupported_client`, 400, naming the governed alternatives |

- Run: one runner invocation is one run (`fw_` + 32 hex, minted at the first governed callback of the `invocation_id`). An
  `AgentTool` agent runs in a nested `Runner`; the tool callback leaves a task-local link so the nested invocation joins
  the caller's run and conversation.
- Conversation: the ADK session id is the thread, digested by the core (the id never leaves the process). `conversation=`
  wins when given. Session state key `cc` (`project`, `conversation`, `thread`) overrides per session; a `user_token`
  there is rejected (session state is persisted). A per-request person: `with rt.acting_as(user_token=...)` around the
  run, or one governed agent per person.
- Tools: a refusal is the tool's result `{"error": "AgentQila refused this tool call (<code>)."}`, so the model
  sees an error and the run continues; `on_tool_refused="raise"` raises `Refused` out of the run. A tool whose verdict
  cannot be had never runs. ADK's own control tools (agent transfer, `exit_loop`, `set_model_response`, finish-task) are
  not checked (handoff-like, FM24). An `AgentTool` whose agent is not governed is refused `model_ungoverned`.
- MCP: `mcp_servers={toolset: "files"}` keys the toolset's tools `mcp__files__<tool>` at the execute check. Also give the
  toolset `tool_name_prefix="mcp__files_"` (ADK joins prefix and name with `_`), so the model and the request and reply
  gates see the same key; without it they see the bare name (a warning says so).
- A model swapped in after governing, or a model call that did not pass the callback, is refused `model_ungoverned`
  before any request.

## Semantic Kernel (Python)

```python
import openai
from semantic_kernel import Kernel
from semantic_kernel.connectors.ai.open_ai import OpenAIChatCompletion
from context_compiler.embedded import Runtime
from context_compiler.embedded_semantic_kernel import govern_kernel, acting

rt = Runtime.from_env()
kernel = Kernel()
kernel.add_service(OpenAIChatCompletion(ai_model_id="gpt-4o", async_client=openai.AsyncOpenAI()))
kernel.add_plugin(MyPlugin(), "tools")
govern_kernel(rt, kernel, user_token=tok, project="prj_...")
result = await kernel.invoke_prompt("hello", arguments=KernelArguments(settings=settings))
with acting(user_token=other_tok, thread=session_id):      # per-invocation identity, optional
    await kernel.invoke(plugin_name="tools", function_name="search_docs", q="x")
```

- Only `OpenAIChatCompletion` (its `client`, an `openai.AsyncOpenAI`) and `AnthropicChatCompletion` (its `async_client`,
  an `anthropic.AsyncAnthropic`), as exact classes, are accepted. Everything else in `kernel.services` is
  `unsupported_client` at attach, naming the two governed classes: `AzureChatCompletion` (Azure routing), Bedrock, Google,
  Ollama, Mistral, Hugging Face, ONNX, Azure AI Inference, NVIDIA, embedding, image, audio and text-to-speech services,
  and subclasses of the two supported classes. Nothing is changed when any service is refused.
- The provider clients are governed in place with `rt.wrap` (`require_acting` when a person is bound). The services'
  `get_chat_message_contents`, `get_streaming_chat_message_contents`, `get_text_contents` and
  `get_streaming_text_contents` are wrapped on the instance, so an agent (`ChatCompletionAgent`) or application code that
  calls the service without a kernel invocation still runs in a run with the binding. At the start of every run the
  kernel's services are checked again: a service added later, or a client swapped in, is refused (`unsupported_client` /
  `model_ungoverned`, shaped as the provider SDK's error) before any request.
- Tool check: one `FilterTypes.FUNCTION_INVOCATION` filter. `KernelFunction.invoke` runs it for every function, whether
  the model's tool call (the auto function invocation path ends in `function.invoke`) or the application invoked it, and
  Semantic Kernel runs a filter added later outside this one, so it sees the final function and arguments. Prompt
  functions are model calls, not tools: they bind the run and are not checked. A refused tool never executes. By default
  the refusal is the function's error: a `Refused` whose text is `AgentQila refused this tool call (no_grant).`; the
  auto path hands the model `An error occurred while invoking the function ...: <that text>` as the tool result and the
  loop continues; `kernel.invoke` raises `KernelInvokeException` from it (`embedded_semantic_kernel.refusal_of(err)`
  finds the `Refused`, also for a refused model call, which Semantic Kernel wraps the same way). With
  `on_tool_refused="result"` the refusal text is the function's result instead.
- Tool keys: the name the model sees, `<plugin>-<function>` (`tools-search_docs`): grant that name. Functions created by
  an `MCPPluginBase` plugin (stdio, SSE, streamable HTTP, websocket) are keyed `mcp__<plugin name>__<remote tool name>`
  (the server grant applies). MCP prompts the plugin exposes as functions are keyed the same way and checked like tools.
- Runs: the outermost kernel invocation (`invoke`, `invoke_prompt`, `invoke_stream`, an agent turn, or a bare service or
  tool call) is one run; auto-invoked tools, nested invocations and every model call of the loop share it. A second
  invocation is a new run.
- Identity: static `user_token` / `project` / `conversation` on `govern_kernel`; `with acting(...)` overrides per
  invocation (`user_token`, `project`, `conversation`, `thread`). It is a context manager and not a `KernelArguments`
  entry because a prompt template renders every argument. Semantic Kernel has no thread id: the conversation is
  `conversation`, else the digest of `thread`, else none.
- Streaming: a streamed prompt (`invoke_prompt_stream`) is bound by the service call, because Semantic Kernel runs the
  filter chain before the stream is consumed.
- Not covered: a model call made with a client the kernel does not hold, services you call after removing them from the
  kernel, `kernel.services` entries of unsupported classes (refused, not governed).

## Strands Agents (Node)

`context-compiler/embedded/strands` governs the Strands TypeScript SDK (`@strands-agents/sdk`, tested with 1.23.0) with the
same decisions and the same content-free records as the Python integration.

```js
const cc = require('context-compiler/embedded/strands')
const { Agent } = require('@strands-agents/sdk')
const { AnthropicModel } = require('@strands-agents/sdk/models/anthropic')
const rt = Runtime.fromEnv()                        // null in local mode: every helper hands its object back
const agent = await cc.governAgent(rt, new Agent({ model: new AnthropicModel({ modelId: 'claude-haiku-4-5' }), tools: [...] }),
                                   { userToken, project: null, conversation: null })
const result = await agent.invoke('hello')          // or agent.stream('hello')
```

The SDK is ESM only, so it is loaded with `import()` on first use and the helpers are async (`await governAgent(...)`); in
local mode they resolve the object they were given and the SDK is never loaded.

- `governAgent(rt, agent, { userToken, project, conversation, onToolRefused, mcpServers })`: wraps the client of
  `agent.model` (and `auxModel`, and a summarizing conversation manager's own `model`) in place with `rt.wrap`
  (`requireActing` when a person is bound), replaces those models with a `Proxy` that delegates every attribute and enters
  the binding (person, project, run, conversation) around every provider call, and adds hooks. Agents reachable through
  `agent.asTool()` are governed with their parent, once. Idempotent; a refused graph is never half-governed.
- `governModel(rt, model, { userToken, project, conversation })`: the same for a model that is neither `agent.model` nor
  `agent.auxModel` (a plugin's, an intervention's, a context manager's own model, which the SDK lets you configure).
- One invocation = one run (`fw_` + 32 hex): `BeforeInvocationEvent` mints it, keyed by `invocationState`, which a
  sub-agent shares with its caller; `AfterInvocationEvent` ends it. A resume loop inside one `invoke` keeps the run.
- Identity: static options, or per invocation
  `agent.invoke(p, { invocationState: { cc: { userToken, project, conversation, thread } } })` (wins). The conversation is
  the explicit one, else the core's digest of the session manager's session id when one is attached, else none (never the
  random id Strands makes).
- Tools: `BeforeToolCallEvent` (registered last, order 1000) asks the core and answers a refusal as the SDK's own tool
  error: `event.cancel = "AgentQila refused this tool call (<code>)."`, the model gets an error tool result and the
  run continues. `onToolRefused: 'raise'` throws the `RefusedError` out of the invocation. A tool that cannot be checked
  never runs. The tool is decided by its final name (a hook that renames it or sets `selectedTool` is seen). Strands'
  direct calls (`agent.tool.name.invoke(...)`) fire no hook in the TS SDK, so `toolRegistry.resolve` is wrapped to check
  them (each direct call is its own run). MCP tools are keyed `mcp__<server>__<tool>` when the application names the
  server: `mcpServers: new Map([[mcpClient, 'files']])`; otherwise by the plain tool name.
- Models: exact classes only. `AnthropicModel` and `OpenAIModel` (both `api: 'chat'` and `api: 'responses'`, which the
  runtime governs) are accepted; everything else is refused at attach, `unsupported_client`, naming the alternatives:
  `BedrockModel` (the default of `new Agent()`), `GoogleModel`, `VercelModel`, subclasses and look-alikes, an agent built
  with a `ModelRouter`, an `OpenAIModel` on Amazon Bedrock Mantle, a Graph or Swarm (govern their agents instead). A client
  of another runtime is `model_ungoverned`. A model or client swapped in after attach is refused before any request
  (`model_ungoverned`, shaped as the provider SDK's error and also a `RefusedError`).
- Native token counting (`useNativeTokenCount`) is a provider call outside any binding: a governed model estimates locally.
- A refusal comes out of `invoke` / `stream` wrapped by Strands in a `ModelError` whose `cause` is the provider-SDK error
  that is also a `RefusedError`; `cc.refusalOf(err)` finds it. A refused 429 is handed back as the refusal, not as
  Strands' retryable `ModelThrottledError`, so the retry strategy does not wait on it.

Tested version range (add to the version table): `@strands-agents/sdk` min 1.23.0, latest 1.23.0 (one release was
exercised; the bisect for the minimum has not been run). Integration name `strands-ts` in `SUPPORTED` / `REQUIRES`.

## Recipes (model calls only)

These have a model-only compat test and no tool check. Pass an identity with `rt.acting_as(...)`.

- **Pydantic AI** accepts an injected provider client: pass `rt.wrap(AsyncAnthropic())` / `rt.wrap(AsyncOpenAI())` to its
  provider. Tool calls are not checked.
- **Mastra** uses AI SDK providers: `governedAnthropic(rt)` / `governedOpenAI(rt)` cover its model calls (a stand-in was
  tested, not the real Mastra package).
- **LlamaIndex**: run with `CC_RUNTIME=embedded`, which makes `context_compiler.auto` patch the client constructors; its
  OpenAI path was tested (its Anthropic LLM takes no injected HTTP client).

## Records

Framework runs add no new record kind. A tool check uploads a `tool_decision` with `direction: execute` (tool key,
outcome, reason, run id, policy version, asset id when known); the server stores withheld ones in
`cc_tool_access_decisions` with `phase = 'execute'` and counts all outcomes in the per-minute tool counts. Run begin and
end, usage and the decision summary are the embedded SDK's, with the framework's run id and the conversation digest.
Never uploaded: prompts, replies, tool inputs and outputs, thread ids, headers, tokens, keys. See
[telemetry-datasheet.md](telemetry-datasheet.md) and [data-map.md](data-map.md).

## Supported versions

Supported means: the latest release at planning (2026-10-24) and every release back to the minimum below, the oldest one
published in the six months before this release that passes the integration's suite. The minimums were found by
`scripts/fw_compat.py --integration <name> --bisect` on 2026-10-29/30 (Windows, Python 3.12, Node 20.12), and every
integration is green on both its minimum and the newest release (`fw_compat.py --integration all --versions min,latest`).
They are recorded in `SUPPORTED` of `embedded_frameworks.py` and `embedded-frameworks.js`, in the four `embedded-*`
extras and in the optional npm peers (`>=` the minimum), and `test_fw_recipes.py` asserts they agree.

| Integration | Package | Minimum | Tested latest (planning) |
|---|---|---|---|
| LangChain, Python | `langchain` | 1.4.4 | 1.4.7 |
| | `langchain-core` | 1.6.9 | 1.7.0 |
| | `langgraph` | 1.2.14 | 1.2.17 |
| | `langgraph-prebuilt` | 1.1.0 | 1.1.1 |
| | `langchain-anthropic` | 1.7.5 | 1.7.6 |
| | `langchain-openai` | 1.7.0 | 1.7.2 |
| LangChain.js | `langchain` | 1.4.5 | 1.5.19 |
| | `@langchain/core` | 1.1.49 | 1.3.0 |
| | `@langchain/langgraph` | 1.4.2 | 1.5.2 |
| | `@langchain/anthropic` | 1.4.1 | 1.6.0 |
| | `@langchain/openai` | 1.4.7 | 1.7.0 |
| OpenAI Agents, Python | `openai-agents` | 0.22.1 | 0.24.0 |
| OpenAI Agents, JS | `@openai/agents` | 0.17.1 | 0.21.0 |
| Claude Agent SDK, Python | `claude-agent-sdk` | 0.2.100 | 0.2.199 |
| Claude Agent SDK, TS | `@anthropic-ai/claude-agent-sdk` | 0.3.293 | 0.3.310 |
| Vercel AI SDK | `ai` / `@ai-sdk/anthropic` / `@ai-sdk/openai` | 7.0.0 / 4.0.0 / 4.0.0 | 7.0.152 / 4.0.87 / 4.0.101 |
| Strands, Python | `strands-agents` | 1.58.0 | 1.62.0 |
| Recipes | `pydantic-ai-slim[anthropic,openai]` | 2.61.0 (model-only test) | n/a |

- **`ai` 6 is not supported.** The AI SDK date snapshots interleave the ai 5, 6 and 7 branches; the first release of the
  passing major is `ai` 7.0.0. With `ai` 6.0.306 and providers 3.x, 74 of 75 tests passed and one failed. The `v3`
  middleware branch stays in the code, untested; the peer range is `>=7.0.0`.
- **Outside the window** (a release newer than the record, or older than the minimum) an attach logs a warning. The
  structural checks still decide: each integration lists the attributes and hook classes it relies on (the `REQUIRES`
  list) and a missing one raises `unsupported_framework_version` naming it, never a partially governed object.
- LangChain needs `anthropic<2` (`langchain-anthropic` pins it); the other integrations were tested with newer SDKs, so
  the test suites run in two environments.
- Frameworks release weekly. The weekly compat matrix (10 integrations x {min, latest}) is delivered as a CI job, but see
  [Known limits](#known-limits) for how it is shipped.

## Local mode

With no `CC_URL` and no credential, `Runtime.from_env()` answers `None` (Node `Runtime.fromEnv()` answers `null`) and
every helper in this page accepts that and returns the framework object unchanged (logged once at INFO): `govern_chat_model`,
`GovernedMiddleware`, `govern_agent`, `govern_options` (`governed_query` is the plain `query`), `governedModel`, and the
rest. The native core is not imported. The existing local integrations
(`context_compiler.integrations.langgraph`, `strands`, and the other wrappers that compress through `ContextInterceptor`)
are untouched and are the local-mode path; shared mode with an embedded runtime is the path described here. If only the
URL or only the credential is set, the import raises rather than falling back to local mode.

## What cannot be governed (3b)

1. Providers the core has no family for (Bedrock, Vertex, Gemini, Ollama, LiteLLM-routed calls) and the OpenAI Responses
   API with its hosted tools and websocket transport: refused at attach and per call (FM4), never passed.
2. What an allowed tool does (network, files, sub-processes): AQ decides whether it may run, not what it does.
3. Tool outputs until the next model call, where the runtime's moderation, secret guard and vault act as on any request.
4. OpenAI Agents handoff execution (no hook; the handoff tool is gated by name in requests and replies).
5. LLM calls a tool makes with a client the middleware never saw (use `context_compiler.auto` with `CC_RUNTIME=embedded`).
6. A Claude Code CLI redirected around the relay by settings or a key helper: detected after the turn (FM17), not
   prevented.
7. Framework memory, checkpointers and traces stored by the application.
8. The guard's tool-call loop checks and subagent slot queue (not in the process; R3 limit, unchanged).
9. A tampered application (EM24): it holds its provider key and can remove the middleware. For enforcement against the
   application's owner, use the proxy.

## What each integration governs (3a)

| Integration | Packages (latest at planning) | Model calls governed through | Tool executions checked at | Run / conversation / identity source | A refused model call raises | Not governable → refused at attach |
|---|---|---|---|---|---|---|
| LangChain + LangGraph, Python | `langchain` 1.4.7, `langchain-core` 1.7.0, `langgraph` 1.2.17, `langgraph-prebuilt` 1.1.1, `langchain-anthropic` 1.7.6, `langchain-openai` 1.7.2 | `ChatAnthropic._client/_async_client`, `ChatOpenAI.root_client/root_async_client` wrapped; `wrap_model_call` check | `AgentMiddleware.wrap_tool_call` / `awrap_tool_call`; `ToolNode(wrap_tool_call=, awrap_tool_call=)` | `before_agent` → state `cc_run_id`; `configurable.thread_id`; middleware args or `runtime.context["cc"]` | `anthropic.*Error` / `openai.*Error` (also `Refused`), propagated by LangChain | other chat model classes, `use_responses_api=True` |
| LangChain.js + LangGraph.js | `langchain` 1.5.19, `@langchain/core` 1.3.0, `@langchain/langgraph` 1.5.2, `@langchain/anthropic` 1.6.0, `@langchain/openai` 1.7.0 | `clientOptions.fetch` / `configuration.fetch` = `rt.fetch(family)` | `createMiddleware({wrapToolCall})`; `governTools` for raw graphs | `beforeAgent` state; `configurable.thread_id`; args or `runtime.context.cc` | the provider SDK's `APIError` subclass (also `RefusedError`) | as Python |
| OpenAI Agents, Python | `openai-agents` 0.24.0 | `GovernedModelProvider` → `OpenAIChatCompletionsModel(rt.wrap(AsyncOpenAI))` | `tool_input_guardrail` on every `FunctionTool` and MCP server | `cc_runner.run*`; `session` / `conversation_id`; args or `RunContextWrapper.context` | `openai.*Error` (also `Refused`) out of `Runner.run` | Responses models, websocket transport, hosted tools, LiteLLM / any-llm models |
| OpenAI Agents, JS | `@openai/agents` 0.21.0 | `OpenAIChatCompletionsModel` over `rt.wrap(new OpenAI())` via a model provider | tool input guardrails (or `FunctionTool.invoke` wrap where guardrails are absent; Task 7 step 0 decides) | `ccRunner.run`; as Python | `openai` `APIError` (also `RefusedError`) | as Python |
| Claude Agent SDK, Python | `claude-agent-sdk` 0.2.174 (bundled CLI) | loopback relay (FM16) | `PreToolUse` hook, all tools | per `query` / client session; `session_id`; options binding | `ungoverned_calls_detected` / `Refused` (subclass of `ClaudeSDKError`) from the governed iterator when the relay refused a call or usage exceeds governed usage | options that set `ANTHROPIC_BASE_URL`; Bedrock / Vertex / Foundry env (stripped) |
| Claude Agent SDK, TS | `@anthropic-ai/claude-agent-sdk` 0.3.310 | loopback relay (Node `http`) | `PreToolUse` hook | per `query`; `session_id`; options binding | `RefusedError` from the governed async iterator | as Python |
| Vercel AI SDK | `ai` 7.0.152, `@ai-sdk/anthropic` 4.0.87, `@ai-sdk/openai` 4.0.101 | provider `fetch: rt.fetch(family)` + `wrapLanguageModel` check | wrapped `execute` (`governTools`) | per `generateText` / `streamText` in `governedModel`; caller `conversation`; binding arg | `RefusedError` (not retried) | `openai(…)` / `.responses(…)`, any provider not built by `governed*` |
| Strands, Python | `strands-agents` 1.62.0 | `AnthropicModel` / `OpenAIModel` client wrapped + `GovernedModel` delegate | `BeforeToolCallEvent` hook (`cancel_tool`) | `BeforeInvocationEvent`; session manager id; per-agent binding | `anthropic.*Error` / `openai.*Error` (also `Refused`) | `BedrockModel` (the default), LiteLLM, Ollama, others |
| Recipes (model only) | `pydantic-ai` 2.61.0; Mastra via AI SDK; LlamaIndex via `auto` | injected `rt.wrap` client / governed AI SDK provider / patched constructors | none (documented) | `acting_as` by the caller | provider SDK errors | — |

Two notes on the matrix as built, where it differs from the planning text above: the OpenAI Agents JS tool check is the
SDK's tool input guardrails (the SDK has them, so no `FunctionTool.invoke` wrap is used), and the LangChain.js models are
governed by `rt.wrap` on the constructed SDK clients with `nonRetryable`, not by `clientOptions.fetch` (a refusal through
`rt.fetch` is not tagged `RefusedError` in LangChain.js). The Claude Agent SDK row's "usage exceeds governed usage" is the
detection above.

## Evidence

- Cross-framework corpus (`python/tests/test_fw_corpus.py`, `sdk/nodejs/test/frameworks/corpus.test.mjs`): the same
  15 scenarios (`python/tests/data/fw_scenarios.json`) through every integration on the real framework packages with a fake
  provider transport and a fake control plane. It measures: G1 coverage (provider requests that did not pass the runtime
  = 0), G2 parity with a plain wrapped client on the exact request bytes, G3 tool execution (a withheld tool never runs),
  G4 the attach-refusal table, G5 identity and `acting_required`, G6 stream frames against a reference loop, G7 overhead,
  G8 content-free records, and G11 honesty (turning the tool hook off fails G3, turning model wrapping off fails G1, so the
  gates can fail). Details and rulings: `docs/handoff/c3-r5-middleware/sdd/task-14a-report.md`.
- Demo (`demo/c3/framework_middleware.py`, child `framework_middleware_node.js`; test
  `test_framework_middleware_demo_passes`): one small research task (a granted `search_docs` and a withheld `delete_repo`
  in one reply, then a mid-run revoke, markers and three invocations for the run count) through six frameworks, printing per
  framework the governed model calls, ungoverned provider requests (0) and the tool outcomes. It uses an in-process fake
  control plane (no Postgres), so it does not exercise the dashboard's token and UI path (embedded demo 7 does). A
  framework package, the CLI or `node` that is missing is skipped with a note; at least one must be measured.
  Report: `docs/handoff/c3-r5-middleware/sdd/task-14b-report.md`.
- Real-CLI suites for the Claude Agent SDK (`test_fw_claude_agent.py`, `claude-agent.test.mjs`, CLI 2.1.310) and the relay
  suites (`test_embedded_relay.py`, `embedded-relay.test.js`).
- Compat matrix: `python scripts/fw_compat.py --integration all --versions min,latest`; a clean install of the packed
  Node tarball into an empty project; `pyproject.toml` asserted to add no dependency to the base install.

## Known limits

Stated plainly, because several are about how far the evidence goes:

- **G7 (added latency) was measured on Windows only.** Per model call, the glue (binding scope plus the governed-client
  check) is p95 about 0.1 ms in Python and 0.15 ms in Node; a tool check is p95 about 0.13 ms (Python) and 0.24 ms
  (Node). The plan's bounds for the loopback relay hop (p95 at most 2 ms) and the Node tool check (200 us) are **not met
  on the Windows machine used**: the relay hop measured p50 2.4 to 6.9 ms with a tail of tens of ms (a thread per
  connection, `Connection: close`, on Windows loopback). The corpus asserts the strict plan values off Windows or with
  `CC_FW_G7_STRICT=1`, and on Windows p50 at most 10 ms for the relay hop and 400 us for the Node tool check. The strict
  numbers are unproven until a Linux / CI run, so a real overhead regression could hide on Windows only.
- **The CI job for the compat matrix is shipped as a patch.** The push token for this branch lacks the `workflow` scope
  and GitHub rejects any push that touches `.github/workflows`, so the job is delivered as
  `docs/handoff/c3-r5-middleware/ci-frameworks.patch`. Until a user with that scope runs `git apply` on it, the matrix is not
  in CI (`fw_compat.py` still runs locally).
- **`ai` 6 is unsupported** (above). `langchain-mcp-adapters` server-name metadata and a live Mastra and Strands
  `MCPClient` were not verified against the real packages.
- **The OpenAI Responses API is refused** (attach and per call) until the `cc-engine` work, where both placements gain it
  together. Applications that need hosted tools, websocket transport or `ChatOpenAI(use_responses_api=True)` cannot use the
  middleware for those models.
- **Not in the corpus:** the Claude Agent SDK (TypeScript), the Node stream-frame equality (G6) and the Node attach-refusal
  table (each framework suite covers its own).
- **Guard state across bundle refreshes is partly shared.** A run's turn count, cost totals and loop windows are kept by
  the runtime across bundle refreshes and principal switches within a run (24 hours after the last call; when the book is
  full of live runs an unseen run is refused `runaway_guard`, fail closed). The rule engine's other per-run state still
  starts fresh with each bundle.
- **Environment.** A run inside a Claude Code session inherits `CLAUDECODE`, `CLAUDE_CODE_*` and `ANTHROPIC_*` variables;
  scrub them before running the real-CLI tests.
- Mid-run model swaps by a framework hook (OpenAI Agents Python `agent.model`) are not seen until the next governed run
  call; nested `as_tool` runs with their own run config are not governed (Python) or refused (JS).
