# SOC 2 evidence map

Recorded 2026-11-03 on branch `ent-security-review`.

## What this page is, and is not

SOC 2 is an audit of an organisation, carried out by an independent licensed auditor against the AICPA Trust Services
Criteria. It is not a feature of a product, and no software can be "SOC 2 compliant" on its own. A SOC 2 report (Type 1:
controls are designed suitably at a date; Type 2: they operated effectively over a period, usually 3 to 12 months)
requires an independent auditor's examination. Nothing in this repository is, or replaces, that report.

What this page does: for each criterion it says what AgentQila gives an organisation that runs it (a feature,
a document, a test or a demo), and which part is a **customer or organisation control** (the organisation that runs
the product, or the organisation that builds it, has to do or write it) or is **missing**. An auditor decides what is
sufficient evidence; this page only points at what exists. Every link below is a file in this repository. Where nothing
exists, the cell says so.

Legend. **Product**: the software provides a mechanism. **Org**: only people and process can satisfy it (the
organisation operating AgentQila, or the company that develops it). **Missing**: neither exists today.

The Security criteria (common criteria CC1 to CC9) are required in every SOC 2. Availability, Confidentiality, Processing
Integrity and Privacy are optional categories chosen by the organisation. This page covers Availability, Confidentiality
and Privacy at a high level as requested; Processing Integrity is not covered.

## Common criteria (Security)

| Criterion | What it asks, in short | Product provides (feature, doc, test, demo) | Org control or missing |
|---|---|---|---|
| CC1 Control environment | Integrity and ethics, board oversight, structure, competence, accountability | Nothing. This is organisational. | **Org**: code of conduct, board or equivalent oversight, org chart, role descriptions, hiring and training records. **Missing** here. |
| CC2 Communication and information | Internal and external communication of objectives and security responsibilities; quality information | Operator-facing documentation: [security.md](../security.md), [trust-boundaries.md](../trust-boundaries.md), [data-map.md](../data-map.md), [telemetry-datasheet.md](../telemetry-datasheet.md), [support-runbook.md](../support-runbook.md), pilot-readiness.md. The known limits are written down, not hidden ([security.md, Known limits](../security.md#known-limits)). | **Org**: a security policy communicated to staff, a customer-facing security contact and disclosure process, release notes to customers. |
| CC3 Risk assessment | Objectives, risk identification, fraud risk, change impact | Threat model with STRIDE per boundary: [trust-boundaries.md](../trust-boundaries.md#stride-by-boundary). Internal security review with findings and an open list: ent-security-review report. | **Org**: a risk register owned by a named person, a review cadence, fraud-risk assessment. The review is internal and is not an independent assessment. |
| CC4 Monitoring activities | Ongoing evaluations of controls; deficiencies communicated | CI runs clippy, the Rust and Python tests and the dashboard build ([ci.md](../ci.md), `.github/workflows/ci.yml`). Pilot-readiness evidence list with a link per item (pilot-readiness.md). | **Missing**: no dependency or secret scanning in CI (the review ran `cargo audit`, `npm audit`, `pip-audit` by hand once). **Org**: management review of control results, tracking of deficiencies to closure. |
| CC5 Control activities | Controls selected and deployed through policies and procedures | Deny-by-default routes with one declared permission each ([`test_dashboard_access.py`](../../python/tests/test_dashboard_access.py) `test_every_route_declares_a_permission_and_no_entry_is_stale`); the startup refusals on weak secrets ([`test_dashboard_security.py`](../../python/tests/test_dashboard_security.py)). | **Org**: the policies themselves (see the list at the end). |
| CC6.1 Logical access: restrict access | Authentication and authorisation for systems and data | Roles and permissions ([security.md, Roles](../security.md#roles)); signed tokens, store role wins over token claim, deactivated users rejected at once (`test_store_role_wins_over_token_claim`, `test_token_of_deactivated_user_is_rejected`); scrypt password hashing (`test_passwords_are_salted_scrypt_and_verified`); workspace tokens ([`test_proxy_workspace_tokens.py`](../../python/tests/test_proxy_workspace_tokens.py)); sign-in block after repeated failures (`test_repeated_failed_sign_ins_are_refused_before_scrypt`); Row-Level Security on 17 tables ([`test_rls_pg.py`](../../python/tests/test_rls_pg.py), needs Postgres); security response headers ([`test_dashboard_security_headers.py`](../../python/tests/test_dashboard_security_headers.py)). Demos: `workspace_isolation.py`, `department_isolation.py`. | **Org**: who is given which role, MFA at the identity provider, network placement, TLS termination, host and container access. No multi-factor authentication exists in the product's own password login; use SSO with an identity provider that enforces it. |
| CC6.2 Registration and removal of users | Provision and deprovision access | SSO (OIDC), SCIM provisioning, service principals ([security.md, Identity](../security.md#identity-sso-scim-service-principals), [identity.md](../identity.md)); a deleted or deactivated user's token stops working immediately (`test_token_of_deleted_user_is_rejected`); SCIM tests in `test_scim_api_pg.py` (needs Postgres). | **Org**: the joiner-mover-leaver procedure, periodic access reviews. **Missing**: no built-in access-review report. |
| CC6.3 Role-based access, least privilege | Authorisation based on role; segregation of duties | Four roles with distinct permissions; restore (unmasking PII) is its own permission (`restore`, separate from `content`); tool and budget gating per workspace ([security.md, Tool filtering](../security.md#tool-filtering-shared-mode)). | **Org**: approval of role grants and segregation of duties between who administers and who audits. |
| CC6.4 Physical access | Facilities | Not applicable to the software. | **Org**: data centre or cloud provider attestations for the hosting environment, office access. |
| CC6.5 Disposal of data | Remove data no longer needed | Purge and delete endpoints behind the `delete` permission; content storage off by default ([security.md, What is stored](../security.md#what-is-stored)); `test_proxy_content_off_pg.py` (needs Postgres). | **Org**: a retention schedule and media disposal. Age-based purge of telemetry tables exists (`purge_old_rows` and `RETENTION_TABLES` in `python/context_compiler/metrics/postgres.py`, with fixed minimum and maximum periods for budget and gateway tables); its setting and schedule are the operator's. |
| CC6.6 Boundary protection | Protect against threats from outside the boundary | Loopback by default; shared-mode start refuses weak secrets and requires a host allow-list ([security.md](../security.md#a-shared-install-a-team-server)); Origin check on WebSockets; outbound URL guard against link-local, metadata and (shared mode) private targets (`test_outbound_url.py`); MCP and A2A endpoint rules. | **Org**: firewalls, reverse proxy and TLS configuration, egress filtering. Plain-http dashboard behind a proxy: set `CC_DASHBOARD_PUBLIC_URL` to the https address so cookies are Secure and HSTS applies. |
| CC6.7 Transmission and movement of data | Encrypt data in transit, restrict movement | Warning when the push token would travel in clear; secrets and PII redaction and tokenisation before the provider (cc-safety; PII vault, `test_pii_vault.py`); content off by default. | **Org**: TLS on every hop; the provider's own handling of forwarded data is outside the product's boundary ([trust-boundaries.md](../trust-boundaries.md#2-proxy--provider-anthropic--openai)). |
| CC6.8 Malicious software | Prevent or detect unauthorised or malicious software | The MCP gateway quarantines a server whose tool descriptions change after approval (`test_a_changed_description_quarantines_on_the_next_probe`). | The release workflow builds CycloneDX SBOMs and SHA256SUMS (`.github/workflows/release.yml`, `scripts/release_artifacts.py`). **Missing**: release signing. **Org**: endpoint protection, build environment integrity. |
| CC7.1 Detect configuration changes and vulnerabilities | Monitoring for new vulnerabilities | The review's dependency findings (report). | **Missing**: continuous vulnerability scanning. **Org**: a vulnerability management procedure with severities and deadlines. |
| CC7.2 Monitor for anomalies | Detect security events | Audit log with actor for logins, refusals, restores, resumes ([`test_dashboard_audit_actor.py`](../../python/tests/test_dashboard_audit_actor.py)); guard rule firings; alerts and notify channels; OpenTelemetry export ([`test_otel.py`](../../python/tests/test_otel.py)). | **Org**: someone watching it, alert routing, log retention. The product does not run a SIEM. |
| CC7.3 Evaluate security events | Triage whether an event is an incident | Audit entries carry action, resource, peer address, user agent. | **Org**: triage criteria and records. |
| CC7.4 Respond to incidents | Incident response programme | [support-runbook.md](../support-runbook.md) covers support steps for the product. | **Missing**: an incident response plan, roles, communication and post-incident review. **Org**. |
| CC7.5 Recover from incidents | Restore operations | Backup and restore of Postgres and key files, round-trip tested ([security.md, Backup and restore](../security.md#backup-and-restore); [`test_backup_restore.py`](../../python/tests/test_backup_restore.py)). Not exercised across Postgres versions. | **Org**: scheduled backups, restore drills, recovery objectives. |
| CC8.1 Change management | Authorise, design, test, approve changes | Git history, CI gates, tests, per-slice specs and handoff notes under `docs/superpowers` and `docs/handoff`. | **Org**: required review and approval on the main branch, separation between author and approver, emergency change procedure. Branch protection settings are not visible from the repository. |
| CC9.1 Risk mitigation (business disruption) | Risk mitigation for disruption | Fail-open design for most proxy stages and fail-closed for the tool gate, documented in [trust-boundaries.md](../trust-boundaries.md#2-proxy--provider-anthropic--openai). | **Org**: business continuity plan, insurance. |
| CC9.2 Vendor and business partner risk | Assess and monitor vendors | The model provider is declared outside the boundary; the data map lists what leaves ([data-map.md](../data-map.md)). Dependencies are listed in lock files. | **Org**: vendor register, due diligence on the model providers, the hosting provider and open-source dependencies, contract terms. |

## Availability (A1)

| Criterion | Product provides | Org control or missing |
|---|---|---|
| A1.1 Capacity | Scale-out design and demo ([deployment/scale-out.md](../deployment/scale-out.md), `demo/c3/scaling.py`); bounded queues and statement timeouts. | **Org**: capacity monitoring and planning. No load-test results are claimed here. |
| A1.2 Environmental protections, backup | Backup and restore tooling (`scripts/backup_restore.py`, `test_backup_restore.py`). | **Org**: infrastructure resilience, offsite backups, tested recovery. |
| A1.3 Recovery testing | One round trip is tested in CI-style tests. | **Org**: periodic recovery drills with records. **Missing**: an availability SLA and measured uptime. |

## Confidentiality (C1)

| Criterion | Product provides | Org control or missing |
|---|---|---|
| C1.1 Identify and protect confidential information | Prompt and reply content is not stored by default; secrets are redacted before storage and never reach the vault; PII tokenisation with a key held by the operator; restore is a separate permission ([security.md, What is stored](../security.md#what-is-stored); `test_proxy_content_off_pg.py`, `test_pii_vault.py`). Secret detection covers AWS, GitHub, Anthropic, OpenAI, xAI, Groq, Perplexity and Fireworks key formats and URL credentials. Detection is pattern based and has stated limits ([Known limits](../security.md#known-limits)). | **Org**: data classification, confidentiality agreements, key custody and rotation. |
| C1.2 Dispose of confidential information | Delete and purge endpoints, content off by default. | **Org**: retention and disposal schedule and the retention setting; age-based purge exists (see CC6.5). |

## Privacy (P1 to P8)

The Privacy criteria concern an organisation's handling of personal information over its life cycle (notice, choice,
collection, use and retention, access, disclosure, quality, monitoring). They are mostly legal and procedural.

| Area | Product provides | Org control or missing |
|---|---|---|
| Notice and choice (P1, P2) | None. | **Org**: privacy notice, consent where needed. |
| Collection, use, retention (P3, P4, P5) | Data map of what is stored and sent ([data-map.md](../data-map.md), [telemetry-datasheet.md](../telemetry-datasheet.md)); PII detection and tokenisation; content storage off by default; the telemetry guard (`test_telemetry_guard.py`). | **Org**: lawful basis, retention periods, data processing agreements. |
| Access and correction (P5, P6) | An operator with the `content` permission can read and delete stored rows. No data-subject request workflow. | **Missing**: a data-subject access or erasure procedure; **Org** owns the process. |
| Disclosure to third parties (P6, P7) | Model providers receive the compiled request; what is redacted before it is documented. | **Org**: disclosure records, sub-processor list. |
| Quality and monitoring (P7, P8) | Not applicable to the software. | **Org**. |

## Policies the organisation would still need to write

This is the list a SOC 2 audit normally asks for. None of them exist in this repository, and none are drafted here.

1. Information security policy (owner, scope, review cycle).
2. Access control and user lifecycle policy, including periodic access review and MFA requirement.
3. Acceptable use policy and code of conduct.
4. Risk management policy and risk register.
5. Change management and secure development policy (review, testing, approval, emergency changes).
6. Vulnerability and patch management policy (scan cadence, severities, deadlines).
7. Incident response plan and communications plan.
8. Business continuity and disaster recovery plan, with recovery objectives and test schedule.
9. Backup policy.
10. Data classification, retention and disposal policy.
11. Encryption and key management policy.
12. Vendor management policy.
13. Logging and monitoring policy (what is logged, who reviews, how long it is kept).
14. Physical security policy (or reliance on the hosting provider's attestation).
15. Privacy policy and data subject request procedure, if the Privacy category is in scope.
16. Onboarding, training and offboarding procedures for staff.

## What an auditor would also need that this repository cannot supply

Population lists (all users, all changes, all incidents) for the audit period, evidence that controls operated over
time (Type 2), management's system description and written assertion, and the auditor's own testing. The audit log,
CI history and git history can be raw material for that evidence; they are not the evidence package.
