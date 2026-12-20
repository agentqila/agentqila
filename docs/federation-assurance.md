# Federation, external replay and production assurance

These boundaries extend release 24. They require a rebuilt native extension and
the idempotent schema changes in `metrics/schema.sql` and `catalog_store.py`.
Apply the normal database schema and tenant-role setup before restarting proxy
and dashboard replicas. No service is enabled or deployed by the tests.

## Trust boundaries

Rust owns attestation verification, approval transitions, peer mapping and hop
checks, replay planning and comparison, observer validation and rollout gates.
Python owns bounded network/process I/O and workspace-filtered database work.
There is no Python decision fallback when the native binding is unavailable.

Set `CC_WORKFLOW_VERSION_KEY`, `CC_ENCRYPTION_KEY` (or the existing organization
BYOK configuration), `CC_INSTALL_ID` and `CC_ASSURANCE_SIGNING_KEY` on trusted
hosts. The signing key is a 32-byte hex Ed25519 seed. Use different signing seeds
and unique installation IDs for each installation. Seeds never travel in JSON,
SQL metadata or peer requests. Existing workflow version keys remain stable;
changing one deliberately invalidates keyed revision integrity checks.

Every assurance record is envelope-encrypted with its organization, workspace,
kind and immutable record UUID as authenticated context. Metadata holds fixed
kind/state/purpose codes, UUIDs, keyed digests and actor references, epochs and
times. Content-bearing evidence expires after 30 days. Append-only content-free
head records survive retention, so expiry cannot revive an old root or reset its
epoch. Only the privileged maintenance worker purges ciphertext and expired
nonce/request leases. Tenant connections cannot update or delete assurance
history, heads or nonce records. Workspace erasure removes these records,
including its registered roots. BYOK rotation rewraps envelopes without changing
the payload, HMAC revision, approval or evidence identity.

The dashboard APIs use the authenticated workspace scope and role ceiling.
Registry proposals/approvals, peer agreements and rollout control require
`config` and `write`; replay additionally requires `content`. Receipt ingestion
requires `write`, then independently verifies the observer signature. Reading
full retained payloads requires `content` (and `config` for trust roots).
Metadata lists need `read`. Audit must succeed before a write or disclosure.
Responses use `Cache-Control: no-store`; failures return fixed codes. Sealed
privacy mode refuses these operations and content access.

## Bilateral federation

The existing A2A configuration, approved agent cards, catalog grants and client
profiles remain necessary on both installations. Set
`CC_FEDERATION_PUBLIC_URL` to the externally reachable proxy base ending in
`/federation`. The existing `CC_A2A_ALLOWED_HOSTS` and address checks apply to peer
transport: DNS answers are checked and pinned to the connection, redirects are
refused, and credentials from the caller are never forwarded. HTTP loopback is
available only with the existing `CC_A2A_ALLOW_LOOPBACK_HTTP=1` test switch.

An administrator on each side posts `{"config": ...}` to
`POST /api/assurance/peers`. Required configuration fields are:

- `remote_install`, `remote_workspace`, `remote_url`, `remote_public_key`;
- `local_asset_id`, `allowed_assets`, `remote_allowed_assets`;
- `principal_mappings` from every foreign chain actor to an explicit local actor;
- `local_card_revision`, `remote_card_revision` and a shared new `link_revision`
  (64 lowercase hex characters each);
- `max_hops` (1–8), `expires_at` (Unix seconds, at most one year), `rpm` (1–600)
  and `concurrency` (1–64).

The card pin is checked against the approved local gateway agent serving the
agreement. Use an agreement for the approved card revision being federated;
changing a card requires a new reviewed agreement. The peer's local/remote
fields, asset sets, URLs, signing keys and card revisions must mirror yours.
Foreign role names never confer local authority.

Both sides obtain `POST /api/assurance/peers/{id}/proof`, exchange the returned
short-lived signed proof, then post `{"revision": current_record_revision,
"proof": received_proof}` to `.../{id}/confirm`. Discovery and a proposal alone
grant nothing. Proofs bind purpose, sender/receiver, workspaces, exact approval
body and link revision, and their nonces are consumed durably. A stale record
revision conflicts. `.../{id}/revoke` accepts `{"revision": ...}`. Key rotation,
withdrawal, expiry, changed cards, ambiguous simultaneous active agreements,
unmapped actors and cycles refuse calls. A replacement agreement can supersede
a revoked agreement for the same remote installation.

Authenticated local clients call
`POST /federation-send/{workspace}/{local_peer_uuid}/{remote_asset_id}` on the
proxy with an A2A 1.0 JSON-RPC body. The receiving endpoint is
`POST /federation/{workspace}/{sender_install}` and accepts only body-bound
peer assertions. Supported unary operations are `SendMessage`, `GetTask` and
`CancelTask`; streams and unmediated protocols are refused. Caller-selected
lineage in request bodies is ignored. Verified lineage survives host-issued
A2A delegation tickets and is checked on subsequent cross-install hops.

Both the sending grant/profile and the receiving mapped-actor grant/profile
must allow the call. The receiver invokes the ordinary A2A gateway, which
rechecks catalog policy, current card observations, inbound agent profiles,
governance, quotas and task ownership. Peer nonces and distributed request
leases commit **before** the gateway executes an external effect. Failure or a
disconnect never unconsumes the request. Replies bind the request UUID, body,
purpose, peer keys and link revision, and are accepted only while the agreement
is still current. Forwarding is bounded to 20 seconds, bodies to 1 MiB and
counter leases to 180 seconds. Withdrawal prevents new calls and the release
of subsequent replies; it cannot undo an effect already executed remotely.

## Framework-independent external replay

Register a replay profile with
`POST /api/assurance/registry/replay_profile {"config":{"origin":"adapter-origin",
"image":"registry/agent@sha256:<digest>","timeout_s":30}}`. An immutable local
`sha256:<image-id>` is also accepted. Another authenticated administrator must
approve it with `POST /api/assurance/registry/replay_profile/{id}/approve
{"revision": ...}`. Self-approval is refused; `revoke` withdraws it.

Attach `configuration.external_replay` to a retained workflow snapshot before
its ordinary digest-bound workflow approval:

```json
{
  "schema": 1,
  "profile_id": "<approved-profile-uuid>",
  "initial_input": {"task": "owned test task"},
  "events": [
    {"kind":"model_request","request":{"prompt":"owned test task"}},
    {"kind":"model_response","response":"recorded answer"},
    {"kind":"final_result","result":"recorded answer"}
  ]
}
```

`POST /api/assurance/replay/{workflow_id}/{version_id} {"profile_id": ...}`
requires that exact workflow revision's approval and retained content. The
profile UUID is part of the reviewed definition. The host holds the profile
revision lock through execution and persistence.

The runner creates a preinstalled pinned Linux container with no pulls, network,
host mounts, Docker socket, privileged capabilities or persistent logs. It runs
as UID/GID 65532 with a read-only root, bounded noexec tmpfs, memory, CPU and PID
limits. Actual daemon inspection must confirm isolation before it starts.
stdin/stdout are bounded JSON-lines pipes; stderr is discarded. Docker control
output is also bounded while it is read. Cleanup removes only the container ID
returned by that successful create, including on failure and timeout.

The adapter receives initial input, never future tape operations or responses.
Rust matches each emitted model/tool request to the next approved event before
the broker releases its recorded response or fixture. Changed arguments/order,
extra operations, malformed JSON, an incomplete tape, missing final result,
nonzero exit and output/time limits refuse verification. The transcript and
execution/profile/workflow references are encrypted with bounded retention.
See `examples/external-agent-replay/adapter.py` for a transport shim.

This executes arbitrary implementations **through compatible adapters**. It
does not automatically instrument every unmodified agent or prove a program's
internal behavior. External side effects are isolated from the host and network;
unsupported unmediated protocols are refused. Container isolation is not a
microVM or a defense against a compromised host kernel. Replay evidence never
certifies production outcomes.

## Independently observed production evidence

Register observer roots through `POST /api/assurance/registry/observer`, with
`config.origin`, Ed25519 `config.public_key` (unpadded URL-safe base64) and
`config.categories` from `quality`, `security`, `cost`, `reliability` and
`deployment`. A distinct administrator approves each exact root revision.
Origin names and keys represent operator-reviewed independent observation
services, not a cryptographic proof that two organizations are unrelated.

`POST /api/assurance/rollouts` takes approved, fingerprinted `candidate` and
`baseline` workflow/version references, `observers`, `deployment_observer` and
`policy`. The policy contains `minimum_samples` (20–10000), `window_seconds`
(900–86400), `minimum_quality_ppm` (900000–1000000),
`minimum_success_ppm` (950000–1000000), `max_cost_ratio_ppm` and
`max_latency_ratio_ppm` (1000000–2000000), and `certificate_ttl_s` (30–300).
Candidate and baseline must have distinct definition fingerprints. At least
three independent keys/origins must cover all outcome categories; quality and
security must have different keys and origins for every run. Each observer must
also differ from the observed producer's origin and key.

Start a rollout with
`POST /api/assurance/rollouts/{id}/start {"revision": ...}`. Stages are 5%, 25%,
50%, 95% and 100%. The controller describes and verifies deployment state; it
does **not** deploy software or manufacture observations. An operator's real
deployment service must enact each requested percentage, and an independent
deployment observer must sign its observation. No execution facts can be
submitted through the receipt API.

The trusted production host integrates
`production_execution.execute(pool, workspace, rollout_id, executor)`. The host
generates a run UUID, checks current roots/workflow approvals/deployment/window,
selects an arm natively using a keyed assignment, and commits the assignment
before invoking `executor(reference, run_id)`. The executor must run the selected
immutable reference and return `(result, actual_definition_fingerprint)`.
Compute the actual fingerprint with the native `workflow_production_fingerprint`
operation over the definition really executed; never echo the expected
fingerprint as a substitute. Host failure or a mismatched fingerprint remains
in the assigned-run inventory. This is a trusted host integration point, not
an API for untrusted agents to assert provenance.

Independent observers sign canonical body bytes with the same domain-separated
`assurance.sign` contract, using their registered observer UUID as issuer and
`CC_INSTALL_ID` as audience. Submit `{"observer_id": ..., "token": ..., "body":
"<exact signed JSON>"}` to
`POST /api/assurance/receipts/{deployment|outcome}/{rollout_id}`. Signatures bind
purpose, workspace, run/rollout UUID, revision, nonce and expiry. Native validation
checks time, purpose and scope, and the nonce is consumed in the same transaction
as evidence persistence. Request bodies cannot introduce a key, approval,
production flag or execution record.

Deployment body fields are `schema:1`, `rollout_id`, `window_id`, `revision`,
`deployment_id`, `percent`, `environment:"production"`, `observed_at`,
`producer_origin` and `producer_public_key`. Purpose is `deployment_observation`,
object UUID is the rollout, and revision is the candidate digest (baseline
digest for a zero-percent rollback). Outcome body fields are `schema:1`,
`run_id`, `rollout_id`, `window_id`, `revision`, `arm`, `category`, `measured_at`,
`value` and `latency_ms`. Purpose is `production_outcome`, object UUID is the
run, and revision is its selected workflow digest. Outcomes must match a
completed server-recorded production execution in the exact deployment/window.
Binary quality/security/reliability values are 0/1; cost uses consistent integer
units. Transport authentication does not replace observer authentication.

Advance with `.../{id}/advance {"revision": ...}` only after the complete window
and all assigned runs' four observations are present. No client-supplied subset
is accepted. Gates compare candidate quality, success, cost and p95 latency with
baseline, require zero security failures, and reject duplicate, stale,
self-reported, unassigned or invalidated evidence. Full deployment needs a new
100% observation window; its baseline is the preceding bounded 95% window.
The latest deployment's observation starts the window if necessary. A changed
deployment within a window invalidates its older executions. Failed gates or
trust/artifact drift require rollback. `abort` is available independently of
outcome-root health; `rollback_confirm` requires a fresh signed zero-percent
observation of the baseline from the approved deployment observer.

Certification signs the exact workflow/deployment/window and lasts at most five
minutes. Checks re-read current observer epochs, workflow head/approval and the
workspace approval-policy revision (including its update timestamp),
deployment revision and local signer key. Expiry, root/key withdrawal or
rotation, artifact changes, a later deployment receipt or rollback invalidate
it. `POST /api/workbench/workflows/{workflow_id}/versions/{version_id}/promote`
with `{"target":"production","rollout_id": ...}` requires this current
certificate **and** the existing workflow approval. Existing diagnostic baseline,
regression-case and release-gate targets retain their prior meaning.

## Verification and deployment limits

`test_federation_pg.py` uses two owned HTTP installations and fake agents through
the real catalog/A2A gates. `test_external_replay.py` uses actual disposable
containers. `test_assurance_pg.py` uses fake independently signing observers and
deployment hosts on disposable Postgres, including a controlled clock for the
full multi-stage rollout. These are executable tests, not production evidence.
They never contact a real observer, deploy production code or certify a real
installation. RLS inventory, leakage classification, envelope rewrap and
workspace-erasure tests cover the added stores.
