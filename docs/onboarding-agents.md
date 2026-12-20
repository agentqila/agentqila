# Onboarding an agent

This guide takes one agent from nothing to "First run captured" on a shared-mode installation. Every step below was
walked against a running dashboard; `scripts/onboarding_e2e.py` repeats the walk on a throwaway database (see
[Verify the whole flow](#verify-the-whole-flow)). Reference material: `docs/application-onboarding.rst`.

Embedded applications and `/api/runtime/*` need shared mode (`CC_INSTALL_MODE=shared`) and a runtime signing key
(`CC_RUNTIME_SIGNING_KEY`, made with `agentqila runtime-key init`). A local single-user install has neither.

## Choose a path

| | Proxy | Embedded SDK |
|---|---|---|
| How traffic is governed | the application calls the AgentQila proxy | the SDK inside the process governs each model and tool call |
| What the dashboard can know | requests that reached the proxy | heartbeats (contact), runs, tool calls, evaluations |
| "Online" | never claimed: proxy traffic proves activity, not that an agent is running | Connected while heartbeats arrive (every 30 s) |
| Choose it when | you cannot change the code, or the client already supports a proxy | you own the code and want per-agent status and tool governance |

"Proxy and embedded" registers both; the embedded rules apply once the workspace permits the embedded runtime.

## 1. Prepare the workspace (organization administrator)

1. **Account → Departments & setup**: create or choose the department. Its evaluation policy is inherited by every
   workspace, application and agent under it (department → workspace defaults → application → agent; children may
   only lower sampling and spend and may not loosen required metric thresholds).
2. Create the workspace in that department.
3. **Embedded only**: set the workspace's runtime placement to **proxy or embedded**
   (`PUT /api/account/workspaces/{workspace}/runtime` with `{"placement": "proxy_or_embedded"}`). A new workspace is
   proxy-only; until this is set an embedded agent can connect but every governed call is refused
   `embedded_not_permitted`, and the agent's stage says so.

## 2. Register the application (workspace administrator)

**Workspace → Connect → Applications → Register application**:

- **Name** and **Environment** (one registration per environment, e.g. `production`, `staging`).
- **Connection profile**: an installed client profile. For an agent you built with the SDK pick **Embedded SDK**
  (`embedded_sdk`, preselected when the connection method is *Embedded SDK*): it is client-neutral and does not apply
  the Claude Code or Codex tool rules. `claude_code` and `codex` are for those coding agents through the proxy. The
  profile sets the tool and limit rules the application runs under and the client label on its runs.
- **Connection method**: Proxy, Embedded SDK, or both.
- **Agent IDs** (embedded): add a stable ID per agent (`researcher`, `writer`, ...) under *Agent ID → Add agent to
  configuration*, then **Save configuration**. An SDK may only report agent IDs that are saved here.

Then an organization administrator clicks **Grant read access to workspace runs** (needed for evaluations).

**Use list (tools, MCP servers, skills).** In the same application, the *Use list* section has the tabs **Agents**,
**Tools**, **MCP servers** and **Skills**. Grant each resource the application's agents need (an explicit grant to
the application's identity; workspace membership alone grants nothing), optionally narrow individual agents, and
leave the mode on **Observe** until the *would have been withheld* count is what you expect; then switch to
**Enforce**. Every application starts in Observe, so nothing changes for it until you switch. See
[application-use-list.md](application-use-list.md).

Embedded agents get the same list: the bundle the SDK fetches carries it, and the core decides each tool check on the
host. Name the agent when it checks a tool (`rt.tool_call("search", agent="researcher")`; with a single
`rt.connect(agent="researcher")` that agent is the default) so its narrowing applies, and fetch skills through
`rt.skills()`: in `enforce` it returns only the skills the list allows, in `observe` all of them with the would-deny
ones flagged. After a use-list change the agent shows as not current until its bundle refreshes (at most the bundle
lifetime).

**Agents: register by hand, or let autowire propose them.** You can skip the *Agent IDs* step: an agent started with autowire
(`import context_compiler.autowire`, see [autowire.md](autowire.md#agents-register_agents)) whose id the application does not list is
reported as a pending proposal. Approve it in **Workspace > Agents** (or `POST /api/w/{ws}/agent-proposals/{application}/{agent}/approve`);
it connects within a minute. With `register_agents="auto"` and the workspace setting `agents.auto_register` on
(`PUT /api/w/{ws}/agent-proposals/settings {"auto_register": true}`), a known application registers new ids itself.

## 3. Issue the application identity

Preferred: **Connect a cloud identity** (AWS IAM role, or OIDC / Entra workload identity) so no secret exists.

Fallback: **Issue a client credential**. The secret is shown once. Store it in your deployment's secret manager as
`CC_CLIENT_SECRET`; never put it in code or in a config file in the repository.

## 4. Configure the deployment

The application page's **Setup instructions** fill in this installation's values. The variables:

| Variable | Value |
|---|---|
| `CC_URL` | the dashboard's public URL (https) |
| `CC_WORKSPACE` | the workspace id, e.g. `ws_0a58da1f13b833c3` |
| `CC_CLIENT_ID` | the `ccsp_...` id of the issued credential |
| `CC_CLIENT_SECRET` | from your secret manager |
| `CC_RUNTIME_ALLOW_LOOPBACK_HTTP=1` | only for a plain-http server on 127.0.0.1 (development) |

The same is available as JSON: `GET /api/w/{workspace}/applications/{application}/setup` (no secret is ever in it).

## 5a. Embedded: connect the agent

Python (no framework):

```python
from context_compiler.embedded import Runtime

rt = Runtime.from_env()          # reads CC_URL, CC_WORKSPACE, CC_CLIENT_ID, CC_CLIENT_SECRET
settings = rt.connect(agent="researcher")   # registers this instance; heartbeats every 30 s until rt.close()
with rt.exec_scope("agent", "researcher"):
    verdict = rt.tool_call("search_docs")   # ask before each tool runs
    if verdict.allowed:
        ...  # run the tool
        verdict.attempt.succeeded()

rt.close()   # on shutdown: flushes telemetry
```

Node.js:

```js
const { Runtime } = require('context-compiler/embedded')

async function main() {
  const rt = await Runtime.fromEnv()
  const settings = await rt.connect("researcher")
  // ... run the agent ...
  await rt.close()
}
main()
```

With a framework, create `rt` and call `connect` the same way, then attach the integration once, after you build the
framework object:

| Framework | Attach |
|---|---|
| LangChain / LangGraph | `from context_compiler.embedded_langchain import govern_chat_model`; `model = govern_chat_model(rt, model)` |
| OpenAI Agents SDK | `from context_compiler.embedded_openai_agents import govern_agent`; `agent = govern_agent(rt, agent)` |
| Claude Agent SDK | `from context_compiler.embedded_claude_agent import govern_options`; `options = govern_options(rt, options)` |
| Strands Agents | `from context_compiler.embedded_strands import govern_agent`; `agent = govern_agent(rt, agent)` |
| CrewAI | `from context_compiler.embedded_crewai import govern_crew`; `crew = govern_crew(rt, crew)` |
| LlamaIndex | `from context_compiler.embedded_llamaindex import govern_agent`; `agent = govern_agent(rt, agent)` |
| Pydantic AI | `from context_compiler.embedded_pydantic_ai import govern_agent`; `agent = govern_agent(rt, agent)` |
| AutoGen | `from context_compiler.embedded_autogen import govern_agent`; `agent = govern_agent(rt, agent)` |
| Semantic Kernel | `from context_compiler.embedded_semantic_kernel import govern_kernel`; `kernel = govern_kernel(rt, kernel)` |
| Google ADK | `from context_compiler.embedded_adk import govern_agent`; `agent = govern_agent(rt, agent)` |
| Microsoft Agent Framework | `from context_compiler.embedded_msaf import govern_agent`; `agent = govern_agent(rt, agent)` |
| LangChain.js | `require('context-compiler/embedded/langchain').governChatModel(rt, model)` (await) |
| OpenAI Agents SDK (JS) | `require('context-compiler/embedded/openai-agents').governAgent(rt, agent)` |
| Claude Agent SDK (JS) | `require('context-compiler/embedded/claude-agent').governOptions(rt, options)` (await) |
| Vercel AI SDK | `require('context-compiler/embedded/ai-sdk').governedModel(rt, model)` (await) |
| Strands Agents (JS) | `require('context-compiler/embedded/strands').governAgent(rt, agent)` |

Record an evaluation of a run with `rt.record_evaluation({...checks}, evaluator=..., version=..., dataset=...,
synthetic=..., run=run_id)` (deterministic checks) or `rt.evaluate(run_id, items, outputs)` (the application's saved
metrics).

## 5b. Proxy: send requests

Exchange the credential for a workspace token, then send it with each request through the proxy:

```
POST $CC_URL/oauth/token   grant_type=client_credentials client_id=$CC_CLIENT_ID client_secret=$CC_CLIENT_SECRET workspace=$CC_WORKSPACE
X-CC-Token: <access_token>
```

Interactive Claude Code and Codex users keep using their own identities (`agentqila login`).

## 6. Verify

Open **Workspace → Agents**. Each registered agent has a row; the **Onboarding** column is decided by the service
from evidence only:

| Stage | Means | Next step |
|---|---|---|
| Embedded runtime not permitted in this workspace | placement is proxy-only | administrator sets placement to proxy or embedded |
| Awaiting connection | no heartbeat ever received | start the agent; it must call `rt.connect(agent=...)` |
| Connected, no run captured yet | heartbeats arrive, no attributed run | run one task |
| First run captured | a run is attributed to the application | if shown: attach the tool integration / record an evaluation |
| Runs captured, presence unknown | runs arrive, no heartbeat | call `rt.connect(agent=...)` once at start-up |
| Heartbeat delayed | last heartbeat 90 s to 5 min ago | check the process and its network path |
| Not seen recently | no heartbeat for over 5 min | as above; the row stays until 30 days without contact |
| Awaiting first proxied request | proxy application, no run yet | send one request through the proxy |
| Proxy activity seen (not an online signal) | proxied runs exist | none; proxy traffic never proves an agent is online |
| Application disabled | the application is disabled | enable it |

The row also shows the evidence counts (heartbeat, runs, tool events, evaluations), the SDK version and retrieved
configuration version, connected instances and their queue health, and the inherited evaluation policy
(department policy version and required metrics → workspace defaults → application → agent).

The application page's **setup checks** are evidence-based too: `registration`, `resource_access`,
`embedded_placement`, `authentication` (observed once a heartbeat is accepted), `execution_capture`, `tool_capture`,
`evaluation`, and `telemetry_health` (`healthy`, or `records_dropped` when an instance reported dropped records).

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Register answers `unknown_client_profile` | the profile is not installed | pick one from the dropdown |
| `RuntimeError: runtime_url_required` / `runtime_credential_required` | only one of `CC_URL` and a credential is set | set both |
| `http://` refused | plain http to a non-loopback host, or loopback without the opt-in | use https; for local tests set `CC_RUNTIME_ALLOW_LOOPBACK_HTTP=1` |
| `rt.connect` raises `agent_not_registered` (403) | the agent ID is not saved on the application | add it and **Save configuration** |
| `rt.connect` raises `application_not_permitted` | the application is disabled or the credential belongs to another workspace | enable it / check `CC_WORKSPACE` |
| Agent "Connected" but calls raise `embedded_not_permitted` | workspace placement is proxy-only | stage shows this; set placement |
| `evaluation_scope_not_permitted` | no read grant on the workspace runs | **Grant read access to workspace runs** |
| Still "Connected" just after shutdown | presence decays by time (90 s), shutdown sends no signal | expected |

## Verify the whole flow

```
CC_ONB_E2E_ADMIN_DSN=postgresql://<user>:<password>@127.0.0.1:<lab port>/postgres python scripts/onboarding_e2e.py
```

It creates a throwaway database and a temporary shared-mode dashboard, walks steps 1 to 6 with a real agent process
(Python SDK, no model call), ages the heartbeat to check Delayed and Not seen recently, checks the proxy path, prints
a pass/fail transcript and drops the database. Never point it at a live database.
