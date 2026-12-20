# Model connections

AgentQila uses models for several different jobs: the agent's own traffic, scoring sessions, summarising content,
telling what kind of content a block is. Each job used to have its own settings under its own name. A **model connection**
and a **model role** replace that with two ideas.

## Two ideas

A **model connection** is one place a model can be reached.

| Field | Meaning |
|---|---|
| Name | what you call it |
| Provider | a dropdown: Anthropic, OpenAI, Azure OpenAI, AWS Bedrock, Google Vertex AI, Mistral, OpenRouter, Ollama, LM Studio, vLLM, LiteLLM, or any OpenAI-compatible endpoint |
| Endpoint | the URL; each provider has a default, and Bedrock and Vertex derive it from the region |
| Credential | a **reference** to the key, never the key: `env:NAME` (an environment variable on the server) or `file:/path`. Local models need none |
| Data class | `local` (this machine), `self hosted` (your own network) or `third party` (anyone else) |
| Content allowed | for a third-party connection, how much content an admin allows it to receive: none, redacted or full |
| Models and prices | the model names, and USD per million tokens in and out. A blank price is shown as **unknown**, never as zero |

A **model role** is one job. There are six, and each has one place to configure it.

| Role | Job | If the model cannot be used |
|---|---|---|
| Upstream | the agent's own model traffic | the caller sees the error |
| Judge | scores sessions for evaluation | no score this time; the job is retried |
| Compressor | a small model that summarises content to save tokens (off until you turn it on) | deterministic compression is used |
| Classifier | tells what kind of content a block is, including the Jev model | the rules decide |
| Router | chooses a model or compression level per request (experimental, off) | the default path |
| Shadow run | re-sends a sampled request uncompressed to measure the real saving (off; needs a priced model; spends money, see [How we count](how-we-count.md)) | no shadow call is made |
| Embedder | turns text into vectors | the deterministic path |

Everything else picks a role, not a model: a judge picks the Judge role, compression picks the Compressor role.

## What a model may see

The rule is decided in the Rust core, not in a page or a script. How much of a request a model may be sent is
`metadata only` (counts, ids and codes), `redacted` (text with secrets and personal data removed) or `full`. The effective
level is the least of what the role needs, what the scope's content policy allows (the privacy mode and content storage
already set on the Protection page), and what the connection's data class allows:

* A **local** or **self-hosted** connection is limited only by the scope's content policy.
* A **third-party** connection receives no content at all unless the connection's own **content allowed** says so (redacted
  or full) and the scope's policy permits at least that much. Nobody can grant it by sending a request: only the connection
  does. Redaction must be available, or only full text that was explicitly allowed can go.
* A role that needs more than it may get is refused when you bind it, with the reason in plain words, and a **fallback**
  must pass the same check.

A hosted service (Anthropic, OpenAI and the others) is always `third party`; a connection that claims to be `local` must be
on this machine's loopback address; `self hosted` needs an address on your own network.

## Recommended, and when a small model is worth it

The core marks a **Recommended** model per role: a small local model (8B parameters or fewer) for the Classifier and
Compressor, a stronger model for the Judge, an embedding model for the Embedder. The Router is never recommended; it must
prove itself first.

A small model on the Compressor role has to earn its place. Over a sampled shadow run the core compares tokens saved
beyond deterministic compression, latency added, cost added (zero for a local model) and a quality guard from the existing
evaluation scores. The answer is `keep`, `not worth it on your traffic` (with the reason: quality got worse, too slow, saves
too little, costs more than it saves) or `insufficient data`.

Failure never blocks a request. On a timeout, an error, an unhealthy connection, an exhausted cap or a refused guard, the
fallback is used if there is one; otherwise the Compressor, Classifier, Router and Embedder fail open to the deterministic
path. Each fallback and each fail-open is counted and shown.

## Spend

A daily cap per role. A hosted model with an unknown price cannot be capped, so the Judge refuses it and the spend gate
denies it. The kill switch of the judges applies. A local model costs nothing and is known to.

## Your existing settings keep working

The older settings still decide today. The Judge's `CC_EVAL_JUDGE_*` and evaluation-judging settings, the prompt clarity
model's `CC_CLARITY_JUDGE_*` and `CC_UPSTREAM` are read and shown as the role bindings **in force**, read-only, with the
name of the setting that decided each. Nothing about how they behave has changed. Bindings you store on the Model
connections page are recorded and not yet followed by the judges, the proxy or the compressor; moving each onto roles
happens in later releases, and the old settings are deprecated only then.

## From the command line

```bash
agentqila models list
agentqila models explain judge --content full
agentqila models test classifier
```

`list` shows each role and the model in force; `explain` says why, what the role may be sent under a given content policy
and what happens on failure; `test` sends the single word `ping` to the connection's own endpoint and reports an error class
and a latency bucket. It never prints a key or a reply.

## Setting one up

Open **Admin console > Connections > Model connections** (also in the API: see `models` in
[API routes](../reference/api.md)). The page shows the six roles with the model **in force today**, a guided setup with three
doors, a bind check and a small-model helper; see the [dashboard tour](../guides/dashboard-tour.md#model-connections). The
three doors are **Local small model
(Ollama)**, **Hosted API (bring your key)** and **My own endpoint (OpenAI-compatible)**. Each connection can be tested (the
single word `ping`, answer reduced to an error class and a latency bucket), and a local Ollama or any OpenAI-compatible
endpoint can list its models (**discover** asks only that connection's own endpoint, or one fixed loopback address for a
local Ollama; nothing on the network is scanned).

The page keeps the same two labels apart on every card: **in force today** (the setting-derived binding, which still decides)
and **stored** (recorded, applies when roles are switched on, coming). Every dropdown on it, the providers, the doors, the
data classes and the content levels, is read from the server's schema; the Recommended badge, the cost line, the bind
verdict and the small-model verdict are the core's answers, shown in words.

Changing connections and bindings needs workspace admin; every change is audited before it is applied.
