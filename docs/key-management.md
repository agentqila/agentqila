# Key management (bring your own key)

Stored content in Encrypted privacy mode can be protected by a master key that lives in your own key service. This installation never holds that key; it asks the service to wrap and unwrap short-lived data keys.

## How it works

- Your key service holds the customer master key (CMK): AWS KMS, Azure Key Vault or Google Cloud KMS. One CMK per organization.
- Each stored value is sealed (AES-256-GCM) with its own random data key (DEK). The DEK is stored next to it only in wrapped form, together with the key id and version: `ccenc2:<key id>:<version>:<wrapped DEK>:<nonce+ciphertext>`.
- The organization, workspace and `table.column` are authenticated data. A value copied to another org, workspace or column does not open.
- Reading unwraps the DEK through the key service. Unwrapped DEKs are cached in memory for 30 seconds (`CC_KMS_DEK_TTL_S`), at most 1024 (`CC_KMS_DEK_CACHE_MAX`), and wiped on expiry.
- Without a key service key an organization keeps using the installation key (`CC_ENCRYPTION_KEY`, values starting `ccenc1:`). Those values always still read.

## Set it up

1. Install the extra for your cloud on the proxy and dashboard host: `agentqila[kms-aws]`, `[kms-azure]` or `[kms-gcp]`. Credentials come from the host as usual (environment, instance role, workload identity); none is stored by AgentQila.
2. Give the host identity permission to wrap and unwrap with the key (AWS `kms:Encrypt`, `kms:Decrypt`, `kms:DescribeKey`; Azure `wrapKey`, `unwrapKey`, `get`; GCP `cloudkms.cryptoKeyVersions.useToEncrypt`/`useToDecrypt` and `cloudkms.cryptoKeys.get`).
3. Settings > Content privacy > Key management: choose the provider, paste the key reference (ARN, key URL or resource name) and press Use this key. The key must answer and wrap and unwrap a probe before it is saved.
4. Choose Encrypted mode. New content is written as `ccenc2:` envelopes. Stored content is not converted.

API (org admins): `GET/PUT /api/account/key-management`, `POST .../rotate`, `POST .../disable`, `POST .../enable`.

## Rotation

Rotate re-wraps the data keys of stored content under the current key; the content itself is not re-encrypted. Use it after the key service rotated the key, or with a new `key_ref` to move to a different CMK. It works in passes of up to 1000 rows; run it again while it says more remain. Coverage includes content pairs, retained workflow artifacts, experiments and rule revisions. Texts stored through other paths (including prompt versions and finding quotes) are not proven covered; they stay under the key that wrote them. `more: false` means the supported-store scan finished, not that the old key can be retired. The API returns `coverage_complete: false`, `unverified_stores`, and `safe_to_retire_old_key: false`; keep old keys enabled.

## Revoking access (crypto-shredding)

- In your key service: disable or schedule deletion of the CMK. Reads then fail with `key_disabled` or `key_destroyed`, once the 30 second cache has expired. Nothing new can be written. The Privacy page shows the key as revoked. A disabled key can be enabled again; a destroyed one cannot.
- In this console: Disable key switches the organization off at once (cached keys are dropped); Enable reverses it. This is audit-logged before it takes effect.

If the key service is unreachable the same fail-closed rule applies: reads and writes fail with `key_unavailable`, and nothing is stored in the clear.

## Audit

Configure, rotate, disable and enable (and their refusals) are audit-log rows with the actor, org, provider and key reference. A database-backed key ring now commits each wrap, unwrap (including cache hits) and rewrap to `cc_audit_log` in an independent transaction, with an explicit organization and a content-free allowlist. A custom audit callback replaces this default sink. No event carries a key, a data key or text. Key status exposes persisted/failed counters and audit state; the page shows degraded delivery. These counters cover this process lifetime. Callback failure still does not stop the cryptographic operation (the native callback contract ignores errors); there is no retry outbox or tamper-evident export yet. A failed delivery is therefore a known audit gap, not a durable event.

## Honest limits

- The proxy holds plaintext in memory while it forwards a request, and unwrapped data keys for up to the cache time. A key service protects data at rest and gives revocation. It does not protect against memory inspection of a running process.
- Azure Key Vault wrapping has no authenticated-data field; the context binding comes from the AES-GCM seal, which is enforced for every provider.
- No dashboard page decrypts stored content; the application's read path is `privacy_mode.decrypt`.
- The AWS, Azure and GCP adapters have been tested against fakes only.
