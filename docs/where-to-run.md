# Where to run it: proxy, embedded SDK, or both

AgentQila can sit in front of a model provider (the **proxy**) or run inside your application (the **embedded
SDK** and its framework middleware). This page is the decision guide: which to choose, where to put the proxy, what each
agent framework needs, what only the proxy does today, and how to make bypassing it impossible where that matters.
Every statement cites the file it was checked against; where the code and an older plan disagree, the code wins and
the difference is marked.

Check an install at any time with `agentqila doctor` (see [Checking the install](#checking-the-install)).

## 1. Proxy, embedded, or both

| Situation | Choose | Why | Source |
|---|---|---|---|
| The owner of the application must be held to the rules (budgets, tool filters), any language | **Proxy** | The application has no provider key, so it cannot skip the proxy. | [embedded-sdk.md](embedded-sdk.md#embedded-or-proxy) |
| Your own Python or Node application, a network hop matters, you trust the team | **Embedded SDK** or framework middleware | No hop; policy, attribution and budgets run in the process. The application holds its own provider key, so its owner can bypass it. | [embedded-sdk.md](embedded-sdk.md#embedded-or-proxy) |
| Both | Proxy for shared agents, embedded for latency-sensitive services, in one workspace | "The two can run side by side in one install and one workspace." | [embedded-sdk.md](embedded-sdk.md#embedded-or-proxy) |
| Not Python or Node, or you cannot give the application a bundle fetch path | **Proxy** | Embedded exists for Python and Node only. | [embedded-sdk.md](embedded-sdk.md#embedded-or-proxy) |

Embedded is **off by default** on a shared or Docker install: an org admin turns it on per workspace (placement `proxy_only`, the
default, refuses every embedded call with `embedded_not_permitted`). **On a single machine, `aq up` already does this**: it runs the
dashboard in shared mode on loopback, sets the runtime signing key and puts the Default workspace on `proxy_or_embedded`, so
`aq init` + `import context_compiler.autowire` works with no admin step; the manual steps below are for shared installs only.
Embedded works in shared mode only (which `aq up` is); in plain local mode (a bare `cc-dashboard` without `aq up`) the helpers hand
back the object unchanged ([embedded-sdk.md](embedded-sdk.md#turn-it-on),
[framework-middleware.md](framework-middleware.md)).

## 2. Where to put the proxy

| Situation | Choose | Notes |
|---|---|---|
| One laptop or one team | **Sidecar / localhost proxy** | `aq up` starts it (and the dashboard and database) in one command; `aq proxy` runs it alone from the installed package. The proxy binds `127.0.0.1` by default (`CC_PROXY_HOST`, port `CC_PROXY_PORT`, default 8760; `proxy/cc_proxy.py`). A loopback install is local mode: no sign-in, no tokens ([security.md](security.md) settings reference). |
| Company-wide | **Central gateway: replicas behind a balancer** | One place for provider keys, budgets and audit. Shared mode needs a database; the proxy does not start without one. Replicas agree on keys through `cc_dataplane_replica_state` and `/__cc_ready` ([scale-out.md](deployment/scale-out.md), `python/context_compiler/scale.py`). Recommended: hash the credential header at the balancer so a conversation stays on one replica (the guards keep per-replica memory; round-robin stays correct but less exact). |

`/__cc_status` answers on loopback only (`_loopback()` in `proxy/cc_proxy.py`), so run `agentqila doctor` on the
proxy host.

Debug mode (holding live requests at breakpoints) is a proxy start-up setting on the same host and is off by default:
see [debugging.md](debugging.md). Use it on development workspaces only.

## 3. Agent frameworks

Two ways to connect any of them. **Through the proxy:** point the provider SDK's base URL at the proxy and give it a
workspace token instead of a provider key (`ccwt_...`; the proxy removes it and injects the provider key; README
"Workspaces and tokens"). **Embedded:** the one-call helper per framework from
[framework-middleware.md](framework-middleware.md), which governs every model call the framework makes and checks each
tool at the moment it runs. The table says what the embedded helper accepts; anything else is refused at attach
(`unsupported_client`), never passed ungoverned (framework-middleware.md "What cannot be governed").

| Framework | Embedded helper (Python unless noted) | Accepted model clients | Note |
|---|---|---|---|
| LangChain v1 / LangGraph | `embedded_langchain` (also Node) | `ChatAnthropic`, `ChatOpenAI` | Other chat model classes and `use_responses_api=True` are refused. |
| Strands Agents | `embedded_strands` (also Node) | `AnthropicModel` and `OpenAIModel`, exact types only | **`BedrockModel` (Strands' default) is `unsupported_client`**, as are LiteLLM, Ollama and the Responses model. Pass an explicit model. |
| CrewAI | `embedded_crewai` | native `AnthropicCompletion` and `OpenAICompletion` (completions API) | Azure, Bedrock, Gemini, the litellm fallback `LLM` and OpenAI-compatible families are `unsupported_client`. Build the LLM objects yourself with the key set before `govern_crew`. |
| Google ADK | `embedded_adk` | `AnthropicLlm` over `AsyncAnthropic` (and the other rows of the table in its section) | See the model table in framework-middleware.md "Google ADK". |
| OpenAI Agents SDK | `embedded_openai_agents` (also Node) | Chat Completions models | Responses models, websocket transport, hosted tools and LiteLLM / any-llm models are refused; handoff execution has no hook. |
| Claude Agent SDK | `embedded_claude_agent` (also TypeScript) | a loopback relay in front of the bundled CLI | Options that set `ANTHROPIC_BASE_URL`, and Bedrock / Vertex / Foundry environment, are refused or stripped. For plain Claude Code, `agentqila login` points it at the proxy (`cli.py`). |
| AutoGen | `embedded_autogen` | `OpenAIChatCompletionClient`, `AnthropicChatCompletionClient` (exact classes) | Teams and `SocietyOfMindAgent` clients are governed too. |
| Semantic Kernel | `embedded_semantic_kernel` | `OpenAIChatCompletion`, `AnthropicChatCompletion` (exact classes) | `AzureChatCompletion`, Bedrock, Google, Ollama and others are `unsupported_client`; nothing changes when any service is refused. |

Not covered by middleware: Pydantic AI and Mastra have a model-only recipe, LlamaIndex a recipe through
`context_compiler.auto`; everything else uses the proxy or `rt.wrap` on the model client
([framework-middleware.md](framework-middleware.md#what-is-covered)). The Vercel AI SDK is Node only.

The middleware governs applications you own. It does not defend against the application's own code: for that use the
proxy and give the application no key ([framework-middleware.md](framework-middleware.md#what-cannot-be-governed-3b), item 9).

## 4. Bedrock, Vertex and Azure: native authentication

Cloud-native providers sign the request (AWS SigV4, Google OAuth, Microsoft Entra), so a proxy that changes the body
or base URL breaks the signature. What the code does today ([providers.md](providers.md)):

| Provider | Embedded | Proxy |
|---|---|---|
| AWS Bedrock | **Governed** with `Runtime.wrap(client)` on a boto3 `bedrock-runtime` client (Python) or the AWS SDK client (Node), at the SDK method before signing; `converse` and `converse_stream` only; their request bodies are compressed like the other families (`InvokeModel` is refused, not compressed). | **Refused**: 400 `unsupported_provider`. The proxy will not hold AWS credentials to sign for the caller. |
| Google Gemini / Vertex AI Gemini | **Governed** with `Runtime.wrap` on `google.genai.Client` / `@google/genai`. | **Refused**: 400 `unsupported_path`. |
| Azure OpenAI | Provider profile `azure_openai` (family `openai_chat`, `api-key` header, Entra Bearer), status `claimed`: read from Microsoft's reference, not exercised against a live API. | Same profile. |

Consequence: for Bedrock and Gemini, enforcement against the application's owner is not available (the application
signs with its own credentials); use embedded for policy and the provider's own logs for detection. The framework
middleware does not govern Bedrock through Strands or CrewAI (above); use `Runtime.wrap` on the Bedrock client. The
older plan text said the proxy would re-sign calls with an outbound signer. That does not exist in this tree.

## 5. What reaches which placement today

| Feature | Proxy | Embedded SDK | Source |
|---|---|---|---|
| Compression | yes | Python, Anthropic only; Node none; not applied to Bedrock bodies | embedded-sdk.md "Limits", providers.md |
| Secret and PII scanning, moderation, PII vault | yes | yes, from the signed bundle (vault and moderation settings must match on dashboard and proxy) | embedded-sdk.md "Turn it on" |
| Guard rules | yes | the bundle's rules; **not** the guard's tool-call loop checks and subagent slot queue | embedded-sdk.md "Limits" |
| Budgets | yes | yes, as short signed leases the server charges once | embedded-sdk.md "Budgets and leases" |
| Tool filter (grants) | yes | yes, checked before each tool runs by the middleware | framework-middleware.md "Common behaviour" |
| Tool-decision observation | yes (`CC_PROXY_TOOL_DECISIONS`) | **no** (listed under "Not done in the process"); the older plan listed it as both | embedded-sdk.md "Limits"; `proxy/cc_proxy.py` |
| **Stale-result truncation** (`CC_STALE_TRUNCATE`) | **proxy only** (off by default) | not present (no reference in `python/context_compiler/embedded*.py` or `crates/cc-embed`) | README "Stale-result truncation" |
| **Cache-miss guard** (`CC_CACHE_MISS_ACTION`) | **proxy only** | not present (same check) | `python/context_compiler/cache_guard.py`, `proxy/cc_proxy.py` |
| **Quality monitor / canary arm** | proxy only, and not in this tree: only the offline quality A/B harness exists here (`quality_ab.py`, `quality_stale.py`). The live monitor is on a separate in-flight branch. | not present | operate-and-connect plan section 2 |
| Gateway credential injection (Portkey, LiteLLM managed mode) | proxy | the application calls its own endpoint | docs/gateways.md "Two credential modes" |
| Other providers (Bedrock, Gemini) | refused | governed at the SDK method | providers.md |

Plan decision D7 keeps the newest three proxy-only until each is a pure Rust function expressible in a bundle with a
byte-parity test. The matrix above is prose; a machine-readable matrix with a test against `/__cc_status` is planned
(Q7) and does not exist yet.

## 6. Making bypass impossible, or at least visible

Order of strength (plan D9):

1. **Key custody.** The proxy holds the provider key (`ANTHROPIC_API_KEY` / `OPENAI_API_KEY` on the proxy host, or
   `provider_keys` references in `cc.config.json`); teams get only workspace tokens, which cannot call a provider
   (README "Workspaces and tokens"). A shared proxy refuses a client's own provider key unless an org enables
   `allow_client_provider_keys` (401 `client_provider_key`, security.md "Workspaces and workspace tokens"). Never give an
   application a provider key if its owner must be held to the rules; an embedded application always has one.
2. **Virtual keys at a gateway.** In managed gateway mode the organization's key (or a per-workspace virtual key) is
   injected and a request with no AQ token is refused `gateway_identity_required` (docs/gateways.md).
3. **Egress block.** Your network allows provider hosts only from the proxy's subnet. This is a customer network
   control; no recipe or test for it exists in this repository yet (plan Q4 lists it as planned).
4. **Observe only.** Where you cannot enforce: gateway reconciliation compares gateway logs with AQ's records and reports
   spend AQ never saw (`outside_cc` exists for a managed, outbound-only LiteLLM gateway; Portkey rows are never
   `outside_cc`; docs/gateways.md reconciliation). Embedded under-reporting is detectable the same way
   (embedded-sdk.md "What a tampered application can do"). A provider-billing bypass signal is planned and not built.

## Checking the install

```
agentqila doctor            # table; exit 0 all pass, 1 warnings, 2 failures
agentqila doctor --json     # codes and names only, never values
agentqila doctor --network  # also one HEAD to the provider host
```

It is read-only, bounded to about 10 seconds, and never prints a key, a DSN or an environment value. Checks that do not
apply (shared tables in local mode) report `na`. See `python/context_compiler/doctor.py` and
`crates/cc-scale/src/doctor.rs` for the checks and their rules.

Per-runtime wiring for AWS AgentCore, Google Agent Runtime, Foundry and Copilot Studio (what is wireable, built and verified): superpowers/specs/2026-11-21-cloud-agent-wiring.md.
