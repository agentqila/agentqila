# Encrypted, versioned workflow storage

The application now stores workflow revisions in PostgreSQL, including the user prompt, conversation messages, assistant responses, context/configuration and ordered tool/policy/transformation events. Saving an edit appends a revision; it never overwrites a prior snapshot. This is application version control, separate from Git.

Content capture is **off by default**. A metadata-only revision stores IDs, counts, timestamps, opaque actor references and a workspace-keyed digest. Explicit capture stores the canonical snapshot **only as authenticated envelope ciphertext**, even when the installation otherwise uses Standard privacy mode. Sealed mode refuses content capture and reveal. Known secrets are removed by the existing Rust secret guard before versioning; ordinary prompt/response text, including personal information, is preserved inside encryption rather than tokenized. JSON whitespace/key ordering is not part of the logical version.

## Encryption and keys

The existing Rust `EnvelopeCrypto` generates a fresh data-encryption key and encrypts content with AES-GCM. Its key provider wraps that data key. Stored envelopes contain ciphertext, nonces, authentication tags and wrapped keys; they do not contain the plaintext wrapping key. AAD binds the organization, workspace and workflow/version or experiment context. Reads also check the enclosed context and snapshot digest. Moving ciphertext to another workspace or revision fails closed.

The application reuses `key_management.encrypt_for` and its existing AWS KMS, Azure Key Vault and GCP KMS adapters. When an organization has a configured key service, encryption/decryption go through that provider using the application's workload credentials. Provider failure or a disabled key never causes a plaintext fallback. Without an organization provider, the local provider uses **`CC_ENCRYPTION_KEY`** (64 hex characters) from the application environment/secret manager. Local mode still uses envelope encryption. No key is stored in the workflow tables or returned to the browser/CLI.

Set **`CC_WORKFLOW_VERSION_KEY`** to a separate, stable, random 32-byte key represented as 64 hex characters. Rust uses it for workspace-bound revision digests and opaque actor references. Supply it through the application's secret manager/environment, not a tracked config file or database row. Keep it stable and backed up: replacing it invalidates existing revision verification and actor matching. It is distinct from the CLI's private adapter key and from the encryption wrapping key.

Cloud key providers are already wired; actual cloud credentials, permissions and provider behavior must be validated in the integration environment. Tests use a fake wrapping service and verify disabled-key refusal. The rotation job now scans content pairs, retained workflow artifacts, experiment reports and install-global rule history in bounded batches. Continue with the returned `last` cursor while `more` is true. Cursors pin the current key version. Keep old wrapping keys enabled until a complete pass has no failed rows; repair failures and restart a full pass before retirement. SQL owner updates may replace wrapping headers only, preserving encrypted payload bytes and revision metadata. Do not replace a local wrapping key or switch provider families without migrating existing envelopes.

Encryption protects database rows, database backups and replicated workflow content. The running application necessarily sees plaintext in memory while validating, processing or revealing authorized content. It does not defend against an attacker controlling the application host or its KMS identity. API content reads require the existing content permission and workspace access; authenticated authorized users can deliberately reveal their stored data. Enforce HTTPS for the deployed dashboard/API. No plaintext original-content sidecar or new application-managed plaintext snapshot file is written by this storage path. Other features' historical stores are not rewritten by this change.

## Workflow and approval behavior

Open **Quality → Compare setups → Encrypted workflow history** (also available beside request investigations). Load history or create a workflow. The prompt has its own field; the complete JSON editor holds all conversation turns, responses, events, configuration and an optional supported investigation case. It does not use browser localStorage/sessionStorage for this content. Existing content is fetched only after Reveal; responses use `Cache-Control: no-store`. Authentication/permission changes clear revealed content from the component.

A snapshot has this shape:

```json
{
  "schema": 1,
  "messages": [
    {"role": "user", "content": "The user prompt"},
    {"role": "assistant", "content": "The response"}
  ],
  "events": [
    {"kind": "tool_result", "evidence": "operator_supplied", "payload": {"arguments": {}, "result": "recorded result"}}
  ],
  "configuration": {"policy_version": "pinned-policy-version", "application_revision": "commit-or-release"},
  "case": null
}
```

Messages and events preserve order. Event kinds are message, transformation, tool_proposal, policy_decision, tool_result, model_result and failure. Ingested history is explicitly operator supplied, not independently verified production provenance. Configuration is an immutable supplied snapshot, not a claim that deployed infrastructure actually used those settings. Automatic recording of every external agent/filesystem operation is not implemented.

A supported `case` uses `examples/workbench/context-case.json`; its workspace must match the selected workspace and its input must equal the last user message. Generic multi-turn workflows can be archived and compared; controlled execution currently uses the supplied Chat Completions case adapter, not arbitrary orchestration replay.

Every append supplies the expected parent revision. Concurrent edits cannot overwrite one another; one succeeds and a stale writer gets HTTP 409. Approval is a separate authenticated operation by a principal different from the revision author. It applies only to that version ID. New versions inherit no approval; old approved versions retain their historical approval. SQL triggers and restricted tenant grants prevent overwriting revision, review or ciphertext rows. Ciphertext may be deleted for privacy/retention while immutable metadata remains.

## Execute a pinned revision without plaintext artifact files

The server does not execute arbitrary code or live tools. After an authorized second account reviews a captured revision, run it from the local adapter:

```powershell
# CC_WORKFLOW_TOKEN: authenticated application bearer token with access to this workspace.
# CC_WORKBENCH_API_KEY: model credential, only if the pinned HTTPS model endpoint requires it.
python -m context_compiler.workbench --key .\adapter.workbench.key --allow-content run-version --server https://your-application.example --workspace ws_example --workflow WORKFLOW_UUID --version VERSION_UUID --allow-model-calls
```

Create the private local adapter key using the existing `init-key` command if needed. It is not the server encryption key. The command fetches the exact approved revision over the authenticated API, uses plaintext only in process memory, then uploads the result to the application for encryption. It writes no snapshot/report file. The application token is sent only to the application; the separate model credential is sent only to the pinned model endpoint. Requests use the existing checked/pinned network transport without redirects. Plain HTTP application access is allowed only to loopback in local mode; deployed use requires HTTPS.

Unlike the original score-only local command, `run-version` captures model request bodies, response bodies/usage and consumed fixture results in the encrypted report. Authorization headers and credentials are excluded. A shared 3 MiB transcript budget and bounded model replies stop further calls before exceeding capture capacity; incomplete experiments retain their captured prefix rather than silently dropping content. The supported adapter's tool fixtures never contact live systems. Imported execution remains operator supplied from the server's perspective; it is not certified observation or deployment approval. Reports pin workflow ID, exact version ID and digest. The server rejects mismatched references and unreviewed/expired/deleted versions. Production promotion stays disabled.

## Retention, schema and API

Capture retention is 1–365 days (default 30). Content reads stop immediately after expiry. Reports expire no later than their source snapshot. Expired ciphertext is physically purged on subsequent workflow writes; there is no new background TTL scheduler. An authorized config administrator can explicitly delete a revision's ciphertext and reports. History metadata and version/review IDs remain. Backup retention and deletion are deployment responsibilities.

Five tables are appended to `metrics/schema.sql`: `cc_workflows`, `cc_workflow_versions`, `cc_workflow_artifacts`, `cc_workflow_reviews`, `cc_workflow_experiments`. The dashboard applies this block before setting up tenant RLS. Every table is workspace scoped; all store queries include workspace predicates. Revisions/reviews grant only SELECT/INSERT to the tenant role; ciphertext tables grant SELECT/INSERT/DELETE, not UPDATE. Ciphertext columns reject plaintext formats at the SQL level.

API base: `/api/workbench/workflows`. List workflows; list/append `/{workflow}/versions`; read `/{workflow}/versions/{version}` (metadata, or `?content=1` for authorized reveal); POST `/review`; GET `/compare?other=VERSION_UUID`; list/POST `/experiments`; reveal `/experiments/{experiment}`; DELETE `/content`. Content disclosure and mutations require a successful strict audit attempt record containing IDs/action only, never prompt/response bodies. Ordinary write permission cannot reveal content or erase it. No request-time DDL is performed.

Leakage classes `workflow_ciphertext` and `workflow_metadata` cover the new sinks. Real-PostgreSQL canary tests verify absence of prompt, response, PII and secret canaries from raw database cells; authorized decryption restores permitted content. The proxy sandbox does not call this separate explicit workflow-ingestion API and does not claim those paths as end-to-end exercised.


### Replay and diagnostic release evidence

The authenticated Python `workflow_client.Client` exposes `replay(workflow, version, experiment, arm="candidate", trial=0)` and `release_evidence(workflow, version, sources, criteria={})`. Replay POSTs to `/api/workbench/workflows/{workflow}/versions/{version}/experiments/{experiment}/replay` with `{"arm":"candidate","trial":0}`. It checks recorded requests against the approved case and verifies exact ordered fixture results without calling models or tools. It persists a new encrypted report and returns metadata.

Release assessment POSTs to the revision's `/release-evidence` endpoint with `sources` (1 to 100 objects containing `workflow_id`, `version_id`, `experiment_id`) and `criteria`. Defaults are 20 distinct cases, minimum quality 0.9, maximum cost ratio 1.1 and maximum p95 latency ratio 1.2. The minimum case threshold cannot be below 3. Missing transcripts/usage/latency, duplicate inputs, configuration mismatch or invalid receipts refuse diagnostic gates. All sources must be approved, available and in the caller's workspace. Results, signed receipts, evaluator version, pinned configuration and source references are stored encrypted. These are diagnostic gates over operator-supplied recordings and rates; production promotion remains refused.

The run page's Trace tab also offers Flight recorder. It shows message structure, transformation stages, exact rule references, linked tool observations, latency and usage without capturing prompt or response text. A reported tool result is not proof of independent execution.
