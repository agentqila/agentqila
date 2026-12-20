# Google: Cloud Run and Agent Runtime (Vertex AI Agent Engine) with Gemini

A container that calls Gemini through the `google-genai` client, with one import. The same file runs on Cloud Run, or as code
deployed to Google's Agent Runtime by source or container. Analysis and sources: the cloud agent wiring spec.

**Status:** cloud: container shape. `main.py` ran locally as the container runs it (`python main.py`, serving `POST /ask` and
`GET /healthz`), with the real `google-genai` 3.6.1 and FastAPI, against the labelled scripted provider (a Gemini
`generateContent`-shaped endpoint). **Nothing was deployed and no cloud API was called by this demo.** Deployment steps below are marked "not executed by us".

## What it shows

- `import context_compiler.autowire` before the client is created governs every `google-genai` client.
- The SDK runs the tool itself (automatic function calling) and sends its result back; the secret guard blocks the secret-shaped
  string. Gemini requests are not compressed (compression covers Anthropic messages and OpenAI chat), so the token figure
  barely moves; the rows and the guard are the point.
- For an ADK agent (OpenAI-compatible model in the demo, Gemini in production) see [google-adk](../google-adk/README.md):
  `root_agent = cc.govern(root_agent)`.
- Google's managed services (Gemini Enterprise, Agent Designer) make model calls AgentQila cannot see: only code you deploy.

## Prerequisites

- Python 3.10 or newer, and Docker (the runner starts a throwaway Postgres container and removes it) or an admin DSN of a
  throwaway Postgres server you can write to (`--dsn`, or `CC_DEMO_DSN`).
- A source checkout with AgentQila installed into your virtual environment (it is not on PyPI yet): see the [quick start](../../docs-site/docs/getting-started/quick-start.md).

## Install

```bash
python -m venv .venv
source .venv/bin/activate      # Windows PowerShell: .venv\Scripts\Activate.ps1
(cd python && maturin develop --extras dashboard)
pip install -r examples/google-agent-runtime/requirements.txt
```

## Run it locally, no key and no Google account

```bash
python examples/run_demo.py google-agent-runtime
```

Nothing touches `~/.context-compiler`, the live dashboard (8741) or the live proxy (8760): the runner uses free
loopback ports, a temp HOME and data directory, and a scratch database whose name starts `cc_test`. The runner starts `main.py` twice (first with `CC_AUTOWIRE=off`, then wired), posts the two prompts to `/ask`, and reads
the dashboard rows back. The model endpoint is the scripted provider (`DEMO_GEMINI_BASE_URL`).

What a run printed:

```text
starting the scratch stack (real dashboard) ...

[1/2] google-agent-runtime container WITHOUT AgentQila (CC_AUTOWIRE=off), against the [scripted provider]:
    container up on 127.0.0.1:53688 (/healthz answers)
    tool turn   -> POST /ask -> HTTP 200: {"text": "[scripted provider] received about 5058 input tokens."}
    secret turn -> POST /ask -> HTTP 200: {"text": "[scripted provider] received about 5084 input tokens."}

[2/2] google-agent-runtime container WITH AgentQila, against the [scripted provider]:
    container up on 127.0.0.1:59324 (/healthz answers)
    tool turn   -> POST /ask -> HTTP 200: {"text": "[scripted provider] received about 5058 input tokens."}
    secret turn -> POST /ask -> HTTP 200: {"text": "[scripted provider] received about 5045 input tokens."}

figures read back
------------------------------------------------------------------------------
provider input tokens, same script, measured by the [scripted provider] (its own estimate of the bytes it was sent):
  without AgentQila: 10402
  with AgentQila:    10324   saved 78 (1%)
  provider calls: 4 without, 4 with
dashboard rows (read back from the dashboard API):
  path=embedded  runs=4 requests=4 input_tokens=10324 cost_usd=0.001606 compression_tokens_saved=0 warned=0 blocked=2
guard rule firings: embedded:blocked, embedded:blocked

dashboard: http://127.0.0.1:<port>/w/<workspace>/runs   (sign-in: user and password in <temp dir>\signin.txt; the stack is removed when this runner exits)
```

## Where to look in the dashboard

Add `--keep`, sign in with the user and password in the `signin.txt` the runner names, and open:

- **Runs** (`/w/<workspace>/runs`): one row per run, `path=embedded`, with `requests`, `input_tokens`, `cost_usd`, `blocked`.
- **Guard > Security** (`/w/<workspace>/guard/security`): the secret-shaped string in the second turn and the action taken.
- **Runs > Topology** (`/w/<workspace>/runs/topology`) and the agent registry: the stages that ran per request.
- **Cost > Savings** (`/w/<workspace>/cost/savings`).

## Put it in your own project

```python
import context_compiler.autowire        # first import
from google import genai

client = genai.Client(vertexai=True, project="<project>", location="us-central1")   # governed
```

## Run it against a real provider (still local)

`--live` runs the same container locally against **Gemini on Vertex AI with your own Google identity**; it deploys nothing.

```bash
gcloud auth application-default login
export GOOGLE_CLOUD_PROJECT=<your project>      # PowerShell: $env:GOOGLE_CLOUD_PROJECT = "<your project>"
python examples/run_demo.py google-agent-runtime --live
```

## Real deployment (not executed by us)

These steps follow Google's documentation and the AgentQila spec. They were **not run**: no image was built, nothing deployed.

Cloud Run (build a wheel of your checkout for `x86_64-unknown-linux-gnu` into `wheels/` first; see the `Dockerfile` comment):

```text
gcloud run deploy cc-agent --source . --region us-central1 \
  --set-env-vars CC_URL=https://cc.example.com,GOOGLE_CLOUD_PROJECT=<project> \
  --set-secrets CC_CLIENT_SECRET=cc-client-secret:latest \
  --set-env-vars CC_CLIENT_ID=<service principal id>,CC_WORKSPACE=<workspace>
```

Secrets come from Secret Manager (`--set-secrets`), never the image. Egress to `CC_URL` needs no extra setup unless the service
uses a VPC connector with restricted egress.

Agent Runtime (source or container deploy): pass the same variables in the deploy config (`env_vars={"CC_URL": ..., "CC_CLIENT_ID": ...,
"CC_WORKSPACE": ...}`) and the credential as a Secret Manager reference in `secret_env` (grant the runtime identity
`roles/secretmanager.secretAccessor` on that secret only). With a Private Service Connect interface or an Agent Gateway egress
policy in place, add `CC_URL`'s host to the allow list (exact host, default-deny). Check the current parameter names in Google's
"Deploy an agent" page before use; they have changed between SDK releases.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `no run rows were written` | The container was stopped before the runtime's uploader drained; the runner waits 15 s after the calls. |
| `KeyError: 'GOOGLE_CLOUD_PROJECT'` | Only with `--live` or in the cloud: set it. The runner's scripted run uses an API-key client against the stand-in. |
| Calls refused with `policy_unavailable` | The container cannot reach `CC_URL` (egress rules). The runtime refuses what it cannot decide (fail closed). |
| `no Postgres for the scratch database` | Start Docker or pass `--dsn`. |
