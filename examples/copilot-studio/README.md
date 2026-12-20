# Microsoft Copilot Studio

Copilot Studio agents run entirely inside Microsoft's service. The one hook is the **external threat detection** webhook: before
each tool, topic or knowledge call the agent asks an HTTPS endpoint you configure and obeys `blockAction`. `serve.py` is that endpoint,
answered by AgentQila's tool check (Rust, `rt.tool_call`). Contract:
[Microsoft Learn](https://learn.microsoft.com/en-us/microsoft-copilot-studio/external-security-webhooks-interface-developers) (read 2026-11-21).
Spec: the cloud agent wiring spec.

**Status:** cloud: called as Copilot Studio calls it. `demo.py` runs the real WSGI app (`make_app`) and the real Rust token validator
on a loopback port and posts the documented requests with an RS256 bearer token. The **one stand-in is the identity provider**: a
key pair made by the script plays Microsoft Entra, and its public key reaches the verifier through `fetch_json` (nothing is fetched from
Microsoft). Not run against a Copilot Studio tenant. **Nothing was deployed and no cloud API was called by this demo.** Deployment steps below are marked "not executed by us".

## What it shows

- `POST /validate` and `POST /analyze-tool-execution` as documented, with authentication: signature, issuer, audience, expiry and the
  calling application's id are all checked; a caller not on the allow list gets 401.
- The tool verdict is the workspace's real decision: a tool the admin registered and put on the application's use list is allowed;
  anything else is blocked (`blockAction: true`, reason `unregistered`).
- It decides on the tool **name** only: it never reads the planner context, the input values or any message, and stores none of it.
- Limits (Microsoft): Copilot Studio waits 1 s; if you do not answer in time the tool runs (or is blocked, if you set the environment to
  block on error: do that in production after measuring latency). Only generative-orchestration agents; no prompt or answer visibility;
  allow or block only.

## Prerequisites

- Python 3.10 or newer, and Docker (the runner starts a throwaway Postgres container and removes it) or an admin DSN of a
  throwaway Postgres server you can write to (`--dsn`, or `CC_DEMO_DSN`).
- A source checkout with AgentQila installed into your virtual environment (it is not on PyPI yet): see the [quick start](../../docs-site/docs/getting-started/quick-start.md).

## Install

```bash
python -m venv .venv
source .venv/bin/activate      # Windows PowerShell: .venv\Scripts\Activate.ps1
(cd python && maturin develop --extras dashboard)
pip install -r examples/copilot-studio/requirements.txt
```

## Run it locally, no key and no Microsoft account

```bash
python examples/run_demo.py copilot-studio
```

Nothing touches `~/.context-compiler`, the live dashboard (8741) or the live proxy (8760): the runner uses free
loopback ports, a temp HOME and data directory, and a scratch database whose name starts `cc_test`.

What a run printed:

```text
starting the scratch stack (real dashboard) ...

admin step (what an admin does in the dashboard): registered ['lookup_customers'] and added it to the application's use list; every other tool is withheld

copilot-studio: Microsoft Copilot Studio threat-detection webhook (no model call: the platform asks AgentQila about each tool):
    POST /validate                      -> 200 {'isSuccessful': True, 'status': 'OK'}
    analyze-tool-execution lookup_customers      -> 200 blockAction=False reason=-
    analyze-tool-execution delete_all_customers  -> 200 blockAction=True reason=unregistered
    caller not on the allow list        -> 401 authentication failed
    expired token                       -> 401 authentication failed

figures read back
------------------------------------------------------------------------------
tool decisions the dashboard stored (rows of cc_tool_decisions in the scratch database):
  tool=<name>  outcome=<allowed|withheld>  count=<n>   (one row per verdict)
  execution events stored: <n>
the dashboard's own summary (GET /api/tool-decisions/summary) counts the same verdicts

dashboard: http://127.0.0.1:<port>/w/<workspace>/guard/tools   (sign-in: user and password in <temp dir>\signin.txt; the stack is removed when this runner exits)
```

## Where to look in the dashboard

Add `--keep`, sign in with the user and password in the `signin.txt` the runner names, and open, as an admin, **Account > Tools**: the
registered tool and the unregistered-tool policy `withhold` are what produced the verdicts. Each verdict is stored (tool name and outcome only, never arguments): the webhook opens a minimal run of its own, because the embedded runtime stores a tool decision only under a run, and the dashboard's tool-decision summary counts them.

## Put it in your own project

`serve.py` is the whole endpoint (set `CC_URL`, the credential, `ENTRA_TENANT_ID`, `ENTRA_AUDIENCE`, `COPILOT_APP_IDS`):

```python
app = make_app(Runtime.from_env(), entra_verifier(tenant_id=..., audience=..., allowed_app_ids=[...]))
```

Without `CC_URL` every tool is blocked (fail closed).

## Run it against a real provider

There is no model call here, so there is nothing to point at a provider. The verdicts come from your own dashboard: set `CC_URL` and a
credential (`aq init --embedded`) and run `python examples/copilot-studio/demo.py` to exercise your own workspace's tool policy (the stand-in
Entra key is still used; the real Entra needs your tenant, see below).

## Real deployment (not executed by us)

These steps follow Microsoft's documentation. They were **not run**.

1. Register an app for the endpoint in Entra; expose a scope whose base is the endpoint's origin; note the Copilot Studio calling
   application's id.
2. Build and host the container behind HTTPS (for example Azure Container Apps) with `CC_URL`, the credential, `ENTRA_TENANT_ID`,
   `ENTRA_AUDIENCE`, `COPILOT_APP_IDS`. Keep secrets in Key Vault references, not in the image. (Build a wheel of your checkout into
   `wheels/` first; see the `Dockerfile` comment.)
3. Power Platform admin center: per environment, Security > Threat detection > Additional threat detection > add the endpoint; enable
   sharing data with the provider.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| 401 `authentication failed` | The token's signature, issuer, audience, expiry or `azp` is wrong, or the keys could not be fetched (the verifier refuses). |
| Every tool blocked with `cc_not_configured` | `CC_URL` or the credential is missing in the endpoint's environment. |
| Tools run although the endpoint says block | Copilot Studio allows a tool when no answer arrives within 1 s: keep the bundle warm and host near the tenant. |
| `ModuleNotFoundError: cryptography` | `pip install -r examples/copilot-studio/requirements.txt` (only the local stand-in key pair uses it). |
