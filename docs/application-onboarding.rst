Application onboarding
======================

In shared mode, use Account > Departments & setup to create a workspace, or open
an existing workspace, then Connect > Applications.
Register each application/environment separately. Registration creates a dedicated
service principal and gives it user membership in that workspace; it creates no
permanent credential until an administrator explicitly requests one.

The client profile must already exist in Clients & routing. Profiles still belong
to the installation-wide profile table. Application registration binds an existing
profile to authenticated identity; it does not copy or independently edit that profile.
Legacy, unregistered clients retain their existing behavior.

Departments own workspaces within the organization. Ownership does not grant
catalog access or workspace membership. Existing workspaces are assigned to
General without changing their permissions. An organization administrator can
explicitly grant the application read access to its workspace run namespace from
the application setup screen. Other resource access remains separately granted.

Select Proxy, Embedded SDK, or both when registering an application. This records
the intended setup; runtime placement permissions remain enforced by workspace
runtime policy. Setup checks distinguish configured resource access from observed
runs. An observed run does not verify authentication, tools, evaluation or pipeline
health independently. Those checks are labelled accordingly.

Authentication
--------------

Preferred: connect an existing workload identity to the application's dedicated
principal. The mapping form accepts either:

* OIDC: provider ``oidc``, issuer, audience and subject ``match``.
* AWS: provider ``aws_iam``, IAM role ARN in ``match``, optional ``session_match``.

Use exact subjects where possible. Configure the matching trust and audience in
the workload's platform. Mapping alone does not configure Entra, AWS or Databricks.
The existing Account > Identity workload-mapping controls manage revocation.

Fallback: issue a client credential. The original secret is returned once with
``Cache-Control: no-store``; only its hash is stored. Put it in the deployment's
secret manager. Existing credentials are not revoked by issuing another one.
Revoke old credentials through Account > Identity after replacing them.

Disabling an application disables its dedicated principal, revokes its current
tokens, and broadcasts the authentication epoch change. Re-enabling it permits
new authentication; it does not resurrect revoked tokens.

Proxy
-----

Use the existing proxy endpoint and present the application's workspace token
using X-CC-Token. Client credentials must first be exchanged at /oauth/token;
they are not provider API keys. Interactive tools can continue using user login
without application registration. Registering an interactive desktop tool as a
shared service identity would change user attribution and is not required.

For a registered application, profile selection and upstream routing come from
the authenticated principal, taking precedence over User-Agent matching. Missing
profiles and incompatible provider families fail closed. Workspace authorization,
provider-key handling and catalog restrictions still apply.

Embedded Python
---------------

Client credential setup::

    # Deployment environment: CC_URL, CC_WORKSPACE, CC_CLIENT_ID, CC_CLIENT_SECRET.
    from context_compiler.embedded import Runtime

    rt = Runtime.from_env(client="codex")
    application = rt.application_config()
    researcher = rt.application_config(agent="researcher")

Use an existing registered client profile appropriate for the service; ``codex``
above is an example, not an embedded-agent identity. The application and agent IDs
are distinct from the framework name and from the client profile.

OIDC token-file setup: set CC_WORKLOAD_TOKEN_FILE and CC_WORKSPACE in addition to
CC_URL. The mounted file must contain an audience-bound OIDC JWT from a trusted
issuer, not a provider API key or an AgentQila access token. It is reread at
each token exchange so platform rotation is respected. Explicit CC_TOKEN or client
credentials retain precedence over this fallback.

For a platform SDK that supplies tokens directly::

    from context_compiler.embedded_control import WorkloadCredential

    credential = WorkloadCredential(
        workspace_id,
        lambda: cloud_identity.get_token(required_scope).token,
    )
    rt = Runtime(control_plane_url, credential, workspace_id)

For AWS, install the optional aws dependency and use the standard boto3 chain::

    from context_compiler.embedded_control import aws_workload_credential

    credential = aws_workload_credential(workspace_id, installation_audience)
    rt = Runtime(control_plane_url, credential, workspace_id)

The server verifies the AWS proof through STS and accepts mapped IAM roles only.
Federated and client-secret credentials receive the same short-lived workspace
tokens and use the same application permissions. A still-valid token may be used
until expiry when a refresh temporarily fails; failures propagate after expiry.

Agent connection and status
---------------------------

Open Workspace > Agents for deployed application runtimes and registered agents,
alongside the existing A2A gateway list. In Connect > Applications, add a stable
agent ID and save configuration before connecting a named agent. The application's
credential determines the application/workspace; the SDK cannot select another
application by sending its identifier.

Python, after configuring the deployment environment above::

    rt = Runtime.from_env(client="codex")
    researcher_settings = rt.connect(agent="researcher")
    # Attach the existing framework integration to rt and use the returned settings.
    # rt.connect() alone registers the application runtime, not every named agent.
    # Close rt when the process shuts down.

Node, after constructing the existing Runtime::

    const researcherSettings = await rt.connect('researcher')
    // Attach the framework integration and use the returned settings.
    // await rt.close() at shutdown.

connect retrieves effective settings and sends the first authenticated heartbeat.
Background SDK work reports each connected agent every 30 seconds; with
background disabled, the application must call tick. No provider calls are made
by connect. Existing applications that only instrument runs keep their behavior;
they must opt into connect to report presence. A heartbeat does not install a
framework adapter, change provider routing, or execute evaluations.
Call connect inside each worker after a Python process fork; presence registrations
are process-local and are cleared with the SDK's other process-local state.

The dashboard refreshes every 15 seconds. Connected means a heartbeat was received
within 90 seconds; delayed means within 5 minutes; otherwise it says not seen
recently. No heartbeat means awaiting connection, not healthy. Close/crash stops
heartbeats; the server does not infer an immediate offline transition. Each new
Runtime/process has a separate instance ID. Sequence checks prevent retries and
out-of-order requests refreshing last_seen. Removed agent IDs and disabled
applications cannot send new heartbeats.

The view compares the SDK's retrieved application/workspace configuration versions
with their current versions. This is not evidence of enforcement by customer code.
Call connect again after deliberately reloading settings; the heartbeat does not
silently change application behavior. SDK health counters are self-reported,
runtime-wide and last-known. Open calls counts budgeted instrumented calls, not
all tasks. Shared-runtime counters must not be added across agent rows. A recent
application run is linked explicitly as application evidence; per-agent execution,
quality results and governance decisions remain in their existing run views.
Proxy clients and approved A2A agents do not become online through recent traffic
or registration alone.

Presence is stored in cc_agent_instances with workspace RLS and a composite
application/workspace foreign key. Heartbeats accept only bounded identifiers,
configuration versions and counters, never prompts, outputs or secrets. At most
1,000 instances per application are retained; rows older than 30 days are pruned
on its next heartbeat. A full application refuses new instances with
agent_instance_limit. The dashboard limits its roster to 500 rows and its instance
read to 5,001 rows, shows at most 50 instances per row and marks truncation. Presence
is operational metadata, never an authorization grant.

Configuration and evaluation
----------------------------

The shared cc-embed Rust contract validates application/agent settings and resolves
inheritance. Python performs persistence and HTTP orchestration; SDKs handle
transport and scheduling. Agent presence validation, freshness, configuration
comparison, replay/instance admission and protocol limits also come from Rust.
An older or unavailable core fails closed; no Python/Node rule fallback is used.
Rebuild the Python extension and Node addon together when upgrading these ops,
then restart the backend and SDK processes.

Workspace evaluation defaults -> application settings -> agent settings.
Supported settings currently are evaluation.enabled, judge_content, sample_rate (0..1),
budget_usd, and metrics (metric ID -> threshold). Thresholds are normalized
higher-is-better quality scores; an evaluator adapter must normalize inverse
measures before applying them. Child configurations cannot increase inherited
sampling/spend ceilings, re-enable disabled evaluation, remove required metrics,
or lower inherited thresholds. Agent IDs must be registered explicitly.

The workspace, application and agent metric pickers offer a searchable catalog
and an Inherit/On/Off evaluation mode. Off preserves metric selections. An
inherited Off cannot be overridden by an application or agent. Changes take
effect after saving; these controls configure evaluation adapters and do not
enable the currently unwired CapMesh approvals connection.
The catalog comes
with thresholds and evidence requirements. It covers answer/retrieval metrics
(groundedness, faithfulness, relevancy, correctness, context precision/recall),
agent goals and trajectories, tool selection/arguments/results, MCP use and
task completion, MCP protocol checks, and custom safety/rubric evaluations.
Unknown metric IDs remain supported through the JSON editor for custom adapters.
The catalog identifies each implemented adapter and marks unavailable adapters.
Missing evidence must be reported as not evaluated, never as a passing score.
Groundedness and faithfulness overlap; adapters must record their actual
implementation/version and avoid treating both as independent evidence of quality.
Sampling, budgets and thresholds are local configuration choices, not vendor defaults.
Custom rubrics, expected outcomes and attack fixtures must be supplied separately
to the evaluator; selecting their metric does not create those fixtures.

Catalog sources:

* https://docs.ragas.io/en/latest/concepts/metrics/available_metrics/
* https://deepeval.com/docs/metrics-introduction
* https://deepeval.com/docs/metrics-mcp-use
* https://deepeval.com/docs/metrics-multi-turn-mcp-use
* https://deepeval.com/docs/metrics-mcp-task-completion
* https://modelcontextprotocol.io/specification/2025-11-25/server/tools

Example application configuration::

    {"evaluation": {"enabled": true, "sample_rate": 0.1,
      "budget_usd": 5, "metrics": {"task_completion": {"threshold": 0.8}}}}

Example agent settings::

    {"researcher": {"evaluation": {
      "metrics": {"faithfulness": {"threshold": 0.9}}}}}

Evaluation execution uses the existing Rust-backed outcome runner. Native
tool-call and retrieval metrics are mechanical; groundedness reuses the
faithfulness claim-support implementation. Other supported agent/MCP quality
metrics use versioned native rubrics, not the DeepEval or Ragas implementations
linked as definition references. Tool-call accuracy uses ordered matching;
tool correctness uses subset matching including expected argument values.
Context precision/recall require reference relevant_context_ids on items and
context_ids on outputs. Protocol checks without an implementation, tool-call F1,
and noise robustness return adapter_unavailable. Custom metric IDs without an
adapter also return adapter_unavailable.

After flushing the source run's telemetry, submit recorded evidence explicitly::

    result = rt.evaluate(
        "run1",
        items=[{"item_id": "one", "input": "Find Paris",
                "expected_tools": [{"name": "search", "args": {"q": "Paris"}}]}],
        outputs={"one": {"output": "Found Paris",
                         "tool_calls": [{"name": "search", "args": {"q": "Paris"}}]}},
        agent="researcher",
    )

Node offers await rt.evaluate(runId, items, outputs, agentId). Proxy applications
can use the same authenticated API. The source run must belong to the presenting
principal and workspace, and its namespace must remain readable. The server
resolves the current saved application/agent settings; submitted metric,
threshold, identity and judge overrides are rejected. Items use the canonical
evaluation dataset schema; rubric evidence such as agent_trace, conversation,
mcp_servers, mcp_interactions, rubric and tool_results belongs in item.metadata.
MCP interactions must include the relevant primitive, arguments, and results.
Missing evidence, missing judge configuration and unavailable adapters produce
unscored rows with explicit codes, never a passing score.

Live judging requires workspace defaults evaluation.judge_content=true.
Applications and agents can deny it. Privacy mode and client content restrictions
still apply. Configure the service environment explicitly:

* CC_EVAL_JUDGE_API: openai or anthropic
* CC_EVAL_JUDGE_MODEL: explicit judge model
* CC_EVAL_JUDGE_BASE_URL: approved compatible endpoint
* CC_EVAL_JUDGE_KEY_ENV: name of the environment variable containing its key
* CC_EVAL_JUDGE_PRICE_IN and CC_EVAL_JUDGE_PRICE_OUT: USD per million tokens

Prices are mandatory for live calls. There is no default judge and the service
never substitutes a stub. Secrets are scrubbed before outbound judge requests.
budget_usd is a per-application per-UTC-day ceiling shared by agents; inherited
workspace defaults impose a ceiling on each application. The existing run and
workspace monthly caps also apply. Workspace evaluation requests serialize their
cost checks. Sampling uses the Rust deterministic sampler without its forced
minimum; zero sampling or Off makes no judge calls. Missing enabled defaults to
Off. A request supports up to 16 items and 128 KiB, with a 90-second judging
deadline (an in-flight judge call can finish after it). Remaining cells after a
cap/deadline are explicitly unscored.

Scores are persisted in cc_eval_runs/cc_eval_scores and are visible through the
existing evaluation run APIs. Raw submitted items and output copies are not
persisted. The evaluation stores the source run, application/agent, effective
configuration versions, implementation rubric identity, thresholds, and cost.
An identical submission under unchanged settings returns its recorded result
without judging or charging again. Saving settings does not itself submit work
or schedule a production sampling worker. Never place API keys, prompts, tool
arguments or output text in configuration.

Updates require expected_version. A stale update is rejected with 409. Run
attribution records the first application configuration version and snapshot,
including workspace-default version. Different applications cannot claim the
same run. The setup panel's Check first run reads recorded attribution; it never
sends a synthetic provider call or treats configuration fetch as a successful run.

API
---

* GET/POST /api/w/{workspace}/applications
* GET/PATCH /api/w/{workspace}/applications/{application}
* POST /api/w/{workspace}/applications/{application}/credentials
* POST /api/w/{workspace}/applications/{application}/federation
* GET/PUT /api/w/{workspace}/application-defaults
* GET /api/runtime/application[?agent=registered-agent-id]
* POST /api/runtime/application/evaluate

Dashboard reads require workspace membership; writes require workspace admin.
Runtime reads authenticate the application's own token, not an application ID
supplied by the caller. RLS covers application configuration and run attribution.
The schema migration is additive and idempotent through catalog_store.ensure_schema.
Python and Node provide refreshable workload credentials and application configuration reads.
Node uses ``WorkloadCredential`` and ``await rt.applicationConfig(agentId)``;
AWS request signing in Node is supplied by the caller's AWS SDK. Live Entra, AWS and Databricks interoperability still requires an
environment-specific verification run.

Embedded policy bundles continue to enforce workspace policy. The application
configuration endpoint supplies evaluation settings to the embedded host; it does
not add proxy client-profile restrictions to an embedded policy bundle.
