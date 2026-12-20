# Enterprise readiness check

## Workforce privacy and GDPR follow-up (2026-11-12)

The [works-council profile](privacy/works-council-profile.md) enforces a local-loopback relay with activity recording disabled. It does not provide shared-mode anonymous analytics or erase historical data. The employee information/negotiation annex describes its scope and remaining client/provider/host visibility.

The [GDPR article map](privacy/gdpr-article-map.md), [DPIA template](privacy/dpia-template.md) and [deployment processor register](privacy/subprocessors.md) now provide review material. They are not completed deployment assessments or a compliance claim. An [operator-reviewed data-subject export/erase workflow](privacy/data-subject-requests.md) handles selected activity records, with transactional erasure and explicit manual coverage exceptions.

Still open: complete data discovery and rights fulfilment across all destinations, organisation-wide erasure, automated backup purge/restore reconciliation, verified end-to-end retention and residency, actual processor agreements and deployment-specific legal/DPO/council approval. The historical assessment below must not be read as saying these new documents and scoped workflows do not exist.

## Current implementation follow-up (2026-11-11)

The assessment below is a historical November 4 snapshot, not a current feature inventory.
MFA (local TOTP and SSO claims), SAML, cloud KMS envelope adapters, CI dependency auditing,
secret scanning and hashed deployment dependencies now exist. Their presence alone does
not prove real-provider interoperability or a production deployment.

This follow-up changes the following behavior:

- `/api/audit` returns HTTP 503 `audit_unavailable` when storage is absent or the query fails;
  an unavailable trail no longer appears to be an empty successful read. Database details stay private.
- Database-backed key rings persist content-free key operations to the org-scoped audit table,
  including cached unwraps. Delivery failures are counted and surfaced in key status and the UI.
  Native callbacks still ignore exceptions: durable retry and strict audit-before-release remain open.
- Rotation explicitly reports incomplete coverage and never authorizes retiring old keys.
  Supported stores remain content, workflow artifacts, experiments and rule revisions.
  Shared-by-hash prompt tables have no org/workspace ownership suitable for automatic rewrapping;
  resolving that requires an ownership/schema migration and legacy-data recovery plan.

Release gates still requiring evidence:

1. Real OIDC/SAML/SCIM tenant and AWS/Azure/GCP key-service tests, including revocation and outages.
2. Full production compose with TLS, replica failures and customer-equivalent load; measured RTO/RPO.
3. Signed, provenance-backed versioned release artifacts and image scans from a successful CI run.
4. Privacy destination coverage for OTel and backups, plus an independent penetration test.
5. Durable audit retry/tamper evidence, complete envelope rotation inventory and ownership migration.

Do not interpret a passing local suite as closure of these external or operational gates.

### Live provider checks

Requested targets: Entra ID, AWS KMS, Azure Key Vault, GCP KMS. Run
`scripts/enterprise_live_check.py` with `PYTHONPATH=python`, using the deployment's
Python runtime and cloud extras. Set `CC_ENTERPRISE_ENTRA_TENANT_ID` to the test
tenant UUID and `CC_ENTERPRISE_AWS_KEY_REF`, `CC_ENTERPRISE_AZURE_KEY_REF`,
`CC_ENTERPRISE_GCP_KEY_REF` to existing test key references. Use the host's normal
cloud credential chain; do not put credentials in the report or source tree.
The command does not create, disable, rotate or delete resources. It performs
live wrap/unwrap checks and Entra discovery, returns nonzero for missing or failed
checks, and prints only sanitized results. Entra discovery does not close the
interactive SSO/MFA/SCIM checklist in `identity.md`.

The local run reported all four targets `not_configured`; no live-provider pass
is claimed. Tenant UUID, existing test key references and usable cloud identities
are still needed to execute that part of the work.

### Verification of this follow-up

- Python 3.12 with the checkout's CPython 3.12 native binding: audit regressions
  plus key-management unit tests, 25 passed; audit and live-check regressions,
  9 passed (overlaps the first run; do not add these counts).
- Disposable, loopback-only Postgres 16 container: backup/restore, RLS inventory
  and workspace erasure, 302 passed. Backup tests used `CC_PG_DOCKER_CONTAINER`
  for the real dump/restore tools, resolving the old host-PATH limitation.
- Key-management Postgres integration suite, 15 passed, including persisted
  org-scoped cached unwraps, rotation, revocation and foreign-org filtering.
  Cloud providers in these integration tests are fakes.
- Dashboard production build passed; Vite reports the existing large bundle warning.
- Pytest emitted warnings, including Windows temporary-directory cleanup permission
  warnings; the reported suites had no test failures.

These checks did not touch the running application's database or configuration.

Recorded 2026-11-04 on branch `ent-readiness`, from `c3` at `ca389332` (the deployed ent-final). Internal, read-only
assessment. It is **not** an audit, a certification or a penetration test, and no compliance claim is made or implied.

**Rule used.** PASS only where I saw the evidence (a file and line, a test I ran, or a recorded output I read).
PARTIAL means a real mechanism exists but something material is unproven or missing. GAP means absent.
Documents that describe a feature without a test or a run I saw cap at PARTIAL.

**What I ran** (focused only, scratch Postgres `cc-ci-test-pg`, never `ccdb`):
- `test_rls_inventory_pg.py`: **209 passed** (43.9 s).
- `test_workspace_erase_pg.py`, `test_dashboard_access.py`, `test_scim_api_pg.py`, `test_dashboard_ready.py`: all passed
  (five-file run: 129 passed plus the 4 backup failures below; erase + access + backup re-run: 95 passed, 4 failed).
- `test_backup_restore.py`: **4 failed here**, because `pg_dump`/`pg_restore` are not on this Windows host's PATH
  (`FileNotFoundError` from `scripts/backup_restore.py:57`). That is an environment gap, not a code finding, but it means
  I did **not** reproduce the backup round trip; I read the recorded drill output instead.
- Read-only queries on the live DB: `cc_ab_tests` 0 rows; 112 `cc_` tables; `cc_audit_log` has an `org_id` column and
  243 rows; RLS enabled on 31 tables; `cc_workspaces` has 1 workspace in 1 org.

## Summary table

| # | Domain | PASS | PARTIAL | GAP |
|---|---|---|---|---|
| 1 | Identity and access | 1 | 4 | 1 |
| 2 | Tenant isolation | 1 | 1 | 0 |
| 3 | Data protection | 0 | 6 | 1 |
| 4 | Audit and compliance | 1 | 2 | 2 |
| 5 | Security posture | 0 | 3 | 2 |
| 6 | Reliability and ops | 1 | 6 | 2 |
| 7 | Product-quality honesty | 0 | 1 | 1 |
| 8 | Supply chain and release | 1 | 2 | 1 |
| 9 | Typical buyer asks not covered above | 0 | 0 | 6 |
| | **Total (46 rows)** | **5** | **25** | **16** |

## 1. Identity and access

| Item | Status | Evidence | Not verified |
|---|---|---|---|
| OIDC SSO (Entra) | PARTIAL | PKCE S256, state, nonce reviewed with no defect (`docs/handoff/ent-security-review/report.md`, "Reviewed with no defect"). 49 tests in `python/tests/test_oidc_pg.py` against `python/tests/mock_oidc.py`. | Never run against a real Entra tenant: the live check list at `docs/identity.md:266` is entirely unticked and says so. I did not run `test_oidc_pg.py`. |
| SCIM provisioning | PARTIAL | `scim_api.py`; token stored hashed; `scim_auth_failed` audited (`docs/identity.md:234`). `test_scim_api_pg.py` (25 tests) passed here. | Mock IdP only; no real Entra provisioning cycle; SCIM group-to-role mapping not exercised live. |
| RBAC, deny by default | PASS | `test_dashboard_access.py::test_every_route_declares_a_permission_and_no_entry_is_stale` passed (passed). Four roles, one permission per route (`docs/security.md:289`); WebSocket and Origin check reviewed (F-13 section of the review). | Custom roles do not exist: four fixed roles only. |
| MFA stance | GAP | F-12: no MFA on password login; "use SSO" (review report). No TOTP/WebAuthn code (grep of `python/`, `docs/`). Break-glass local admins are password-only (`docs/identity.md:136`). | Whether Entra Conditional Access MFA is enforced is the customer's; not tested. |
| Service principals | PARTIAL | `test_service_principals_pg.py`, `oauth_api.py`; client-credentials and device flow; secrets SHA-256 hashed, shown once (`docs/identity.md:186,234`); 20-live-token cap. | I did not run the test file. No secret rotation schedule or expiry on principals was found. |
| Session and token lifecycle | PARTIAL | Signed token with `exp` of `TOKEN_EXPIRY_HOURS` (`dashboard/auth.py:484-488`); store role wins over claim; deactivated and deleted users rejected at once (tests cited in the SOC 2 map CC6.1/6.2); sign-in throttle F-03 fixed. | No revocation list for an already-issued user token beyond account deactivation, no idle timeout and no refresh model were found or tested. F-09: throttle keys on peer address, so users behind one proxy share a bucket (open). |

## 2. Tenant isolation

| Item | Status | Evidence | Not verified |
|---|---|---|---|
| RLS coverage | PASS | `rls.TENANCY` classifies 112 tables (`python.exe -c` count) and the live DB has exactly 112 `cc_` tables. `test_rls_inventory_pg.py` **209 passed**, including `test_every_cc_table_is_classified_and_every_classified_table_exists`, restrictive policies on all commands with a CHECK, grants per shape, writes naming another workspace refused, `cc_tenant` role fail-closed. Includes `audit_org` and `privacy_scope` shapes. | 13 `platform` and 8 `directory`/8 `global_config` tables are not tenant-filtered by design (trust-boundaries Table C). `docs/security.md:880` still says three checkpoint tables have no policy; the TENANCY map now lists `shared_by_hash` (2) so that line looks stale, not re-checked. |
| Cross-org tests | PARTIAL | Seeded three workspaces in two orgs inside the inventory test; `python/tests/isolation/` suite (rows, caches, queues, stream, rls role, embedded); `test_shared_mode_tenants_http.py`. | I ran only the inventory test. The live stack has 1 org and RLS on 31 tables, so multi-org has never run in the deployed instance. No external test of isolation. |

## 3. Data protection

| Item | Status | Evidence | Not verified |
|---|---|---|---|
| Redaction | PARTIAL | Secret and PII detection before storage and provider (`docs/security.md:880` limits). Moderation is a lexicon. | Documented misses: glued keys, phone and IPv4 in clear for Claude Code, list-form system prompts on SDK, document/search blocks; paraphrase moderation scores 0 of 8 (`security.md` Known limits). Bypass testing is a pentest item. |
| PII vault | PARTIAL | `vault.py`; deterministic tokens keyed by `CC_VAULT_KEY` (64 hex) or an owner-only key file; `test_pii_vault.py` named in docs. | I did not run it. One key per install; tokens deterministic, so the same email links across rows (`security.md:~390`). |
| Privacy modes (Standard, Encrypted, Sealed) | PARTIAL | Spec at `docs/security.md:356`: floor per org, stricter-only per workspace, weakening audited and refused if the audit row cannot be written; `cc_privacy_settings` is RLS-classified (`ca389332`). | Behaviour tests not run by me. Applies to new content only; stored content is not re-encrypted. Proxy sees plaintext in memory (stated in the doc). Content storage is off by default. |
| Encryption at rest | PARTIAL | AES-256-GCM, fresh nonce per record, `ccenc1:` prefix, only in Encrypted mode (`security.md:362`; `encryption.py`). | Default mode stores redacted plaintext. Database volume, backup and WAL encryption is entirely the customer's. Backups hold key files in the same bundle (`security.md:442`, DR drill "every key file restored"). |
| Key management | GAP | One env key (`CC_ENCRYPTION_KEY`) plus `CC_VAULT_KEY` and a derived installation key. `EncryptionManager.rotate_key` (`encryption.py:172`) re-encrypts a list the caller supplies; no scheduled or online rotation, no key id on records, no KMS/HSM/CMK, no envelope encryption. | **Target design:** customer CMK in AWS KMS, Azure Key Vault or GCP KMS (one CMK per org); a per-record DEK (AES-256-GCM) wrapped by the CMK and stored beside the ciphertext with a key id and version; every unwrap audit-logged with org, actor and reason; DEK cache with short TTL; rotation by re-wrapping DEKs (no bulk re-encrypt); crypto-shredding by disabling or deleting the org CMK, with a documented grace period; fail closed when KMS is unreachable. |
| TLS stance | PARTIAL | nginx template terminates TLS, redirects 80 to 443, HSTS, allowed protocols (`docs/deployment/customer-guide.md:105`); app sends HSTS and security headers (F-02 fixed). Warning when push token would travel in clear. | No image or nginx config was built or run (`customer-guide.md:308`). Certificate renewal is manual. Postgres client TLS and proxy-to-provider TLS verification not examined. Internal hops are plain HTTP by default. |
| Retention and erasure | PARTIAL | `workspace_erase.py` (one transaction, dry run, counts); `test_workspace_erase_pg.py` passed. Age-based purge `purge_old_rows` for telemetry; ledger kept 400 days. | Retention is manual (`customer-guide.md:308`). No org-level erase, no per-user data-subject access or erasure workflow (SOC 2 map, Privacy: "Missing"). Backups are not purged on erase. |

## 4. Audit and compliance

| Item | Status | Evidence | Not verified |
|---|---|---|---|
| Audit log, per org | PASS | `cc_audit_log.org_id` exists on the live DB (query); `audit_org` RLS shape in `rls.TENANCY`; filtered in `/api/audit` (`dashboard/server.py:5190`, commit `13e81b61`); covered by `test_rls_inventory_pg.py` (passed) and `test_shared_mode_tenants_http.py`. Actor, resource, peer address, user agent recorded (`security.md:324`). | End-to-end cross-org audit read test not run by me. Audit writes "never raise": if the insert fails the change still stands for SSO/SCIM actions (`identity.md:262`), so completeness is best effort there. 429s and logout are not audited. |
| Tamper evidence | GAP | No hash chain, signing or append-only/WORM store found (grep for hash-chain, prev_hash, tamper over code and docs). Audit is an ordinary table an admin with DB access can edit. | Whether an admin role in the app can delete audit rows (`delete` permission scope) was not checked. |
| Compliance packet | PARTIAL | `compliance.py` produces hash-based restore proofs (original and compressed blake2b); `docs/compliance/soc2-evidence-map.md` maps SOC 2 criteria to files. | `compliance.py` is only referenced by `interceptor.py:391`; there is no assembled customer-facing packet (policies, architecture, sub-processors, test evidence). |
| Data residency | GAP | `data_residency.py` defines regions and a manager but nothing else in `python/context_compiler` imports it (grep). Residency in practice is "where the customer runs it". | No per-org region routing, no test. Model-provider region is not controlled (the provider is outside the boundary). |
| SOC 2 / ISO / GDPR mapping | PARTIAL | SOC 2 evidence map (CC1-CC9, A1, C1, P) that states plainly it is not a report. Data map `docs/data-map.md`; telemetry datasheet. | No ISO 27001 Annex A map, no GDPR article map (Art. 28/30/32/17), no DPIA template, no sub-processor list. Org controls (CC1, CC3 register, CC7.4 incident plan, CC9) are "Missing" per the map itself. |

## 5. Security posture

| Item | Status | Evidence | Not verified |
|---|---|---|---|
| Internal security review | PARTIAL | `docs/handoff/ent-security-review/report.md`: 13 findings, SQL call scan (144 `execute()`), STRIDE in `docs/trust-boundaries.md`, secret scan of 1506 commits (counts only). States it is not a pentest. | Dynamic testing, Rust memory safety/parsers, proxy request smuggling, container and TLS config, prompt-injection paths were "Not reviewed". The report's own verification limits (build mismatch, one failed test not re-run, Postgres tests skipped) apply. |
| Open findings | PARTIAL | Open per report: F-05c (zip 1.1.4 via optional candle, High), F-05d (pyo3 0.22), F-05e (react-router 6), F-05f (unmaintained crates), F-05g (Python lower bounds only), F-09 (shared rate bucket behind a proxy), F-10 (CORS), F-11 (no CI scan), F-12 (no MFA), F-04 one raw-exception site. Fixed since: F-07/F-08 DNS and connect-time pinning (`00f147a2`). | I did not re-run `cargo audit`, `npm audit` or `pip-audit`; counts are the report's of 2026-11-03. Whether the F-07/F-08 fix holds under rebinding was not tested by me. |
| CI dependency and secret scan | GAP | `grep` of `.github/workflows/ci.yml` for audit, gitleaks, pip-audit, sbom finds nothing (F-11 open). | No Dependabot/Renovate config was looked for. The report asks a person to check that the passwords in CI/compose/`cloud-setup.sh` URLs are throwaway; unverified. |
| Independent penetration test | GAP | None done; the report contains only a draft scope and rules of engagement. | |
| Hardening already in place | PARTIAL | scrypt N=2^17 (F-13), CSP and headers (F-02), outbound URL guard (F-01), startup refusal of weak secrets in shared mode, content off by default, tool gate fails closed. | Browser behaviour of the CSP unverified (report). |

## 6. Reliability and operations

| Item | Status | Evidence | Not verified |
|---|---|---|---|
| Health probes | PASS | `/api/live` and `/api/ready` at `dashboard/server.py:1543,1548`; `test_dashboard_ready.py` passed here; `test_dashboard_ready_pg.py`, `test_proxy_live_ready.py` exist. | Proxy readiness does not poll the DB after start (`customer-guide.md:308`). |
| HA / multi-replica | PARTIAL | Proxy scale-out design and tests (`docs/deployment/scale-out.md`, `python/tests/scale/`); dashboard stateless by code reading. | Two-replica compose never run (`dashboard-replicas.md:42`); dashboard live features not horizontally scalable; no requests-per-second measurement on dedicated hardware. |
| Backup and restore | PARTIAL | `scripts/backup_restore.py`; recorded drill `docs/handoff/ent-deployment/dr-drill-output.txt` ends PASS (111 tables, 2013 rows, 5 key files byte-identical). | **I could not reproduce:** the four `test_backup_restore.py` tests fail on this host without `pg_dump`. Not exercised across Postgres versions; no schedule or off-site copy; restore RTO not measured. |
| Failover drill | PARTIAL | `scripts/pg_failover_drill.py`, output `docs/handoff/ent-deployment/pg-failover-drill-output.txt`: promote about 5 s, pool wrote again 0.7 s later, no split brain (`postgres-ha.md:63`). | Manual promotion, asynchronous replication, idle load, local containers; "no automatic failover is provided" (`customer-guide.md:308`). |
| SLOs and availability target | GAP | SOC 2 map A1.3: "Missing: an availability SLA and measured uptime". No SLO definitions or burn-rate alerts found. | |
| Runbook | PARTIAL | `docs/support-runbook.md` (124 lines: status page `/__cc_status`, logs, restart, password reset, refusal codes); customer guide sections 8-12. | No incident-response plan, on-call model, severity matrix or escalation path (SOC 2 map CC7.4 "Missing"). |
| Upgrade and rollback | PARTIAL | `customer-guide.md` sections 8 and 9; schema applied idempotently at start. | No upgrade was exercised across versions; no tagged release exists to upgrade between. |
| Observability / OTel | PARTIAL | `otel_export.py`, `deploy/observability/` (collector, LGTM compose, Grafana), `test_otel.py`; governed-telemetry guard. | Not run against a real collector by me. No SIEM format (see section 9). |
| Container images | GAP | `Dockerfile.dashboard`, `Dockerfile.proxy`, `docker-compose.prod.yml` (nginx 1.27, postgres 16) exist and CI has a `docker` job; but `customer-guide.md:308` and `dashboard-replicas.md:42` say the images and compose were never built or run end to end here, and `security.md` says the same of the Docker fix. | I did not build them (disk and scope). CI run history is not visible from this checkout. No image scan, signing or registry publication. |

## 7. Product-quality honesty

| Item | Status | Evidence | Not verified |
|---|---|---|---|
| Evaluation scoring | PARTIAL | Hallucination is `None` (not measured) when there is no provenance (`cbe.py:117-136`); fixture rows excluded from aggregates (`af284c39`); the Evaluation page reads `REAL_EVAL_SQL` (`dashboard/server.py:6339`). | Scores are word-overlap heuristics (groundedness, relevancy) per the A/B plan itself; they say nothing about answer correctness. I did not run the eval tests. |
| Compression-quality A/B | GAP | `docs/superpowers/plans/2026-11-04-compression-quality-ab-harness.md`: "proposed, nothing built"; live `cc_ab_tests` has **0 rows**. Savings are reported with no quality cost beside them. | |

## 8. Supply chain and release

| Item | Status | Evidence | Not verified |
|---|---|---|---|
| Release workflow, SBOM, checksums | PARTIAL | `.github/workflows/release.yml`: tag must equal workspace version, runs all suites, wheels for three OSes, CycloneDX SBOMs and `SHA256SUMS` via `scripts/release_artifacts.py`; actions pinned by commit SHA. | Never executed: `git tag` is empty (no tag, so no built release). It publishes nothing and does not sign. Open risk: PyO3 0.22 vs Python 3.14 on `--find-interpreter` jobs (`security.md`). |
| Signing / provenance | GAP | SOC 2 map CC6.8: "Missing: release signing". No SLSA/cosign/attestation. | |
| Licence | PASS | `LICENSE-MIT`, `LICENSE-APACHE`; `python/pyproject.toml:9` "MIT OR Apache-2.0". | No third-party licence inventory or notice file was found; copyleft transitive check not done. |
| Dependency pins | PARTIAL | `Cargo.lock` committed; GitHub Actions SHA-pinned; Rust toolchain pinned 1.97.0. | Python has lower bounds only and no lock (F-05g); Docker base images pinned by tag, not digest. Open advisories above. |

## 9. Missing items against a typical enterprise buyer checklist

| Item | Status | Evidence |
|---|---|---|
| SAML 2.0 | GAP | No SAML code anywhere (grep). OIDC only; Okta/Google are "other OIDC providers" (`identity.md:126`). |
| AWS IAM / cloud workload identity | GAP | No IRSA, STS or OIDC-federation code found; machine identity is service-principal secrets only. |
| KMS / BYOK | GAP | See section 3, key management. |
| SIEM export | GAP | Only OTel export and a JSON audit API. No syslog/CEF/Splunk HEC or audit streaming (grep). |
| Data processing agreement, sub-processor list | GAP | No DPA or sub-processor template in `docs/` (grep "data processing"). |
| Status page, support SLAs, independent pentest | GAP | None exist; pentest also counted in section 5. Support terms are not defined anywhere. |

## Verdict

**Ready for:** a design-partner or paid pilot of a **single organisation, run by the customer, behind their VPN or
private network**, SSO via OIDC, content storage off or Encrypted, customer-managed Postgres with their own
disk encryption, backups and TLS. The authorization model, row-level isolation inventory (112 of 112 tables
classified, 209 tests passing), per-org audit, workspace erase and DR/failover scripts are real and tested.

**Not ready for:** regulated multi-tenant use (finance, health, public sector) or any deployment where one instance
serves several unrelated companies. The blockers are no independent pentest, no KMS/CMK key custody, no audit tamper
evidence, no real-IdP proof, no built and scanned release artefact, and no quality measurement behind the savings
claim. Nothing here is a compliance claim.

## Ranked blockers

Effort: S under 2 days, M about a week, L 2-4 weeks, XL longer or external. Slice names are proposed.

**Before a paid enterprise pilot**

| # | Blocker | Effort | Closing slice |
|---|---|---|---|
| 1 | Run the Entra live check list (`identity.md:266`) end to end with a real tenant; fix what breaks | S-M | `ent-idp-live` |
| 2 | Build and run the images and the prod compose with two replicas, nginx and TLS; record output; CI image build and scan | M | `ent-images-live` |
| 3 | CI gates: `cargo audit`, `pip-audit`, `npm audit`, secret scan (F-11); verify CI passwords are throwaway; lock and audit the Python requirements for the image (F-05g) | S | `ent-ci-supply-chain` |
| 4 | Cut a first tag through `release.yml`; add signing and provenance; resolve the PyO3 / Python 3.14 risk and F-05d | M | `ent-release-0.2` |
| 5 | Compression-quality A/B harness built and a first result published, or remove quality-implying wording from the savings pages | L | `ab-harness` (plan 2026-11-04) |
| 6 | Make backup/restore reproducible on any host (containerised `pg_dump`, as the dump already runs in-container) and schedule it with a recorded RTO | S-M | `ent-backup-sched` |
| 7 | Incident-response plan, support SLA, DPA and sub-processor list, status page (documents plus a hosted page) | M | `ent-legal-ops` |

**Before regulated or multi-tenant customers**

| # | Blocker | Effort | Closing slice |
|---|---|---|---|
| 8 | Key management: per-org CMK in AWS KMS / Azure Key Vault / GCP KMS, per-record wrapped DEKs, audit-logged unwrap, rotation by re-wrap, crypto-shredding (target design in section 3) | XL | `ent-kms-byok` |
| 9 | Independent penetration test with the scope already drafted in the review report, then fix and retest | XL (external) | `ent-pentest` |
| 10 | Audit tamper evidence (hash chain with periodic anchor, or write-once export) and SIEM streaming (syslog/CEF, Splunk HEC, S3) | M-L | `ent-audit-integrity` |
| 11 | MFA: enforce IdP MFA claim (`amr`) check, or add TOTP for break-glass accounts (F-12); SAML 2.0 for buyers without OIDC | M / L | `ent-identity-2` |
| 12 | Multi-org proof: run the deployed instance in shared mode under the `cc_tenant` role with two orgs; rerun the isolation suite there | M | `ent-multi-org-live` |
| 13 | Data-subject access/erasure workflow, org-level erase, retention automation, backup purge story; GDPR and ISO 27001 maps; data residency wired or removed | L | `ent-privacy-ops` |
| 14 | Availability SLOs with alerts and measured uptime; automatic Postgres failover reference; load test numbers | L | `ent-slo` |
| 15 | Close F-05c/e, F-09 (trusted-proxy client address), F-10; workload identity (AWS IAM/OIDC federation) for service principals | M-L | `ent-sec-2` |

## What was not verified

- Anything against a real Entra tenant, a real SCIM client, a real KMS, a real collector or a real SIEM.
- Any Docker image build, `docker compose up`, nginx config, two-replica run, or CI run history (not visible here).
- The backup round trip on this host (tests fail without `pg_dump`); I only read the recorded drill outputs.
- Tests I did not run: `test_oidc_pg.py`, `test_service_principals_pg.py`, `test_pii_vault.py`, privacy-mode tests,
  `test_shared_mode_tenants_http.py`, the `isolation/` suite, `test_otel.py`, eval tests. No full suite was run.
- Dependency advisories (counts are from the 2026-11-03 review, not re-run), secrets scan, the F-07/F-08 fix under attack.
- Redaction and moderation effectiveness, proxy parser robustness, performance under load, DoS behaviour.
- Whether in-app admins can delete audit rows; the live deployment's runtime mode versus the `cc_tenant` role.
- Legal and organisational controls (policies, vendor register, insurance); only a SOC 2 mapping page exists.
